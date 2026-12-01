# 项目背景卡(context_card/)

写作台(autowriter 仓的 deskcore)给新项目收一份团队贴的资料(brief / 产品资料 / 策略方向),
原样存进 `autowriter.project_context`(一版一行, status=pending)。本仓 worker 里的一条独立线程
把它做成 `ctx_card_v1` 背景卡写回去。deskcore 自己始终不调模型, 只存行、读卡、渲染。

卡里只有这个项目自己的东西: 品类/人群、背景、策略方向、可说的事实(带原话)、红线→换成、
3–4 个内容方向、这个项目的不同、调性、资料没写的。不借别的客户的内容。

## 流程(简化三省六部)

| 步 | 谁 | 做什么 |
|---|---|---|
| S0 | 代码 | 去控制字符(含零宽、方向覆盖)、切段、每段围栏成 `[USER_INPUT S#]`; 不足 300 字不调模型, 出「资料没写的」清单 + 品类 + 基线红线 |
| 太子 | 廉价异厂家档(`CHEAP_MODEL`) | 分拣事实 / 说法 / 策略 / 客户禁区 / 人群 / 调性 / 矛盾 / 缺口, 每条带资料原话; 事实最多 12 条(写作台只认 F1–F12) |
| D1 | 代码 | 见下「D1」 |
| 中书 | 主力 Kimi 档(`PRIMARY_MODEL`, 关 thinking) | 只用核过的条目写卡, 兼礼部(调性)、户部(用词)、刑部(红线 + 换成)、吏部(人群)、兵部(只留「不点名贬低」) |
| D2 | 代码 | 见下「D2」 |
| 门下 | 长上下文判断档(`LONGCTX_JUDGE_MODEL`, 异厂家) | approve / revise(≤8 条, hard / soft); 有 hard 就修订, 只有 soft 按 approve |
| 修订 | 主力 Kimi 档 | 只一次; 再过 D2; 门下点名的那一项还在的(按内容认)从卡上拿掉, 记进 `review.unresolved` |

平常 3 次调用, 最多 4 次。补调只有三种, 每一次都单独记进 `run.stages`(一请求一行):
JSON 坏了 / 门下判词读不懂 → 重调一次(从不修补); 内容过滤 → 换另一家一次;
瞬时错误(超时 / 5xx / 限流)→ 同一家最多再试两次(2 秒、4 秒退避, 停机时立刻停)。

### D1(太子之后)

- quote 必须能在**某一段**资料里找到(不许跨段拼)。比对键抹平空白、标点和全半角, 但**保留**数字和
  改了就变意思的符号: 小数点、`% ‰ < > ≤ ≥ ± + × = °`、货币符号、正负号与范围号、数字之间的 `, : /`。
  「15mg」核不出「1.5mg」,「<1%」核不出「>1%」,「0.5%」核不出「0.5‰」。
- 核上以后, 卡上存的是**资料里那一段原文**(空白规范成一个空格, 两头带上成对的括号 / 引号), 不是模型抄的样子。
- ≥6 字、≤120 字、不带省略号; 紧挨在前面的不是否定词(「不能治愈」不许截成「能治愈」;「特别好喝」截成「好喝」不算)。
- 摘录文字里的数字必须在它自己的 quote 里; 文字要被 quote 撑得住(字二元组 ≥60% 出现在 quote 里,
  且不能连着加出 3 个以上 quote 里没有的字); 命中注入正则的整条丢。
- 定品类: TV 映射 > 品牌表(`hints` 列)> 模型猜的(在词表里)> 其他。落到「其他」时 `basis` 记 `model`
  (写作台只认 map / brand / model; 对「其他」它本来就不往外发品类)。

### D2(中书之后; 修订之后再跑一次)

- schema / 词表 / 字数上限; 事实 id 必须是核过的。
- 事实文字: 数字必须在**它自己的** quote 里(本仓的整串规则 + 写作台的「每段纯数字是 quote 原文的子串」两条都要过),
  文字要被它自己那条核过的摘录撑得住, 否则整条丢。事实的 quote 一律用 D1 核过的原文。
- 其余文字(背景、方向、人群、调性、资料没写的): 每串数字必须出现在**卡上事实**的 quote 里(写作台
  `deskcore/context.py` 的同一条规则), 不然删掉那一分句(列表项整条丢)。客户红线的数字必须在核过的原话里。
- 别家品牌换成「某品牌」。
- 红线 ≤ 8 条: 基线按优先级(头一个受监管品类 → AD-09 → 其余品类 → AD-13; 几个药械品类共用的同一条底线只留一条),
  给客户 / 宣称红线留 3 个位置(客户有这么多条时)。优先级最高的 5 条基线一定上卡。
