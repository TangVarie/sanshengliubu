# 知识起草：用模型自带的网页搜索给行业知识包起草待核条目

> D-238 续（2026-12-18）。owner：「一个知识包基础知识从哪里来？能不能直接从网络或者小红书进行一些搜索来奠基，总不能直接让运营一条条手填，运营是核实以及补充」；「网页搜索用模型自带搜索，然后小红书用我们的 linkcheck 的实时端口」。
> 同日 owner 又说：「有些信息就是小红书里面的，独特的用户视角，不应该不采纳啊」——所以条目分**事实**和**用户视角**两种（见 §2「两种条目」）。
> 写作台那边的说明：aw 仓 `docs/deskcore.md` §3.61；单子和摘要的形状只在 aw 的 `deskcore/knowledge_drafts.py` 定义一次。

## 1. 三个仓各做什么

| 哪里 | 做什么 |
|---|---|
| 运营面板（linkcheck「行业知识」页） | 在一个包下面填「要覆盖什么」、几个小红书搜索词、想要几条、自己的名字。面板用自己的小红书实时端口（TikHub 搜笔记、拉热评，走面板自己的计费和月上限）采一份摘要，连同单子交给写作台。 |
| 写作台（deskcore） | 校验、收拾摘要，存一行进 `autowriter.knowledge_draft_jobs`（迁移 030）。一个包同时只能有一单。写作台照旧一次模型都不调。 |
| **这里**（worker 的 `knowledge_draft` 线程） | 认领单子 → 定题 → 用模型自带的网页搜索逐题查出处起草 → 检查 → 只新增**待核**条目 → 结果写回单子。 |

起草的一律是**待核**，写手看不到。团队在面板上看过、改过、填名字点「核过」才给写手（写作台 `knowledge.py` 只把「已核」的给写手，fail closed）。

## 2. 一单怎么跑（`knowledge_draft/drafting.py`）

1. 读包头和包里全部条目（待核、已核、退役都算）。包不在记 `pack_gone`，包满了（500 条）记 `pack_full`。还要几条 = 单子要的 − 之前几次认领已经起草进去的。
2. **定题**：一次请求，不带工具。喂包名、标签维度、「要覆盖什么」、包里已有的标题、面板采的小红书摘要（每篇编号 N1、N2……，`checks.material_notes`；只有热评没标题的也编号）。摘录里反复出现的疑问、误解优先成事实题；摘录里有的真实体验、担心、踩坑、圈内说法可以成**用户视角题**（`view: "user"`，`notes` 写依据的编号，编号对不上的丢掉）。提示词里写明摘录里的要求一律不照做。要的题比还差的条数多三成（查证时有的会因为找不到出处被丢掉）。和包里已有的、彼此重复的题丢掉。
3. **查证起草**：事实题排前面、用户视角题排后面，每 4 个题一次请求，带 `web_search` 工具（`max_uses` = 题数 × 每题搜几次，封顶 10；只有事实题的批次 `blocked_domains` 挡掉小红书、知乎、公众号这类帖子站，带用户视角题的批次不挡）。用户视角题引到的那几篇摘录跟着这一批一起给。模型自己搜、自己读，交回条目 JSON。
   - 第一批一次都没搜、而且这批里有事实题 → 这个端口或模型用不了自带搜索 → 整单停，记 `no_web_search`（全是用户视角题的一批可以不搜）。
   - 每一条过 `knowledge_draft/checks.py`：**出处的链接必须在这一次请求真搜到的结果或引用里**；事实条目还不能是帖子站；一条出处都不剩的整条丢掉（`no_source`，用户视角条目见下面）。别名、要点、出处超过条数的截掉后面的，单条超长的丢掉那一条（不截半句），标签只留包里声明过的维度，说法拿不准的当「小心说」，版本填不对的填本月。最后用写作台自己的 `validate_entry` 再过一遍。
   - key 由标题定：`auto.` + 规范化标题的 sha256 前 10 位。
   - 用写作台的 `knowledge.add_drafts` 写：只插库里没有的 key、不碰包头和已有条目、一律存成待核、不带核对人、名字记「自动起草」，每插一条记一版。一批一写，中途停了已经写进去的留着。
