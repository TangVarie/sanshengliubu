"""背景卡: 数旁边的符号(比较号 / 正负号 / % ‰)不许改。全部合成数据(虚构品牌)。

「产品的含糖量<1%」改成「产品的含糖量>1%」: 数字串「1」和带单位的量 (1, %) 都还在出处里, 字二元组也只差一个字,
原来的闸门(D1、D2、validate_card(materials=…))都放过去。现在核每个阿拉伯数字串旁边的符号, 只在明摆着对不上时拒:
文字写了比较号, 出处要有同方向的号或收录的说法; 两边都是收录的说法而方向相反也拒; 负号(只认 % ‰ ° 度 前面的)要两边都是负的
(负号或「下降 / 减 / 零下」); % ‰ ‱ 要一样。出处有号、文字没写只是少说了, 不拒; 没收录的说法交给门下复核。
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


# ── 逐条: 同一个数, 旁边的符号明摆着对不上就核不上 ──────────────────
@pytest.mark.parametrize("quote, text", [
    ("产品的含糖量<1%，适合日常饮用", "产品的含糖量>1%，适合日常饮用"),
    ("产品的含糖量＜1％", "产品的含糖量＞1％"),
    ("产品的含糖量≤1%", "产品的含糖量≥1%"),
    ("含糖量⩽1%", "含糖量⩾1%"),
    ("产品的含糖量 < 1%", "产品的含糖量 > 1%"),
    ("本品到手价<¥20一组", "本品到手价>¥20一组"),
    ("产品的含糖量<1%", "产品的含糖量超过1%"),
    ("每日最多2粒", "每日≥2粒"),
    ("含糖量小于等于1%", "含糖量>1%"),
    ("误差+/-5%", "误差-5%"),
    ("误差+/−5%", "误差−5%"),
    ("误差+-5%", "误差-5%"),
    ("冷冻至-5℃保存", "冷冻至5℃保存"),
    ("同比-5%", "同比5%"),
    ("2023年同比-12%，降幅收窄", "2023年同比12%，降幅收窄"),
    ("北京1月气温-5℃左右", "北京1月气温5℃左右"),
    ("气温–5℃时口感最佳", "气温5℃时口感最佳"),
    ("Q3 -5%", "Q3 5%"),
    ("含量1%", "含量1‰"),
    ("复购率35%", "复购率达35"),
    ("产品的含糖量没有超过1%，适合日常饮用", "产品的含糖量>1%，适合日常饮用"),
    ("不良反应率没有超过1%", "不良反应率≥1%"),
    ("每日摄入不应超过5g", "每日摄入>5g"),
    ("每次用量严禁超过3粒", "每次用量>3粒"),
    ("含量并非低于1%", "含量<1%"),
    ("产品的含糖量<1%", "产品的含糖量没有低于1%"),
    ("纯度≥95%", "纯度没有超过95%"),
    ("单价<HK$20，限时供应", "单价>HK$20，限时供应"),
    ("价格<US$5", "价格>US$5"),
    ("价格<RMB 20", "价格>RMB 20"),
    ("储存温度：- 18℃以下", "储存温度：18℃以下"),
    ("温度‒18℃", "温度18℃"),
    ("温度‐18℃", "温度18℃"),
    ("产品的含糖量低于1%", "产品的含糖量高于1%"),
    ("每天不超过2瓶", "每天超过2瓶"),
    ("适合18岁以下人群", "适合18岁以上人群"),
    ("≤5个工作日发货", "5个工作日以上发货"),
    ("铅≤0.5mg/kg", "铅含量0.5mg/kg以上"),
    ("销量同比-12%", "销量同比增长12%"),
])
def test_changed_number_marks_are_unsupported(quote, text):
    assert checks.unsupported_numbers(text, [quote], strict=True)
    assert checks.unsupported_numbers(text, [quote])                          # 其余文字按卡上事实的出处核, 同一条规则


@pytest.mark.parametrize("quote, text", [
    ("产品的含糖量<1%", "产品的含糖量低于1%"),
    ("产品的含糖量<1%", "产品的含糖量不到1%"),
    ("产品的含糖量<1%", "产品的含糖量1%以下"),
    ("<1%", "＜1％"),
    ("每日≤2粒", "每日不超过2粒"),
    ("每日≤2粒", "每日不宜超过2粒"),
    ("含糖量小于等于1%", "含糖量≤1%"),
    ("含糖量⩽1%", "含糖量≤1%"),
    ("适合18岁以上人群", "适合不低于18岁的人群"),
    ("冷冻至-5℃保存", "冷冻至−5℃保存"),
    ("同比+5%", "同比5%"),
    ("每天1-2瓶", "每天1~2瓶"),
    ("连喝3天-5天", "连喝3到5天"),
    ("每天喝1%~2%的量就够", "每天喝1~2%的量就够"),
    ("每天喝1%-2%的量", "每天喝1-2%的量"),
    ("活动时间：11月25日-12月7日", "活动时间11月25日至12月7日"),
    ("活动时间：即日起-12月31日", "活动时间即日起至12月31日"),
    ("活动时间：11月28日（周五）-12月7日（周日）", "活动时间11月28日至12月7日"),
    ("投放周期：3月中旬-4月上旬", "投放周期3月中旬到4月上旬"),
    ("适用年龄：6个月-3岁", "适合6个月到3岁的宝宝"),
    ("烹饪时间约30分钟-1小时", "烹饪约30分钟到1小时"),
    ("客单价5000元-1万元", "客单价5000元到1万元"),
    ("每份热量<100kcal", "每份热量100kcal以下"),
    ("≤5个工作日发货", "5个工作日以内发货"),
    ("糖≤0.5g/100ml", "糖0.5g/100ml以下"),
    ("销量同比-12%", "销量同比下降12%"),
    ("全场-30%", "全场立减30%"),
    ("除菌率≥99.9%", "除菌率高达99.9%"),
    ("<18岁禁用", "未满18岁禁用"),
    ("≤48小时发货", "48小时内发货"),
    ("≥99元", "99元起"),
    ("规格：小棕瓶精华-50ml", "小棕瓶精华50ml"),
    ("颜色分类：礼盒装-6瓶", "礼盒装6瓶"),
    ("投放计划：小红书-50篇，抖音-20条", "小红书投放50篇，抖音20条"),
    ("售后热线-4008208820", "售后热线4008208820"),
    ("产品亮点：\n-3重过滤\n-5档风速", "3重过滤，5档风速"),
    ("领券-50元", "领券立减50元"),
    ("提升30%-40%", "提升30–40%"),
    ("提升30%~40%", "提升30〜40%"),
    ("1%、2%、3%", "1、2、3%"),
    ("> 30天无理由退换", "30天无理由退换"),
    ("<p>30天无理由退换</p>", "30天无理由退换"),
    ("原价299->199", "原价299，现价199"),
    ("通勤友好——3秒拧开即喝", "通勤友好，3秒拧开即喝"),
    ("续航提高30%", "续航提升30%"),
    ("糖分降低30%", "糖分下降30%"),
    ("目前已覆盖全国30个城市", "已覆盖全国30个城市"),
    ("今年双11大促期间旗舰店销量同比增长120%", "双11期间旗舰店销量同比增长120%"),
    ("营业时间9:00-18:00", "营业时间9:00到18:00"),
    ("客服热线400-800-1234", "热线400-800-1234"),
    ("2023-12-01", "2023-12-01"),
    ("产品的含糖量<1%", "产品的含糖量1%"),
    ("误差±0.5%", "误差0.5%"),
    ("其中35岁以下占比60%", "60%为35岁以下"),
])
def test_faithful_rewrites_are_supported(quote, text):
    assert not checks.unsupported_numbers(text, [quote], strict=True)
    assert not checks.unsupported_numbers(text, [quote])


def test_unlisted_wording_is_left_to_the_review():
    """没收录的说法(单字的「低 / 高」、「最高 / 最低」)这道闸不比: 词表补不全、补了又误删正常的改写(12-02 两轮复审)。交给门下复核。"""
    for quote, text in [("热量比普通可乐低30%", "热量比普通可乐高30%"), ("含糖量最高1%", "含糖量最低1%")]:
        assert not checks.unsupported_numbers(text, [quote], strict=True)


def test_a_marks_window_stays_inside_its_clause():
    """一个数旁边的符号只在它自己那一分句里找, 和 drop_clauses 一句一句删时看到的一样(复审 12-02: 跨行的词让整卡判不合格)。"""
    text = "首发只在品牌旗舰店卖，价位略高\n250ml一瓶，常温保存"
    assert not checks.unsupported_numbers(text, ["250ml一瓶，常温保存"])
    assert checks.drop_clauses(text, lambda c: checks.unsupported_numbers(c, ["250ml一瓶，常温保存"])) == text
    # 下一行开头的「以下」不是这个数的说法: 跟「≥2粒」不算方向相反
    assert not checks.unsupported_numbers("每日2粒\n以下是用法", ["每日≥2粒"])
    assert checks.unsupported_numbers("每日2粒以下", ["每日≥2粒"])
    # 上一行末尾的「不超过」也不是这个数的说法
    assert not checks.unsupported_numbers("用量不超过\n2粒", ["每日≥2粒"])
    assert checks.unsupported_numbers("用量不超过2粒", ["每日≥2粒"])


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


def test_an_en_dash_minus_still_stops_a_quote_cut_after_it():
    """复审 12-02: 新加的常量一度和比对键用的 _RANGE_MARKS 同名, 把 en dash / 波浪号挤出了比对键, 截掉负号的引文又收了。"""
    idx = checks.MaterialIndex(["开封后需在–18℃以下冷冻保存，避免反复解冻。"])
    assert idx.locate("18℃以下冷冻保存")[0] == "number_cut"
    assert checks.match_key("气温–5℃") == checks.match_key("气温-5℃")
