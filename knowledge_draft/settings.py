"""知识起草线程的开关与上限。全部读环境变量, 读一次就定(进程级), 测试里用 load() 重读。

  KNOWLEDGE_DRAFT_JOBS               1 = worker 起知识起草认领线程; 其余(含不设) = 不起。默认关。
  KNOWLEDGE_DRAFT_MODEL              起草用的模型, 默认 DEFAULT_MODEL: 写作台模型库(autowriter/config.py 的 CLAUDE_MODELS)
                                     里最强的 Opus 档。起草知识要的是对, 量不大(有单子和月度上限), 所以用一线的; 想省钱可以
                                     换模型库里的 Sonnet 档。要能用「模型自带的网页搜索」(Claude 格式 /v1/messages 的
                                     web_search 服务端工具); 中转端口背后的模型不支持时, 第一次查证就停下、单子记
                                     no_web_search(面板说「中转可能不支持模型自带的网页搜索」), 一分钱不多花。价先查下面的
                                     PRICE_PER_M(写作台模型库的 Claude 档), 再查背景卡的价目表; 都没有的按最贵的价算(预算
                                     照样管得住)。这一档总是会思考(思考也算在输出上限里), 所以两步的输出上限放得宽。
  KNOWLEDGE_DRAFT_ROUTE              relay = 走背景卡同一个中转端口(CONTEXT_LLM_BASE_URL + CONTEXT_LLM_API_KEY, 两个都配了
                                     才算); pipeline = 走主流水线的模型路由(pipeline.agents.get_client_for_model, claude-*
                                     落在当前激活的 Claude 中转)。不设: 配了中转就 relay, 否则 pipeline。
  KNOWLEDGE_DRAFT_SEARCH_TOOL        web_search 工具的版本, 默认 web_search_20250305(基础版, 认得的端口最多); 端口和模型
                                     支持时可换 web_search_20260318(动态过滤, Claude 4.6 及以后)。
  KNOWLEDGE_DRAFT_JOB_USD            一单最多花多少美元(含它的全部认领、重试和搜索费), 默认 10(默认模型按中转价, 20 条
                                     一单够做完; 每次请求之前先按最坏估计预留, 实际花的一般是一半上下)。到了就停, 已经起草
                                     进去的留着, 单子记 budget。
  KNOWLEDGE_DRAFT_MONTHLY_USD        一个月(北京时间自然月)全部单子最多花多少, 默认 60。到了以后排队的单子一律记
                                     monthly_cap(面板说「这个月的额度用完了」), 不留在排队里挡住那个包; 正在起草的那一单
                                     照常做完(它自己的单子预算管着)。
  KNOWLEDGE_DRAFT_SEARCHES_PER_TOPIC 每个题最多搜几次, 默认 3(一次请求的 max_uses = 题数 × 它, 封顶 SEARCH_USES_CAP)。
  KNOWLEDGE_DRAFT_POLL_SECONDS       轮询间隔, 默认 30。
  KNOWLEDGE_DRAFT_STALE_MINUTES      running 行心跳停多久算僵尸, 默认 20。
  KNOWLEDGE_DRAFT_MAX_ATTEMPTS       每单最多认领几次, 默认 2(停机打断的那次退还, 不算)。
  KNOWLEDGE_DRAFT_CALL_TIMEOUT_SECONDS 单次模型请求超时, 默认 600(墙钟硬上限再加 60)。带搜索的请求一次要一两分钟。

花多少按实价算: token 用本文件的 cost_usd(先查 PRICE_PER_M, 再查背景卡同一张价目表), 搜索每次 WEB_SEARCH_USD。
钥匙(CONTEXT_LLM_API_KEY)不放 Settings、不进日志, runner 起客户端时直接从环境变量读。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

DEFAULT_MODEL = "claude-opus-5-5"
# 写作台模型库里的 Claude 档(美元 / 百万 token: 输入, 输出), 和 autowriter/config.py 的 MODEL_PRICING 同一个算法:
# 官方价 × 中转站倍率 1.8(写作台那边还没拿新站账单核过, 先沿用; 核过以后两边一起改)。偏保守。
RELAY_PRICE_MULTIPLIER = 1.8
_OFFICIAL_PER_M = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
}
PRICE_PER_M: dict[str, tuple[float, float]] = {
    m: (round(i * RELAY_PRICE_MULTIPLIER, 4), round(o * RELAY_PRICE_MULTIPLIER, 4)) for m, (i, o) in _OFFICIAL_PER_M.items()
}
SEARCH_TOOLS = ("web_search_20250305", "web_search_20260318")
WEB_SEARCH_USD = 0.01              # Claude 的网页搜索 $10 / 1000 次; 中转按它自己的价, 这里偏保守按官方价记
SEARCH_USES_CAP = 10               # 一次请求最多搜几次
BATCH_TOPICS = 4                   # 一次查证请求带几个题
# 输出上限(含思考): 默认模型总是会思考, 带搜索时搜索之间也会想几句, 放宽一些免得 JSON 写到一半被截断。
TOPICS_MAX_TOKENS = 16000
RESEARCH_MAX_TOKENS = 32000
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


def cost_usd(model: str, input_tokens: float, output_tokens: float) -> float:
    """这一档的价先查 PRICE_PER_M(写作台模型库的 Claude 档), 没有再查背景卡的价目表(那边没有的按最贵的算)。"""
    if model in PRICE_PER_M:
        p_in, p_out = PRICE_PER_M[model]
        return (float(input_tokens) * p_in + float(output_tokens) * p_out) / 1_000_000
    from context_card.settings import cost_usd as card_cost
    return card_cost(model, input_tokens, output_tokens)


def is_priced(model: str) -> bool:
    if model in PRICE_PER_M:
        return True
    from context_card.settings import is_priced as card_priced
    return card_priced(model)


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
    job_usd: float = 10.0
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
        job_usd=_env_float("KNOWLEDGE_DRAFT_JOB_USD", 10.0, minimum=0.1),
        monthly_usd=_env_float("KNOWLEDGE_DRAFT_MONTHLY_USD", 60.0, minimum=0.1),
        searches_per_topic=min(SEARCH_USES_CAP, _env_int("KNOWLEDGE_DRAFT_SEARCHES_PER_TOPIC", 3, minimum=1)),
        poll_seconds=_env_int("KNOWLEDGE_DRAFT_POLL_SECONDS", 30, minimum=1),
        stale_minutes=_env_int("KNOWLEDGE_DRAFT_STALE_MINUTES", 20, minimum=1),
        max_attempts=_env_int("KNOWLEDGE_DRAFT_MAX_ATTEMPTS", 2, minimum=1),
        call_timeout_seconds=_env_float("KNOWLEDGE_DRAFT_CALL_TIMEOUT_SECONDS", 600.0, minimum=10.0),
    )