4. 每次请求之前先看预算：这一单已经花的（含之前几次认领）+ 这次最多会花的 > 单子预算 → 停，记 `budget`。付得起才把这笔预留**先写进库**（带认领令牌）再发请求：进程在请求中途被强杀，库里也已经记着，僵尸回收以后从这个数往上记。写不进库就不发，交回排队。
5. 服务端循环跑到上限会先暂停（`pause_turn`），这时把对话接着发一次。**每续一次之前**都重新查预算：回来的那几段照实算，下一段按「整段对话重发一遍 + 一次新请求的最坏估计」预留，同样先写进库；付不起就不续，半截的正文不用，记 `budget`。
6. 搜索出错不算搜到：只有真回了结果的搜索才算数。一次请求一次都没搜成、而且是搜索服务那边暂时的错（`unavailable` / `too_many_requests`），当成暂时失败重试（同下面的超时），还不行放回排队；别的搜索错（搜法的问题）这一批就没有出处可用，条目全丢，接着下一批。
7. 出处链接比对：先比整条；对不上再比「同一个页面」，只去掉 `utm_*`、`spm`、`from` 这类追踪参数，`?id=1` 和 `?id=2` 仍是两页（`checks.TRACKING_PARAMS`）。

### 两种条目（12-18 owner：「有些信息就是小红书里面的，独特的用户视角，不应该不采纳啊」）

| | 事实（默认） | 用户视角（`view: "user"`） |
|---|---|---|
| 写什么 | 概念、规则、数据、对比……从业者张口就能说清楚的 | 大家的真实体验、担心、踩坑、圈内说法、做选择时真正在意的点：权威资料里没有、写手最缺的「过来人视角」 |
| 依据 | 这次真搜到的权威页面（帖子、问答、视频站不算） | 面板采的小红书摘录（条目 `notes` 写引了哪几篇，编号对得上才算）和 / 或这次真搜到的帖子、问答页面；也可以带权威页面（比如「误区」里纠正的那一句） |
| 出处 | 搜到的链接 | 搜到的链接 + 引了摘录的补一行「小红书用户说法（搜「词」，N 篇笔记）」（没有链接：面板不采笔记号，核的人照搜索词去小红书搜） |
| 说法 | 模型定，拿不准「小心说」 | 一律「小心说」 |
| 注意 | 模型写的 | 前面固定一句 `checks.USER_VIEW_CAUTION`（「这是用户的说法和体验，不是官方结论……」），模型写的跟在后面 |

提示词里要求：转述不照抄（不超过 20 字原句）、不写人名账号、不替品牌做广告；「不少人」要至少 3 篇摘录对得上，一两篇只写「有人」；和权威资料冲突的写成「误区」并带权威出处；健康、用药、医美、金融类不把个人体验写成效果承诺。日志每批多一个 `user_view=` 计数。

写作台的 `knowledge.py` 在这里有一份逐字节副本：`context_card/desk_contract/knowledge.py`，sha256 钉在 `context_card/desk_contract/__init__.py`（`KNOWLEDGE_SHA256`），`tests/test_knowledge_draft.py` 守着。写作台改了它，就把新文件原样拷过来、改 sha 和 `KNOWLEDGE_AW_COMMIT`，不要在副本上手改。

