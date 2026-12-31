"""Synthetic crosswalks keep display identities separate from exercise knowledge."""

from copy import deepcopy

import pytest

from vitalis.application import exercise_crosswalk as crosswalk

DAY = "2026-01-02"
Z = {30: ("哑铃卧推", "dumbbell_bench_press"), 6: ("卧推", "bench_press"), 32: ("史密斯机卧推", None)}


@pytest.fixture(autouse=True)
def aliases(monkeypatch):
    monkeypatch.setattr(crosswalk, "REVIEWED_ALIASES", {})


def link(code, target, *, source=None, day=None):
    return {"code": code, "zepp_name": source or Z[code][0], "xunji_name": target, "day": day}


def matches(zepp=Z, *, official=("卧推", "哑铃卧推", "史密斯机卧推"), custom=(), overrides=()):
    rows = crosswalk.build_crosswalk(
        zepp, [{"name": name} for name in official], [{"name": name} for name in custom],
        list(overrides), day=DAY,
    )
    assert len({row["code"] for row in rows}) == len(rows)
    assert all((row["xunji_name"] is None) == (row["match"] in {"ambiguous", "unmatched"}) for row in rows)
    return {row["code"]: (row["match"], row["xunji_name"]) for row in rows}


def test_stable_per_code_variant_keeps_colliding_canonical_ids_and_filters_non_actions():
    zepp = {
        71: ("标准俯卧撑", "push_up"), 62: ("俯卧撑", "push_up"), 61: ("硬拉", None),
        0: ("选择一项训练", None), 99: ("  ", None), -1: ("无效", None), True: ("非法", None),
        **{code: ("部位", None) for code in range(42, 59)},
    }
    official = [{"name": "俯卧撑"}, {"name": "标准俯卧撑"}, {"name": ""}, {}]
    before = deepcopy((zepp, official))
    rows = crosswalk.build_crosswalk(zepp, official, [], [], day=DAY)
    assert (zepp, official) == before
    assert [row["code"] for row in rows] == [61, 62, 71]
    assert rows[0] == {
        "code": 61, "zepp_name": "硬拉", "canonical_id": None, "vitalis_id": "vitalis:zepp:lap_62:61",
        "xunji_name": None, "match": "unmatched",
    }
    assert [row["canonical_id"] for row in rows[1:]] == ["push_up", "push_up"]
    assert [row["vitalis_id"] for row in rows[1:]] == ["vitalis:zepp:lap_62:62", "vitalis:zepp:lap_62:71"]
    assert [row["match"] for row in rows[1:]] == ["exact", "exact"]


def test_matching_requires_exact_name_or_reviewed_alias_only():
    official = ("平板卧推", "哑铃 卧推", "史密斯机卧推")
    result = matches(official=official)
    assert result[6] == result[30] == ("unmatched", None)
    assert result[32] == ("exact", "史密斯机卧推")
    crosswalk.REVIEWED_ALIASES["哑铃卧推"] = "哑铃 卧推"
    assert matches(official=official)[30] == ("alias", "哑铃 卧推")
    assert matches(official=official, custom=("哑铃 卧推",))[30] == ("ambiguous", None)


@pytest.mark.parametrize("day, expected", [(None, "personal"), (DAY, "session")])
def test_personal_alias_keeps_the_other_codes_exact_and_reviewed_match(day, expected):
    crosswalk.REVIEWED_ALIASES["史密斯机卧推"] = "哑铃卧推"
    result = matches(official=("卧推", "哑铃卧推"), overrides=[link(6, "哑铃卧推", day=day)])
    assert result[6] == (expected, "哑铃卧推")
    assert result[30] == ("exact", "哑铃卧推")
    assert result[32] == ("alias", "哑铃卧推")


def test_another_days_session_does_not_reserve_todays_targets():
    result = matches(overrides=[link(6, "哑铃卧推", day="2026-01-01")])
    assert result == matches()


