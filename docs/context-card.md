# 项目背景卡(context_card/)

写作台(autowriter 仓的 deskcore)给新项目收一份团队贴的资料(brief / 产品资料 / 策略方向),
原样存进 `autowriter.project_context`(一版一行, status=pending)。本仓 worker 里的一条独立线程
把它做成 `ctx_card_v1` 背景卡写回去。deskcore 自己始终不调模型, 只存行、读卡、渲染。

卡里只有这个项目自己的东西: 品类/人群、背景、策略方向、可说的事实(带原话)、红线→换成、
3–4 个内容方向、这个项目的不同、调性、资料没写的。不借别的客户的内容。

## 流程(简化三省六部)

| 步 | 谁 | 做什么 |
|---|---|---|
| S0 | 代码 | 按库里原样的 materials 和 offset 切段, 再逐段去控制字符(含零宽、方向覆盖)、每段围栏成 `[USER_INPUT S#]`; 不足 300 字不调模型, 出「资料没写的」清单 + 品类 + 基线红线 |
| 太子 | 思考档(走中转: `RELAY_THINK_MODEL`; 没配中转: 廉价异厂家档 `CHEAP_MODEL`), 开思考, 输出上限 32000 | 分拣事实 / 说法 / 策略 / 客户禁区 / 人群 / 调性 / 矛盾 / 缺口, 每条带资料原话; 事实最多 12 条(写作台只认 F1–F12) |
| D1 | 代码 | 见下「D1」 |
| 中书 | 写作档(走中转: `RELAY_WRITE_MODEL`; 没配中转: 主力 Kimi 档 `PRIMARY_MODEL`), 不思考, 上限 12000 | 只用核过的条目写卡, 兼礼部(调性)、户部(用词)、刑部(红线 + 换成)、吏部(人群)、兵部(只留「不点名贬低」) |
| D2 | 代码 | 见下「D2」 |
| 门下 | 思考档(走中转: `RELAY_THINK_MODEL`, 和中书不是同一个模型; 没配中转: 长上下文判断档 `LONGCTX_JUDGE_MODEL`), 开思考, 输出上限 32000 | approve / revise(≤8 条, hard / soft); 有 hard 就修订, 只有 soft 按 approve |
| 修订 | 写作档(同中书), 不思考, 上限 12000 | 只一次; 再过 D2; 门下点名的那一项还在的(按内容认)从卡上拿掉, 记进 `review.unresolved` |

平常 3 次调用, 最多 4 次。补调只有三种, 每一次都单独记进 `run.stages`(一请求一行):
JSON 坏了 / 门下判词读不懂 → 重调一次(从不修补);
瞬时错误(超时 / 5xx / 限流)→ 同一家最多再试两次(2 秒、4 秒退避, 停机时立刻停);
这一家不通(内容过滤、欠费 / 停号、钥匙、没配、请求被拒, 或瞬时重试用完)→ 换这一步的另一家一次(`stage_models` 每步第二个),
那一家照样有瞬时重试(12-14: HATHERINE 两版都是中书的 Kimi 每次不到一秒被拒, 三次用完就整版失败, 备用的 DeepSeek 一次没试)。
走中转时「一家」就是一个模型: 每一步的另一个就是另一档(思考档 ↔ 写作档)。
失败的那一行带厂商回的 `status`(HTTP 状态码)和 `exc`(异常类名), 只有数字和类名, 报错正文不进。
anthropic SDK 自己的重试关掉(`max_retries=0`): 一次调用就是一个 HTTP 请求, 没有账本看不见的请求。

思考(12-13 owner 定): 太子、门下这两步开着思考, **按岗位不按厂家**(模型以后可能换; 内容过滤换家也照样思考)——
不发 `thinking` 字段, 就是 Kimi、DeepSeek 默认的思考。思考的 token 算在输出上限里, 所以这两步的上限放到 32000
(正文 JSON 太子最多约 6000、门下约 3000, 其余留给思考)。中书、修订不思考, 落在哪家都显式发
`thinking={"type":"disabled"}`, 上限 12000(卡最多约 8000 字, 留一倍)。上限只是天花板, 用多少算多少。
思考块的内容从不取出、不进日志、不进 `run`; `run.stages` 那一行只带一个 `thought: true`。
换成「不发字段就不思考、要显式开」的厂家时, `llm.py` 里要补一句。

