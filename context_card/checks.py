"""背景卡的确定性闸门(D1 / D2)与卡片校验。纯函数: 不联网、不碰库、不打日志。

为什么闸门在代码里而不是交给门下省: 引文是不是资料原话、数字有没有出处、
有没有别家品牌、有没有注入指令 —— 这些是能判定的事, 判定就不该有方差。
门下省只审「判断」(忠不忠于原意、方向是不是团队的方向、能不能执行)。

D1(太子之后):
  · quote 必须能在某一段资料里找到。比对键抹平空白、标点和全半角, 但**保留**数字和改了就变意思的符号
    (小数点、% ‰ < > ≤ ≥、正负号、范围号、数字之间的 , : /)——「15mg」核不出「1.5mg」,「<1%」核不出「>1%」。
    数字两头要完整: 从数字中间开始或在数字中间结束的引文不收(「119元」截成「19元」、「15mg」截成「1」)。
  · 找到以后存进卡的是**资料里那一段原文**(规范空白), 不是模型抄的样子。
  · ≥6 字、≤120 字、不带省略号; 紧挨在前面的不是否定词(「不能治愈」不许截成「能治愈」)。
  · 摘录文字里的数字(阿拉伯数字整串、中文数字整串、带单位的量)必须在它自己的 quote 里, 旁边的比较号 / 负号 / % 也不能
    明摆着对不上(「<1%」不能写成「>1%」, 自由文字按卡上事实的 quote 同样核; 见 unsupported_marks); 文字要被 quote
    撑得住(字二元组重合度), 也不能把 quote 的否定去掉或加上; 命中注入的整条丢。
  · 定品类。
D2(中书之后, 修订之后再跑一次):
  · schema / 词表 / 字数上限; 事实 id 必须存在; 出处里带别家品牌的事实整条丢(出处要是资料原文, 不能遮)。
  · 事实文字: 数字必须在**它自己的** quote 里, 文字要被它自己那条核过的摘录撑得住, 否则整条丢。
  · 策略方向: 每一句都要贴着团队的策略原话(或写手给的方向)说, 贴不上的句子删掉。
  · 其余文字(背景、方向、人群、调性、资料没写的、红线的「换成」): 每串数字、每个带单位的量都必须出现在
    卡上事实的 quote 里(写作台 deskcore/context.py 的同一条规则); 客户红线的条文里的数字必须出现在核过的原话里。
  · 别家品牌换成「某品牌」。
  · 基线红线按优先级放, 给客户自己的红线留 3 个位置, 总数 ≤ 8; 必带部分(品类/人群 + 事实 + 红线)压进写作台的渲染预算。
validate_card 再整张核一遍, 最后调写作台 deskcore/context.py 的 validate 本身(desk_contract 里的原样副本):
写作台不收的卡, 这里也不落 ready。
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
from context_card.desk_contract import context as desk
from context_card.desk_contract import vocab as desk_vocab

# ── 闭集 ──────────────────────────────────────────────────────────────
# 品类: TV 统一词表 14 值(本仓 config 里已有一份, tests/test_jev_shadow.py 钉着)。
TV_CATEGORIES: tuple[str, ...] = tuple(JUDGE_TV_CATEGORIES)
CATEGORY_OTHER = "其他"
# 人群: TV 受控词表 v0.2 §8 target_audience 去掉「通用」(卡上的人群标签只给具体人群)。
AUDIENCE_LABELS: tuple[str, ...] = tuple(a for a in desk_vocab.TARGET_AUDIENCES if a != "通用")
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
# 客户红线的「换成」没写或过不了闸时用这句(不带数字, 写作台的数字闸怎么核都过)。
RED_LINE_FALLBACK = "这一点不写"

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
# 策略方向是把几条策略原话串起来说, 放宽一点; 仍按句核, 贴不上的那一句删掉。
DIRECTION_MIN_RATIO = 0.5
DIRECTION_MAX_NOVEL_RUN = 4

# ── 写作台渲染预算 ──
# 用写作台自己的 _assemble(desk_contract 里的原样副本)量必带部分: full = 品类/人群 + 全部事实 + 全部红线;
# compact = 品类/人群 + 前 5 条事实 + 全部红线。写作台 validate 量预算时用 v999 / 12-31, 这里一样。
# 留 RENDER_MARGIN 字的余量: 写作台改了表头 / 段落格式、这边还没重新拷副本时, 卡仍放得下。
RENDER_BUDGET: dict[str, int] = {"full": desk.CAPS[desk.FULL], "compact": desk.CAPS[desk.COMPACT]}
RENDER_MARGIN = 30
COMPACT_FACTS = desk.COMPACT_MAX_FACTS


# ── 规范化 ────────────────────────────────────────────────────────────
# 卡上的字原样进简报, 下面这几类字符在那里只会藏东西, 写作台按 Unicode 类别判(deskcore/context.py
# _BAD_CATEGORIES): 控制字符(制表、换行除外)、格式字符(零宽 / 方向覆盖 / BOM / 软连字符…)、行和段分隔符、
# 私用区和代理码位。本仓在入口就按同一组类别清掉(行 / 段分隔符和 NEL 换成换行)。
_BAD_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp", "Co", "Cs"})
_OK_CONTROLS = frozenset("\t\n")
_LINE_SEP_RE = re.compile(r"[\u2028\u2029\x85]")
_FENCE_TOKEN_RE = re.compile(r"\[\s*(/?)\s*(USER_INPUT|DATA|CARD|GATE)\b", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")


def bad_char(value: str) -> bool:
    """有没有写作台判成 control_char 的字符(按类别)。"""
    return any(unicodedata.category(ch) in _BAD_CATEGORIES and ch not in "\t\n\r" for ch in value)


def tidy_text(s: Any) -> str:
    """统一换行 + 去掉控制 / 格式 / 私用区字符(含零宽、方向覆盖、软连字符), 行 / 段分隔符换成换行, 不改字形。
    存进卡、发给模型的文字用它 —— 中文的全角标点原样保留。"""
    if s is None:
        return ""
    t = str(s).replace("\r\n", "\n").replace("\r", "\n")
    t = _LINE_SEP_RE.sub("\n", t)
    if t.isascii() and t.isprintable():
        return t
    return "".join(ch for ch in t if ch in _OK_CONTROLS or unicodedata.category(ch) not in _BAD_CATEGORIES)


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


# 引文在数字中间开始或结束(「119元」截成「19元」、「15mg」截成「1」、「19.9」截成「19」或「9.9」)也不收。
# 比对键里紧挨在引文**前面**的是这些(或数字), 引文开头的数字就被截了: 小数点、千分位、比例 / 时刻 / 分数号、范围号、
# 负号、乘号, 以及比较号和正负号(「<1%」截成「1%」把意思说反)。
_NUM_CUT_BEFORE = frozenset(".,:/~-×") | frozenset("<>≤≥≦≧≮≯±≈")
# 紧挨在引文**后面**的是这些(或数字), 引文结尾的数字就被截了: 小数点、千分位、比例 / 时刻 / 分数号、范围号、乘号,
# 以及百分号 / 千分号(「98%」截成「98」)。
_NUM_CUT_AFTER = frozenset(".,:/~×") | frozenset("%‰‱")


def _number_cut(qk: str, key: str, pos: int) -> bool:
    """比对键 key 里 [pos, pos+len(qk)) 这一段, 头或尾是不是落在一个数的中间。"""
    end = pos + len(qk)
    if qk[0].isdigit() and pos > 0 and (key[pos - 1].isdigit() or key[pos - 1] in _NUM_CUT_BEFORE):
        return True
    return qk[-1].isdigit() and end < len(key) and (key[end].isdigit() or key[end] in _NUM_CUT_AFTER)


class MaterialIndex:
    """一版资料的比对索引: 每段一个比对键 + 回原文的下标。引文只在一段之内找(不许跨段拼)。"""

    def __init__(self, parts: Iterable[str]):
        self.parts = [tidy_text(p) for p in parts]
        self._keys: list[tuple[str, list[int]]] = [_key_with_map(p) for p in self.parts]

    def locate(self, quote: Any) -> tuple[str | None, str]:
        """(不合格的原因码 | None, 资料里的那段原文)。原因码: ellipsis / short / miss / number_cut /
        negation_cut / long。同一段话在资料里出现几次, 一处不合格就接着找下一处。"""
        q = tidy_text(quote)
        if has_ellipsis(q):
            return "ellipsis", ""
        qk = _key_with_map(q)[0]
        if len(qk) < QUOTE_MIN_CHARS:
            return "short", ""
        why = "miss"
        for part, (key, idx) in zip(self.parts, self._keys):
            pos = key.find(qk)
            while pos != -1:
                a, b = idx[pos], idx[pos + len(qk) - 1]
                if _number_cut(qk, key, pos):
                    why = "number_cut"
                elif _negation_before(part, a):
                    if why == "miss":
                        why = "negation_cut"
                else:
                    canon = _canonical(part, a, b)
                    if len(canon) > CAPS["fact.quote"]:
                        return "long", ""
                    return None, canon
                pos = key.find(qk, pos + 1)
        return why, ""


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
    """本仓的注入正则, 或写作台判成 suspect 的元指令(写作台的判法更宽: 换了动词的「抛开 / 撇开 / 不理会…以上…规则」、
    中间插空白的「忽 略 以 上」、new instructions)。两边任一命中都算 —— 写作台会把这种卡整张判不合格,
    这里在闸门上就把那一条拿掉。"""
    if s is None:
        return False
    raw = str(s)
    return bool(INJECTION_RE.search(clean_text(raw))) or desk._suspect(raw)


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
    · 写作台的(deskcore/context.py _digit_runs): 每一段纯数字都**整串**是出处里的一段纯数字 ——
      「3」核不出「30」,「1500」核不出「1,500」,「1,500」也核不出「1500」。"""
    srcs = [clean_text(x) for x in sources]
    runs = allowed_digits(srcs)
    pure: set[str] = set()
    for x in srcs:
        pure.update(_PURE_DIGITS_RE.findall(x))
    bad: set[str] = set()
    for m in _DIGIT_RE.findall(clean_text(s)):
        r = m.replace(",", "")
        if r not in runs or any(p not in pure for p in _PURE_DIGITS_RE.findall(m)):
            bad.add(r)
    return bad