@pytest.mark.parametrize("official, custom", [
    (("卧推", " 卧推 "), ()), (("卧推",), ("卧推",)), ((), ("卧推",)),
])
def test_duplicate_or_custom_name_cannot_qualify_even_with_override(official, custom):
    assert matches(official=official, custom=custom)[6] == ("ambiguous", None)
    assert matches(official=official, custom=custom, overrides=[link(30, "卧推")])[30] == ("ambiguous", None)


def test_duplicate_zepp_display_name_never_promotes_one_code():
    result = matches({**Z, 8: (" 卧推 ", None)}, overrides=[link(6, "哑铃卧推")])
    assert result[6] == result[8] == ("ambiguous", None)
    assert result[30] == ("exact", "哑铃卧推")


def test_conflicting_designations_only_block_the_conflicting_source():
    overrides = [link(6, "哑铃卧推"), link(6, "史密斯机卧推", day=DAY)]
    assert matches(overrides=overrides)[6] == ("ambiguous", None)
    assert matches(overrides=overrides)[30] == ("exact", "哑铃卧推")
    assert matches(overrides=overrides) == matches(overrides=reversed(overrides))


def test_rename_and_removed_source_do_not_fall_back_to_exact():
    changed = matches(overrides=[link(6, "哑铃卧推", source="曾用名称")])
    assert changed[6] == ("ambiguous", None)
    assert changed[30] == ("exact", "哑铃卧推")
    assert matches(overrides=[link(6, "下架动作")])[6] == ("ambiguous", None)
    assert matches(overrides=[link(999, "卧推", source="旧动作")])[6] == ("exact", "卧推")


def test_multiple_variants_can_refer_to_one_official_target():
    crosswalk.REVIEWED_ALIASES.update({"卧推": "A", "哑铃卧推": "A"})
    result = matches(official=("A",))
    assert result[6] == result[30] == ("alias", "A")
    assert result[32] == ("unmatched", None)


def test_exact_overrides_distinct_alias_and_ignores_unverified_alias_field():
    crosswalk.REVIEWED_ALIASES["卧推"] = "平板卧推"
    official = ("卧推", "平板卧推")
    assert matches(official=official)[6] == ("exact", "卧推")
    assert matches(official=official, overrides=[link(6, "卧推")])[6] == ("personal", "卧推")
    rows = crosswalk.build_crosswalk(
        Z, [{"name": "平板卧推", "alias": "哑铃卧推"}, {"name": "  "}], [], [], day=DAY,
    )
    assert [row["match"] for row in rows] == ["alias", "unmatched", "unmatched"]


def test_bijective_designations_remain_valid_in_any_input_order():
    rules = [link(6, "哑铃卧推"), link(30, "卧推", day=DAY)]
    official = ("卧推", "哑铃卧推", "史密斯机卧推")
    expected = {6: ("personal", "哑铃卧推"), 30: ("session", "卧推"), 32: ("exact", "史密斯机卧推")}
    assert matches(overrides=rules) == expected
    assert matches(dict(reversed(Z.items())), official=reversed(official), overrides=reversed(rules)) == expected


def test_personal_selector_and_duplicate_name_require_exact_owner_and_category():
    zepp = {42: ("部位甲", None), 43: ("部位乙", None)}
    movements = [{"name": "动作甲", "type": t} for t in ("背", "核心稳定")]
    rule = {"code": 42, "zepp_name": "部位甲", "xunji_name": "动作甲", "xunji_type": "背", "zero_is_bodyweight": True}
    row, = crosswalk.build_crosswalk(zepp, movements, [], [rule], day=DAY)
    assert row["match"] == "personal" and row["xunji_type"] == "背" and row["zero_is_bodyweight"]
    assert row["selector"] is True and row["canonical_id"] is None
    for values in (movements[1:], [*movements, movements[0]]):
        bad, = crosswalk.build_crosswalk(zepp, values, [], [rule], day=DAY)
        assert bad["match"] == "ambiguous" and not bad.get("zero_is_bodyweight")
