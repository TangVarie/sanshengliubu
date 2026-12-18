# 三省六部仓交接（2026-12-13 起）

> 这个仓是扶摇ROC 系统五个仓之一，只跑背景卡 worker。系统总说明、1.0 审查结论、已知限制和等 owner 拍板的事见 truth-vault 的 [docs/roc-1.0-release.md](https://github.com/TangVarie/truth-vault/blob/main/docs/roc-1.0-release.md)；待办只有一份，在 TV 的 `OPEN-ITEMS.md`，决定在 TV 的 `DECISIONS.md`。

**一句话**：这个仓现在在用的只有一件事——worker 里的「项目背景卡」线程：运营面板传的方向、知识文件 → 写作台存字 → 这里整理成背景卡 → 写作台给写手（owner 打开带卡以后）。老的提示词工具（`app.py`、`pages/` 和 `pipeline/` 里的流水线）10-26 以后没人用，停着；写作台从来不读它的产出。为什么还留着这个仓、两件事怎么分，见 truth-vault `DECISIONS.md` D-217 第 1 条。

**别整个删 `pipeline/`**：背景卡和 worker 还在用里面几样——`pipeline/config.py`（档位常量、价目表、品类词表 `JUDGE_TV_CATEGORIES`、`VERSION`、`RUN_STALE_SECONDS`）、`pipeline/agents/__init__.py`（`init_api_config`；没配中转时的路由 `get_client_for_model` / `_model_vendor`。它在模块顶层 `import streamlit`，所以 requirements 里的 streamlit、为它钉的 starlette 也还得装）、`pipeline/agents/kimi_client.py`（`_extract_json`）、`pipeline/llm_retry.py`（`_is_transient`）、`pipeline/logger_utils.py`（`mask_secrets`、日志脱敏），以及 `db/supabase_client.py`、`utils/secrets_compat.py`（worker 的库客户端、取密钥）。另外 worker 主循环本身还是老流水线的队列：每一轮都调 `_try_dispatch_one`，它在 try 外面 import `pipeline/orchestrator.py`，连带把整套老流水线（agents、各阶段）都 import 进来——只留上面这些文件，主循环第一轮就 ImportError，main 崩掉，背景卡线程跟着停。`init_api_config` 在 MOONSHOT / DEEPSEEK 钥匙一个都没配（也没有 Vertex、claude_relay_presets）时会抛，main 现在只记一条 warning 照常起背景卡线程。要清理的顺序：先把 worker 的老队列主循环（`_try_dispatch_one`、`_requeue_zombies`）和 `init_api_config` 调用拆掉或关掉，再把上面这些挪进 `context_card/`（现有 `_extract_json` 的测试在 `tests/test_failure_recovery.py`，一起迁），最后给 worker 单独一份 requirements——放在 1.0 之后。

## 12-18 新增：知识起草线程（默认关）

worker 里多了第二条认领线程 `knowledge_draft`（`KNOWLEDGE_DRAFT_JOBS=1` 才起，和背景卡线程、老主循环都互不相干）：认领写作台 `autowriter.knowledge_draft_jobs`（aw 迁移 030）里运营在面板上下的单子，先用面板采的小红书摘要定题，再用**模型自带的网页搜索**逐题查权威出处，给行业知识包起草**待核**条目（经写作台自己的 `knowledge.add_drafts`，只新增、不改已有的、不碰包头）。出处必须是那一次真搜到的链接，帖子站不算。运营在面板上核过才给写手。说明、变量、上线顺序和失败类别见 `docs/knowledge-draft.md`。

- 上线前先探一次：worker 设 `KNOWLEDGE_DRAFT_PROBE_ON_START=1`，看启动日志里那段 JSON，`ok_searches` 大于 0 才开（看完删掉这个变量）。12-18 探过背景卡那个中转：搜了 0 次，它不跑模型自带的搜索；所以起草用自己的钥匙 `KNOWLEDGE_DRAFT_API_KEY`（默认官方 API，价按官方价），见 `docs/knowledge-draft.md`。
- 写作台 `deskcore/knowledge.py` 的逐字节副本在 `context_card/desk_contract/knowledge.py`，sha 钉在同目录 `__init__.py`；写作台改了就原样拷过来改 sha，别手改。
- 预算：一单 `KNOWLEDGE_DRAFT_JOB_USD`（默认 10 美元）、一个月 `KNOWLEDGE_DRAFT_MONTHLY_USD`（默认 60 美元）。急停：把 `KNOWLEDGE_DRAFT_JOBS` 去掉重部署（排队的单子留着，开回来接着做）。

## 线上跑着什么

- Railway 一个 worker 服务：老工具的主循环（空转）+ 背景卡线程（`CONTEXT_JOBS=1` 才起）。**合到 main 就自动部署**。
- 背景卡用的模型全部走 owner 给的中转端口（12-14 起，worker 变量 `CONTEXT_LLM_BASE_URL` + `CONTEXT_LLM_API_KEY`，两个都配了才走）：两个模型，思考档管太子、门下，写作档管中书、修订，一步不通换另一档一次（`context_card/settings.py`，可用 `CONTEXT_MODEL_THINK` / `CONTEXT_MODEL_WRITE` 换，见 `docs/context-card.md`「中转端口」）。不再调 Kimi、DeepSeek。
- 背景卡的数据只在 Supabase `autowriter.project_context`（一版资料一行，卡写回同一行）；背景卡线程另外只读 `truth_vault`，不碰老工具的 `public.*` 表。
- truth-vault 夜跑每晚还往老工具的参考表推爆帖（TV 通道 1）；12-14 以后在 TV 那边停掉「推」这一步（D-217 第 3 条），这个仓不用改。

## 每天怎么看

- 运营面板每个项目「背景卡」那一句就是状态；没整理成时那句话是按这里写回的 `error_class` 翻成人话的（linkcheck `xhsearch/ops_view.py` 的 `FAIL_WHY`）。
- 只读查最近几版：`begin read only; select status, error_class, version, created_at from autowriter.project_context order by created_at desc limit 10; rollback;`
- worker 启动日志有一行写着月上限、单版上限、哪几步开思考、各步输出上限（`cap=… · max_weighted=… · thinking=… · think=… · max_tokens=… · route=… · models=…`），改了变量重部署后看这一行对不对：`route=relay` 才是走中转。

## 碰到了怎么办

| 看到 | 原因 | 怎么办 |
|---|---|---|
| 运营面板说「从 时:分 起还在整理，比平时久」 | 月上限到了（`CONTEXT_MONTHLY_JOB_CAP`，默认 100），或者线程没起 / 卡住 | 看 worker 日志有没有在认领；月上限到了等下个月（北京时间）或调高变量重部署 |
| `truncated` | 模型写到这一步的输出上限 | 调高 `context_card/settings.py` 里那一步的输出上限（见 `docs/context-card.md`「流程」表和下面「思考」那段），部署后让运营在那份文件那一行点「重新交给写作台」（不用重新上传） |
| `budget` | 一版资料合起来超过单版上限（`CONTEXT_MAX_WEIGHTED_TOKENS`，默认约 ¥5） | 调高变量重部署（单版、每月上限放宽要 owner 点头，D-193 / 12-13 owner「别设太紧」），再让运营在那一行点「重新交给写作台」 |
| `balance` / `auth` / `not_configured` | 中转额度用完、钥匙过期 / 填错，或没配 | 在中转站后台看额度和钥匙；换钥匙就改 worker 的 `CONTEXT_LLM_API_KEY` 重部署；修好后让运营在文件那一行点「重新交给写作台」 |
| `vendor_error` / `bad_request` / `timeout` 连着出 | 两档模型都不通（中转站上那个模型下线、一直报错或挂起） | 带钥匙 GET 中转 `/v1/models` 看还有哪些模型，把 `CONTEXT_MODEL_THINK` / `CONTEXT_MODEL_WRITE` 换成别的重部署（换上去的模型不在 `context_card/settings.py` 的 `PRICE_PER_M` 里时，要先加一行价再发版，只改变量会让每一版都以 `budget` 停下；启动日志会警告）；失败那一行 `run.stages` 里有 `status`（HTTP 状态码） |
| 要马上停 | — | `CONTEXT_MONTHLY_JOB_CAP=0`（急停，行留在 pending，改回来接着整理） |

**没整理成的那一版不会自己重来**：`truncated`、`budget`、账户问题这些都直接记 `failed`，worker 只认领 `pending`。修好以后要运营在运营面板那份文件那一行点「重新交给写作台」：写作台看到最新一版是 failed，会把同一份资料开成新的一版（算 1 次额度）；最新一版还在整理或已经整理好时，再点只回「之前传过，没有重复整理」。月上限到了的不一样：那些行还是 `pending`，调高上限或到下个月会接着整理，不用点。

## 合并之前

worker 合并即部署，部署会打断正在整理的那一版（这次认领退还，过一会儿自己重来；已经花掉的照记）。合之前看一眼 worker 日志，背景卡线程手上没有在整理的行再合。

PR 上有 GitHub Actions 跑全部测试（`.github/workflows/tests.yml`：背景卡、写作台契约副本的 sha256 钉子、老流水线的测试；离线跑，不用密钥）。红了别合。

## 先读

1. `docs/context-card.md`：流程、开关（全部变量和默认值）、失败类别、数据边界、写作台契约的副本。
2. truth-vault `DECISIONS.md`：D-193（owner 批背景卡）、D-217（为什么还有三省六部）、D-218（12-13 截断的原因和修法）。
3. 写作台那边的约定：autowriter 仓 `deskcore/context.py`（改了要把副本重新拷过来，见 `docs/context-card.md`「写作台契约的副本」）。