def quantities(s: Any) -> set[tuple[int, str]]:
    """带单位的量 {(数, 单位)}: 成 / 倍 / 折 / 个百分点 / %; 中文数字和阿拉伯数字折成同一个数
    (「九成」=「9成」,「百分之九十」=「90%」)。就是写作台的 _quantities。"""
    return desk._quantities(str(s or ""))


# 中文数字(整串)。事实和摘录的文字里, 每一串都要整串出现在它自己的 quote 里 ——「两次」改成「三次」、
# 「九成」改成「八成」、「三十天」截成「三天」都核不上。资料用阿拉伯数字、文字改写成中文数字的也不收(从严)。
_CN_RUN_RE = re.compile(r"[零〇一二两三四五六七八九十百千万亿半]+")


def cn_runs(s: Any) -> set[str]:
    return set(_CN_RUN_RE.findall(clean_text(s)))


# 数旁边的符号(Codex 12-02)。「<1%」改成「>1%」、「-5℃」改成「5℃」、「1%」改成「1‰」: 数字串和带单位的量都还在出处里,
# 意思变了。只核紧挨着数的这几样, 而且只在「明摆着对不上」时拒(两轮复审: 猜文字的方向既漏又误删):
#   · 比较号 < > ≤ ≥ ±(和数之间可以隔空白和货币号): 文字里写了比较号, 出处里同一个数要有同方向的号或常见说法;
#     出处有号、文字没写(「<1%」写成「1%」)算少说了, 不拒; 两边都是收录的说法而方向相反(「低于」→「超过」)拒;
#     没收录的说法(「高达」「未满」「封顶」)不比, 交给门下复核。说法前面紧挨着否定(「没有超过」「不应超过」)就反过来。
#   · 负号: 只认 % ‰ ° 度 这几种量前面的 -(「同比-12%」「-18℃」); 别的「-」在中文里多是范围号和分隔号(「6个月-3岁」
#     「礼盒装-6瓶」「即日起-12月31日」)。一边有负号, 另一边要有负号或「下降 / 减 / 零下…」这类说法。
#   · 后面的 % ‰ ‱ 要一样(「1%~2%」「1、2、3%」里前面的数跟着后面那个数的 %)。
_LT_SIGNS = frozenset("<≤≦≯⩽≲")
_GT_SIGNS = frozenset(">≥≧≮⩾≳")
_MINUS_SIGNS = frozenset("-−–‐‑‒")                 # NFKC 后「－」「﹣」也是「-」; 破折号「—」「——」不算
_CURRENCY = ("HK$", "US$", "RMB", "CNY", "¥", "$", "€", "£", "₩", "₹", "₽")
_PCT = {"%": "%", "٪": "%", "‰": "‰", "‱": "‱"}
_PCT_CARRY_MARKS = ("~", "〜", "-", "−", "–", "—", "至", "到", "、", "和", "或")
_SIGNED_UNITS = ("%", "‰", "‱", "°", "度")         # NFKC 后「℃」是「°C」
_CLAUSE_END = frozenset("。！？!?；;\n")
_UNIT_GAP = 5
# 日期 / 时长的单位: 「11月25日-12月7日」「3个月-1年」两头的单位不一样, 也是范围
_CALENDAR_UNITS = frozenset("年月日号天周时点分秒")
_CMP_WORDS_BEFORE = sorted(
    [(w, "lt") for w in ("小于或等于", "低于或等于", "小于等于", "不超过", "不高于", "不大于", "不多于", "低于", "小于",
                         "少于", "不到", "不足", "至多", "最多")]
    + [(w, "gt") for w in ("大于或等于", "高于或等于", "大于等于", "不低于", "不少于", "不小于", "高于", "大于", "多于",
                           "超过", "至少", "最少")]
    + [("正负", "pm")], key=lambda x: -len(x[0]))