### 中转端口(12-14 起)

owner 12-14 定: 全部改用 owner 给的中转端口, 不再调 Kimi、DeepSeek, 从端口上挑两个快、稳的模型。worker 配了
`CONTEXT_LLM_BASE_URL` 和 `CONTEXT_LLM_API_KEY` **两个**, 四步就只走中转(Claude 格式 `/v1/messages`, 同一个 anthropic SDK,
换地址和钥匙; SDK 重试一样关掉), 两个模型:

- 思考档 `RELAY_THINK_MODEL`(太子、门下): 发不发 `thinking` 字段都会思考, 所以放在本来开思考的两步;
- 写作档 `RELAY_WRITE_MODEL`(中书、修订): 认 `thinking={"type":"disabled"}`。

每一步不通(被拒、模型下线、额度用完、瞬时重试用完)换另一档一次。12-14 在端口上按真实大小的资料(约 3.3 万字)试过:
两个都一次给出合法 JSON, 一份 40～70 秒, 连发四次没有失败; 同一把钥匙同时最多 5 个请求(背景卡一次只发一个)。
要换模型: 换成实价表(见下「开关」那一节末尾)里**有**的模型, 改 worker 的 `CONTEXT_MODEL_THINK` / `CONTEXT_MODEL_WRITE` 重部署就行(端口上有哪些模型: 带钥匙 GET `/v1/models`)。
换成表里**没有**的, 要先在 `context_card/settings.py` 的 `PRICE_PER_M` 加一行(按中转站价目表折算, 口径见实价表那段)再发版,
只改变量不够: 没价的按两张表里最贵的价算, 预算管得住, 但一版资料多半以 `budget` 停下; 启动日志会对没价的模型警告一句。
只配了其中一个变量 = 当没配, 退回原来的路由, 启动日志 `route=vendors` 并提醒一句。钥匙只放 Railway 服务变量,
不进 `Settings`、不进日志; 地址也不进日志。用量把读缓存、写缓存的 token 也按原价算进输入(中转背后有的上游每次带几千
token 的固定前缀), 偏保守。

### D1(太子之后)

- quote 必须能在**某一段**资料里找到(不许跨段拼)。比对键抹平空白、标点和全半角, 但**保留**数字和
  改了就变意思的符号: 小数点、`% ‰ < > ≤ ≥ ± + × = °`、货币符号、正负号与范围号、数字之间的 `, : /`。
  「15mg」核不出「1.5mg」,「<1%」核不出「>1%」,「0.5%」核不出「0.5‰」。
- 数字两头要完整(`number_cut`): 引文开头的数字前面紧挨着数字、小数点、`, : / ~ - ×` 或比较号 / 正负号,
  或者结尾的数字后面紧挨着数字、小数点、`, : / ~ ×` 或 `% ‰`, 就是从数的中间截的, 不收, 接着找资料里的下一处。
  「119元」截不出「19元」,「15mg」截不出「1」,「19.9」截不出「19」或「9.9」,「<1%」截不出「1%」。
- 核上以后, 卡上存的是**资料里那一段原文**(空白规范成一个空格, 两头带上成对的括号 / 引号), 不是模型抄的样子。
- ≥6 字、≤120 字、不带省略号; 紧挨在前面的不是否定词(「不能治愈」不许截成「能治愈」;「特别好喝」截成「好喝」不算)。
- 摘录文字里的数必须在它自己的 quote 里: 阿拉伯数字整串(含小数点; 每一段纯数字也要整串是 quote 里的一段,
  写作台的规则)、带单位的量(成 / 倍 / 折 / 个百分点 / %, 中文和阿拉伯写法折成同一个数, 写作台的规则)、
  中文数字整串(「两次」改「三次」、「九成」改「八成」、「三十天」截「三天」都不收; 资料写阿拉伯数字、文字改成中文的也不收)。
  数旁边的符号明摆着对不上的也不收(D2 的事实文字、其余文字、客户红线同样): 文字里写了比较号 `< > ≤ ≥ ±`(和数之间可以
  隔空白和货币号), 出处里同一个数要有同方向的号或收录的说法(「低于 / 不到 / 不超过 / 以下…」, 前面紧挨着否定就反过来);
  两边都是收录的说法而方向相反(「低于」→「超过」)也不收; 负号只认 `% ‰ ° 度` 前面的(别的「-」在中文里多是范围号和
  分隔号), 一边是负的另一边也要是负的(负号或「下降 / 减 / 零下」); `% ‰ ‱` 要一样。出处有号、文字没写(「<1%」→「1%」)
  只是少说了, 不拒; 没收录的说法(「高达」「未满」「封顶」、单字的「低 / 高」)这道闸不比, 交给门下复核。
