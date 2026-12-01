"""背景卡的确定性闸门(D1 / D2)与卡片校验。纯函数: 不联网、不碰库、不打日志。

为什么闸门在代码里而不是交给门下省: 引文是不是资料原话、数字有没有出处、
有没有别家品牌、有没有注入指令 —— 这些是能判定的事, 判定就不该有方差。
门下省只审「判断」(忠不忠于原意、方向是不是团队的方向、能不能执行)。

D1(太子之后): 每条摘录的 quote 必须是规范化资料的子串(≥6 字、不带省略号),
    摘录文字里的数字必须出现在它自己的 quote 里, 命中注入正则的整条丢; 定品类。
D2(中书之后, 修订之后再跑一次): schema / 词表 / 字数上限; 事实 id 必须存在;
    每一串阿拉伯数字必须出现在保留下来的 quote 或基线红线里; 别家品牌换成「某品牌」;
    基线红线缺的补上、改了字的换回原文。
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
from typing import Any, Iterable

from pipeline.config import JUDGE_TV_CATEGORIES

from context_card import CARD_SCHEMA

# ── 闭集 ──────────────────────────────────────────────────────────────
# 品类: TV 统一词表 14 值(本仓 config 里已有一份, tests/test_jev_shadow.py 钉着)。
TV_CATEGORIES: tuple[str, ...] = tuple(JUDGE_TV_CATEGORIES)
# 人群: TV 受控词表 v0.2 §8 target_audience 去掉「通用」(卡上的人群标签只给具体人群)。
AUDIENCE_LABELS: tuple[str, ...] = (
    "年轻女性", "中年女性", "银发女性", "年轻男性", "中年男性", "银发男性",
    "学生党", "宝妈", "伴侣家人", "病患家属",
)
STANCES: tuple[str, ...] = ("stealth", "disclosed_kol", "brand_direct", "mixed")
SAYABLE: tuple[str, ...] = ("yes", "careful")
RED_LINE_BASIS: tuple[str, ...] = ("client", "law", "claim")
CATEGORY_BASIS: tuple[str, ...] = ("map", "brand", "model", "none")
CLAIM_TYPES: tuple[str, ...] = (
    "efficacy", "guarantee", "comparison", "endorsement", "superlative", "data", "other",
)
REGULATED_CATEGORIES: tuple[str, ...] = ("处方药", "OTC药", "保健品", "医疗器械", "教育", "酒类", "母婴")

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

# 太子各类摘录: 原始键 → (id 前缀, 文字字段, 条数上限)
D1_SPEC: dict[str, tuple[str, str, str, int]] = {
    "facts": ("facts", "F", "claim", 20),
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


# ── 规范化 ────────────────────────────────────────────────────────────
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_FENCE_TOKEN_RE = re.compile(r"\[\s*(/?)\s*(USER_INPUT|DATA|CARD|GATE)\b", re.IGNORECASE)
# 各段资料的比对键之间插一个不会出现在引文里的字母, 引文不能跨段拼起来核对。
PART_KEY_SEP = "ǂ"


def tidy_text(s: Any) -> str:
    """统一换行 + 去控制字符, 不改字形。存进卡、发给模型的文字用它 —— 中文的全角标点原样保留。"""
    if s is None:
        return ""
    t = str(s).replace("\r\n", "\n").replace("\r", "\n")
    return _CTRL_RE.sub("", t)


def clean_text(s: Any) -> str:
    """tidy + NFKC(全角数字 / 字母 / 括号 → 半角)。只用于判定: 注入、数字、比对键。"""
    return tidy_text(unicodedata.normalize("NFKC", str(s)) if s is not None else "")


def defuse_fences(s: str) -> str:
    """资料里自带的 [USER_INPUT / [/DATA / [CARD / [GATE 这类围栏记号换成全角括号,
    资料没法自己「关上」围栏、冒充别的输入块。"""
    return _FENCE_TOKEN_RE.sub(lambda m: "［" + m.group(1) + m.group(2), s)


def match_key(s: Any) -> str:
    """比对键: NFKC → 小写 → 只留字母与数字(含汉字)。全半角、空白、标点差异一律抹平。"""
    t = unicodedata.normalize("NFKC", str(s or "")).lower()
    return "".join(ch for ch in t if unicodedata.category(ch)[:1] in ("L", "N"))


def has_ellipsis(s: str) -> bool:
    raw = str(s or "")
    return any(m in raw for m in ("...", "…", "⋯", "。。。", "．．．")) or "..." in clean_text(raw)


def quote_problem(quote: str, materials_key: str) -> str | None:
    """quote 不合格的原因码; 合格返回 None。"""
    if has_ellipsis(quote):
        return "ellipsis"
    key = match_key(quote)
    if len(key) < QUOTE_MIN_CHARS:
        return "short"
    if key not in materials_key:
        return "miss"
    return None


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


def digit_runs(s: Any) -> set[str]:
    """一段文字里的每一串阿拉伯数字(NFKC 后; 千分位逗号抹掉, 小数点保留)。"""
    return {m.replace(",", "") for m in _DIGIT_RE.findall(clean_text(s))}


def allowed_digits(texts: Iterable[str]) -> set[str]:
    out: set[str] = set()
    for t in texts:
        out |= digit_runs(t)
    return out


_CLAUSE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;\n])")


def drop_clauses_with(s: str, bad: set[str]) -> str:
    """把含有不许出现的数字的分句整句删掉(删数字留半句会读成另一个意思)。"""
    kept = [c for c in _CLAUSE_SPLIT_RE.split(s) if not (digit_runs(c) & bad)]
    return "".join(kept).strip()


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

    deskcore 存 materials(整份)+ parts(每段的元数据)。parts 里带 text 就直接用;
    只带 chars 且长度对得上「按 sep 拼接」就按长度切; 都对不上就当一整段。
    """
    if isinstance(parts_meta, list) and parts_meta:
        texts = [p.get("text") for p in parts_meta if isinstance(p, dict)]
        if texts and all(isinstance(t, str) for t in texts) and len(texts) == len(parts_meta):
            return [t for t in texts if t.strip()]
        lens = [p.get("chars") for p in parts_meta if isinstance(p, dict)]
        if (len(lens) == len(parts_meta) and all(isinstance(n, int) and n >= 0 for n in lens)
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


def detect_regulated(text: str, category: str | None) -> list[str]:
    """该挂哪些受监管品类的基线: 定下来的品类 + 资料里的通用词命中的。只会多, 不会少。"""
    det = load_redlines()["detect"]
    low = clean_text(text).lower()
    found: list[str] = []
    if category in REGULATED_CATEGORIES:
        found.append(category)
    if any(k in low for k in det["OTC药"]):
        found.append("OTC药")
    rx_text = low.replace("非处方", "")
    if any(k in rx_text for k in det["处方药"]):
        found.append("处方药")
    if any(k in low for k in det["_drug_unknown"]) and "OTC药" not in found:
        found.append("处方药")
    for cat in ("保健品", "医疗器械", "教育", "酒类", "母婴"):
        if any(k in low for k in det[cat]):
            found.append(cat)
    return list(dict.fromkeys(found))


def baseline_lines(regulated: Iterable[str]) -> list[dict]:
    """卡片形态的基线红线(通用两条在前, 再按品类)。"""
    data = load_redlines()
    rows = list(data["all"])
    for cat in regulated:
        rows.extend(data["categories"].get(cat, []))
    out: list[dict] = []
    seen: set[str] = set()
    for r in rows:
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        out.append({"rule": r["rule"], "basis": "law", "instead": r["instead"], "ref": r["id"]})
    return out


def resolve_category(map_categories: Iterable[str], hint: Any, model_guess: Any) -> tuple[str, str]:
    """品类: TV 项目映射 > 品牌表(deskcore 入队时给的 hint) > 模型猜的(须在词表里) > 其他。"""
    for c in map_categories or ():
        if c in TV_CATEGORIES and c != "其他":
            return c, "map"
    if isinstance(hint, dict):
        c = hint.get("tv") or hint.get("category")
        basis = hint.get("basis")
        if c in TV_CATEGORIES and c != "其他" and basis in ("map", "brand"):
            return c, basis
    if isinstance(model_guess, str) and model_guess in TV_CATEGORIES and model_guess != "其他":
        return model_guess, "model"
    return "其他", "none"


# ── D1 ────────────────────────────────────────────────────────────────
def _s(v: Any, cap: int | None = None) -> str:
    t = tidy_text(v).strip() if isinstance(v, (str, int, float)) else ""
    return t[:cap] if cap else t


def apply_d1(raw: Any, materials_key: str) -> tuple[dict, dict]:
    """太子输出 → 只留引文核得上的条目。返回 (verified, counts)。"""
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
            why = quote_problem(quote, materials_key)
            if why:
                counts[f"quote_{why}"] += 1
                continue
            if digit_runs(text) - digit_runs(quote):
                counts["digits"] += 1
                continue
            if len(kept) >= cap:
                counts["over_cap"] += 1
                continue
            row = {"id": f"{prefix}{len(kept) + 1}", "text": text[:120],
                   "quote": quote[:CAPS["fact.quote"]], "src": _s(item.get("src"), 8)}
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
        qa, qb = _s(item.get("quote_a")), _s(item.get("quote_b"))
        a, b = _s(item.get("a"), 120), _s(item.get("b"), 120)
        if any(is_injection(x) for x in (a, b, qa, qb)):
            counts["injection"] += 1
            continue
        if quote_problem(qa, materials_key) or quote_problem(qb, materials_key):
            counts["quote_miss"] += 1
            continue
        if len(conflicts) < 4:
            conflicts.append({"a": a, "b": b, "quote_a": qa[:120], "quote_b": qb[:120]})
    verified["conflicts"] = conflicts

    quote_digits = allowed_digits(r["quote"] for k in D1_SPEC for r in verified[k])
    gaps: list[str] = []
    items = raw.get("gaps")
    for g in items if isinstance(items, list) else []:
        t = _s(g.get("what") if isinstance(g, dict) else g, CAPS["gap"])
        if not t:
            continue
        if is_injection(t):
            counts["injection"] += 1
            continue
        if digit_runs(t) - quote_digits:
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


def verified_quote_digits(verified: dict) -> set[str]:
    return allowed_digits(r["quote"] for k in D1_SPEC for r in verified.get(k, []))


# ── D2 ────────────────────────────────────────────────────────────────
class _TextGate:
    """D2 的文字闸: 注入 → 数字 → 他牌, 依次过。"""

    def __init__(self, allowed: set[str], brands: list[str], counts: Counter):
        self.allowed = allowed
        self.brands = brands
        self.counts = counts

    def item(self, s: str) -> str | None:
        """列表项: 注入或带无出处数字 → 整条丢(None); 他牌 → 换成「某品牌」。"""
        if not s:
            return s
        if is_injection(s):
            self.counts["injection"] += 1
            return None
        if digit_runs(s) - self.allowed:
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
        bad = digit_runs(s) - self.allowed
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

    card 不含 meta / review(由 stages 填)。事实的 quote 一律取 D1 核过的原话,
    不信模型回传的 quote。
    """
    counts: Counter = Counter()
    src = _d(model_card)
    allowed = verified_quote_digits(verified) | allowed_digits(
        t for r in baseline for t in (r["rule"], r["instead"]))
    gate = _TextGate(allowed, brands, counts)
    card: dict[str, Any] = {"schema": CARD_SCHEMA}

    card["category"] = {"tv": category[0], "basis": category[1]}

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
    triggers = []
    for t in _list(aud.get("triggers")):
        t = gate.item(_s(t, CAPS["audience.trigger"]))
        if t:
            triggers.append(t)
    if len(triggers) > CAPS["audience.triggers"]:
        counts["capped"] += 1
    card["audience"] = {
        "labels": labels,
        "who": gate.scalar(_s(aud.get("who"), CAPS["audience.who"])),
        "triggers": triggers[:CAPS["audience.triggers"]],
    }

    card["background"] = gate.scalar(_s(src.get("background"), CAPS["background"]))
    direction = gate.scalar(_s(src.get("direction"), CAPS["direction"]))
    if direction and not verified.get("strategy"):
        counts["direction_no_strategy"] += 1
        direction = ""
    card["direction"] = direction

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
        text = gate.item(_s(f.get("text"), CAPS["fact.text"]) or vfacts[fid]["text"][:CAPS["fact.text"]])
        if not text:
            continue
        quote, n = mask_brands(vfacts[fid]["quote"], brands)
        counts["brands_masked"] += n
        if len(facts) >= CAPS["facts"]:
            counts["capped"] += 1
            continue
        seen_ids.add(fid)
        facts.append({"id": fid, "text": text, "quote": quote[:CAPS["fact.quote"]], "sayable": say})
    card["facts"] = facts
    kept_ids = {f["id"] for f in facts}

    base_by_ref = {r["ref"]: r for r in baseline}
    present: set[str] = set()
    others: list[dict] = []
    for r in _list(src.get("red_lines")):
        r = _d(r)
        ref = _s(r.get("ref"))
        if ref in base_by_ref:
            if ref not in present:
                canon = base_by_ref[ref]
                if _s(r.get("rule")) != canon["rule"] or _s(r.get("instead")) != canon["instead"]:
                    counts["baseline_fixed"] += 1
                present.add(ref)
            continue
        rule = gate.item(_s(r.get("rule"), CAPS["red_line.rule"]))
        if not rule:
            continue
        basis = _s(r.get("basis"))
        if basis not in RED_LINE_BASIS:
            basis = "claim"
        instead = gate.item(_s(r.get("instead"), CAPS["red_line.instead"])) or "这一点不写"
        others.append({"rule": rule, "basis": basis, "instead": instead})
    missing = [r for r in baseline if r["ref"] not in present]
    counts["baseline_inserted"] += len(missing)
    room = max(0, CAPS["red_lines"] - len(baseline))
    if len(others) > room:
        counts["capped"] += 1
    card["red_lines"] = [dict(r) for r in baseline] + others[:room]

    directions: list[dict] = []
    for d in _list(src.get("directions")):
        d = _d(d)
        name = gate.item(_s(d.get("name"), CAPS["direction.name"]))
        angle = gate.item(_s(d.get("angle"), CAPS["direction.angle"]))
        if not name or not angle:
            continue
        fids = [x for x in (_s(i) for i in _list(d.get("fact_ids"))) if x in kept_ids]
        directions.append({"name": name, "angle": angle, "fact_ids": list(dict.fromkeys(fids))})
    if len(directions) > CAPS["directions.max"]:
        counts["capped"] += 1
        directions = directions[:CAPS["directions.max"]]
    card["directions"] = directions
    card["distinct"] = gate.scalar(_s(src.get("distinct"), CAPS["distinct"]))

    tone = _d(src.get("tone"))
    stance = _s(tone.get("stance"))
    if stance not in STANCES:
        if stance:
            counts["vocab"] += 1
        stance = verified.get("stance_guess") or "stealth"
    use: list[str] = []
    for u in _list(tone.get("use")):
        u = gate.item(_s(u, CAPS["tone.use_item"]))
        if u and u not in use:
            use.append(u)
    avoid: list[dict] = []
    for a in _list(tone.get("avoid")):
        a = _d(a)
        text = gate.item(_s(a.get("text"), CAPS["tone.avoid.text"]))
        why = gate.item(_s(a.get("why"), CAPS["tone.avoid.why"]))
        if text and why:
            avoid.append({"text": text, "why": why})
    if len(use) > CAPS["tone.use"] or len(avoid) > CAPS["tone.avoid"]:
        counts["capped"] += 1
    card["tone"] = {
        "voice": gate.scalar(_s(tone.get("voice"), CAPS["tone.voice"])),
        "stance": stance,
        "use": use[:CAPS["tone.use"]],
        "avoid": avoid[:CAPS["tone.avoid"]],
    }

    gaps: list[str] = []
    for g in _list(src.get("gaps")) or verified.get("gaps", []):
        g = gate.item(_s(g, CAPS["gap"]))
        if g and g not in gaps:
            gaps.append(g)
    card["gaps"] = gaps[:CAPS["gaps"]]

    if mode == "full" and len(directions) < CAPS["directions.min"]:
        counts["directions_short"] += 1
    return card, {k: v for k, v in counts.items() if v}


def thin_card(*, category: tuple[str, str], baseline: list[dict]) -> dict:
    """资料太少时的卡: 品类 + 基线红线 + 「资料没写的」清单, 其余留空。"""
    return {
        "schema": CARD_SCHEMA,
        "category": {"tv": category[0], "basis": category[1]},
        "audience": {"labels": [], "who": "", "triggers": []},
        "background": "",
        "direction": "",
        "facts": [],
        "red_lines": [dict(r) for r in baseline],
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


_PATH_TOKEN_RE = re.compile(r"([A-Za-z_]+)(?:\[(\d+)\])?")


def parse_path(path: str) -> list[tuple[str, int | None]] | None:
    toks: list[tuple[str, int | None]] = []
    for part in str(path or "").strip().split("."):
        m = _PATH_TOKEN_RE.fullmatch(part.strip())
        if not m:
            return None
        toks.append((m.group(1), int(m.group(2)) if m.group(2) is not None else None))
    return toks or None


def get_path(card: Any, path: str) -> Any:
    toks = parse_path(path)
    if toks is None:
        return None
    cur = card
    for key, idx in toks:
        if not isinstance(cur, dict) or key not in cur:
            return None
        cur = cur[key]
        if idx is not None:
            if not isinstance(cur, list) or idx >= len(cur):
                return None
            cur = cur[idx]
    return cur


def top_item_path(path: str) -> tuple[str, int] | None:
    """facts[2].text → ("facts", 2); tone.avoid[1].why → ("tone.avoid", 1); 单值字段 → None。"""
    toks = parse_path(path)
    if not toks:
        return None
    prefix: list[str] = []
    for key, idx in toks:
        prefix.append(key)
        if idx is not None:
            return ".".join(prefix), idx
    return None


# ── 校验 ──────────────────────────────────────────────────────────────
def validate_card(
    card: Any,
    *,
    baseline_refs: Iterable[str],
    allowed: set[str] | None = None,
    brands: list[str] | None = None,
    mode: str = "full",
) -> list[str]:
    """卡片不合格的原因码列表(空 = 合格)。只返回码, 不带任何卡片文字。

    status=ready 的前提是这里返回空 —— 不合格的卡不落 ready(fail closed)。
    """
    errs: list[str] = []
    if not isinstance(card, dict):
        return ["not_object"]
    if card.get("schema") != CARD_SCHEMA:
        errs.append("schema")
    cat = _d(card.get("category"))
    if cat.get("tv") not in TV_CATEGORIES or cat.get("basis") not in CATEGORY_BASIS:
        errs.append("category")
    aud = card.get("audience")
    if not isinstance(aud, dict):
        errs.append("audience")
    else:
        labels = _list(aud.get("labels"))
        if len(labels) > CAPS["audience.labels"] or any(x not in AUDIENCE_LABELS for x in labels):
            errs.append("audience.labels")
        if len(_s(aud.get("who"))) > CAPS["audience.who"]:
            errs.append("audience.who")
        trig = _list(aud.get("triggers"))
        if len(trig) > CAPS["audience.triggers"] or any(len(_s(t)) > CAPS["audience.trigger"] for t in trig):
            errs.append("audience.triggers")
    for k in ("background", "direction", "distinct"):
        if not isinstance(card.get(k), str) or len(card[k]) > CAPS[k]:
            errs.append(k)
    facts = card.get("facts")
    if not isinstance(facts, list) or len(facts) > CAPS["facts"]:
        errs.append("facts")
        facts = []
    ids: set[str] = set()
    for f in facts:
        f = _d(f)
        fid = _s(f.get("id"))
        if (not fid or fid in ids or not _s(f.get("text")) or not _s(f.get("quote"))
                or len(_s(f.get("text"))) > CAPS["fact.text"]
                or len(_s(f.get("quote"))) > CAPS["fact.quote"] or f.get("sayable") not in SAYABLE):
            errs.append("facts.item")
            break
        ids.add(fid)
    reds = card.get("red_lines")
    refs = list(baseline_refs)
    if not isinstance(reds, list):
        errs.append("red_lines")
        reds = []
    else:
        present = {_d(r).get("ref") for r in reds}
        if any(ref not in present for ref in refs):
            errs.append("red_lines.baseline")
        if len(reds) > max(CAPS["red_lines"], len(refs)):
            errs.append("red_lines.cap")
        for r in reds:
            r = _d(r)
            if (not _s(r.get("rule")) or r.get("basis") not in RED_LINE_BASIS
                    or len(_s(r.get("rule"))) > CAPS["red_line.rule"]
                    or len(_s(r.get("instead"))) > CAPS["red_line.instead"]):
                errs.append("red_lines.item")
                break
    dirs = card.get("directions")
    if not isinstance(dirs, list):
        errs.append("directions")
        dirs = []
    elif mode == "full" and not (CAPS["directions.min"] <= len(dirs) <= CAPS["directions.max"]):
        errs.append("directions.count")
    elif len(dirs) > CAPS["directions.max"]:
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
    if not isinstance(tone, dict) or tone.get("stance") not in STANCES:
        errs.append("tone")
    else:
        if len(_s(tone.get("voice"))) > CAPS["tone.voice"]:
            errs.append("tone.voice")
        use = _list(tone.get("use"))
        if len(use) > CAPS["tone.use"] or any(len(_s(u)) > CAPS["tone.use_item"] for u in use):
            errs.append("tone.use")
        av = _list(tone.get("avoid"))
        if len(av) > CAPS["tone.avoid"] or any(
                len(_s(_d(a).get("text"))) > CAPS["tone.avoid.text"]
                or len(_s(_d(a).get("why"))) > CAPS["tone.avoid.why"] for a in av):
            errs.append("tone.avoid")
    gaps = card.get("gaps")
    if not isinstance(gaps, list) or len(gaps) > CAPS["gaps"] or any(len(_s(g)) > CAPS["gap"] for g in gaps):
        errs.append("gaps")
    texts = [t for _, t in card_texts(card)]
    if any(is_injection(t) for t in texts):
        errs.append("injection")
    if allowed is not None and any(digit_runs(t) - allowed for t in texts):
        errs.append("digits")
    if brands:
        pats = [re.compile(re.escape(b), re.IGNORECASE) for b in brands]
        quotes = [_s(_d(f).get("quote")) for f in facts]
        if any(p.search(t) for p in pats for t in texts + quotes):
            errs.append("brands")
    if len(json.dumps(card, ensure_ascii=False)) > CAPS["card_json"]:
        errs.append("size")
    return errs


def deepcopy_card(card: dict) -> dict:
    return copy.deepcopy(card)
