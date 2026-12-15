"""Synthetic observations, never raw device or user data."""

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event

from vitalis.adapters.persistence import HealthRepository, session_scope
from vitalis.application.report_sources import report_source_view
from vitalis.domain import MetricSample
from vitalis.intelligence.daytime import daytime_summary, summarize_daytime_samples
from vitalis.intelligence.profile import ProfileLoader, RawDailyProfile

DAY = date(2026, 8, 21)
ZONE = "Asia/Singapore"
USER = "synthetic-daytime"


def at(offset, hour, minute=0):
    local = datetime.combine(DAY - timedelta(days=offset), time(hour, minute), ZoneInfo(ZONE))
    return local.astimezone(UTC)


def samples(offset, start=9, end=12, *, metric="heart_rate", value=None):
    heart = metric == "heart_rate"
    if value is None:
        value = (70 if heart else 40) + (18 if not offset else (-1) ** offset * 2)
    return [
        MetricSample(
            user_id=USER, source="zepp", source_scope="user_fused" if heart else "user_summary",
            metric=metric, timestamp=at(offset, hour, minute) + timedelta(seconds=0 if heart else 23),
            value=value, unit="bpm" if heart else "score", fetched_at=at(offset, end),
            source_field="band_data.data_hr" if heart else "all_day_stress.data",
            qualification=None if heart else "vendor_selected",
        )
        for hour in range(start, end) for minute in range(0, 60, 10)
    ]


def profile(days=14, *, cutoff=at(0, 12)):
    raw = RawDailyProfile(USER, DAY, cutoff, ZONE)
    for offset in range(days + 1):
        raw.daytime_windows.extend(summarize_daytime_samples(samples(offset), ZONE))
    return raw


def heart(raw):
    return daytime_summary(raw)["windows"][0]["metrics"]["heart_rate"]


def test_daytime_compares_only_completed_local_windows_and_prior_distinct_days():
    raw = profile(29)
    result = daytime_summary(raw)
    assert result["status"] == "AVAILABLE" and result["date_basis"] == "calendar_day"
    assert result["reference_start"] == str(DAY - timedelta(days=28))
    assert result["reference_end"] == str(DAY - timedelta(days=1))
    assert result["elevated_windows"] == ["09:00–12:00"] and len(result["windows"]) == 1
    point = heart(raw)
    assert point["value"] == 88 and point["reference"] == 70 and point["reference_days"] == 28
    assert point["coverage_ratio"] == 1 and point["direction"] == "above"
    assert point["sample_count"] == point["observed_minutes"] == 18
    assert point["unit"] == "bpm" and point["source_scope"] == "user_fused"
    assert point["fetched_at"] == raw.as_of.isoformat() and point["source_field"] == "band_data.data_hr"
    assert "静息" not in result["summary"] and "心率" in result["summary"]
    raw.as_of -= timedelta(seconds=1)
    assert daytime_summary(raw)["windows"] == []
    raw.as_of = at(-1, 10)
    assert len(daytime_summary(raw)["windows"]) == 4


@pytest.mark.parametrize("change", [
    {"source": "other"}, {"source_scope": "device"}, {"source_scope": "unknown"},
    {"unit": "score"}, {"source_scope": "user_summary"}, {"device_id": "different"},
    {"fetched_at": at(0, 12, 1)}, {"fetched_at": None}, {"observed_at": at(1, 12)},
    {"source_field": "other"}, {"qualification": "retained_raw"},
])
def test_changed_source_stale_or_late_reference_day_cannot_fill_history(change):
    raw = profile()
    raw.daytime_windows[1] = replace(raw.daytime_windows[1], **change)
    assert heart(raw)["status"] == "INSUFFICIENT_DATA"
    assert daytime_summary(raw)["summary"] is None


def test_samples_in_a_burst_do_not_outweigh_independent_minutes():
    rows = samples(0)
    spikes = [rows[0].model_copy(update={"value": 195, "sample_ordinal": i}) for i in range(1, 60)]
    assert not summarize_daytime_samples(spikes, ZONE)
    assert not summarize_daytime_samples(samples(0)[:6], ZONE)
    raw = profile()
    raw.daytime_windows[0] = summarize_daytime_samples(rows + spikes, ZONE)[0]
    assert heart(raw)["value"] == 88 and heart(raw)["observed_minutes"] == 17
    raw.daytime_windows[0] = replace(raw.daytime_windows[0], value=73)
    assert heart(raw)["direction"] == "near" and daytime_summary(raw)["summary"] is None


