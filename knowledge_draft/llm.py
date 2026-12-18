"""知识起草的模型调用口: 一次 call() = 一次「可能带网页搜索」的模型请求(暂停续写的那几次也算在里面)。

和背景卡(context_card.llm)共用的积木: 路由(配了中转只走中转端口, Claude 格式 /v1/messages; 没配走
pipeline.agents.get_client_for_model)、异常归类(classify, 欠费 / 鉴权 / 超时 / 限流)、SDK 自己的重试一律关掉
(max_retries=0, 重试由 drafting 做、每次都入账)、墙钟硬上限(daemon 线程, 停机不 join)、流式(中转对一直不出字的
长请求 300 秒断开, 带搜索的请求一次要一两分钟)。

网页搜索用**模型自带的** web_search 服务端工具(owner 12-18: 「网页搜索用模型自带搜索」): 请求里带
``{"type": "web_search_20250305", "name": "web_search", "max_uses": N, "blocked_domains": [...]}``, 模型自己决定搜什么,
搜索在模型那边跑。回来的内容块里:

  · ``server_tool_use``(name=web_search): 模型发起的一次搜索;
  · ``web_search_tool_result``: 那次搜索的结果, content 是一串 ``web_search_result``(url / title), 或一个带
    error_code 的错误对象(服务端工具出错也是 HTTP 200);
  · ``text``: 正文, 引用搜索结果的那几段带 citations(url / title / cited_text)。

这里把**这一次请求里真搜到的链接**(搜索结果 + 引用)收成 ``results`` 交出去: checks 只认出处在这个集合里的条目,
模型凭记忆写的链接一条都不收。``stop_reason == "pause_turn"`` 是服务端循环跑到上限先停一下, 把它交回去的内容原样
接在对话后面再发一次, 最多 ``MAX_CONTINUATIONS`` 次; 每续一次之前先问调用方 ``keep_going``(drafting 在那里按已经
回来的用量 + 下一次的估计查单子预算、把预留写进库), 不行就不续, 回应带 ``cut_short``。

搜索出错(``web_search_tool_result`` 里是错误对象)不算搜到: ``ok_searches`` 只数真回了结果的那几次。整次请求一次都没
搜成、而且出的是服务那边暂时的错(``unavailable`` / ``too_many_requests``), 抛 ``search_unavailable``(transient, 交给
drafting 过一会儿重试), 不把「搜索服务挂了」当成「搜了但没找到」。

用量: token 照 context_card.llm._input_tokens(没命中缓存 + 读缓存 + 写缓存, 一律按原价, 偏保守); 搜索次数(记账用)取
``usage.server_tool_use.web_search_requests`` 和数到的 server_tool_use 块里大的那个(出错的也算, 偏保守)。

异常只抛 CallError, 它的 message 只有类别码(厂商的报错正文可能回显请求内容, 不进日志、不进库)。端点不认 web_search
工具(400 且报错提到 tool / web_search)归 ``no_web_search``; 只是不认 blocked_domains 的, 本进程以后不再带这个字段,
同一次请求不带它再发一次(400 不计费)。
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

from context_card.llm import classify, relay_root
from pipeline.logger_utils import mask_secrets

logger = logging.getLogger("knowledge_draft.llm")

MAX_CONTINUATIONS = 3
_DEADLINE_SLACK_SECONDS = 60.0
# 查事实时不要的站: 帖子和问答(不是事实的出处)。checks.UGC_HOSTS 是同一张表的事后检查。有用户视角题的那一批
# (``allow_posts=True``)不挡: 用户视角的条目可以拿真搜到的帖子、问答页当出处(事实条目照样不认, checks 管)。
BLOCKED_DOMAINS = (
    "xiaohongshu.com", "xhslink.com", "zhihu.com", "weibo.com", "douyin.com", "bilibili.com", "douban.com",
    "tieba.baidu.com", "zhidao.baidu.com", "baijiahao.baidu.com", "kuaishou.com", "toutiao.com", "mp.weixin.qq.com",
    "reddit.com", "quora.com", "tiktok.com", "youtube.com",
)
_BLOCKED_DOMAINS_REJECTED = threading.Event()

CALL_CLASSES = ("no_web_search", "search_unavailable", "balance", "auth", "not_configured", "timeout", "bad_request",
                "content_filter", "vendor_error")
# 搜索服务那边暂时的错(过一会儿可能就好)。别的(invalid_input / query_too_long / max_uses_exceeded)是这次搜法的事。
TRANSIENT_SEARCH_ERRORS = frozenset({"unavailable", "too_many_requests"})


class CallError(RuntimeError):
    """str() 只有类别码。transient: 过一会儿再试可能就好(超时 / 5xx / 限流 / 断连)。partial: 失败之前已经回来的
    那几段(暂停续写时)用掉的 token 和搜索, 照样入账。"""

    def __init__(self, cls: str, *, transient: bool = False, status: int | None = None,
                 partial: dict | None = None):
        super().__init__(cls)
        self.cls = cls if cls in CALL_CLASSES else "vendor_error"
        self.transient = bool(transient)
        self.status = status
        self.partial = dict(partial or {})


def search_tool(tool_type: str, max_uses: int, *, allow_posts: bool = False) -> dict:
    tool: dict[str, Any] = {"type": tool_type, "name": "web_search", "max_uses": max(1, int(max_uses))}
    if not allow_posts and not _BLOCKED_DOMAINS_REJECTED.is_set():
        tool["blocked_domains"] = list(BLOCKED_DOMAINS)
    return tool


def _mentions(exc: BaseException, *words: str) -> bool:
    if getattr(exc, "status_code", None) != 400:
        return False
    msg = mask_secrets(str(exc)).lower()
    return any(w in msg for w in words)


def _with_deadline(fn, timeout: float):
    """同 context_card.llm: httpx 分阶段超时挡不住上行慢滴, 再包一层墙钟; 自己起 daemon 线程, 到点放手。"""
    box: dict[str, Any] = {}
    done = threading.Event()

    def _run() -> None:
        try:
            box["resp"] = fn()
        except BaseException as exc:  # noqa: BLE001 — 原样交回, classify 看异常类型
            box["exc"] = exc
        finally:
            done.set()

    threading.Thread(target=_run, name="knowledge-draft-request", daemon=True).start()
    if not done.wait(timeout + _DEADLINE_SLACK_SECONDS):
        raise TimeoutError("knowledge_draft call wall-clock deadline (timed out)")
    if "exc" in box:
        raise box["exc"]
    return box["resp"]


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _count(obj: Any, name: str) -> int:
    v = _attr(obj, name, 0) if obj is not None else 0
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def read_response(resp: Any) -> dict:
    """一段回应里的: 正文(最后一次搜索结果之后的 text 块; 没搜就是全部 text 块)、搜到的链接、搜索次数(记账用, 出错的
    也算)、真回了结果的搜索次数(ok_searches)、搜索出错的类别、token。纯函数, 测试直接喂 dict。"""
    blocks = list(_attr(resp, "content", None) or [])
    results: list[dict] = []
    errors: list[str] = []
    uses = ok = 0
    last_tool = -1
    for i, b in enumerate(blocks):
        kind = _attr(b, "type")
        if kind == "server_tool_use" and _attr(b, "name") == "web_search":
            uses += 1
            last_tool = i
        elif kind == "web_search_tool_result":
            last_tool = i
            content = _attr(b, "content")
            if isinstance(content, list):
                ok += 1
                for r in content:
                    url = _attr(r, "url")
                    if isinstance(url, str) and url:
                        results.append({"url": url, "title": str(_attr(r, "title") or "")})
            else:
                code = _attr(content, "error_code")
                errors.append(str(code or "unknown")[:40])
        elif kind == "text":
            for c in _attr(b, "citations", None) or []:
                url = _attr(c, "url")
                if _attr(c, "type") == "web_search_result_location" and isinstance(url, str) and url:
                    results.append({"url": url, "title": str(_attr(c, "title") or "")})
    texts = [str(_attr(b, "text") or "") for i, b in enumerate(blocks) if _attr(b, "type") == "text" and i > last_tool]
    if not "".join(texts).strip():
        texts = [str(_attr(b, "text") or "") for b in blocks if _attr(b, "type") == "text"]
    usage = _attr(resp, "usage", None)
    reported = _count(_attr(usage, "server_tool_use", None), "web_search_requests")
    return {
        "text": "".join(texts).strip(),
        "results": results,
        "search_errors": errors,
        "searches": max(uses, reported),
        "ok_searches": ok,
        # 输入 = 没命中缓存 + 读缓存 + 写缓存, 一律按原价(同 context_card.llm._input_tokens, 偏保守)
        "input_tokens": sum(_count(usage, k) for k in ("input_tokens", "cache_read_input_tokens",
                                                       "cache_creation_input_tokens")),
        "output_tokens": _count(usage, "output_tokens"),
        "stop_reason": str(_attr(resp, "stop_reason", "") or ""),
        "content": blocks,
    }


class SearchLLM:
    """真实调用。给了端口(base_url + api_key: 起草自己的钥匙, 或背景卡的中转)只走那个端口; 否则 pipeline 的模型路由。"""

    def __init__(self, *, timeout_seconds: float, search_tool_type: str,
                 base_url: str = "", api_key: str = ""):
        self.timeout = float(timeout_seconds)
        self.search_tool_type = search_tool_type
        key = str(api_key or "").strip()
        root = relay_root(base_url)
        self._relay = (root, key) if (root and key) else None     # 钥匙只留在客户端里, 不放在会被打印的属性上
        self._relay_client: Any = None
        self._lock = threading.Lock()

    @property
    def relay(self) -> bool:
        return self._relay is not None

    def __repr__(self) -> str:
        return f"SearchLLM(route={'relay' if self.relay else 'pipeline'}, timeout={self.timeout})"

    def _client(self, model: str) -> Any:
        if self._relay is None:
            from pipeline.agents import get_client_for_model
            client = get_client_for_model(model)
        else:
            with self._lock:
                if self._relay_client is None:
                    import anthropic
                    root, key = self._relay
                    self._relay_client = anthropic.Anthropic(api_key=key, base_url=root, max_retries=0,
                                                             timeout=self.timeout)
                client = self._relay_client
        with_options = getattr(client, "with_options", None)
        return with_options(max_retries=0) if callable(with_options) else client

    def call(self, *, model: str, system: str, user: str, max_tokens: int, max_searches: int = 0,
             keep_going: Callable[[dict], bool] | None = None, allow_posts: bool = False) -> dict:
        """返回 {"text", "results", "searches", "ok_searches", "search_errors", "input_tokens", "output_tokens",
        "stop_reason", "continuations", "cut_short"}; 失败抛 CallError。max_searches=0: 不带工具。

        keep_going(用量): 每次暂停续写之前问一句, 回 False 就不续(cut_short=True, 正文是半截的, 调用方别用)。用量是
        已经回来的那几段的 input_tokens / output_tokens / searches 累计, 外加 prefix_tokens: 续写时要整段重发的对话
        大约多少 token(上一段的输入 + 输出, 偏大)。allow_posts: 搜索不挡帖子、问答站(有用户视角题的那一批)。"""
        try:
            client = self._client(model)
        except Exception:  # noqa: BLE001 — 没配 key / 路由不通
            raise CallError("not_configured") from None
        messages: list[dict] = [{"role": "user", "content": user}]
        total = {"input_tokens": 0, "output_tokens": 0, "searches": 0, "ok_searches": 0, "results": [],
                 "search_errors": [], "continuations": 0, "cut_short": False}

        def _request():
            kwargs: dict[str, Any] = {"model": model, "max_tokens": int(max_tokens), "system": system,
                                      "messages": messages, "timeout": self.timeout}
            if max_searches > 0:
                kwargs["tools"] = [search_tool(self.search_tool_type, max_searches, allow_posts=allow_posts)]
            stream = getattr(client.messages, "stream", None)
            if callable(stream):
                with stream(**kwargs) as s:
                    return s.get_final_message()
            return client.messages.create(**kwargs)

        part: dict = {}
        for turn in range(MAX_CONTINUATIONS + 1):
            try:
                try:
                    resp = _with_deadline(_request, self.timeout)
                except Exception as exc:
                    if (max_searches > 0 and not _BLOCKED_DOMAINS_REJECTED.is_set()
                            and _mentions(exc, "blocked_domains")):
                        _BLOCKED_DOMAINS_REJECTED.set()
                        logger.warning("[knowledge] 端点不认 web_search 的 blocked_domains, 本进程改为不带这个字段")
                        resp = _with_deadline(_request, self.timeout)
                    else:
                        raise
            except Exception as exc:  # noqa: BLE001
                partial = {k: total[k] for k in ("input_tokens", "output_tokens", "searches")}
                if max_searches > 0 and _mentions(exc, "web_search", "tool"):
                    raise CallError("no_web_search", status=400, partial=partial) from None
                err = classify(exc)
                raise CallError(err.cls, transient=err.transient, status=err.status, partial=partial) from None
            part = read_response(resp)
            for k in ("input_tokens", "output_tokens", "searches", "ok_searches"):
                total[k] += part[k]
            total["results"] += part["results"]
            total["search_errors"] += part["search_errors"]
            if part["stop_reason"] != "pause_turn" or turn == MAX_CONTINUATIONS:
                break
            if keep_going is not None:
                used = {k: total[k] for k in ("input_tokens", "output_tokens", "searches")}
                used["prefix_tokens"] = part["input_tokens"] + part["output_tokens"]
                if not keep_going(used):
                    total["cut_short"] = True
                    break
            total["continuations"] += 1
            messages = messages + [{"role": "assistant", "content": part["content"]}]
        if (max_searches > 0 and not total["ok_searches"]
                and any(code in TRANSIENT_SEARCH_ERRORS for code in total["search_errors"])):
            partial = {k: total[k] for k in ("input_tokens", "output_tokens", "searches")}
            raise CallError("search_unavailable", transient=True, partial=partial)
        total["text"] = part.get("text", "")
        total["stop_reason"] = part.get("stop_reason", "")
        return total
