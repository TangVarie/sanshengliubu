"""背景卡: 数旁边的符号(比较号 / 正负号 / % ‰)不许改。全部合成数据(虚构品牌)。

「产品的含糖量<1%」改成「产品的含糖量>1%」: 数字串「1」和带单位的量 (1, %) 都还在出处里, 字二元组也只差一个字,
原来的闸门(D1、D2、validate_card(materials=…))都放过去。现在核每个阿拉伯数字串旁边的符号: 前面的比较号 / ±
(可以隔空白和货币号)、负号, 后面的 % ‰ ‱, 同一个数在出处里要有一处对得上; 一边有比较号、另一边没有时, 没有的那边
要用同方向的常见说法(「<1%」→「低于1%」)。两边都没有符号时文字的说法不比, 交给门下复核。
"""

from __future__ import annotations

import copy
import json

import pytest

from context_card import checks
from ctx_fakes import FakeLLM
from test_context_card import (MATERIALS, TAIZI_OK, _desk_ok, _ids, _verified_facts, draft_ok, make_env,
                               make_runner, row, script)

SUGAR_QUOTE = "产品的含糖量<1%，适合日常饮用"
SUGAR_MAT = MATERIALS + "十、营养：" + SUGAR_QUOTE + "。\n"
FLIPPED = "产品的含糖量>1%，适合日常饮用"


def _taizi_with_sugar(claim: str) -> dict:
    t = copy.deepcopy(TAIZI_OK)
    t["facts"].append({"claim": claim, "quote": SUGAR_QUOTE, "src": "S1"})      # 核上的是第 5 条 → F5
    return t


def _draft_with_f5(text: str) -> dict:
    d = draft_ok()
    d["facts"].append({"id": "F5", "text": text, "sayable": "yes"})
    return d


# ── 逐条: 同一个数, 旁边的符号不一样就核不上 ────────────────────────
@pytest.mark.parametrize("quote, text", [
    ("产品的含糖量<1%", "产品的含糖量>1%"),
    ("产品的含糖量＜1％", "产品的含糖量＞1％"),                 # 全角写法
    ("产品的含糖量≤1%", "产品的含糖量≥1%"),
    ("含糖量⩽1%", "含糖量⩾1%"),
    ("产品的含糖量 < 1%", "产品的含糖量 > 1%"),                # 符号和数之间有空格
    ("本品到手价<¥20一组", "本品到手价>¥20一组"),              # 隔着货币号
    ("产品的含糖量<1%", "产品的含糖量1%"),                     # 去掉了比较号
    ("产品的含糖量<1%", "产品的含糖量超过1%"),                 # 换成了反方向的说法
    ("每日最多2粒", "每日≥2粒"),                               # 文字换成了反方向的符号
    ("含糖量小于等于1%", "含糖量>1%"),
    ("误差±0.5%", "误差0.5%"),
    ("误差+/-5%", "误差-5%"),
    ("冷冻至-5℃保存", "冷冻至5℃保存"),                       # 去掉了负号
    ("同比-5%", "同比5%"),
    ("2023年同比-12%，降幅收窄", "2023年同比12%，降幅收窄"),     # 「年同比」不是范围的单位: 是负号
    ("北京1月气温-5℃左右", "北京1月气温5℃左右"),
    ("气温–5℃时口感最佳", "气温5℃时口感最佳"),                   # en dash 当负号
    ("Q3 -5%", "Q3 5%"),                                       # 前面是空白: 负号
    ("含量1%", "含量1‰"),                                      # 百分号换成千分号
    ("复购率35%", "复购率达35"),                               # 去掉了百分号
])
def test_changed_number_marks_are_unsupported(quote, text):
    assert checks.unsupported_numbers(text, [quote], strict=True)
    assert checks.unsupported_numbers(text, [quote])                          # 其余文字按卡上事实的出处核, 同一条规则


