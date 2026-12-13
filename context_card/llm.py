"""背景卡各岗位的模型调用口。

为什么不直接用 kimi_client._call_kimi_raw: 那是辅助层的同步路径, 请求超时钉在
KIMI_ASSIST_TIMEOUT_SECONDS(120s, 给页面上等着的人用), 也没法传 thinking 参数。
背景卡是后台任务, 中书一次要吐几千 token, 而且要按岗位管 thinking(太子、门下的 DeepSeek 开, 其余显式关)。
所以这里只把同一套积木重新拼一遍:
  · 路由     pipeline.agents.get_client_for_model(同一份 vendor 路由, 不复制 base_url)
  · 瞬时错误 pipeline.llm_retry._is_transient 的指纹(欠费不算瞬时); 但**不用** call_with_retry:
             它重试时把报错正文前 200 字打进日志, 而且重试的那几次不进账本。这里一次 complete() 只发一次
             请求, 重试由 stages 来做 —— 每一次都单独记账(超时按最坏情况扣预算), 日志只有类别。
             anthropic SDK 自己默认还会悄悄重试 2 次(超时、连接错误、408/409/429、5xx 都算), 那几次既不进账本,
             墙钟上限到了以后还会在后台线程里接着发 —— 所以客户端一律 with_options(max_retries=0)。
  · 墙钟上限 与 kimi_client 相同的硬上限, 但请求跑在自己起的 daemon 线程里(不用 ThreadPoolExecutor, 停机不 join 它)
  · JSON     由 stages 用 kimi_client._extract_json 解析, 从不修补截断

异常只抛 LLMError, 它的 message 只有类别码 —— 厂商的报错正文可能回显请求内容,
不进日志、不进 run jsonb。
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Protocol

from context_card.settings import THINKING_STAGES
from pipeline.logger_utils import mask_secrets

logger = logging.getLogger("context_card.llm")

# 内容安全拒绝的指纹(Moonshot: type=content_filter / "considered high risk";
# DeepSeek: "Content Exists Risk")。命中就换另一家一次, 不重试同一家。
_CONTENT_FILTER_MARKERS = (
    "content_filter", "content filter", "high risk", "exists risk",
    "sensitive", "content policy", "inappropriate", "敏感", "违规", "风控",
)
# 与 pipeline/llm_retry.py 的欠费指纹一致: 披着 429 的皮, 充值前永远失败。
_BALANCE_MARKERS = (
    "insufficient balance", "please recharge", "account is suspended",
    "insufficient_user_quota", "余额不足", "欠费",
)

# 不思考的岗位上显式发 thinking={"type":"disabled"} 的厂家。两家的 anthropic-compat 端点都认这个字段。
# DeepSeek V4 Flash / Pro 默认开着思考, 思考的 token 算在 max_tokens 里: 12-13 HATHERINE 两版都是太子(当时上限
# 6000)被思考吃满、正文 JSON 写一半截断没整理成的。owner 定太子、门下照样思考, 上限放大(settings.THINKING_STAGES、
# stage_max_tokens); 中书、修订不思考, 它们内容过滤换到 DeepSeek 时也得显式关, 不然 6000 的上限一样会被吃满。
# pipeline/agents/__init__.py 里「DeepSeek 端点不理 thinking」那段注释说的是主流水线, 这里不照它。
_THINKING_OFF_VENDORS = ("kimi", "deepseek")
# 开思考的岗位上, 这几家不发 thinking 字段(= 它默认的思考)。Kimi 在哪个岗位都不思考。
_THINKING_ON_VENDORS = ("deepseek",)
# 某一家的端点若不认这个字段, 第一次 400 之后整个进程对**那一家**都不再发(按家分开记, 一家不认不连累另一家)。
_THINKING_REJECTED: dict[str, threading.Event] = {v: threading.Event() for v in _THINKING_OFF_VENDORS}
# 墙钟上限 = 单次请求超时 + 这么多秒。
_DEADLINE_SLACK_SECONDS = 60.0

FAILURE_CLASSES = (
    "content_filter", "balance", "auth", "not_configured", "timeout", "bad_request", "vendor_error",
)


class LLMError(RuntimeError):
    """模型调用失败。str() 只有类别码。transient=True: 同一家过一会儿再试可能就好(超时 / 5xx / 限流)。"""

    def __init__(self, cls: str, *, status: int | None = None, exc_type: str = "",
                 transient: bool | None = None):
        super().__init__(cls)
        self.cls = cls if cls in FAILURE_CLASSES else "vendor_error"
        self.status = status
        self.exc_type = exc_type
        self.transient = (self.cls == "timeout") if transient is None else bool(transient)


class LLMClient(Protocol):
    def complete(self, *, stage: str, model: str, system: str, user: str,
                 max_tokens: int) -> dict[str, Any]:
        """返回 {"text", "input_tokens", "output_tokens", "stop_reason", "thought"}; 失败抛 LLMError。
        stop_reason == "max_tokens": 写到输出上限被截断了。thought: 回应里有思考块(太子、门下本该有; 别的岗位
        有 = 发了 disabled 端点没理)。思考块的内容从不拿出来, 只看有没有。"""


_TRANSIENT_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504, 529})


def classify(exc: BaseException) -> LLMError:
    """把任意异常归成一个类别。只看状态码、异常类型和报错里的固定指纹; 报错正文只拿来比对, 不往外传。"""
    from pipeline.llm_retry import _is_transient

    if isinstance(exc, LLMError):
        return exc
    msg = mask_secrets(str(exc)).lower()
    status = getattr(exc, "status_code", None)
    name = type(exc).__name__
    if any(m in msg for m in _BALANCE_MARKERS) or status == 402:
        return LLMError("balance", status=status, exc_type=name)
    if any(m in msg for m in _CONTENT_FILTER_MARKERS):
        return LLMError("content_filter", status=status, exc_type=name)
    if status in (401, 403) or name in ("AuthenticationError", "PermissionDeniedError"):
        return LLMError("auth", status=status, exc_type=name)
    if isinstance(exc, TimeoutError) or "timeout" in name.lower() or "timed out" in msg:
        return LLMError("timeout", status=status, exc_type=name, transient=True)
    if status == 400:
        return LLMError("bad_request", status=status, exc_type=name)
    transient = status in _TRANSIENT_STATUS or "connection" in name.lower() or _is_transient(exc)
    return LLMError("vendor_error", status=status, exc_type=name, transient=transient)


def _thinking_rejected(exc: BaseException) -> bool:
    return getattr(exc, "status_code", None) == 400 and "thinking" in str(exc).lower()


class VendorLLM:
    """真实调用。按模型名走 Kimi / DeepSeek 的 anthropic-compat 端点。一次 complete() = 一次请求
    (只有「端点不认 thinking 参数」的 400 会不带这个参数再发一次, 400 不计费); 不在这里重试。
    think_stages 里的岗位落在 DeepSeek 上: 不发 thinking 字段, 让它思考。其余: kimi_thinking=disabled 时显式关
    (这个名字是历史原因, Kimi 和 DeepSeek 都关), omit 时不发。"""

    def __init__(self, *, timeout_seconds: float, kimi_thinking: str = "disabled",
                 think_stages: tuple[str, ...] = THINKING_STAGES):
        self.timeout = float(timeout_seconds)
        self.kimi_thinking = kimi_thinking
        self.think_stages = tuple(think_stages)

    def complete(self, *, stage: str, model: str, system: str, user: str,
                 max_tokens: int) -> dict[str, Any]:
        from pipeline.agents import _model_vendor, get_client_for_model

        try:
            client = get_client_for_model(model)
        except Exception as exc:  # noqa: BLE001 — 没配 key / 路由不通
            raise LLMError("not_configured", exc_type=type(exc).__name__) from None
        # SDK 默认 max_retries=2: 一次 complete() 会变成最多 3 个请求(都可能计费), 账本只记一次, 墙钟上限到了
        # 以后剩下的重试还在后台线程里发。关掉, 重试只由 stages 做、每次入账。
        with_options = getattr(client, "with_options", None)
        if callable(with_options):
            client = with_options(max_retries=0)

        vendor = _model_vendor(model)
        thinks = vendor in _THINKING_ON_VENDORS and stage in self.think_stages
        rejected = _THINKING_REJECTED.get(vendor)
        send_thinking = (not thinks and rejected is not None and self.kimi_thinking == "disabled"
                         and not rejected.is_set())

        def _request(with_thinking: bool):
            kwargs: dict[str, Any] = dict(
                model=model, max_tokens=int(max_tokens), system=system,
                messages=[{"role": "user", "content": user}], timeout=self.timeout,
            )
            if with_thinking:
                kwargs["thinking"] = {"type": "disabled"}
            return client.messages.create(**kwargs)

        def _with_deadline(with_thinking: bool):
            # 同 kimi_client._call_kimi_raw: httpx 分阶段超时挡不住上行慢滴, 再包一层墙钟。
            # 不用 ThreadPoolExecutor: 解释器退出时 concurrent.futures 会 join 它登记过的每个工作线程
            # (shutdown(wait=False) 和 daemon 都挡不住), 停机时卡在请求里的线程会把进程拖到被强杀。
            # 自己起 daemon 线程, 到点放手。慢滴时这个线程可能一直不结束, 但它是 daemon, 不挡进程退出。
            box: dict[str, Any] = {}
            done = threading.Event()

            def _run() -> None:
                try:
                    box["resp"] = _request(with_thinking)
                except BaseException as exc:  # noqa: BLE001 — 原样交回调用方, classify 看异常类型
                    box["exc"] = exc
                finally:
                    done.set()

            threading.Thread(target=_run, name="context-card-request", daemon=True).start()
            if not done.wait(self.timeout + _DEADLINE_SLACK_SECONDS):
                raise TimeoutError("context_card call wall-clock deadline (timed out)")
            if "exc" in box:
                raise box["exc"]
            return box["resp"]

        try:
            try:
                resp = _with_deadline(send_thinking)
            except Exception as exc:  # noqa: BLE001
                if send_thinking and rejected is not None and _thinking_rejected(exc):
                    rejected.set()
                    logger.warning("[context] %s 端点不认 thinking=disabled, 本进程对这一家改为不发该字段", vendor)
                    resp = _with_deadline(False)
                else:
                    raise
        except Exception as exc:  # noqa: BLE001
            raise classify(exc) from None

        blocks = getattr(resp, "content", None) or []
        parts = [getattr(b, "text", "") or "" for b in blocks if getattr(b, "type", None) == "text"]
        thought = any(getattr(b, "type", None) in ("thinking", "redacted_thinking") for b in blocks)
        usage = getattr(resp, "usage", None)
        return {
            "text": "".join(parts).strip(),
            "input_tokens": int(getattr(usage, "input_tokens", 0) or 0) if usage else 0,
            "output_tokens": int(getattr(usage, "output_tokens", 0) or 0) if usage else 0,
            "stop_reason": str(getattr(resp, "stop_reason", "") or ""),
            "thought": thought,
        }
