"""Only synthetic records enter the local training preview."""

import json
from copy import deepcopy
from datetime import date

import pytest

from vitalis.application.xunji_backfill import preview_day

DAY = date(2026, 1, 11)
EMPTY = {"truncated": False, "sessions": []}
LINKS = {
    600: {"code": 600, "zepp_name": "动作甲", "xunji_name": "动作甲", "match": "exact"},
    601: {"code": 601, "zepp_name": "动作乙", "xunji_name": "动作甲", "match": "personal"},
    602: {"code": 602, "zepp_name": "动作丙", "xunji_name": "动作丁", "match": "alias"},
}


def observation(code=600, **changes):
    return {
        "source": "lap_62", "vendor_exercise_code": code, "exercise_name": LINKS[code]["zepp_name"],
        "weight_value": 25, "weight_unit": "kg", "weight_basis": "total", "repetitions": 8,
        **changes,
    }


def workout(*items):
    return {
        "source": "zepp", "training_family": "strength", "vendor_reported_sets": len(items),
        "started_at": "2026-01-11T10:20:00Z", "ended_at": "2026-01-11T10:54:56Z",
        "strength_details": {
            "state": "available", "source": "zepp",
            "strength_sets": [{"order": i, **item} for i, item in enumerate(items, 1)],
        },
    }


def skipped(result, reason):
    assert result["state"] == "skipped" and result["reason"] == reason
    assert result["train"] is None and result["issues"]
    json.dumps(result, allow_nan=False)


def test_preview_retains_each_observed_dose_and_merges_only_consecutive_target_names():
    records = [workout(
        observation(weight_basis=None),
        observation(601, weight_basis="per_hand", weight_value=7.5, repetitions=10),
        observation(602, weight_basis="machine", weight_value=100, weight_unit="lb", weight_kg=45.359237),
        observation(),
    )]
    original = deepcopy((records, EMPTY, LINKS))
    result = preview_day(DAY, records, EMPTY, LINKS)
    assert original == (records, EMPTY, LINKS)
    assert set(result) == {"state", "reason", "train", "issues"}
    assert result["state"] == result["reason"] == "ready"
    assert any("口径" in issue for issue in result["issues"])
    assert any("单手" in issue for issue in result["issues"])
    assert any("器械" in issue for issue in result["issues"])
    normal = {"weight": 25, "unit": "kg", "reps": 8, "done": True}
    assert result["train"] == {
        "datestr": "2026-01-11", "title": "力量训练",
        "start": 1768126800000, "end": 1768128896000,
        "movements": [
            {"name": "动作甲", "sets": [normal, {"weight": 7.5, "unit": "kg", "reps": 10, "done": True}]},
            {"name": "动作丁", "sets": [{"weight": 100, "unit": "lb", "reps": 8, "done": True}]},
            {"name": "动作甲", "sets": [normal]},
        ],
    }


def test_preview_uses_local_start_day_and_preserves_milliseconds():
    data = dict(workout(observation()), started_at="2026-01-10T17:00:00.123Z", ended_at="2026-01-10T18:00:01.456Z")
    train = preview_day(DAY, [data], EMPTY, LINKS, zone="Asia/Shanghai")["train"]
    assert train["start"] % 1000 == 123 and train["end"] - train["start"] == 3601333
    skipped(preview_day(DAY, [data], EMPTY, LINKS, zone="UTC"), "invalid_time")
    for value in (None, "today", "2026-01-10T14:00:00Z"):
        skipped(preview_day(DAY, [dict(data, ended_at=value)], EMPTY, LINKS), "invalid_time")


@pytest.mark.parametrize("existing, reason", [
    ({"sessions": []}, "incomplete_query"),
    ({"truncated": False}, "incomplete_query"),
    ({"truncated": 0, "sessions": []}, "incomplete_query"),
    ({"truncated": True, "sessions": []}, "incomplete_query"),
    ({"truncated": False, "sessions": [], "day": "2026-01-10"}, "incomplete_query"),
    ({"truncated": False, "sessions": [], "count": 1}, "incomplete_query"),
    ({"truncated": False, "sessions": [{}]}, "existing_training"),
    ({"truncated": False, "sessions": [{}, {}]}, "existing_training"),
])
def test_requires_proof_of_an_empty_day(existing, reason):
    skipped(preview_day(DAY, [workout(observation())], existing, LINKS), reason)


@pytest.mark.parametrize("records, reason", [
    ([], "no_workout"),
    ([workout(observation()), workout(observation())], "multiple_workouts"),
    ([{}], "missing_detail"),
    ([workout()], "missing_detail"),
    ([dict(workout(observation()), detail_available=False)], "missing_detail"),
    ([dict(workout(observation()), strength_details="invalid")], "missing_detail"),
    ([dict(workout(observation()), strength_details={
        "strength_sets": [observation(order=1)], "truncated": True,
    })], "missing_detail"),
    ([dict(workout(observation()), source="other")], "missing_detail"),
    ([dict(workout(observation()), vendor_reported_sets=None)], "incomplete_sets"),
    ([dict(workout(observation()), vendor_reported_sets=True)], "incomplete_sets"),
    ([dict(workout(observation()), vendor_reported_sets=2)], "incomplete_sets"),
    ([workout(observation(), observation(order=1))], "invalid_order"),
    ([workout(observation(order=2))], "invalid_order"),
    ([workout(observation(order=None))], "invalid_order"),
])
def test_only_one_complete_watch_session_with_contiguous_order(records, reason):
    skipped(preview_day(DAY, records, EMPTY, LINKS), reason)


