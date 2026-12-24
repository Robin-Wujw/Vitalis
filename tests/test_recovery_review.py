"""Synthetic multiday investigation, independent of a user's suggested explanation."""
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from xml.etree import ElementTree

import pytest

from tests.test_daily_recovery_evidence import DAY, NOW, ago
from tests.test_feeling_calibration import records
from vitalis.application.analysis import AnalysisDataset, AnalysisPolicy, AnalysisRequest, analyze_with_trace
from vitalis.application.report_sources import report_source_view
from vitalis.intelligence.recovery_review import build_recovery_review


def series(offsets=(15, 14, 13, 12)):
    raw = records()
    for metric, center, spread, deviation in (
        ("sleep_hrv", 64, 3, 40),
        ("sleep_rhr", 52, 2, 69),
        ("skin_temp_delta", 0, .1, .8),
    ):
        raw.series[metric] = [
            replace(p, value=deviation if i in offsets else center + (i % 7 - 3) * spread / 2)
            for i, p in enumerate(raw.series[metric][:60])
        ]
    return raw


def review(raw):
    return build_recovery_review(report_source_view(raw), "review-run")


def test_calendar_followup_never_borrows_next_mondays_shorter_sleep():
    raw = series((10, 9, 8, 7))
    for offset, minutes in ((10, 442), (9, 434), (8, 426), (7, 418)):
        raw.sleep_by_day[ago(offset)]["sleep_duration"] = minutes
    event, = review(raw).episodes
    first, second = event.week_parts
    assert first.week_start == ago(14)
    assert (first.start, first.end) == (ago(10), ago(8))
    assert first.sleep_days == 3 and first.sleep_coverage == 1
    assert first.sleep_minutes_range == (426, 442)
    assert (second.start, second.end) == (ago(7), ago(7))
    assert second.sleep_minutes_range == (418, 418)
    del raw.sleep_by_day[ago(9)]
    first = review(raw).episodes[0].week_parts[0]
    assert first.sleep_days == 2 and first.sleep_coverage == pytest.approx(2 / 3, abs=.0001)
    raw.sleep_by_day[ago(8)]["device_id"] = "another"
    assert review(raw).episodes[0].week_parts[0].sleep_minutes_range is None


def test_readme_plot_uses_the_same_synthetic_nights_as_the_cross_week_review():
    chart = ElementTree.parse(Path(__file__).parents[1] / "docs/examples/recovery-review.svg")
    snapshot = review(series((10, 9, 8, 7)))
    nights = snapshot.nights[-15:-1]
    assert [n.day.day for n in nights if n.signals] == [7, 8, 9, 10]
    for metric in ("hrv", "resting_hr", "skin_temperature_delta"):
        line = chart.find(f".//{{*}}polyline[@id='{metric}']")
        points = [tuple(map(float, item.split(","))) for item in line.attrib["points"].split()]
        assert len(points) == len(nights)
        for point, night in zip(points, nights, strict=True):
            assert point == pytest.approx((night.day.day, night.readings[metric].value))


def test_first_pass_finds_past_cross_week_change_even_with_an_unremarkable_latest_night():
    raw = series()
    trace = analyze_with_trace(AnalysisDataset(raw), AnalysisRequest(
        raw.user_id, DAY, "review-run", NOW, raw.timezone_name,
    ), AnalysisPolicy(raw.timezone_name))
    saved = trace.recovery_review
    assert saved.analysis_run_id == trace.result.daily.analysis_run_id == "review-run"
    assert saved.date_basis == "sleep_day" and saved.generated_at == NOW
    assert saved.period_start == ago(27) and saved.period_end == DAY
    assert len(saved.nights) == saved.comparable_days == 28
    assert len(saved.episodes) == 1
    event = saved.episodes[0]
    assert (event.start, event.last_signal) == (ago(15), ago(12))
    assert set(event.signals) == {"hrv", "resting_hr", "skin_temperature_delta"}
    assert event.flagged_days == 4
    assert saved.nights[-1].status == "NO_ALERT"
    assert not any(d.startswith("BODY_SIGNAL") for d in trace.result.daily.decision.drivers)
    first = saved.nights[-16]
    assert first.status == "WATCH" and saved.nights[-15].status == "WARNING"
    point = first.readings["skin_temperature_delta"]
    assert point.value == .8 and point.unit == "C"
    assert point.source == "zepp" and point.source_field == "skinTempCalibrated"
    assert point.qualification == "vendor_reference" and point.observed_at <= point.fetched_at <= NOW
    assert point.reference_start == ago(43) and point.reference_end == ago(16)
    assert point.reference_days == 28 and point.coverage_ratio == 1
    assert saved.nights[-15].readings["hrv"].reference_end == ago(16)
    assert first.previous_training is None
    assert first.sleep.value == raw.sleep_by_day[ago(15)]["sleep_duration"]
    assert saved.model_dump(mode="json") == review(raw).model_dump(mode="json")


