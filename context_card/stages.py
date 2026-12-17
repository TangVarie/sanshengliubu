"""背景卡的流水线: S0 → 太子 → D1 → 中书 → D2 → 门下 → (中书修订 → D2)。

平常 3 次模型调用, 最多 4 次。补调只有三种, 每一次都单独记账(run.stages 一次一行):
「JSON 坏了 / 门下的判词读不懂」重调一次、瞬时错误(超时 / 5xx / 限流)同一家最多再试两次、
这一家不通(内容过滤、欠费 / 停号、钥匙、没配、请求被拒, 或瞬时重试用完)换这一步的另一家一次(那一家照样有瞬时重试)。
没有第二轮门下: 修订后仍在的硬伤从卡上拿掉, 记进 review.unresolved(ssll v0.37.4 末轮放行)。
硬伤按**内容**认(事实按 id, 其余按那一项的文字), 不按下标 —— 修订删了前面一项、下标挪了, 也认得出那一项还在不在。

失败类别(写进 project_context.error_class, 只有类别没有文字):
  invalid_json   同一岗位连续两次拿不到合法 JSON(只重调, 从不修补); 门下的 verdict 不是 approve / revise、
                 或者 revise 却没有一条读得懂的 issue, 也算
  truncated      输出写到上限被截断(stop_reason=max_tokens)、JSON 不完整: 不重调(同样的输入和上限多半还截断),
                 立即停。是系统这边的问题(太子、门下思考得太长把上限吃满 / 上限定小了), 重传没用。
                 上限是被这一版剩下的预算压低的, 算 budget 不算 truncated(压低上限的全是超时估算时算 timeout, 见下)
  content_filter / balance / auth / not_configured / timeout / vendor_error / bad_request
                 两家都不通时, 记最后那一家的类别。balance / auth / not_configured 是要人处理的账户问题;
                 timeout / vendor_error 可再认领一次(下一次认领连太子都付不起时不放回, 直接 failed, 类别照记)。
                 预算不够了、但这一行有过超时按最坏情况估的花费(同一步、前面的岗位、之前几次认领都算, 累计在
                 run.est_weighted_tokens), 而且去掉这部分就够: 也记 timeout 不记 budget(挤掉预算的是那几笔估算)
  budget         加权 token 超上限(整行累计, 含之前几次认领), 立即停, 不再发任何调用
  invalid_card   修订后的卡仍不过校验(最后一道是写作台 deskcore/context.py 的 validate 本身, 带这一版的资料原文)
                 —— 不合格的卡永远不落 ready
  lost_claim     认领被别人收回(心跳失败 / 行被退掉或被人改了)
  stopping       worker 正在停机(放回 pending, 这一次认领退还)
  (runner 写回时另有 superseded: 同项目已经有更新的一版, 这一版不再整理; stale / attempts: 僵尸回收与次数用完)
修订那一步付不起(budget)或不通(上面这些类别; 停机、认领被收回除外)时, 卡本身合格(过了闸门)就不白扔:
门下的硬伤直接拿掉, review.verdict 记 unrevised_budget / unrevised_failed(run.revise_failed 记是哪一类)。
"""

from __future__ import annotations

import copy
import json
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from context_card import CARD_SCHEMA, checks
from context_card.llm import LLMClient, LLMError
from context_card.settings import Settings, cost_usd, token_weights, weighted_tokens

PROMPTS_DIR = Path(__file__).with_name("prompts")
# 估算输入 token: 中文约 0.7 token/字, 提示词夹着英文键名, 取 0.9 偏保守。
_TOKENS_PER_CHAR = 0.9
_MIN_OUTPUT_TOKENS = 1000
RETRYABLE = frozenset({"timeout", "vendor_error", "stopping", "internal"})
# 同一次调用遇到瞬时错误(超时 / 5xx / 限流)最多试几次; 每次都记进 run.stages。
TRANSIENT_ATTEMPTS = 3
RETRY_INITIAL_WAIT = 2.0
RETRY_MAX_WAIT = 30.0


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


