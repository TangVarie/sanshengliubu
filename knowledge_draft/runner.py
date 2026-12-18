"""知识起草认领线程。和 worker 的 run 槽位、背景卡线程都互不相干: 一条独立线程、一次只做一单。

每一轮(tick):
  1. 僵尸回收: running 行心跳停了 ≥ KNOWLEDGE_DRAFT_STALE_MINUTES → attempts 没满放回 pending, 满了记 stale
     (起草进去过条目的算 done, 没有的 failed)。条件更新, 心跳新鲜的活单碰不到。
  2. 月度上限: 本月(北京时间)全部单子已经花的 ≥ KNOWLEDGE_DRAFT_MONTHLY_USD → 排队的单子一律记 failed(monthly_cap),
     面板当场告诉下单的人「这个月的额度用完了」(不留在排队里干等: 一个包同时只能有一单, 留着会挡住这个包)。
  3. 认领最早的一单(CAS: status=pending 且 attempts=读到的值 → running), 起心跳, 跑 drafting.Drafter, 带令牌写回
     done / failed / 放回 pending。

attempts 是认领次数。「最多认领几次」扣掉退还的: worker 停机打断(stopping)的那几次记在 result.refunded, 不算;
连退还在内最多 max_attempts + 2 次。花费按**单子**累计(result.cost_usd, 每次认领从上次记下的往上记), 单子预算管整单;
心跳顺带把到目前为止的 result 写回去(含正在跑的那次请求的估计), 进程被强杀也不丢账, 月度花费也就不会少算。

停机(stop_event 置位): 心跳线程等 STOP_GRACE_SECONDS, 这一单还没写回就自己把行 CAS 回 pending(这次认领退还),
不等还卡在模型请求里的那个线程。``idle`` 事件告诉 worker「手上没有认领的单子」, worker 等它(有上限)再退出。
已经写进去的待核条目留着; 下一次认领重新定题时会把它们当「包里已有的」避开, 只补还差的条数。

日志只有: 包代号、8 位单号前缀、状态、类别、条数、搜索次数、花费、耗时。
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from context_card.store import month_start_iso
from knowledge_draft.drafting import Drafter, Ledger, Outcome, material_size
from knowledge_draft.settings import (
    Settings,
    endpoint_host,
    endpoint_key,
    is_priced,
    load,
)
from knowledge_draft.store import DraftStore

logger = logging.getLogger("knowledge_draft")

HEARTBEAT_SECONDS = 60
REFUND_SLACK = 2
STOP_GRACE_SECONDS = 3.0


def _id8(v: Any) -> str:
    return str(v or "")[:8]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _result_of(row: dict) -> dict:
    res = row.get("result")
    return dict(res) if isinstance(res, dict) else {}


def _int(v: Any) -> int:
    try:
        return max(0, int(v or 0))
    except (TypeError, ValueError):
        return 0


class _ResultWriter:
    """带令牌把这一单的账(snapshot())写进行里。心跳线程和起草线程(每次发付费请求之前)都走它, 一把锁串起来:
    快照在锁里取、在锁里写, 后写的一定是更新的账, 不会被一份先取后写的旧快照盖掉。回 False = 认领已经不是这个令牌。"""

    def __init__(self, store: DraftStore, row_id: str, token: str, snapshot: Callable[[], dict]):
        self.store, self.row_id, self.token, self.snapshot = store, row_id, token, snapshot
        self._lock = threading.Lock()

    def __call__(self) -> bool:
        with self._lock:
            return self.store.heartbeat(self.row_id, self.token, result=self.snapshot())


class _Heartbeat:
    """每 interval 秒跳一次(beat(): 带令牌写心跳和当前的账); 跳不上 = 认领被收回(lost)。
    stop_event 置位时等 grace 秒, 这一单还没写回就调 on_stop() 把行交回去, released 记交回的状态。"""

    def __init__(self, beat: Callable[[], bool], interval: float, *,
                 stop_event: threading.Event, on_stop: Callable[[], str | None],
                 grace: float = STOP_GRACE_SECONDS):
        self.beat, self.interval = beat, interval
        self.stop_event, self.on_stop, self.grace = stop_event, on_stop, grace
        self.lost = threading.Event()
        self.released: str | None = None
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, name="knowledge-draft-hb", daemon=True)

    def _loop(self) -> None:
        step = min(self.interval, 0.5)
        last = time.monotonic()
        while not self._stop.wait(step):
            if self.stop_event.is_set():
                if self._stop.wait(self.grace):
                    return                                  # 宽限期里这一单自己写回了
                try:
                    self.released = self.on_stop()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[knowledge] 停机交回失败(%s), 留给僵尸回收", type(exc).__name__)
                return
            if time.monotonic() - last < self.interval:
                continue
            last = time.monotonic()
            try:
                if not self.beat():
                    self.lost.set()
                    return
            except Exception as exc:  # noqa: BLE001 — 网络抖一下不算丢单, 下轮再跳
                logger.warning("[knowledge] 心跳写入失败(%s)", type(exc).__name__)

    def __enter__(self) -> _Heartbeat:
        self._t.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._t.join(timeout=5)


class DraftRunner:
    def __init__(self, store: DraftStore, llm: Any, settings: Settings, *,
                 stop_event: threading.Event | None = None,
                 clock: Callable[[], datetime] = _utcnow,
                 heartbeat_seconds: float = HEARTBEAT_SECONDS,
                 idle: threading.Event | None = None,
                 sleep: Callable[[float], bool] | None = None):
        self.store = store
        self.llm = llm
        self.settings = settings
        self.stop_event = stop_event or threading.Event()
        self.clock = clock
        self.heartbeat_seconds = heartbeat_seconds
        self.sleep = sleep or self.stop_event.wait
        self.table_ok = False
        self.idle = idle or threading.Event()
        self.idle.set()

    # ── 启动 ──
    def startup_probe(self) -> dict:
        state = self.store.probe()
        self.table_ok = state.get("table") == "ok" and state.get("packs") == "ok"
        s = self.settings
        logger.info(
            "[knowledge] 知识起草线程启动 · key_role=%s · table=%s · rows=%s · packs=%s · route=%s · host=%s · model=%s"
            " · price=x%s · search=%s · job_usd=%s · monthly_usd=%s · searches/topic=%s · stale=%smin · attempts<=%s",
            state.get("key_role"), state.get("table"), state.get("rows"), state.get("packs"), s.route,
            endpoint_host(s), s.model, s.price_multiplier, s.search_tool, s.job_usd, s.monthly_usd,
            s.searches_per_topic, s.stale_minutes, s.max_attempts,
        )
        if not is_priced(s.model):
            logger.warning("[knowledge] 模型 %s 不在价目表里, 按最贵的价算, 单子多半很快以 budget 停下; "
                           "先在 knowledge_draft/settings.py 的 PRICE_PER_M 加价再发版", s.model)
        if state.get("key_role") not in ("service_role", "secret"):
            logger.warning("[knowledge] SUPABASE_KEY 不是 service_role(%s): autowriter 表开着 RLS 且无 policy, "
                           "认领会读不到行", state.get("key_role"))
        if state.get("table") != "ok":
            logger.warning("[knowledge] 单子表 knowledge_draft_jobs 读不到(写作台的迁移 030 可能还没跑), 10 分钟后再看")
        return state

    # ── 一轮 ──
    def tick(self) -> str:
        """返回本轮结果码: idle / cap / done / failed / requeued / superseded / lost。"""
        now = self.clock()
        self.reclaim_stale(now)
        rows = self.store.list_pending()
        if not rows:
            return "idle"
        spent = self.store.month_spend(month_start_iso(now))
        if spent >= self.settings.monthly_usd:
            n = 0
            for row in rows:
                try:
                    n += bool(self.store.fail_pending(row["id"], _int(row.get("attempts")), "monthly_cap",
                                                      now.isoformat()))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[knowledge] job=%s 标 monthly_cap 失败(%s)", _id8(row.get("id")),
                                   type(exc).__name__)
            logger.warning("[knowledge] 本月已花 $%.2f, 到了上限 $%.2f; %d 单记 monthly_cap", spent,
                           self.settings.monthly_usd, n)
            return "cap"
        for row in rows:
            attempts = _int(row.get("attempts"))
            if not self._attempts_left(row):
                try:
                    if self.store.fail_pending(row["id"], attempts, "stale", now.isoformat()):
                        logger.warning("[knowledge] job=%s 认领次数已满, 标 failed(stale)", _id8(row["id"]))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[knowledge] job=%s 标 failed 失败(%s)", _id8(row["id"]), type(exc).__name__)
                continue
            token = self.clock().isoformat()
            self.idle.clear()
            if self.stop_event.is_set():
                self.idle.set()
                return "idle"
            try:
                claimed = self.store.try_claim(row["id"], attempts, token)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[knowledge] job=%s 认领失败(%s), 跳过", _id8(row["id"]), type(exc).__name__)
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
        attempts = _int(row.get("attempts"))
        refunded = _int(_result_of(row).get("refunded"))
        return (attempts - refunded < self.settings.max_attempts
                and attempts < self.settings.max_attempts + REFUND_SLACK)

    def reclaim_stale(self, now: datetime) -> int:
        cutoff = (now - timedelta(minutes=self.settings.stale_minutes)).isoformat()
        try:
            stale = self.store.list_stale(cutoff)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[knowledge] 僵尸扫描读取失败(%s)", type(exc).__name__)
            return 0
        n = 0
        for row in stale:
            if self._attempts_left(row):
                fields: dict[str, Any] = {"status": "pending", "error_class": None}
            else:
                added = _int(_result_of(row).get("added"))
                fields = {"status": "done" if added else "failed", "error_class": "stale",
                          "finished_at": now.isoformat()}
            try:
                if self.store.reclaim(row, cutoff, fields):
                    n += 1
                    logger.warning("[knowledge] job=%s pack=%s 心跳停了, 回收为 %s(attempts=%s)", _id8(row["id"]),
                                   row.get("pack"), fields["status"], row.get("attempts"))
            except Exception as exc:  # noqa: BLE001 — 一行回收出错不挡别的行, 也不挡认领
                logger.warning("[knowledge] job=%s 回收失败(%s), 跳过", _id8(row.get("id")), type(exc).__name__)
        return n

    # ── 单任务 ──
    def run_job(self, row_id: str, token: str, attempts: int) -> str:
        t0 = time.monotonic()
        try:
            row = self.store.fetch_row(row_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[knowledge] job=%s 读取失败(%s), 留给僵尸回收", _id8(row_id), type(exc).__name__)
            return "lost"
        if not row:
            return "lost"
        ledger = Ledger(self.settings.model, self.settings.job_usd, prior=_result_of(row),
                        multiplier=self.settings.price_multiplier)
        logger.info("[knowledge] job=%s pack=%s 开始起草 attempt=%d want=%s notes=%d prior_added=%d prior_cost=%.4f",
                    _id8(row_id), row.get("pack"), attempts, row.get("want"), material_size(row.get("material")),
                    ledger.added, ledger.cost)
        writer = _ResultWriter(self.store, row_id, token, ledger.as_result)
        hb = _Heartbeat(writer, self.heartbeat_seconds, stop_event=self.stop_event,
                        on_stop=lambda: self._release_on_stop(row, token, ledger.as_result(extra_refund=1)))
        with hb:
            def _should_stop() -> str | None:
                if hb.lost.is_set():
                    return "lost_claim"
                if self.stop_event.is_set():
                    return "stopping"
                return None
            drafter = Drafter(sb=self.store.aw, llm=self.llm, settings=self.settings, ledger=ledger,
                              should_stop=_should_stop, sleep=self.sleep, clock=self.clock, job_id8=_id8(row_id),
                              persist=writer)
            try:
                outcome = drafter.run(row)
            except Exception as exc:  # noqa: BLE001 — 只记类别, 不记异常正文
                logger.warning("[knowledge] job=%s 起草异常(%s)", _id8(row_id), type(exc).__name__)
                outcome = Outcome("retry", "internal")
        if hb.released:
            logger.info("[knowledge] job=%s 停机, 已交回为 %s", _id8(row_id), hb.released)
            return "requeued"
        if hb.lost.is_set() or outcome.status == "lost":
            logger.warning("[knowledge] job=%s 认领已被收回(行被改动 / 回收), 本单作废", _id8(row_id))
            return "superseded"
        return self._write_back(row, token, attempts, outcome, ledger, int((time.monotonic() - t0) * 1000))

    def _release_on_stop(self, row: dict, token: str, result: dict) -> str | None:
        now = self.clock().isoformat()
        won = self.store.finish(row["id"], token, {"status": "pending", "result": result, "error_class": None,
                                                   "heartbeat_at": now})
        if not won:
            return None
        self.idle.set()
        return "pending"

    def _write_back(self, row: dict, token: str, attempts: int, outcome: Outcome, ledger: Ledger, ms: int) -> str:
        now = self.clock().isoformat()
        refund = 1 if outcome.status == "stopping" else 0
        result = ledger.as_result(extra_refund=refund, attempt=attempts)
        refunded = _int(result.get("refunded"))
        status, code = outcome.status, outcome.error_class
        if status == "stopping" or (status == "retry" and attempts - refunded < self.settings.max_attempts):
            fields: dict[str, Any] = {"status": "pending", "result": result, "error_class": None, "heartbeat_at": now}
            final = "requeued"
        else:
            if status == "retry":
                status = "done" if ledger.added else "failed"
                code = code or "model_error"
            if status not in ("done", "failed"):
                status, code = "failed", code or "internal"
            fields = {"status": status, "result": result, "error_class": code, "finished_at": now,
                      "heartbeat_at": now}
            final = status
        try:
            won = self.store.finish(row["id"], token, fields)
        except Exception as exc:  # noqa: BLE001 — 超时 / 断网: 行还是 running(或其实已经写进去了), 留给僵尸回收
            logger.warning("[knowledge] job=%s 写回失败(%s), 留给僵尸回收", _id8(row["id"]), type(exc).__name__)
            return "lost"
        if not won:
            logger.warning("[knowledge] job=%s 写回落空(认领已变), 本单作废", _id8(row["id"]))
            return "superseded"
        logger.info(
            "[knowledge] job=%s pack=%s status=%s class=%s added=%s existing=%s invalid=%s dropped=%s topics=%s "
            "searches=%s calls=%s cost_usd=%.4f ms=%d",
            _id8(row["id"]), row.get("pack"), final, fields.get("error_class") or "-", result.get("added"),
            result.get("existing"), result.get("invalid"), result.get("dropped"), result.get("topics"),
            result.get("searches"), result.get("llm_calls"), float(result.get("cost_usd") or 0.0), ms,
        )
        return final

    # ── 主循环 ──
    def run_forever(self) -> None:
        probe_every = 600
        while not self.stop_event.is_set():
            if not self.table_ok:
                if self.stop_event.wait(probe_every):
                    break
                try:
                    self.startup_probe()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[knowledge] 探测失败(%s)", type(exc).__name__)
                continue
            outcome = "idle"
            try:
                outcome = self.tick()
            except Exception as exc:  # noqa: BLE001
                logger.warning("[knowledge] 本轮出错(%s), 下轮再试", type(exc).__name__)
            busy = outcome in ("done", "failed", "requeued", "superseded")
            if self.stop_event.wait(1 if busy else self.settings.poll_seconds):
                break
        logger.info("[knowledge] 知识起草线程退出")


def start_probe_thread(probe_main: Callable[[list], int] | None = None) -> threading.Thread:
    """后台跑一次 probe(KNOWLEDGE_DRAFT_PROBE_ON_START=1)。出错只记类名, 绝不碍着 worker。"""
    def _run() -> None:
        try:
            if probe_main is None:
                from knowledge_draft.probe import main as run_probe
            else:
                run_probe = probe_main
            logger.info("[knowledge] 启动探针: 跑一次 probe(KNOWLEDGE_DRAFT_PROBE_ON_START=1, 探完把它删掉)")
            code = run_probe([])
            sys.stdout.flush()      # worker 的 stdout 接的是管道(块缓冲), 不冲的话 JSON 可能一直憋着不进日志
            logger.info("[knowledge] 启动探针跑完 · exit=%s(0 = 能用自带搜索, 结果见上面那段 JSON)", code)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[knowledge] 启动探针出错(%s)", type(exc).__name__)

    t = threading.Thread(target=_run, name="knowledge-probe", daemon=True)
    t.start()
    return t


def start_knowledge_thread(
    stop_event: threading.Event,
    *,
    settings: Settings | None = None,
    store_factory: Callable[[], DraftStore] | None = None,
    llm: Any = None,
    probe_main: Callable[[list], int] | None = None,
) -> threading.Thread | None:
    """KNOWLEDGE_DRAFT_JOBS=1 才起线程; 否则什么都不做, 返回 None。线程是 daemon; worker 停机时按线程上的
    ``knowledge_idle`` 事件等它交回手上的单子(有上限), 见 worker/__main__.py。

    KNOWLEDGE_DRAFT_PROBE_ON_START=1 时另起一个后台线程跑一次 probe(不管开关开没开), 结果打在日志里。"""
    settings = settings or load()
    if (os.environ.get("KNOWLEDGE_DRAFT_PROBE_ON_START") or "").strip() == "1":
        start_probe_thread(probe_main)
    if not settings.jobs_enabled:
        logger.info("[knowledge] KNOWLEDGE_DRAFT_JOBS 未开(默认关), 知识起草线程不起")
        return None

    idle = threading.Event()
    idle.set()

    def _make_store() -> DraftStore:
        from context_card.store import make_clients
        aw, _tv, role = make_clients()
        return DraftStore(aw, role=role)

    def _main() -> None:
        try:
            store = (store_factory or _make_store)()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[knowledge] 建库客户端失败(%s), 知识起草线程退出", type(exc).__name__)
            return
        client = llm
        if client is None:
            from knowledge_draft.llm import SearchLLM
            # 钥匙直接从环境变量交给客户端(不经 Settings, 不进日志)。
            client = SearchLLM(timeout_seconds=settings.call_timeout_seconds, search_tool_type=settings.search_tool,
                               base_url=settings.endpoint_base_url, api_key=endpoint_key(settings))
        runner = DraftRunner(store, client, settings, stop_event=stop_event, idle=idle)
        try:
            runner.startup_probe()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[knowledge] 启动探测失败(%s)", type(exc).__name__)
        runner.run_forever()

    t = threading.Thread(target=_main, name="knowledge-draft", daemon=True)
    t.knowledge_idle = idle  # type: ignore[attr-defined]
    t.start()
    return t
