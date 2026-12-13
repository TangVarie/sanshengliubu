"""背景卡任务的开关与上限。全部读环境变量, 读一次就定(进程级), 测试里用 load() 重读。

  CONTEXT_JOBS                 1 = worker 起背景卡认领线程; 其余(含不设) = 不起。默认关。
  CONTEXT_MONTHLY_JOB_CAP      每月(北京时间自然月)最多认领几次构建, 默认 100。
                               计的是认领次数(attempts 之和, 退还的那几次也算), 不是成功张数 —— 钱按调用花。
                               只防失控(比如某处出错反复认领); 正常用碰不到。
  CONTEXT_MAX_WEIGHTED_TOKENS  一次构建(一行 = 一版资料, 含它的全部认领: 重试、被停机打断后重来的都算)的
                               加权 token 上限, 默认 730000。
                               加权 = 这次请求按实价算的钱 ÷ 一个 Kimi 主力档输入 token 的钱($0.95/M)。
                               Kimi 的请求就是「输入 + 4.2 × 输出」; 别家按它自己的价折算(见 price_per_m)。
                               730000 ≈ $0.69 ≈ ¥5(汇率 7.2)。owner 12-13: 限制别设太紧(不会乱传, 稍微超一点
                               就要回来改不值; 模型以后也可能换) —— 按现在的模型, 一版资料最多也就一两块钱, 留足余量。
                               每一次请求都计入(重试的、超时按最坏情况估的、停机时还在路上的按最坏情况估的);
                               前几次认领花掉的记在行的 run 里, 下一次认领接着往上记。
  CONTEXT_POLL_SECONDS         认领线程的轮询间隔, 默认 30。
  CONTEXT_STALE_MINUTES        building 行心跳停多久算僵尸, 默认 20。
  CONTEXT_MAX_ATTEMPTS         每行最多认领几次, 默认 2。worker 停机打断的、认领被收回的那几次退还, 不算
                               (退还记在 run.refunded; 连退还在内最多 CONTEXT_MAX_ATTEMPTS + 2 次, 防死循环)。
  CONTEXT_DEBOUNCE_SECONDS     pending 行要静置多久才认领(多段粘贴合并), 默认 90。
  CONTEXT_CALL_TIMEOUT_SECONDS 单次模型请求超时, 默认 900(墙钟硬上限再加 60)。太子、门下开着思考,
                               思考长的时候一次请求要好几分钟。
  CONTEXT_KIMI_THINKING        disabled(默认)= 不思考的岗位(中书、修订)显式发 thinking={"type":"disabled"}
                               (Kimi 和 DeepSeek 都发; 名字是历史原因); omit = 哪儿都不发, 各家按自己的默认。
                               某一家的端点不认这个字段时, 只对那一家自动退回 omit。
                               开思考的岗位(THINKING_STAGES: 太子、门下)不管落在哪家, 两种取值都不发 ——
                               Kimi、DeepSeek 不发就是默认的思考。

模型按岗位钉死在这里(复用 pipeline.config 的档位常量, 不手写模型名)。思考按岗位, 不按厂家:
  太子  廉价异厂家档(分拣, JSON, 开思考)          内容过滤时换主力 Kimi 档(换过去也思考)
  中书  主力 Kimi 档(不思考)                       内容过滤时换长上下文判断档(换过去也不思考)
  门下  长上下文判断档(异厂家审议, 开思考)        内容过滤时换主力 Kimi 档(换过去也思考)
  修订  主力 Kimi 档(不思考)                       内容过滤时换长上下文判断档(换过去也不思考)
12-13 owner 定: 太子、门下这两步开思考、输出上限放大, 用量按各家实价算; 限制别设太紧, 模型以后可能换。
换模型: 改 stage_models; 新模型的价在 PRICE_PER_M 或主流水线的价目表里有就行(都没有按最贵的算, 测试会拦)。
换成不发字段就不思考的厂家(比如要显式开 thinking 的), llm.py 里要补一句。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from pipeline.config import CHEAP_MODEL, LONGCTX_JUDGE_MODEL, PRIMARY_MODEL

# 开思考的岗位: 不管落在哪家(含内容过滤换家), 都不发 thinking 字段(= Kimi、DeepSeek 默认的思考)。
# 别的岗位显式关。思考的 token 算在输出上限里, 所以这两步的上限放得很宽(见 stage_max_tokens)。
THINKING_STAGES = ("taizi", "menxia")

# 实价, 美元 / 百万 token: (输入(没命中缓存), 输出)。12-13 按两家官网价目表核过。
# DeepSeek 分高峰 / 低谷(低谷价是一半; 工作日 UTC 01–04 点、06–10 点是高峰), 这里一律按高峰价算, 偏保守。
# deepseek-v4-flash 这个名字 DeepSeek 现在交给 V4.1 Flash 接, 按 Flash 价计。
# 主流水线的价目表(pipeline/config.py)里 DeepSeek 两档还是 8 月的旧价, 所以这三个先查这里。
PRICE_PER_M: dict[str, tuple[float, float]] = {
    "kimi-k2.6": (0.95, 4.00),
    "deepseek-v4-flash": (0.30, 1.20),
    "deepseek-v4-pro": (1.32, 3.96),
}
# 加权 token 的单位: 一个 Kimi 主力档输入 token 的钱(美元 / 百万 token)。
WEIGHT_UNIT_PER_M = 0.95


def _pipeline_prices() -> tuple[dict, dict]:
    try:
        from pipeline.config import COST_PER_1M_INPUT, COST_PER_1M_OUTPUT
        return dict(COST_PER_1M_INPUT), dict(COST_PER_1M_OUTPUT)
    except Exception:  # noqa: BLE001 — 读不到就只用上面这张
        return {}, {}


def price_per_m(model: str) -> tuple[float, float]:
    """这张表 → 主流水线的价目表(以后换成 kimi-k3 这类那边有价的模型, 不用改这里)→ 都没有就按两张表里
    最贵的输入价、最贵的输出价算(宁可多算, 不按 0 算; 预算上限照样管得住)。"""
    m = str(model)
    if m in PRICE_PER_M:
        return PRICE_PER_M[m]
    p_in, p_out = _pipeline_prices()
    if p_in.get(m, 0) > 0 and p_out.get(m, 0) > 0:
        return float(p_in[m]), float(p_out[m])
    ins = [p[0] for p in PRICE_PER_M.values()] + [float(v) for v in p_in.values()]
    outs = [p[1] for p in PRICE_PER_M.values()] + [float(v) for v in p_out.values()]
    return max(ins), max(outs)


def cost_usd(model: str, input_tokens: float, output_tokens: float) -> float:
    p_in, p_out = price_per_m(model)
    return (float(input_tokens) * p_in + float(output_tokens) * p_out) / 1_000_000


def token_weights(model: str) -> tuple[float, float]:
    """(每个输入 token 折几个加权 token, 每个输出 token 折几个)。Kimi 主力档是 (1, 4.2)。"""
    p_in, p_out = price_per_m(model)
    return p_in / WEIGHT_UNIT_PER_M, p_out / WEIGHT_UNIT_PER_M


def weighted_tokens(model: str, input_tokens: float, output_tokens: float) -> int:
    w_in, w_out = token_weights(model)
    return int(round(float(input_tokens) * w_in + float(output_tokens) * w_out))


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


@dataclass(frozen=True)
class Settings:
    jobs_enabled: bool = False
    monthly_job_cap: int = 100
    max_weighted_tokens: int = 730_000
    poll_seconds: int = 30
    stale_minutes: int = 20
    max_attempts: int = 2
    debounce_seconds: int = 90
    call_timeout_seconds: float = 900.0
    kimi_thinking: str = "disabled"
    # 岗位 → (主模型, 内容过滤时换的另一家)
    stage_models: dict = field(default_factory=lambda: {
        "taizi": (CHEAP_MODEL, PRIMARY_MODEL),
        "zhongshu": (PRIMARY_MODEL, LONGCTX_JUDGE_MODEL),
        "menxia": (LONGCTX_JUDGE_MODEL, PRIMARY_MODEL),
        "revise": (PRIMARY_MODEL, LONGCTX_JUDGE_MODEL),
    })
    # 岗位 → 输出 token 上限(只是天花板, 用多少算多少)。太子、门下开思考, 思考的 token 也算在里面: 正文 JSON
    # 太子最多约 6000、门下约 3000, 其余留给思考。中书、修订不思考, 正文最多约 8000 字(卡的上限), 留一倍余量。
    # 写到上限截断了记 truncated。owner 12-13: 别设太紧。
    stage_max_tokens: dict = field(default_factory=lambda: {
        "taizi": 32000,
        "zhongshu": 12000,
        "menxia": 32000,
        "revise": 12000,
    })


def load() -> Settings:
    thinking = (os.environ.get("CONTEXT_KIMI_THINKING") or "disabled").strip().lower()
    if thinking not in ("disabled", "omit"):
        thinking = "disabled"
    return Settings(
        jobs_enabled=(os.environ.get("CONTEXT_JOBS") or "").strip() == "1",
        monthly_job_cap=_env_int("CONTEXT_MONTHLY_JOB_CAP", 100),
        max_weighted_tokens=_env_int("CONTEXT_MAX_WEIGHTED_TOKENS", 730_000, minimum=1),
        poll_seconds=_env_int("CONTEXT_POLL_SECONDS", 30, minimum=1),
        stale_minutes=_env_int("CONTEXT_STALE_MINUTES", 20, minimum=1),
        max_attempts=_env_int("CONTEXT_MAX_ATTEMPTS", 2, minimum=1),
        debounce_seconds=_env_int("CONTEXT_DEBOUNCE_SECONDS", 90),
        call_timeout_seconds=_env_float("CONTEXT_CALL_TIMEOUT_SECONDS", 900.0, minimum=10.0),
        kimi_thinking=thinking,
    )
