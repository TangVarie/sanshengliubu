"""手动探一次: 当前配置的端口 / 模型能不能用模型自带的网页搜索。``python -m knowledge_draft.probe``

发一个很小的请求(最多搜 2 次, 输出上限 600 token, 约 $0.02～0.05), 打印: 路由、模型、工具版本、HTTP 是否成功、
搜了几次、搜到几个链接(和前 3 个链接的域名)、搜索出错的类别、token 和估算花费。不打印钥匙, 不写库。

搜了 0 次 = 这个端口或模型不支持自带搜索(或者模型没用): 自动起草的单子会以 no_web_search 停下。
"""

from __future__ import annotations

import json
import os
import sys

from knowledge_draft import checks
from knowledge_draft.llm import CallError, SearchLLM
from knowledge_draft.settings import WEB_SEARCH_USD, cost_usd, load

SYSTEM = "你是一个查资料的助手。必须先用网页搜索查，再回答。只回一个 JSON 对象。"
USER = ('用网页搜索查一下：国际标准化组织（ISO）官网上，ISO 9001 现行版本是哪一年发布的？'
        '只回 {"answer": "一句话", "url": "你看到的官网链接"}。')


# 默认模型总是会思考, 思考也算在输出上限里: 太小的话还没搜就写满了, 会误判成「没真搜到」。
PROBE_MAX_TOKENS = 4000


def main(argv: list[str] | None = None) -> int:
    s = load()
    relay_key = os.environ.get("CONTEXT_LLM_API_KEY", "") if s.route == "relay" else ""
    llm = SearchLLM(timeout_seconds=min(s.call_timeout_seconds, 180.0), search_tool_type=s.search_tool,
                    relay_base_url=s.relay_base_url, relay_api_key=relay_key)
    out: dict = {"route": s.route, "model": s.model, "search_tool": s.search_tool}
    try:
        resp = llm.call(model=s.model, system=SYSTEM, user=USER, max_tokens=PROBE_MAX_TOKENS, max_searches=2)
    except CallError as err:
        out.update({"ok": False, "error_class": err.cls, "status": err.status})
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 2
    allowed = checks.allowed_sources(resp["results"])
    out.update({
        "ok": True, "searches": resp["searches"], "ok_searches": resp["ok_searches"], "results": len(resp["results"]),
        "usable_sources": len(checks.source_urls(allowed)),
        "first_hosts": [checks.host_of(u) for u in checks.source_urls(allowed)[:3]],
        "search_errors": resp["search_errors"], "continuations": resp["continuations"],
        "stop_reason": resp["stop_reason"], "input_tokens": resp["input_tokens"],
        "output_tokens": resp["output_tokens"],
        "est_cost_usd": round(cost_usd(s.model, resp["input_tokens"], resp["output_tokens"])
                              + resp["searches"] * WEB_SEARCH_USD, 4),
        "verdict": ("能用自带搜索" if resp["ok_searches"] > 0 and allowed
                    else "搜索出错了: 看 search_errors" if resp["search_errors"]
                    else "没真搜到: 自动起草会以 no_web_search 停下"),
    })
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if resp["ok_searches"] > 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