@pytest.mark.parametrize("quote, text", [
    ("产品的含糖量<1%", "产品的含糖量低于1%"),                 # 有符号的一边换成同方向的说法
    ("产品的含糖量<1%", "产品的含糖量不到1%"),
    ("产品的含糖量<1%", "产品的含糖量1%以下"),
    ("产品的含糖量<1%", "产品的含糖量＜1％"),
    ("产品的含糖量 < 1%", "产品的含糖量<1%"),
    ("每日≤2粒", "每日不超过2粒"),
    ("每日≤2粒", "每日不宜超过2粒"),                           # 否定在前: 同方向
    ("含糖量小于等于1%", "含糖量≤1%"),
    ("含糖量⩽1%", "含糖量≤1%"),
    ("适合18岁以上人群", "适合不低于18岁的人群"),
    ("冷冻至-5℃保存", "冷冻至−5℃保存"),                     # 负号的另一种写法
    ("同比+5%", "同比5%"),                                     # 「+」不算
    ("每天1-2瓶", "每天1~2瓶"),                                # 两个数之间的是范围号, 不是负号
    ("连喝3天-5天", "连喝3到5天"),                             # 数 + 同一个单位之间也是范围号
    ("每天喝1%~2%的量就够", "每天喝1~2%的量就够"),             # 前一个数跟着后一个数的 %
    ("每天喝1%-2%的量", "每天喝1-2%的量"),
    ("活动时间：11月25日-12月7日", "活动时间11月25日至12月7日"), # 两头是日期单位: 范围
    ("活动时间：11月25日–12月7日", "活动时间11月25日至12月7日"),
    ("投放周期2025年12月-2026年1月", "投放周期2025年12月至2026年1月"),
    ("保质期3个月-1年", "保质期3个月到1年"),
    ("见效周期2周-1个月", "见效周期2周到1个月"),
    ("营业时间9:00-18:00", "营业时间9:00到18:00"),
    ("维生素B-12含量充足", "维生素B-12含量充足"),
    ("通勤友好——3秒拧开即喝", "通勤友好，3秒拧开即喝"),          # 破折号不是负号
    ("目标人群——25-35岁的一线城市女性", "目标人群为25-35岁的一线城市女性"),
    ("首发价19.9元一组（6瓶）", "首发价19.9元一组6瓶"),
    # 两边都没有符号: 文字的说法不比(换同义词、去掉前后的词都不算)
    ("续航提高30%", "续航提升30%"),
    ("糖分降低30%", "糖分下降30%"),
    ("最高50%", "高达50%"),
    ("最低3天", "至少3天"),
    ("下单后48小时内发货", "下单后48小时以内发货"),
    ("全场满99元包邮", "99元以上包邮"),
    ("目前已覆盖全国30个城市", "已覆盖全国30个城市"),
    ("2026年12月在国内正式上市，首发价199元", "2026年12月上市，首发价199元"),
    ("今年双11大促期间旗舰店销量同比增长120%", "双11期间旗舰店销量同比增长120%"),
    ("其中35岁以下占比60%", "60%为35岁以下"),
])
def test_same_number_marks_are_supported(quote, text):
    assert not checks.unsupported_numbers(text, [quote], strict=True)
    assert not checks.unsupported_numbers(text, [quote])


def test_wording_directions_are_left_to_the_review():
    """文字说的方向(两边都没有符号)这道闸不猜: 词表补不全、补了又误删正常的改写(12-02 两轮复审)。这类改动交给门下复核。"""
    for quote, text in [("产品的含糖量低于1%", "产品的含糖量高于1%"), ("每天不超过2瓶", "每天超过2瓶"),
                        ("热量比普通可乐低30%", "热量比普通可乐高30%")]:
        assert not checks.unsupported_numbers(text, [quote], strict=True)


