"""背景卡: 数的方向(比较号 / 正负号 / 方向词)不许改。全部合成数据(虚构品牌)。

「产品的含糖量<1%」改成「产品的含糖量>1%」: 数字串「1」和带单位的量 (1, %) 都还在出处里, 字二元组也只差一个字,
原来的闸门(D1、D2、validate_card(materials=…))都放过去。现在每个阿拉伯数字串带一个方向
(紧挨着的 < > ≤ ≥ ± 负号, 或者前面的「低于 / 超过 / 不到…」、后面的「以下 / 以内 / 以上」),
文字里的每个 (数, %/‰, 方向) 都要在出处里有一样的。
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


# ── 逐条: 同一个数, 方向不一样就核不上 ────────────────────────────────
@pytest.mark.parametrize("quote, text", [
    ("产品的含糖量<1%", "产品的含糖量>1%"),
    ("产品的含糖量＜1％", "产品的含糖量＞1％"),                 # 全角写法
    ("产品的含糖量≤1%", "产品的含糖量≥1%"),
    ("产品的含糖量 < 1%", "产品的含糖量 > 1%"),                # 符号和数之间有空格
    ("产品的含糖量<1%", "产品的含糖量1%"),                     # 去掉了比较号
    ("产品的含糖量1%", "产品的含糖量低于1%"),                  # 加了方向词
    ("产品的含糖量低于1%", "产品的含糖量高于1%"),
    ("每天不超过2瓶", "每天超过2瓶"),
    ("每天不多于2瓶", "每天多于2瓶"),
    ("适合18岁以下人群", "适合18岁以上人群"),
    ("误差±0.5%", "误差0.5%"),
    ("冷冻至-5℃保存", "冷冻至5℃保存"),                       # 去掉了负号
    ("同比-5%", "同比5%"),
])
def test_changed_number_direction_is_unsupported(quote, text):
    assert checks.unsupported_numbers(text, [quote], strict=True)
    assert checks.unsupported_numbers(text, [quote])                          # 其余文字按卡上事实的出处核, 同一条规则


@pytest.mark.parametrize("quote, text", [
    ("产品的含糖量<1%", "产品的含糖量低于1%"),
    ("产品的含糖量<1%", "产品的含糖量不到1%"),
    ("产品的含糖量<1%", "产品的含糖量1%以下"),
    ("产品的含糖量<1%", "产品的含糖量＜1％"),
    ("产品的含糖量 < 1%", "产品的含糖量<1%"),
    ("每天不超过2瓶", "每天最多2瓶"),
    ("适合18岁以上人群", "适合不低于18岁的人群"),
    ("冷冻至-5℃保存", "冷冻至−5℃保存"),                     # 负号的另一种写法
    ("同比+5%", "同比5%"),                                     # 「+」不算方向
    ("每天1-2瓶", "每天1~2瓶"),                                # 两个数之间的是范围号, 不是负号
    ("连喝3天-5天", "连喝3到5天"),                             # 数 + 单位之后的也是范围号
    ("维生素B-12含量充足", "维生素B-12含量充足"),
    ("首发价19.9元一组（6瓶）", "首发价19.9元一组6瓶"),
])
def test_same_number_direction_is_supported(quote, text):
    assert not checks.unsupported_numbers(text, [quote], strict=True)
    assert not checks.unsupported_numbers(text, [quote])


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
