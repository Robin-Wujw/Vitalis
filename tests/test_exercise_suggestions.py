"""Suggestions are account-scoped display choices and confer no mapping."""

import json
from copy import deepcopy
from importlib.resources import files

from vitalis.application.exercise_crosswalk import build_crosswalk
from vitalis.application.exercise_suggestions import (
    REVIEWED_CHOICES,
    attach_suggestions,
)


def test_choice_sources_are_exact_device_labels_and_not_body_region_selectors():
    path = files("vitalis").joinpath("adapters", "zepp", "data", "strength_exercises.json")
    entries = json.loads(path.read_text(encoding="utf-8"))["entries"]
    labels = {e["labels"]["zh-CN"] for e in entries
              if e["verification"] == "verified" and e["vendor_code"] not in range(42, 59)}
    assert REVIEWED_CHOICES.keys() <= labels
    for name, choices in REVIEWED_CHOICES.items():
        assert 1 <= len(choices) <= 3
        assert name not in choices
        assert len(set(choices)) == len(choices)


def test_keeps_side_and_code_separate_even_when_a_single_choice_is_available():
    source = {19: ("单臂哑铃划船(左)", None), 20: ("单臂哑铃划船(右)", None)}
    official = [{"name": "哑铃划船（手扶）"}]
    rows = build_crosswalk(source, official, [], [], day="2026-01-01")
    original = deepcopy(rows)
    assert attach_suggestions(rows, official, []) == 2
    for row in rows:
        assert row.pop("suggestions") == ["哑铃划船（手扶）"]
        assert row["xunji_name"] is None and row["match"] == "unmatched"
    assert rows == original
    assert build_crosswalk(source, official, [], [], day="2026-01-01") == original


def test_filters_against_this_catalog_without_touching_personal_or_resolved_rows():
    official = [{"name": "杠铃卧推"}, {"name": "哑铃卧推"}, {"name": "史密斯机卧推"}]
    rows = [{"match": state, "zepp_name": "卧推", "xunji_name": "专项动作", "zero_is_bodyweight": True}
            for state in ("personal", "session", "exact", "alias", "ambiguous")]
    before = deepcopy(rows)
    rows.append({"match": "unmatched", "zepp_name": "卧推", "xunji_name": None})
    assert attach_suggestions(rows, list(reversed(official)), []) == 1
    assert rows[-1]["suggestions"] == ["杠铃卧推", "哑铃卧推", "史密斯机卧推"]
    assert attach_suggestions(rows, [*official, {"name": " 杠铃卧推 "}], [{"name": "哑铃卧推"}]) == 1
    assert rows[-1]["suggestions"] == ["史密斯机卧推"]
    assert attach_suggestions(rows, [], official) == 0
    assert rows[-1]["suggestions"] == []
    assert rows[:-1] == before


def test_no_fuzzy_choices_or_missing_catalog_fallback():
    names = ["卧推练习", "未登记的动作", "颈后左侧哑铃臂屈伸", None]
    rows = [{"match": "unmatched", "zepp_name": name} for name in names]
    assert attach_suggestions(rows, [{"name": "杠铃卧推"}, {"name": ""}, {}], []) == 0
    assert all(row["suggestions"] == [] for row in rows)
    assert attach_suggestions([], [], []) == 0


def test_unilateral_and_equipment_specific_choices_stay_narrow():
    names = ["左侧哑铃单腿硬拉", "右侧弹力带单腿硬拉", "坐姿颈后左侧哑铃臂屈伸"]
    expected = ["单腿哑铃硬拉", "弹力带单腿硬拉", "坐姿单臂哑铃颈后臂屈伸"]
    catalog = [{"name": n} for n in (*expected, "哑铃硬拉", "杠铃单腿硬拉", "仰卧哑铃臂屈伸")]
    rows = [{"match": "unmatched", "zepp_name": name} for name in names]
    assert attach_suggestions(rows, catalog, []) == 3
    assert [row["suggestions"] for row in rows] == [[name] for name in expected]


def test_same_target_choices_are_independent_per_account_and_variant():
    rows = [{"match": "unmatched", "zepp_name": name} for name in ("左侧哑铃侧平举", "右侧哑铃侧平举")]
    catalog = [{"name": "单臂哑铃侧平举"}]
    assert attach_suggestions(rows, catalog, []) == 2
    rows[0]["suggestions"].clear()
    assert rows[1]["suggestions"] == ["单臂哑铃侧平举"]
    assert attach_suggestions(rows, catalog, [{"name": "单臂哑铃侧平举 "}]) == 0
    assert attach_suggestions(rows, catalog, []) == 2
    assert catalog == [{"name": "单臂哑铃侧平举"}]
