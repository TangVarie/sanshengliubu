"""背景卡认领线程。和 worker 的 run 槽位(WORKER_MAX_CONCURRENT_RUNS)互不相干:
一条独立线程、一次只做一单, 不进 active 列表, 不占流水线的并发额度。

每一轮(tick):
  1. 僵尸回收: building 行心跳停了 ≥ CONTEXT_STALE_MINUTES → 同项目已有更新的一版就标 failed(superseded);
     否则 attempts 没满放回 pending, 满了标 failed(stale)。条件更新, 心跳新鲜的活单碰不到。
     每行各自 try: 一行撞了唯一索引或网络抖动, 只跳过这一行, 不挡后面的认领。
  2. 月度上限: 本月(北京时间)认领次数 ≥ CONTEXT_MONTHLY_JOB_CAP → 不认领, 行留在 pending,
     下个月或调高上限后自动接着做。只打一行计数日志, 不抛异常。
  3. 认领一条静置够久、同项目没有 building 行的 pending(CAS: status=pending 且 attempts=读到的值 → building),
     起心跳, 跑 stages.build_card, 带令牌写回 ready / failed / 放回 pending(有更新的一版就 failed(superseded))。

attempts 是认领次数(月度上限按它算, 从严)。「最多认领几次」扣掉退还的: worker 停机打断(stopping)、
认领被收回后行又回到 pending 的那几次记在 run.refunded, 不算; 连退还在内最多 max_attempts + 2 次。

花费按**行**累计: 每次认领的账本从 run 里记的累计值(之前几次认领花掉的)往上记, 加权上限管整行;
心跳顺带把到目前为止的 run 写回去, 进程被强杀也不丢账。

停机(worker 收到 SIGTERM, stop_event 置位): 心跳线程看到后等 STOP_GRACE_SECONDS(这一单可能马上就写回了),
还没写回就自己把行 CAS 回 pending(stopping, 这次认领退还; 同项目已有更新的一版就 failed(superseded)),
不等还卡在模型请求里的那个线程 —— 进程马上要退出了。``idle`` 事件告诉 worker 主循环「手上没有认领的行」,
worker 等它(有上限)再退出。

日志只有: 8 位 id 前缀、版本号、状态、模式、调用次数、加权 token、成本、耗时、失败类别、计数。
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from context_card import checks
from context_card.settings import THINKING_STAGES, Settings, is_priced, load
from context_card.stages import BuildResult, JobInput, Ledger, build_card, prior_spend, restart_affordable
from context_card.store import ContextStore, month_start_iso, parse_ts

logger = logging.getLogger("context_card")

HEARTBEAT_SECONDS = 60
# 退还之外的硬上限: attempts(含退还的)到 max_attempts + REFUND_SLACK 就不再认领, 防一行反复被打断。
REFUND_SLACK = 2
# 停机时心跳线程先等这么久(这一单也许马上就写回了), 还没写回就自己把行交回去。
STOP_GRACE_SECONDS = 3.0
# 放回 pending 撞了 024「一个项目一行 pending」的唯一索引 = Postgres 23505。postgrest 的 APIError 把它放在 exc.code,
# str(exc) 是原始错误 dict 的文本; 也认只剩报错文字的。
_UNIQUE_VIOLATION = re.compile(r"""['"]code['"]\s*:\s*['"]?23505\b|duplicate key value violates unique constraint""")


def _id8(v: Any) -> str:
    return str(v or "")[:8]


def _unique_violation(exc: BaseException) -> bool:
    """写库异常是不是撞了唯一索引。只有它才说明写作台开了新的一版; 超时、断网、别的约束都不算。"""
    if str(getattr(exc, "code", "") or "") == "23505":
        return True
    return bool(_UNIQUE_VIOLATION.search(str(exc)))


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _run_of(row: dict) -> dict:
    run = row.get("run")
    return dict(run) if isinstance(run, dict) else {}


def _refunds(row: dict) -> int:
    try:
        return max(0, int(_run_of(row).get("refunded") or 0))
    except (TypeError, ValueError):
        return 0


class _Heartbeat:
    """心跳线程: 每 interval 秒带令牌跳一次(顺带写 snapshot() 给的 run); 跳不上 = 认领被收回(lost)。
    stop_event 置位(worker 停机)时等 grace 秒, 这一单还没写回就调 on_stop() 把行交回去, released 记交回的状态。"""

    def __init__(self, store: ContextStore, row_id: str, token: str, interval: float, *,
                 stop_event: threading.Event | None = None, on_stop: Callable[[], str | None] | None = None,
                 snapshot: Callable[[], dict] | None = None, grace: float | None = None):
        self.store = store
        self.row_id = row_id
        self.token = token
        self.interval = interval
        self.stop_event = stop_event
        self.on_stop = on_stop
        self.snapshot = snapshot
        self.grace = STOP_GRACE_SECONDS if grace is None else grace
        self.lost = threading.Event()
        self.released: str | None = None
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, name="context-card-hb", daemon=True)

    def _loop(self) -> None:
        step = min(self.interval, 0.5)
        last = time.monotonic()
        while not self._stop.wait(step):
            if self.stop_event is not None and self.stop_event.is_set() and self.on_stop is not None:
                if self._stop.wait(self.grace):
                    return                                  # 宽限期里这一单自己写回了
                try:
                    self.released = self.on_stop()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[context] 停机交回失败(%s), 留给僵尸回收", type(exc).__name__)
                return
            if time.monotonic() - last < self.interval:
                continue
            last = time.monotonic()
            try:
                run = self.snapshot() if self.snapshot is not None else None
                if not self.store.heartbeat(self.row_id, self.token, run=run):
                    self.lost.set()
                    return
            except Exception as exc:  # noqa: BLE001 — 网络抖一下不算丢单, 下轮再跳
                logger.warning("[context] 心跳写入失败(%s)", type(exc).__name__)

    def __enter__(self) -> "_Heartbeat":
        self._t.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._stop.set()
        self._t.join(timeout=5)


class ContextRunner:
    def __init__(self, store: ContextStore, llm: Any, settings: Settings, *,
                 stop_event: threading.Event | None = None,
                 clock: Callable[[], datetime] = _utcnow,
                 heartbeat_seconds: float = HEARTBEAT_SECONDS,
                 idle: threading.Event | None = None):
        self.store = store
        self.llm = llm
        self.settings = settings
        self.stop_event = stop_event or threading.Event()
        self.clock = clock
        self.heartbeat_seconds = heartbeat_seconds
        self.table_ok = False
        self._cap_logged: tuple[str, int] | None = None
        # 手上没有认领的行(worker 停机时等它)。认领之前先清掉、再看 stop_event, 和 worker「先置 stop、再看 idle」
        # 的顺序配成对: 两边总有一边看得见另一边。
        self.idle = idle or threading.Event()
        self.idle.set()

    # ── 启动 ──
    def startup_probe(self) -> dict:
        state = self.store.probe()
        self.table_ok = state.get("table") == "ok"
        logger.info(
            "[context] 背景卡线程启动 · key_role=%s · table=%s · rows=%s · optional=%s · tv_read=%s"
            " · cap=%s/月 · max_weighted=%s · stale=%smin · attempts<=%s · thinking=%s · think=%s · max_tokens=%s"
            " · route=%s · models=%s",
            state.get("key_role"), state.get("table"), state.get("rows"),
            ",".join(state.get("optional_cols") or []) or "-", state.get("tv_read"),
            self.settings.monthly_job_cap, self.settings.max_weighted_tokens,
            self.settings.stale_minutes, self.settings.max_attempts, self.settings.kimi_thinking,
            ",".join(THINKING_STAGES), ",".join(f"{k}:{v}" for k, v in self.settings.stage_max_tokens.items()),
            self.settings.route,
            ",".join(f"{k}:{a}/{b}" for k, (a, b) in self.settings.stage_models.items()),
        )
        if self.settings.relay_incomplete:
            logger.warning("[context] 中转只配了 CONTEXT_LLM_BASE_URL / CONTEXT_LLM_API_KEY 其中一个, 当没配, "
                           "走原来的路由(route=vendors)")
        # 换了模型(CONTEXT_MODEL_THINK / CONTEXT_MODEL_WRITE)、价目表里没有它: 按最贵的价算, 一版资料多半以 budget 停下。
        for m in dict.fromkeys(m for pair in self.settings.stage_models.values() for m in pair):
            if not is_priced(m):
                logger.warning("[context] 模型 %s 不在价目表里(PRICE_PER_M / 主流水线价目表), 按最贵的价算, "
                               "一版资料多半以 budget 停下; 先在 context_card/settings.py 的 PRICE_PER_M 加价再发版", m)
        if state.get("key_role") not in ("service_role", "secret"):
            logger.warning("[context] SUPABASE_KEY 不是 service_role(%s): autowriter 表开着 RLS 且无 policy, "
                           "认领会读不到行", state.get("key_role"))
        return state

    # ── 一轮 ──
    def tick(self) -> str:
        """返回本轮结果码: idle / cap / ready / failed / requeued / superseded / lost。"""
        now = self.clock()
        self.reclaim_stale(now)
        rows = self._eligible(now)
        if not rows:
            return "idle"
        used = self.store.month_attempts(month_start_iso(now))
        if used >= self.settings.monthly_job_cap:
            sig = (month_start_iso(now), used)
            if self._cap_logged != sig:
                self._cap_logged = sig
                logger.warning("[context] 本月认领 %d 次, 已到上限 %d; %d 条 pending 留到下月或调高上限",
                               used, self.settings.monthly_job_cap, len(rows))
            return "cap"
        try:
            busy = self.store.building_projects()
        except Exception as exc:  # noqa: BLE001 — 读不到就不跳过, 撞索引的那一行下面会单独接住
            logger.warning("[context] 读整理中的项目失败(%s)", type(exc).__name__)
            busy = set()
        for row in rows:
            if str(row.get("project_id") or "") in busy:
                continue
            attempts = int(row.get("attempts") or 0)
            token = self.clock().isoformat()
            self.idle.clear()
            if self.stop_event.is_set():
                self.idle.set()
                return "idle"
            try:
                claimed = self.store.try_claim(row["id"], attempts, token, now_iso=token)
            except Exception as exc:  # noqa: BLE001 — 一行认领出错不挡别的项目
                logger.warning("[context] row=%s 认领失败(%s), 跳过", _id8(row["id"]), type(exc).__name__)
                self.idle.set()
                continue
            if claimed:
                try:
                    return self.run_job(row["id"], token, attempts + 1)
                finally:
                    self.idle.set()
            self.idle.set()
        return "idle"

    def _attempts_left(self, row: dict) -> bool:
        attempts = int(row.get("attempts") or 0)
        return (attempts - _refunds(row) < self.settings.max_attempts
                and attempts < self.settings.max_attempts + REFUND_SLACK)

    def _newer(self, row: dict) -> bool:
        try:
            return self.store.newer_version_exists(row.get("project_id"), row.get("version"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[context] 查更新的一版失败(%s)", type(exc).__name__)
            return False

    def _eligible(self, now: datetime) -> list[dict]:
        out = []
        for row in self.store.list_pending(now.isoformat()):
            attempts = int(row.get("attempts") or 0)
            if not self._attempts_left(row):
                try:
                    if self.store.fail_pending(row["id"], attempts, "attempts"):
                        logger.warning("[context] row=%s 认领次数已满, 标 failed(attempts)", _id8(row["id"]))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[context] row=%s 标 failed 失败(%s)", _id8(row["id"]), type(exc).__name__)
                continue
            anchors = [a for a in (parse_ts(row.get("created_at")), parse_ts(row.get("updated_at"))) if a]
            ready_at = (max(anchors) + timedelta(seconds=self.settings.debounce_seconds)) if anchors else now
            for col in ("claimable_at", "not_before"):
                nb = parse_ts(row.get(col))
                if nb and nb > ready_at:
                    ready_at = nb
            if ready_at <= now:
                out.append(row)
        return out

    def reclaim_stale(self, now: datetime) -> int:
        cutoff = (now - timedelta(minutes=self.settings.stale_minutes)).isoformat()
        n = 0
        try:
            stale = self.store.list_stale(cutoff)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[context] 僵尸扫描读取失败(%s)", type(exc).__name__)
            return 0
        for row in stale:
            try:
                to = self._reclaim_one(row, cutoff)
            except Exception as exc:  # noqa: BLE001 — 一行回收出错不挡别的行, 也不挡认领
                logger.warning("[context] row=%s 回收失败(%s), 跳过", _id8(row.get("id")), type(exc).__name__)
                continue
            if to:
                n += 1
                logger.warning("[context] row=%s 心跳停了, 回收为 %s(attempts=%s)",
                               _id8(row["id"]), to, row.get("attempts"))
        return n

    def _reclaim_one(self, row: dict, cutoff: str) -> str | None:
        if self._newer(row):
            to, cls = "failed", "superseded"
        elif self._attempts_left(row):
            to, cls = "pending", "stale"
        else:
            to, cls = "failed", "stale"
        try:
            ok = self.store.reclaim(row, cutoff, to_status=to, error_class=cls)
        except Exception as exc:
            if to != "pending" or not _unique_violation(exc):
                raise                       # 超时 / 断网: 这一行跳过, 下一轮扫描再回收
            # 放回 pending 撞了「一个项目一行 pending」的唯一索引: 写作台刚开了新的一版
            to, cls = "failed", "superseded"
            ok = self.store.reclaim(row, cutoff, to_status=to, error_class=cls)
        return f"{to}({cls})" if ok else None

    # ── 单任务 ──
    def _job_input(self, row: dict) -> JobInput:
        pid = str(row.get("project_id") or "")
        info = self.store.project_info(pid) if pid else {}
        map_cats, tv_brands = self.store.tv_links(pid) if pid else ([], [])
        registry = self.store.all_brands()
        own = [info.get("brand"), info.get("name"), *tv_brands]
        brands = checks.other_brands(registry or [], own)
        return JobInput(
            row_id=str(row["id"]), project_id=pid, version=row.get("version"),
            materials=str(row.get("materials") or ""), parts_meta=row.get("parts"),
            direction=str(row.get("direction") or ""), materials_sha=row.get("materials_sha"),
            hints=row.get("hints"), project_name=str(info.get("name") or ""),
            project_brand=str(info.get("brand") or ""), map_categories=map_cats, brands=brands,
        )

    def run_job(self, row_id: str, token: str, attempts: int) -> str:
        t0 = time.monotonic()
        try:
            row = self.store.fetch_row(row_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[context] row=%s 读取失败(%s), 留给僵尸回收", _id8(row_id), type(exc).__name__)
            return "lost"
        if not row:
            return "lost"
        # 账本从这一行之前几次认领花掉的往上记: 加权上限管整行, 不是每次认领各有一份。
        ledger = Ledger(self.settings.max_weighted_tokens, prior=prior_spend(row.get("run")))
        refunded = _refunds(row)

        def _snapshot(extra_refund: int = 0) -> dict:
            return ledger.as_run(attempt=attempts, refunded=refunded + extra_refund)

        hb = _Heartbeat(self.store, row_id, token, self.heartbeat_seconds, stop_event=self.stop_event,
                        snapshot=_snapshot,
                        on_stop=lambda: self._release_on_stop(row, token, _snapshot(1)))
        with hb:
            def _should_stop() -> str | None:
                if hb.lost.is_set():
                    return "lost_claim"
                if self.stop_event.is_set():
                    return "stopping"
                return None
            try:
                job = self._job_input(row)
                result = build_card(job, llm=self.llm, settings=self.settings, should_stop=_should_stop,
                                    sleep=self.stop_event.wait, ledger=ledger)
            except Exception as exc:  # noqa: BLE001 — 只记类别, 不记异常正文
                logger.warning("[context] row=%s 构建异常(%s)", _id8(row_id), type(exc).__name__)
                result = BuildResult(False, None, {}, ledger.as_run(internal=type(exc).__name__), "internal")
        if hb.released:
            # 停机时心跳线程已经把行交回去了(pending(stopping) 或 failed(superseded)), 这一单的结果作废。
            logger.info("[context] row=%s 停机, 已交回为 %s", _id8(row_id), hb.released)
            return "requeued" if hb.released == "pending" else "failed"
        if hb.lost.is_set() or result.error_class == "lost_claim":
            logger.warning("[context] row=%s 认领已被收回(行被退掉 / 改动 / 回收), 本单作废", _id8(row_id))
            self._refund_if_requeued(row, token, attempts, result.run)
            return "superseded"
        return self._write_back(row, token, attempts, result, int((time.monotonic() - t0) * 1000))

    def _release_on_stop(self, row: dict, token: str, run: dict) -> str | None:
        """worker 停机、这一单还卡在模型请求里: 把行交回去(带令牌的 CAS)。没有更新的一版 → pending(stopping),
        这一次认领退还(run.refunded + 1); 有 → failed(superseded); 放回 pending 撞了唯一索引 → failed(superseded);
        别的写库错误照抛(行还是 building, 留给僵尸回收)。
        回交回去的状态; CAS 落空(这一单刚好自己写回了)回 None。"""
        now = self.clock().isoformat()
        fields = ({"status": "failed", "run": run, "error_class": "superseded", "heartbeat_at": now}
                  if self._newer(row) else
                  {"status": "pending", "run": run, "error_class": "stopping", "heartbeat_at": now})
        try:
            won = self.store.finish(row["id"], token, fields)
        except Exception as exc:
            if fields["status"] != "pending" or not _unique_violation(exc):
                raise                       # 超时 / 断网: 心跳线程记一行, 留给僵尸回收
            fields = {"status": "failed", "run": run, "error_class": "superseded", "heartbeat_at": now}
            won = self.store.finish(row["id"], token, fields)
        if not won:
            return None
        self.idle.set()
        return str(fields["status"])

    def _refund_if_requeued(self, row: dict, token: str, attempts: int, run: dict | None = None) -> None:
        """行又回到了 pending、令牌还是这一单的(有人把 building 改回了 pending): 这一次认领不算数。
        run 带上这一单的花费(累计值), 下一次认领从它往上记。"""
        run = dict(run) if isinstance(run, dict) and run else _run_of(row)
        run["refunded"] = _refunds(row) + 1
        try:
            if self.store.refund(row["id"], token, attempts, run):
                logger.info("[context] row=%s 被收回的这次认领已退还", _id8(row["id"]))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[context] row=%s 退还认领失败(%s)", _id8(row["id"]), type(exc).__name__)

    def _restart_affordable(self, row: dict, run: dict) -> bool:
        """可重试的失败(超时 / 中转出错)放回 pending 之前: 下一次认领连太子都付不起(超时按最坏情况估的花费把这一行的
        预算吃光了), 就不放回, 直接按这次的类别 failed —— 放回去也只会 0 调用就记成 budget, 运营面板会叫人删资料。"""
        if restart_affordable(str(row.get("materials") or ""), self.settings, run):
            return True
        logger.info("[context] row=%s 下一次认领连太子都付不起(weighted=%s), 不放回, 直接 failed(类别照记)",
                    _id8(row.get("id")), run.get("weighted_tokens", 0))
        return False

    def _write_back(self, row: dict, token: str, attempts: int, result: BuildResult, ms: int) -> str:
        now = self.clock().isoformat()
        run = dict(result.run)
        run["attempt"] = attempts
        refunded = _refunds(row)
        if result.ok:
            fields = {"status": "ready", "card": result.card, "review": result.review, "run": run,
                      "ready_at": now, "heartbeat_at": now, "error_class": None}
            outcome = "ready"
        elif result.retryable and self._newer(row):
            # 同项目已经有更新的一版(带着这一版的资料), 再整理这一版是白花钱; 放回 pending 还会撞唯一索引。
            fields = {"status": "failed", "run": run, "error_class": "superseded", "heartbeat_at": now}
            outcome = "failed"
        elif result.retryable and (result.error_class == "stopping"
                                   or (attempts - refunded < self.settings.max_attempts
                                       and self._restart_affordable(row, run))):
            if result.error_class == "stopping":
                refunded += 1                       # 停机打断不算一次
            fields = {"status": "pending", "run": run, "error_class": result.error_class,
                      "heartbeat_at": now}
            outcome = "requeued"
        else:
            fields = {"status": "failed", "run": run, "error_class": result.error_class,
                      "heartbeat_at": now}
            if result.review:
                fields["review"] = result.review
            outcome = "failed"
        run["refunded"] = refunded
        try:
            won = self.store.finish(row["id"], token, fields)
        except Exception as exc:  # noqa: BLE001
            if fields["status"] != "pending" or not _unique_violation(exc):
                # 超时 / 断网: 行还是 building(或其实已经写进去了), 留给僵尸回收; 不标 superseded, 剩下的重试还在。
                logger.warning("[context] row=%s 写回失败(%s), 留给僵尸回收", _id8(row["id"]), type(exc).__name__)
                return "lost"
            # 放回 pending 撞了「一个项目一行 pending」: 写作台刚开了新的一版。这一版就此作罢。
            fields = {"status": "failed", "run": run, "error_class": "superseded", "heartbeat_at": now}
            outcome = "failed"
            try:
                won = self.store.finish(row["id"], token, fields)
            except Exception as exc2:  # noqa: BLE001
                logger.warning("[context] row=%s 写回失败(%s), 留给僵尸回收", _id8(row["id"]),
                               type(exc2).__name__)
                return "lost"
        if not won:
            logger.warning("[context] row=%s 写回落空(认领已变), 本单作废", _id8(row["id"]))
            self._refund_if_requeued(row, token, attempts, run)
            return "superseded"
        logger.info(
            "[context] row=%s proj=%s v=%s status=%s mode=%s class=%s calls=%s weighted=%s cost_usd=%.4f ms=%d",
            _id8(row["id"]), _id8(row.get("project_id")), row.get("version"), outcome,
            run.get("mode", "-"), fields.get("error_class") or "-", run.get("llm_calls", 0),
            run.get("weighted_tokens", 0), float(run.get("cost_usd") or 0.0), ms,
        )
        if fields.get("error_class") == "superseded":
            logger.info("[context] row=%s 同项目已有更新的一版, 这一版不再整理", _id8(row["id"]))
        return outcome

    # ── 主循环 ──
    def run_forever(self) -> None:
        probe_every = 600
        last_probe = time.monotonic()
        while not self.stop_event.is_set():
            if not self.table_ok:
                if self.stop_event.wait(probe_every):
                    break
                self.startup_probe()
                continue
            outcome = "idle"
            try:
                outcome = self.tick()
            except Exception as exc:  # noqa: BLE001
                logger.warning("[context] 本轮出错(%s), 下轮再试", type(exc).__name__)
            busy = outcome in ("ready", "failed", "requeued", "superseded")
            if self.stop_event.wait(1 if busy else self.settings.poll_seconds):
                break
            if time.monotonic() - last_probe > 6 * 3600:
                last_probe = time.monotonic()
                self.startup_probe()
        logger.info("[context] 背景卡线程退出")


def start_context_thread(
    stop_event: threading.Event,
    *,
    settings: Settings | None = None,
    store_factory: Callable[[], ContextStore] | None = None,
    llm: Any = None,
) -> threading.Thread | None:
    """CONTEXT_JOBS=1 才起线程; 否则什么都不做, 返回 None。线程是 daemon; worker 停机时按线程上的
    ``context_idle`` 事件等它交回手上的行(有上限), 见 worker/__main__.py。"""
    settings = settings or load()
    if not settings.jobs_enabled:
        logger.info("[context] CONTEXT_JOBS 未开(默认关), 背景卡线程不起")
        return None

    idle = threading.Event()
    idle.set()

    def _make_store() -> ContextStore:
        from context_card.store import make_clients
        aw, tv, role = make_clients()
        return ContextStore(aw, tv, role=role)

    def _main() -> None:
        try:
            store = (store_factory or _make_store)()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[context] 建库客户端失败(%s), 背景卡线程退出", type(exc).__name__)
            return
        client = llm
        if client is None:
            from context_card.llm import VendorLLM
            # 走中转时钥匙直接从环境变量交给客户端(不经 Settings, 不进日志)。
            relay_key = os.environ.get("CONTEXT_LLM_API_KEY", "") if settings.route == "relay" else ""
            client = VendorLLM(timeout_seconds=settings.call_timeout_seconds,
                               kimi_thinking=settings.kimi_thinking,
                               relay_base_url=settings.relay_base_url, relay_api_key=relay_key)
        runner = ContextRunner(store, client, settings, stop_event=stop_event, idle=idle)
        try:
            runner.startup_probe()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[context] 启动探测失败(%s)", type(exc).__name__)
        runner.run_forever()

    t = threading.Thread(target=_main, name="context-card", daemon=True)
    # worker 停机时等「手上没有认领的行」(或线程退出), 见 worker/__main__.py。线程起来、runner 建好之前也算空闲。
    t.context_idle = idle  # type: ignore[attr-defined]
    t.start()
    return t
