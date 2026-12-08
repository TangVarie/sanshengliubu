"""背景卡: 只有撞了唯一索引(Postgres 23505)才退成 failed(superseded)(Codex 复审 P2)。

写回 / 僵尸回收 / 停机交回想把行放回 pending 时, 超时、断网这类别的写库错误不能当成「写作台开了新的一版」:
那会把这个项目唯一的一版永久标 failed, 吃掉它剩下的重试。别的错一律留给僵尸回收(行还是 building, attempts 不动)。
全部合成数据(虚构品牌)。
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from context_card import runner as runner_mod
from context_card.llm import LLMError
from ctx_fakes import FakeLLM
from test_context_card import NOW, _iso, draft_ok, make_env, make_runner, row, script

DUP = 'duplicate key value violates unique constraint "project_context_one_pending"'


class _ApiErrorLike(Exception):
    """和 postgrest 的 APIError 同形: code 在属性上, str() 是原始错误 dict 的文本。"""

    def __init__(self, error: dict):
        self.code = error.get("code")
        self.message = error.get("message")
        super().__init__(str(error))


def _api_error(code: str, message: str) -> Exception:
    error = {"code": code, "message": message, "hint": None, "details": None}
    try:
        from postgrest.exceptions import APIError
    except ImportError:  # pragma: no cover — 没装 supabase 时用同形的替身
        return _ApiErrorLike(error)
    return APIError(error)


def _coded(code: str, text: str) -> Exception:
    exc = Exception(text)
    exc.code = code                                     # type: ignore[attr-defined]
    return exc


KEY = "Key (project_id)=(proj-0001) already exists."
UNIQUE = [                                              # 除第一条外, 每条只留一条线索
    _api_error("23505", DUP),                           # supabase / postgrest 的 APIError 原样
    _coded("23505", "409 Conflict"),                    # 只有 exc.code
    Exception({"code": "23505", "details": KEY}),       # 只有 dict 里的 code
    Exception(json.dumps({"code": "23505", "details": KEY})),   # 只有 JSON 文本里的 code
    Exception(DUP),                                     # 只有 Postgres 的报错文字
]
OTHER = [
    TimeoutError("timed out"),
    ConnectionError("connection reset by peer"),
    _api_error("57014", "canceling statement due to statement timeout"),
    _api_error("23514", 'new row violates check constraint "project_context_status_check"'),
    RuntimeError("relation busy"),
]


@pytest.mark.parametrize("exc", UNIQUE)
def test_unique_violation_is_recognised_in_the_shapes_the_client_raises(exc):
    assert runner_mod._unique_violation(exc) is True


@pytest.mark.parametrize("exc", OTHER)
def test_other_write_errors_are_not_unique_violations(exc):
    assert runner_mod._unique_violation(exc) is False


def _fail_first_call(monkeypatch, store, name: str, exc: Exception) -> list:
    """store.<name> 第一次抛 exc(请求没到库), 之后照常。回调用记录。"""
    real = getattr(store, name)
    calls: list = []

    def wrapped(*a, **k):
        calls.append((a, k))
        if len(calls) == 1:
            raise exc
        return real(*a, **k)

    monkeypatch.setattr(store, name, wrapped)
    return calls


def _state(db) -> tuple:
    r = row(db)
    return r["status"], r["error_class"], r["attempts"]


# ── 写回: 可重试的失败放回 pending ─────────────────────────────────────
def test_write_back_timeout_keeps_the_only_version_and_its_remaining_retry(monkeypatch):
    db = make_env()                                       # 只有这一版, 没有更新的一版
    clock = {"now": NOW}
    llm = FakeLLM(script(zhongshu=[LLMError("vendor_error"), draft_ok()]))
    runner = make_runner(db, llm, clock=lambda: clock["now"])
    calls = _fail_first_call(monkeypatch, runner.store, "finish", TimeoutError("timed out"))
    assert runner.tick() == "lost"
    assert len(calls) == 1                                # 不再补写一次 failed(superseded)
    assert _state(db) == ("building", None, 1)            # 留给僵尸回收, 用掉的认领次数不变
    clock["now"] = NOW + timedelta(minutes=25)            # 心跳停了 > CONTEXT_STALE_MINUTES
    assert runner.tick() == "ready"                       # 回收放回 pending(stale), 剩下的那次重试照用
    assert _state(db) == ("ready", None, 2)


def test_write_back_unique_violation_is_still_superseded(monkeypatch):
    db = make_env()
    runner = make_runner(db, FakeLLM(script(zhongshu=[LLMError("vendor_error")])))
    _fail_first_call(monkeypatch, runner.store, "finish", _api_error("23505", DUP))
    assert runner.tick() == "failed"
    assert _state(db) == ("failed", "superseded", 1)


# ── 僵尸回收 ──────────────────────────────────────────────────────────
def _stale_building(db) -> None:
    row(db).update(status="building", attempts=1, claimed_at=_iso(NOW - timedelta(minutes=30)),
                   heartbeat_at=_iso(NOW - timedelta(minutes=25)))


def test_reclaim_timeout_skips_the_row_and_the_next_scan_requeues_it(monkeypatch):
    db = make_env()
    _stale_building(db)
    runner = make_runner(db, FakeLLM(script()))
    calls = _fail_first_call(monkeypatch, runner.store, "reclaim", TimeoutError("timed out"))
    assert runner.reclaim_stale(NOW) == 0 and len(calls) == 1
    assert _state(db) == ("building", None, 1)
    assert runner.reclaim_stale(NOW) == 1                 # 下一轮扫描照常放回 pending
    assert _state(db) == ("pending", "stale", 1)


def test_reclaim_unique_violation_is_still_superseded(monkeypatch):
    db = make_env()
    _stale_building(db)
    runner = make_runner(db, FakeLLM(script()))
    _fail_first_call(monkeypatch, runner.store, "reclaim", Exception(DUP))
    assert runner.reclaim_stale(NOW) == 1
    assert _state(db) == ("failed", "superseded", 1)


# ── 停机交回 ──────────────────────────────────────────────────────────
def _claimed(runner) -> tuple[dict, str]:
    token = _iso(NOW)
    assert runner.store.try_claim("row-0001", 0, token, now_iso=token)
    return runner.store.fetch_row("row-0001"), token


def test_stop_release_timeout_is_left_for_zombie_reclaim(monkeypatch):
    db = make_env()
    runner = make_runner(db, FakeLLM(script()))
    r, token = _claimed(runner)
    calls = _fail_first_call(monkeypatch, runner.store, "finish", TimeoutError("timed out"))
    with pytest.raises(TimeoutError):                     # 心跳线程接住, 记「停机交回失败, 留给僵尸回收」
        runner._release_on_stop(r, token, {"refunded": 1})
    assert len(calls) == 1
    assert _state(db) == ("building", None, 1)
    assert runner.reclaim_stale(NOW + timedelta(minutes=25)) == 1
    assert _state(db) == ("pending", "stale", 1)


def test_stop_release_unique_violation_is_still_superseded(monkeypatch):
    db = make_env()
    runner = make_runner(db, FakeLLM(script()))
    r, token = _claimed(runner)
    _fail_first_call(monkeypatch, runner.store, "finish", Exception({"code": "23505", "message": DUP}))
    assert runner._release_on_stop(r, token, {"refunded": 1}) == "failed"
    assert _state(db) == ("failed", "superseded", 1)
