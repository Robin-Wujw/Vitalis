"""Synthetic, single-session comparisons of saved Zepp sets and Xunji records."""
import json
from copy import deepcopy

import pytest

from vitalis.application.xunji_compare import compare_strength
from vitalis.domain import StrengthSetObservation


def watch(name="杠铃卧推", reps=8, weight=40, unit="kg", **kwargs):
    return StrengthSetObservation(
        exercise_name=name, repetitions=reps, weight_value=weight, weight_unit=unit, **kwargs
    ).model_dump(mode="json")


def recorded(reps=8, weight=40, unit="kg", done=True):
    return {"reps": reps, "weight": weight, "unit": unit, "done": done}


def movement(*sets, name="杠铃卧推"):
    return {"name": name, "sets": list(sets)}


def test_xunji_plural_pounds_are_the_same_unit_without_mutating_source():
    result = compare_strength([watch(unit="lb")], [movement(recorded(unit="lbs"))])
    assert result["summary"]["same"] == 1
    row, = result["rows"]
    assert row["xunji"]["unit"] == "lbs"
    assert not any("换算" in message for message in row["notes"])


def test_compare_by_name_not_position_and_keep_vendor_attribution():
    sets = [
        watch(order=2, source="lap_62", limitations=["exercise_name_reference_mapping"]),
        watch("深蹲", order=3),
    ]
    records = [movement(recorded(9), name="深蹲"), movement(recorded())]
    before = deepcopy((sets, records))
    result = compare_strength(sets, records)
    assert (sets, records) == before
    first, second = result["rows"]
    assert first["watch"]["order"] == first["xunji"]["order"] == 2
    assert first["watch"]["done"] is None
    assert first["status"] == "same"
    assert any("厂商" in text for text in first["notes"])
    assert any("口径" in text for text in first["notes"])
    assert second["xunji"]["order"] == 1 and second["status"] == "different"
    assert any("次数" in text for text in second["notes"])
    assert any("组序" in text for text in second["notes"])
    assert result["summary"]["paired"] == 2
    assert result["summary"]["same"] == result["summary"]["different"] == 1


def test_do_not_equate_similar_or_missing_exercise_names():
    result = compare_strength(
        [watch(), watch(None)], [movement(recorded(), name="哑铃卧推"), movement(recorded(), name=None)]
    )
    assert result["summary"]["paired"] == 0
    assert result["summary"]["watch_only"] == result["summary"]["xunji_only"] == 2
    assert all(row["watch"] is None or row["xunji"] is None for row in result["rows"])


def test_repeated_values_and_skipped_set_do_not_shift_later_sets():
    result = compare_strength(
        [watch(reps=reps) for reps in [10, 8, 8, 6]],
        [movement(recorded(10), recorded(8)), movement(recorded(6))],
    )
    assert [row["status"] for row in result["rows"]] == ["same", "same", "watch_only", "same"]
    assert result["summary"]["watch_sets"] == 4
    assert result["summary"]["xunji_sets"] == 3
    assert result["summary"]["coverage"] == {"watch_paired": 0.75, "xunji_completed_paired": 1}
    assert any("重复" in note for note in result["rows"][1]["notes"])


def test_ambiguous_sets_are_not_paired_by_position_or_nearest_value():
    result = compare_strength(
        [watch(reps=10), watch(reps=7)], [movement(recorded(9), recorded(8))]
    )
    assert result["summary"]["paired"] == 0
    assert len(result["rows"]) == 4
    assert all(any("同名" in note for note in row["notes"]) for row in result["rows"])


def test_unfinished_or_unknown_completion_never_consumes_a_watch_set():
    result = compare_strength(
        [watch()], [movement(recorded(done=False), recorded(done=None), recorded(7))]
    )
    assert result["rows"][0]["xunji"]["reps"] == 7
    assert result["summary"]["completed"] == result["summary"]["unfinished"] == 1
    assert result["summary"]["xunji_only"] == 1
    assert result["summary"]["coverage"]["xunji_completed_paired"] == 1
    assert any("完成状态" in note for row in result["rows"] for note in row["notes"])


