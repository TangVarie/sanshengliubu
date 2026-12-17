"""背景卡模型调用的墙钟上限不拖住停机(Codex 复审 cx4)。全部是假客户端, 不发真实请求。

concurrent.futures 的 ThreadPoolExecutor 会把每个工作线程登记进 ``_threads_queues``, 解释器退出时
``_python_exit`` 逐个 join —— shutdown(wait=False)、在 daemon 线程里建的执行器都挡不住。SIGTERM 时心跳已经
把行交回、worker 主线程也返回了, 进程却还要等那个卡在模型请求里的线程(最多到请求超时, 慢滴时一直等)。
墙钟上限改成自己起的 daemon 线程以后, 这里守三件事: 到点照样抛 TimeoutError、请求里的异常原样交回调用方、
请求线程还卡着时进程照样能退。
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from context_card.llm import LLMError, VendorLLM
from pipeline.config import CHEAP_MODEL, PRIMARY_MODEL
from test_context_card import _Resp

ROOT = Path(__file__).resolve().parent.parent


def _fake_client(monkeypatch, create):
    import pipeline.agents as agents
    from context_card import llm as llm_mod

    class _Messages:
        def create(self, **kw):
            return create(**kw)

    class _Client:
        messages = _Messages()

    monkeypatch.setattr(agents, "get_client_for_model", lambda m: _Client())
    monkeypatch.setattr(llm_mod, "_THINKING_REJECTED", {v: threading.Event() for v in llm_mod._THINKING_OFF_VENDORS})
    seen: list[BaseException] = []
    real = llm_mod.classify
    monkeypatch.setattr(llm_mod, "classify", lambda exc: seen.append(exc) or real(exc))
    return seen


def test_blocked_request_times_out_at_deadline_on_an_unregistered_daemon_thread(monkeypatch):
    import concurrent.futures.thread as cft
    from context_card import llm as llm_mod

    gate = threading.Event()
    entered = threading.Event()
    where: list[threading.Thread] = []

    def create(**kw):
        where.append(threading.current_thread())
        entered.set()
        gate.wait()                                   # 一直不回(慢滴): 测试结束才放行
        return _Resp("{}")

    seen = _fake_client(monkeypatch, create)
    monkeypatch.setattr(llm_mod, "_DEADLINE_SLACK_SECONDS", 0.0)
    before = set(cft._threads_queues)
    try:
        t0 = time.monotonic()
        with pytest.raises(LLMError) as ei:
            VendorLLM(timeout_seconds=0.3, kimi_thinking="omit").complete(
                stage="zhongshu", model=PRIMARY_MODEL, system="s", user="u", max_tokens=10)
        elapsed = time.monotonic() - t0
        assert [t for t in cft._threads_queues if t not in before] == []   # 没进解释器退出时的 join 名单
        assert entered.wait(5)                                              # 机器再慢, 请求线程也已经起来了
        (req,) = where
        assert req is not threading.current_thread() and req.daemon and req.is_alive()
        assert 0.25 <= elapsed < 3                                          # 到点就放手, 不等请求
        assert ei.value.cls == "timeout" and ei.value.transient
        (exc,) = seen
        assert type(exc) is TimeoutError
        assert str(exc) == "context_card call wall-clock deadline (timed out)"
    finally:
        gate.set()
    req.join(5)


def test_request_error_reaches_classify_as_the_same_object(monkeypatch):
    class _Quota(Exception):
        status_code = 402

    boom = _Quota("synthetic quota error")

    def create(**kw):
        raise boom

    seen = _fake_client(monkeypatch, create)
    with pytest.raises(LLMError) as ei:
        VendorLLM(timeout_seconds=30, kimi_thinking="omit").complete(
            stage="taizi", model=CHEAP_MODEL, system="s", user="u", max_tokens=10)
    assert seen == [boom] and ei.value.cls == "balance" and ei.value.exc_type == "_Quota"


_CHILD = textwrap.dedent("""
    import sys, threading
    sys.path.insert(0, sys.argv[1])
    import pipeline.agents as agents
    from context_card.llm import VendorLLM
    from pipeline.config import CHEAP_MODEL

    started = threading.Event()

    class _Messages:
        def create(self, **kw):
            started.set()
            threading.Event().wait()          # 永远不回, 和慢滴的请求一样

    class _Client:
        messages = _Messages()

    agents.get_client_for_model = lambda m: _Client()

    def _job():
        try:
            VendorLLM(timeout_seconds=420, kimi_thinking="omit").complete(
                stage="zhongshu", model=CHEAP_MODEL, system="s", user="u", max_tokens=10)
        except Exception:
            pass

    # 与 start_context_thread 一样是 daemon 线程; 主线程返回 = worker 停机时 _wait_context_jobs 已经返回
    threading.Thread(target=_job, name="context-card", daemon=True).start()
    if not started.wait(30):
        sys.exit(3)
    print("in-flight", flush=True)
