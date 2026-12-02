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
"""

from context_card.desk_contract import context

AW_COMMIT = "a13e038"
CONTEXT_SHA256 = "6dd707f2e087af963d00650379e93f345d61896e196ad3df75a64e355cf61780"

__all__ = ["context", "AW_COMMIT", "CONTEXT_SHA256"]
