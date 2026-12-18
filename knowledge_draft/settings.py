"""知识起草线程的开关与上限。全部读环境变量, 读一次就定(进程级), 测试里用 load() 重读。

  KNOWLEDGE_DRAFT_JOBS               1 = worker 起知识起草认领线程; 其余(含不设) = 不起。默认关。
  KNOWLEDGE_DRAFT_MODEL              起草用的模型, 默认 claude-sonnet-4-6(主流水线价目表里有价)。要能用「模型自带的
                                     网页搜索」(Claude 格式 /v1/messages 的 web_search 服务端工具); 中转端口背后的模型
                                     不支持时, 第一次查证就停下、单子记 no_web_search(面板说「中转可能不支持模型自带的
                                     网页搜索」), 一分钱不多花。换成价目表里没有的模型, 先在 context_card/settings.py 的
                                     PRICE_PER_M 加一行(没价的按最贵的价算, 预算照样管得住)。
  KNOWLEDGE_DRAFT_ROUTE              relay = 走背景卡同一个中转端口(CONTEXT_LLM_BASE_URL + CONTEXT_LLM_API_KEY, 两个都配了
                                     才算); pipeline = 走主流水线的模型路由(pipeline.agents.get_client_for_model, claude-*
                                     落在当前激活的 Claude 中转)。不设: 配了中转就 relay, 否则 pipeline。
  KNOWLEDGE_DRAFT_SEARCH_TOOL        web_search 工具的版本, 默认 web_search_20250305(基础版, 认得的端口最多); 端口和模型
                                     支持时可换 web_search_20260318(动态过滤, Claude 4.6 及以后)。
  KNOWLEDGE_DRAFT_JOB_USD            一单最多花多少美元(含它的全部认领、重试和搜索费), 默认 6。到了就停, 已经起草进去的留着,
                                     单子记 budget。
  KNOWLEDGE_DRAFT_MONTHLY_USD        一个月(北京时间自然月)全部单子最多花多少, 默认 60。到了以后排队的单子一律记
                                     monthly_cap(面板说「这个月的额度用完了」), 不留在排队里挡住那个包; 正在起草的那一单
                                     照常做完(它自己的单子预算管着)。
  KNOWLEDGE_DRAFT_SEARCHES_PER_TOPIC 每个题最多搜几次, 默认 3(一次请求的 max_uses = 题数 × 它, 封顶 SEARCH_USES_CAP)。
  KNOWLEDGE_DRAFT_POLL_SECONDS       轮询间隔, 默认 30。
  KNOWLEDGE_DRAFT_STALE_MINUTES      running 行心跳停多久算僵尸, 默认 20。
  KNOWLEDGE_DRAFT_MAX_ATTEMPTS       每单最多认领几次, 默认 2(停机打断的那次退还, 不算)。
  KNOWLEDGE_DRAFT_CALL_TIMEOUT_SECONDS 单次模型请求超时, 默认 600(墙钟硬上限再加 60)。带搜索的请求一次要一两分钟。

花多少按实价算: token 用 context_card.settings.cost_usd(同一张价目表), 搜索每次 WEB_SEARCH_USD。
钥匙(CONTEXT_LLM_API_KEY)不放 Settings、不进日志, runner 起客户端时直接从环境变量读。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

DEFAULT_MODEL = "claude-sonnet-4-6"
SEARCH_TOOLS = ("web_search_20250305", "web_search_20260318")
WEB_SEARCH_USD = 0.01              # Claude 的网页搜索 $10 / 1000 次; 中转按它自己的价, 这里偏保守按官方价记
SEARCH_USES_CAP = 10               # 一次请求最多搜几次
BATCH_TOPICS = 4                   # 一次查证请求带几个题
TOPICS_MAX_TOKENS = 8000
RESEARCH_MAX_TOKENS = 12000
# 预估一次请求花多少(决定付不付得起)用的: 每搜一次, 搜索结果大约给后面的推理多出这么多输入 token
EST_TOKENS_PER_SEARCH = 8000


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    try:
        return max(minimum, int(str(os.environ.get(name, default)).strip()))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    try:
        return max(minimum, float(str(os.environ.get(name, default)).strip()))
    except (TypeError, ValueError):
        return default


def _model_name(name: str, default: str) -> str:
    """模型名只认字母、数字和 . _ : / -, 最长 64; 不像模型名的用默认的。"""
    v = (os.environ.get(name) or "").strip()
    if v and len(v) <= 64 and all(c.isalnum() or c in "._:/-" for c in v):
        return v
    return default


@dataclass(frozen=True)
class Settings:
    jobs_enabled: bool = False
    model: str = DEFAULT_MODEL
    route: str = "pipeline"                     # relay / pipeline
    relay_base_url: str = field(default="", repr=False)
    search_tool: str = SEARCH_TOOLS[0]
    job_usd: float = 6.0
    monthly_usd: float = 60.0
    searches_per_topic: int = 3
    poll_seconds: int = 30
    stale_minutes: int = 20
    max_attempts: int = 2
    call_timeout_seconds: float = 600.0


def load() -> Settings:
    base = (os.environ.get("CONTEXT_LLM_BASE_URL") or "").strip()
    has_key = bool((os.environ.get("CONTEXT_LLM_API_KEY") or "").strip())
    relay_ok = bool(base) and has_key
    route = (os.environ.get("KNOWLEDGE_DRAFT_ROUTE") or "").strip().lower()
    if route not in ("relay", "pipeline"):
        route = "relay" if relay_ok else "pipeline"
    if route == "relay" and not relay_ok:
        route = "pipeline"
    tool = (os.environ.get("KNOWLEDGE_DRAFT_SEARCH_TOOL") or "").strip()
    return Settings(
        jobs_enabled=(os.environ.get("KNOWLEDGE_DRAFT_JOBS") or "").strip() == "1",
        model=_model_name("KNOWLEDGE_DRAFT_MODEL", DEFAULT_MODEL),
        route=route,
        relay_base_url=base if route == "relay" else "",
        search_tool=tool if tool in SEARCH_TOOLS else SEARCH_TOOLS[0],
        job_usd=_env_float("KNOWLEDGE_DRAFT_JOB_USD", 6.0, minimum=0.1),
        monthly_usd=_env_float("KNOWLEDGE_DRAFT_MONTHLY_USD", 60.0, minimum=0.1),
        searches_per_topic=min(SEARCH_USES_CAP, _env_int("KNOWLEDGE_DRAFT_SEARCHES_PER_TOPIC", 3, minimum=1)),
        poll_seconds=_env_int("KNOWLEDGE_DRAFT_POLL_SECONDS", 30, minimum=1),
        stale_minutes=_env_int("KNOWLEDGE_DRAFT_STALE_MINUTES", 20, minimum=1),
        max_attempts=_env_int("KNOWLEDGE_DRAFT_MAX_ATTEMPTS", 2, minimum=1),
        call_timeout_seconds=_env_float("KNOWLEDGE_DRAFT_CALL_TIMEOUT_SECONDS", 600.0, minimum=10.0),
    )