_CMP_WORDS_AFTER = (("以下", "lt"), ("以内", "lt"), ("之内", "lt"), ("以上", "gt"))
_CMP_NEGATORS = ("没有", "不应", "不得", "不宜", "不能", "不可", "不会", "不要", "并非", "未能", "严禁", "禁止", "请勿",
                 "切勿", "避免", "不", "没", "未", "勿", "别", "非", "无")
_NOT_NEGATORS = ("不仅", "不只", "不止", "不但")
_CMP_FLIP = {"lt": "gt", "gt": "lt", "pm": "pm"}
_NEG_WORDS = ("零下", "下降", "下滑", "降低", "减少", "下跌", "负", "减", "降", "跌")
_POS_WORDS = ("上升", "增长", "提高", "提升", "增加", "上涨", "涨", "增")


def _unit_char(c: str) -> bool:
    return c.isalpha() or c in _PCT or c in "°/"


def _range_dash(before: str, after: str) -> bool:
    """紧挨着数的「-」是范围号 / 连字符: 前面是数字或拉丁字母(「1-2」「B-12」),
    或者前面是一个数 + 不超过 _UNIT_GAP 个字的单位、而后一个数跟着同一个单位(「3天-5天」)或两头都是日期 / 时长的单位
    (「11月25日-12月7日」)。前面的字不是这样的单位(「同比-12%」「1月气温-5℃」)是负号。"""
    if not before:
        return False
    c = before[-1]
    if c.isdigit() or (c.isascii() and c.isalpha()):
        return True
    unit = ""
    for c in reversed(before[-(_UNIT_GAP + 1):]):
        if c.isdigit():
            m = _DIGIT_RE.match(after)
            nxt = after[m.end():m.end() + _UNIT_GAP].lstrip() if m else ""
            return bool(unit) and (nxt.startswith(unit)
                                   or (unit[-1] in _CALENDAR_UNITS and any(ch in _CALENDAR_UNITS for ch in nxt[:2])))
        if not _unit_char(c):
            return False
        unit = c + unit
    return False


