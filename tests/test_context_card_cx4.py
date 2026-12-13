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