- 文字要被 quote 撑得住: 字二元组 ≥60% 出现在 quote 里, 不能连着加出 3 个以上 quote 里没有的字,
  也不能把 quote 的否定去掉或加上(「不能替代正餐」→「能替代正餐」、「无需冷藏」→「需冷藏」;
  「非常」「未来」「别人」这类词里的字不算否定)。命中注入的整条丢(本仓的正则, 加上写作台 `_suspect` 的判法)。
- 卡上的字在入口按 Unicode 类别清掉控制 / 格式 / 私用区字符(与写作台判 `control_char` 的同一组)。
- 定品类: TV 映射 > 品牌表(`hints` 列)> 模型猜的(在词表里)> 其他。落到「其他」时 `basis` 记 `model`
  (写作台只认 map / brand / model; 对「其他」它本来就不往外发品类)。

### D2(中书之后; 修订之后再跑一次)

- schema / 词表 / 字数上限; 事实 id 必须是核过的。
- 事实文字: 数(同 D1 的三条: 阿拉伯数字整串、带单位的量、中文数字整串)必须在**它自己的** quote 里,
  文字要被它自己那条核过的摘录撑得住(否定同样不能去掉或加上), 否则整条丢。事实的 quote 一律用 D1 核过的原文。
- 出处里带别家品牌的事实整条丢(`fact_quote_brand`): 遮成「某品牌」就不再是资料原文(写作台
  `validate(materials=…)` 判 `not_in_materials`, 整张卡不渲染), 不遮又把别家带上卡。
- 策略方向: 按句核, 每一句都要贴着策略条目(文字 + 原话)或写手在写作台给的方向说(字二元组 ≥50%,
  连着新加的字不超过 4 个), 贴不上的那句删掉(`direction_unsupported`); 没有策略条目就整段清空。
- 其余文字(背景、方向、人群、调性、资料没写的、红线的「换成」): 每串数字、每个带单位的量都必须出现在
  **卡上事实**的 quote 里(写作台 `deskcore/context.py` 的同一条规则; 方向见 D1, 比写作台严), 不然删掉那一分句(列表项整条丢;
  客户红线的「换成」换成「这一点不写」)。客户红线的条文(rule)里的数必须在核过的原话里(写作台不查 rule, 这里查)。
- 别家品牌换成「某品牌」。
- 红线 ≤ 8 条: 基线按优先级(头一个受监管品类 → AD-09 → 其余品类 → AD-13; 几个药械品类共用的同一条底线只留一条),
  给客户 / 宣称红线留 3 个位置(客户有这么多条时)。优先级最高的 5 条基线一定上卡。
- 必带部分压进写作台的渲染预算: full(品类/人群 + 全部事实 + 全部红线)≤ 1200 − 30 字、
  compact(品类/人群 + **前 5 条事实** + 全部红线)≤ 500 − 30 字。用写作台自己的 `_assemble` 量
  (`context_card/desk_contract/`, 见下)。full 超了删排在最后的事实; compact 超了, 事实多于 5 条时先把前 5 条里
  最长的那条挪到最后(full 里照样有), 挪不动了删前 5 条里最长的那条, 没有事实了再删排在最后的客户红线; 基线不删。
  受监管品类 8 条红线时, 精简版留给前 5 条事实的只有百来字(见 ssll 笔记的未决问题)。

### 门下的硬伤怎么落地

修订后按**内容**找门下点名的那一项(事实按 id + 字段, 其余按那一项的文字), 不按下标:
修订删了前面的项、下标挪了, 照样认得出。还在 = 没改好 → 拿掉。适用于所有路径:
列表项(事实 / 红线 / 方向 / 人群标签 / 触发点 / 调性用词 / 别用 / 资料没写的)、整个列表、
单值字段(背景 / 方向 / 不同 / 人群 who / 调性 voice / 口吻 stance)、`audience` / `tone` 整段、品类(模型猜的 → 其他)。
拿不掉的只有两种, 设计如此: 基线红线(`why: baseline`)、来自 TV 映射 / 品牌表的品类(`why: authoritative`)。
门下拿掉了方向时, 剩下的方向数照收(写作台不要求下限)。