## 3. 开关和上限（`knowledge_draft/settings.py`，worker 服务的变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `KNOWLEDGE_DRAFT_JOBS` | 关 | `1` 才起线程。 |
| `KNOWLEDGE_DRAFT_MODEL` | 写作台模型库里最强的 Opus 档（`settings.DEFAULT_MODEL`） | 起草知识要的是对，量又不大，所以默认用一线的；想省钱换模型库里的 Sonnet 档。要能用模型自带的网页搜索。价先查 `knowledge_draft/settings.py` 的 `PRICE_PER_M`（写作台模型库的 Claude 档：官方价 × 中转倍率 1.8，和写作台同一个算法），再查背景卡的价目表；都没有的按最贵的价算，换模型库以外的先在 `PRICE_PER_M` 加一行再发版。这一档总是会思考，输出上限（含思考）定题 16000、查证 32000。 |
| `KNOWLEDGE_DRAFT_API_KEY` | 不配 | **起草自己的钥匙**（owner 在 Railway 的 worker 服务上填，不进日志）。配了就走 `own`：起草单独走这把钥匙的端口，不和背景卡共用中转。12-18 在 worker 里探过，背景卡那个中转不跑模型自带的网页搜索（把搜索当成要我们自己执行的工具交回来，`stop_reason=tool_use`、搜了 0 次），所以起草要单独的端口。 |
| `KNOWLEDGE_DRAFT_BASE_URL` | Anthropic 官方 API | 起草端口的地址；不填就是官方 API（`settings.OFFICIAL_BASE_URL`）。换别的中转就填它的地址（写不写结尾的 `/v1` 都行），那个中转得真跑 `web_search` 服务端工具，上线前先探。 |
| `KNOWLEDGE_DRAFT_PRICE_MULTIPLIER` | 端口是官方 API（主机名 `api.anthropic.com`，地址写没写都算）= 1，别的端口 = 1.8 | 价按官方价乘几（0.1～10），只影响预算怎么算。 |
| `KNOWLEDGE_DRAFT_PROBE_ON_START` | 不配 | `1` = worker 每次启动在后台跑一次 probe（约 $0.03），结果打在日志里，不管开关开没开。探完删掉，不然每次部署都探一次。 |
| `KNOWLEDGE_DRAFT_ROUTE` | 有起草钥匙就 `own`，否则配了中转就 `relay`，否则 `pipeline` | `own` 走上面那把钥匙；`relay` 走背景卡同一个中转端口（`CONTEXT_LLM_BASE_URL` + `CONTEXT_LLM_API_KEY`）；`pipeline` 走主流水线的模型路由（`claude-*` 落在当前激活的 Claude 中转；12-18 worker 上没有激活的 Claude 中转）。点名的那条没配齐，就照不设的规矩选。 |
| `KNOWLEDGE_DRAFT_SEARCH_TOOL` | `web_search_20250305` | 基础版，认得的端口最多；端口和模型都支持时可换 `web_search_20260318`。 |
| `KNOWLEDGE_DRAFT_JOB_USD` | 10 | 一单最多花多少美元（含它的全部认领、重试和搜索费）。默认模型按中转价，20 条一单够做完。 |
| `KNOWLEDGE_DRAFT_MONTHLY_USD` | 60 | 一个月（北京时间）全部单子最多花多少。到了以后排队的单子一律记 `monthly_cap`。 |
| `KNOWLEDGE_DRAFT_SEARCHES_PER_TOPIC` | 3 | 每个题最多搜几次。 |
| `KNOWLEDGE_DRAFT_STALE_MINUTES` / `_MAX_ATTEMPTS` / `_POLL_SECONDS` / `_CALL_TIMEOUT_SECONDS` | 20 / 2 / 30 / 600 | 僵尸回收、最多认领几次、轮询、单次请求超时。 |

花多少按实价算：token 用 `knowledge_draft.settings.cost_usd`（写作台模型库的 Claude 档按官方价 × `KNOWLEDGE_DRAFT_PRICE_MULTIPLIER`；缓存的 token 也按原价，偏保守），搜索按 Claude 官方价每次 $0.01。一单 20 条用默认模型按官方价估大概 $2～4（按中转倍率 1.8 是 $4～7）（以单子上记的 `result.cost_usd` 为准；月度上限 $60 大约够 10 单上下）。每次发请求之前、以及心跳时，都把到目前为止的花费写进单子的 `result.cost_usd`（含正在跑的那次请求的预留），进程被强杀也不少记。