def prior_spend(run: Any) -> dict:
    """行上 run jsonb 记的、这一行之前几次认领已经花掉的(累计值): {"weighted", "cost_usd", "calls", "est_weighted"}。
    est_weighted 是 weighted 里超时按最坏情况估的那部分(没拿到用量的请求)。"""
    run = run if isinstance(run, dict) else {}

    def _num(key: str, cast: Callable[[Any], Any]) -> Any:
        try:
            return max(cast(0), cast(run.get(key) or 0))
        except (TypeError, ValueError):
            return cast(0)
    return {"weighted": _num("weighted_tokens", int), "cost_usd": _num("cost_usd", float),
            "calls": _num("llm_calls", int), "est_weighted": _num("est_weighted_tokens", int)}


class Ledger:
    """逐岗位记账: 模型、token、耗时、成本。只有数, 没有文字。成本和加权 token 都按 settings.PRICE_PER_M 的实价算。

    加权上限管的是**一行**(这一版资料)的全部认领, 不是一次认领: ``prior`` 是这一行之前几次认领已经花掉的
    (行上 run 里的累计值), 从它往上记。写回的 weighted_tokens / cost_usd / llm_calls 都是累计值,
    prior_* 是之前的那部分, stages 只列这一次认领的请求。est_weighted_tokens(也是累计值)是其中超时按最坏情况估的那部分,
    预算不够时用来判断该记 timeout 还是 budget(squeezed_by_timeouts)。

    心跳线程和停机交回时会从另一个线程读 as_run(), 所以读写都在锁里; 正在路上的那个请求(发出去了还没回来)
    在 as_run() 里按最坏情况(输入估算 + 输出上限)算进去、标 in_flight —— 进程这时被杀, 厂商照样可能计费。"""

    def __init__(self, cap: int, *, prior: dict | None = None):
        p = prior or {}
        self._lock = threading.RLock()
        self._inflight: dict | None = None
        self.cap = int(cap)
        self.stages: list[dict] = []
        self.prior_weighted = int(p.get("weighted") or 0)
        self.prior_cost_usd = float(p.get("cost_usd") or 0.0)
        self.prior_calls = int(p.get("calls") or 0)
        self.weighted = self.prior_weighted
        self.cost_usd = self.prior_cost_usd
        self.calls = self.prior_calls
        self.est_weighted = min(int(p.get("est_weighted") or 0), self.weighted)

    def _allowed(self, spent: int, est_input: int, max_tokens: int, model: str) -> int:
        w_in, w_out = token_weights(model)
        room = self.cap - spent - est_input * w_in
        return min(int(max_tokens), int(room / w_out)) if room > 0 else 0

    def preflight(self, est_input: int, max_tokens: int, model: str) -> int:
        """发之前: 按这个模型的实价, 剩下的预算还够写多少输出(不超过岗位上限)。不够 _MIN_OUTPUT_TOKENS 就不发。"""
        allowed = self._allowed(self.weighted, est_input, max_tokens, model)
        if allowed < _MIN_OUTPUT_TOKENS:
            raise BudgetExceeded()
        return allowed

    def squeezed_by_timeouts(self, est_input: int = 0, max_tokens: int = 0, model: str = "",
                             need: int = _MIN_OUTPUT_TOKENS) -> bool:
        """预算不够了, 怪不怪超时: 这一行(含之前几次认领)有超时按最坏情况估的花费, 而且去掉这部分预算就够。
        不给 model: 问的是已经超了上限那一刻(去掉估算还在上限内吗); 给了: 问这一步发之前, 去掉估算能不能给到
        need 个输出 token。只用来定类别, 不改记账。"""
        with self._lock:
            est, spent = self.est_weighted, self.weighted
        if est <= 0:
            return False
        if not model:
            return spent - est <= self.cap
        return self._allowed(spent - est, est_input, max_tokens, model) >= need

    @staticmethod
    def _row(stage: str, model: str, input_tokens: int, output_tokens: int, ms: int, ok: bool,
             cls: str | None, estimated: bool) -> tuple[dict, float]:
        cost = cost_usd(model, input_tokens, output_tokens) if (input_tokens or output_tokens) else 0.0
        return {"stage": stage, "model": model, "in": int(input_tokens), "out": int(output_tokens),
                "ms": int(ms), "cost_usd": round(cost, 6), "ok": bool(ok), "class": cls, "est": bool(estimated)}, cost

    def begin(self, *, stage: str, model: str, est_input: int, max_tokens: int) -> None:
        """一个请求发出去了(还没回来)。"""
        with self._lock:
            self._inflight = {"stage": stage, "model": model, "in": int(est_input), "out": int(max_tokens),
                              "t0": time.monotonic()}

    def record(self, *, stage: str, model: str, input_tokens: int = 0, output_tokens: int = 0,
               ms: int = 0, ok: bool = True, cls: str | None = None, estimated: bool = False,
               cut: bool = False, thought: bool = False, status: int | None = None, exc: str = "") -> None:
        """记一次请求(回来了的)。estimated=True: 没拿到用量(客户端超时), 按发出去的输入估算 + 输出上限计 ——
        厂商可能照样计费, 预算按最坏情况扣, 加权上限才是硬上限。
        cut: 写到输出上限被截断了; thought: 回应里有思考块。两样只在为真时进这一行(只有布尔, 没有文字)。
        status / exc: 失败时厂商回的 HTTP 状态码和异常类型名(比如 429、RateLimitError), 有才进这一行 ——
        只有数字和类名, 报错正文照旧不进。"""
        row, cost = self._row(stage, model, input_tokens, output_tokens, ms, ok, cls, estimated)
        if cut:
            row["cut"] = True
        if thought:
            row["thought"] = True
        if isinstance(status, int) and not isinstance(status, bool):
            row["status"] = status
        if exc and isinstance(exc, str) and exc.isidentifier():
            row["exc"] = exc[:60]
        w = weighted_tokens(model, input_tokens, output_tokens)
        with self._lock:
            self._inflight = None
            self.calls += 1
            self.weighted += w
            if estimated:
                self.est_weighted += w
            self.cost_usd += cost
            self.stages.append(row)

    def mark_last(self, cls: str) -> None:
        with self._lock:
            if self.stages:
                self.stages[-1]["ok"] = False
                self.stages[-1]["class"] = cls

    def over(self) -> bool:
        return self.weighted > self.cap

    def as_run(self, **extra: Any) -> dict:
        with self._lock:
            stages = [dict(x) for x in self.stages]
            calls, weighted, cost, est = self.calls, self.weighted, self.cost_usd, self.est_weighted
            f = dict(self._inflight) if self._inflight else None
        if f:
            row, c = self._row(f["stage"], f["model"], f["in"], f["out"],
                               int((time.monotonic() - f["t0"]) * 1000), False, "in_flight", True)
            stages.append(row)
            calls, weighted, cost = calls + 1, weighted + weighted_tokens(f["model"], f["in"], f["out"]), cost + c
        out = {
            "stages": stages,
            "llm_calls": calls,
            "weighted_tokens": weighted,
            # 路上那个请求(in_flight)不算进来: 那是停机时的最坏估算, 不是超时。
            "est_weighted_tokens": est,
            "max_weighted_tokens": self.cap,
            "cost_usd": round(cost, 6),
            "prior_calls": self.prior_calls,
            "prior_weighted": self.prior_weighted,
            "prior_cost_usd": round(self.prior_cost_usd, 6),
        }
        out.update(extra)
        return out