def _cmp_word(head: str, tail: str) -> str:
    """数前面 / 后面收录的说法 → lt / gt / pm / ""。前面的词前头紧挨着否定(「没有超过」「不应超过」)就反过来。"""
    for w, cls in _CMP_WORDS_BEFORE:
        if head.endswith(w):
            rest = head[:-len(w)]
            negated = rest.endswith(_CMP_NEGATORS) and not rest.endswith(_NOT_NEGATORS)
            return _CMP_FLIP[cls] if negated else cls
    k = 1 if tail[:1] in _PCT else 0
    for _ in range(_UNIT_GAP + 1):
        for skip in ("(含)", "含", "及"):
            if tail.startswith(skip, k):
                k += len(skip)
                break
        for w, cls in _CMP_WORDS_AFTER:
            if tail.startswith(w, k):
                return cls
        if k >= len(tail) or not _unit_char(tail[k]):
            break
        k += 1
    return ""


def _number_mark(t: str, a: int, b: int) -> tuple[bool, str, str, str, str]:
    """t[a:b] 这个数旁边的符号: (有负号, 负 / 正的说法 neg / pos / "", 比较号 lt / gt / pm / "", 比较的说法, % ‰ ‱ / "")。
    只看这个数所在的分句(句号、问号、分号、换行为界), 和 drop_clauses 一句一句删时看到的一样。"""
    lo = max((i for i in range(a) if t[i] in _CLAUSE_END), default=-1) + 1
    hi = next((i for i in range(b, len(t)) if t[i] in _CLAUSE_END), len(t))
    head, tail = t[lo:a], t[b:hi]
    tl = _WS_RE.sub("", tail)
    minus = False
    cmp_sym = ""
    for pm in ("+/-", "+/−", "+/–", "+-", "±"):
        if head.rstrip().endswith(pm):
            cmp_sym, head = "pm", head.rstrip()[:-len(pm)]
            break
    else:
        h1 = head[:-1] if head.endswith(" ") else head                       # 「- 18℃」
        if h1[-1:] in _MINUS_SIGNS:
            if not _range_dash(h1[:-1], t[a:hi]) and tl.startswith(_SIGNED_UNITS):
                minus = True
            head = h1[:-1]
    h = head.rstrip()
    stripped = True
    while stripped:
        stripped = False
        for cur in _CURRENCY:
            if h.endswith(cur):
                h, stripped = h[:-len(cur)].rstrip(), True
                break
    if h.endswith("=") and h[:-1].rstrip()[-1:] in _LT_SIGNS | _GT_SIGNS:            # <= >=
        h = h[:-1].rstrip()
    if not cmp_sym:
        cmp_sym = "lt" if h[-1:] in _LT_SIGNS else "gt" if h[-1:] in _GT_SIGNS else ""
    sign_word = ("neg" if h.endswith(_NEG_WORDS) else "pos" if h.endswith(_POS_WORDS) else "")
    pct = _PCT.get(tl[:1], "")
    rest = tl
    for _ in range(4):
        if pct:
            break
        mark = next((m for m in _PCT_CARRY_MARKS if rest.startswith(m)), None)
        d = _DIGIT_RE.match(rest[len(mark):]) if mark else None
        if not d:
            break
        rest = rest[len(mark) + d.end():]
        pct = _PCT.get(rest[:1], "")
    return minus, sign_word, cmp_sym, _cmp_word(h, tl), pct