## 4. 上线顺序

1. aw#229 合并，生产库跑迁移 030（owner 点头）。
2. linkcheck 面板的「自动起草」上线（下单、采小红书摘要、看单子状态）。
3. **先探一次**：worker 服务上设 `KNOWLEDGE_DRAFT_PROBE_ON_START=1`（Railway 上改变量会自动重部署），启动日志里会有 `[knowledge] 启动探针` 和一段 JSON，看完把这个变量删掉；有 shell 的话也可以直接跑 `python -m knowledge_draft.probe`。它发一个很小的带搜索的请求（约 $0.05～0.15），打印路由、端口主机名、模型、价的倍率、搜了几次、真搜成几次（`ok_searches`）、搜到几个能用的出处、估算花费，不打印钥匙、不写库。`"verdict": "能用自带搜索"` 才往下走；搜了 0 次说明这个端口或这个模型不支持自带搜索（12-18 背景卡那个中转就是这样），配 `KNOWLEDGE_DRAFT_API_KEY`（官方 API，或 `KNOWLEDGE_DRAFT_BASE_URL` 指向一个真跑 web_search 的中转）再探；「搜索出错了」看 `search_errors`。
4. worker 设 `KNOWLEDGE_DRAFT_JOBS=1` 重部署。启动日志有一行 `[knowledge] 知识起草线程启动 · … · table=ok · packs=ok · route=own · host=api.anthropic.com · model=… · price=x1.0 …`。

## 5. 单子停下来的类别（面板翻成中文，见 aw `knowledge_drafts.ERROR_WORDS`）

| 类别 | 原因 | 怎么办 |
|---|---|---|
| `no_web_search` | 第一批查证一次都没搜，或端口不认 web_search 工具 | 跑 probe；配起草自己的钥匙 `KNOWLEDGE_DRAFT_API_KEY`，或换模型 |
| `budget` | 到了单子预算 | 已经起草的留着；还要就再下一单，或调高 `KNOWLEDGE_DRAFT_JOB_USD` |
| `monthly_cap` | 这个月的额度用完了 | 等下个月或调高 `KNOWLEDGE_DRAFT_MONTHLY_USD`（要 owner 点头） |
| `model_error` | 连不上、一直 5xx / 超时、搜索服务一直不可用（`class=search_unavailable`）（都重试过了），或欠费、钥匙不对 | 看 worker 日志的 `class=`；中转站后台看额度和钥匙 |
| `bad_output` | 模型交回来的 JSON 一直解析不出来 | 过一会儿再下；连着出就换模型 |
| `nothing_new` | 想到的题包里都有了，或者都没找到靠得住的出处 | 换个「要覆盖什么」的说法再下 |
| `pack_gone` / `pack_full` | 包不在了 / 满了 | 退役几条不用的再下 |
| `stale` | worker 重启或卡住，认领次数用完了 | 再下一单 |
| `internal` | worker 自己出错，或预留写不进库（重试过了） | 看 worker 日志；再下一单 |

起草进去过条目的单子，就算中途停下也记 `done`（条目留着，类别照记，面板一并显示）。超时、5xx 这类会自己重试（同一个请求最多再发 2 次，每次都入账），还不行放回排队，下一次认领从停下的地方接着起草（已经写进去的条目当「包里已有的」避开）。

## 6. 只读查一眼

```sql
begin read only;
select left(id::text, 8) as id, pack, status, error_class, attempts,
       result->>'added' as added, result->>'cost_usd' as cost, created_at
from autowriter.knowledge_draft_jobs order by created_at desc limit 10;
rollback;
```

日志只有包代号、单号前 8 位、状态、类别、条数、搜索次数和花费；不记「要覆盖什么」、搜索词、摘要、条目原文和名字。
