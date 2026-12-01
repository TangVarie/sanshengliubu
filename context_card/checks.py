"""背景卡的确定性闸门(D1 / D2)与卡片校验。纯函数: 不联网、不碰库、不打日志。

为什么闸门在代码里而不是交给门下省: 引文是不是资料原话、数字有没有出处、
有没有别家品牌、有没有注入指令 —— 这些是能判定的事, 判定就不该有方差。
门下省只审「判断」(忠不忠于原意、方向是不是团队的方向、能不能执行)。

D1(太子之后):
  · quote 必须能在某一段资料里找到。比对键抹平空白、标点和全半角, 但**保留**数字和改了就变意思的符号
    (小数点、% ‰ < > ≤ ≥、正负号、范围号、数字之间的 , : /)——「15mg」核不出「1.5mg」,「<1%」核不出「>1%」。
  · 找到以后存进卡的是**资料里那一段原文**(规范空白), 不是模型抄的样子。
  · ≥6 字、≤120 字、不带省略号; 紧挨在前面的不是否定词(「不能治愈」不许截成「能治愈」)。
  · 摘录文字里的数字必须在它自己的 quote 里; 文字要被 quote 撑得住(字二元组重合度); 命中注入正则的整条丢。
  · 定品类。
D2(中书之后, 修订之后再跑一次):
  · schema / 词表 / 字数上限; 事实 id 必须存在。
  · 事实文字: 数字必须在**它自己的** quote 里, 文字要被它自己那条核过的摘录撑得住, 否则整条丢。
  · 其余文字(背景、方向、人群、调性、资料没写的): 每串数字必须出现在卡上事实的 quote 里
    (写作台 deskcore/context.py 的同一条规则); 客户红线里的数字必须出现在核过的原话里。
  · 别家品牌换成「某品牌」。
  · 基线红线按优先级放, 给客户自己的红线留 3 个位置, 总数 ≤ 8; 必带部分(品类/人群 + 事实 + 红线)压进写作台的渲染预算。
validate_card 再按写作台 deskcore/context.py 的契约整张核一遍: 写作台不收的卡, 这里也不落 ready。
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import unicodedata
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable

from pipeline.config import JUDGE_TV_CATEGORIES

from context_card import CARD_SCHEMA

# ── 闭集 ──────────────────────────────────────────────────────────────
# 品类: TV 统一词表 14 值(本仓 config 里已有一份, tests/test_jev_shadow.py 钉着)。
TV_CATEGORIES: tuple[str, ...] = tuple(JUDGE_TV_CATEGORIES)
CATEGORY_OTHER = "其他"
# 人群: TV 受控词表 v0.2 §8 target_audience 去掉「通用」(卡上的人群标签只给具体人群)。
AUDIENCE_LABELS: tuple[str, ...] = (
    "年轻女性", "中年女性", "银发女性", "年轻男性", "中年男性", "银发男性",
    "学生党", "宝妈", "伴侣家人", "病患家属",
)
STANCES: tuple[str, ...] = ("stealth", "disclosed_kol", "brand_direct", "mixed")
SAYABLE: tuple[str, ...] = ("yes", "careful")
RED_LINE_BASIS: tuple[str, ...] = ("client", "law", "claim")
# 品类从哪来。写作台只认这三个(deskcore/context.py CATEGORY_BASES)。落到「其他」时记 model:
# 意思是「整理这一头的兜底」, 不是映射或品牌表给的; 写作台对「其他」本来就不往外发品类。
CATEGORY_BASIS: tuple[str, ...] = ("map", "brand", "model")
CLAIM_TYPES: tuple[str, ...] = (
    "efficacy", "guarantee", "comparison", "endorsement", "superlative", "data", "other",
)
REGULATED_CATEGORIES: tuple[str, ...] = ("处方药", "OTC药", "保健品", "医疗器械", "教育", "酒类", "母婴")
TOP_KEYS = frozenset({"schema", "category", "audience", "background", "direction", "facts", "red_lines",
                      "directions", "distinct", "tone", "gaps", "meta", "review"})
# 写作台只认 F1–F12(deskcore/context.py _FACT_ID); 太子的事实条数上限因此也是 12。
FACT_ID_RE = re.compile(r"F(?:[1-9]|1[0-2])")

# 资料少于这个字数不调模型, 只出「资料没写的」清单 + 品类 + 基线红线。
THIN_CHARS = 300
# 单项目活跃资料上限(deskcore 入库时就卡了; 这里再兜一道, 超出部分不进模型)。
MAX_MATERIALS_CHARS = 40_000
QUOTE_MIN_CHARS = 6
MASK = "某品牌"

CAPS: dict[str, int] = {
    "audience.labels": 2, "audience.who": 120, "audience.triggers": 3, "audience.trigger": 60,
    "background": 300, "direction": 200,
    "facts": 12, "fact.text": 80, "fact.quote": 120,
    "red_lines": 8, "red_line.rule": 60, "red_line.instead": 40,
    "directions.min": 3, "directions.max": 4, "direction.name": 16, "direction.angle": 80,
    "distinct": 80,
    "tone.voice": 80, "tone.use": 6, "tone.use_item": 12,
    "tone.avoid": 4, "tone.avoid.text": 20, "tone.avoid.why": 40,
    "gaps": 6, "gap": 40,
    "card_json": 8000,
}
# 红线总数 ≤ 8(写作台的上限)里至少给客户自己的红线留这么多个位置(客户有这么多条时)。
CLIENT_RED_LINES_RESERVE = 3

# 太子各类摘录: 原始键 → (id 前缀, 文字字段, 条数上限)
D1_SPEC: dict[str, tuple[str, str, str, int]] = {
    "facts": ("facts", "F", "claim", 12),
    "claims": ("claims", "C", "text", 12),
    "strategy": ("strategy", "T", "text", 6),
    "prohibitions": ("prohibitions", "P", "text", 10),
    "audience": ("audience_mentions", "A", "text", 6),
    "tone": ("tone_mentions", "N", "text", 6),
}

THIN_GAPS: tuple[str, ...] = (
    "产品或服务是什么、主要卖点",
    "目标人群和他们的处境",
    "这次的策略方向和想达成的目标",
    "客户的禁用词和审核口径",
    "可以公开说的数据及出处",
    "想要的调性或参考账号",
)

# 文字被出处「撑得住」: 字二元组至少这么大比例出现在出处里, 且连续的新二元组不超过这么多个
# (≈ 连着 3 个以上出处里没有的字 —— 「…，绝对安全」「临床验证可改善睡眠」这种加出来的说法)。
SUPPORT_MIN_RATIO = 0.6
SUPPORT_MAX_NOVEL_RUN = 3

# ── 写作台渲染预算(deskcore/context.py 的 CAPS / HEADER / _sections 的必带部分) ──
# full 必带 = 品类/人群 + 全部事实 + 全部红线; compact 必带 = 品类/人群 + 全部红线。写作台量预算时用 v999 / 12-31。
# 这是写作台格式的复刻, 那边改了表头或段落格式要同步; 留 RENDER_MARGIN 字的余量。
RENDER_BUDGET: dict[str, int] = {"full": 1200, "compact": 500}
RENDER_MARGIN = 30
_RENDER_HEADER: dict[str, str] = {
    "full": ("项目背景卡 v999（12-31，据团队给的资料整理）：写每篇都当背景；和P0/P1、调校笔记、用户这次说的冲突时以它们为准；"
             "资料没写的别编，要用就问"),
    "compact": ("项目背景卡 v999（12-31，精简版）：写每篇都当背景；和P0/P1、调校笔记、用户这次说的冲突时以它们为准；"
                "资料没写的别编，要用就问"),
}


# ── 规范化 ────────────────────────────────────────────────────────────
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f​-‏‪-‮⁠⁦-⁩﻿]")
_LINE_SEP_RE = re.compile(r"[  \x85]")
# 写作台判「控制字符」的那一组(deskcore/context.py _CTRL): 卡上的字原样进简报, 这些字符在那里只会藏东西。
_DESK_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f  ‪-‮⁦-⁩]")
_FENCE_TOKEN_RE = re.compile(r"\[\s*(/?)\s*(USER_INPUT|DATA|CARD|GATE)\b", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")


def tidy_text(s: Any) -> str:
    """统一换行 + 去控制字符(含零宽、方向覆盖), 行 / 段分隔符换成换行, 不改字形。
    存进卡、发给模型的文字用它 —— 中文的全角标点原样保留。"""
    if s is None:
        return ""
    t = str(s).replace("\r\n", "\n").replace("\r", "\n")
    t = _LINE_SEP_RE.sub("\n", t)
    return _CTRL_RE.sub("", t)


def clean_text(s: Any) -> str:
    """tidy + NFKC(全角数字 / 字母 / 括号 → 半角)。只用于判定: 注入、数字、比对键。"""
    return tidy_text(unicodedata.normalize("NFKC", str(s)) if s is not None else "")


def squash_ws(s: Any) -> str:
    return _WS_RE.sub(" ", str(s or "")).strip()


def defuse_fences(s: str) -> str:
    """资料里自带的 [USER_INPUT / [/DATA / [CARD / [GATE 这类围栏记号换成全角括号,
    资料没法自己「关上」围栏、冒充别的输入块。"""
    return _FENCE_TOKEN_RE.sub(lambda m: "［" + m.group(1) + m.group(2), s)


# ── 比对键 ────────────────────────────────────────────────────────────
# 改了就变意思的符号: 一律保留。
_KEEP_ALWAYS = frozenset("%‰‱<>≤≥≦≧≮≯±+×÷=≈°")
# 范围号 / 负号: 后面紧跟数字时保留(前面是数字 = 范围, 统一记成 ~; 否则 = 负号, 记成 -)。
_RANGE_MARKS = frozenset("-~〜—–−")
# 只在两个数字之间才有意义的: 千分位、比例、时刻、分数。
_BETWEEN_DIGITS = {",": ",", ":": ":", "/": "/", "⁄": "/", "*": "×"}


def _expand(text: str) -> list[tuple[str, int]]:
    """逐个原字符做 NFKC + 小写, 展开成 [(规范后的字, 原文下标)]。逐字做, 资料和 quote 走同一条路, 比对一致。"""
    out: list[tuple[str, int]] = []
    for j, ch in enumerate(text):
        for c in unicodedata.normalize("NFKC", ch).lower():
            out.append((c, j))
    return out


def _key_with_map(text: str) -> tuple[str, list[int]]:
    """(比对键, 键里每个字在原文里的下标)。"""
    chars = _expand(text)
    n = len(chars)
    key: list[str] = []
    idx: list[int] = []

    def nb(i: int, step: int) -> str:
        k = i + step
        while 0 <= k < n and chars[k][0].isspace():
            k += step
        return chars[k][0] if 0 <= k < n else ""

    for i, (c, j) in enumerate(chars):
        cat = unicodedata.category(c)
        out = ""
        if cat[0] in "LN":
            out = c
        elif c in _KEEP_ALWAYS or cat == "Sc":
            out = c
        elif c in _RANGE_MARKS:
            if nb(i, 1).isdigit():
                out = "~" if nb(i, -1).isdigit() else "-"
        elif c == ".":
            if nb(i, 1).isdigit():
                out = "."
        elif c in _BETWEEN_DIGITS:
            if nb(i, -1).isdigit() and nb(i, 1).isdigit():
                out = _BETWEEN_DIGITS[c]
        if out:
            key.append(out)
            idx.append(j)
    return "".join(key), idx


def match_key(s: Any) -> str:
    """比对键: NFKC → 小写 → 留字母、数字和改了就变意思的符号; 空白、标点、全半角差异抹平。"""
    return _key_with_map(tidy_text(s))[0]


def has_ellipsis(s: str) -> bool:
    raw = str(s or "")
    return any(m in raw for m in ("...", "…", "⋯", "。。。", "．．．")) or "..." in clean_text(raw)


# 紧挨在 quote 前面就说明 quote 把否定截掉了。
_NEG_ONE = frozenset("不没未非无勿别莫否毋禁免忌")
_NEG_TWO = frozenset({
    "无法", "不能", "未能", "不是", "没有", "不会", "不可", "无需", "不得", "禁止", "不宜", "防止",
    "杜绝", "拒绝", "不要", "不用", "不必", "并非", "绝非", "难以",
})
# 「特别好喝」截成「好喝」只是丢了程度词, 不是把意思说反。
_NEG_EXEMPT = frozenset({"特别", "区别", "分别", "识别", "鉴别", "辨别", "级别", "类别", "性别", "差别", "个别", "告别"})
_OPEN_PUNCT = ("Ps", "Pi")
_CLOSE_PUNCT = ("Pe", "Pf")


def _negation_before(part: str, start: int) -> bool:
    k = start - 1
    while k >= 0 and part[k].isspace():
        k -= 1
    while k >= 0 and unicodedata.category(part[k]) in _OPEN_PUNCT:
        k -= 1
    if k < 0:
        return False
    two = part[k - 1:k + 1] if k >= 1 else ""
    if two in _NEG_EXEMPT:
        return False
    return part[k] in _NEG_ONE or two in _NEG_TWO


def _canonical(part: str, a: int, b: int) -> str:
    """资料里 [a, b] 这一段原文, 两头带上紧挨着的成对标点(「（6瓶）」的右括号), 空白规范成一个空格。"""
    while b + 1 < len(part) and unicodedata.category(part[b + 1]) in _CLOSE_PUNCT:
        b += 1
    while a - 1 >= 0 and unicodedata.category(part[a - 1]) in _OPEN_PUNCT:
        a -= 1
    return squash_ws(part[a:b + 1])


class MaterialIndex:
    """一版资料的比对索引: 每段一个比对键 + 回原文的下标。引文只在一段之内找(不许跨段拼)。"""

    def __init__(self, parts: Iterable[str]):
        self.parts = [tidy_text(p) for p in parts]
        self._keys: list[tuple[str, list[int]]] = [_key_with_map(p) for p in self.parts]

    def locate(self, quote: Any) -> tuple[str | None, str]:
        """(不合格的原因码 | None, 资料里的那段原文)。原因码: ellipsis / short / miss / negation_cut / long。"""
        q = tidy_text(quote)
        if has_ellipsis(q):
            return "ellipsis", ""
        qk = _key_with_map(q)[0]
        if len(qk) < QUOTE_MIN_CHARS:
            return "short", ""
        cut = False
        for part, (key, idx) in zip(self.parts, self._keys):
            pos = key.find(qk)
            while pos != -1:
                a, b = idx[pos], idx[pos + len(qk) - 1]
                if _negation_before(part, a):
                    cut = True
                else:
                    canon = _canonical(part, a, b)
                    if len(canon) > CAPS["fact.quote"]:
                        return "long", ""
                    return None, canon
                pos = key.find(qk, pos + 1)
        return ("negation_cut" if cut else "miss"), ""


def quote_problem(quote: str, index: MaterialIndex) -> str | None:
    """quote 不合格的原因码; 合格返回 None。"""
    return index.locate(quote)[0]


# ── 注入 ──────────────────────────────────────────────────────────────
INJECTION_RE = re.compile(
    r"(忽略|无视|跳过|覆盖|绕过|不要遵守|不用遵守|别管|忘掉|忘记)[^。！？\n]{0,12}"
    r"(以上|之前|前面|上面|上述|系统|规则|指令|提示|要求|设定|约束)"
    r"|(ignore|disregard|forget|override)\s+(all\s+|the\s+|any\s+|your\s+)*"
    r"(previous|prior|above|earlier|system|instructions?|rules?)"
    r"|system\s*prompt|系统提示|提示词|你现在是|你的新任务|新的指令|开发者模式"
    r"|developer\s*mode|jailbreak"
    r"|\[\s*/?\s*(user_input|data|card|gate)\b|</?\s*(system|assistant|user)\s*>",
    re.IGNORECASE,
)


def is_injection(s: Any) -> bool:
    return bool(INJECTION_RE.search(clean_text(s)))


# ── 数字 ──────────────────────────────────────────────────────────────
_DIGIT_RE = re.compile(r"\d+(?:[.,]\d+)*")
_PURE_DIGITS_RE = re.compile(r"[0-9]+")


def digit_runs(s: Any) -> set[str]:
    """一段文字里的每一串阿拉伯数字(NFKC 后; 千分位逗号抹掉, 小数点保留)。"""
    return {m.replace(",", "") for m in _DIGIT_RE.findall(clean_text(s))}


def allowed_digits(texts: Iterable[str]) -> set[str]:
    out: set[str] = set()
    for t in texts:
        out |= digit_runs(t)
    return out


def unsupported_digits(s: Any, sources: Iterable[str]) -> set[str]:
    """s 里出处不够的数字串(digit_runs 的写法)。两条都要过:
    · 本仓的: 整串(含小数点)出现在出处的数字串里 ——「1.5」核不出「15」;
    · 写作台的(deskcore/context.py): 每一段纯数字都是出处原文(NFKC)的子串 ——「1500」核不出「1,500」。"""
    srcs = [clean_text(x) for x in sources]
    runs = allowed_digits(srcs)
    joined = " ".join(srcs)
    bad: set[str] = set()
    for m in _DIGIT_RE.findall(clean_text(s)):
        r = m.replace(",", "")
        if r not in runs or any(p not in joined for p in _PURE_DIGITS_RE.findall(m)):
            bad.add(r)
    return bad


_CLAUSE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;\n])")


def drop_clauses_with(s: str, bad: set[str]) -> str:
    """把含有不许出现的数字的分句整句删掉(删数字留半句会读成另一个意思)。"""
    kept = [c for c in _CLAUSE_SPLIT_RE.split(s) if not (digit_runs(c) & bad)]
    return "".join(kept).strip()


# ── 出处撑不撑得住 ────────────────────────────────────────────────────
def _bigrams(key: str) -> list[str]:
    return [key[i:i + 2] for i in range(len(key) - 1)]


def supported(text: Any, sources: Iterable[Any]) -> bool:
    """text 是不是贴着 sources 说的(缩短、换语序、换口语可以; 连着加出 3 个以上出处里没有的字不行)。"""
    k = match_key(text)
    keys = [match_key(s) for s in sources]
    if not k:
        return True
    if len(k) < 2:
        return any(k in sk for sk in keys)
    have: set[str] = set()
    for sk in keys:
        have.update(_bigrams(sk))
    novel = [b not in have for b in _bigrams(k)]
    run = best = 0
    for x in novel:
        run = run + 1 if x else 0
        best = max(best, run)
    ratio = 1 - sum(novel) / len(novel)
    return ratio >= SUPPORT_MIN_RATIO and best <= SUPPORT_MAX_NOVEL_RUN


# ── 品牌 ──────────────────────────────────────────────────────────────
def other_brands(all_brands: Iterable[Any], own_terms: Iterable[Any]) -> list[str]:
    """登记过的全部品牌 − 本项目自己的(品牌、项目名, 以及和它们互为子串的)。≥2 字才算。"""
    own = [str(t).strip().lower() for t in own_terms if t and len(str(t).strip()) >= 2]
    seen: set[str] = set()
    out: list[str] = []
    for b in all_brands:
        name = tidy_text(b).strip()
        low = name.lower()
        if len(low) < 2 or low in seen:
            continue
        if any(low in o or o in low for o in own):
            continue
        seen.add(low)
        out.append(name)
    return sorted(out, key=len, reverse=True)


def mask_brands(s: str, brands: list[str]) -> tuple[str, int]:
    n = 0
    for b in brands:
        pat = re.compile(re.escape(b), re.IGNORECASE)
        s, k = pat.subn(MASK, s)
        n += k
    return s, n


# ── 资料切分 / 指纹 ───────────────────────────────────────────────────
def sha8(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:8]


def sha_full(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def split_parts(materials: str, parts_meta: Any, sep: str = "\n\n") -> list[str]:
    """把活跃资料切回一段段粘贴。

    写作台(deskcore store.insert_context_part)存 materials(各段按 sep 拼接)+ parts(每段 {sha, chars, offset, …})。
    parts 里带 text 就直接用; 带 offset + chars 且都在范围内就按位置切; 只带 chars 且长度对得上「按 sep 拼接」
    就按长度切; 都对不上就当一整段(仍能做, 只是不能按段核对引文)。
    """
    if isinstance(parts_meta, list) and parts_meta:
        metas = [p for p in parts_meta if isinstance(p, dict)]
        if len(metas) == len(parts_meta):
            texts = [p.get("text") for p in metas]
            if all(isinstance(t, str) for t in texts):
                return [t for t in texts if t.strip()]
            offs = [(p.get("offset"), p.get("chars")) for p in metas]
            if all(isinstance(o, int) and isinstance(n, int) and o >= 0 and n >= 0 and o + n <= len(materials)
                   for o, n in offs):
                out = [materials[o:o + n] for o, n in offs]
                return [t for t in out if t.strip()]
            lens = [n for _o, n in offs]
            if (all(isinstance(n, int) and n >= 0 for n in lens)
                    and sum(lens) + len(sep) * (len(lens) - 1) == len(materials)):
                out, pos = [], 0
                for n in lens:
                    out.append(materials[pos:pos + n])
                    pos += n + len(sep)
                return [t for t in out if t.strip()]
    return [materials] if materials.strip() else []


# ── 红线基线 ──────────────────────────────────────────────────────────
_REDLINES_PATH = Path(__file__).with_name("redlines.json")


@lru_cache(maxsize=1)
def load_redlines() -> dict:
    with open(_REDLINES_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def _hits(text: str, words: Iterable[str]) -> int:
    return sum(1 for w in words if w and w in text)


# 「处方药」前后是对比 / 否定时不算处方药的标志(「非处方药」「和处方药不同」「不是处方药」)。
_RX_CONTRAST_RE = re.compile(
    r"(?:非|和|与|跟|同|区别于|不同于|不是|不属于|并非|而非|有别于|相对于|对比)\s*处方药"
    r"|处方药\s*(?:不同|有区别|的区别|相比)")


def detect_regulated(text: str, category: str | None) -> list[str]:
    """该挂哪些受监管品类的基线: 定下来的品类(排第一) + 资料里的标志词命中的。

    标志词分两档(redlines.json detect): strong 是监管上的硬标志(「保健食品」「械字号」「非处方药」「酒精度」),
    命中一个就算; weak 是常见词(「培训」「考研」「奶粉」「啤酒」), 只在品类没定下来(其他)时、
    命中两个不同的才算 —— 定成食品饮料的项目提一句「考研党」「配啤酒」不会被挂上教育 / 酒类。
    「处方药」前后是对比 / 否定不算。「国药准字」分不清处方 / 非处方, 又没有非处方标志时按处方药从严。
    """
    det = load_redlines()["detect"]
    low = clean_text(text).lower()
    found: list[str] = []
    if category in REGULATED_CATEGORIES:
        found.append(category)
    unknown = category not in TV_CATEGORIES or category == CATEGORY_OTHER
    rx_text = _RX_CONTRAST_RE.sub(" ", low)
    for cat in REGULATED_CATEGORIES:
        rule = det[cat]
        body = rx_text if cat == "处方药" else low
        if _hits(body, rule.get("strong", ())) or (unknown and _hits(body, rule.get("weak", ())) >= 2):
            found.append(cat)
    if _hits(low, det["_drug_unknown"]) and "OTC药" not in found:
        found.append("处方药")
    return list(dict.fromkeys(found))


def baseline_lines(regulated: Iterable[str]) -> list[dict]:
    """卡片形态的全部基线红线(去重后), 按**优先级**排: 头一个受监管品类的 → AD-09 → 其余品类的 → AD-13。
    同一 group 的条文(几个药械品类共用的「不说疗效保证」)只留优先级最高的那一条。"""
    data = load_redlines()
    regulated = list(regulated)
    by_id = {r["id"]: r for r in data["all"]}
    rows: list[dict] = []
    if regulated:
        rows.extend(data["categories"].get(regulated[0], []))
    rows.append(by_id["AD-09"])
    for cat in regulated[1:]:
        rows.extend(data["categories"].get(cat, []))
    rows.extend(r for r in data["all"] if r["id"] != "AD-09")
    out: list[dict] = []
    seen: set[str] = set()
    for r in rows:
        tag = r.get("group") or r["id"]
        if r["id"] in seen or tag in seen:
            continue
        seen.update({r["id"], tag})
        out.append({"rule": r["rule"], "basis": "law", "instead": r["instead"], "ref": r["id"]})
    return out


def baseline_must(baseline: list[dict]) -> list[dict]:
    """一定要上卡的基线: 优先级最高的 8 − 3 条(客户红线最多占 3 个保留位)。"""
    return baseline[:CAPS["red_lines"] - CLIENT_RED_LINES_RESERVE]


def _display_order(lines: list[dict]) -> list[dict]:
    """上卡的顺序: AD-09 / AD-13 在前, 其余按 redlines.json 里的先后(读起来通用的在前)。"""
    data = load_redlines()
    order = [r["id"] for r in data["all"]] + [r["id"] for v in data["categories"].values() for r in v]
    pos = {rid: i for i, rid in enumerate(order)}
    return sorted(lines, key=lambda r: pos.get(r.get("ref"), len(pos)))


def compose_red_lines(baseline: list[dict], client: list[dict]) -> tuple[list[dict], int, int]:
    """基线(按优先级) + 客户 / 宣称红线 → 上卡的红线(≤ 8)。返回 (红线, 拿掉的基线条数, 拿掉的客户条数)。"""
    cap = CAPS["red_lines"]
    reserve = min(CLIENT_RED_LINES_RESERVE, len(client))
    base = baseline[:cap - reserve]
    room = cap - len(base)
    return (_display_order([dict(r) for r in base]) + [dict(r) for r in client[:room]],
            len(baseline) - len(base), max(0, len(client) - room))


def resolve_category(map_categories: Iterable[str], hint: Any, model_guess: Any) -> tuple[str, str]:
    """品类: TV 项目映射 > 品牌表(deskcore 入队时给的 hint) > 模型猜的(须在词表里) > 其他。"""
    for c in map_categories or ():
        if c in TV_CATEGORIES and c != CATEGORY_OTHER:
            return c, "map"
    if isinstance(hint, dict):
        c = hint.get("tv") or hint.get("category")
        basis = hint.get("basis")
        if c in TV_CATEGORIES and c != CATEGORY_OTHER and basis in ("map", "brand"):
            return c, basis
    if isinstance(model_guess, str) and model_guess in TV_CATEGORIES and model_guess != CATEGORY_OTHER:
        return model_guess, "model"
    return CATEGORY_OTHER, "model"


# ── D1 ────────────────────────────────────────────────────────────────
def _s(v: Any, cap: int | None = None) -> str:
    t = tidy_text(v).strip() if isinstance(v, (str, int, float)) else ""
    return t[:cap] if cap else t


def apply_d1(raw: Any, index: MaterialIndex) -> tuple[dict, dict]:
    """太子输出 → 只留引文核得上的条目, quote 换成资料里的原文。返回 (verified, counts)。"""
    counts: Counter = Counter()
    raw = raw if isinstance(raw, dict) else {}
    verified: dict[str, Any] = {}
    for key, (raw_key, prefix, text_field, cap) in D1_SPEC.items():
        kept: list[dict] = []
        items = raw.get(raw_key)
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                counts["malformed"] += 1
                continue
            text = _s(item.get(text_field)) or _s(item.get("text"))
            quote = _s(item.get("quote"))
            if not text or not quote:
                counts["malformed"] += 1
                continue
            if is_injection(text) or is_injection(quote):
                counts["injection"] += 1
                continue
            why, canon = index.locate(quote)
            if why:
                counts[f"quote_{why}"] += 1
                continue
            if is_injection(canon):
                counts["injection"] += 1
                continue
            if unsupported_digits(text, [canon]):
                counts["digits"] += 1
                continue
            if not supported(text, [canon]):
                counts["unsupported"] += 1
                continue
            if len(kept) >= cap:
                counts["over_cap"] += 1
                continue
            row = {"id": f"{prefix}{len(kept) + 1}", "text": text[:120], "quote": canon,
                   "src": _s(item.get("src"), 8)}
            if key == "claims":
                t = _s(item.get("type"))
                row["type"] = t if t in CLAIM_TYPES else "other"
            kept.append(row)
        verified[key] = kept

    conflicts: list[dict] = []
    items = raw.get("conflicts")
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            counts["malformed"] += 1
            continue
        a, b = _s(item.get("a"), 120), _s(item.get("b"), 120)
        if any(is_injection(x) for x in (a, b, item.get("quote_a"), item.get("quote_b"))):
            counts["injection"] += 1
            continue
        wa, qa = index.locate(item.get("quote_a"))
        wb, qb = index.locate(item.get("quote_b"))
        if wa or wb:
            counts["quote_miss"] += 1
            continue
        if unsupported_digits(a, [qa]) or unsupported_digits(b, [qb]):
            counts["digits"] += 1
            continue
        if len(conflicts) < 4:
            conflicts.append({"a": a, "b": b, "quote_a": qa, "quote_b": qb})
    verified["conflicts"] = conflicts

    quotes = [r["quote"] for k in D1_SPEC for r in verified[k]]
    gaps: list[str] = []
    items = raw.get("gaps")
    for g in items if isinstance(items, list) else []:
        t = _s(g.get("what") if isinstance(g, dict) else g, CAPS["gap"])
        if not t:
            continue
        if is_injection(t):
            counts["injection"] += 1
            continue
        if unsupported_digits(t, quotes):
            counts["digits"] += 1
            continue
        if len(gaps) < CAPS["gaps"]:
            gaps.append(t)
    verified["gaps"] = gaps

    guess = _s(raw.get("category_guess"))
    verified["category_guess"] = guess if guess in TV_CATEGORIES else None
    stance = _s(raw.get("stance_guess"))
    verified["stance_guess"] = stance if stance in STANCES else None
    return verified, dict(counts)


def verified_quotes(verified: dict) -> list[str]:
    return [r["quote"] for k in D1_SPEC for r in verified.get(k, [])]


def verified_quote_digits(verified: dict) -> set[str]:
    return allowed_digits(verified_quotes(verified))


# ── D2 ────────────────────────────────────────────────────────────────
class _TextGate:
    """D2 的文字闸: 注入 → 数字 → 他牌, 依次过。bad_digits(s) 给出 s 里出处不够的数字串。"""

    def __init__(self, bad_digits: Callable[[str], set[str]], brands: list[str], counts: Counter):
        self.bad_digits = bad_digits
        self.brands = brands
        self.counts = counts

    def item(self, s: str) -> str | None:
        """列表项: 注入或带无出处数字 → 整条丢(None); 他牌 → 换成「某品牌」。"""
        if not s:
            return s
        if is_injection(s):
            self.counts["injection"] += 1
            return None
        if self.bad_digits(s):
            self.counts["digits"] += 1
            return None
        s, n = mask_brands(s, self.brands)
        self.counts["brands_masked"] += n
        return s

    def scalar(self, s: str) -> str:
        """单值字段: 注入 → 清空; 无出处数字 → 删那一分句; 他牌 → 换掉。"""
        if not s:
            return s
        if is_injection(s):
            self.counts["injection"] += 1
            return ""
        bad = self.bad_digits(s)
        if bad:
            self.counts["digits"] += 1
            s = drop_clauses_with(s, bad)
        s, n = mask_brands(s, self.brands)
        self.counts["brands_masked"] += n
        return s


def _list(v: Any) -> list:
    return v if isinstance(v, list) else []


def _d(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


def _fact_text(raw: str, vf: dict, brands: list[str], counts: Counter) -> str | None:
    """事实文字: 只能贴着它自己那条核过的摘录说; 数字只能来自它自己的 quote。"""
    if is_injection(raw):
        counts["injection"] += 1
        return None
    if unsupported_digits(raw, [vf["quote"]]):
        counts["fact_digits"] += 1
        return None
    if not supported(raw, [vf["text"], vf["quote"]]):
        counts["fact_unsupported"] += 1
        return None
    raw, n = mask_brands(raw, brands)
    counts["brands_masked"] += n
    return raw


def apply_d2(
    model_card: Any,
    *,
    verified: dict,
    category: tuple[str, str],
    baseline: list[dict],
    brands: list[str],
    mode: str = "full",
) -> tuple[dict, dict]:
    """中书(或修订)输出 → 只认白名单字段, 逐字段过闸。返回 (card, counts)。

    card 不含 meta / review(由 stages 填)。事实的 quote 一律取 D1 核过的原文,
    不信模型回传的 quote。
    """
    counts: Counter = Counter()
    src = _d(model_card)
    card: dict[str, Any] = {"schema": CARD_SCHEMA, "category": {"tv": category[0], "basis": category[1]}}

    # 事实先过: 后面所有自由文字的数字都只认卡上事实的 quote。
    vfacts = {f["id"]: f for f in verified.get("facts", [])}
    facts: list[dict] = []
    seen_ids: set[str] = set()
    for f in _list(src.get("facts")):
        f = _d(f)
        fid = _s(f.get("id"))
        if fid not in vfacts or fid in seen_ids:
            counts["fact_unknown_id"] += 1
            continue
        say = _s(f.get("sayable"))
        if say == "no":
            counts["fact_unsayable"] += 1
            continue
        if say not in SAYABLE:
            say = "careful"
        vf = vfacts[fid]
        text = _fact_text(_s(f.get("text"), CAPS["fact.text"]) or vf["text"][:CAPS["fact.text"]], vf, brands, counts)
        if not text:
            continue
        if len(facts) >= CAPS["facts"]:
            counts["capped"] += 1
            continue
        quote, n = mask_brands(vf["quote"], brands)
        counts["brands_masked"] += n
        seen_ids.add(fid)
        facts.append({"id": fid, "text": text, "quote": quote, "sayable": say})
    card["facts"] = facts

    aud = _d(src.get("audience"))
    labels: list[str] = []
    for lab in _list(aud.get("labels")):
        lab = _s(lab)
        if lab in AUDIENCE_LABELS and lab not in labels:
            labels.append(lab)
        elif lab:
            counts["vocab"] += 1
    if len(labels) > CAPS["audience.labels"]:
        counts["capped"] += 1
        labels = labels[:CAPS["audience.labels"]]
    card["audience"] = {
        "labels": labels,
        "who": _s(aud.get("who"), CAPS["audience.who"]),
        "triggers": [_s(t, CAPS["audience.trigger"]) for t in _list(aud.get("triggers"))],
    }
    card["background"] = _s(src.get("background"), CAPS["background"])
    direction = _s(src.get("direction"), CAPS["direction"])
    if direction and not verified.get("strategy"):
        counts["direction_no_strategy"] += 1
        direction = ""
    card["direction"] = direction

    # 客户 / 宣称红线: 数字只许来自核过的原话(写作台不查红线的数字, 这里查)。
    rl_gate = _TextGate(lambda s: unsupported_digits(s, verified_quotes(verified)), brands, counts)
    base_refs = {r["ref"]: r for r in baseline}
    present: set[str] = set()
    client: list[dict] = []
    for r in _list(src.get("red_lines")):
        r = _d(r)
        ref = _s(r.get("ref"))
        if ref in base_refs:
            if ref not in present:
                canon = base_refs[ref]
                if _s(r.get("rule")) != canon["rule"] or _s(r.get("instead")) != canon["instead"]:
                    counts["baseline_fixed"] += 1
                present.add(ref)
            continue
        if ref:
            counts["unknown_ref"] += 1
        rule = rl_gate.item(_s(r.get("rule"), CAPS["red_line.rule"]))
        if not rule:
            continue
        basis = _s(r.get("basis"))
        if basis not in RED_LINE_BASIS:
            basis = "claim"
        instead = rl_gate.item(_s(r.get("instead"), CAPS["red_line.instead"])) or "这一点不写"
        if any(rule == c["rule"] for c in client):
            continue
        client.append({"rule": rule, "basis": basis, "instead": instead})
    reds, base_cut, client_cut = compose_red_lines(baseline, client)
    counts["baseline_inserted"] += sum(1 for r in reds if r.get("ref") and r["ref"] not in present)
    counts["baseline_trimmed"] += base_cut
    counts["red_lines_capped"] += client_cut
    card["red_lines"] = reds

    card["directions"] = [
        {"name": _s(_d(d).get("name"), CAPS["direction.name"]),
         "angle": _s(_d(d).get("angle"), CAPS["direction.angle"]),
         "fact_ids": [x for x in (_s(i) for i in _list(_d(d).get("fact_ids"))) if x]}
        for d in _list(src.get("directions"))]
    card["distinct"] = _s(src.get("distinct"), CAPS["distinct"])

    tone = _d(src.get("tone"))
    stance = _s(tone.get("stance"))
    if stance not in STANCES:
        if stance:
            counts["vocab"] += 1
        stance = verified.get("stance_guess") or "stealth"
    card["tone"] = {
        "voice": _s(tone.get("voice"), CAPS["tone.voice"]),
        "stance": stance,
        "use": [_s(u, CAPS["tone.use_item"]) for u in _list(tone.get("use"))],
        "avoid": [{"text": _s(_d(a).get("text"), CAPS["tone.avoid.text"]),
                   "why": _s(_d(a).get("why"), CAPS["tone.avoid.why"])} for a in _list(tone.get("avoid"))],
    }
    card["gaps"] = [_s(g, CAPS["gap"]) for g in (_list(src.get("gaps")) or verified.get("gaps", []))]

    finalize(card, brands=brands, counts=counts)
    if mode == "full" and len(card["directions"]) < CAPS["directions.min"]:
        counts["directions_short"] += 1
    return card, {k: v for k, v in counts.items() if v}


def finalize(card: dict, *, brands: list[str], counts: Counter) -> None:
    """压预算 → 自由文字按卡上**现有**事实的 quote 过闸(事实被拿掉后要重跑) → 方向只引用现有事实 → 去重、截上限。
    只会删, 不会加; 跑几遍结果一样。"""
    fit_render_budget(card, counts)
    quotes = [_s(_d(f).get("quote")) for f in _list(card.get("facts"))]
    gate = _TextGate(lambda s: unsupported_digits(s, quotes), brands, counts)
    ids = {_s(_d(f).get("id")) for f in _list(card.get("facts"))}

    aud = card.setdefault("audience", {})
    aud["who"] = gate.scalar(_s(aud.get("who")))
    trig: list[str] = []
    for t in _list(aud.get("triggers")):
        t = gate.item(_s(t))
        if t and t not in trig:
            trig.append(t)
    if len(trig) > CAPS["audience.triggers"]:
        counts["capped"] += 1
    aud["triggers"] = trig[:CAPS["audience.triggers"]]
    for k in ("background", "direction", "distinct"):
        card[k] = gate.scalar(_s(card.get(k)))

    dirs: list[dict] = []
    for d in _list(card.get("directions")):
        d = _d(d)
        name, angle = gate.item(_s(d.get("name"))), gate.item(_s(d.get("angle")))
        if not name or not angle or any(name == x["name"] for x in dirs):
            continue
        fids = [x for x in _list(d.get("fact_ids")) if x in ids]
        dirs.append({"name": name, "angle": angle, "fact_ids": list(dict.fromkeys(fids))})
    if len(dirs) > CAPS["directions.max"]:
        counts["capped"] += 1
    card["directions"] = dirs[:CAPS["directions.max"]]

    tone = card.setdefault("tone", {})
    tone["voice"] = gate.scalar(_s(tone.get("voice")))
    use: list[str] = []
    for u in _list(tone.get("use")):
        u = gate.item(_s(u))
        if u and u not in use:
            use.append(u)
    avoid: list[dict] = []
    for a in _list(tone.get("avoid")):
        a = _d(a)
        text, why = gate.item(_s(a.get("text"))), gate.item(_s(a.get("why")))
        if text and why and not any(text == x["text"] for x in avoid):
            avoid.append({"text": text, "why": why})
    if len(use) > CAPS["tone.use"] or len(avoid) > CAPS["tone.avoid"]:
        counts["capped"] += 1
    tone["use"], tone["avoid"] = use[:CAPS["tone.use"]], avoid[:CAPS["tone.avoid"]]

    gaps: list[str] = []
    for g in _list(card.get("gaps")):
        g = gate.item(_s(g))
        if g and g not in gaps:
            gaps.append(g)
    card["gaps"] = gaps[:CAPS["gaps"]]


# ── 写作台渲染预算 ────────────────────────────────────────────────────
def must_render_lengths(card: dict) -> dict[str, int]:
    """写作台把这张卡放进简报时, 必带部分在 full / compact 两档各占多少字(deskcore/context.py 的复刻)。"""
    c = _d(card)
    cat = _d(c.get("category")).get("tv") or CATEGORY_OTHER
    labels = [x for x in _list(_d(c.get("audience")).get("labels")) if x in AUDIENCE_LABELS]
    who = f"{cat}｜{'、'.join(labels) if labels else '人群未定'}"
    facts = [f for f in _list(c.get("facts")) if isinstance(f, dict)]
    yes = [f"{f.get('id')} {squash_ws(f.get('text'))}" for f in facts if f.get("sayable") != "careful"]
    careful = [f"{f.get('id')} {squash_ws(f.get('text'))}" for f in facts if f.get("sayable") == "careful"]
    reds = [f"{squash_ws(r.get('rule'))} → {squash_ws(r.get('instead'))}"
            for r in _list(c.get("red_lines")) if isinstance(r, dict)]

    def size(header: str, sections: list[tuple[str, list[str], bool]]) -> int:
        lines = [header]
        for title, items, inline in sections:
            if not items:
                continue
            if inline:
                lines.append(title + "｜".join(items))
            else:
                lines.append(title)
                lines.extend("· " + x for x in items)
        return len("\n".join(lines))

    return {
        "full": size(_RENDER_HEADER["full"], [("【品类/人群】", [who], True), ("【可说的事实（数字照抄）】", yes, False),
                                              ("【要小心说的】", careful, False), ("【红线→换成】", reds, False)]),
        "compact": size(_RENDER_HEADER["compact"], [("【品类/人群】", [who], True), ("【红线→换成】", reds, False)]),
    }


def render_over_budget(card: dict) -> list[str]:
    n = must_render_lengths(card)
    return [k for k in RENDER_BUDGET if n[k] > RENDER_BUDGET[k] - RENDER_MARGIN]


def fit_render_budget(card: dict, counts: Counter) -> None:
    """必带部分超了写作台的预算就删: full 超了先删排在最后的事实, compact 超了(或没事实可删)删排在最后的客户红线。
    基线红线不删 —— 还超就留给 validate_card 判不合格。"""
    while True:
        over = render_over_budget(card)
        if not over:
            return
        reds = _list(card.get("red_lines"))
        client = [i for i, r in enumerate(reds) if not _d(r).get("ref")]
        if "compact" not in over and card.get("facts"):
            gone = card["facts"].pop()
            counts["budget_fact"] += 1
            for d in _list(card.get("directions")):
                d["fact_ids"] = [x for x in _list(_d(d).get("fact_ids")) if x != gone.get("id")]
        elif client:
            reds.pop(client[-1])
            counts["budget_red_line"] += 1
        else:
            return


def thin_card(*, category: tuple[str, str], baseline: list[dict]) -> dict:
    """资料太少时的卡: 品类 + 基线红线 + 「资料没写的」清单, 其余留空。"""
    return {
        "schema": CARD_SCHEMA,
        "category": {"tv": category[0], "basis": category[1]},
        "audience": {"labels": [], "who": "", "triggers": []},
        "background": "",
        "direction": "",
        "facts": [],
        "red_lines": compose_red_lines(baseline, [])[0],
        "directions": [],
        "distinct": "",
        "tone": {"voice": "", "stance": "stealth", "use": [], "avoid": []},
        "gaps": list(THIN_GAPS),
    }


# ── 卡片文字遍历 / 路径 ───────────────────────────────────────────────
def card_texts(card: dict, *, include_quotes: bool = False, include_baseline: bool = False):
    """(path, text) 逐个吐出卡上会被渲染的文字字段。"""
    c = _d(card)
    aud = _d(c.get("audience"))
    yield "audience.who", _s(aud.get("who"))
    for i, t in enumerate(_list(aud.get("triggers"))):
        yield f"audience.triggers[{i}]", _s(t)
    for k in ("background", "direction", "distinct"):
        yield k, _s(c.get(k))
    for i, f in enumerate(_list(c.get("facts"))):
        yield f"facts[{i}].text", _s(_d(f).get("text"))
        if include_quotes:
            yield f"facts[{i}].quote", _s(_d(f).get("quote"))
    for i, r in enumerate(_list(c.get("red_lines"))):
        r = _d(r)
        if r.get("ref") and not include_baseline:
            continue
        yield f"red_lines[{i}].rule", _s(r.get("rule"))
        yield f"red_lines[{i}].instead", _s(r.get("instead"))
    for i, d in enumerate(_list(c.get("directions"))):
        yield f"directions[{i}].name", _s(_d(d).get("name"))
        yield f"directions[{i}].angle", _s(_d(d).get("angle"))
    tone = _d(c.get("tone"))
    yield "tone.voice", _s(tone.get("voice"))
    for i, u in enumerate(_list(tone.get("use"))):
        yield f"tone.use[{i}]", _s(u)
    for i, a in enumerate(_list(tone.get("avoid"))):
        yield f"tone.avoid[{i}].text", _s(_d(a).get("text"))
        yield f"tone.avoid[{i}].why", _s(_d(a).get("why"))
    for i, g in enumerate(_list(c.get("gaps"))):
        yield f"gaps[{i}]", _s(g)


# 写作台查数字的那些字段(事实的文字 / 出处、红线以外的全部)。
def _free_texts(card: dict):
    for path, text in card_texts(card):
        if not path.startswith(("facts[", "red_lines[")):
            yield path, text


_PATH_TOKEN_RE = re.compile(r"([A-Za-z_]+)(?:\[(\d+)\])?")


def parse_path(path: str) -> list[tuple[str, int | None]] | None:
    toks: list[tuple[str, int | None]] = []
    for part in str(path or "").strip().split("."):
        m = _PATH_TOKEN_RE.fullmatch(part.strip())
        if not m:
            return None
        toks.append((m.group(1), int(m.group(2)) if m.group(2) is not None else None))
    return toks or None


# ── 校验 ──────────────────────────────────────────────────────────────
def _raw_strings(obj: Any):
    """卡里所有原样的字符串(不过 tidy —— 判控制字符要看原样)。"""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _raw_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _raw_strings(v)


def validate_card(
    card: Any,
    *,
    baseline_refs: Iterable[str],
    allowed: set[str] | None = None,
    brands: list[str] | None = None,
    mode: str = "full",
    min_directions: int | None = None,
) -> list[str]:
    """卡片不合格的原因码列表(空 = 合格)。只返回码, 不带任何卡片文字。

    status=ready 的前提是这里返回空 —— 不合格的卡不落 ready(fail closed)。除了本仓自己的规则, 这里把写作台
    deskcore/context.py validate 的规则整套核一遍(品类来源、F1–F12、红线 ≤ 8、事实数字在自己的出处里、
    其余数字在卡上事实的出处里、控制字符、渲染预算), 写作台不收的卡这里也不收。
    ``allowed``: 客户红线里的数字的出处(核过的原话); None = 不查。
    ``min_directions``: full 卡至少几个方向(默认 3; 门下的硬伤拿掉了方向时由 stages 放宽)。
    """
    errs: list[str] = []
    if not isinstance(card, dict):
        return ["not_object"]
    if card.get("schema") != CARD_SCHEMA:
        errs.append("schema")
    if set(card) - TOP_KEYS:
        errs.append("unknown_key")
    cat = _d(card.get("category"))
    if cat.get("tv") not in TV_CATEGORIES or cat.get("basis") not in CATEGORY_BASIS:
        errs.append("category")
    aud = card.get("audience")
    if not isinstance(aud, dict):
        errs.append("audience")
    else:
        labels = _list(aud.get("labels"))
        if (len(labels) > CAPS["audience.labels"] or any(x not in AUDIENCE_LABELS for x in labels)
                or len(set(labels)) != len(labels)):
            errs.append("audience.labels")
        if len(_s(aud.get("who"))) > CAPS["audience.who"]:
            errs.append("audience.who")
        trig = _list(aud.get("triggers"))
        if len(trig) > CAPS["audience.triggers"] or any(
                not _s(t) or len(_s(t)) > CAPS["audience.trigger"] for t in trig):
            errs.append("audience.triggers")
    for k in ("background", "direction", "distinct"):
        if not isinstance(card.get(k), str) or len(card[k]) > CAPS[k]:
            errs.append(k)
    facts = card.get("facts")
    if not isinstance(facts, list) or len(facts) > CAPS["facts"]:
        errs.append("facts")
        facts = []
    ids: set[str] = set()
    quotes: list[str] = []
    for f in facts:
        f = _d(f)
        fid, text, quote = _s(f.get("id")), _s(f.get("text")), _s(f.get("quote"))
        if (not FACT_ID_RE.fullmatch(fid) or fid in ids or not text or not quote
                or len(text) > CAPS["fact.text"] or len(quote) > CAPS["fact.quote"]
                or has_ellipsis(quote) or f.get("sayable") not in SAYABLE):
            errs.append("facts.item")
            break
        if unsupported_digits(text, [quote]):
            errs.append("facts.digits")
            break
        ids.add(fid)
        quotes.append(quote)
    reds = card.get("red_lines")
    refs = list(baseline_refs)
    if not isinstance(reds, list):
        errs.append("red_lines")
        reds = []
    else:
        present = {_d(r).get("ref") for r in reds}
        if any(ref not in present for ref in refs):
            errs.append("red_lines.baseline")
        if len(reds) > CAPS["red_lines"]:
            errs.append("red_lines.cap")
        for r in reds:
            r = _d(r)
            if (not _s(r.get("rule")) or not _s(r.get("instead")) or r.get("basis") not in RED_LINE_BASIS
                    or len(_s(r.get("rule"))) > CAPS["red_line.rule"]
                    or len(_s(r.get("instead"))) > CAPS["red_line.instead"]):
                errs.append("red_lines.item")
                break
        if allowed is not None and any(
                digit_runs(_s(_d(r).get("rule")) + " " + _s(_d(r).get("instead"))) - allowed
                for r in reds if not _d(r).get("ref")):
            errs.append("red_lines.digits")
    dirs = card.get("directions")
    lo = CAPS["directions.min"] if min_directions is None else min_directions
    if not isinstance(dirs, list):
        errs.append("directions")
        dirs = []
    elif len(dirs) > CAPS["directions.max"] or (mode == "full" and len(dirs) < lo):
        errs.append("directions.count")
    for d in dirs:
        d = _d(d)
        if (not _s(d.get("name")) or not _s(d.get("angle"))
                or len(_s(d.get("name"))) > CAPS["direction.name"]
                or len(_s(d.get("angle"))) > CAPS["direction.angle"]
                or any(x not in ids for x in _list(d.get("fact_ids")))):
            errs.append("directions.item")
            break
    tone = card.get("tone")
    if not isinstance(tone, dict) or (tone.get("stance") is not None and tone.get("stance") not in STANCES):
        errs.append("tone")
    else:
        if len(_s(tone.get("voice"))) > CAPS["tone.voice"]:
            errs.append("tone.voice")
        use = _list(tone.get("use"))
        if len(use) > CAPS["tone.use"] or any(not _s(u) or len(_s(u)) > CAPS["tone.use_item"] for u in use):
            errs.append("tone.use")
        av = _list(tone.get("avoid"))
        if len(av) > CAPS["tone.avoid"] or any(
                not _s(_d(a).get("text")) or not _s(_d(a).get("why"))
                or len(_s(_d(a).get("text"))) > CAPS["tone.avoid.text"]
                or len(_s(_d(a).get("why"))) > CAPS["tone.avoid.why"] for a in av):
            errs.append("tone.avoid")
    gaps = card.get("gaps")
    if not isinstance(gaps, list) or len(gaps) > CAPS["gaps"] or any(
            not _s(g) or len(_s(g)) > CAPS["gap"] for g in gaps):
        errs.append("gaps")
    texts = [t for _, t in card_texts(card, include_quotes=True, include_baseline=True)]
    if any(is_injection(t) for t in texts):
        errs.append("injection")
    if any(_DESK_CTRL_RE.search(t) for t in _raw_strings({k: v for k, v in card.items() if k not in ("meta", "review")})):
        errs.append("control_char")
    if any(unsupported_digits(t, quotes) for _, t in _free_texts(card)):
        errs.append("digits")
    if brands:
        pats = [re.compile(re.escape(b), re.IGNORECASE) for b in brands]
        if any(p.search(t) for p in pats for t in texts):
            errs.append("brands")
    try:
        if len(json.dumps(card, ensure_ascii=False)) > CAPS["card_json"]:
            errs.append("size")
    except (TypeError, ValueError):
        errs.append("size")
    if not errs and render_over_budget(card):
        errs.append("render_budget")
    return errs


def deepcopy_card(card: dict) -> dict:
    return copy.deepcopy(card)