@pytest.mark.parametrize("changes, reason", [
    ({"source": "strength_sets"}, "unmapped_exercise"),
    ({"vendor_exercise_code": True}, "unmapped_exercise"),
    ({"vendor_exercise_code": 999}, "unmapped_exercise"),
    ({"exercise_name": "另一个动作"}, "unmapped_exercise"),
    ({"weight_basis": "bodyweight"}, "unsupported_basis"),
    ({"weight_basis": "assistance"}, "unsupported_basis"),
    ({"limitations": ["bodyweight_vendor_reference"]}, "unsupported_basis"),
    ({"vendor_weight_unit": 15}, "unsupported_basis"),
    ({"weight_value": 0, "weight_basis": None}, "unknown_zero"),
    ({"weight_value": -1}, "invalid_weight"),
    ({"weight_value": True}, "invalid_weight"),
    ({"weight_value": None}, "invalid_weight"),
    ({"weight_value": float("nan")}, "invalid_weight"),
    ({"weight_value": float("inf")}, "invalid_weight"),
    ({"weight_unit": None, "weight_kg": 25}, "invalid_unit"),
    ({"weight_unit": "RM"}, "invalid_unit"),
    ({"limitations": ["weight_unit_unverified"]}, "invalid_unit"),
    ({"vendor_weight_unit": 13}, "invalid_unit"),
    ({"vendor_weight_unit": 1, "weight_unit": "kg"}, "invalid_unit"),
    ({"done": False}, "incomplete_sets"),
    ({"repetitions": None}, "invalid_reps"),
    ({"repetitions": True}, "invalid_reps"),
    ({"repetitions": 0}, "invalid_reps"),
    ({"repetitions": 2.5}, "invalid_reps"),
    ({"repetitions": "8"}, "invalid_reps"),
])
def test_one_bad_set_blocks_the_whole_train(changes, reason):
    result = preview_day(DAY, [workout(observation(), observation(**changes))], EMPTY, LINKS)
    skipped(result, reason)
    assert "2" in " ".join(result["issues"])


def test_multiple_reasons_are_grouped_without_releasing_a_partial_train():
    records = [workout(
        observation(repetitions=None), observation(repetitions=None), observation(weight_unit=None),
    )]
    result = preview_day(DAY, records, EMPTY, LINKS)
    assert result["train"] is None and len(result["issues"]) == 2
    assert any("次数" in text for text in result["issues"])
    assert any("单位" in text for text in result["issues"])


def test_bodyweight_rule_is_explicit_keeps_positive_values_and_rejects_missing_load():
    links = {600: {**LINKS[600], "match": "personal", "xunji_type": "背", "zero_is_bodyweight": True}}
    body = observation(weight_value=0, weight_basis=None)
    raw = workout(body, observation(weight_value=None, weight_basis="bodyweight"), observation())
    result = preview_day(DAY, [raw], EMPTY, links)
    movement, = result["train"]["movements"]
    assert movement["type"] == "背"
    assert movement["sets"][:2] == [{"done": True, "reps": 8}] * 2
    assert movement["sets"][2]["weight"] == 25
    for data in ({"weight_value": None}, {"weight_basis": "assistance", "weight_value": 0}):
        assert preview_day(DAY, [workout(observation(**data))], EMPTY, links)["state"] == "skipped"


@pytest.mark.parametrize("changes", [
    {"match": "ambiguous"}, {"xunji_name": " "}, {"code": 601}, {"zepp_name": "曾用名"},
])
def test_mapping_requires_a_resolved_target_and_consistent_identity(changes):
    links = {600: {**LINKS[600], **changes}}
    skipped(preview_day(DAY, [workout(observation())], EMPTY, links), "unmapped_exercise")


def test_size_limits_apply_after_adjacent_aliases_merge():
    records = [observation(600 + i % 2) for i in range(21)]
    assert preview_day(DAY, [workout(*records[:20])], EMPTY, LINKS)["state"] == "ready"
    skipped(preview_day(DAY, [workout(*records)], EMPTY, LINKS), "limit_exceeded")
    records = [observation(600 + 2 * (i % 2)) for i in range(16)]
    assert preview_day(DAY, [workout(*records[:15])], EMPTY, LINKS)["state"] == "ready"
    skipped(preview_day(DAY, [workout(*records)], EMPTY, LINKS), "limit_exceeded")
    huge = {600: {**LINKS[600], "xunji_name": "甲" * 90000}}
    skipped(preview_day(DAY, [workout(observation())], EMPTY, huge), "limit_exceeded")


def test_break_between_sets_never_creates_or_duplicates_a_training_set():
    rest = {"source": "lap_62", "vendor_exercise_code": 108, "exercise_name": "组间行走"}
    mapping = {**LINKS, 108: {"match": "rest", "code": 108, "zepp_name": "组间行走", "xunji_name": None}}
    result = preview_day(DAY, [workout(observation(), rest, observation())], EMPTY, mapping)
    m, = result["train"]["movements"]
    assert len(m["sets"]) == 2 and any("休息" in issue for issue in result["issues"])
    skipped(preview_day(DAY, [workout(rest)], EMPTY, mapping), "rest_only")
    changed = dict(rest, exercise_name="其他")
    skipped(preview_day(DAY, [workout(changed)], EMPTY, mapping), "unmapped_exercise")