def restart_affordable(materials: str, settings: Settings, run: Any) -> bool:
    """放回 pending 之前: 下一次认领从太子重来, 按这一行已经记下的花费(run 里的累计值, 含超时按最坏情况估的),
    太子那一步还发不发得出去。发不出去就不用放回了 —— 下一次认领 0 调用就会以 budget 停, 还把真正的原因盖掉。
    输入只按太子提示词 + 资料字数估(比实际发的略少): 估低了顶多多放回一次, 不会把付得起的挡掉。"""
    if len(materials or "") < checks.THIN_CHARS:
        return True                                     # 资料太少不调模型
    est_in = int((len(prompt("taizi")) + min(len(materials or ""), checks.MAX_MATERIALS_CHARS)) * _TOKENS_PER_CHAR)
    ledger = Ledger(settings.max_weighted_tokens, prior=prior_spend(run))
    try:
        ledger.preflight(est_in, settings.stage_max_tokens["taizi"], settings.stage_models["taizi"][0])
    except BudgetExceeded:
        return False
    return True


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
    index: checks.MaterialIndex
    truncated: bool
    meta_parts: list[dict]


def stage0(job: JobInput) -> Prepared:
    """切段 + 逐段去控制字符 + 围栏 + 比对索引。超出 40k 的部分不进模型(deskcore 入库时已卡,
    这里兜底)。发给模型的是原字形; 引文核对用比对键(全半角、空白、标点差异不算错, 数字和数字符号算)。
    先切后 tidy: parts 的 offset / chars 量的是库里原样的 materials, 先删零宽字符、并 CRLF 就对不上了。"""
    raw_parts = checks.split_parts(job.materials, job.parts_meta)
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
        index=checks.MaterialIndex(parts),
        truncated=truncated,
        meta_parts=[{"sha8": checks.sha8(p), "chars": len(p)} for p in parts],
    )


