"""背景卡的流水线: S0 → 太子 → D1 → 中书 → D2 → 门下 → (中书修订 → D2)。

平常 3 次模型调用, 最多 4 次(另有「JSON 坏了重调一次」「内容过滤换家一次」两种补调)。
没有第二轮门下: 修订后仍在的硬伤从卡上拿掉, 记进 review.unresolved(ssll v0.37.4 末轮放行)。

失败类别(写进 project_context.error_class, 只有类别没有文字):
  invalid_json   同一岗位连续两次拿不到合法 JSON(只重调, 从不修补)
  content_filter 两家都拒
  balance / auth / not_configured   要人处理的账户问题
  timeout / vendor_error / bad_request   调用失败(前两种可再认领一次)
  budget         加权 token 超上限, 立即停, 不再发任何调用
  invalid_card   修订后的卡仍不过校验 —— 不合格的卡永远不落 ready
  lost_claim     认领被别人收回(心跳失败 / deskcore 合并了新资料)
  stopping       worker 正在停机
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from context_card import CARD_SCHEMA, checks
from context_card.llm import LLMClient, LLMError
from context_card.settings import OUTPUT_WEIGHT, Settings

PROMPTS_DIR = Path(__file__).with_name("prompts")
# 估算输入 token: 中文约 0.7 token/字, 提示词夹着英文键名, 取 0.9 偏保守。
_TOKENS_PER_CHAR = 0.9
_MIN_OUTPUT_TOKENS = 1000
RETRYABLE = frozenset({"timeout", "vendor_error", "stopping", "internal"})


@lru_cache(maxsize=None)
def prompt(name: str) -> str:
    return (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")


class BudgetExceeded(Exception):
    pass


class StageFailed(Exception):
    def __init__(self, cls: str):
        super().__init__(cls)
        self.cls = cls


@dataclass
class JobInput:
    row_id: str
    project_id: str
    version: Any
    materials: str
    parts_meta: Any = None
    direction: str = ""
    materials_sha: str | None = None
    hints: Any = None
    project_name: str = ""
    project_brand: str = ""
    map_categories: list[str] = field(default_factory=list)
    brands: list[str] = field(default_factory=list)


@dataclass
class BuildResult:
    ok: bool
    card: dict | None
    review: dict
    run: dict
    error_class: str | None = None

    @property
    def retryable(self) -> bool:
        return (not self.ok) and self.error_class in RETRYABLE


class Ledger:
    """逐岗位记账: 模型、token、耗时、成本。只有数, 没有文字。"""

    def __init__(self, cap: int):
        self.cap = int(cap)
        self.stages: list[dict] = []
        self.weighted = 0
        self.cost_usd = 0.0
        self.calls = 0

    def preflight(self, est_input: int, max_tokens: int) -> int:
        room = self.cap - self.weighted - est_input
        allowed = min(int(max_tokens), int(room / OUTPUT_WEIGHT)) if room > 0 else 0
        if allowed < _MIN_OUTPUT_TOKENS:
            raise BudgetExceeded()
        return allowed

    def record(self, *, stage: str, model: str, input_tokens: int = 0, output_tokens: int = 0,
               ms: int = 0, ok: bool = True, cls: str | None = None) -> None:
        from pipeline.agents.kimi_client import _estimate_cost_usd

        cost = _estimate_cost_usd(input_tokens, output_tokens, model) if (input_tokens or output_tokens) else 0.0
        self.calls += 1
        self.weighted += int(input_tokens + OUTPUT_WEIGHT * output_tokens)
        self.cost_usd += cost
        self.stages.append({
            "stage": stage, "model": model, "in": int(input_tokens), "out": int(output_tokens),
            "ms": int(ms), "cost_usd": round(cost, 6), "ok": bool(ok), "class": cls,
        })

    def mark_last(self, cls: str) -> None:
        if self.stages:
            self.stages[-1]["ok"] = False
            self.stages[-1]["class"] = cls

    def over(self) -> bool:
        return self.weighted > self.cap

    def as_run(self, **extra: Any) -> dict:
        out = {
            "stages": self.stages,
            "llm_calls": self.calls,
            "weighted_tokens": self.weighted,
            "max_weighted_tokens": self.cap,
            "cost_usd": round(self.cost_usd, 6),
        }
        out.update(extra)
        return out


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1)


def _fence(label: str, text: str) -> str:
    return f"[USER_INPUT {label}]\n{text}\n[/USER_INPUT {label}]"


# ── S0 ────────────────────────────────────────────────────────────────
@dataclass
class Prepared:
    parts: list[str]
    fenced: str
    total_chars: int
    key: str
    truncated: bool
    meta_parts: list[dict]


def stage0(job: JobInput) -> Prepared:
    """去控制字符 + 切段 + 围栏 + 比对键(NFKC)。超出 40k 的部分不进模型(deskcore 入库时已卡,
    这里兜底)。发给模型的是原字形; 引文核对用 NFKC 后的比对键, 全半角差异不算错。"""
    materials = checks.tidy_text(job.materials)
    raw_parts = checks.split_parts(materials, job.parts_meta)
    parts: list[str] = []
    budget = checks.MAX_MATERIALS_CHARS
    truncated = False
    for p in raw_parts:
        p = checks.defuse_fences(checks.tidy_text(p)).strip()
        if not p:
            continue
        if len(p) > budget:
            p, truncated = p[:budget], True
        if p:
            parts.append(p)
            budget -= len(p)
        if budget <= 0:
            truncated = truncated or len(parts) < len(raw_parts)
            break
    fenced = "\n\n".join(_fence(f"S{i + 1}", p) for i, p in enumerate(parts))
    return Prepared(
        parts=parts,
        fenced=fenced,
        total_chars=sum(len(p) for p in parts),
        key=checks.PART_KEY_SEP.join(checks.match_key(p) for p in parts),
        truncated=truncated,
        meta_parts=[{"sha8": checks.sha8(p), "chars": len(p)} for p in parts],
    )


# ── 调用 ──────────────────────────────────────────────────────────────
class _Caller:
    def __init__(self, llm: LLMClient, settings: Settings, ledger: Ledger,
                 should_stop: Callable[[], str | None]):
        self.llm = llm
        self.settings = settings
        self.ledger = ledger
        self.should_stop = should_stop
        self.models_used: dict[str, str] = {}
        self.swaps = 0
        self.json_retries = 0

    def json(self, stage: str, system: str, user: str) -> dict:
        from pipeline.agents.kimi_client import _extract_json

        primary, alt = self.settings.stage_models[stage]
        model = primary
        swapped = False
        json_retry = False
        while True:
            stop = self.should_stop()
            if stop:
                raise StageFailed(stop)
            max_tokens = self.ledger.preflight(
                int(len(system + user) * _TOKENS_PER_CHAR), self.settings.stage_max_tokens[stage])
            t0 = time.monotonic()
            try:
                r = self.llm.complete(stage=stage, model=model, system=system, user=user,
                                      max_tokens=max_tokens)
            except LLMError as e:
                self.ledger.record(stage=stage, model=model, ms=int((time.monotonic() - t0) * 1000),
                                   ok=False, cls=e.cls)
                if e.cls == "content_filter" and not swapped and alt and alt != model:
                    model, swapped = alt, True
                    self.swaps += 1
                    continue
                raise StageFailed(e.cls) from None
            self.ledger.record(stage=stage, model=model,
                               input_tokens=int(r.get("input_tokens") or 0),
                               output_tokens=int(r.get("output_tokens") or 0),
                               ms=int((time.monotonic() - t0) * 1000))
            self.models_used[stage] = model
            if self.ledger.over():
                raise BudgetExceeded()
            text = str(r.get("text") or "")
            data = _extract_json(text) if text else {"_parse_error": "empty"}
            if not isinstance(data, dict) or "_parse_error" in data:
                self.ledger.mark_last("invalid_json")
                if not json_retry:
                    json_retry = True
                    self.json_retries += 1
                    continue
                raise StageFailed("invalid_json")
            return data


# ── 各岗位的用户消息 ──────────────────────────────────────────────────
def _taizi_user(job: JobInput, prep: Prepared) -> str:
    meta = _dump({"project_name": checks.tidy_text(job.project_name)[:80],
                  "brand": checks.tidy_text(job.project_brand)[:80]})
    direction = checks.defuse_fences(checks.tidy_text(job.direction))[:400]
    return "\n\n".join([
        "品类词表(category_guess 只能从这里选): " + "、".join(checks.TV_CATEGORIES),
        _fence("META", meta),
        _fence("D", direction),
        f"资料共 {len(prep.parts)} 段:",
        prep.fenced,
    ])


def _vocab() -> dict:
    return {"audience_labels": list(checks.AUDIENCE_LABELS), "stances": list(checks.STANCES)}


def _caps() -> dict:
    return {k: v for k, v in checks.CAPS.items() if k != "card_json"}


def _zhongshu_user(job: JobInput, verified: dict, category: tuple[str, str],
                   regulated: list[str], baseline: list[dict]) -> str:
    data = {
        "project": {"name": checks.tidy_text(job.project_name)[:80],
                    "brand": checks.tidy_text(job.project_brand)[:80]},
        "writer_direction": checks.defuse_fences(checks.tidy_text(job.direction))[:400],
        "category": category[0],
        "regulated": regulated,
        "baseline_red_lines": baseline,
        "verified": verified,
        "vocab": _vocab(),
        "caps": _caps(),
    }
    return "[DATA]\n" + _dump(data) + "\n[/DATA]"


def _menxia_user(prep: Prepared, card: dict, gate: dict) -> str:
    return "\n\n".join([
        f"资料共 {len(prep.parts)} 段:",
        prep.fenced,
        "[CARD]\n" + _dump(card) + "\n[/CARD]",
        "[GATE]\n" + _dump(gate) + "\n[/GATE]",
    ])


def _revise_user(card: dict, issues: list[dict], verified: dict, category: tuple[str, str],
                 baseline: list[dict]) -> str:
    data = {
        "card": card,
        "issues": issues,
        "verified": verified,
        "category": category[0],
        "baseline_red_lines": baseline,
        "vocab": _vocab(),
        "caps": _caps(),
    }
    return "[DATA]\n" + _dump(data) + "\n[/DATA]"


# ── 门下的判词 ────────────────────────────────────────────────────────
def parse_menxia(raw: dict) -> tuple[str, list[dict]]:
    verdict = str(raw.get("verdict") or "").strip().lower()
    issues: list[dict] = []
    for it in raw.get("issues") if isinstance(raw.get("issues"), list) else []:
        if not isinstance(it, dict):
            continue
        path = checks.tidy_text(it.get("path")).strip()[:60]
        sev = str(it.get("severity") or "").strip().lower()
        if not path or sev not in ("hard", "soft"):
            continue
        issues.append({
            "path": path, "severity": sev,
            "problem": checks.tidy_text(it.get("problem")).strip()[:80],
            "fix": checks.tidy_text(it.get("fix")).strip()[:80],
        })
        if len(issues) >= 8:
            break
    return ("revise" if verdict == "revise" else "approve"), issues


_DROPPABLE_LISTS = ("facts", "red_lines", "directions", "tone.use", "tone.avoid", "gaps",
                    "audience.triggers")
_BLANKABLE = ("background", "direction", "distinct", "audience.who", "tone.voice")


def _get_list(card: dict, dotted: str) -> list | None:
    cur: Any = card
    for k in dotted.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(k)
    return cur if isinstance(cur, list) else None


def drop_unresolved(card: dict, paths: list[str]) -> list[dict]:
    """修订后仍在的硬伤从卡上拿掉。基线红线不拿, 方向不拿到少于 3 个。返回 [{path, dropped}]。"""
    out: list[dict] = []
    removals: dict[str, set[int]] = {}
    for p in paths:
        top = checks.top_item_path(p)
        if top and top[0] in _DROPPABLE_LISTS:
            lst = _get_list(card, top[0])
            idx = top[1]
            ok = lst is not None and 0 <= idx < len(lst)
            if ok and top[0] == "red_lines" and isinstance(lst[idx], dict) and lst[idx].get("ref"):
                ok = False
            if ok and top[0] == "directions":
                pending = len(removals.get("directions", set()) | {idx})
                ok = len(lst) - pending >= checks.CAPS["directions.min"]
            if ok:
                removals.setdefault(top[0], set()).add(idx)
            out.append({"path": p, "dropped": ok})
        elif p in _BLANKABLE:
            if p.startswith("audience."):
                card["audience"]["who"] = ""
            elif p.startswith("tone."):
                card["tone"]["voice"] = ""
            else:
                card[p] = ""
            out.append({"path": p, "dropped": True})
        else:
            out.append({"path": p, "dropped": False})
    dropped_facts: set[str] = set()
    for lp, idxs in removals.items():
        lst = _get_list(card, lp)
        for i in sorted(idxs, reverse=True):
            item = lst.pop(i)
            if lp == "facts" and isinstance(item, dict):
                dropped_facts.add(item.get("id"))
    if dropped_facts:
        for d in card.get("directions", []):
            d["fact_ids"] = [x for x in d.get("fact_ids", []) if x not in dropped_facts]
    return out


def _merge_counts(*dicts: dict) -> dict:
    out: dict[str, int] = {}
    for d in dicts:
        for k, v in (d or {}).items():
            out[k] = out.get(k, 0) + int(v)
    return out


# ── 主流程 ────────────────────────────────────────────────────────────
def build_card(job: JobInput, *, llm: LLMClient, settings: Settings,
               should_stop: Callable[[], str | None] = lambda: None) -> BuildResult:
    t_start = time.monotonic()
    ledger = Ledger(settings.max_weighted_tokens)
    caller = _Caller(llm, settings, ledger, should_stop)
    prep = stage0(job)
    sha = job.materials_sha or checks.sha_full("\n\n".join(prep.parts))
    run_extra: dict[str, Any] = {"mode": "full", "chars": prep.total_chars, "parts": len(prep.parts),
                                 "truncated": prep.truncated, "brands_known": len(job.brands)}

    def _meta(mode: str, regulated: list[str]) -> dict:
        return {
            "schema": CARD_SCHEMA, "version": job.version, "mode": mode,
            "parts": prep.meta_parts, "materials_sha8": str(sha)[:8],
            "models": dict(caller.models_used), "regulated": regulated, "built_at": _now_iso(),
        }

    def _fail(cls: str, review: dict | None = None, **extra: Any) -> BuildResult:
        run = ledger.as_run(**run_extra, **extra, ms=int((time.monotonic() - t_start) * 1000),
                            json_retries=caller.json_retries, vendor_swaps=caller.swaps)
        return BuildResult(False, None, review or {}, run, cls)

    # ── 资料太少: 不调模型 ──
    if prep.total_chars < checks.THIN_CHARS:
        category = checks.resolve_category(job.map_categories, job.hints, None)
        regulated = checks.detect_regulated("\n".join(prep.parts) + "\n" + job.direction, category[0])
        baseline = checks.baseline_lines(regulated)
        card = checks.thin_card(category=category, baseline=baseline)
        card["meta"] = _meta("thin", regulated)
        card["review"] = {"verdict": "thin", "rounds": 0, "dropped": {}, "unresolved": []}
        run_extra["mode"] = "thin"
        errs = checks.validate_card(card, baseline_refs=[b["ref"] for b in baseline], mode="thin")
        if errs:
            return _fail("invalid_card", invalid=errs)
        run = ledger.as_run(**run_extra, ms=int((time.monotonic() - t_start) * 1000))
        return BuildResult(True, card, {"verdict": "thin", "rounds": 0, "issues": []}, run)

    try:
        # ── 太子 + D1 ──
        raw = caller.json("taizi", prompt("taizi"), _taizi_user(job, prep))
        verified, d1 = checks.apply_d1(raw, prep.key)
        category = checks.resolve_category(job.map_categories, job.hints, verified.get("category_guess"))
        regulated = checks.detect_regulated("\n".join(prep.parts) + "\n" + job.direction, category[0])
        baseline = checks.baseline_lines(regulated)
        refs = [b["ref"] for b in baseline]
        allowed = checks.verified_quote_digits(verified) | checks.allowed_digits(
            t for b in baseline for t in (b["rule"], b["instead"]))
        kept = {k: len(verified.get(k, [])) for k in checks.D1_SPEC}

        # ── 中书 + D2 ──
        draft = caller.json("zhongshu", prompt("zhongshu"),
                            _zhongshu_user(job, verified, category, regulated, baseline))
        card, d2a = checks.apply_d2(draft, verified=verified, category=category,
                                    baseline=baseline, brands=job.brands)
        errs = checks.validate_card(card, baseline_refs=refs, allowed=allowed, brands=job.brands)

        # ── 门下 ──
        gate = {"d1_dropped": d1, "d1_kept": kept, "d2": d2a, "invalid": errs}
        mx = caller.json("menxia", prompt("menxia"), _menxia_user(prep, card, gate))
        verdict, issues = parse_menxia(mx)
        hard = [i for i in issues if i["severity"] == "hard"]
        forced = [{"path": e, "severity": "hard", "problem": "卡片校验没过: " + e, "fix": "按 caps 和词表改到合格"}
                  for e in errs]
        need_revise = (verdict == "revise" and bool(hard)) or bool(forced)
        rounds = 1
        unresolved: list[dict] = []
        d2b: dict = {}
        budget_skip = False
        if need_revise:
            ask = hard + [i for i in issues if i["severity"] == "soft"] + forced
            before = checks.deepcopy_card(card)
            try:
                rv = caller.json("revise", prompt("revise"),
                                 _revise_user(before, ask, verified, category, baseline))
            except BudgetExceeded:
                # 修订付不起: 卡本身合格(过了闸门)就不白扔, 把门下的硬伤直接拿掉; 不合格照样 failed。
                if forced:
                    raise
                budget_skip = True
                unresolved = drop_unresolved(card, list(dict.fromkeys(i["path"] for i in hard)))
            else:
                rev_card = rv.get("card") if isinstance(rv.get("card"), dict) else rv
                fixed = {checks.tidy_text(p).strip() for p in rv.get("fixed") or [] if isinstance(p, str)}
                card, d2b = checks.apply_d2(rev_card, verified=verified, category=category,
                                            baseline=baseline, brands=job.brands)
                rounds = 2
                left = [i["path"] for i in hard
                        if i["path"] not in fixed
                        or (checks.get_path(before, i["path"]) is not None
                            and checks.get_path(before, i["path"]) == checks.get_path(card, i["path"]))]
                unresolved = drop_unresolved(card, list(dict.fromkeys(left)))
    except BudgetExceeded:
        return _fail("budget")
    except StageFailed as e:
        return _fail(e.cls)

    if budget_skip:
        review_verdict = "unrevised_budget"
    else:
        review_verdict = "approved" if not need_revise else ("revised" if not unresolved else "revised_unresolved")
    dropped = _merge_counts({f"d1_{k}": v for k, v in d1.items()},
                            {f"d2_{k}": v for k, v in d2a.items()},
                            {f"d2r_{k}": v for k, v in d2b.items()})
    card["meta"] = _meta("full", regulated)
    card["review"] = {"verdict": review_verdict, "rounds": rounds, "dropped": dropped,
                      "unresolved": unresolved}
    row_review = {"verdict": review_verdict, "menxia_verdict": verdict, "rounds": rounds,
                  "issues": issues, "forced": [f["path"] for f in forced], "unresolved": unresolved}
    errs = checks.validate_card(card, baseline_refs=refs, allowed=allowed, brands=job.brands)
    if errs:
        return _fail("invalid_card", review=row_review, invalid=errs, dropped=dropped)
    run = ledger.as_run(**run_extra, ms=int((time.monotonic() - t_start) * 1000), dropped=dropped,
                        kept=kept, json_retries=caller.json_retries, vendor_swaps=caller.swaps,
                        category_basis=category[1], regulated_n=len(regulated))
    return BuildResult(True, card, row_review, run)
