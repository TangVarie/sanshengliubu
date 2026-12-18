"""知识起草(D-238 续, 2026-12-18): 认领写作台 autowriter.knowledge_draft_jobs 里的单子, 用模型自带的网页搜索查出处,
给行业知识包起草**待核**条目。运营在面板上核过才给写手。

  settings  开关与上限(KNOWLEDGE_DRAFT_*), 默认关
  llm       一次可能带 web_search 的模型请求(中转 / 主流水线路由), 收「这次真搜到的链接」
  checks    纯检查: 出处只认这次搜到的、不是帖子站; 字段收拾; key 由标题定; 写作台的 validate_entry 再过一遍
  drafting  定题 → 逐批查证起草 → add_drafts(只新增待核)
  store     单子表的 CAS 读写
  runner    认领线程(心跳、僵尸回收、停机交回、单子预算和月度上限)
  probe     手动探一次: 这个端口 / 模型能不能用自带的网页搜索(python -m knowledge_draft.probe)

写作台那边的协议在 aw 仓 deskcore/knowledge_drafts.py(单子和摘要的形状)与 deskcore/knowledge.py(条目, 本仓
context_card/desk_contract/knowledge.py 是它的逐字节副本)。说明见 docs/knowledge-draft.md。
"""
