"""背景卡任务的开关与上限。全部读环境变量, 读一次就定(进程级), 测试里用 load() 重读。

  CONTEXT_JOBS                 1 = worker 起背景卡认领线程; 其余(含不设) = 不起。默认关。
  CONTEXT_MONTHLY_JOB_CAP      每月(北京时间自然月)最多认领几次构建, 默认 40。
                               计的是认领次数(attempts 之和, 退还的那几次也算), 不是成功张数 —— 钱按调用花。
  CONTEXT_MAX_WEIGHTED_TOKENS  一次构建(一行 = 一版资料, 含它的全部认领: 重试、被停机打断后重来的都算)的
                               加权 token 上限, 默认 145000。
                               加权 = 这次请求按实价算的钱 ÷ 一个 Kimi 主力档输入 token 的钱($0.95/M)。
                               Kimi 的请求就是「输入 + 4.2 × 输出」; DeepSeek 的请求按它自己的价折算(见 PRICE_PER_M)。
                               145000 ≈ $0.138 ≈ ¥0.99(汇率 7.2), 守住 owner 批的单次 ≤ ¥1。
                               每一次请求都计入(重试的、超时按最坏情况估的、停机时还在路上的按最坏情况估的);
                               前几次认领花掉的记在行的 run 里, 下一次认领接着往上记。
  CONTEXT_POLL_SECONDS         认领线程的轮询间隔, 默认 30。
  CONTEXT_STALE_MINUTES        building 行心跳停多久算僵尸, 默认 20。
  CONTEXT_MAX_ATTEMPTS         每行最多认领几次, 默认 2。worker 停机打断的、认领被收回的那几次退还, 不算
                               (退还记在 run.refunded; 连退还在内最多 CONTEXT_MAX_ATTEMPTS + 2 次, 防死循环)。
  CONTEXT_DEBOUNCE_SECONDS     pending 行要静置多久才认领(多段粘贴合并), 默认 90。
  CONTEXT_CALL_TIMEOUT_SECONDS 单次模型请求超时, 默认 600(墙钟硬上限再加 60)。太子、门下开着思考,
                               思考长的时候一次请求要好几分钟。
  CONTEXT_KIMI_THINKING        disabled(默认)= 不思考的岗位显式发 thinking={"type":"disabled"}(Kimi 和
                               DeepSeek 都发; 名字是历史原因); omit = 哪儿都不发, 各家按自己的默认。
                               某一家的端点不认这个字段时, 只对那一家自动退回 omit。
                               开思考的岗位(THINKING_STAGES)上的 DeepSeek 两种取值都不发 —— 不发就是它默认的思考(high 档)。

模型按岗位钉死在这里(复用 pipeline.config 的档位常量, 不手写模型名):
  太子  廉价异厂家档(分拣, JSON, 开思考)          内容过滤时换主力 Kimi 档(换过去不思考)
  中书  主力 Kimi 档(不思考)                       内容过滤时换长上下文判断档(换过去也不思考)
  门下  长上下文判断档(异厂家审议, 开思考)        内容过滤时换主力 Kimi 档(换过去不思考)
  修订  主力 Kimi 档(不思考)                       内容过滤时换长上下文判断档(换过去也不思考)
12-13 owner 定: 太子、门下这两步 DeepSeek 开思考、输出上限放大, 用量按各家实价算。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from pipeline.config import CHEAP_MODEL, LONGCTX_JUDGE_MODEL, PRIMARY_MODEL

# 开思考的岗位: 这两步落在 DeepSeek 上时不发 thinking 字段(= 它默认的思考)。别的岗位、以及这两步内容过滤
# 换到 Kimi 的时候, 都不思考。思考的 token 算在输出上限里, 所以这两步的上限放大了(见 stage_max_tokens)。
THINKING_STAGES = ("taizi", "menxia")

# 实价, 美元 / 百万 token: (输入(没命中缓存), 输出)。12-13 按两家官网价目表核过。
# DeepSeek 分高峰 / 低谷(低谷价是一半; 工作日 UTC 01–04 点、06–10 点是高峰), 这里一律按高峰价算, 偏保守。
# deepseek-v4-flash 这个名字 DeepSeek 现在交给 V4.1 Flash 接, 按 Flash 价计。
# 主流水线的价目表(pipeline/config.py)里 DeepSeek 两档还是 8 月的旧价, 背景卡不用那一份。
PRICE_PER_M: dict[str, tuple[float, float]] = {
    "kimi-k2.6": (0.95, 4.00),
    "deepseek-v4-flash": (0.30, 1.20),
    "deepseek-v4-pro": (1.32, 3.96),
}
# 表里没有的模型按表里最贵的输入价、最贵的输出价算(宁可多算, 不按 0 算)。
_UNKNOWN_PRICE = (max(p[0] for p in PRICE_PER_M.values()), max(p[1] for p in PRICE_PER_M.values()))
# 加权 token 的单位: 一个 Kimi 主力档输入 token 的钱(美元 / 百万 token)。
WEIGHT_UNIT_PER_M = 0.95


def price_per_m(model: str) -> tuple[float, float]:
    return PRICE_PER_M.get(str(model), _UNKNOWN_PRICE)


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
    monthly_job_cap: int = 40
    max_weighted_tokens: int = 145_000
    poll_seconds: int = 30
    stale_minutes: int = 20
    max_attempts: int = 2
    debounce_seconds: int = 90
    call_timeout_seconds: float = 600.0
    kimi_thinking: str = "disabled"
    # 岗位 → (主模型, 内容过滤时换的另一家)
    stage_models: dict = field(default_factory=lambda: {
        "taizi": (CHEAP_MODEL, PRIMARY_MODEL),
        "zhongshu": (PRIMARY_MODEL, LONGCTX_JUDGE_MODEL),
        "menxia": (LONGCTX_JUDGE_MODEL, PRIMARY_MODEL),
        "revise": (PRIMARY_MODEL, LONGCTX_JUDGE_MODEL),
    })
    # 岗位 → 输出 token 上限。太子、门下开思考, 思考的 token 也算在里面: 正文 JSON 太子最多约 6000、门下约 3000,
    # 其余留给思考。中书、修订不思考, 这就是正文上限。写到上限截断了记 truncated。
    stage_max_tokens: dict = field(default_factory=lambda: {
        "taizi": 20000,
        "zhongshu": 6000,
        "menxia": 16000,
        "revise": 6000,
    })


def load() -> Settings:
    thinking = (os.environ.get("CONTEXT_KIMI_THINKING") or "disabled").strip().lower()
    if thinking not in ("disabled", "omit"):
        thinking = "disabled"
    return Settings(
        jobs_enabled=(os.environ.get("CONTEXT_JOBS") or "").strip() == "1",
        monthly_job_cap=_env_int("CONTEXT_MONTHLY_JOB_CAP", 40),
        max_weighted_tokens=_env_int("CONTEXT_MAX_WEIGHTED_TOKENS", 145_000, minimum=1),
        poll_seconds=_env_int("CONTEXT_POLL_SECONDS", 30, minimum=1),
        stale_minutes=_env_int("CONTEXT_STALE_MINUTES", 20, minimum=1),
        max_attempts=_env_int("CONTEXT_MAX_ATTEMPTS", 2, minimum=1),
        debounce_seconds=_env_int("CONTEXT_DEBOUNCE_SECONDS", 90),
        call_timeout_seconds=_env_float("CONTEXT_CALL_TIMEOUT_SECONDS", 600.0, minimum=10.0),
        kimi_thinking=thinking,
    )
