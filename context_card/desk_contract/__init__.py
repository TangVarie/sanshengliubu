"""写作台的卡片契约: deskcore/context.py 的原样副本(vendored)。

``context.py`` 是写作台仓(autowriter)``deskcore/context.py`` 在提交 ``AW_COMMIT`` 时的**逐字节**副本,
sha256 = ``CONTEXT_SHA256``(tests/test_context_card.py 钉着, 改一个字节就红)。它是纯函数(不连库、不联网、
不调模型), 只 import 同目录的 ``vocab``: 这里的 ``vocab.py`` 是一个垫片, 品类取本仓
``pipeline.config.JUDGE_TV_CATEGORIES``、人群取 TV 受控词表 v0.2 的 target_audience, 与写作台 vendor 的词表同值。

为什么要副本: 背景卡落 ready 的前提是写作台自己的 ``validate(card, materials=这一版资料)`` 返回空 ——
写作台不收的卡, 这边也不落 ready(fail closed, 记 invalid_card); 渲染预算也用写作台自己的 ``_assemble`` 量。
手抄的复刻会漂: 12-01 那一版照 aw a5be0b8 抄, 写作台下一个提交就改了精简版必带的事实、数字闸、出处核对和元指令判定,
这边落 ready 的卡写作台不渲染, 还把这个项目上一张能用的卡也挡住了。

写作台改 context.py(validate / render / HEADER / _sections)时: 把新的 context.py 原样拷过来, 改 ``AW_COMMIT`` 和
``CONTEXT_SHA256``, 跑 tests/test_context_card.py。不要在这里手改 context.py。

``knowledge.py`` 同理: 写作台 ``deskcore/knowledge.py``(行业知识库, D-238)在 ``KNOWLEDGE_AW_COMMIT`` 时的逐字节副本,
sha256 = ``KNOWLEDGE_SHA256``(tests/test_knowledge_draft.py 钉着)。知识起草(knowledge_draft)用它的
``read_pack`` / ``read_entries`` / ``validate_entry`` / ``add_drafts`` —— 写作台不收的条目这边也不交, 写库也走写作台自己的那一份
(只新增待核、不碰包头和已有条目)。它只 import 同目录的 ``context``(借控制字符和元指令两道检查)。
"""

from context_card.desk_contract import context

AW_COMMIT = "40c9bf6"
CONTEXT_SHA256 = "ce0c4484280ec0b4cc9d8fdd135813f16bf874b58991117b71875be6aa77acad"
# aw#229 的提交(还没合并; 合并后换成合并进 claude/xhs-content-workstation-BSEuH 的那个提交, 字节不变 sha 不用改)
KNOWLEDGE_AW_COMMIT = "e06c635"
KNOWLEDGE_SHA256 = "8cdb292e14afe24e05473f6d3f2eee863b76b2ddc9a27cd7de9abde7ef7ed219"

__all__ = ["context", "AW_COMMIT", "CONTEXT_SHA256", "KNOWLEDGE_AW_COMMIT", "KNOWLEDGE_SHA256"]