# ── 调用 ──────────────────────────────────────────────────────────────
class _Caller:
    def __init__(self, llm: LLMClient, settings: Settings, ledger: Ledger,
                 should_stop: Callable[[], str | None], sleep: Callable[[float], Any] = time.sleep):
        self.llm = llm
        self.settings = settings
        self.ledger = ledger
        self.should_stop = should_stop
        self.sleep = sleep
        self.models_used: dict[str, str] = {}
        self.swaps = 0
        self.json_retries = 0
        self.transient_retries = 0

    def json(self, stage: str, system: str, user: str, parse: Callable[[dict], Any] | None = None) -> Any:
        """调一个岗位, 拿回 JSON 对象(给了 parse 就再过一道 parse, 它抛 ValueError 当坏 JSON)。
        每次请求都进账本: 成功的按厂商回报的用量, 超时的按最坏情况估, 其余失败记 0 token。"""
        from pipeline.agents.kimi_client import _extract_json

        primary, alt = self.settings.stage_models[stage]
        model = primary
        swapped = False
        json_retry = False
        transient = 0
        est_in = int(len(system + user) * _TOKENS_PER_CHAR)
        cap = int(self.settings.stage_max_tokens[stage])

        def _short(**kw: Any) -> Exception:
            # 预算不够了。这一行有过超时(没拿到用量, 按「输入估算 + 输出上限」最坏情况扣的; 这一步、前面的岗位、之前几次
            # 认领都算), 而且去掉那几笔估算就够: 挤掉预算的是估算, 真正的原因是中转超时 —— 记 timeout(可再认领一次),
            # 不记 budget, 不然运营面板叫人删资料、调上限, 方向错了。只改类别, 不改记账: 估算照扣, 加权上限照样是硬上限。
            return StageFailed("timeout") if self.ledger.squeezed_by_timeouts(**kw) else BudgetExceeded()

        while True:
            stop = self.should_stop()
            if stop:
                raise StageFailed(stop)
            try:
                max_tokens = self.ledger.preflight(est_in, cap, model)
            except BudgetExceeded:
                raise _short(est_input=est_in, max_tokens=cap, model=model) from None
            # 上限被剩下的预算压低了, 而且去掉超时估算就能给满: 这一步要是截断了, 怪的是超时(发之前算, 不算这次的用量)。
            cap_cut_by_timeouts = max_tokens < cap and self.ledger.squeezed_by_timeouts(
                est_input=est_in, max_tokens=cap, model=model, need=cap)
            t0 = time.monotonic()
            self.ledger.begin(stage=stage, model=model, est_input=est_in, max_tokens=max_tokens)
            try:
                r = self.llm.complete(stage=stage, model=model, system=system, user=user,
                                      max_tokens=max_tokens)
            except LLMError as e:
                billed = e.cls == "timeout"
                self.ledger.record(stage=stage, model=model, input_tokens=est_in if billed else 0,
                                   output_tokens=max_tokens if billed else 0,
                                   ms=int((time.monotonic() - t0) * 1000), ok=False, cls=e.cls, estimated=billed,
                                   status=e.status, exc=e.exc_type)
                if self.ledger.over():
                    raise _short() from None
                if e.transient and transient < TRANSIENT_ATTEMPTS - 1:
                    transient += 1
                    self.transient_retries += 1
                    self.sleep(min(RETRY_INITIAL_WAIT * 2 ** (transient - 1), RETRY_MAX_WAIT))
                    continue
                # 这一家不通(内容过滤、欠费 / 停号、钥匙、没配、请求被拒, 或瞬时错误重试用完): 换这一步的另一家一次,
                # 那一家照样有自己的瞬时重试。12-14 HATHERINE 两版都是中书的 Kimi 每次不到一秒就被拒、三次用完就整版失败,
                # 备用的 DeepSeek 一次没试过。
                if not swapped and alt and alt != model:
                    model, swapped, transient = alt, True, 0
                    self.swaps += 1
                    continue
                raise StageFailed(e.cls) from None
            cut = str(r.get("stop_reason") or "") == "max_tokens"
            self.ledger.record(stage=stage, model=model,
                               input_tokens=int(r.get("input_tokens") or 0),
                               output_tokens=int(r.get("output_tokens") or 0),
                               ms=int((time.monotonic() - t0) * 1000),
                               cut=cut, thought=bool(r.get("thought")))
            self.models_used[stage] = model
            if self.ledger.over():
                raise _short()
            text = str(r.get("text") or "")
            data = _extract_json(text) if text else {"_parse_error": "empty"}
            extracted = isinstance(data, dict) and "_parse_error" not in data
            ok = extracted
            if ok and parse is not None:
                try:
                    return parse(data)
                except ValueError:
                    ok = False
            if not extracted and cut:
                # 写到上限被截断、JSON 拿不出来: 同样的输入、同样的上限再调一次多半还截断, 不白花第二次。上限是被
                # 这一版剩下的预算压低的 → 算 budget(修订那一步走「付不起就不修」; 压低上限的全是超时估算时算 timeout,
                # 见 cap_cut_by_timeouts); 否则 truncated(系统问题, 重传没用)。
                # JSON 拿得出来、只是内容读不懂(门下的 verdict 不对)的, 哪怕也写到了上限, 照旧当坏 JSON 重调一次。
                self.ledger.mark_last("truncated")
                if max_tokens < cap:
                    raise StageFailed("timeout") if cap_cut_by_timeouts else BudgetExceeded()
                raise StageFailed("truncated")
            if not ok:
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
_SOFT_WORDS = frozenset({"soft", "minor", "low", "nit", "suggestion", "轻微", "软", "建议"})


