"""背景卡: 先按写作台存的 offset / chars 切段, 再逐段去控制字符(Codex 复审第 3 条)。全部是合成数据。

写作台的 parts 元数据(offset / chars)量的是库里那一串 materials 原样; 先整串 tidy 再切, 零宽字符、CRLF
这类会变短的字符一删, 位置就对不上, 落到「当一整段」, 两段之间的引文就能拼起来过 D1。
"""

from __future__ import annotations

import copy
import json

import pytest

from context_card import checks, stages
from ctx_fakes import FakeLLM
from test_context_card import MATERIALS, TAIZI_OK, _desk_ok, _ids, draft_ok, make_env, make_runner, row, script

CROSS = "儿童可以每天放心饮用"


def _stored(*parts: str) -> tuple[str, list[dict]]:
    """照写作台 insert_context_part 的样子: 各段按 "\\n\\n" 拼接, 每段 {sha, chars, offset} 量的是拼好的原串。"""
    meta, pos = [], 0
    for p in parts:
        meta.append({"sha": checks.sha_full(p), "chars": len(p), "offset": pos})
        pos += len(p) + 2
    return "\n\n".join(parts), meta


def _job(materials: str, meta) -> stages.JobInput:
    return stages.JobInput(row_id="r", project_id="p", version=1, materials=materials, parts_meta=meta)


# 会变短的字符(零宽空格删掉、CRLF 并成 LF) → tidy 之后这一段该是什么样
SHRINK = pytest.mark.parametrize("sep_char, tidied", [("\u200b", "本产品不适合人群：儿童"),
                                                      ("\r\n", "本产品不适合\n人群：儿童")], ids=["zwsp", "crlf"])


@SHRINK
def test_zero_width_and_crlf_do_not_merge_parts_in_stage0(sep_char, tidied):
    mat, meta = _stored("本产品不适合" + sep_char + "人群：儿童", "可以每天放心饮用。")
    prep = stages.stage0(_job(mat, meta))
    assert prep.parts == [tidied, "可以每天放心饮用。"]
    assert checks.quote_problem(CROSS, prep.index) == "miss"                     # 不许跨段拼引文
    assert checks.quote_problem("可以每天放心饮用", prep.index) is None


def test_valid_metadata_without_length_changing_chars_splits_as_before():
    # 没有会变短的字符: offset / chars / text 三种元数据、坏元数据, 切出来和以前一样
    a, b = "第一段结尾是苹果\u2028行分隔", "  [CARD]香蕉开头的第二段  "            # \u2028 → \n 不改长度
    mat, meta = _stored(a, b)
    want = ["第一段结尾是苹果\n行分隔", "［CARD]香蕉开头的第二段"]
    assert stages.stage0(_job(mat, meta)).parts == want
    assert stages.stage0(_job(mat, [{"chars": m["chars"]} for m in meta])).parts == want
    assert stages.stage0(_job(mat, [{"text": a}, {"text": b}])).parts == want
    one = stages.stage0(_job(mat, [{"chars": 3, "offset": 999}]))
    assert one.parts == ["第一段结尾是苹果\n行分隔\n\n  ［CARD]香蕉开头的第二段"]
    assert stages.stage0(_job(mat, None)).parts == one.parts


def _cross_part_env(sep_char: str):
    first = MATERIALS.replace("六、人群：", "六、人" + sep_char + "群：")         # 第一段里就有会变短的字符
    mat, meta = _stored(first, "本产品不适合" + sep_char + "人群：儿童", "可以每天放心饮用。")
    db = make_env(mat)
    row(db)["parts"] = meta
    taizi = copy.deepcopy(TAIZI_OK)
    taizi["facts"].append({"claim": CROSS, "quote": CROSS, "src": "S2"})
    d = draft_ok()
    d["facts"].append({"id": "F5", "text": CROSS, "sayable": "yes"})
    d["directions"][2]["fact_ids"] = ["F2", "F5"]
    return db, script(taizi=[taizi], zhongshu=[d])


@SHRINK
def test_cross_part_fact_never_reaches_a_ready_card(sep_char, tidied):
    db, sc = _cross_part_env(sep_char)
    assert make_runner(db, FakeLLM(sc)).tick() == "ready"
    r = row(db)
    text = json.dumps(r["card"], ensure_ascii=False)
    assert "儿童" not in text and "放心饮用" not in text
    assert _ids(r["card"]) == ["F1", "F2", "F3"]
    assert r["card"]["meta"]["parts"][1:] == [{"sha8": checks.sha8(tidied), "chars": len(tidied)},
                                              {"sha8": checks.sha8("可以每天放心饮用。"), "chars": 9}]
    assert r["run"]["dropped"]["d1_quote_miss"] == 2                             # 原有的 1 条 + 跨段那条
    assert r["materials"].count(sep_char) == 2                                   # 写作台 validate 拿的仍是原样
    assert _desk_ok(r)