""")


def test_process_exits_promptly_while_a_request_thread_is_still_blocked():
    proc = subprocess.Popen([sys.executable, "-c", _CHILD, str(ROOT)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "in-flight"
        t0 = time.monotonic()
        try:
            rc = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            rc = None
        assert rc is not None, "主线程返回 5 秒后进程还在: 解释器退出时在 join 卡住的请求线程"
        assert rc == 0 and time.monotonic() - t0 < 5
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        proc.stdout.close()
        proc.stderr.close()


# ── worker 启动自检: 只有缺列才退出, 网络抖动不挡背景卡线程 ──────────────────
class _SchemaDB:
    """worker 只用 db.client.table(...); 这里把假 Supabase 或一个按脚本抛错的假客户端包成那个样子。"""

    def __init__(self, client):
        self.client = client


class _FlakyClient:
    """前 fail 次 execute() 抛 exc, 之后正常返回空结果。"""

    def __init__(self, exc, fail):
        self.exc, self.fail, self.calls = exc, fail, 0

    def table(self, name):
        assert name == "pipeline_runs"
        return self

    def select(self, cols):
        assert cols == "queued_action"
        return self

    def limit(self, n):
        return self

    def execute(self):
        self.calls += 1
        if self.calls <= self.fail:
            raise self.exc
        return SimpleNamespace(data=[])


class _RecordingStop:
    """代替 worker._STOP: 记下每次等了几秒, 不真睡。"""

    def __init__(self, stop_after=None):
        self.waits: list[float] = []
        self.stop_after = stop_after

    def wait(self, seconds):
        self.waits.append(seconds)
        return self.stop_after is not None and len(self.waits) >= self.stop_after


def test_worker_schema_check_exits_only_when_the_column_is_missing(monkeypatch):
    import worker.__main__ as wm
    from ctx_fakes import FakeDB
    from postgrest.exceptions import APIError

    stop = _RecordingStop()
    monkeypatch.setattr(wm, "_STOP", stop)
    db = FakeDB()
    db.missing_cols = {"queued_action"}
    with pytest.raises(SystemExit) as ei:
        wm._assert_schema_ready(_SchemaDB(db.client("public")))
    assert "007_worker_queue.sql" in str(ei.value.code)
    # PostgREST 真实的两种缺列回应: 不重试, 直接退出
    for err in (APIError({"code": "42703", "message": "column pipeline_runs.queued_action does not exist"}),
                APIError({"code": "PGRST204", "message": "Could not find the column in the schema cache"})):
        flaky = _FlakyClient(err, fail=99)
        with pytest.raises(SystemExit):
            wm._assert_schema_ready(_SchemaDB(flaky))
        assert flaky.calls == 1
    assert stop.waits == []
    db.missing_cols = set()
    wm._assert_schema_ready(_SchemaDB(db.client("public")))     # 列在: 正常返回


def test_worker_schema_check_retries_then_starts_on_transient_errors(monkeypatch, caplog):
    import logging

    import worker.__main__ as wm

    # 一直连不上: 按 2/5/10 秒退避重试 3 次, 然后照常启动(不退出), warning 只记异常类型名
    stop = _RecordingStop()
    monkeypatch.setattr(wm, "_STOP", stop)
    flaky = _FlakyClient(RuntimeError("connection reset"), fail=99)
    with caplog.at_level(logging.INFO, logger="worker"):
        wm._assert_schema_ready(_SchemaDB(flaky))
    assert flaky.calls == 4 and stop.waits == [2, 5, 10]
    warns = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warns) == 1 and "RuntimeError" in warns[0] and "connection reset" not in warns[0]

    # 抖两下又通了: 不记 warning
    caplog.clear()
    stop = _RecordingStop()
    monkeypatch.setattr(wm, "_STOP", stop)
    flaky = _FlakyClient(RuntimeError("502 bad gateway"), fail=2)
    with caplog.at_level(logging.INFO, logger="worker"):
        wm._assert_schema_ready(_SchemaDB(flaky))
    assert flaky.calls == 3 and stop.waits == [2, 5]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    # 等的时候收到停止信号: 不再试, 也不退出
    stop = _RecordingStop(stop_after=1)
    monkeypatch.setattr(wm, "_STOP", stop)
    flaky = _FlakyClient(RuntimeError("connection reset"), fail=99)
    wm._assert_schema_ready(_SchemaDB(flaky))
    assert flaky.calls == 1 and stop.waits == [2]


def test_worker_main_starts_the_context_thread_without_vendor_keys(monkeypatch, caplog):
    """背景卡走中转, 线上可以不配 MOONSHOT_API_KEY / DEEPSEEK_API_KEY。都不配时 init_api_config 会抛,
    main 只记一条 warning(只有异常类型名), 背景卡线程照常起。"""
    import logging

    import db.supabase_client as sc_mod
    import pipeline.agents as agents
    import worker.__main__ as wm

    for name in ("MOONSHOT_API_KEY", "DEEPSEEK_API_KEY", "VECTORENGINE_API_KEY", "GCP_PROJECT_ID",
                 "claude_relay_presets", "ANTHROPIC_API_KEY", "ACTIVE_CLAUDE_RELAY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(agents, "_api_config", dict(agents._api_config))   # 不把这次的改动漏给别的测试
    with pytest.raises(RuntimeError):
        agents.init_api_config()                                            # 真的会抛: 这正是要兜住的

    stop = threading.Event()
    started: list[object] = []

    def _fake_start(stop_event, **kw):
        started.append(stop_event)
        stop_event.set()            # 起完就停: 主循环一轮都不跑, main 直接走到停机
        return None

    monkeypatch.setattr(wm, "_STOP", stop)
    monkeypatch.setattr(wm.signal, "signal", lambda *a, **k: None)
    monkeypatch.setattr(sc_mod.SupabaseClient, "get_instance", classmethod(lambda cls: object()))
    monkeypatch.setattr(wm, "_assert_schema_ready", lambda db: None)
    monkeypatch.setattr(wm, "_start_context_jobs", _fake_start)
    with caplog.at_level(logging.INFO, logger="worker"):
        wm.main()
    assert started == [stop]
    warns = [r.getMessage() for r in caplog.records if r.name == "worker" and r.levelno == logging.WARNING]
    assert len(warns) == 1 and "RuntimeError" in warns[0] and "MOONSHOT_API_KEY" not in warns[0]