- 必带部分压进写作台的渲染预算: full(品类/人群 + 全部事实 + 全部红线)≤ 1200 − 30 字、
  compact(品类/人群 + 全部红线)≤ 500 − 30 字。超了先删排在最后的事实, 再删排在最后的客户红线; 基线不删。
  这是写作台 `HEADER` / `_sections` 的复刻(`checks.must_render_lengths`), 那边改了格式要同步。

### 门下的硬伤怎么落地

修订后按**内容**找门下点名的那一项(事实按 id + 字段, 其余按那一项的文字), 不按下标:
修订删了前面的项、下标挪了, 照样认得出。还在 = 没改好 → 拿掉。适用于所有路径:
列表项(事实 / 红线 / 方向 / 人群标签 / 触发点 / 调性用词 / 别用 / 资料没写的)、整个列表、
单值字段(背景 / 方向 / 不同 / 人群 who / 调性 voice / 口吻 stance)、`audience` / `tone` 整段、品类(模型猜的 → 其他)。
拿不掉的只有两种, 设计如此: 基线红线(`why: baseline`)、来自 TV 映射 / 品牌表的品类(`why: authoritative`)。
门下拿掉了方向时, 剩下的方向数照收(写作台不要求下限)。

## 失败类别(`error_class`)

`invalid_json` · `content_filter` · `balance` · `auth` · `not_configured` · `timeout` ·
`vendor_error` · `bad_request` · `budget` · `invalid_card` · `stale` · `attempts` · `internal` · `stopping` · `superseded`。
`timeout` / `vendor_error` / `internal` / `stopping` 在 attempts 没满时放回 pending, 其余直接 failed;
同项目已经有更新的一版时不放回, 标 `superseded`。不合格的卡(含写作台契约不收的)永远不落 ready。

## 开关(只配 worker)

| 变量 | 默认 | 说明 |
|---|---|---|
| `CONTEXT_JOBS` | 不起 | `1` 才起线程 |
| `CONTEXT_MONTHLY_JOB_CAP` | 40 | 北京时间自然月的认领次数上限(含退还的那几次, 从严); 到了就不认领, 行留在 pending。设 `0` = 急停 |
| `CONTEXT_MAX_WEIGHTED_TOKENS` | 145000 | 单次构建上限, 加权 = 输入 + 4.2 × 输出; 每一次请求都计入(重试的照算, 客户端超时按「输入估算 + 输出上限」最坏情况扣)。Kimi 档官方价、汇率 7.2 时 ≈ ¥0.99 |
| `CONTEXT_POLL_SECONDS` | 30 | 轮询间隔 |
| `CONTEXT_STALE_MINUTES` | 20 | building 行心跳停多久算僵尸 |
| `CONTEXT_MAX_ATTEMPTS` | 2 | 每行最多认领几次。停机打断(`stopping`)和认领被收回后行又回到 pending 的那几次退还, 记在 `run.refunded`; 连退还在内最多 `CONTEXT_MAX_ATTEMPTS + 2` 次 |
| `CONTEXT_DEBOUNCE_SECONDS` | 90 | pending 行静置多久才认领(和写作台的 `claimable_at` 取晚的那个) |
| `CONTEXT_CALL_TIMEOUT_SECONDS` | 420 | 单次请求超时(墙钟上限再 +60) |
| `CONTEXT_KIMI_THINKING` | `disabled` | `omit` = 不发 thinking 字段; 端点不认 `disabled` 时进程内自动退回 `omit` |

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
- `claimable_at`(024 有)参与防抖; `not_before` / `updated_at` 有也用。
- `hints` 列(jsonb `{"tv": 品类, "basis": "map"|"brand"}`)024 **还没有**: 没有它, 品类的「品牌表」这一档
  (写作台 `priors.EXT_CATEGORY_BY_PROJECT` → TV 别名)就拿不到, 只剩 TV 映射和模型猜的。本仓不能放客户的品牌表。
- 卡片契约与写作台 `deskcore/context.py validate` 一致(`checks.validate_card` 照它整套核一遍):
  `category.basis ∈ map|brand|model`、事实 id F1–F12、红线 ≤ 8、事实数字在自己的 quote 里、
  其余数字在卡上事实的 quote 里、控制字符、整卡 ≤ 8000 字、必带部分在 full / compact 预算里。
  基线红线额外带 `ref`(写作台不查红线里多出来的键); `meta.mode` = `full` | `thin`。
- `review.unresolved` 只是记录: 门下点名、修订后还在的都已经从卡上拿掉了, 写作台渲染时不用再跳。
- `rendered` 列本仓不写, 由 deskcore 渲染。