def test_follow_up_reads_same_run_context_without_collapsing_missing_days_or_mixing_calendar_dates():
    raw = series((5, 4, 3, 2, 1))
    raw.training_by_day[ago(6)] = dict(source="zepp", total_duration=48, date=ago(6))
    for points in raw.series.values():
        points.pop(3)
    result = review(raw)
    assert [(e.start, e.last_signal) for e in result.episodes] == [(ago(5), ago(4)), (ago(2), ago(1))]
    assert result.comparable_days == 27
    assert result.nights[-4].status == "INSUFFICIENT_DATA"
    training = result.nights[-6].previous_training
    assert (training.day, training.date_basis, training.value, training.unit) == (ago(6), "activity_day", 48, "min")
    assert not result.nights[-5].previous_training


@pytest.mark.parametrize("change", [
    {"source_scope": "device"}, {"unit": "vendor_raw"}, {"qualification": "retained_raw"},
    {"observed_at": NOW + timedelta(hours=1)}, {"fetched_at": NOW + timedelta(days=1)},
    {"fetched_at": None}, {"source_field": "skinTempBaseLine"}, {"value": float("nan")},
    {"device_id": "new-device"}, {"observed_at": NOW - timedelta(days=1)},
])
def test_unqualified_or_incomparable_second_signal_does_not_create_an_episode(change):
    raw = series((0,))
    raw.series.pop("sleep_hrv")
    temp = raw.series["skin_temp_delta"]
    temp[0] = replace(temp[0], **change)
    result = review(raw)
    assert result.nights[-1].status == "INSUFFICIENT_DATA"
    assert not result.episodes


def test_insufficient_history_and_lone_metric_do_not_establish_normality_or_disease():
    raw = series((0,))
    raw.series = {"sleep_hrv": raw.series["sleep_hrv"]}
    result = review(raw)
    assert result.comparable_days == 0 and not result.episodes
    assert result.nights[-1].readings["hrv"].value == 40
    raw = series()
    raw.series = {m: points[:12] for m, points in raw.series.items()}
    result = review(raw)
    assert result.comparable_days == 0 and not result.episodes
    assert result.nights[-1].readings["hrv"].baseline is None


def test_descriptive_values_alone_do_not_establish_screening_coverage():
    raw = series(())
    raw.series = {m: [points[0], *points[2:20]] for m, points in raw.series.items()}
    # Baselines can be computed, but the two-night rule lacks yesterday and
    # the single-night rule needs at least 21 comparison nights.
    result = review(raw)
    assert result.nights[-1].readings["hrv"].baseline is not None
    assert result.nights[-1].status == "INSUFFICIENT_DATA"
    assert "no_evaluable_pair" in result.nights[-1].limitations


def test_zero_spread_temperature_and_missing_training_do_not_count_as_evidence():
    raw = series(())
    raw.series.pop("sleep_hrv")
    raw.series["skin_temp_delta"] = [replace(p, value=0) for p in raw.series["skin_temp_delta"]]
    raw.training_by_day[ago(1)] = dict(date=ago(1), source="zepp", total_duration=0)
    latest = review(raw).nights[-1]
    assert latest.previous_training is None and latest.status == "INSUFFICIENT_DATA"
    assert "flat_temperature_reference" in latest.limitations