## 写作台契约的副本(`context_card/desk_contract/`)

`context.py` 是写作台仓 `deskcore/context.py` 的**逐字节**副本(提交与 sha256 记在 `desk_contract/__init__.py`,
测试钉着 sha256)。`vocab.py` 是垫片: 品类取 `pipeline.config.JUDGE_TV_CATEGORIES`, 人群取 TV 受控词表 v0.2 的
target_audience。用处:

- **最后一道闸**: 落 ready 之前调写作台的 `validate(card, materials=这一版的资料原文)`(写作台简报那条路就是这么核的),
  报任何问题都是 `invalid_card`(问题清单进 `run.invalid`, 前缀 `desk:`; 清单只有字段路径和固定的词)。
  写作台不收的卡不会落 ready —— 也就不会出现「最新的 ready 行写作台不收、把这个项目上一张能用的卡也挡住」。
- 渲染预算用它的 `_assemble` 量, 带单位的量用它的 `_quantities`, 元指令用它的 `_suspect`。

写作台改了 `deskcore/context.py` 就要重新拷: 拷过来、改 `AW_COMMIT` 和 `CONTEXT_SHA256`、跑测试。
不要在副本上手改。

## 停机

worker 收到 SIGTERM: 主循环不再认领; 背景卡线程手上有行时, 它的心跳线程等 3 秒(这一单也许马上写回了),
还没写回就自己把行 CAS 回 `pending(stopping)`(这次认领退还; 同项目已有更新的一版就 `failed(superseded)`),
不等还卡在模型请求里的那个线程。worker 主线程等「手上没有认领的行」最多 20 秒再退出。花费照记(还在路上的那个请求
按最坏情况记)。进程被强杀(SIGKILL)时, 心跳每分钟顺带写回的 run 让下一次认领知道这一行已经花掉了多少。

## 失败类别(`error_class`)

`invalid_json` · `truncated` · `content_filter` · `balance` · `auth` · `not_configured` · `timeout` ·
`vendor_error` · `bad_request` · `budget` · `invalid_card` · `stale` · `attempts` · `internal` · `stopping` · `superseded`。
`timeout` / `vendor_error` / `internal` / `stopping` 在 attempts 没满时放回 pending, 其余直接 failed;
同项目已经有更新的一版时不放回, 标 `superseded`。不合格的卡(含写作台契约不收的)永远不落 ready。
放回之前先看下一次认领付不付得起太子(超时按最坏情况估的花费可能已经把这一行的预算吃光了): 付不起就不放回,
直接 failed, 类别照记 —— 放回去也只会 0 调用就记成 `budget`。预算不够了(下一步付不起、上限被压低后截断、超了上限),
而这一行有过超时按最坏情况估的花费(这一步、前面的岗位、之前几次认领都算, 累计记在 `run.est_weighted_tokens`),
去掉这部分就够: 记 `timeout` 不记 `budget`(挤掉预算的是超时的估算, 不是资料太长; 只改类别, 估算照扣, 加权上限照样是
硬上限)。去掉估算照样不够的(真花掉的就超了), 还是 `budget`。停机时还在路上的那个请求的估算不算超时, 不进 `est_weighted_tokens`。

修订那一步付不起(`budget`)或不通(上面这些类别, 停机、认领被收回除外)时, 过了闸门的卡照样落 ready: 门下的硬伤直接拿掉,
`review.verdict` 记 `unrevised_budget` / `unrevised_failed`, `run.revise_failed` 记是哪一类(截断照样在 `run.stages`
那一行记 `truncated`)。卡本身没过闸门(强制修订)的照旧整版失败。

