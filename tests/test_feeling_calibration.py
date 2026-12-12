"""Simulated prospective cutoffs, no real feedback or device records."""
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta

import pytest

from tests.test_daily_recovery_evidence import ago, feedback, profile
from vitalis.intelligence.feeling_calibration import feeling_calibration
from vitalis.intelligence.profile import SeriesPoint


def instant(i, hour):
    return datetime.combine(ago(i), time(hour), UTC)


def records():
    raw = profile()
    raw.timezone_name = "Asia/Singapore"
    raw.series = {}
    for name, unit, field, center, spread, shift in (
        ("sleep_rhr", "bpm", "sleepRHR", 55, 2, 17),
        ("skin_temp_delta", "C", "skinTempCalibrated", 0, .1, 1),
        ("sleep_hrv", "ms", "sleepHRV", 55, 3, 0),
    ):
        raw.series[name] = [
            SeriesPoint(name, center + (-1)**i * spread + (shift if i % 4 == 0 else 0),
                        unit, ago(i), instant(i, 0), "zepp", "user_summary",
                        source_field=field, qualification="vendor_reference",
                        fetched_at=instant(i, 5), is_daily_summary=True)
            for i in range(151)
        ]
    return raw


def feeling(i, hour=9, **fields):
    return feedback(**fields).model_copy(update={"date": ago(i), "created_at": instant(i, hour)})


def test_feedback_is_explicit_and_aligned_to_the_same_local_afternoon():
    raw = records()
    result = feeling_calibration(raw, [])
    assert result["state"] == "INSUFFICIENT_DATA"
    assert result["estimate"] is None and result["eligible_days"] == 0
    rows = [
        feeling(1, feeling_score=1), feeling(1, 10, feeling_score=5), feeling(1, 11, notes="ignored"),
        feeling(2, feeling_score=3), feeling(3, physical_fatigue=5),
        feeling(4, behavior_tags=["illness"]), feeling(5, 6, feeling_score=1),
        feeling(6, 16, feeling_score=2), feeling(7, notes="not a score"),
        feeling(8, feeling_score=1).model_copy(update={"user_id": "other"}),
        feeling(9, feeling_score=2).model_copy(update={"date": ago(10)}),
        feeling(121, feeling_score=1), feeling(0, feeling_score=1),
    ]
    result = feeling_calibration(raw, rows[::-1])
    assert result["eligible_days"] == 3 and result["discomfort_days"] == 2
    assert result["coverage_ratio"] == .025 and result["window_days"] == 120
    assert result["estimate"] is None and "ignored" not in str(result)


@pytest.mark.parametrize("change", [
    {"fetched_at": None}, {"fetched_at": instant(1, 7).replace(tzinfo=None)},
    {"observed_at": instant(1, 7)}, {"source_scope": "device"}, {"unit": "other"},
    {"source_field": None}, {"qualification": None}, {"device_id": "new"},
    {"observed_at": instant(2, 1)}, {"observed_at": instant(1, 5) + timedelta(minutes=10)},
])
def test_late_missing_and_incomparable_nights_are_not_controls(change):
    raw = records()
    series = raw.series["sleep_rhr"]
    series[1] = replace(series[1], **change)
    result = feeling_calibration(raw, [feeling(1, feeling_score=5)])
    assert result["eligible_days"] == 0 and result["excluded_signal_days"] == 1


def test_only_forward_validation_can_enable_a_shadow_estimate():
    raw = records()
    labels = [feeling(i, feeling_score=2 if i % 4 == 0 else 5) for i in range(1, 81)]
    result = feeling_calibration(raw, labels)
    assert result["validation_days"] == 40
    assert result["brier"] < result["baseline_brier"]
    assert result["state"] == "SHADOW_ONLY" and .5 < result["estimate"] < 1
    assert result["group"] == "paired" and result["group_days"] == 20
    assert result == feeling_calibration(raw, labels + [feeling(0, feeling_score=1)])
    assert feeling_calibration(raw, labels[:59])["estimate"] is None
    assert feeling_calibration(raw, [feeling(i, feeling_score=5) for i in range(1, 80)])["estimate"] is None
    raw.as_of = instant(0, 5)
    assert feeling_calibration(raw, labels)["estimate"] is None


def test_spike_without_pair_has_no_estimate_without_its_own_examples():
    raw = records()
    for metric, value in (("sleep_rhr", 55), ("skin_temp_delta", 0), ("sleep_hrv", 98)):
        raw.series[metric][0] = replace(raw.series[metric][0], value=value)
    labels = [feeling(i, feeling_score=2 if i % 4 == 0 else 5) for i in range(1, 81)]
    result = feeling_calibration(raw, labels)
    assert result["group"] == "high_hrv_without_pair"
    assert result["group_days"] == 0 and result["estimate"] is None


def test_validation_on_other_groups_does_not_license_spikes():
    raw = records()
    for i in (0, *range(44, 81, 4)):
        for metric, value in (("sleep_rhr", 55), ("skin_temp_delta", 0), ("sleep_hrv", 98)):
            raw.series[metric][i] = replace(raw.series[metric][i], value=value)
    labels = [feeling(i, feeling_score=2 if i % 4 == 0 else 5) for i in range(1, 81)]
    result = feeling_calibration(raw, labels)
    assert result["brier"] < result["baseline_brier"] and result["group_days"] == 10
    assert result["estimate"] is None and result["group_validation_days"] == 0
