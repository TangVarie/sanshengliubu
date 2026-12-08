"""写作台 deskcore/vocab.py 的垫片: 只给 context.py 用到的两个闭集。

写作台的这两份来自它 vendor 的 TV 受控词表 v0.2; 本仓的品类同一份在 pipeline.config(tests/test_jev_shadow.py 钉着),
人群是同一词表的 target_audience(11 个, 含「通用」)。卡上的人群标签不用「通用」(context.py 自己去掉)。
"""

from pipeline.config import JUDGE_TV_CATEGORIES

CATEGORIES: tuple[str, ...] = tuple(JUDGE_TV_CATEGORIES)
TARGET_AUDIENCES: tuple[str, ...] = (
    "年轻女性", "中年女性", "银发女性", "年轻男性", "中年男性", "银发男性",
    "学生党", "宝妈", "伴侣家人", "病患家属", "通用",
)