def parse_menxia(raw: Any) -> tuple[str, list[dict]]:
    """门下的判词 → (verdict, issues)。读不懂就抛 ValueError(调用方当坏 JSON: 重调一次, 再不行 failed(invalid_json)):
    verdict 不是 approve / revise; issues 不是数组; revise 却没有一条读得懂的 issue(path 认不出的那条不算)。
    severity 认不出(critical / major / 缺省 …)一律按 hard —— 门下点了名的问题, 宁可多改一次。"""
    if not isinstance(raw, dict):
        raise ValueError("not_object")
    verdict = str(raw.get("verdict") or "").strip().lower()
    if verdict not in ("approve", "revise"):
        raise ValueError("verdict")
    items = raw.get("issues")
    if items is None:
        items = []
    if not isinstance(items, list):
        raise ValueError("issues")
    issues: list[dict] = []
    seen: set[str] = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        path = checks.tidy_text(it.get("path")).strip()[:60]
        if not path or checks.parse_path(path) is None or path in seen:
            continue
        seen.add(path)
        sev = str(it.get("severity") or "").strip().lower()
        issues.append({
            "path": path, "severity": "soft" if sev in _SOFT_WORDS else "hard",
            "problem": checks.tidy_text(it.get("problem")).strip()[:80],
            "fix": checks.tidy_text(it.get("fix")).strip()[:80],
        })
        if len(issues) >= 8:
            break
    if verdict == "revise" and not issues:
        raise ValueError("revise_without_issue")
    return verdict, issues


# ── 修订后仍在的硬伤 ──────────────────────────────────────────────────
_LISTS = ("facts", "red_lines", "directions", "tone.use", "tone.avoid", "gaps", "audience.triggers",
          "audience.labels")
_SCALARS = ("background", "direction", "distinct", "audience.who", "tone.voice", "tone.stance")
_TEXT_FIELDS = frozenset({"text", "rule", "instead", "name", "angle", "why"})
_MAIN_FIELD = {"facts": "text", "red_lines": "rule", "directions": "angle", "tone.avoid": "text"}
_IDENTITY = {"facts": ("id",), "red_lines": ("ref", "rule"), "directions": ("name",), "tone.avoid": ("text",)}


def _where(path: str) -> tuple:
    """门下给的路径指向哪: ("item", 列表, 下标, 字段|None) / ("list", 列表) / ("scalar", 字段) /
    ("category",) / ("group", "audience"|"tone") / ("unknown",)。"""
    toks = checks.parse_path(path)
    if not toks:
        return ("unknown",)
    names = [k for k, _ in toks]
    for n, (_k, idx) in enumerate(toks):
        if idx is not None:
            lp = ".".join(names[:n + 1])
            rest = names[n + 1:]
            if lp in _LISTS and len(rest) <= 1:
                return ("item", lp, idx, rest[0] if rest else None)
            return ("unknown",)
    dotted = ".".join(names)
    if dotted in _LISTS:
        return ("list", dotted)
    if dotted in _SCALARS:
        return ("scalar", dotted)
    if dotted in ("category", "category.tv", "category.basis"):
        return ("category",)
    if dotted in ("audience", "tone"):
        return ("group", dotted)
    return ("unknown",)