`truncated`(12-13 加): 模型写到这一岗的输出上限(`stop_reason=max_tokens`)、JSON 不完整。不重调(同样的输入和上限
多半还截断), 直接 failed; 上限是被这一版剩下的预算压低的算 `budget`(压低上限的全是超时估算时算 `timeout`, 见上)。`run.stages` 那一行带 `cut: true`, 回应里有
思考块的再带 `thought: true`(只有布尔)。12-13 HATHERINE 两版就是这样: DeepSeek V4 默认开着思考, 思考吃满太子
当时的 6000, 正文写一半就断了 —— 当时还记成 `invalid_json`。owner 定照样思考, 上限放宽(见上「思考」); 思考特别长、
把放宽后的上限也吃满时, 仍然记 `truncated`。

## 开关(只配 worker)

| 变量 | 默认 | 说明 |
|---|---|---|
| `CONTEXT_JOBS` | 不起 | `1` 才起线程 |
| `CONTEXT_MONTHLY_JOB_CAP` | 100 | 北京时间自然月的认领次数上限(含退还的那几次, 从严); 到了就不认领, 行留在 pending。设 `0` = 急停。只防失控, 正常用碰不到(owner 12-13: 限制别设太紧) |
| `CONTEXT_MAX_WEIGHTED_TOKENS` | 730000 | 一次构建(一行 = 一版资料, 含它的全部认领)的上限, 加权 = 这次请求按实价算的钱 ÷ 一个 Kimi 输入 token 的钱(Kimi 的请求就是「输入 + 4.2 × 输出」, DeepSeek 的按它自己的价折算, 实价表见下); 每一次请求都计入(重试的照算, 客户端超时和停机时还在路上的按「输入估算 + 输出上限」最坏情况扣)。前几次认领花掉的记在 `run`(`prior_*`), 下一次接着往上记, 写回的 `weighted_tokens` / `cost_usd` / `llm_calls` 是整行累计。730000 ≈ $0.69, 汇率 7.2 时 ≈ ¥5, 不管花在哪一家。按现在的模型一版最多一两块钱, 留足余量(owner 12-13: 别设太紧, 模型以后可能换) |
| `CONTEXT_POLL_SECONDS` | 30 | 轮询间隔 |
| `CONTEXT_STALE_MINUTES` | 20 | building 行心跳停多久算僵尸 |
| `CONTEXT_MAX_ATTEMPTS` | 2 | 每行最多认领几次。停机打断(`stopping`)和认领被收回后行又回到 pending 的那几次退还, 记在 `run.refunded`; 连退还在内最多 `CONTEXT_MAX_ATTEMPTS + 2` 次 |
| `CONTEXT_DEBOUNCE_SECONDS` | 90 | pending 行静置多久才认领(和写作台的 `claimable_at` 取晚的那个) |
| `CONTEXT_CALL_TIMEOUT_SECONDS` | 900 | 单次请求超时(墙钟上限再 +60)。太子、门下开着思考, 一次请求可能要好几分钟 |
| `CONTEXT_LLM_BASE_URL` | 不配 | 中转端口地址(写不写结尾的 `/v1` 都行)。和下一个**都配了**才走中转, 见上「中转端口」 |
| `CONTEXT_LLM_API_KEY` | 不配 | 中转端口的钥匙。只放这里 |
| `CONTEXT_MODEL_THINK` | `RELAY_THINK_MODEL` | 走中转时的思考档(太子、门下); 不像模型名的值不认, 用默认的 |
| `CONTEXT_MODEL_WRITE` | `RELAY_WRITE_MODEL` | 走中转时的写作档(中书、修订); 同上 |
| `CONTEXT_KIMI_THINKING` | `disabled` | 名字是历史原因: `disabled` = 中书、修订对 Kimi 和 DeepSeek 都发 `thinking={"type":"disabled"}`; `omit` = 哪儿都不发, 各家按默认(中书、修订也会思考, 别用); 某一家端点不认 `disabled` 时进程内只对那一家退回 `omit`。太子、门下两种取值都不发。启动日志 `thinking=` 显示当前值, `think=` 是开思考的岗位, `max_tokens=` 是各岗位上限, `route=` 是走中转(`relay`)还是原来的路由(`vendors`), `models=` 是每一步的「主/备」。走中转时一样管用(某个模型不认这个字段, 只对那个模型退回) |

