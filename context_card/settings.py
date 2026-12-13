"""背景卡任务的开关与上限。全部读环境变量, 读一次就定(进程级), 测试里用 load() 重读。

  CONTEXT_JOBS                 1 = worker 起背景卡认领线程; 其余(含不设) = 不起。默认关。
  CONTEXT_MONTHLY_JOB_CAP      每月(北京时间自然月)最多认领几次构建, 默认 40。
                               计的是认领次数(attempts 之和, 退还的那几次也算), 不是成功张数 —— 钱按调用花。
  CONTEXT_MAX_WEIGHTED_TOKENS  一次构建(一行 = 一版资料, 含它的全部认领: 重试、被停机打断后重来的都算)的
                               加权 token 上限, 默认 145000。
                               加权 = 输入 + 4.2 × 输出(主力 Kimi 档的输出/输入单价比)。按价目表
                               (Kimi 档 $0.95/M 输入, 汇率 7.2)145000 ≈ ¥0.99, 守住 owner 批的单次 ≤ ¥1;
                               DeepSeek 岗位更便宜。每一次请求都计入(重试的、超时按最坏情况估的、停机时还在路上的
                               按最坏情况估的); 前几次认领花掉的记在行的 run 里, 下一次认领接着往上记。
  CONTEXT_POLL_SECONDS         认领线程的轮询间隔, 默认 30。
  CONTEXT_STALE_MINUTES        building 行心跳停多久算僵尸, 默认 20。
  CONTEXT_MAX_ATTEMPTS         每行最多认领几次, 默认 2。worker 停机打断的、认领被收回的那几次退还, 不算
                               (退还记在 run.refunded; 连退还在内最多 CONTEXT_MAX_ATTEMPTS + 2 次, 防死循环)。
  CONTEXT_DEBOUNCE_SECONDS     pending 行要静置多久才认领(多段粘贴合并), 默认 90。
  CONTEXT_CALL_TIMEOUT_SECONDS 单次模型请求超时, 默认 420(墙钟硬上限再加 60)。
  CONTEXT_KIMI_THINKING        disabled(默认)= 对 Kimi 和 DeepSeek 都显式发 thinking={"type":"disabled"}
                               (名字是历史原因; 12-13 起 DeepSeek 也发: V4 默认开着思考, 会吃掉输出上限);
                               omit = 两家都不发。某一家的端点不认时, 只对那一家自动退回 omit。

模型按岗位钉死在这里(复用 pipeline.config 的档位常量, 不手写模型名):
  太子  廉价异厂家档(分拣, JSON, 关 thinking)      内容过滤时换主力 Kimi 档
  中书  主力 Kimi 档(关 thinking)      内容过滤时换长上下文判断档
  门下  长上下文判断档(异厂家审议, 关 thinking)    内容过滤时换主力 Kimi 档
  修订  主力 Kimi 档(关 thinking)      内容过滤时换长上下文判断档
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from pipeline.config import CHEAP_MODEL, LONGCTX_JUDGE_MODEL, PRIMARY_MODEL

# 加权 token 的输出系数: 主力 Kimi 档输出单价 / 输入单价(4.00 / 0.95 ≈ 4.2)。
OUTPUT_WEIGHT = 4.2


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
    call_timeout_seconds: float = 420.0
    kimi_thinking: str = "disabled"
    # 岗位 → (主模型, 内容过滤时换的另一家)
    stage_models: dict = field(default_factory=lambda: {
        "taizi": (CHEAP_MODEL, PRIMARY_MODEL),
        "zhongshu": (PRIMARY_MODEL, LONGCTX_JUDGE_MODEL),
        "menxia": (LONGCTX_JUDGE_MODEL, PRIMARY_MODEL),
        "revise": (PRIMARY_MODEL, LONGCTX_JUDGE_MODEL),
    })
    # 岗位 → 输出 token 上限(四个岗位都关 thinking, 这些就是正文上限; 写到上限截断了记 truncated)
    stage_max_tokens: dict = field(default_factory=lambda: {
        "taizi": 6000,
        "zhongshu": 6000,
        "menxia": 3000,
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
        call_timeout_seconds=_env_float("CONTEXT_CALL_TIMEOUT_SECONDS", 420.0, minimum=10.0),
        kimi_thinking=thinking,
    )