def test_persisted_review_is_identical_to_api_projection_and_keeps_qualified_source(client):
    from vitalis.bootstrap import get_intelligence_command
    from vitalis.adapters.persistence import HealthRepository, session_scope
    from vitalis.domain.models import DailyMetric

    owner = "review-api-synthetic"
    raw = series()
    with session_scope() as db:
        repo = HealthRepository(db)
        repo.upsert_user(owner)
        repo.bind_source_mode(owner, "mock")
        repo.save_daily_metrics([
            DailyMetric(user_id=owner, date=p.day, metric=metric, value=p.value, unit=p.unit,
                        source_scope=p.source_scope, source_field=p.source_field, observed_at=p.observed_at,
                        fetched_at=p.fetched_at, qualification=p.qualification)
            for metric, points in raw.series.items() for p in points
        ])
    run = get_intelligence_command().analyze(owner, DAY)
    params = {"day": str(DAY), "start": str(ago(15)), "end": str(ago(12))}
    path = "/api/intelligence/recovery-review"
    assert client.get(path, params=params, authenticate=False).status_code == 401
    response = client.get(path, params=params, headers={"X-User-Id": owner})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["analysis_run_id"] == run.run.id and payload["source_mode"] == "mock"
    assert len(payload["episodes"]) == 1 and payload["episodes"][0]["flagged_days"] == 4
    with session_scope() as db:
        saved = HealthRepository(db).latest_analysis_snapshot(owner, "recovery_review", DAY)
        assert payload["nights"] == saved.payload["nights"][-16:-12]
    assert len(payload["timeline"]) == 28
    assert all(n["stream"] == 1 for n in payload["timeline"])
    assert len(response.content) < 30_000


def test_two_different_devices_and_duplicate_revisions_cannot_be_combined():
    raw = series((0,))
    raw.series.pop("sleep_hrv")
    temp = raw.series["skin_temp_delta"]
    raw.series["skin_temp_delta"] = [replace(p, device_id="other") for p in temp]
    assert not review(raw).episodes
    raw.series["skin_temp_delta"] = temp + [replace(temp[0], value=-.1)]
    assert not review(raw).episodes


def test_old_revision_after_cutoff_cannot_hide_current_observation_and_input_order_is_immaterial():
    raw = series()
    result = review(raw)
    for points in raw.series.values():
        points.append(replace(points[13], fetched_at=NOW + timedelta(hours=1)))
        points.reverse()
    assert review(raw) == result


def test_recovery_review_route_is_read_only_scoped_and_uses_last_good(client):
    from vitalis.bootstrap import get_intelligence_command, get_intelligence_action
    from vitalis.adapters.persistence import HealthRepository, session_scope
    from vitalis.intelligence.contracts import SubjectiveFeedbackInput

    user = "review-synthetic"
    with session_scope() as db:
        HealthRepository(db).upsert_user(user)
    headers = {"X-User-Id": user}

    def get(owner=headers, **extra):
        return client.get("/api/intelligence/recovery-review", headers=owner,
                          params={"day": str(DAY), **extra})

    assert get().status_code == 404
    run = get_intelligence_command().analyze(user, DAY)
    response = get()
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["state"] == "current" and payload["analysis_run_id"] == run.run.id
    assert payload["comparable_days"] == 0 and not payload["episodes"]
    assert "nights" not in payload and "user_id" not in payload
    assert payload["latest"]["status"] == "INSUFFICIENT_DATA"
    assert get({"X-User-Id": "another-review-user"}).status_code == 404
    for params in (dict(start=DAY), dict(start=ago(7), end=DAY), dict(start=DAY, end=ago(1)),
                   dict(start=ago(28), end=ago(27)), dict(start=DAY, end=DAY + timedelta(days=1))):
        rejected = get(**params)
        assert rejected.status_code == 422 and rejected.json()["failure_code"]
    details = get(start=ago(6), end=DAY).json()
    assert len(details["nights"]) == 7 and details["analysis_run_id"] == run.run.id
    get_intelligence_action().log_feedback(user, SubjectiveFeedbackInput(date=DAY, physical_fatigue=3))
    after = get().json()
    assert after["state"] in {"queued", "stale"}
    assert after["analysis_run_id"] == run.run.id
    with session_scope() as db:
        assert len(HealthRepository(db).analysis_runs(user, DAY, DAY)) == 1
