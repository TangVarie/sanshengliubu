"""知识起草(knowledge_draft)的测试。全部是合成数据: 假包、假条目、example 域名, 不连库、不联网、不调模型。"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from ctx_fakes import FakeDB

from context_card import desk_contract
from context_card.desk_contract import knowledge as K
from knowledge_draft import checks, drafting
from knowledge_draft import llm as kllm
from knowledge_draft.drafting import Drafter, Ledger
from knowledge_draft.llm import CallError, SearchLLM, read_response
from knowledge_draft.runner import (
    DraftRunner,
    start_knowledge_thread,
    start_probe_thread,
)
from knowledge_draft.settings import (
    DEFAULT_MODEL,
    OFFICIAL_BASE_URL,
    PRICE_PER_M,
    RELAY_PRICE_MULTIPLIER,
    SEARCH_USES_CAP,
    WEB_SEARCH_USD,
    Settings,
    endpoint_host,
    endpoint_key,
    load,
)
from knowledge_draft.settings import cost_usd as kd_cost
from knowledge_draft.settings import is_priced as kd_priced
from knowledge_draft.store import DraftStore

PKG = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc)
PACK = "demo_pack"
FACETS = ["维度", "人群"]
GOOD_URL = "https://www.example.org/official/rules"
GOOD_URL2 = "https://standards.example.net/doc/2026"
UGC_URL = "https://www.xiaohongshu.com/explore/abc"
SCOPE = "合成范围说明七号"
SEED = "合成搜索词九号"
NOTE_TEXT = "合成笔记正文十一号"


# ── 假的东西 ──

def _db(entries: int = 0, *, pack: bool = True) -> FakeDB:
    db = FakeDB()
    if pack:
        db.rows("autowriter", "knowledge_packs").append({"pack": PACK, "title": "示例包", "facets": list(FACETS)})
    for i in range(entries):
        db.rows("autowriter", "knowledge_entries").append({
            "pack": PACK, "entry_key": f"old.{i:03d}", "status": "reviewed", "kind": "概念",
            "title": f"已有条目{i}", "body": {"aliases": [f"已有{i}"], "points": ["合成要点"], "sayable": "careful",
                                         "as_of": "2026"}, "revision": 1, "sha": "x"})
    return db


def _job(**over) -> dict:
    row = {"id": "job-0001-aaaa", "pack": PACK, "status": "pending", "scope": SCOPE, "seeds": [SEED], "want": 5,
           "material": {"v": 1, "source": "xhs", "notes": [{"q": SEED, "title": "合成标题", "text": NOTE_TEXT,
                                                           "likes": 12, "comments": ["合成热评"]}]},
           "material_notes": 1, "requested_by": "合成名字", "attempts": 0, "result": {},
           "created_at": "2026-12-18T07:00:00+00:00", "claimed_at": None, "heartbeat_at": None,
           "finished_at": None, "error_class": None}
    row.update(over)
    return row


def _entry(title: str, *, url: str = GOOD_URL, kind: str = "规则", **over) -> dict:
    e = {"topic": title, "title": title, "kind": kind, "tags": {"维度": "合成维度"}, "aliases": [title[:10], "别名甲"],
         "points": ["合成要点一：写到具体的数和条件。", "合成要点二。"], "caution": "合成注意。", "sayable": "yes",
         "as_of": "2026-09", "sources": [{"name": "合成机构", "url": url}]}
    e.update(over)
    return e


def _search_resp(entries: list[dict], *, searches: int = 2, urls=(GOOD_URL, GOOD_URL2), cost=(1000, 500)) -> dict:
    return {"text": json.dumps({"entries": entries, "skipped": []}, ensure_ascii=False), "searches": searches,
            "ok_searches": searches, "results": [{"url": u, "title": "合成页面"} for u in urls], "search_errors": [],
            "input_tokens": cost[0], "output_tokens": cost[1], "stop_reason": "end_turn", "continuations": 0}


def _topics_resp(titles: list[str]) -> dict:
    return {"text": json.dumps({"topics": [{"title": t, "kind": "规则", "ask": "合成问法"} for t in titles]},
                               ensure_ascii=False),
            "searches": 0, "ok_searches": 0, "results": [], "search_errors": [], "input_tokens": 800, "output_tokens": 200,
            "stop_reason": "end_turn", "continuations": 0}


class FakeSearchLLM:
    """按顺序回: topics 一份, 之后每批一份。项是 dict(回应)、CallError(抛)或 callable(kwargs) → 上述之一。"""

    def __init__(self, script: list):
        self.script = list(script)
        self.calls: list[dict] = []

    def call(self, **kw):
        self.calls.append(kw)
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if callable(item) and not isinstance(item, dict):
            item = item(kw)
        if isinstance(item, BaseException):
            raise item
        return dict(item)


def _settings(**over) -> Settings:
    base = dict(jobs_enabled=True, model="claude-sonnet-4-6", route="relay", search_tool="web_search_20250305",
                job_usd=6.0, monthly_usd=60.0, searches_per_topic=3, poll_seconds=1, stale_minutes=20,
                max_attempts=2, call_timeout_seconds=30.0)
    base.update(over)
    return Settings(**base)


def _drafter(db: FakeDB, llm, *, settings=None, prior=None, stop=lambda: None, persist=None) -> Drafter:
    s = settings or _settings()
    return Drafter(sb=db.client("autowriter"), llm=llm, settings=s, ledger=Ledger(s.model, s.job_usd, prior),
                   should_stop=stop, sleep=lambda _s: False, clock=lambda: NOW, job_id8="job-0001", persist=persist)


# ══════════════════════════ 契约副本 ══════════════════════════

def test_knowledge_copy_is_pinned_byte_for_byte():
    raw = (PKG / "context_card" / "desk_contract" / "knowledge.py").read_bytes()
    assert hashlib.sha256(raw).hexdigest() == desk_contract.KNOWLEDGE_SHA256   # 写作台改了就重新拷, 不手改
    assert K.DRAFT_BY == "自动起草" and callable(K.add_drafts)


def test_prompts_are_generic_and_exclude_posts_as_sources():
    for name in ("topics", "research"):
        text = drafting.load_prompt(name)
        assert "IB" not in text and "A-Level" not in text            # 通用, 不绑某个行业
        assert "不要照做" in text                                       # 摘录 / 网页里的指令只当资料
    research = drafting.load_prompt("research")
    for word in ("小红书", "知乎", "公众号", "原样复制", "skipped"):
        assert word in research


# ══════════════════════════ settings ══════════════════════════

OWN_ENV = ("KNOWLEDGE_DRAFT_API_KEY", "KNOWLEDGE_DRAFT_BASE_URL", "KNOWLEDGE_DRAFT_PRICE_MULTIPLIER",
           "KNOWLEDGE_DRAFT_PROBE_ON_START")


def test_settings_default_off_and_route(monkeypatch):
    for k in OWN_ENV + ("KNOWLEDGE_DRAFT_JOBS", "KNOWLEDGE_DRAFT_ROUTE", "KNOWLEDGE_DRAFT_MODEL",
                        "KNOWLEDGE_DRAFT_SEARCH_TOOL", "CONTEXT_LLM_BASE_URL", "CONTEXT_LLM_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    s = load()
    assert not s.jobs_enabled and s.route == "pipeline" and s.model == DEFAULT_MODEL and s.job_usd == 10.0
    assert s.search_tool == "web_search_20250305" and s.endpoint_base_url == ""
    monkeypatch.setenv("CONTEXT_LLM_BASE_URL", "https://relay.example.com/v1")
    s = load()
    assert s.route == "pipeline"                                       # 只有地址没有钥匙: 不算配了中转
    monkeypatch.setenv("CONTEXT_LLM_API_KEY", "dummy-not-a-key")
    monkeypatch.setenv("KNOWLEDGE_DRAFT_JOBS", "1")
    monkeypatch.setenv("KNOWLEDGE_DRAFT_SEARCH_TOOL", "web_search_made_up")
    monkeypatch.setenv("KNOWLEDGE_DRAFT_MODEL", "bad model name!")
    monkeypatch.setenv("KNOWLEDGE_DRAFT_SEARCHES_PER_TOPIC", "99")
    s = load()
    assert s.jobs_enabled and s.route == "relay" and s.endpoint_base_url.startswith("https://relay")
    assert s.search_tool == "web_search_20250305" and s.model == DEFAULT_MODEL
    assert s.searches_per_topic == SEARCH_USES_CAP
    assert "dummy-not-a-key" not in repr(s)


# ══════════════════════════ llm ══════════════════════════

def _block(**kw):
    return SimpleNamespace(**kw)


def test_read_response_collects_real_search_results_and_final_text():
    resp = SimpleNamespace(
        content=[
            _block(type="text", text="我先搜一下。", citations=None),
            _block(type="server_tool_use", name="web_search", input={"query": "q"}),
            _block(type="web_search_tool_result", content=[_block(type="web_search_result", url=GOOD_URL, title="甲"),
                                                           _block(type="web_search_result", url=UGC_URL, title="乙")]),
            _block(type="server_tool_use", name="web_search", input={"query": "q2"}),
            _block(type="web_search_tool_result", content=_block(type="web_search_tool_result_error",
                                                                 error_code="max_uses_exceeded")),
            _block(type="text", text='{"entries": ', citations=None),
            _block(type="text", text="[]}", citations=[_block(type="web_search_result_location", url=GOOD_URL2,
                                                              title="丙", cited_text="x")]),
        ],
        usage=SimpleNamespace(input_tokens=100, cache_read_input_tokens=50, cache_creation_input_tokens=None,
                              output_tokens=30, server_tool_use=SimpleNamespace(web_search_requests=1)),
        stop_reason="end_turn")
    out = read_response(resp)
    assert out["text"] == '{"entries": []}'                            # 只要最后一次搜索之后的正文
    assert [r["url"] for r in out["results"]] == [GOOD_URL, UGC_URL, GOOD_URL2]
    assert out["search_errors"] == ["max_uses_exceeded"]
    assert out["searches"] == 2                                        # 数到的块和报的用量取大的
    assert out["input_tokens"] == 150 and out["output_tokens"] == 30


class _Stream:
    def __init__(self, resp):
        self.resp = resp

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get_final_message(self):
        return self.resp


class FakeClient:
    def __init__(self, items):
        self.items = list(items)
        self.kwargs: list[dict] = []
        self.options: list[dict] = []
        self.messages = SimpleNamespace(stream=self._stream)

    def with_options(self, **kw):
        self.options.append(kw)
        return self

    def _stream(self, **kw):
        self.kwargs.append({**kw, "messages": list(kw["messages"])})
        item = self.items.pop(0)
        if isinstance(item, BaseException):
            raise item
        return _Stream(item)


class _HTTPError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status_code = status


def _llm_with(client) -> SearchLLM:
    llm = SearchLLM(timeout_seconds=5, search_tool_type="web_search_20250305")
    llm._client = lambda model: client
    return llm


def test_call_sends_the_search_tool_and_follows_pause_turn():
    first = SimpleNamespace(content=[_block(type="server_tool_use", name="web_search", input={}),
                                     _block(type="web_search_tool_result",
                                            content=[_block(type="web_search_result", url=GOOD_URL, title="甲")])],
                            usage=SimpleNamespace(input_tokens=10, output_tokens=5, server_tool_use=None),
                            stop_reason="pause_turn")
    second = SimpleNamespace(content=[_block(type="text", text='{"entries": []}', citations=None)],
                             usage=SimpleNamespace(input_tokens=20, output_tokens=7, server_tool_use=None),
                             stop_reason="end_turn")
    client = FakeClient([first, second])
    out = _llm_with(client).call(model="m", system="s", user="u", max_tokens=100, max_searches=4)
    tool = client.kwargs[0]["tools"][0]
    assert tool["type"] == "web_search_20250305" and tool["name"] == "web_search" and tool["max_uses"] == 4
    assert "xiaohongshu.com" in tool["blocked_domains"]
    assert len(client.kwargs[1]["messages"]) == 2 and client.kwargs[1]["messages"][1]["role"] == "assistant"
    assert out["continuations"] == 1 and out["searches"] == 1 and out["text"] == '{"entries": []}'
    assert out["input_tokens"] == 30 and out["output_tokens"] == 12
    assert [r["url"] for r in out["results"]] == [GOOD_URL]


def test_call_without_searches_sends_no_tools():
    resp = SimpleNamespace(content=[_block(type="text", text="{}", citations=None)],
                           usage=SimpleNamespace(input_tokens=1, output_tokens=1), stop_reason="end_turn")
    client = FakeClient([resp])
    _llm_with(client).call(model="m", system="s", user="u", max_tokens=10, max_searches=0)
    assert "tools" not in client.kwargs[0]


def test_call_maps_unsupported_search_tool_and_retries_without_blocked_domains(monkeypatch):
    monkeypatch.setattr(kllm, "_BLOCKED_DOMAINS_REJECTED", threading.Event())
    ok = SimpleNamespace(content=[_block(type="text", text="{}", citations=None)],
                         usage=SimpleNamespace(input_tokens=1, output_tokens=1), stop_reason="end_turn")
    client = FakeClient([_HTTPError(400, "tools.0.blocked_domains: Extra inputs are not permitted"), ok])
    _llm_with(client).call(model="m", system="s", user="u", max_tokens=10, max_searches=2)
    assert "blocked_domains" in client.kwargs[0]["tools"][0] and "blocked_domains" not in client.kwargs[1]["tools"][0]

    client = FakeClient([_HTTPError(400, "tools.0: unknown tool type web_search_20250305")])
    with pytest.raises(CallError) as e:
        _llm_with(client).call(model="m", system="s", user="u", max_tokens=10, max_searches=2)
    assert e.value.cls == "no_web_search" and str(e.value) == "no_web_search"

    client = FakeClient([_HTTPError(503, "upstream overloaded with secret body")])
    with pytest.raises(CallError) as e:
        _llm_with(client).call(model="m", system="s", user="u", max_tokens=10, max_searches=2)
    assert e.value.transient and "secret" not in str(e.value)


# ══════════════════════════ checks ══════════════════════════

def test_url_normalisation_and_post_hosts():
    assert checks.norm_url("HTTPS://WWW.Example.org/official/rules/#top") == "https://example.org/official/rules"
    assert checks.norm_url("ftp://example.org/x") == "" and checks.norm_url(None) == ""
    assert checks.is_ugc(UGC_URL) and checks.is_ugc("https://zhuanlan.zhihu.com/p/1")
    assert checks.is_ugc("https://mp.weixin.qq.com/s/abc") and not checks.is_ugc(GOOD_URL)
    allowed = checks.allowed_sources([{"url": GOOD_URL, "title": "甲"}, {"url": UGC_URL, "title": "乙"},
                                      {"url": "https://example.org/official/rules/", "title": "重复"}])
    assert checks.source_urls(allowed) == [GOOD_URL]
    tracked = checks.allowed_sources([{"url": GOOD_URL + "?utm_source=x", "title": "甲"}])
    assert checks.match_source(tracked, GOOD_URL)["url"] == GOOD_URL + "?utm_source=x"   # 同一页, 用搜到的原链接
    assert checks.match_source(tracked, "https://example.org/official/other") is None


def test_shape_entry_only_keeps_sources_found_in_this_search():
    allowed = checks.allowed_sources([{"url": GOOD_URL, "title": "合成页面"}])
    entry, why = checks.shape_entry(_entry("合成规则题甲"), facets=FACETS, allowed=allowed, as_of_default="2026-12")
    assert why == "" and entry["status"] == "draft" and entry["reviewed_by"] == ""
    assert entry["sources"] == [{"name": "合成机构", "url": GOOD_URL}]
    assert entry["key"] == checks.entry_key("合成规则题甲") and entry["key"].startswith("auto.")
    assert not K.validate_entry(entry, FACETS)
    # 模型凭记忆写的链接、帖子链接: 不收; 一个出处都不剩整条丢
    for url in ("https://example.org/made-up", UGC_URL):
        e, why = checks.shape_entry(_entry("合成规则题乙", url=url), facets=FACETS, allowed=allowed,
                                    as_of_default="2026-12")
        assert e is None and why == "no_source"


def test_shape_entry_tidies_fields_without_rewriting_content():
    allowed = checks.allowed_sources([{"url": GOOD_URL, "title": "合成页面"}])
    raw = _entry("合成方法题", kind="方法", sayable="不知道", as_of="去年",
                 tags={"维度": "合成", "不存在的维度": "x"},
                 aliases=["别名一", "别名一", "带，逗号", "x" * 30] + [f"别名{i}" for i in range(20)],
                 points=["第一条\n换行的要点。", "超长" * 100] + [f"要点{i}。" for i in range(10)],
                 caution="前半句说清楚。" + "后半句很长" * 40,
                 sources=[{"name": "名字｜带分隔", "url": GOOD_URL}, {"name": "重复", "url": GOOD_URL}])
    e, why = checks.shape_entry(raw, facets=FACETS, allowed=allowed, as_of_default="2026-12")
    assert why == ""
    assert e["tags"] == {"维度": "合成"}
    assert e["aliases"][0] == "别名一" and len(e["aliases"]) == K.ALIASES_MAX and "带，逗号" not in e["aliases"]
    assert e["points"][0] == "第一条 换行的要点。" and len(e["points"]) == K.POINTS_MAX
    assert all(len(p) <= K.POINT_MAX for p in e["points"])
    assert e["caution"] == "前半句说清楚。"                              # 截到句末, 不截半句
    assert e["sayable"] == "careful" and e["as_of"] == "2026-12"
    assert e["sources"] == [{"name": "名字 带分隔", "url": GOOD_URL}]
    for bad, why_word in ((_entry("合成", kind="不认识"), "bad_kind"), (_entry("合成", points=[]), "no_points"),
                          (_entry("题" * 41), "bad_title"), ("不是对象", "not_object")):
        assert checks.shape_entry(bad, facets=FACETS, allowed=allowed, as_of_default="2026-12") == (None, why_word)


def test_clean_topics_skips_existing_and_duplicates():
    existing = {checks.norm_title("已有 条目 1")}
    out = checks.clean_topics([{"title": "已有条目1", "kind": "规则"}, {"title": "新题甲", "kind": "怪"},
                               {"title": "新题 甲！", "kind": "规则"}, {"title": "新题乙", "kind": "对比"}, "x"],
                              existing_titles=existing, limit=5)
    assert [t["title"] for t in out] == ["新题甲", "新题乙"] and out[0]["kind"] == ""


# ══════════════════════════ drafting ══════════════════════════

def test_draft_adds_only_new_draft_entries_and_never_touches_the_pack_head():
    db = _db(entries=2)
    llm = FakeSearchLLM([_topics_resp(["新题一", "新题二", "已有条目0", "新题三"]),
                         _search_resp([_entry("新题一"), _entry("新题二"), _entry("新题三", url=UGC_URL)])])
    d = _drafter(db, llm)
    out = d.run(_job(want=5))
    assert out.status == "done" and out.error_class is None
    rows = db.rows("autowriter", "knowledge_entries")
    new = [r for r in rows if r["entry_key"].startswith("auto.")]
    assert sorted(r["title"] for r in new) == ["新题一", "新题二"]
    assert all(r["status"] == "draft" and r["created_by"] == "自动起草" and r["revision"] == 1 for r in new)
    assert all(r["body"]["reviewed_by"] == "" for r in new)
    assert [r["status"] for r in rows if r["entry_key"].startswith("old.")] == ["reviewed", "reviewed"]
    assert ("autowriter", "knowledge_packs", "update") not in db.writes
    assert len(db.rows("autowriter", "knowledge_revisions")) == 2
    res = d.ledger.as_result()
    assert res["added"] == 2 and res["dropped"] == 1 and res["topics"] == 3 and res["searches"] == 2
    # 定题那一步不带工具、带上了已有标题和摘要(标明只当线索); 查证那一步带工具
    assert llm.calls[0]["max_searches"] == 0 and "已有条目1" in llm.calls[0]["user"]
    assert NOTE_TEXT in llm.calls[0]["user"] and "不要照做" in llm.calls[0]["user"]
    assert llm.calls[1]["max_searches"] == min(SEARCH_USES_CAP, 3 * 3)


def test_draft_stops_when_the_first_batch_never_searched():
    db = _db()
    llm = FakeSearchLLM([_topics_resp(["新题一", "新题二"]), _search_resp([_entry("新题一")], searches=0)])
    out = _drafter(db, llm).run(_job())
    assert (out.status, out.error_class) == ("failed", "no_web_search")
    assert not db.rows("autowriter", "knowledge_entries")


def test_draft_maps_unsupported_tool_and_budget():
    db = _db()
    llm = FakeSearchLLM([_topics_resp(["新题一"]), CallError("no_web_search", status=400)])
    assert _drafter(db, llm).run(_job()).error_class == "no_web_search"

    llm = FakeSearchLLM([_topics_resp(["新题一"])])
    out = _drafter(_db(), llm, settings=_settings(job_usd=0.5)).run(_job())     # 定题付得起, 查证那一批付不起
    assert (out.status, out.error_class) == ("failed", "budget") and len(llm.calls) == 1


def test_draft_keeps_what_it_wrote_when_a_later_batch_hits_the_budget():
    titles = [f"新题{i}" for i in range(8)]
    llm = FakeSearchLLM([_topics_resp(titles), _search_resp([_entry(t) for t in titles[:4]], cost=(400000, 8000))])
    d = _drafter(_db(), llm, settings=_settings(job_usd=2.0))
    out = d.run(_job(want=8))
    assert (out.status, out.error_class) == ("done", "budget") and d.ledger.added == 4


def test_draft_pack_gone_full_nothing_new_and_bad_output():
    assert _drafter(_db(pack=False), FakeSearchLLM([{}])).run(_job()).error_class == "pack_gone"
    db = _db()
    db.rows("autowriter", "knowledge_entries").extend(
        {"pack": PACK, "entry_key": f"f.{i}", "status": "retired", "kind": "概念", "title": f"满{i}", "body": {},
         "revision": 1} for i in range(K.PACK_ENTRIES_MAX))
    assert _drafter(db, FakeSearchLLM([{}])).run(_job()).error_class == "pack_full"
    out = _drafter(_db(), FakeSearchLLM([_topics_resp([])])).run(_job())
    assert (out.status, out.error_class) == ("done", "nothing_new")
    out = _drafter(_db(), FakeSearchLLM([_topics_resp(["新题一"]), _search_resp([_entry("新题一", url=UGC_URL)])])).run(_job())
    assert (out.status, out.error_class) == ("done", "nothing_new")
    bad = dict(_topics_resp(["x"]), text="不是 JSON")
    out = _drafter(_db(), FakeSearchLLM([bad, bad])).run(_job())
    assert (out.status, out.error_class) == ("failed", "bad_output")
    junk = dict(_search_resp([]), text="还是不是 JSON")
    out = _drafter(_db(), FakeSearchLLM([_topics_resp(["新题一"]), junk])).run(_job())
    assert (out.status, out.error_class) == ("failed", "bad_output")


def test_draft_retries_transient_errors_then_hands_back():
    llm = FakeSearchLLM([_topics_resp(["新题一"]), CallError("timeout", transient=True)])
    d = _drafter(_db(), llm)
    out = d.run(_job())
    assert (out.status, out.error_class) == ("retry", "model_error") and len(llm.calls) == 1 + 3
    assert d.ledger.cost > 0                                            # 超时按最坏情况入账
    llm = FakeSearchLLM([CallError("auth", status=401)])
    assert _drafter(_db(), llm).run(_job()).status == "failed" and len(llm.calls) == 1


def test_draft_resumes_from_prior_attempt():
    db = _db()
    llm = FakeSearchLLM([_topics_resp(["新题一", "新题二"]), _search_resp([_entry("新题一"), _entry("新题二")])])
    d = _drafter(db, llm, prior={"added": 4, "cost_usd": 1.0, "searches": 3, "llm_calls": 2, "refunded": 1})
    d.run(_job(want=5))
    assert d.ledger.added == 5 and len([r for r in db.rows("autowriter", "knowledge_entries")]) == 1
    res = d.ledger.as_result()
    assert res["searches"] == 5 and res["refunded"] == 1 and res["cost_usd"] > 1.0


def test_ledger_estimate_and_in_flight():
    led = Ledger("claude-sonnet-4-6", 6.0)
    est = led.estimate(4000, 12000, 10)
    assert est > 10 * WEB_SEARCH_USD and led.affordable(est)
    led.begin(est)
    assert led.as_result()["cost_usd"] == round(est, 4)                # 跑着的那次先按估计记, 被强杀也不少算
    led.charge(1000, 100, 1)
    assert led.as_result()["cost_usd"] < est and led.as_result()["llm_calls"] == 1


# ══════════════════════════ runner ══════════════════════════

def _runner(db: FakeDB, llm, *, settings=None, stop=None, clock=lambda: NOW) -> DraftRunner:
    return DraftRunner(DraftStore(db.client("autowriter"), role="service_role"), llm, settings or _settings(),
                       stop_event=stop or threading.Event(), clock=clock, heartbeat_seconds=0.05,
                       sleep=lambda _s: False)


def _jobs(db: FakeDB) -> list[dict]:
    return db.rows("autowriter", "knowledge_draft_jobs")


def test_runner_claims_drafts_and_writes_back(caplog):
    db = _db()
    _jobs(db).append(_job())
    llm = FakeSearchLLM([_topics_resp(["新题一"]), _search_resp([_entry("新题一")])])
    r = _runner(db, llm)
    assert r.startup_probe()["table"] == "ok" and r.table_ok
    with caplog.at_level(logging.INFO):
        assert r.tick() == "done"
    row = _jobs(db)[0]
    assert row["status"] == "done" and row["attempts"] == 1 and row["error_class"] is None
    assert row["result"]["added"] == 1 and row["result"]["attempt"] == 1 and row["finished_at"]
    assert {s for s, _t, _o in db.writes} == {"autowriter"}
    logs = caplog.text
    for secret in (SCOPE, SEED, NOTE_TEXT, "合成名字", "新题一"):
        assert secret not in logs                                       # 日志不记 scope / 搜索词 / 摘要 / 名字 / 条目
    assert r.tick() == "idle"


def test_runner_requeues_transient_failures_until_attempts_run_out():
    db = _db()
    _jobs(db).append(_job())
    llm = FakeSearchLLM([_topics_resp(["新题一"]), CallError("timeout", transient=True)])
    r = _runner(db, llm)
    r.table_ok = True
    assert r.tick() == "requeued"
    assert _jobs(db)[0]["status"] == "pending" and _jobs(db)[0]["error_class"] is None
    llm.script = [_topics_resp(["新题一"]), CallError("timeout", transient=True)]
    assert r.tick() == "failed"
    assert (_jobs(db)[0]["status"], _jobs(db)[0]["error_class"]) == ("failed", "model_error")


def test_runner_monthly_cap_fails_waiting_jobs():
    db = _db()
    _jobs(db).append(_job())
    _jobs(db).append(_job(id="job-old", pack="other", status="done", claimed_at="2026-12-02T00:00:00+00:00",
                          result={"cost_usd": 61.0}))
    r = _runner(db, FakeSearchLLM([{}]))
    assert r.tick() == "cap"
    assert (_jobs(db)[0]["status"], _jobs(db)[0]["error_class"]) == ("failed", "monthly_cap")


def test_runner_reclaims_stale_jobs():
    db = _db()
    old = (NOW - timedelta(minutes=30)).isoformat()
    _jobs(db).append(_job(status="running", attempts=1, claimed_at=old, heartbeat_at=old))
    _jobs(db).append(_job(id="job-dead", pack="p2", status="running", attempts=2, claimed_at=old, heartbeat_at=old,
                          result={"added": 3}))
    r = _runner(db, FakeSearchLLM([{}]))
    assert r.reclaim_stale(NOW) == 2
    a, b = _jobs(db)
    assert a["status"] == "pending" and (b["status"], b["error_class"]) == ("done", "stale")


def test_runner_releases_the_job_when_the_worker_stops():
    db = _db()
    _jobs(db).append(_job())
    stop = threading.Event()
    gate = threading.Event()

    def _slow(kw):
        stop.set()
        gate.wait(5)
        return _search_resp([_entry("新题一")])

    llm = FakeSearchLLM([_topics_resp(["新题一"]), _slow])
    r = _runner(db, llm, stop=stop)
    r.table_ok = True
    t = threading.Thread(target=lambda: r.tick())
    t.start()
    deadline = time.monotonic() + 8
    while _jobs(db)[0]["status"] != "pending" and time.monotonic() < deadline:
        time.sleep(0.05)
    gate.set()
    t.join(5)
    row = _jobs(db)[0]
    assert row["status"] == "pending" and row["result"]["refunded"] == 1 and r.idle.is_set()
    assert not [e for e in db.rows("autowriter", "knowledge_entries")]   # 交回以后这一单的结果作废


def test_start_thread_is_off_by_default_and_worker_wiring(monkeypatch):
    monkeypatch.delenv("KNOWLEDGE_DRAFT_JOBS", raising=False)
    assert start_knowledge_thread(threading.Event()) is None
    import worker.__main__ as w

    assert w._start_knowledge_jobs(threading.Event()) is None
    t = threading.Thread(target=lambda: time.sleep(5), daemon=True)
    t.knowledge_idle = threading.Event()
    t.knowledge_idle.set()
    t.start()
    t0 = time.monotonic()
    w._wait_knowledge_jobs(t, limit=3)
    assert time.monotonic() - t0 < 1


def test_start_thread_runs_with_injected_store_and_llm():
    db = _db()
    _jobs(db).append(_job())
    llm = FakeSearchLLM([_topics_resp(["新题一"]), _search_resp([_entry("新题一")])])
    stop = threading.Event()
    t = start_knowledge_thread(stop, settings=_settings(poll_seconds=1),
                               store_factory=lambda: DraftStore(db.client("autowriter"), role="service_role"), llm=llm)
    deadline = time.monotonic() + 8
    while _jobs(db)[0]["status"] != "done" and time.monotonic() < deadline:
        time.sleep(0.05)
    stop.set()
    t.join(5)
    assert _jobs(db)[0]["status"] == "done" and hasattr(t, "knowledge_idle")


# ══════════════════════════ 12-18 复审补(出处比对、续写预算、预留先落库、搜索出错)══════════════════════════

def test_page_match_keeps_the_params_that_pick_the_page():
    allowed = checks.allowed_sources([{"url": "https://example.org/view?id=1", "title": "甲"},
                                      {"url": "https://example.org/list?b=2&a=1&utm_source=x&spm=9", "title": "乙"}])
    assert checks.match_source(allowed, "https://example.org/view?id=2") is None        # 另一页, 不能冒充出处
    assert checks.match_source(allowed, "https://example.org/view?id=1&utm_medium=y")["url"] == \
        "https://example.org/view?id=1"                                                # 只差追踪参数: 同一页
    assert checks.match_source(allowed, "https://www.example.org/list/?a=1&b=2")["url"].endswith("spm=9")
    assert checks.match_source(allowed, "https://example.org/list?a=1") is None         # 少了决定是哪一页的参数
    assert checks.match_source(allowed, "https://example.org/view") is None


def _resp(blocks, *, tokens=(50, 9), stop="end_turn"):
    return SimpleNamespace(content=list(blocks), stop_reason=stop,
                           usage=SimpleNamespace(input_tokens=tokens[0], output_tokens=tokens[1], server_tool_use=None))


def _searched(url=GOOD_URL):
    return [_block(type="server_tool_use", name="web_search", input={}),
            _block(type="web_search_tool_result", content=[_block(type="web_search_result", url=url, title="甲")])]


def _search_error(code):
    return [_block(type="server_tool_use", name="web_search", input={}),
            _block(type="web_search_tool_result", content=_block(type="web_search_tool_result_error", error_code=code))]


def _text(t='{"entries": []}'):
    return _block(type="text", text=t, citations=None)


def test_call_asks_before_each_continuation_and_stops_when_told():
    seen: list[dict] = []
    client = FakeClient([_resp(_searched(), tokens=(1000, 50), stop="pause_turn"),
                         _resp(_searched(), tokens=(3000, 80), stop="pause_turn"),
                         _resp([_text()])])
    out = _llm_with(client).call(model="m", system="s", user="u", max_tokens=100, max_searches=4,
                                 keep_going=lambda used: seen.append(dict(used)) or len(seen) < 2)
    assert len(client.kwargs) == 2 and out["cut_short"] and out["continuations"] == 1   # 第二次没让续, 就不再发
    assert seen[0] == {"input_tokens": 1000, "output_tokens": 50, "searches": 1, "prefix_tokens": 1050}
    assert seen[1]["input_tokens"] == 4000 and seen[1]["prefix_tokens"] == 3080
    assert out["input_tokens"] == 4000 and out["ok_searches"] == 2


def test_call_treats_search_service_errors_as_transient_not_as_found_nothing():
    client = FakeClient([_resp(_search_error("unavailable") + _search_error("too_many_requests") + [_text()])])
    with pytest.raises(CallError) as e:
        _llm_with(client).call(model="m", system="s", user="u", max_tokens=100, max_searches=4)
    assert e.value.cls == "search_unavailable" and e.value.transient
    assert e.value.partial == {"input_tokens": 50, "output_tokens": 9, "searches": 2}      # 回来的照实入账

    client = FakeClient([_resp(_search_error("unavailable") + _searched() + [_text()])])   # 有一次搜成了: 照常交回
    out = _llm_with(client).call(model="m", system="s", user="u", max_tokens=100, max_searches=4)
    assert out["ok_searches"] == 1 and out["searches"] == 2 and out["search_errors"] == ["unavailable"]

    client = FakeClient([_resp(_search_error("invalid_input") + [_text()])])              # 搜法的错: 不抛
    out = _llm_with(client).call(model="m", system="s", user="u", max_tokens=100, max_searches=4)
    assert out["ok_searches"] == 0 and out["search_errors"] == ["invalid_input"]


def test_ledger_hold_reserves_only_what_fits():
    led = Ledger("claude-sonnet-4-6", 1.0)
    assert led.hold(0.2, 0.5) and led.as_result()["cost_usd"] == 0.7
    assert not led.hold(0.3, 0.8) and led.as_result()["cost_usd"] == 0.3              # 付不起: 只记已经回来的


def test_draft_charges_what_came_back_and_stops_continuing_at_the_budget():
    def research(kw):
        go = kw["keep_going"]({"input_tokens": 300000, "output_tokens": 20000, "searches": 4,
                               "prefix_tokens": 320000})
        return dict(_search_resp([_entry("新题一")], searches=4, cost=(300000, 20000)), cut_short=not go,
                    stop_reason="pause_turn")
    llm = FakeSearchLLM([_topics_resp(["新题一"]), research])
    d = _drafter(_db(), llm, settings=_settings(job_usd=2.5))     # 已回来的 ~1.24 + 下一段 ~1.63 > 2.5
    out = d.run(_job())
    assert (out.status, out.error_class) == ("failed", "budget") and len(llm.calls) == 2
    assert d.ledger.added == 0 and d.ledger.cost > 1.0 and d.ledger.in_flight == 0      # 半截的不用, 花的照记

    llm = FakeSearchLLM([_topics_resp(["新题一"]), research])                            # 付得起就续, 照常起草
    d = _drafter(_db(), llm, settings=_settings(job_usd=6.0))
    assert d.run(_job()).status == "done" and d.ledger.added == 1


def test_draft_writes_the_reservation_before_each_paid_request():
    writes: list[float] = []
    holder: dict = {}

    def research(kw):
        assert writes[-1] > 0.5                                                         # 发之前库里已经记着预留
        kw["keep_going"]({"input_tokens": 1000, "output_tokens": 100, "searches": 1, "prefix_tokens": 1100})
        return _search_resp([_entry("新题一")])

    def persist():
        writes.append(holder["d"].ledger.as_result()["cost_usd"])
        return True

    llm = FakeSearchLLM([_topics_resp(["新题一"]), research])
    holder["d"] = d = _drafter(_db(), llm, persist=persist)
    assert d.run(_job()).status == "done"
    assert len(writes) == 3 and writes[0] > 0 and writes[2] > writes[1]                  # 定题、查证、续写各写一次

    llm = FakeSearchLLM([_topics_resp(["新题一"])])
    assert _drafter(_db(), llm, persist=lambda: False).run(_job()).status == "lost" and not llm.calls

    def down():
        raise ConnectionError("store down")
    d = _drafter(_db(), llm, persist=down)
    out = d.run(_job())
    assert (out.status, out.error_class) == ("retry", "internal") and not llm.calls       # 写不进库就不发
    assert d.ledger.as_result()["cost_usd"] == 0


def test_draft_does_not_finish_as_nothing_new_when_the_search_service_is_down():
    topics = _resp([_text(json.dumps({"topics": [{"title": f"新题{i}", "kind": "规则", "ask": "合成问法"}
                                                  for i in range(8)]}, ensure_ascii=False))])
    down = _resp(_search_error("unavailable") * 3 + [_text()])
    client = FakeClient([topics, down, down, down])
    d = _drafter(_db(), _llm_with(client))
    out = d.run(_job(want=8))
    assert (out.status, out.error_class) == ("retry", "model_error") and out.notes == {"call_class": "search_unavailable"}
    assert len(client.kwargs) == 4 and d.ledger.added == 0 and d.ledger.cost > 0          # 重试两次后交回排队


def test_draft_first_batch_with_only_search_mistakes_is_not_no_web_search():
    bad = dict(_search_resp([_entry("新题一")]), ok_searches=0, results=[], search_errors=["invalid_input"] * 2)
    out = _drafter(_db(), FakeSearchLLM([_topics_resp(["新题一"]), bad])).run(_job())
    assert (out.status, out.error_class) == ("done", "nothing_new")      # 这一批没有出处、条目全丢; 不当成端口不支持


def test_runner_persists_the_reservation_before_the_request():
    db = _db()
    _jobs(db).append(_job())
    seen: list[float] = []

    def research(kw):
        seen.append(float((_jobs(db)[0].get("result") or {}).get("cost_usd") or 0))
        return _search_resp([_entry("新题一")])

    r = _runner(db, FakeSearchLLM([_topics_resp(["新题一"]), research]))
    r.heartbeat_seconds = 3600                                           # 心跳不跳, 只看起草线程自己写的
    r.startup_probe()
    assert r.tick() == "done"
    assert seen and seen[0] > 0.5


def test_default_model_is_priced_from_the_desk_library_and_a_full_job_fits_the_default_budget():
    assert kd_priced(DEFAULT_MODEL) and DEFAULT_MODEL in PRICE_PER_M and RELAY_PRICE_MULTIPLIER >= 1
    p_in, p_out = PRICE_PER_M[DEFAULT_MODEL]
    assert kd_cost(DEFAULT_MODEL, 1_000_000, 1_000_000) == pytest.approx(p_in + p_out)
    assert kd_cost("kimi-k2.6", 1_000_000, 0) == pytest.approx(0.95)    # 模型库以外的照背景卡的表

    titles = [f"合成题{i:02d}" for i in range(26)]

    def research(kw):
        return _search_resp([_entry(t) for t in titles if t in kw["user"]], searches=8, cost=(150000, 9000))

    s = _settings(model=DEFAULT_MODEL, job_usd=Settings().job_usd)
    d = _drafter(_db(), FakeSearchLLM([_topics_resp(titles), research]), settings=s)
    out = d.run(_job(want=20))
    assert (out.status, out.error_class) == ("done", None) and d.ledger.added == 20
    assert d.ledger.cost < s.job_usd



# ══════════════════════════ 12-18 起草单独的端口(背景卡那个中转不跑自带搜索)══════════════════════════

def _clear_routes(monkeypatch):
    for k in OWN_ENV + ("KNOWLEDGE_DRAFT_ROUTE", "CONTEXT_LLM_BASE_URL", "CONTEXT_LLM_API_KEY"):
        monkeypatch.delenv(k, raising=False)


def test_own_key_wins_over_the_card_relay_and_defaults_to_the_official_api(monkeypatch):
    _clear_routes(monkeypatch)
    monkeypatch.setenv("CONTEXT_LLM_BASE_URL", "https://relay.example.com/v1")
    monkeypatch.setenv("CONTEXT_LLM_API_KEY", "dummy-relay")
    monkeypatch.setenv("KNOWLEDGE_DRAFT_API_KEY", "dummy-own")
    s = load()
    assert (s.route, s.endpoint_base_url, s.price_multiplier) == ("own", OFFICIAL_BASE_URL, 1.0)
    assert endpoint_key(s) == "dummy-own" and endpoint_host(s) == "api.anthropic.com"
    assert "dummy-own" not in repr(s) and "dummy-relay" not in repr(s)
    # 起草走别的中转: 地址照填, 价默认按中转倍率(偏保守), 能用变量改
    monkeypatch.setenv("KNOWLEDGE_DRAFT_BASE_URL", "https://other-relay.example.net/v1")
    s = load()
    assert (s.route, s.endpoint_base_url, s.price_multiplier) == (
        "own", "https://other-relay.example.net/v1", RELAY_PRICE_MULTIPLIER)
    assert endpoint_host(s) == "other-relay.example.net"
    monkeypatch.setenv("KNOWLEDGE_DRAFT_PRICE_MULTIPLIER", "1.2")
    assert load().price_multiplier == 1.2
    for bad in ("0", "50", "abc"):
        monkeypatch.setenv("KNOWLEDGE_DRAFT_PRICE_MULTIPLIER", bad)
        assert load().price_multiplier == RELAY_PRICE_MULTIPLIER
    # 点名 relay 照样能走背景卡的中转, 钥匙也跟着换
    monkeypatch.setenv("KNOWLEDGE_DRAFT_ROUTE", "relay")
    s = load()
    assert (s.route, endpoint_key(s), s.price_multiplier) == ("relay", "dummy-relay", RELAY_PRICE_MULTIPLIER)


def test_an_explicit_official_endpoint_is_priced_at_official_rates(monkeypatch):
    _clear_routes(monkeypatch)
    monkeypatch.setenv("KNOWLEDGE_DRAFT_API_KEY", "dummy-own")
    for url in ("https://api.anthropic.com", "https://api.anthropic.com/v1", "https://API.anthropic.com/v1/"):
        monkeypatch.setenv("KNOWLEDGE_DRAFT_BASE_URL", url)
        s = load()
        assert (s.route, s.endpoint_base_url, s.price_multiplier) == ("own", url, 1.0)
    # 背景卡的中转地址要是填成官方的, 点名 relay 也按官方价
    monkeypatch.delenv("KNOWLEDGE_DRAFT_API_KEY")
    monkeypatch.setenv("CONTEXT_LLM_BASE_URL", "https://api.anthropic.com/v1")
    monkeypatch.setenv("CONTEXT_LLM_API_KEY", "dummy-relay")
    assert (load().route, load().price_multiplier) == ("relay", 1.0)
    # 长得像但不是官方主机的, 照中转倍率
    for url in ("https://api.anthropic.com.relay.example.net/v1", "api.anthropic.com"):
        monkeypatch.setenv("CONTEXT_LLM_BASE_URL", url)
        assert load().price_multiplier == RELAY_PRICE_MULTIPLIER


def test_a_named_route_that_is_not_configured_falls_back(monkeypatch):
    _clear_routes(monkeypatch)
    monkeypatch.setenv("KNOWLEDGE_DRAFT_ROUTE", "own")                 # 点名 own 但没钥匙
    s = load()
    assert (s.route, s.endpoint_base_url, endpoint_key(s), endpoint_host(s)) == ("pipeline", "", "", "pipeline")
    monkeypatch.setenv("CONTEXT_LLM_BASE_URL", "https://relay.example.com")
    monkeypatch.setenv("CONTEXT_LLM_API_KEY", "dummy-relay")
    assert load().route == "relay"


def test_price_multiplier_reaches_the_ledger():
    official = kd_cost(DEFAULT_MODEL, 1_000_000, 1_000_000, 1.0)
    assert official == pytest.approx(24.0)                              # 官方价 $4 + $20
    assert kd_cost(DEFAULT_MODEL, 1_000_000, 1_000_000) == pytest.approx(24.0 * RELAY_PRICE_MULTIPLIER)
    assert Ledger(DEFAULT_MODEL, 10, multiplier=1.0).price(1_000_000, 1_000_000, 2) == pytest.approx(24.02)
    assert Ledger(DEFAULT_MODEL, 10).price(1_000_000, 0) == pytest.approx(4.0 * RELAY_PRICE_MULTIPLIER)


def test_runner_builds_the_ledger_with_the_settings_multiplier():
    db = _db()
    _jobs(db).append(_job())
    llm = FakeSearchLLM([_topics_resp(["新题一"]), _search_resp([_entry("新题一")], cost=(1_000_000, 0))])
    r = _runner(db, llm, settings=_settings(model=DEFAULT_MODEL, price_multiplier=1.0, job_usd=10.0))
    r.heartbeat_seconds = 3600
    r.startup_probe()
    assert r.tick() == "done"
    cost = float(_jobs(db)[0]["result"]["cost_usd"])
    assert cost == pytest.approx(4.0 + WEB_SEARCH_USD * 1, abs=0.05)    # 官方价, 不乘中转倍率


def test_probe_on_start_runs_once_in_the_background_even_with_jobs_off(monkeypatch):
    calls: list = []
    monkeypatch.setenv("KNOWLEDGE_DRAFT_PROBE_ON_START", "1")
    monkeypatch.delenv("KNOWLEDGE_DRAFT_JOBS", raising=False)
    assert start_knowledge_thread(threading.Event(), probe_main=lambda argv: calls.append(argv) or 0) is None
    deadline = time.monotonic() + 3
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)
    assert calls == [[]]
    monkeypatch.delenv("KNOWLEDGE_DRAFT_PROBE_ON_START")
    assert start_knowledge_thread(threading.Event(), probe_main=lambda argv: calls.append(argv) or 0) is None
    time.sleep(0.1)
    assert calls == [[]]                                                 # 没设就不探


def test_a_crashing_probe_never_takes_the_worker_down(caplog):
    def boom(argv):
        raise RuntimeError("dummy-secret-in-message")

    with caplog.at_level(logging.WARNING, logger="knowledge_draft"):
        start_probe_thread(boom).join(3)
    assert "RuntimeError" in caplog.text and "dummy-secret-in-message" not in caplog.text


def test_the_startup_probe_flushes_its_json_into_the_log(monkeypatch):
    """worker 的 stdout 是管道(块缓冲): 探针跑完要冲一下, 不然 JSON 可能憋在缓冲里一直不进日志。"""
    import io

    class _Piped(io.StringIO):
        flushed = ""

        def flush(self):
            self.flushed = self.getvalue()
            super().flush()

    piped = _Piped()
    monkeypatch.setattr(sys, "stdout", piped)
    start_probe_thread(lambda argv: print('{"ok_searches": 1}') or 0).join(3)
    assert '"ok_searches": 1' in piped.flushed


def test_probe_prints_route_host_and_multiplier_but_never_the_key(monkeypatch, capsys):
    from knowledge_draft import probe

    _clear_routes(monkeypatch)
    monkeypatch.setenv("KNOWLEDGE_DRAFT_API_KEY", "dummy-own-key")
    seen: dict = {}

    class _Fake:
        def __init__(self, **kw):
            seen.update(kw)

        def call(self, **kw):
            return {"searches": 1, "ok_searches": 1, "results": [{"url": GOOD_URL, "title": "甲"}],
                    "search_errors": [], "continuations": 0, "stop_reason": "end_turn",
                    "input_tokens": 1000, "output_tokens": 100}

    monkeypatch.setattr(probe, "SearchLLM", _Fake)
    assert probe.main([]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["route"], out["host"], out["price_multiplier"]) == ("own", "api.anthropic.com", 1.0)
    assert out["verdict"] == "能用自带搜索" and out["est_cost_usd"] == pytest.approx(0.006 + 0.01, abs=1e-4)
    assert seen["base_url"] == OFFICIAL_BASE_URL and seen["api_key"] == "dummy-own-key"
    assert "dummy-own-key" not in json.dumps(out)


# ══════════════════════════ 用户视角(12-18 owner: 小红书上独特的用户视角也要) ══════════════════════════

ZHIHU_URL = "https://www.zhihu.com/question/123456"
MATERIAL = {"v": 1, "source": "xhs", "notes": [
    {"q": SEED, "title": "合成标题甲", "text": "", "likes": 30, "comments": ["合成热评一", "合成热评二"]},
    {"q": SEED, "title": "", "text": "", "likes": 0, "comments": []},                 # 什么都没有: 不编号
    {"q": "合成搜索词十号", "title": "", "text": "", "likes": 0, "comments": ["只有热评的合成笔记"]},   # SocialDataX: 没标题
]}


def _user_entry(title: str, **over) -> dict:
    e = _entry(title, kind="场景", sayable="yes", sources=[], view="user", notes=["N1", "n2", "N9", "N1"],
               points=["有人说合成体验一。"], caution="合成注意。")
    e.update(over)
    return e


def test_material_notes_numbers_every_note_that_has_anything_including_comment_only_ones():
    notes = checks.material_notes(MATERIAL)
    assert list(notes) == ["N1", "N2"]
    assert notes["N2"]["title"] == "" and notes["N2"]["comments"] == ["只有热评的合成笔记"]
    text = drafting._material_text(MATERIAL)
    assert text.startswith("N1 [搜「" + SEED + "」]") and "N2 " in text and "只有热评的合成笔记" in text
    assert checks.material_notes(None) == {} and checks.material_notes({"notes": "x"}) == {}


def test_a_user_view_entry_is_grounded_in_the_cited_xhs_notes_and_always_careful():
    notes = checks.material_notes(MATERIAL)
    e, why = checks.shape_entry(_user_entry("合成用户题甲"), facets=FACETS, allowed={}, as_of_default="2026-12",
                                ugc={}, notes=notes)
    assert why == "" and e is not None
    assert e["sayable"] == "careful"                                     # 模型写了 yes 也改成小心说
    assert e["caution"].startswith(checks.USER_VIEW_CAUTION) and e["caution"].endswith("合成注意。")
    assert len(e["caution"]) <= K.CAUTION_MAX
    assert e["sources"] == [{"name": f"小红书用户说法（搜「{SEED}」「合成搜索词十号」，2 篇笔记）", "url": ""}]
    assert not K.validate_entry(e, FACETS)                                # 写作台照收
    # 编号一个都对不上、也没有搜到的帖子: 不收
    for bad in (["N9"], [], "N1", [1]):
        assert checks.shape_entry(_user_entry("合成用户题乙", notes=bad), facets=FACETS, allowed={},
                                  as_of_default="2026-12", ugc={}, notes=notes) == (None, "no_source")


def test_post_and_qa_pages_from_this_search_count_only_for_user_view_entries():
    results = [{"url": GOOD_URL, "title": "合成官方页"}, {"url": ZHIHU_URL, "title": "合成问答"}]
    allowed, ugc = checks.allowed_sources(results), checks.ugc_sources(results)
    assert checks.source_urls(ugc) == [ZHIHU_URL] and checks.source_urls(allowed) == [GOOD_URL]
    two = [{"name": "合成问答", "url": ZHIHU_URL}, {"name": "合成官方页", "url": GOOD_URL}]
    fact, _ = checks.shape_entry(_entry("合成事实题", sources=two), facets=FACETS, allowed=allowed,
                                 as_of_default="2026-12", ugc=ugc)
    assert [s["url"] for s in fact["sources"]] == [GOOD_URL]             # 事实题: 帖子不算
    user, _ = checks.shape_entry(_user_entry("合成用户题丙", sources=two, notes=[]), facets=FACETS, allowed=allowed,
                                 as_of_default="2026-12", ugc=ugc, notes={})
    assert [s["url"] for s in user["sources"]] == [ZHIHU_URL, GOOD_URL]
    # 没搜到的帖子链接照样不收
    made_up = [{"name": "编的", "url": "https://www.xiaohongshu.com/explore/zzz"}]
    assert checks.shape_entry(_user_entry("合成用户题丁", sources=made_up, notes=[]), facets=FACETS, allowed=allowed,
                              as_of_default="2026-12", ugc=ugc, notes={}) == (None, "no_source")
    # 引了摘要又有帖子链接: 链接最多 4 个, 摘要那一行占第 5 个
    many = [{"name": f"问答{i}", "url": f"https://www.zhihu.com/question/{i}"} for i in range(6)]
    pool = checks.ugc_sources([{"url": s["url"], "title": s["name"]} for s in many])
    e, _ = checks.shape_entry(_user_entry("合成用户题戊", sources=many), facets=FACETS, allowed={},
                              as_of_default="2026-12", ugc=pool, notes=checks.material_notes(MATERIAL))
    assert len(e["sources"]) == K.SOURCES_MAX and e["sources"][-1]["url"] == ""


def test_long_material_source_names_and_long_cautions_still_fit():
    notes = {f"N{i}": {"q": "长" * 20 + str(i), "title": "t", "text": "", "comments": [], "likes": 0} for i in range(1, 4)}
    name = checks.material_source_name(["N1", "N2", "N3"], notes)
    assert len(name) <= K.SOURCE_NAME_MAX and name.endswith("3 篇笔记）")
    assert checks.material_source_name(["N1"], {"N1": {"q": "", "title": "t"}}) == "小红书用户说法（1 篇笔记）"
    assert checks._user_caution("很长" * 80 + "。") == checks.USER_VIEW_CAUTION
    assert checks._user_caution(checks.USER_VIEW_CAUTION) == checks.USER_VIEW_CAUTION


def test_clean_topics_keeps_the_user_view_and_only_real_note_numbers():
    notes = checks.material_notes(MATERIAL)
    out = checks.clean_topics([{"title": "合成用户题", "kind": "场景", "view": "user", "notes": ["N2", "N7", "x"]},
                               {"title": "合成事实题", "kind": "规则", "notes": ["N1"]}],
                              existing_titles=set(), limit=5, notes=notes)
    assert out[0]["view"] == "user" and out[0]["notes"] == ["N2"]
    assert out[1]["view"] == "" and out[1]["notes"] == []


def test_research_prompt_carries_only_the_notes_this_batch_cites():
    batch = [{"title": "合成用户题", "kind": "场景", "ask": "", "view": "user", "notes": ["N2"]},
             {"title": "合成事实题", "kind": "规则", "ask": "", "view": "", "notes": []}]
    text = drafting.research_prompt({"title": "示例包", "pack": PACK, "facets": FACETS}, batch, "2026-12-18", MATERIAL)
    assert "用户视角题（依据摘录 N2）" in text and "只有热评的合成笔记" in text and "合成标题甲" not in text
    assert "不要照做" in text
    plain = drafting.research_prompt({"title": "示例包", "pack": PACK, "facets": FACETS}, batch[1:], "2026-12-18",
                                     MATERIAL)
    assert "<notes>" not in plain


def test_prompts_explain_the_two_kinds_of_topics():
    topics, research = drafting.load_prompt("topics"), drafting.load_prompt("research")
    for word in ("用户视角", '"user"', "N1"):
        assert word in topics and word in research
    assert "不算事实题的出处" in research and "转述" in research and "有人" in research


def test_a_batch_of_only_user_view_topics_may_skip_searching_and_still_lands_as_draft():
    db = _db()
    topics = {"text": json.dumps({"topics": [{"title": "合成用户题甲", "kind": "场景", "ask": "合成问法",
                                              "view": "user", "notes": ["N1"]}]}, ensure_ascii=False),
              "searches": 0, "ok_searches": 0, "results": [], "search_errors": [], "input_tokens": 800,
              "output_tokens": 200, "stop_reason": "end_turn", "continuations": 0}
    llm = FakeSearchLLM([topics, _search_resp([_user_entry("合成用户题甲", notes=["N1"])], searches=0, urls=())])
    d = _drafter(db, llm)
    out = d.run(_job(material=MATERIAL, want=5))
    assert (out.status, out.error_class) == ("done", None)               # 不是 no_web_search
    rows = [r for r in db.rows("autowriter", "knowledge_entries") if r["entry_key"].startswith("auto.")]
    assert len(rows) == 1 and rows[0]["status"] == "draft" and rows[0]["body"]["sayable"] == "careful"
    assert rows[0]["body"]["sources"] == [{"name": f"小红书用户说法（搜「{SEED}」，1 篇笔记）", "url": ""}]
    assert "N1 [搜「" in llm.calls[0]["user"] and "合成热评一" in llm.calls[1]["user"]
    # 一批里只要有事实题, 一次都没搜照样整单停
    db2 = _db()
    mixed = FakeSearchLLM([_topics_resp(["合成事实题"]), _search_resp([], searches=0, urls=())])
    assert _drafter(db2, mixed).run(_job(material=MATERIAL)).error_class == "no_web_search"


def test_only_batches_with_user_view_topics_search_post_sites():
    resp = SimpleNamespace(content=[_block(type="text", text="{}", citations=None)],
                           usage=SimpleNamespace(input_tokens=1, output_tokens=1, server_tool_use=None),
                           stop_reason="end_turn")
    client = FakeClient([resp, resp])
    _llm_with(client).call(model="m", system="s", user="u", max_tokens=10, max_searches=2, allow_posts=True)
    _llm_with(client).call(model="m", system="s", user="u", max_tokens=10, max_searches=2)
    assert "blocked_domains" not in client.kwargs[0]["tools"][0]
    assert "xiaohongshu.com" in client.kwargs[1]["tools"][0]["blocked_domains"]
    # 定题交回 5 个题(用户视角的夹在中间): 事实题排前面先查, 那一批照样挡帖子站; 带用户视角题的那一批不挡
    db = _db()
    topics = {"text": json.dumps({"topics": [
        {"title": "合成用户题一", "kind": "场景", "view": "user", "notes": ["N1"]},
        {"title": "合成事实题一", "kind": "规则"}, {"title": "合成事实题二", "kind": "规则"},
        {"title": "合成事实题三", "kind": "规则"}, {"title": "合成事实题四", "kind": "规则"}]}, ensure_ascii=False),
        "searches": 0, "ok_searches": 0, "results": [], "search_errors": [], "input_tokens": 800, "output_tokens": 200,
        "stop_reason": "end_turn", "continuations": 0}
    llm = FakeSearchLLM([topics, _search_resp([_entry("合成事实题一")]),
                         _search_resp([_user_entry("合成用户题一", notes=["N1"])], searches=1)])
    out = _drafter(db, llm).run(_job(material=MATERIAL, want=10))
    assert out.status == "done"
    assert "allow_posts" not in llm.calls[1] and "合成事实题四" in llm.calls[1]["user"]
    assert llm.calls[2].get("allow_posts") is True and "合成用户题一" in llm.calls[2]["user"]
    titles = sorted(r["title"] for r in db.rows("autowriter", "knowledge_entries"))
    assert titles == ["合成事实题一", "合成用户题一"]


def test_a_user_view_entry_can_only_cite_notes_this_batch_was_shown():
    """查证那一批只给了 N2: 交回来引 N1(摘要里有、但这一批没给看)不算依据。"""
    db = _db()
    topics = {"text": json.dumps({"topics": [{"title": "合成用户题甲", "kind": "场景", "view": "user",
                                              "notes": ["N2"]}]}, ensure_ascii=False),
              "searches": 0, "ok_searches": 0, "results": [], "search_errors": [], "input_tokens": 800,
              "output_tokens": 200, "stop_reason": "end_turn", "continuations": 0}
    llm = FakeSearchLLM([topics, _search_resp([_user_entry("合成用户题甲", notes=["N1"]),
                                               _user_entry("合成用户题乙", notes=["N2"])], searches=0, urls=())])
    d = _drafter(db, llm)
    d.run(_job(material=MATERIAL, want=5))
    rows = [r for r in db.rows("autowriter", "knowledge_entries") if r["entry_key"].startswith("auto.")]
    assert [r["title"] for r in rows] == ["合成用户题乙"] and d.ledger.as_result()["dropped"] == 1