def test_partial_current_stream_is_descriptive_only_and_never_a_reference():
    raw = profile(days=13)
    raw.daytime_windows = raw.daytime_windows[1:]
    for offset in (0, 14):
        rows = samples(offset, value=115)[:-2]  # Only one minute in the last half hour.
        raw.daytime_windows.extend(summarize_daytime_samples(rows, ZONE, keep_partial=True))
    point = heart(raw)
    assert point["status"] == "INSUFFICIENT_DATA" and point["direction"] is None and "reference" not in point
    assert point["reason"] == "insufficient_current_samples"
    measured = point["partial_observation"]
    assert measured["value"] == 115 and measured["observed_minutes"] == measured["sample_count"] == 16
    assert measured["observed_at"] == at(0, 11, 30).isoformat() and measured["expected_minutes"] == 180
    assert measured["source_field"] == "band_data.data_hr" and measured["fetched_at"] == raw.as_of.isoformat()
    assert daytime_summary(raw, show_context=True)["summary"] is None
    raw.daytime_windows.extend(summarize_daytime_samples(samples(0), ZONE))
    assert heart(raw)["reference_days"] == 13
    assert "partial_observation" not in heart(raw)


def test_partial_observations_exclude_training_ambiguity_and_late_data():
    raw = profile(days=0)
    raw.daytime_windows = summarize_daytime_samples(samples(0)[:-2], ZONE, keep_partial=True)
    point, = raw.daytime_windows
    for extra in ({"fetched_at": at(0, 13)}, {"source_scope": "device"}, {"day": DAY - timedelta(days=1)}):
        raw.daytime_windows = [replace(point, **extra)]
        assert "partial_observation" not in heart(raw)
    raw.daytime_windows = [point, replace(point, source_scope="user_summary")]
    assert "partial_observation" not in heart(raw)
    raw.daytime_windows = [point]
    raw.workouts = [{"source": "zepp", "started_at": at(0, 10), "data": {"duration": 10}}]
    assert "partial_observation" not in heart(raw)
    assert not summarize_daytime_samples(samples(0)[:1] * 20, ZONE, keep_partial=True)
    assert not summarize_daytime_samples(samples(0, metric="stress")[:4], ZONE, keep_partial=True)


def test_workout_and_recovery_window_exclude_current_or_reference_day():
    raw = profile()
    workout = {"source": "zepp", "started_at": at(0, 7, 31), "data": {"duration": 30}}
    raw.workouts = [workout]
    assert heart(raw)["status"] == "INSUFFICIENT_DATA"
    workout["started_at"] = at(0, 7, 30)
    assert heart(raw)["direction"] == "above"  # exactly 60 min since the end
    workout.update(started_at=at(1, 10))
    assert heart(raw)["reference_days"] == 13 and daytime_summary(raw)["summary"] is None
    workout["data"]["fetched_at"] = at(0, 13).isoformat()
    assert heart(raw)["reference_days"] == 14
    projected = report_source_view(raw)
    assert heart(projected)["reference_days"] == 14


def test_training_without_a_time_does_not_count_as_a_rest_day():
    raw = profile()
    raw.training_by_day[DAY] = {"source": "zepp", "workout_count": 1}
    assert heart(raw)["reason"] == "training_overlap"
    raw.training_by_day[DAY]["fetched_at"] = at(0, 14)
    assert heart(raw)["status"] == "AVAILABLE"


def test_one_day_cannot_substitute_for_another_clock_window_or_stream():
    raw = profile(cutoff=at(0, 18))
    for offset in range(15):
        raw.daytime_windows.extend(summarize_daytime_samples(
            samples(offset, 12, 14, value=100) + samples(offset, 14, 18, value=115), ZONE))
    result = daytime_summary(raw)
    assert result["elevated_windows"] == ["09:00–12:00"]
    assert [w["metrics"]["heart_rate"]["reference"] for w in result["windows"]] == [70, 100, 115]
    raw.daytime_windows += [replace(p, source_scope="user_summary") for p in raw.daytime_windows]
    assert heart(raw)["status"] == "INSUFFICIENT_DATA"
    assert daytime_summary(raw)["summary"] is None


