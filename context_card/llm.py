"""背景卡各岗位的模型调用口。

为什么不直接用 kimi_client._call_kimi_raw: 那是辅助层的同步路径, 请求超时钉在
KIMI_ASSIST_TIMEOUT_SECONDS(120s, 给页面上等着的人用), 也没法传 thinking 参数。
背景卡是后台任务, 中书一次要吐几千 token, 而且要显式关 thinking。所以这里只把
同一套积木重新拼一遍:
  · 路由     pipeline.agents.get_client_for_model(同一份 vendor 路由, 不复制 base_url)
  · 重试     pipeline.llm_retry.call_with_retry(只重试瞬时错误, 欠费不重试)
  · 墙钟上限 与 kimi_client 相同的 ThreadPoolExecutor 硬上限
  · JSON     由 stages 用 kimi_client._extract_json 解析, 从不修补截断

异常只抛 LLMError, 它的 message 只有类别码 —— 厂商的报错正文可能回显请求内容,
不进日志、不进 run jsonb。
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Protocol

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

# Kimi 端点若不认 thinking={"type":"disabled"}, 第一次 400 之后整个进程都不再发。
_THINKING_REJECTED = threading.Event()

FAILURE_CLASSES = (
    "content_filter", "balance", "auth", "not_configured", "timeout", "bad_request", "vendor_error",
)


class LLMError(RuntimeError):
    """模型调用失败。str() 只有类别码。"""

    def __init__(self, cls: str, *, status: int | None = None, exc_type: str = ""):
        super().__init__(cls)
        self.cls = cls if cls in FAILURE_CLASSES else "vendor_error"
        self.status = status
        self.exc_type = exc_type


class LLMClient(Protocol):
    def complete(self, *, stage: str, model: str, system: str, user: str,
                 max_tokens: int) -> dict[str, Any]:
        """返回 {"text", "input_tokens", "output_tokens", "stop_reason"}; 失败抛 LLMError。"""


def classify(exc: BaseException) -> LLMError:
    """把任意异常归成一个类别。只看状态码、异常类型和报错里的固定指纹。"""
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
        return LLMError("timeout", status=status, exc_type=name)
    if status == 400:
        return LLMError("bad_request", status=status, exc_type=name)
    return LLMError("vendor_error", status=status, exc_type=name)


def _thinking_rejected(exc: BaseException) -> bool:
    return getattr(exc, "status_code", None) == 400 and "thinking" in str(exc).lower()


class VendorLLM:
    """真实调用。按模型名走 Kimi / DeepSeek 的 anthropic-compat 端点。"""

    def __init__(self, *, timeout_seconds: float, kimi_thinking: str = "disabled"):
        self.timeout = float(timeout_seconds)
        self.kimi_thinking = kimi_thinking

    def complete(self, *, stage: str, model: str, system: str, user: str,
                 max_tokens: int) -> dict[str, Any]:
        from pipeline.agents import _model_vendor, get_client_for_model
        from pipeline.llm_retry import call_with_retry

        try:
            client = get_client_for_model(model)
        except Exception as exc:  # noqa: BLE001 — 没配 key / 路由不通
            raise LLMError("not_configured", exc_type=type(exc).__name__) from None

        send_thinking = (_model_vendor(model) == "kimi" and self.kimi_thinking == "disabled"
                         and not _THINKING_REJECTED.is_set())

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
            from concurrent.futures import ThreadPoolExecutor
            from concurrent.futures import TimeoutError as _FutTimeout

            deadline = self.timeout + 60.0
            pool = ThreadPoolExecutor(max_workers=1)
            try:
                fut = pool.submit(_request, with_thinking)
                try:
                    return fut.result(timeout=deadline)
                except _FutTimeout:
                    raise TimeoutError("context_card call wall-clock deadline (timed out)") from None
            finally:
                pool.shutdown(wait=False)

        def _call(with_thinking: bool):
            return call_with_retry(_with_deadline, with_thinking, max_attempts=3,
                                   initial_wait=2.0, max_wait=30.0,
                                   operation=f"context_card:{stage}")

        try:
            try:
                resp = _call(send_thinking)
            except Exception as exc:  # noqa: BLE001
                if send_thinking and _thinking_rejected(exc):
                    _THINKING_REJECTED.set()
                    logger.warning("[context] Kimi 端点不认 thinking=disabled, 本进程改为不发该字段")
                    resp = _call(False)
                else:
                    raise
        except Exception as exc:  # noqa: BLE001
            raise classify(exc) from None

        parts = [getattr(b, "text", "") or "" for b in (getattr(resp, "content", None) or [])
                 if getattr(b, "type", None) == "text"]
        usage = getattr(resp, "usage", None)
        return {
            "text": "".join(parts).strip(),
            "input_tokens": int(getattr(usage, "input_tokens", 0) or 0) if usage else 0,
            "output_tokens": int(getattr(usage, "output_tokens", 0) or 0) if usage else 0,
            "stop_reason": str(getattr(resp, "stop_reason", "") or ""),
        }