实价表(`context_card/settings.py` 的 `PRICE_PER_M`, 美元 / 百万 token, 输入没命中缓存 / 输出; 12-13 按两家官网核过):
Kimi 主力档 0.95 / 4.00; DeepSeek Flash 0.30 / 1.20; DeepSeek V4 Pro 1.32 / 3.96。DeepSeek 分高峰 / 低谷(低谷是一半),
一律按高峰价算, 偏保守。`run.stages[].cost_usd` 和加权 token 都按这个价。这张表没有的模型去主流水线的价目表
(`pipeline/config.py`, 有 kimi-k3 等)查; 两边都没有按两张表里最贵的价算(宁可多算)。主流水线那张表 DeepSeek 两档
还是 8 月的旧价, 所以这三个先查背景卡这张。中转的两个模型按中转站自己的价目表折算(输入 = 2 × 模型倍率 × 分组倍率,
取这个模型能走的分组里最贵的; 输出 = 输入 × 补全倍率), 单位是中转站的「美元额度」, 实付一般更低, 偏保守。换模型: 没配中转时改 `settings.py` 的 `stage_models`, 新模型两张表都没价时测试会拦; 走中转时用 `CONTEXT_MODEL_*` 换, 不经过测试 —— 新模型没价要先在 `PRICE_PER_M` 加一行再发版(启动日志会警告)。

## 数据边界

- 资料与卡只在 `autowriter.project_context`。本线程另建两个绑定 schema 的 Supabase 客户端
  (autowriter 读写、truth_vault 只读), 不碰主循环的客户端, 从不写 `public.*`。
- 日志与 `run` jsonb 只有: 8 位 id 前缀、版本、状态、模型、token、耗时、`cost_usd`、计数、失败类别。
  厂商报错正文不记: 本包不用 `call_with_retry`(它重试时会把报错前 200 字打进日志), 重试自己做, 日志只有类别。
- `redlines.json` 只有《广告法》通用条文, 不含任何客户文字; 改动要过 owner(或法务)。

## 依赖写作台那边的约定(按写作台 PR-A 的 024 / store / context.py 对齐)

- 表与列见 `context_card/store.py` 顶部注释(迁移 024 在写作台仓, owner 执行)。
- 024 的两条部分唯一索引(一个项目最多一行 pending、一行 building)。写作台**从不碰 building 行**:
  整理中又贴来一段, 它开新的一版(version+1, pending, 带上旧版资料)。本仓因此: 同项目还有 building 行时不认领它的
  pending; 僵尸回收 / 可重试的失败只有在没有更新的一版时才放回 pending, 有就 `failed(superseded)`;
  每一行的回收 / 认领各自 try, 一行出错不挡别的项目。
- `parts`: 每段 `{sha, chars, offset, …}`, `materials` = 各段按 `"\n\n"` 拼接; 本仓按 offset 切回各段。
- `claimable_at`(024 有, NOT NULL)参与防抖, 认领的 CAS 也带上它(`claimable_at <= now`, 024 文件头写的条件):
  读完队列到认领之间写作台又并进一段、把它往后推了 90 秒, 这次认领就落空; `not_before` / `updated_at` 有也用。
- `hints` 列(jsonb 对象 `{"tv": TV 品类词, "basis": "brand"}`; 写作台 a13e038 在 024 和 000_baseline 里加上了, 只能是对象):
  写作台的 `insert_context_part` 开新版 / 并入时写 —— 品牌表(`priors.EXT_CATEGORY_BY_PROJECT`)认出的外部品类经
  `priors.TV_CATEGORY_BY_EXT`(照抄 TV `external_shelf_v1.json` 的 `internal_category`)换成 TV 品类词; 认不出不写。
  TV 项目映射那一档写作台不写(`basis` 只会是 `brand`): 本仓自己读 `tv_project_map`(`store.tv_links`), 它比这一列优先。
  `resolve_category` 也认 `basis: map`, 留着不碍事。本仓不能放客户的品牌表(公开仓)。
- 卡片契约: `checks.validate_card` 先核本仓比写作台严的几条, 最后调写作台的 `validate` 本身(见上「写作台契约的副本」)。
  基线红线额外带 `ref`(写作台不查红线里多出来的键); `meta.mode` = `full` | `thin`。
- `review.unresolved` 只是记录: 门下点名、修订后还在的都已经从卡上拿掉了, 写作台渲染时不用再跳。
- `rendered` 列本仓不写, 由 deskcore 渲染。