def test_a_marks_window_stays_inside_its_clause():
    """一个数旁边的符号只在它自己那一分句里找, 和 drop_clauses 一句一句删时看到的一样(复审 12-02: 跨行的词让整卡判不合格)。"""
    text = "首发只在品牌旗舰店卖，价位略高\n250ml一瓶，常温保存"
    assert not checks.unsupported_numbers(text, ["250ml一瓶，常温保存"])
    assert checks.drop_clauses(text, lambda c: checks.unsupported_numbers(c, ["250ml一瓶，常温保存"])) == text
    # 下一行开头的「以下」不是这个数的说法:「≤2粒」写成「2粒」照样核不上
    assert checks.unsupported_numbers("每日2粒\n以下是用法", ["每日≤2粒"])
    assert not checks.unsupported_numbers("每日2粒以下", ["每日≤2粒"])


# ── D1: 摘录文字不许改出处里的方向 ────────────────────────────────────
def test_d1_drops_claim_that_flips_its_quotes_comparison_sign():
    raw = {"facts": [{"claim": FLIPPED, "quote": SUGAR_QUOTE},
                     {"claim": "产品的含糖量低于1%，适合日常饮用", "quote": SUGAR_QUOTE}]}
    v, counts = checks.apply_d1(raw, checks.MaterialIndex([SUGAR_MAT]))
    assert [f["text"] for f in v["facts"]] == ["产品的含糖量低于1%，适合日常饮用"] and counts == {"digits": 1}


# ── D2 + validate_card(materials=…): 事实文字不许改它自己出处里的方向 ──
def test_fact_text_that_flips_its_quotes_comparison_sign_never_reaches_ready():
    db = make_env(SUGAR_MAT)
    llm = FakeLLM(script(taizi=[_taizi_with_sugar(SUGAR_QUOTE)], zhongshu=[_draft_with_f5(FLIPPED)]))
    assert make_runner(db, llm).tick() == "ready"
    r = row(db)
    assert "F5" not in _ids(r["card"]) and r["run"]["dropped"]["d2_fact_digits"] == 1
    assert ">1%" not in json.dumps(r["card"], ensure_ascii=False) and _desk_ok(r)


def test_validate_card_rejects_a_flipped_comparison_sign():
    db = make_env(SUGAR_MAT)
    llm = FakeLLM(script(taizi=[_taizi_with_sugar(SUGAR_QUOTE)],
                         zhongshu=[_draft_with_f5("产品的含糖量低于1%，适合日常饮用")]))   # 换了说法, 方向没变
    assert make_runner(db, llm).tick() == "ready"
    good = row(db)["card"]
    assert "F5" in _ids(good) and _desk_ok(row(db))
    refs = ["AD-09", "AD-13"]
    assert checks.validate_card(good, baseline_refs=refs, materials=SUGAR_MAT) == []
    i = _ids(good).index("F5")

    def bad(mutate):
        c = copy.deepcopy(good)
        mutate(c)
        return checks.validate_card(c, baseline_refs=refs, materials=SUGAR_MAT)

    assert "facts.digits" in bad(lambda c: c["facts"][i].update(text=FLIPPED))
    assert "digits" in bad(lambda c: c.update(background="产品的含糖量>1%，适合日常饮用。"))
    assert bad(lambda c: c.update(background="产品的含糖量低于1%，适合日常饮用。")) == []


# ── 其余文字(背景、人群…): 按卡上事实的出处核, 方向也要一样 ──────────
def test_free_text_that_flips_a_fact_quotes_direction_is_dropped():
    verified = _verified_facts(("产品的含糖量<1%，适合日常饮用", SUGAR_QUOTE))
    draft = {"facts": [{"id": "F1", "text": "产品的含糖量<1%，适合日常饮用", "sayable": "yes"}],
             "background": "产品的含糖量>1%。口感清爽，适合日常饮用。",
             "audience": {"triggers": ["在意含糖量低于1%的人", "在意含糖量高于1%的人"]}}
    card, counts = checks.apply_d2(draft, verified=verified, category=("食品饮料", "model"),
                                   baseline=checks.baseline_lines([]), brands=[], mode="partial")
    assert _ids(card) == ["F1"] and card["background"] == "口感清爽，适合日常饮用。"
    assert card["audience"]["triggers"] == ["在意含糖量低于1%的人"] and counts["digits"] == 2
