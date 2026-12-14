"""context_card —— 写作台「项目背景卡」的简化三省六部(太子 → 中书 → 门下 → 至多一次中书修订)。

写作台(autowriter 的 deskcore)把团队贴进来的项目资料原样存进
``autowriter.project_context``(一行一版, status=pending);本包在三省六部 worker 里
起一条**独立于 run 槽位**的认领线程, 把 pending 行做成 ``ctx_card_v1`` 背景卡写回去。
deskcore 自己始终不调 LLM, 它只存行、读卡、渲染。

模块分工:
  settings.py  环境变量开关与各岗位模型(默认关: CONTEXT_JOBS 不为 1 时线程不起)
  checks.py    确定性闸门 D1/D2 用到的纯函数(引文核对、数字、他牌、注入、schema)
  desk_contract/  写作台 deskcore/context.py 的原样副本(validate / render 的契约, 落 ready 前的最后一道闸)
  llm.py       各岗位的模型调用口(配了中转就只走中转端口, 否则复用 get_client_for_model; JSON 用
               kimi_client._extract_json; SDK 重试关掉,
               重试由 stages 做、逐次记账), 只认 JSON, 从不修补截断
  stages.py    S0 → 太子 → D1 → 中书 → D2 → 门下 → (中书修订 → D2)
  store.py     autowriter.project_context 的认领 / 心跳 / 回收 / 写回(CAS)
  runner.py    认领线程本体: 月度上限、僵尸回收、单任务执行
  redlines.json  受监管品类的基线红线(只有广告法通用条文, 无任何客户文字)
  prompts/     四个岗位的提示词, 由 ssll 原有的太子 / 中书 / 礼部 / 刑部 / 门下改写

数据边界: 资料与卡只进 autowriter.project_context; 日志与 run jsonb 只记计数、
8 位 id 前缀、模型名、token、耗时、成本和失败类别, 不记任何资料或卡片文字。
"""

CARD_SCHEMA = "ctx_card_v1"