def number_marks(s: Any) -> list[tuple[str, tuple[bool, str, str, str, str]]]:
    """[(数字串, 旁边的符号)]: 每个阿拉伯数字串(digit_runs 的写法)一条, 见 _number_mark。"""
    t = clean_text(s)
    return [(m.group().replace(",", ""), _number_mark(t, m.start(), m.end())) for m in _DIGIT_RE.finditer(t)]


def _marks_agree(x: tuple[bool, str, str, str, str], y: tuple[bool, str, str, str, str]) -> bool:
    """文字里的一个数(x)和出处里同一个数(y)对不对得上: % ‰ ‱ 一样; 一边有负号, 另一边也是负的(负号或负的说法);
    文字写了比较号, 出处要有同方向的号或说法; 文字只是用了说法, 出处有方向而且相反才不对; 出处有号文字没写不算错。"""
    t_minus, t_sw, t_sym, t_word, t_pct = x
    s_minus, s_sw, s_sym, s_word, s_pct = y
    if t_pct != s_pct:
        return False
    if (t_minus or s_minus) and (t_minus or t_sw == "neg") != (s_minus or s_sw == "neg"):
        return False
    s_cls = s_sym or s_word
    if t_sym:
        return s_cls == t_sym
    if t_word and s_cls and s_cls != t_word:
        return False
    return True


def unsupported_marks(s: Any, sources: Iterable[Any]) -> set[str]:
    """s 里旁边的符号在出处里对不上的数: 同一个数在出处里要有一处对得上(_marks_agree)。"""
    have: dict[str, list[tuple[bool, str, str, str, str]]] = {}
    for x in sources:
        for n, mk in number_marks(x):
            have.setdefault(n, []).append(mk)
    bad: set[str] = set()
    for n, mk in number_marks(s):
        if n in have and not any(_marks_agree(mk, other) for other in have[n]):
            tag = "/".join(p for p in (("neg" if mk[0] else ""),) + mk[1:] if p) or "plain"
            bad.add(f"{tag}:{n}")
    return bad


def unsupported_numbers(s: Any, sources: Iterable[Any], *, strict: bool = False) -> set[str]:
    """s 里出处不够的数: 阿拉伯数字串(unsupported_digits 的两条规则)、带单位的量(写作台的规则)、
    数旁边的符号(unsupported_marks: 比较号、负号、% ‰ ‱ 要和出处里同一个数对得上 ——「<1%」可以说成「低于1%」「1%以下」,
    不能说成「1%」「>1%」), strict=True 时再加中文数字串(整串)。返回不够的那几个(只当集合用: 空 = 都有出处)。"""
    srcs = [str(x or "") for x in sources]
    bad = unsupported_digits(s, srcs)
    have: set[tuple[int, str]] = set()
    for x in srcs:
        have |= quantities(x)
    bad |= {f"{n}{unit}" for n, unit in quantities(s) - have}
    bad |= unsupported_marks(s, srcs)
    if strict:
        allowed: set[str] = set()
        for x in srcs:
            allowed |= cn_runs(x)
        bad |= cn_runs(s) - allowed
    return bad


