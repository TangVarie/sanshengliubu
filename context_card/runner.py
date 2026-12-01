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

日志只有: 8 位 id 前缀、版本号、状态、模式、调用次数、加权 token、成本、耗时、失败类别、计数。
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from context_card import checks
from context_card.settings import Settings, load
from context_card.stages import BuildResult, JobInput, build_card
from context_card.store import ContextStore, month_start_iso, parse_ts

logger = logging.getLogger("context_card")

HEARTBEAT_SECONDS = 60
# 退还之外的硬上限: attempts(含退还的)到 max_attempts + REFUND_SLACK 就不再认领, 防一行反复被打断。
REFUND_SLACK = 2


def _id8(v: Any) -> str:
    return str(v or "")[:8]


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
    def __init__(self, store: ContextStore, row_id: str, token: str, interval: float):
        self.store = store
        self.row_id = row_id
        self.token = token
        self.interval = interval
        self.lost = threading.Event()
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, name="context-card-hb", daemon=True)

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                if not self.store.heartbeat(self.row_id, self.token):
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
                 heartbeat_seconds: float = HEARTBEAT_SECONDS):
        self.store = store
        self.llm = llm
        self.settings = settings
        self.stop_event = stop_event or threading.Event()
        self.clock = clock
        self.heartbeat_seconds = heartbeat_seconds
        self.table_ok = False
        self._cap_logged: tuple[str, int] | None = None

    # ── 启动 ──
    def startup_probe(self) -> dict:
        state = self.store.probe()
        self.table_ok = state.get("table") == "ok"
        logger.info(
            "[context] 背景卡线程启动 · key_role=%s · table=%s · rows=%s · optional=%s · tv_read=%s"
            " · cap=%s/月 · max_weighted=%s · stale=%smin · attempts<=%s",
            state.get("key_role"), state.get("table"), state.get("rows"),
            ",".join(state.get("optional_cols") or []) or "-", state.get("tv_read"),
            self.settings.monthly_job_cap, self.settings.max_weighted_tokens,
            self.settings.stale_minutes, self.settings.max_attempts,
        )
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
            try:
                claimed = self.store.try_claim(row["id"], attempts, token)
            except Exception as exc:  # noqa: BLE001 — 一行认领出错不挡别的项目
                logger.warning("[context] row=%s 认领失败(%s), 跳过", _id8(row["id"]), type(exc).__name__)
                continue
            if claimed:
                return self.run_job(row["id"], token, attempts + 1)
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
        for row in self.store.list_pending():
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
        except Exception:
            if to != "pending":
                raise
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
        with _Heartbeat(self.store, row_id, token, self.heartbeat_seconds) as hb:
            def _should_stop() -> str | None:
                if hb.lost.is_set():
                    return "lost_claim"
                if self.stop_event.is_set():
                    return "stopping"
                return None
            try:
                job = self._job_input(row)
                result = build_card(job, llm=self.llm, settings=self.settings, should_stop=_should_stop,
                                    sleep=self.stop_event.wait)
            except Exception as exc:  # noqa: BLE001 — 只记类别, 不记异常正文
                logger.warning("[context] row=%s 构建异常(%s)", _id8(row_id), type(exc).__name__)
                result = BuildResult(False, None, {}, {"internal": type(exc).__name__}, "internal")
        if hb.lost.is_set() or result.error_class == "lost_claim":
            logger.warning("[context] row=%s 认领已被收回(行被退掉 / 改动 / 回收), 本单作废", _id8(row_id))
            self._refund_if_requeued(row, token, attempts)
            return "superseded"
        return self._write_back(row, token, attempts, result, int((time.monotonic() - t0) * 1000))

    def _refund_if_requeued(self, row: dict, token: str, attempts: int) -> None:
        """行又回到了 pending、令牌还是这一单的(有人把 building 改回了 pending): 这一次认领不算数。"""
        run = _run_of(row)
        run["refunded"] = _refunds(row) + 1
        try:
            if self.store.refund(row["id"], token, attempts, run):
                logger.info("[context] row=%s 被收回的这次认领已退还", _id8(row["id"]))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[context] row=%s 退还认领失败(%s)", _id8(row["id"]), type(exc).__name__)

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
                                   or attempts - refunded < self.settings.max_attempts):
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
            if fields["status"] != "pending":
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
            self._refund_if_requeued(row, token, attempts)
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
    """CONTEXT_JOBS=1 才起线程; 否则什么都不做, 返回 None。线程是 daemon, 不拖住停机。"""
    settings = settings or load()
    if not settings.jobs_enabled:
        logger.info("[context] CONTEXT_JOBS 未开(默认关), 背景卡线程不起")
        return None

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
            client = VendorLLM(timeout_seconds=settings.call_timeout_seconds,
                               kimi_thinking=settings.kimi_thinking)
        runner = ContextRunner(store, client, settings, stop_event=stop_event)
        try:
            runner.startup_probe()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[context] 启动探测失败(%s)", type(exc).__name__)
        runner.run_forever()

    t = threading.Thread(target=_main, name="context-card", daemon=True)
    t.start()
    return t