def _get(card: dict, dotted: str) -> Any:
    cur: Any = card
    for k in dotted.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(k)
    return cur


def _get_list(card: dict, dotted: str) -> list | None:
    cur = _get(card, dotted)
    return cur if isinstance(cur, list) else None


def _same_flagged(lp: str, field: str | None, flagged: Any, item: Any) -> bool:
    """修订后的 item 是不是门下点名的那一项、点名的那个字段还是原样。"""
    if not isinstance(flagged, dict):
        return item == flagged
    if not isinstance(item, dict):
        return False
    f = field or _MAIN_FIELD.get(lp)
    if f in _TEXT_FIELDS:
        v = flagged.get(f)
        return bool(v) and item.get(f) == v
    same_item = any(flagged.get(k) and item.get(k) == flagged.get(k) for k in _IDENTITY.get(lp, ()))
    return same_item and (f is None or item.get(f) == flagged.get(f))


def _canon(x: Any) -> Any:
    """比「改没改」用: 列表不计顺序。"""
    if isinstance(x, dict):
        return {k: _canon(v) for k, v in x.items()}
    if isinstance(x, list):
        return sorted((_canon(v) for v in x), key=lambda v: json.dumps(v, ensure_ascii=False, sort_keys=True))
    return x


def settle_issues(before: dict, after: dict, hard: list[dict]) -> list[dict]:
    """门下的每条硬伤: 在 after(修订后的卡; 没修订就是同一张卡)上还在的就拿掉。返回 review.unresolved。

    按内容认, 不按下标: 列表项拿 before[路径] 那一项的文字(事实 / 方向 / 红线按 id / 名字 / 条文认非文字字段)
    去 after 里找。找不到 = 改掉了或删掉了(不记); 找到 = 没改好, 拿掉({"dropped": true})。
    拿不掉的只有两种, 都是设计如此: 基线红线(法规底线, 门下不能删)、来自 TV 映射 / 品牌表的品类(比资料更权威)。
    路径对不上卡的记 {"dropped": false, "why": "no_such_path" | "unknown_path"} —— 那里本来就没有东西会被渲染。
    """
    out: list[dict] = []
    removals: dict[str, set[int]] = {}
    cleared: set[str] = set()
    # 认「改没改 / 还在不在」一律看修订后、还没开始拿的那张(rev); 拿掉只动 after。原来边拿边比: 先点 tone.voice 再点
    # 整个 tone, voice 刚被这里清掉, 整组就被当成模型改过了, 组里别的东西留下(Codex 12-08)。
    rev = copy.deepcopy(after)
    for issue in hard:
        p = issue["path"]
        w = _where(p)
        if w[0] == "item":
            _, lp, idx, field = w
            lb = _get_list(before, lp)
            if lb is None or not 0 <= idx < len(lb):
                out.append({"path": p, "dropped": False, "why": "no_such_path"})
                continue
            la = _get_list(rev, lp) or []
            hits = [i for i, it in enumerate(la) if _same_flagged(lp, field, lb[idx], it)]
            if lp == "red_lines" and any(isinstance(la[i], dict) and la[i].get("ref") for i in hits):
                hits = [i for i in hits if not (isinstance(la[i], dict) and la[i].get("ref"))]
                if not hits:
                    out.append({"path": p, "dropped": False, "why": "baseline"})
                    continue
            if hits:
                removals.setdefault(lp, set()).update(hits)
                out.append({"path": p, "dropped": True})
        elif w[0] == "list":
            # 整个列表点名: 和单项一样按内容认 —— 修订后还留着的原项都算没改好, 拿掉; 只调了顺序、或只改了其中几项,
            # 留下的原项照样拿掉(Codex 12-08: 原来列表一变就当改好了, 倒个顺序就过)。
            lp = w[1]
            lb, la = _get_list(before, lp) or [], _get_list(rev, lp) or []
            kept = [i for i, it in enumerate(la) if any(_same_flagged(lp, None, b, it) for b in lb)]
            idxs = {i for i in kept if not (lp == "red_lines" and isinstance(la[i], dict) and la[i].get("ref"))}
            if idxs:
                removals.setdefault(lp, set()).update(idxs)
                out.append({"path": p, "dropped": True})
            elif la and la == lb:
                out.append({"path": p, "dropped": False, "why": "baseline"})
        elif w[0] == "scalar":
            v = _get(rev, w[1])
            if not v or v != _get(before, w[1]):
                continue
            head, _, leaf = w[1].rpartition(".")
            holder = after.get(head) if head else after
            if leaf == "stance":
                holder.pop("stance", None)
            else:
                holder[leaf] = ""
            out.append({"path": p, "dropped": True})
        elif w[0] == "category":
            cat = rev.get("category") or {}
            if cat != before.get("category") or cat.get("tv") == checks.CATEGORY_OTHER:
                continue
            if cat.get("basis") == "model":
                after["category"] = {"tv": checks.CATEGORY_OTHER, "basis": "model"}
                out.append({"path": p, "dropped": True})
            else:
                out.append({"path": p, "dropped": False, "why": "authoritative"})
        elif w[0] == "group":
            g = w[1]
            if _canon(rev.get(g)) != _canon(before.get(g)):        # 只调了里面列表的顺序不算改
                continue
            after[g] = ({"labels": [], "who": "", "triggers": []} if g == "audience"
                        else {"voice": "", "use": [], "avoid": []})
            cleared.add(g)
            out.append({"path": p, "dropped": True})
        else:
            out.append({"path": p, "dropped": False, "why": "unknown_path"})
    dropped_facts: set[str] = set()
    for lp, idxs in removals.items():
        if any(lp.startswith(g + ".") for g in cleared):   # 整组清空了, 组里排着的项不用再拿(Codex 12-08: 原来 pop 到空列表上)
            continue
        lst = _get_list(after, lp) or []
        for i in sorted(idxs, reverse=True):
            item = lst.pop(i)
            if lp == "facts" and isinstance(item, dict):
                dropped_facts.add(item.get("id"))
    if dropped_facts:
        for d in after.get("directions", []):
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
               should_stop: Callable[[], str | None] = lambda: None,
               sleep: Callable[[float], Any] = time.sleep, ledger: Ledger | None = None) -> BuildResult:
    """``ledger``: runner 传进来的账本(从这一行之前花掉的往上记, 心跳和停机时读它); 不传就从 0 记。"""
    t_start = time.monotonic()
    ledger = ledger if ledger is not None else Ledger(settings.max_weighted_tokens)
    caller = _Caller(llm, settings, ledger, should_stop, sleep)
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
                            json_retries=caller.json_retries, vendor_swaps=caller.swaps,
                            transient_retries=caller.transient_retries)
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
        errs = checks.validate_card(card, baseline_refs=[b["ref"] for b in checks.baseline_must(baseline)],
                                    mode="thin", materials=job.materials)
        if errs:
            return _fail("invalid_card", invalid=errs)
        run = ledger.as_run(**run_extra, ms=int((time.monotonic() - t_start) * 1000),
                            category_basis=category[1], regulated_n=len(regulated))
        return BuildResult(True, card, {"verdict": "thin", "rounds": 0, "issues": []}, run)

    try:
        # ── 太子 + D1 ──
        raw = caller.json("taizi", prompt("taizi"), _taizi_user(job, prep))
        verified, d1 = checks.apply_d1(raw, prep.index)
        category = checks.resolve_category(job.map_categories, job.hints, verified.get("category_guess"))
        regulated = checks.detect_regulated("\n".join(prep.parts) + "\n" + job.direction, category[0])
        baseline = checks.baseline_lines(regulated)
        refs = [b["ref"] for b in checks.baseline_must(baseline)]
        allowed = checks.verified_quote_digits(verified)
        kept = {k: len(verified.get(k, [])) for k in checks.D1_SPEC}

        # ── 中书 + D2 ──
        draft = caller.json("zhongshu", prompt("zhongshu"),
                            _zhongshu_user(job, verified, category, regulated, baseline))
        card, d2a = checks.apply_d2(draft, verified=verified, category=category,
                                    baseline=baseline, brands=job.brands, writer_direction=job.direction)
        errs = checks.validate_card(card, baseline_refs=refs, allowed=allowed, brands=job.brands,
                                    materials=job.materials)

        # ── 门下 ──
        gate = {"d1_dropped": d1, "d1_kept": kept, "d2": d2a, "invalid": errs}
        verdict, issues = caller.json("menxia", prompt("menxia"), _menxia_user(prep, card, gate),
                                      parse=parse_menxia)
        hard = [i for i in issues if i["severity"] == "hard"]
        forced = [{"path": e, "severity": "hard", "problem": "卡片校验没过: " + e, "fix": "按 caps 和词表改到合格"}
                  for e in errs]
        need_revise = bool(hard) or bool(forced)
        rounds = 1
        unresolved: list[dict] = []
        d2b: dict = {}
        budget_skip = False
        revise_failed: str | None = None
        before = checks.deepcopy_card(card)
        if need_revise:
            ask = hard + [i for i in issues if i["severity"] == "soft"] + forced
            try:
                rv = caller.json("revise", prompt("revise"),
                                 _revise_user(before, ask, verified, category, baseline))
            except BudgetExceeded:
                # 修订付不起: 卡本身合格(过了闸门)就不白扔, 把门下的硬伤直接拿掉; 不合格照样 failed。
                if forced:
                    raise
                budget_skip = True
            except StageFailed as e:
                # 修订这一步不通(中转出错 / 超时 / 截断 / 被拒 / JSON 两次坏): 和付不起修订一样, 卡本身合格就不白扔,
                # 门下的硬伤直接拿掉(原来整版作废, vendor_error / timeout 还会整版重跑一遍)。不合格的卡、停机、
                # 认领被收回照旧整版停。截断照样在 run.stages 那一行记 truncated(D-218), run 里另记 revise_failed。
                if forced or e.cls in ("stopping", "lost_claim"):
                    raise
                revise_failed = e.cls
                run_extra["revise_failed"] = e.cls
            else:
                rev_card = rv.get("card") if isinstance(rv.get("card"), dict) else rv
                card, d2b = checks.apply_d2(rev_card, verified=verified, category=category,
                                            baseline=baseline, brands=job.brands, writer_direction=job.direction)
                rounds = 2
        unresolved = settle_issues(before, card, hard)
        settle_counts: Any = Counter()
        checks.finalize(card, brands=job.brands, counts=settle_counts)
    except BudgetExceeded:
        return _fail("budget")
    except StageFailed as e:
        return _fail(e.cls)

    if budget_skip:
        review_verdict = "unrevised_budget"
    elif revise_failed:
        review_verdict = "unrevised_failed"
    elif not need_revise:
        review_verdict = "approved"
    else:
        review_verdict = "revised" if not any(u["dropped"] for u in unresolved) else "revised_unresolved"
    dropped = _merge_counts({f"d1_{k}": v for k, v in d1.items()},
                            {f"d2_{k}": v for k, v in d2a.items()},
                            {f"d2r_{k}": v for k, v in d2b.items()},
                            {f"settle_{k}": v for k, v in settle_counts.items() if v})
    # 审议这一轮(修订删掉的、没改好被拿掉的)少了几个方向, 下限就放宽几个(写作台不要求下限); 别的情况仍要 3 个起。
    lost_dirs = max(0, len(before.get("directions", [])) - len(card.get("directions", []))) if need_revise else 0
    min_dirs = max(0, checks.CAPS["directions.min"] - lost_dirs)
    card["meta"] = _meta("full", regulated)
    card["review"] = {"verdict": review_verdict, "rounds": rounds, "dropped": dropped,
                      "unresolved": unresolved}
    row_review = {"verdict": review_verdict, "menxia_verdict": verdict, "rounds": rounds,
                  "issues": issues, "forced": [f["path"] for f in forced], "unresolved": unresolved}
    # 最后一道: 本仓的规则 + 写作台 validate 本身(带这一版的资料原文, 和写作台简报那条路一样核出处)。
    errs = checks.validate_card(card, baseline_refs=refs, allowed=allowed, brands=job.brands,
                                min_directions=min_dirs, materials=job.materials)
    if errs:
        return _fail("invalid_card", review=row_review, invalid=errs, dropped=dropped)
    run = ledger.as_run(**run_extra, ms=int((time.monotonic() - t_start) * 1000), dropped=dropped,
                        kept=kept, json_retries=caller.json_retries, vendor_swaps=caller.swaps,
                        transient_retries=caller.transient_retries,
                        category_basis=category[1], regulated_n=len(regulated))
    return BuildResult(True, card, row_review, run)