_CLAUSE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;\n])")


def clauses(s: str) -> list[str]:
    return [c for c in _CLAUSE_SPLIT_RE.split(s) if c]


def drop_clauses(s: str, bad: Callable[[str], Any]) -> str:
    """把 bad(分句) 为真的分句整句删掉(删数字留半句会读成另一个意思)。"""
    return "".join(c for c in clauses(s) if not bad(c)).strip()


# ── 出处撑不撑得住 ────────────────────────────────────────────────────
def _bigrams(key: str) -> list[str]:
    return [key[i:i + 2] for i in range(len(key) - 1)]


# 否定: 比对键里出现这些字, 后面紧跟的两个字就是被否定的那件事。
_NEG_CHARS = frozenset("不没未非无勿别莫")
# 这些词里的那个字不是在否定后面的话(「非常」「未来」「别人」「不断」…); 结尾是「别」的(「特别」「区别」)见 _NEG_EXEMPT。
_NEG_LEAD_EXEMPT = frozenset({"非常", "未来", "不仅", "不但", "不论", "无论", "无比", "别人", "别的", "别家",
                              "不断", "莫名"})
# 否定词离被否定的那两个字最多隔这么几个字(「没有添加」「不会再」)。
_NEG_WINDOW = 3


def _neg_at(k: str, i: int) -> bool:
    if k[i] not in _NEG_CHARS:
        return False
    return k[max(0, i - 1):i + 1] not in _NEG_EXEMPT and k[i:i + 2] not in _NEG_LEAD_EXEMPT


def _negated(k: str, j: int) -> bool:
    """k 里从 j 开始的那件事前面(_NEG_WINDOW 个字以内)有没有否定。"""
    return any(_neg_at(k, i) for i in range(max(0, j - _NEG_WINDOW), j))


def _occurrences(f: str, k: str) -> list[int]:
    out, pos = [], k.find(f)
    while pos != -1:
        out.append(pos)
        pos = k.find(f, pos + 1)
    return out


def negation_flipped(text_key: str, source_keys: list[str]) -> bool:
    """text 把出处的否定去掉了(「不能替代正餐」→「能替代正餐」「无需冷藏」→「需冷藏」),
    或者加上了出处没有的否定(出处里只有不带否定的说法)。按比对键比, 看否定词后面那两个字。"""
    for sk in source_keys:
        for i in range(len(sk)):
            if not _neg_at(sk, i):
                continue
            f = sk[i + 1:i + 3]
            if len(f) < 2:
                continue
            if any(not _negated(text_key, j) for j in _occurrences(f, text_key)):
                # 出处里别处也有不带否定的同一说法, 就不算去掉了否定
                if not any(not _negated(k2, j2) for k2 in source_keys for j2 in _occurrences(f, k2)):
                    return True
    for i in range(len(text_key)):
        if not _neg_at(text_key, i):
            continue
        f = text_key[i + 1:i + 3]
        if len(f) < 2:
            continue
        hits = [(k2, j2) for k2 in source_keys for j2 in _occurrences(f, k2)]
        if hits and not any(_negated(k2, j2) for k2, j2 in hits):
            return True
    return False


def supported(text: Any, sources: Iterable[Any], *, min_ratio: float = SUPPORT_MIN_RATIO,
              max_novel_run: int = SUPPORT_MAX_NOVEL_RUN) -> bool:
    """text 是不是贴着 sources 说的(缩短、换语序、换口语可以; 连着加出 3 个以上出处里没有的字不行;
    把出处的否定去掉或加上也不行)。"""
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
    if ratio < min_ratio or best > max_novel_run:
        return False
    return not negation_flipped(k, keys)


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
            if unsupported_numbers(text, [canon], strict=True):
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
        if unsupported_numbers(a, [qa], strict=True) or unsupported_numbers(b, [qb], strict=True):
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
        if unsupported_numbers(t, quotes):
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
    """D2 的文字闸: 注入 → 数字 → 他牌, 依次过。bad_numbers(s) 给出 s 里出处不够的数(空 = 都有出处)。"""

    def __init__(self, bad_numbers: Callable[[str], set[str]], brands: list[str], counts: Counter):
        self.bad_numbers = bad_numbers
        self.brands = brands
        self.counts = counts

    def item(self, s: str) -> str | None:
        """列表项: 注入或带无出处的数 → 整条丢(None); 他牌 → 换成「某品牌」。"""
        if not s:
            return s
        if is_injection(s):
            self.counts["injection"] += 1
            return None
        if self.bad_numbers(s):
            self.counts["digits"] += 1
            return None
        s, n = mask_brands(s, self.brands)
        self.counts["brands_masked"] += n
        return s

    def scalar(self, s: str) -> str:
        """单值字段: 注入 → 清空; 无出处的数 → 删那一分句; 他牌 → 换掉。"""
        if not s:
            return s
        if is_injection(s):
            self.counts["injection"] += 1
            return ""
        if self.bad_numbers(s):
            self.counts["digits"] += 1
            s = drop_clauses(s, self.bad_numbers)
        s, n = mask_brands(s, self.brands)
        self.counts["brands_masked"] += n
        return s