def test_previous_day_workout_can_exclude_only_the_windows_it_overlaps():
    raw = profile(cutoff=at(0, 14))
    for offset in range(15):
        raw.daytime_windows.extend(summarize_daytime_samples(samples(offset, 12, 14), ZONE))
    raw.workouts = [{"source": "zepp", "started_at": at(1, 23),
                     "data": {"elapsed_time_seconds": 10 * 3600, "duration": 5}}]
    result = daytime_summary(raw)
    assert heart(raw)["status"] == "INSUFFICIENT_DATA"
    assert result["elevated_windows"] == ["12:00–14:00"]


def test_no_queries_until_a_window_has_closed_and_no_history_without_today(monkeypatch):
    with session_scope() as db:
        repo = HealthRepository(db)
        calls = []
        monkeypatch.setattr(repo, "daytime_sample_rows", lambda *args: calls.append(args) or [])
        raw = profile(cutoff=at(0, 11, 59))
        loader = ProfileLoader(repo)
        loader._add_daytime_windows(raw, DAY - timedelta(days=179))
        assert not calls
        raw.as_of = at(0, 12)
        loader._add_daytime_windows(raw, DAY - timedelta(days=179))
        assert [call[1] for call in calls] == ["heart_rate", "stress"]


def test_evening_last_sample_and_partial_median_use_the_same_fetch_cutoff():
    user = "partial-evening-synthetic"
    with session_scope() as db:
        repo = HealthRepository(db)
        repo.upsert_user(user)
        rows = [r.model_copy(update={"user_id": user}) for r in samples(0, 14, 18)]
        rows[-2:] = [r.model_copy(update={"fetched_at": at(0, 21, 5)}) for r in rows[-2:]]
        repo.save_metric_samples(rows)
        loader = ProfileLoader(repo)
        for cutoff, expected in [(at(0, 21), 30), (at(0, 21, 5), 50)]:
            raw = RawDailyProfile(user, DAY, cutoff, ZONE)
            loader._add_sample_window_summaries(raw)
            loader._add_daytime_windows(raw, DAY)
            latest = raw.sample_window_summaries["heart_rate"].last_observed_at
            assert latest.replace(tzinfo=UTC) == at(0, 17, expected)
            point = daytime_summary(report_source_view(raw))["windows"][2]["metrics"]["heart_rate"]
            assert ("partial_observation" in point) == (expected == 30)
        db.rollback()


def test_default_profile_reads_qualified_minutes_by_index_without_leaking_into_sleep():
    statements = []
    with session_scope() as db:
        repo = HealthRepository(db)
        repo.upsert_user(USER)
        rows = [r for i in range(15) for metric in ("heart_rate", "stress") for r in samples(i, metric=metric)]
        rows += [r.model_copy(update={"user_id": "someone-else", "value": 120}) for r in samples(0)]
        rows += [r.model_copy(update={"source_scope": "device", "device_id": "watch", "value": 170})
                 for r in samples(0)]
        rows += [r.model_copy(update={"fetched_at": at(0, 13)}) for r in samples(15)]
        rows += samples(0, 12, 14, value=170)
        repo.save_metric_samples(rows)

        def capture(conn, cursor, statement, parameters, *args):
            if "metric_samples.timestamp IN (" in statement:
                statements.append((statement, parameters))

        connection = db.connection()
        event.listen(connection, "before_cursor_execute", capture)
        try:
            raw = ProfileLoader(repo).load(USER, DAY, as_of=at(0, 12), timezone_name=ZONE)
        finally:
            event.remove(connection, "before_cursor_execute", capture)
        assert statements
        sql, params = statements[0]
        plan = connection.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).all()
        assert any("SEARCH metric_samples" in row[-1] and "timestamp=?" in row[-1] for row in plan)
        db.rollback()

    assert len(raw.daytime_windows) == 30 and not raw.heart_rate_samples
    result = daytime_summary(report_source_view(raw))
    first = result["windows"][0]
    assert first["elevated"] == ["heart_rate", "stress"]
    assert first["metrics"]["heart_rate"]["reference_days"] == 14
    assert first["metrics"]["stress"]["value"] == 58
    assert "心率" in result["summary"] and "压力" in result["summary"]
    assert "诊断" not in result["summary"]