def test_units_converted_once_keep_original_values_and_do_not_double_per_hand():
    result = compare_strength([watch(weight=100, unit="lb", weight_kg=45.359237)],
                              [movement(recorded(weight=45.359237))])
    row, = result["rows"]
    assert row["watch"]["unit"] == "lb" and row["watch"]["weight"] == 100
    assert row["status"] == "same"
    assert any("换算" in note for note in row["notes"])
    row, = compare_strength([watch(weight=20, weight_basis="per_hand")],
                            [movement(recorded(weight=40))])["rows"]
    assert row["watch"]["basis"] == "per_hand"
    assert row["status"] == "uncertain"
    assert any("口径" in note for note in row["notes"])


@pytest.mark.parametrize("watch_set, xunji_set", [
    (watch(weight=None), recorded(weight=0)),
    (watch(unit=None), recorded()),
    (watch(reps=None), recorded()),
    (watch(), recorded(unit="RM")),
    (watch(weight_basis="bodyweight"), recorded()),
    (watch(weight_basis="assistance"), recorded()),
    (watch(), recorded(weight=float("nan"))),
    (watch(), recorded(reps=True)),
])
def test_uncertainty_survives_missing_or_unusable_fields(watch_set, xunji_set):
    result = compare_strength([watch_set], [movement(xunji_set)])
    assert result["summary"]["uncertain"] == 1
    assert result["rows"][0]["notes"]
    json.dumps(result, allow_nan=False)


def test_no_sets_is_not_complete_coverage():
    result = compare_strength([], [])
    assert result["rows"] == []
    assert result["summary"]["coverage"] == {"watch_paired": None, "xunji_completed_paired": None}


def test_repeat_tie_keeps_unmatched_sets_separate_even_if_only_one_each_is_left():
    result = compare_strength(
        [watch(), watch()], [movement(recorded(), recorded(7))]
    )
    assert [row["status"] for row in result["rows"]] == ["same", "watch_only", "xunji_only"]


def test_explicit_weight_kg_is_distinct_from_an_unknown_unit_and_zero():
    row, = compare_strength([watch(weight=None, unit=None, weight_kg=15)],
                            [movement(recorded(weight=0))])["rows"]
    assert row["status"] == "different"
    assert row["watch"]["weight"] == 15 and row["watch"]["unit"] == "kg"
    assert row["xunji"]["weight"] == 0
    assert any("重量" in note for note in row["notes"])


def test_decimal_text_from_xunji_compares_as_numbers_without_guessing_self_weight():
    rows = compare_strength(
        [watch(weight=12.5), watch(reps=12, weight=0)],
        [movement({**recorded("8", "12.50"), "selfWeight": True}, recorded("12", "0"))],
    )["rows"]
    assert [row["status"] for row in rows] == ["same", "uncertain"]
    assert any("自重" in text for text in rows[1]["notes"])
    assert rows[0]["xunji"]["weight"] == 12.5
    assert rows[0]["xunji"]["reps"] == 8
    assert rows[1]["xunji"]["weight"] == 0


@pytest.mark.parametrize("value", [
    "", " 8 ", "8e0", "+8", "-8", "8.", ".8", "八", "８", "NaN", "1_000", "9" * 5000,
])
def test_malformed_numeric_strings_remain_unknown(value):
    row, = compare_strength([watch()], [movement(recorded(value, value))])["rows"]
    assert row["status"] == "uncertain"
    assert row["xunji"]["weight"] is row["xunji"]["reps"] is None


@pytest.mark.parametrize("value", ["0", "8.00", "8.5", 8.5])
def test_only_positive_integer_repetitions_are_observed(value):
    row, = compare_strength([watch()], [movement(recorded(reps=value))])["rows"]
    assert row["status"] == "uncertain" and row["xunji"]["reps"] is None


@pytest.mark.parametrize("fields", [
    {"weight_basis": "bodyweight"},
    {"limitations": ["bodyweight_vendor_reference", "exercise_name_reference_mapping"]},
])
def test_watch_bodyweight_marker_never_becomes_zero_added_load(fields):
    row, = compare_strength(
        [watch(weight=0, source="lap_62", **fields)], [movement(recorded(weight="0"))],
    )["rows"]
    assert row["status"] == "uncertain"
    assert row["watch"]["weight"] is None and row["watch"]["basis"] == "bodyweight"
    assert any("自重" in text for text in row["notes"])
    assert any("厂商参考" in text for text in row["notes"])