def _list(v: Any) -> list:
    return v if isinstance(v, list) else []


def _d(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


def _fact_text(raw: str, vf: dict, brands: list[str], counts: Counter) -> str | None:
    """事实文字: 只能贴着它自己那条核过的摘录说(否定不能去掉也不能加); 数(阿拉伯数字、中文数字、带单位的量)
    只能来自它自己的 quote。"""
    if is_injection(raw):
        counts["injection"] += 1
        return None
    if unsupported_numbers(raw, [vf["quote"]], strict=True):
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
    writer_direction: str = "",
) -> tuple[dict, dict]:
    """中书(或修订)输出 → 只认白名单字段, 逐字段过闸。返回 (card, counts)。

    card 不含 meta / review(由 stages 填)。事实的 quote 一律取 D1 核过的原文,
    不信模型回传的 quote。``writer_direction``: 写手 / 团队在写作台给的那句方向(策略方向可以贴着它说)。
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
        if brands and any(re.search(re.escape(b), vf["quote"], re.IGNORECASE) for b in brands):
            # 出处里有别家品牌: 遮掉就不再是资料原文(写作台核出处是不是资料原文), 不遮又把别家带上卡 —— 整条丢。
            counts["fact_quote_brand"] += 1
            continue
        text = _fact_text(_s(f.get("text"), CAPS["fact.text"]) or vf["text"][:CAPS["fact.text"]], vf, brands, counts)
        if not text:
            continue
        if len(facts) >= CAPS["facts"]:
            counts["capped"] += 1
            continue
        seen_ids.add(fid)
        facts.append({"id": fid, "text": text, "quote": vf["quote"], "sayable": say})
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
    strategy = [_d(x) for x in _list(verified.get("strategy"))]
    if direction and not strategy:
        counts["direction_no_strategy"] += 1
        direction = ""
    elif direction:
        # 策略方向只从团队的策略原话来: 每一句都要贴着策略条目(文字 + 原话)或写手给的方向说, 贴不上的那句删掉。
        sources = [_s(x.get("text")) for x in strategy] + [_s(x.get("quote")) for x in strategy]
        sources += [tidy_text(writer_direction)] if _s(writer_direction) else []

        def _off_strategy(c: str) -> bool:
            return bool(c.strip()) and not supported(c, sources, min_ratio=DIRECTION_MIN_RATIO,
                                                     max_novel_run=DIRECTION_MAX_NOVEL_RUN)
        n = sum(1 for c in clauses(direction) if _off_strategy(c))
        if n:
            counts["direction_unsupported"] += n
            direction = drop_clauses(direction, _off_strategy)
    card["direction"] = direction

    # 客户 / 宣称红线: 条文里的数只许来自核过的原话(写作台不查条文的数字, 这里查); 「换成」在 finalize 里再按
    # 卡上事实的 quote 核一遍(写作台的规则)。
    rl_gate = _TextGate(lambda s: unsupported_numbers(s, verified_quotes(verified)), brands, counts)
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
        instead = rl_gate.item(_s(r.get("instead"), CAPS["red_line.instead"])) or RED_LINE_FALLBACK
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
    只会删, 不会加(客户红线的「换成」过不了闸时换成固定的「这一点不写」); 跑几遍结果一样。"""
    while True:
        fit_render_budget(card, counts)
        quotes = [_s(_d(f).get("quote")) for f in _list(card.get("facts"))]
        gate = _TextGate(lambda s: unsupported_numbers(s, quotes), brands, counts)
        # 红线的「换成」是写手照着说的那句, 写作台按其余文字的规则核数(条文 rule 不核)。改了就重新压一遍预算。
        changed = False
        for r in _list(card.get("red_lines")):
            if not isinstance(r, dict) or r.get("ref"):
                continue
            ins = _s(r.get("instead"))
            if ins and ins != RED_LINE_FALLBACK and gate.item(ins) is None:
                r["instead"] = RED_LINE_FALLBACK
                changed = True
        if not changed:
            break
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
    """写作台把这张卡放进简报时, 必带部分在 full / compact 两档各占多少字 —— 用写作台自己的 _assemble 量
    (desk_contract 里的原样副本, 与写作台 validate 的量法一样: v999 / 12-31)。"""
    c = card if isinstance(card, dict) else {}
    return {lv: len(desk._assemble(c, lv, version=999, day="12-31", must_only=True)) for lv in RENDER_BUDGET}


