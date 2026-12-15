"""Synthetic end-of-activity device observations, never a watch recovery test."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from vitalis.application.report_sources import report_source_view
from vitalis.intelligence.analyzers import TrainingAnalyzer
from vitalis.intelligence.profile import ProfileLoader, RawDailyProfile, SeriesPoint
from vitalis.time import local_day

ZONE = "Asia/Singapore"
END = datetime(2026, 10, 7, 10, tzinfo=UTC)
ORIGIN = "ACTIVE_ORIGIN_DATA.content[3]"


def workout(end=END, *, key="track", seconds=1800):
    start = end - timedelta(seconds=seconds)
    return {
        "source": "zepp", "workout_id": key, "vendor_source": "not-a-device",
        "started_at": start, "local_day": local_day(start, ZONE),
        "data": {"type": "other", "duration": seconds // 60, "ended_at": end.isoformat(),
                 "fetched_at": (end + timedelta(seconds=5)).isoformat(), "paused_time_seconds": 0},
    }


def sample(offset, bpm, device="synthetic-a", *, field="SEC_HR", end=END):
    stamp = end + timedelta(seconds=offset)
    return SeriesPoint("heart_rate", bpm, "bpm", local_day(stamp, ZONE), stamp, "zepp", "device",
                       device, source_field=field, fetched_at=stamp + timedelta(seconds=1),
                       qualification="device_observed")


def profile(*points, end=END):
    item = workout(end)
    raw = RawDailyProfile("test-postexercise", item["local_day"], timezone_name=ZONE,
                          as_of=end + timedelta(hours=1), workouts=[item])
    raw.workout_heart_rates = list(points)
    return raw


def readings(raw):
    from vitalis.intelligence.workout_recovery import workout_heart_rate_recovery

    return workout_heart_rate_recovery(raw, raw.workouts[0])


def test_two_devices_are_independent_and_report_actual_times_coverage_and_signed_changes():
    raw = profile(sample(-30, 162), sample(-3, 150), sample(57, 124), sample(60, 125),
                  sample(119, 119), sample(182, 110), sample(0, 144, "synthetic-b"), sample(62, 145, "synthetic-b"))
    raw.device_models = {"SYNTHETIC-A": "Watch", "SYNTHETIC-B": "Strap"}
    a, b = readings(raw)
    assert (a["device_label"], b["device_label"]) == ("Watch", "Strap")
    assert a["status"] == "AVAILABLE" and a["unit"] == "bpm" and a["source_field"] == "SEC_HR"
    assert a["end_bpm"] == 150 and a["end_observed_at"] == END - timedelta(seconds=3)
    assert a["end_fetched_at"] == END - timedelta(seconds=2) and a["ended_at"] == END
    assert a["coverage_ratio"] == 1 and a["sample_count"] == 3 and a["missing_minutes"] == []
    assert [(p["minute"], p["drop_bpm"], p["offset_seconds"]) for p in a["points"]] == [
        (1, 25, 0), (2, 31, -1), (3, 40, 2)]
    assert b["status"] == "PARTIAL" and b["missing_minutes"] == [2, 3]
    assert b["sample_count"] == 1 and b["coverage_ratio"] == pytest.approx(1 / 3, abs=.0001)
    point, = b["points"]
    assert point["observed_at"] == END + timedelta(seconds=62) and point["fetched_at"] > point["observed_at"]
    assert point["drop_bpm"] == -1 and point["bpm"] == 145 and point["elapsed_seconds"] == 62
    assert b["limitations"]
    assert readings(replace(raw, workout_heart_rates=list(reversed(raw.workout_heart_rates)))) == [a, b]


def test_no_cross_device_or_source_pairing_and_no_reuse_at_window_boundary():
    raw = profile(sample(-30, 150), sample(90, 125), sample(90, 125), sample(180, 120, "other"),
                  sample(120, 100, field=ORIGIN), sample(0, 100, "unmatched"), sample(211, 70))
    matched = [row for row in readings(raw) if row["points"]]
    assert len(matched) == 1 and matched[0]["sample_count"] == 1
    assert matched[0]["points"][0]["elapsed_seconds"] == 90
    assert matched[0]["points"][0]["drop_bpm"] == 25
    assert "synthetic-a" not in matched[0]["device_label"]
    raw.workout_heart_rates.append(sample(90, 95))
    assert not any(row["points"] for row in readings(raw))


def test_device_uses_its_best_covered_single_archive_with_second_samples_winning_ties():
    raw = profile(sample(0, 154), sample(60, 138), sample(0, 149, field=ORIGIN),
                  sample(60, 130, field=ORIGIN), sample(120, 118, field=ORIGIN))
    row, = readings(raw)
    assert row["source_field"] == ORIGIN and row["end_bpm"] == 149 and row["sample_count"] == 2
    raw.workout_heart_rates.append(sample(120, 121))
    row, = readings(raw)
    assert row["source_field"] == "SEC_HR" and row["end_bpm"] == 154


def test_identity_aliases_deduplicate_finished_series_without_splicing_measurements():
    raw = profile(sample(0, 152), sample(60, 140), sample(0, 143, "serial", field=ORIGIN),
                  sample(120, 125, "serial", field=ORIGIN))
    raw.device_inventory = [{"source": "zepp", "device_id": "synthetic-a", "aliases": ["SERIAL"]}]
    row, = readings(raw)
    assert row["device_id"] == "synthetic-a" and row["sample_count"] == 1
    assert row["physical_device_id"] == "synthetic-a"
    assert row["points"][0]["minute"] == 1
    raw.device_inventory.append({"source": "zepp", "device_id": "synthetic-b", "aliases": ["serial"]})
    assert len(readings(raw)) == 2


def test_next_morning_can_pair_yesterdays_late_device_samples_without_moving_the_activity_day():
    raw = profile(sample(0, 150), sample(60, 125))
    raw.day += timedelta(days=1)
    raw.as_of += timedelta(days=1)
    raw.workout_heart_rates = [replace(r, fetched_at=raw.as_of) for r in raw.workout_heart_rates]
    raw.device_inventory = [{"source": "zepp", "device_id": "synthetic-a", "aliases": ["AA:BB:CC:DD:EE:FF"]}]
    raw.device_models = {"SYNTHETIC-A": "Watch AABBCCDDEEFF"}
    row, = readings(raw)
    assert row["points"][0]["drop_bpm"] == 25 and row["ended_at"] == END
    assert "AABB" not in row["device_label"]
    raw.day += timedelta(days=1)
    assert readings(raw) == []


@pytest.mark.parametrize("bad", [
    {"source_scope": "user_fused"}, {"source_scope": "unknown"}, {"device_id": ""},
    {"source": "another"}, {"unit": "ms"}, {"source_field": "band_data.data_hr"},
    {"value": 0}, {"value": float("nan")}, {"value": 255}, {"qualification": "unattributed_raw"},
    {"fetched_at": END + timedelta(days=1)}, {"fetched_at": None}, {"fetched_at": END - timedelta(seconds=5)},
    {"is_daily_summary": True}, {"observed_minutes": 1},
])
def test_unverified_or_unavailable_end_readings_cannot_be_rescued_by_workout_or_vendor_source(bad):
    raw = profile(replace(sample(0, 155), **bad), sample(-31, 170), sample(60, 120))
    raw.workouts[0].update(vendor_source="synthetic-a", samples=[sample(0, 158)])
    assert readings(raw) == []


def test_never_derive_end_from_duration_last_sample_or_unavailable_summary():
    raw = profile(sample(0, 156), sample(60, 122))
    data = raw.workouts[0]["data"]
    data.pop("ended_at")
    assert readings(raw) == []
    data.update(ended_at=END, fetched_at=raw.as_of + timedelta(seconds=1))
    assert readings(raw) == []
    data.update(fetched_at=END)
    raw.as_of = END + timedelta(seconds=50)
    assert not any(row["points"] for row in readings(raw))


def test_pause_overlap_and_subsequent_session_bound_the_recovery_window():
    raw = profile(sample(0, 156), sample(60, 122), sample(120, 113), sample(180, 109))
    item = raw.workouts[0]
    item["data"]["paused_time_seconds"] = 15
    assert readings(raw) == []
    item["detail"] = {"pauses": [{"started_at": END - timedelta(seconds=15), "duration_seconds": 15}]}
    assert readings(raw) == []
    item["detail"]["pauses"][0]["started_at"] = END - timedelta(minutes=4)
    item["detail"]["fetched_at"] = raw.as_of + timedelta(minutes=1)
    assert readings(raw) == []
    item["detail"]["fetched_at"] = END + timedelta(minutes=1)
    assert readings(raw)[0]["sample_count"] == 3
    raw.workouts.append(workout(END + timedelta(seconds=210), key="second", seconds=120))
    assert [p["minute"] for p in readings(raw)[0]["points"]] == [1]
    raw.workouts.append(workout(END + timedelta(seconds=30), key="overlap", seconds=120))
    assert readings(raw) == []


def test_local_midnight_prevents_cross_day_pairing():
    end = END.replace(hour=15, minute=58, second=42)
    raw = profile(sample(0, 156, end=end), sample(60, 121, end=end), sample(120, 112, end=end), end=end)
    assert [p["minute"] for p in readings(raw)[0]["points"]] == [1]
    next_day = end + timedelta(minutes=2)
    assert readings(profile(sample(-1, 156, end=next_day), sample(60, 123, end=next_day), end=next_day)) == []


def test_loading_workout_windows_only_uses_owner_verified_archives_and_leaves_account_streams_unchanged():
    from vitalis.adapters.persistence import HealthRepository, session_scope
    from vitalis.adapters.persistence.source_journal import (
        SourceJournalRepository,
        SourceRecordInput,
    )
    from vitalis.domain import MetricSample, Workout

    user = "postexercise-synthetic"
    with session_scope() as db:
        repo = HealthRepository(db)
        repo.upsert_user(user)
        repo.bind_source_mode(user, "mock")

        def journal(stream, key):
            record = SourceJournalRepository(db).append(SourceRecordInput(
                user_id=user, source="zepp", source_mode="mock", stream=stream, record_id=key,
                observed_start=END - timedelta(hours=1), observed_end=END + timedelta(minutes=5),
                fetched_at=END + timedelta(minutes=6), payload={"mock": key},
            ))
            db.info["active_source_record_id"] = record.id

        journal("workouts", "synthetic-summary")
        repo.save_workout(Workout(user_id=user, workout_id="track", started_at=END - timedelta(minutes=20),
                                  ended_at=END, duration=20, paused_time_seconds=0))
        for stream, key, device in (("dense_archive", "dense_archive:SEC_HR:synthetic", "one"),
                                    ("dense_archive", "dense_archive:ACTIVE_ORIGIN_DATA:synthetic", "two"),
                                    ("other", "mystery", "three")):
            journal(stream, key)
            origin = device == "two"
            repo.save_metric_samples([MetricSample(
                user_id=user, metric="heart_rate", unit="bpm", value=bpm, source_scope="device", device_id=device,
                timestamp=END + timedelta(seconds=offset), source_field=ORIGIN if origin else None,
                qualification="device_observed" if origin else None,
            ) for offset, bpm in ((-600, 154), (-1, 152), (60, 128), (120, 119), (180, 111), (240, 105))])
        db.info.pop("active_source_record_id")
        raw = ProfileLoader(repo).load(user, local_day(END, ZONE), as_of=END + timedelta(hours=2), timezone_name=ZONE)
        assert len(raw.workout_heart_rates) == 8
        view = report_source_view(raw)
        assert not view.heart_rate_samples
        training = TrainingAnalyzer().analyze(view, {})
        result = training.recent_workouts[0].heart_rate_recovery
        assert [row["device_id"] for row in result] == ["one", "two"]
        assert all(row["points"][0]["drop_bpm"] == 24 for row in result)
        assert len({row["device_label"] for row in result}) == 2
        assert "device_id" in training.model_dump_json()
        control = TrainingAnalyzer().analyze(replace(view, workout_heart_rates=[]), {})
        assert training.model_dump(exclude={"recent_workouts"}) == control.model_dump(exclude={"recent_workouts"})
