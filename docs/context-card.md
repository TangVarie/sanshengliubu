# 项目背景卡(context_card/)

写作台(autowriter 仓的 deskcore)给新项目收一份团队贴的资料(brief / 产品资料 / 策略方向),
原样存进 `autowriter.project_context`(一版一行, status=pending)。本仓 worker 里的一条独立线程
把它做成 `ctx_card_v1` 背景卡写回去。deskcore 自己始终不调模型, 只存行、读卡、渲染。

卡里只有这个项目自己的东西: 品类/人群、背景、策略方向、可说的事实(带原话)、红线→换成、
3–4 个内容方向、这个项目的不同、调性、资料没写的。不借别的客户的内容。

## 流程(简化三省六部)

| 步 | 谁 | 做什么 |
|---|---|---|
| S0 | 代码 | 去控制字符、切段、每段围栏成 `[USER_INPUT S#]`; 不足 300 字不调模型, 出「资料没写的」清单 + 品类 + 基线红线 |
| 太子 | 廉价异厂家档(`CHEAP_MODEL`) | 分拣事实 / 说法 / 策略 / 客户禁区 / 人群 / 调性 / 矛盾 / 缺口, 每条带资料原话 |
| D1 | 代码 | 原话必须是资料(NFKC 比对键)的子串, ≥6 字, 不带省略号; 摘录里的数字必须在自己的原话里; 注入正则命中整条丢; 定品类: TV 映射 > 品牌表(deskcore 给的 hint)> 模型猜的(在词表里)> 其他 |
| 中书 | 主力 Kimi 档(`PRIMARY_MODEL`, 关 thinking) | 只用核过的条目写卡, 兼礼部(调性)、户部(用词)、刑部(红线 + 换成)、吏部(人群)、兵部(只留「不点名贬低」) |
| D2 | 代码 | schema / 词表 / 字数; 事实 id 必须存在; 每串数字必须出现在保留的原话或基线里; 别家品牌换「某品牌」; 基线红线缺的补上 |
| 门下 | 长上下文判断档(`LONGCTX_JUDGE_MODEL`, 异厂家) | approve / revise(≤8 条, hard / soft); 只有 soft 的 revise 按 approve |
| 修订 | 主力 Kimi 档 | 只一次; 再过 D2; 没改好的硬伤从卡上拿掉, 记进 `review.unresolved` |

平常 3 次调用, 最多 4 次。补调只有两种: JSON 坏了重调一次(从不修补), 内容过滤换另一家一次。

## 失败类别(`error_class`)

`invalid_json` · `content_filter` · `balance` · `auth` · `not_configured` · `timeout` ·
`vendor_error` · `bad_request` · `budget` · `invalid_card` · `stale` · `attempts` · `internal` · `stopping`。
`timeout` / `vendor_error` / `internal` / `stopping` 在 attempts 没满时放回 pending, 其余直接 failed。
不合格的卡永远不落 ready。

## 开关(只配 worker)

| 变量 | 默认 | 说明 |
|---|---|---|
| `CONTEXT_JOBS` | 不起 | `1` 才起线程 |
| `CONTEXT_MONTHLY_JOB_CAP` | 40 | 北京时间自然月的认领次数上限; 到了就不认领, 行留在 pending。设 `0` = 急停 |
| `CONTEXT_MAX_WEIGHTED_TOKENS` | 150000 | 单次构建上限, 加权 = 输入 + 4.2 × 输出; 超了立即 failed(budget) |
| `CONTEXT_POLL_SECONDS` | 30 | 轮询间隔 |
| `CONTEXT_STALE_MINUTES` | 20 | building 行心跳停多久算僵尸 |
| `CONTEXT_MAX_ATTEMPTS` | 2 | 每行最多认领几次 |
| `CONTEXT_DEBOUNCE_SECONDS` | 90 | pending 行静置多久才认领(多段粘贴合并) |
| `CONTEXT_CALL_TIMEOUT_SECONDS` | 420 | 单次请求超时(墙钟上限再 +60) |
| `CONTEXT_KIMI_THINKING` | `disabled` | `omit` = 不发 thinking 字段; 端点不认 `disabled` 时进程内自动退回 `omit` |

## 数据边界

- 资料与卡只在 `autowriter.project_context`。本线程另建两个绑定 schema 的 Supabase 客户端
  (autowriter 读写、truth_vault 只读), 不碰主循环的客户端, 从不写 `public.*`。
- 日志与 `run` jsonb 只有: 8 位 id 前缀、版本、状态、模型、token、耗时、`cost_usd`、计数、失败类别。
  厂商报错正文不记(可能回显请求内容)。
- `redlines.json` 只有《广告法》通用条文, 不含任何客户文字; 改动要过 owner(或法务)。

## 依赖写作台那边的约定

- 表与列见 `context_card/store.py` 顶部注释(迁移 024 在写作台仓, owner 执行)。
- deskcore 往 building 行合并新资料时把 status 改回 pending, 这一单的写回就落空, 下一轮重做。
- 可选列 `hints`(jsonb `{"tv": 品类, "basis": "map"|"brand"}`)、`not_before` / `updated_at`
  有就用, 没有不报错。
- 卡里新增的两个约定字段: `category.basis` 可为 `none`(落到「其他」), 基线红线带 `ref`;
  `meta.mode=thin` 的卡允许没有事实和方向。`rendered` 列本仓不写, 由 deskcore 渲染。