def render_over_budget(card: dict) -> list[str]:
    n = must_render_lengths(card)
    return [k for k in RENDER_BUDGET if n[k] > RENDER_BUDGET[k] - RENDER_MARGIN]


def _drop_fact(card: dict, i: int, counts: Counter) -> None:
    gone = card["facts"].pop(i)
    counts["budget_fact"] += 1
    for d in _list(card.get("directions")):
        if isinstance(d, dict):
            d["fact_ids"] = [x for x in _list(d.get("fact_ids")) if x != _d(gone).get("id")]


def fit_render_budget(card: dict, counts: Counter) -> None:
    """必带部分超了写作台的预算(留 RENDER_MARGIN 字余量)就挪 / 删, 基线红线不动:

    · full 超了: 删排在最后的事实。
    · compact 超了(它带前 5 条事实和全部红线): 事实多于 5 条时, 先把前 5 条里最长的那条挪到最后
      (full 里照样有, 只是不进精简版; 每条最多挪一次); 挪不动了就删前 5 条里最长的那条; 没有事实了再删排在
      最后的客户红线(客户自己的禁区比多一条事实要紧, 所以先动事实)。
    · 还超就留给 validate_card 判不合格(invalid_card)。"""
    moved: set[Any] = set()
    while True:
        over = render_over_budget(card)
        if not over:
            return
        facts = card.get("facts") if isinstance(card.get("facts"), list) else []
        reds = _list(card.get("red_lines"))
        client = [i for i, r in enumerate(reds) if not _d(r).get("ref")]
        if "full" in over and facts:
            _drop_fact(card, len(facts) - 1, counts)
        elif "compact" in over and facts:
            window = range(min(COMPACT_FACTS, len(facts)))

            def _len(i: int) -> tuple[int, int]:
                return len(_s(_d(facts[i]).get("text"))), i

            movable = [i for i in window if id(facts[i]) not in moved] if len(facts) > COMPACT_FACTS else []
            if movable:
                f = facts.pop(max(movable, key=_len))
                facts.append(f)
                moved.add(id(f))
                counts["budget_fact_moved"] += 1
            else:
                _drop_fact(card, max(window, key=_len), counts)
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


# 写作台按「卡上事实的出处」查数字的那些字段: 事实的文字 / 出处和红线的条文(rule)以外的全部,
# 红线(基线的也算)的「换成」(instead)在里面。
def _free_texts(card: dict):
    for path, text in card_texts(card, include_baseline=True):
        if path.startswith("facts[") or (path.startswith("red_lines[") and path.endswith(".rule")):
            continue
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
    materials: str | None = None,
) -> list[str]:
    """卡片不合格的原因码列表(空 = 合格)。只返回码, 不带任何卡片文字。

    status=ready 的前提是这里返回空 —— 不合格的卡不落 ready(fail closed)。先是本仓自己的规则(比写作台严的
    那几条: 数字的小数点、中文数字、客户红线条文的数字、他牌、方向条数、基线红线在不在、留余量的渲染预算),
    最后调写作台 deskcore/context.py 的 ``validate`` 本身(desk_contract 里的原样副本), 它报的问题前面加
    ``desk:``(写作台的问题清单只有字段路径和固定的词, 没有卡上的字)。写作台不收的卡这里也不收。
    ``allowed``: 客户红线里的数字的出处(核过的原话); None = 不查。
    ``min_directions``: full 卡至少几个方向(默认 3; 门下的硬伤拿掉了方向时由 stages 放宽)。
    ``materials``: 这一版的资料原文(行里的 materials); 给了, 写作台还核每条事实的出处是不是资料原文。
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
        if unsupported_numbers(text, [quote], strict=True):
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
    if any(bad_char(t) for t in _raw_strings({k: v for k, v in card.items() if k not in ("meta", "review")})):
        errs.append("control_char")
    if any(unsupported_numbers(t, quotes) for _, t in _free_texts(card)):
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
    errs.extend(f"desk:{p}" for p in desk.validate(card, materials=materials))
    return errs


def deepcopy_card(card: dict) -> dict:
    return copy.deepcopy(card)
