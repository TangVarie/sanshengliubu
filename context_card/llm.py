"""背景卡各岗位的模型调用口。

为什么不直接用 kimi_client._call_kimi_raw: 那是辅助层的同步路径, 请求超时钉在
KIMI_ASSIST_TIMEOUT_SECONDS(120s, 给页面上等着的人用), 也没法传 thinking 参数。
背景卡是后台任务, 中书一次要吐几千 token, 而且要按岗位管 thinking(太子、门下开, 中书、修订显式关)。
所以这里只把同一套积木重新拼一遍:
  · 路由     配了中转(CONTEXT_LLM_BASE_URL + CONTEXT_LLM_API_KEY, 12-14 owner 定全部走中转)就只走中转端口
             (Claude 格式 /v1/messages, 同一个 anthropic SDK, 换 base_url 和钥匙); 没配才走
             pipeline.agents.get_client_for_model(同一份 vendor 路由, 不复制 base_url)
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
# 后四个是补的: Moonshot 停号的报错是「Your account <账号> is suspended ...」(中间夹着账号, 「account is suspended」
# 对不上)、类型 exceeded_current_quota_error; OpenAI 兼容端点是 insufficient_quota。没认出来就会被当成限流,
# 白重试三次。认成 balance 以后 stages 直接换另一家。
_BALANCE_MARKERS = (
    "insufficient balance", "please recharge", "account is suspended",
    "insufficient_user_quota", "余额不足", "欠费",
    "is suspended", "exceeded_current_quota", "insufficient_quota", "exceeded your current quota",
    # 中转站(new-api)的额度用完: 用户额度 / 令牌额度不足、令牌额度用尽。
    "额度不足", "额度已用尽", "quota is not enough", "quota exhausted", "pre_consume_token_quota_failed",
)

# 不思考的岗位上显式发 thinking={"type":"disabled"} 的厂家。两家的 anthropic-compat 端点都认这个字段。
# Kimi K2.6、DeepSeek V4 Flash / Pro 默认都开着思考, 思考的 token 算在 max_tokens 里: 12-13 HATHERINE 两版都是
# 太子(当时上限 6000)被思考吃满、正文 JSON 写一半截断没整理成的。owner 定太子、门下照样思考, 上限放宽
# (settings.THINKING_STAGES、stage_max_tokens), 而且按岗位不按厂家(模型以后可能换); 中书、修订不思考, 落在哪家
# 都显式关。pipeline/agents/__init__.py 里「DeepSeek 端点不理 thinking」那段注释说的是主流水线, 这里不照它。
_THINKING_OFF_VENDORS = ("kimi", "deepseek")
# 某一家的端点若不认这个字段, 第一次 400 之后整个进程对**那一家**都不再发(按家分开记, 一家不认不连累另一家)。
_THINKING_REJECTED: dict[str, threading.Event] = {v: threading.Event() for v in _THINKING_OFF_VENDORS}
# 走中转时按**模型**记: 哪个模型不认 thinking 字段, 本进程对那个模型不再发(中转背后是不同的上游)。
_RELAY_THINKING_REJECTED: dict[str, threading.Event] = {}
_RELAY_LOCK = threading.Lock()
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
        stop_reason == "max_tokens": 写到输出上限被截断了。thought: 回应里有思考块(太子、门下本该有; 中书、修订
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


def relay_root(base_url: str) -> str:
    """中转端口的根地址。anthropic SDK 自己会接 /v1/messages, 所以变量里写不写结尾的 /v1 都行。"""
    u = str(base_url or "").strip().rstrip("/")
    return u[:-3] if u.endswith("/v1") else u


def _relay_rejected(model: str) -> threading.Event:
    with _RELAY_LOCK:
        return _RELAY_THINKING_REJECTED.setdefault(str(model), threading.Event())


def _thinking_rejected(exc: BaseException) -> bool:
    return getattr(exc, "status_code", None) == 400 and "thinking" in str(exc).lower()


class VendorLLM:
    """真实调用。给了中转(relay_base_url + relay_api_key)就只走中转端口; 否则按模型名走 Kimi / DeepSeek 的
    anthropic-compat 端点。一次 complete() = 一次请求
    (只有「端点不认 thinking 参数」的 400 会不带这个参数再发一次, 400 不计费); 不在这里重试。
    think_stages 里的岗位, 不管落在哪家: 不发 thinking 字段, 让它思考(Kimi、DeepSeek 默认都思考)。其余岗位:
    kimi_thinking=disabled 时显式关(这个名字是历史原因, Kimi 和 DeepSeek 都关), omit 时不发。"""

    def __init__(self, *, timeout_seconds: float, kimi_thinking: str = "disabled",
                 think_stages: tuple[str, ...] = THINKING_STAGES,
                 relay_base_url: str = "", relay_api_key: str = ""):
        self.timeout = float(timeout_seconds)
        self.kimi_thinking = kimi_thinking
        self.think_stages = tuple(think_stages)
        key = str(relay_api_key or "").strip()
        root = relay_root(relay_base_url)
        # 两个都给了才走中转; 钥匙只留在客户端里, 不放在会被打印的属性上。
        self._relay = (root, key) if (root and key) else None
        self._relay_client: Any = None
        self._relay_lock = threading.Lock()

    @property
    def relay(self) -> bool:
        return self._relay is not None

    def __repr__(self) -> str:
        return f"VendorLLM(route={'relay' if self.relay else 'vendors'}, timeout={self.timeout})"

    def _client(self, model: str) -> Any:
        if self._relay is None:
            from pipeline.agents import get_client_for_model
            return get_client_for_model(model)
        with self._relay_lock:
            if self._relay_client is None:
                import anthropic
                root, key = self._relay
                self._relay_client = anthropic.Anthropic(api_key=key, base_url=root, max_retries=0,
                                                         timeout=self.timeout)
            return self._relay_client

    def complete(self, *, stage: str, model: str, system: str, user: str,
                 max_tokens: int) -> dict[str, Any]:
        try:
            client = self._client(model)
        except Exception as exc:  # noqa: BLE001 — 没配 key / 路由不通
            raise LLMError("not_configured", exc_type=type(exc).__name__) from None
        # SDK 默认 max_retries=2: 一次 complete() 会变成最多 3 个请求(都可能计费), 账本只记一次, 墙钟上限到了
        # 以后剩下的重试还在后台线程里发。关掉, 重试只由 stages 做、每次入账。
        with_options = getattr(client, "with_options", None)
        if callable(with_options):
            client = with_options(max_retries=0)

        if self._relay is not None:
            # 走中转: 不思考的岗位照样显式关(写作档认这个字段); 某个模型不认就只对那个模型不再发。
            vendor = f"relay:{model}"
            rejected = _relay_rejected(model)
        else:
            from pipeline.agents import _model_vendor
            vendor = _model_vendor(model)
            rejected = _THINKING_REJECTED.get(vendor)
        thinks = stage in self.think_stages
        send_thinking = (not thinks and rejected is not None and self.kimi_thinking == "disabled"
                         and not rejected.is_set())

        def _request(with_thinking: bool):
            kwargs: dict[str, Any] = dict(
                model=model, max_tokens=int(max_tokens), system=system,
                messages=[{"role": "user", "content": user}], timeout=self.timeout,
            )
            if with_thinking:
                kwargs["thinking"] = {"type": "disabled"}
            if self._relay is not None:
                # 走中转用流式: 12-14 实测, 一直不出字的长请求(非流式)到 300 秒整就被断开; 太子、门下开着思考,
                # 一份大资料可能要好几分钟。边写边传就不算闲着。拿回来的还是同一个 Message(内容块、用量、stop_reason),
                # 墙钟上限照旧由外面这层管。
                with client.messages.stream(**kwargs) as stream:
                    return stream.get_final_message()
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
            "input_tokens": _input_tokens(usage),
            "output_tokens": int(getattr(usage, "output_tokens", 0) or 0) if usage else 0,
            "stop_reason": str(getattr(resp, "stop_reason", "") or ""),
            "thought": thought,
        }


def _input_tokens(usage: Any) -> int:
    """输入 token = 没命中缓存的 + 读缓存的 + 写缓存的(Claude 格式把这三样分开报)。缓存那两样一般比原价便宜,
    这里一律按原价算, 偏保守 —— 中转背后的有些上游每次都带几千 token 的固定前缀, 只算 input_tokens 会少算。"""
    if not usage:
        return 0
    total = 0
    for name in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
        v = getattr(usage, name, 0)
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            total += v
    return total
