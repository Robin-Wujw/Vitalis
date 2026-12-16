"""The morning report follows the wake time inside one bounded window."""

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from vitalis.adapters.persistence import init_db
from vitalis.adapters.persistence.models import (
    AnalysisRun, MetricSample, NotificationDelivery, SleepRecord, SyncAttempt, SyncChunk, User,
)
from vitalis.adapters.persistence.repositories import _current_analysis_config_digest
from vitalis.config import settings
from vitalis.intelligence import contracts
from vitalis.scheduler import jobs

DAY = date(2026, 10, 14)
ZONE = ZoneInfo("Asia/Shanghai")
USUAL_MINUTES = 440


def local(hour: int, minute: int = 0) -> datetime:
    return datetime(DAY.year, DAY.month, DAY.day, hour, minute, tzinfo=ZONE).astimezone(timezone.utc)


@pytest.fixture
def wake(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{(tmp_path / 'wake.db').as_posix()}",
        connect_args={"check_same_thread": False},
    )
    init_db(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    with factory.begin() as db:
        db.add(User(id="owner"))
        # Fourteen ordinary nights: a usual night of 440 minutes.
        for offset in range(1, 15):
            night = DAY - timedelta(days=offset)
            db.add(SleepRecord(user_id="owner", date=night, data={
                "source_scope": "user_fused", "date": night.isoformat(), "sleep_duration": USUAL_MINUTES, "wake_time": "08:36:00",
            }))

    @contextmanager
    def isolated_session_scope():
        with factory.begin() as db:
            yield db

    state = SimpleNamespace(now=local(7, 0), queued=[], status="queued", written=0)

    def sync_user(user_id, days, label, *, trigger_ref=None, repository=None, sleep_only=False):
        assert repository is not None
        state.queued.append((label, days, trigger_ref, sleep_only, state.now))
        repository.db.add(SyncAttempt(
            id=f"attempt-{len(state.queued)}", user_id=user_id, trigger=label,
            trigger_ref=trigger_ref, request_key=f"request-{len(state.queued)}",
            window_start=datetime(2026, 10, 13, 16), window_end=datetime(2026, 10, 14, 16),
            status=state.status, records_written=state.written,
            timezone="Asia/Shanghai",
            created_at=state.now.replace(tzinfo=None),
        ))
        repository.db.flush()
        return f"attempt-{len(state.queued)}"

    monkeypatch.setattr("vitalis.adapters.persistence.session_scope", isolated_session_scope)
    monkeypatch.setattr(settings, "timezone", "Asia/Shanghai")
    monkeypatch.setattr(settings, "morning_wake_poll_interval_seconds", 900)
    monkeypatch.setattr(settings, "morning_wake_max_probes", 22)
    monkeypatch.setattr(jobs, "_get_authorized_users", lambda: {"owner"})
    monkeypatch.setattr(jobs, "_sync_user", sync_user)
    state.factory = factory
    yield state
    engine.dispose()


def add_sleep_read(db, attempt_id: str, at: datetime, *, legacy=False) -> None:
    """The dispatcher's successful read of the day's band summary for one attempt."""
    start = datetime(DAY.year, DAY.month, DAY.day, tzinfo=ZONE).astimezone(timezone.utc)
    data_until = db.scalar(select(func.max(MetricSample.timestamp)).where(
        MetricSample.user_id == "owner", MetricSample.metric == "heart_rate",
        MetricSample.timestamp >= start.replace(tzinfo=None),
        MetricSample.timestamp <= at.replace(tzinfo=None),
    ))
    stages = {"sleep_dates": [DAY.isoformat()], "heart_rate_seen_until": {
        DAY.isoformat(): data_until.replace(tzinfo=timezone.utc).isoformat(),
    } if data_until else {}}
    sleep = db.scalar(select(SleepRecord.data).where(SleepRecord.user_id == "owner", SleepRecord.date == DAY))
    if not legacy and sleep and sleep.get("source_scope") == "user_fused":
        stages["main_sleep_by_day"] = {DAY.isoformat(): {
            key: sleep.get(key) for key in ("sleep_duration", "wake_time", "out_of_bed_at")
        }}
    db.add(SyncChunk(
        attempt_id=attempt_id, stable_key=f"sleep:{attempt_id}", stream="sleep",
        health_stream="sleep", status="succeeded",
        window_start=start.replace(tzinfo=None),
        window_end=(start + timedelta(days=1)).replace(tzinfo=None),
        started_at=at.astimezone(timezone.utc).replace(tzinfo=None),
        finished_at=at.astimezone(timezone.utc).replace(tzinfo=None),
        fetch_status="success", parse_status="success", write_status="success", records_written=1,
        stages=stages,
    ))


def read_sleep(state, at: datetime) -> None:
    """A sync outside the probes read the day's sleep at ``at``."""
    with state.factory.begin() as db:
        attempt_id = f"read-{at:%H%M}"
        db.add(SyncAttempt(
            id=attempt_id, user_id="owner", trigger="freshness", request_key=attempt_id,
            window_start=datetime(2026, 10, 13, 16), window_end=datetime(2026, 10, 14, 16),
            status="succeeded", created_at=at.astimezone(timezone.utc).replace(tzinfo=None),
            timezone="Asia/Shanghai",
        ))
        db.flush()
        add_sleep_read(db, attempt_id, at)


def run_until(state, end: datetime, *, step=timedelta(minutes=1), on_tick=None, probe_status="succeeded"):
    """Advance the worker clock minute by minute, finishing probes as a dispatcher would."""
    while state.now < end:
        if on_tick is not None:
            on_tick(state.now)
        jobs.morning_wake_job(now=state.now)
        with state.factory.begin() as db:
            db.query(SyncAttempt).filter_by(trigger="readiness_probe", status="queued").update(
                {"status": "succeeded"}
            )
            for row in db.query(SyncAttempt).filter(
                SyncAttempt.trigger == jobs.MORNING_PROBE_TRIGGER,
                SyncAttempt.status == "queued",
            ):
                row.status = probe_status
                if probe_status == "succeeded":
                    add_sleep_read(db, row.id, state.now)
        state.now += step


def store_sleep(state, wake_time: str, minutes: int) -> None:
    with state.factory.begin() as db:
        row = db.query(SleepRecord).filter_by(user_id="owner", date=DAY).one_or_none()
        data = {"date": DAY.isoformat(), "sleep_duration": minutes, "wake_time": wake_time}
        if row is None:
            db.add(SleepRecord(user_id="owner", date=DAY, data=data))
        else:
            row.data = data


def forget_usual_nights(state) -> None:
    with state.factory.begin() as db:
        db.query(SleepRecord).filter(SleepRecord.user_id == "owner", SleepRecord.date < DAY).delete()


def upload_heart_rate(state, start: datetime, end: datetime) -> None:
    """Minute heart rate the phone uploads with the band data, up to ``end``."""
    with state.factory.begin() as db:
        moment = start
        while moment <= end:
            db.add(MetricSample(
                user_id="owner", metric="heart_rate", value=52.0, unit="bpm",
                timestamp=moment.astimezone(timezone.utc).replace(tzinfo=None),
            ))
            moment += timedelta(minutes=1)


def probes(state):
    return [item for item in state.queued if item[0] == jobs.MORNING_PROBE_TRIGGER]


def morning_syncs(state):
    return [item for item in state.queued if item[0] == "morning"]


@pytest.mark.parametrize(("wake_at", "written_at"), [((8, 40), (8, 50)), ((9, 57), (10, 6))])
def test_morning_sync_starts_once_the_stored_wake_is_an_hour_old(wake, wake_at, written_at, monkeypatch):
    from vitalis.adapters.persistence import HealthRepository
    monkeypatch.setattr(HealthRepository, "training_history_coverage", lambda *a, **kw: {"status": "COMPLETE"})
    wake.now = local(7, 25)
    written = local(*written_at)
    settled = local(*wake_at) + timedelta(hours=1)

    def arrive(now):
        if now == written:
            store_sleep(wake, f"{wake_at[0]:02d}:{wake_at[1]:02d}:00", 470)
        if now == settled:
            upload_heart_rate(wake, settled, settled)

    run_until(wake, local(12, 30), on_tick=arrive)

    syncs = morning_syncs(wake)
    assert len(syncs) == 1
    label, days, ref, sleep_only, queued_at = syncs[0]
    assert (days, ref, sleep_only) == (2, f"morning:{DAY.isoformat()}:1", False)
    # One extra probe reads the source as soon as the wake time is an hour old.
    probe_times = [item[4] for item in probes(wake)]
    assert probe_times[-1] == settled
    assert queued_at == settled + timedelta(minutes=1)
    assert probe_times[0] == local(7, 30)
    regular = probe_times[:-1]
    assert all(later - earlier >= timedelta(minutes=15) for earlier, later in zip(regular, regular[1:]))
    assert all(item[1:4] == (1, f"morning-probe:{DAY.isoformat()}:{index}", True)
               for index, item in enumerate(probes(wake), 1))


def test_morning_sync_covers_all_seven_prior_days_when_older_workouts_are_unverified(wake):
    store_sleep(wake, "08:00:00", 420)
    upload_heart_rate(wake, local(9), local(9))
    read_sleep(wake, local(9))
    wake.now = local(9, 1)
    assert jobs.morning_wake_job(now=wake.now) == 1
    assert morning_syncs(wake)[0][1] == 8


def test_no_sleep_probes_up_to_the_cap_then_slows_down_without_a_fallback(wake, monkeypatch):
    monkeypatch.setattr(settings, "morning_wake_max_probes", 6)
    wake.now = local(7, 30)
    run_until(wake, local(14, 45))
    assert len(probes(wake)) > 6
    assert probes(wake)[6][4] - probes(wake)[5][4] == timedelta(minutes=30)
    assert [item[4] for item in morning_syncs(wake)] == []


def test_an_afternoon_upload_can_still_confirm_sleep_after_the_fast_probes(wake):
    wake.now = local(7, 30)
    run_until(wake, local(13, 30))
    probe_times = [item[4] for item in probes(wake)]
    assert len(probe_times) > 22
    assert probe_times[-1] == local(13, 15)
    assert morning_syncs(wake) == []
    store_sleep(wake, "08:20:00", 415)
    upload_heart_rate(wake, local(13, 31), local(13, 31))
    run_until(wake, local(14))
    assert [item[4] for item in morning_syncs(wake)] == [local(13, 46)]


def _account_sleep(wake, at, *, duration=440):
    store_sleep(wake, at.astimezone(ZONE).time().isoformat(), duration)
    upload_heart_rate(wake, at, at + timedelta(minutes=12))
    with wake.factory.begin() as db:
        sleep = db.query(SleepRecord).filter_by(user_id="owner", date=DAY).one()
        sleep.data = {**sleep.data, "source_scope": "user_fused",
                      "out_of_bed_at": (at + timedelta(minutes=5)).isoformat()}


def _account_revision(wake, at, *, omit=None, offset=2, fetched=None):
    from vitalis.adapters.persistence.models import DailyMetric
    with wake.factory.begin() as db:
        db.query(DailyMetric).filter_by(user_id="owner", date=DAY).delete()
        for metric, value, unit in [("sleep_hrv", 48, "ms"), ("sleep_rhr", 55, "bpm"), ("skin_temp_delta", 0, "C")]:
            if metric != omit:
                db.add(DailyMetric(
                    user_id="owner", source="zepp", source_scope="user_summary", device_id="", date=DAY,
                    metric=metric, value=value, unit=unit, qualification="vendor_reference",
                    observed_at=local(0).replace(tzinfo=None), fetched_at=(fetched or wake.now).replace(tzinfo=None),
                    revision_at=(at + timedelta(minutes=offset)).replace(tzinfo=None),
                ))


def _exhaust_fast_probes(wake, *, legacy):
    """Only the final pre-restart response carried the new sleep."""
    _account_sleep(wake, local(11, 1))
    with wake.factory.begin() as db:
        for index in range(1, 23):
            key = f"previous-{index}"
            at = local(12, 49) - timedelta(minutes=15 * (22 - index))
            db.add(SyncAttempt(
                id=key, user_id="owner", trigger="morning_probe", trigger_ref=f"morning-probe:{DAY}:{index}",
                request_key=key, window_start=local(0).replace(tzinfo=None),
                window_end=(local(0) + timedelta(days=1)).replace(tzinfo=None),
                status="succeeded", timezone="Asia/Shanghai", created_at=at.replace(tzinfo=None),
            ))
        db.flush()
        add_sleep_read(db, key, at, legacy=legacy)
    wake.now = local(12, 54)


@pytest.mark.parametrize("legacy,expected", [
    (True, [local(12, 55), local(13, 10)]),
    (False, [local(13, 4)]),
])
def test_restart_gets_missing_stable_reads_after_the_fast_probe_cap(wake, legacy, expected):
    _exhaust_fast_probes(wake, legacy=legacy)
    run_until(wake, local(12, 55))
    assert [item[0] for item in wake.queued] == ["readiness_probe"]
    _account_revision(wake, local(11, 1))
    run_until(wake, expected[-1] + timedelta(minutes=1))
    assert [item[4] for item in probes(wake)] == expected
    assert not morning_syncs(wake)
    run_until(wake, local(13, 20))
    assert [item[4] for item in morning_syncs(wake)] == [expected[-1] + timedelta(minutes=1)]


@pytest.mark.parametrize("problem", [
    "missing_metric", "short_sleep", "missing_history", "no_exit", "mismatch", "empty_marker", "failure", "empty",
])
def test_restart_preserves_slow_polling_when_extra_reads_cannot_help(wake, problem):
    _exhaust_fast_probes(wake, legacy=problem != "mismatch")
    if problem == "missing_history":
        forget_usual_nights(wake)
    with wake.factory.begin() as db:
        sleep = db.query(SleepRecord).filter_by(user_id="owner", date=DAY).one()
        if problem == "short_sleep":
            sleep.data = {**sleep.data, "sleep_duration": 260}
        if problem == "no_exit":
            sleep.data = {**sleep.data, "out_of_bed_at": None}
        if problem == "mismatch":
            sleep.data = {**sleep.data, "sleep_duration": 450}
        if problem == "empty_marker":
            chunk = db.query(SyncChunk).one()
            chunk.stages = {**chunk.stages, "main_sleep_by_day": {}}
    run_until(wake, local(12, 55))
    _account_revision(wake, local(11, 1), omit="skin_temp_delta" if problem == "missing_metric" else None)
    failed = problem in {"failure", "empty"}
    run_until(wake, local(12, 56), probe_status="failed" if problem == "failure" else "succeeded")
    if problem == "empty":
        with wake.factory.begin() as db:
            chunk = db.query(SyncChunk).order_by(SyncChunk.started_at.desc()).first()
            chunk.stages = {"sleep_dates": []}
            chunk.records_written = 0
    run_until(wake, local(13, 19))
    assert [item[4] for item in probes(wake)] == ([local(12, 55)] if failed else [])
    assert not morning_syncs(wake)
    run_until(wake, local(13, 27))
    assert probes(wake)[-1][4] == (local(13, 25) if failed else local(13, 19))
    assert not morning_syncs(wake)


def test_sleep_corrections_restart_stability_but_cannot_reset_the_daily_extra_read_limit(wake):
    _exhaust_fast_probes(wake, legacy=True)
    run_until(wake, local(12, 55))
    _account_revision(wake, local(11, 1))
    run_until(wake, local(12, 57))
    for before, duration in [(local(13, 13), 448), (local(13, 42), 455)]:
        with wake.factory.begin() as db:
            sleep = db.query(SleepRecord).filter_by(user_id="owner", date=DAY).one()
            sleep.data = {**sleep.data, "sleep_duration": duration}
        read_sleep(wake, wake.now)
        run_until(wake, before)
        assert not morning_syncs(wake)
    assert [item[4] for item in probes(wake)] == [local(12, 55), local(13, 12)]
    run_until(wake, local(13, 44))
    assert probes(wake)[-1][4] == local(13, 42)
    assert [item[4] for item in morning_syncs(wake)] == [local(13, 43)]


@pytest.mark.parametrize("scenario", ["device_hour", "stable_sleep", "later_wake"])
def test_late_morning_rechecks_at_the_corrected_hour(wake, scenario):
    wake.now = local(11, 17)
    _account_sleep(wake, local(11, 1))
    run_until(wake, local(11, 19))
    assert [item[0] for item in wake.queued] == ["morning_probe", "readiness_probe"]
    _account_revision(wake, local(11, 1))
    confirm = local(12, 1)
    if scenario == "later_wake":
        run_until(wake, local(11, 55))
        _account_sleep(wake, local(11, 41), duration=475)
        _account_revision(wake, local(11, 41))
        confirm = local(12, 41)
    elif scenario == "device_hour":
        upload_heart_rate(wake, confirm, confirm)
    run_until(wake, confirm + timedelta(minutes=1))
    assert not morning_syncs(wake)
    assert probes(wake)[-1][4] == confirm
    run_until(wake, confirm + timedelta(minutes=3))
    assert [item[4] for item in morning_syncs(wake)] == [confirm + timedelta(minutes=1)]


def test_readiness_prefetched_once_per_updated_wake_without_starting_the_morning(wake):
    store_sleep(wake, "06:50:00", 310)
    upload_heart_rate(wake, local(6, 50), local(6, 55))
    wake.now = local(7, 30)
    run_until(wake, local(9, 30))
    store_sleep(wake, "09:25:00", 465)
    upload_heart_rate(wake, local(9, 25), local(9, 29))
    run_until(wake, local(10, 30))
    reads = [item for item in wake.queued if item[0] == "readiness_probe"]
    assert len({item[2] for item in reads}) == len(reads)
    assert all(b[4] - a[4] >= timedelta(minutes=30) for a, b in zip(reads, reads[1:])
               if a[2].rsplit(":", 1)[0] == b[2].rsplit(":", 1)[0])
    reads = [item for item in reads if item[2].endswith(":1")]
    assert len(reads) == 2
    assert all(days == 1 and not sleep_only for _, days, _, sleep_only, _ in reads)
    assert reads[0][2] != reads[1][2]
    assert reads[0][4] < local(7, 45) and local(9, 30) <= reads[1][4] < local(9, 45)
    assert morning_syncs(wake) == []


def test_unconfirmed_or_short_sleep_does_not_trigger_readiness(wake):
    store_sleep(wake, "06:50:00", 100)
    upload_heart_rate(wake, local(6, 50), local(6, 55))
    wake.now = local(7, 30)
    run_until(wake, local(8, 0))
    store_sleep(wake, "07:45:00", 250)
    run_until(wake, local(8, 30))
    assert not [item for item in wake.queued if item[0] != "morning_probe"]


def test_a_normal_night_read_minutes_after_the_wake_waits_an_hour(wake):
    store_sleep(wake, "08:36:00", 440)
    upload_heart_rate(wake, local(1, 30), local(8, 40))
    read_sleep(wake, local(8, 45))
    wake.now = local(8, 46)
    run_until(wake, local(9, 36))
    assert morning_syncs(wake) == []
    upload_heart_rate(wake, local(8, 41), local(9, 36))
    run_until(wake, local(9, 45))
    assert [item[4] for item in morning_syncs(wake)] == [local(9, 37)]


def test_a_cut_short_night_waits_for_the_real_wake(wake):
    """2026-10-18: a 08:27 wake read at 08:35 started the report at 08:40; the
    user slept on and the phone uploaded the 09:35 wake at 09:39."""
    store_sleep(wake, "08:27:00", 364)
    upload_heart_rate(wake, local(2, 10), local(8, 29))
    read_sleep(wake, local(8, 35))
    wake.now = local(8, 36)
    run_until(wake, local(9, 39))
    assert morning_syncs(wake) == []
    store_sleep(wake, "09:35:00", 429)
    upload_heart_rate(wake, local(8, 30), local(9, 39))
    run_until(wake, local(10, 35))
    assert morning_syncs(wake) == []
    upload_heart_rate(wake, local(9, 40), local(10, 35))
    run_until(wake, local(10, 45))
    assert [item[4] for item in morning_syncs(wake)] == [local(10, 36)]


def test_an_extended_sleep_restarts_the_hour(wake):
    store_sleep(wake, "08:27:00", 420)
    read_sleep(wake, local(8, 35))
    wake.now = local(8, 36)
    extended = local(9, 10)

    def arrive(now):
        if now == extended:
            # The user fell asleep again; the next upload moved the wake time.
            store_sleep(wake, "09:05:00", 455)
        if now == local(10, 5):
            upload_heart_rate(wake, now, now)

    run_until(wake, local(10, 15), on_tick=arrive)
    assert [item[4] for item in morning_syncs(wake)] == [local(10, 6)]


def test_a_failed_hour_probe_falls_back_to_the_poll_interval(wake):
    store_sleep(wake, "08:27:00", 420)
    read_sleep(wake, local(8, 35))
    upload_heart_rate(wake, local(9, 27), local(9, 27))
    wake.now = local(9, 27)
    run_until(wake, local(9, 28), probe_status="failed")
    run_until(wake, local(9, 50))
    assert [item[4] for item in probes(wake)] == [local(9, 27), local(9, 42)]
    assert [item[4] for item in morning_syncs(wake)] == [local(9, 43)]


def test_an_upload_during_a_brief_awakening_waits_for_the_rest_of_the_night(wake):
    """2026-10-17: the phone uploaded at 07:09 while the night went on past 10:00."""
    store_sleep(wake, "07:04:00", 275)
    upload_heart_rate(wake, local(2, 26), local(7, 8))
    wake.now = local(7, 30)
    run_until(wake, local(9, 50))
    assert morning_syncs(wake) == []

    store_sleep(wake, "09:38:00", 430)
    upload_heart_rate(wake, local(7, 9), local(9, 44))
    run_until(wake, local(10, 38))
    assert morning_syncs(wake) == []
    upload_heart_rate(wake, local(9, 45), local(10, 38))
    run_until(wake, local(10, 45))
    assert [item[4] for item in morning_syncs(wake)] == [local(10, 39)]


def test_a_short_night_needs_a_fresh_band_read_after_the_upload(wake):
    store_sleep(wake, "06:31:00", 300)
    upload_heart_rate(wake, local(1, 30), local(6, 40))
    wake.now = local(7, 30)
    uploaded = local(7, 52)

    def arrive(now):
        if now == uploaded:
            upload_heart_rate(wake, local(6, 41), local(7, 51))

    run_until(wake, local(8, 30), on_tick=arrive)
    assert [item[4] for item in morning_syncs(wake)] == [local(8, 2)]


def test_without_usual_nights_only_watch_data_after_the_wake_counts(wake):
    forget_usual_nights(wake)
    store_sleep(wake, "08:36:00", 455)
    upload_heart_rate(wake, local(1, 0), local(8, 40))
    wake.now = local(8, 45)
    run_until(wake, local(10, 0))
    # An hour has passed, but nothing shows more than a brief awakening.
    assert morning_syncs(wake) == []
    upload_heart_rate(wake, local(8, 41), local(9, 59))
    run_until(wake, local(10, 10))
    assert [item[4] for item in morning_syncs(wake)] == [local(10, 7)]


def test_a_mid_night_upload_does_not_start_the_morning(wake):
    store_sleep(wake, "01:31:00", 48)
    wake.now = local(7, 30)
    run_until(wake, local(9, 50))
    assert morning_syncs(wake) == []
    store_sleep(wake, "09:47:00", 553)
    run_until(wake, local(10, 47))
    upload_heart_rate(wake, local(10, 47), local(10, 47))
    run_until(wake, local(11, 0))
    assert [item[4] for item in morning_syncs(wake)] == [local(10, 48)]


def test_nothing_runs_outside_the_window_or_after_a_delivery_exists(wake):
    store_sleep(wake, "08:36:00", 455)
    assert jobs.morning_wake_job(now=local(7, 29)) == 0
    assert jobs.morning_wake_job(now=local(0, 0)) == 0
    with wake.factory.begin() as db:
        db.add(AnalysisRun(
            id="manual-run", user_id="owner", target_date=DAY, status="SUCCEEDED",
            started_at=datetime(2026, 10, 14, 0), completed_at=datetime(2026, 10, 14, 0),
            intelligence_version=contracts.INTELLIGENCE_VERSION,
            decision_policy_version=contracts.DECISION_POLICY_VERSION,
            evidence_version=contracts.EVIDENCE_VERSION,
            config_digest=_current_analysis_config_digest(),
        ))
        db.flush()
        db.add(NotificationDelivery(
            id="manual-morning", user_id="owner", analysis_run_id="manual-run",
            period="morning", target_date=DAY, status="accepted",
        ))
    assert jobs.morning_wake_job(now=local(9, 0)) == 0
    assert wake.queued == []


def test_one_probe_at_a_time(wake):
    wake.now = local(7, 30)
    assert jobs.morning_wake_job(now=wake.now) == 1
    assert jobs.morning_wake_job(now=local(8, 0)) == 0
    assert len(probes(wake)) == 1


def test_deferred_sleep_keeps_probing_without_a_second_morning_sync(wake):
    store_sleep(wake, "08:00:00", 420)
    upload_heart_rate(wake, local(9), local(9))
    read_sleep(wake, local(9))
    wake.now = local(9, 1)
    assert jobs.morning_wake_job(now=wake.now) == 1
    with wake.factory.begin() as db:
        db.query(SyncAttempt).filter_by(trigger="morning").one().status = "succeeded"
        db.add(AnalysisRun(
            id="extended-run", user_id="owner", target_date=DAY, status="SUCCEEDED",
            started_at=local(9, 5).replace(tzinfo=None),
            intelligence_version=contracts.INTELLIGENCE_VERSION,
            decision_policy_version=contracts.DECISION_POLICY_VERSION,
            evidence_version=contracts.EVIDENCE_VERSION,
        ))
        db.flush()
        db.add(NotificationDelivery(
            id="extended-morning", user_id="owner", analysis_run_id="extended-run",
            period="morning", target_date=DAY, status="deferred", last_error="sleep_incomplete",
        ))
    # The full sync found a later wake. Keep reading until that wake settles.
    store_sleep(wake, "09:10:00", 480)
    wake.now = local(9, 11)
    run_until(wake, local(10, 10))
    assert probes(wake)
    upload_heart_rate(wake, local(9, 1), local(10, 10))
    run_until(wake, local(10, 12))
    assert probes(wake)[-1][4] == local(10, 10)
    assert len(morning_syncs(wake)) == 1


def test_thirty_nine_minutes_of_device_data_cannot_finish_a_short_night(wake):
    store_sleep(wake, "08:00:00", 350)
    upload_heart_rate(wake, local(8), local(8, 39))
    wake.now = local(8, 40)
    run_until(wake, local(9, 10))
    assert morning_syncs(wake) == []
    # A later upload contains the continuation, restarting the waiting hour.
    store_sleep(wake, "09:15:00", 425)
    upload_heart_rate(wake, local(8, 40), local(9, 20))
    run_until(wake, local(10, 15))
    assert morning_syncs(wake) == []
    upload_heart_rate(wake, local(9, 21), local(10, 15))
    run_until(wake, local(10, 17))
    assert [item[4] for item in morning_syncs(wake)] == [local(10, 16)]


@pytest.mark.parametrize(("status", "written", "retried"), [
    ("failed", 0, True),
    ("cancelled", 0, True),
    ("failed", 12, False),
    ("needs_reauth", 0, False),
    ("succeeded", 0, False),
])
def test_morning_sync_is_retried_once_only_when_it_wrote_nothing(wake, status, written, retried):
    store_sleep(wake, "08:36:00", 455)
    upload_heart_rate(wake, local(9, 36), local(9, 36))
    read_sleep(wake, local(9, 36))
    wake.now = local(9, 37)
    wake.status, wake.written = status, written
    assert jobs.morning_wake_job(now=local(9, 37)) == 1
    wake.status, wake.written = "failed", 0
    assert jobs.morning_wake_job(now=local(9, 38)) == int(retried)
    assert jobs.morning_wake_job(now=local(9, 39)) == 0
    assert len(morning_syncs(wake)) == 1 + int(retried)
    if retried:
        assert morning_syncs(wake)[1][2] == f"morning:{DAY.isoformat()}:2"


def test_sleep_only_probe_requests_only_the_band_summary():
    from vitalis.adapters.zepp.fetcher import FetchWindow
    from vitalis.adapters.zepp.sync_coordinator import ZeppSyncCoordinator

    coordinator = ZeppSyncCoordinator()
    window = FetchWindow.local_dates(DAY, DAY, "Asia/Shanghai")
    manifest = coordinator._manifest(window, {"sleep_only": True}, "Asia/Shanghai")
    assert [(item["stream"], item["stages"]["operation"]) for item in manifest] == [
        ("sleep", "fetch_band_data"),
    ]
    assert manifest[0]["stages"]["params"]["from_date"] == DAY.isoformat()
    full = coordinator._manifest(window, {}, "Asia/Shanghai")
    sleep_spec = next(item for item in full if item["stream"] == "sleep")
    assert sleep_spec["stable_key"] == manifest[0]["stable_key"]


@pytest.mark.parametrize(("trigger", "options"), [
    ("morning", {"sleep_only": True}),
    ("morning_probe", {}),
    ("morning_probe", {"sleep_only": True, "decode_dense_files": True}),
])
def test_sleep_only_is_reserved_for_the_wake_probe(trigger, options):
    from vitalis.adapters.zepp import ZeppAuthError
    from vitalis.adapters.zepp.sync_coordinator import ZeppSyncCoordinator

    with pytest.raises(ZeppAuthError):
        ZeppSyncCoordinator().create_attempt("owner", days=1, trigger=trigger, options=options)


def stable_summary(wake, *, duration=425, offset=2, omit=None, changed=False, history=True):
    if not history:
        forget_usual_nights(wake)
    _account_sleep(wake, local(8), duration=duration)
    read_sleep(wake, local(8, 15))
    if changed:
        with wake.factory.begin() as db:
            chunk = db.query(SyncChunk).one()
            marker = chunk.stages["main_sleep_by_day"][DAY.isoformat()]
            chunk.stages = {**chunk.stages, "main_sleep_by_day": {
                DAY.isoformat(): {**marker, "sleep_duration": duration - 22},
            }}
    read_sleep(wake, local(9))
    _account_revision(wake, local(8), offset=offset, omit=omit, fetched=local(8, 20))


@pytest.mark.parametrize("options,expected", [
    ({}, True), ({"duration": 265}, False), ({"history": False}, False),
    ({"omit": "sleep_hrv"}, False), ({"omit": "skin_temp_delta"}, False), ({"omit": "sleep_rhr"}, False),
    ({"changed": True}, False), ({"offset": -45}, False), ({"offset": 45}, False),
])
def test_cross_confirmation_requires_stable_sleep_and_aligned_whole_revision(wake, options, expected):
    stable_summary(wake, **options)
    wake.now = local(9, 1)
    jobs.morning_wake_job(now=wake.now)
    assert bool(morning_syncs(wake)) is expected


def test_cross_confirmation_cannot_start_before_an_hour(wake):
    stable_summary(wake)
    wake.now = local(8, 59)
    jobs.morning_wake_job(now=wake.now)
    assert morning_syncs(wake) == []


def _device_revision(wake, device="band-A", *, offset=-1, omit=None):
    from vitalis.adapters.persistence.models import DailyMetric

    with wake.factory.begin() as db:
        for metric, value, unit in [("sleep_hrv", 51, "ms"), ("sleep_rhr", 54, "bpm"), ("skin_temp_delta", 0, "C")]:
            if metric != omit:
                db.add(DailyMetric(
                    user_id="owner", source="zepp", source_scope="device", device_id=device, date=DAY,
                    metric=metric, value=value, unit=unit, qualification="vendor_reference",
                    observed_at=local(0).replace(tzinfo=None), fetched_at=local(8, 20).replace(tzinfo=None),
                    revision_at=(local(8) + timedelta(minutes=offset)).replace(tzinfo=None),
                ))


@pytest.mark.parametrize("offset", [-10, -1, 10])
def test_aligned_device_can_confirm_stable_sleep_despite_stale_account(wake, caplog, monkeypatch, offset):
    from vitalis.adapters.persistence import HealthRepository

    stable_summary(wake, offset=-45)
    _device_revision(wake, offset=offset)
    caplog.set_level("INFO", logger="vitalis.scheduler")
    wake.now = local(9, 1)
    with wake.factory() as db:
        repo = HealthRepository(db)
        assert not jobs._morning_confirmation(repo, "owner", DAY, local(8, 59)).reason
        assert jobs._morning_confirmation(repo, "owner", DAY, wake.now).reason == "stable_sleep_device"
    assert jobs.morning_wake_job(now=wake.now) == 1
    assert len(morning_syncs(wake)) == 1 and "reason=stable_sleep_device" in caplog.text
    assert "band-A" not in caplog.text and "owner" not in caplog.text
    monkeypatch.setattr(jobs, "_utc_now", lambda: local(9, 3))
    payload = {"features": {"sleep": {"wake_time": "08:00:00", "duration_minutes": 425}}}
    with wake.factory.begin() as db:
        db.query(SyncAttempt).filter_by(trigger="morning").one().status = "succeeded"
    with wake.factory() as db:
        assert jobs._morning_snapshot_blocker(HealthRepository(db), "owner", DAY, payload) is None
    _account_sleep(wake, local(8, 30))
    with wake.factory() as db:
        assert jobs._morning_snapshot_blocker(HealthRepository(db), "owner", DAY, payload) == "sleep_incomplete"


@pytest.mark.parametrize("fault", [
    "split_devices", "mixed_revision", "missing_id", "wrong_unit", "future_fetch", "late", "early",
    "changed_sleep", "short_sleep", "account_newer", "bad_time", "wrong_user", "invalid_value",
])
def test_device_corroboration_cannot_mix_or_waive_evidence(wake, fault):
    from vitalis.adapters.persistence import HealthRepository
    from vitalis.adapters.persistence.models import DailyMetric

    stable_summary(wake, offset=25 if fault == "account_newer" else -45,
                   duration=275 if fault == "short_sleep" else 425, changed=fault == "changed_sleep")
    if fault == "split_devices":
        _device_revision(wake, omit="sleep_hrv")
        _device_revision(wake, "band-B", omit="sleep_rhr")
    else:
        _device_revision(wake, "" if fault == "missing_id" else "band-A",
                         offset={"early": -11, "late": 11}.get(fault, -1))
    with wake.factory.begin() as db:
        point = db.query(DailyMetric).filter_by(metric="sleep_hrv", source_scope="device").one()
        if fault == "mixed_revision":
            point.revision_at = local(8, 2).replace(tzinfo=None)
        if fault == "wrong_unit":
            point.unit = "bpm"
        if fault == "future_fetch":
            point.fetched_at = local(9, 5).replace(tzinfo=None)
        if fault == "bad_time":
            point.fetched_at = local(7, 45).replace(tzinfo=None)
        if fault == "wrong_user":
            point.user_id = "other"
        if fault == "invalid_value":
            point.value = 0
    with wake.factory() as db:
        assert jobs._morning_confirmation(HealthRepository(db), "owner", DAY, local(9, 1)).reason is None


def test_matching_account_remains_preferred_over_device(wake):
    from vitalis.adapters.persistence import HealthRepository

    stable_summary(wake)
    _device_revision(wake)
    with wake.factory() as db:
        assert jobs._morning_confirmation(HealthRepository(db), "owner", DAY, local(9, 1)).reason == "stable_sleep"


@pytest.mark.parametrize("offset,expected", [(-35, "stable_sleep_device"), (20, None)])
def test_partial_account_revision_still_blocks_device_when_later_than_wake(wake, offset, expected):
    from vitalis.adapters.persistence import HealthRepository

    stable_summary(wake, offset=offset, omit="sleep_hrv")
    _device_revision(wake)
    with wake.factory() as db:
        assert jobs._morning_confirmation(HealthRepository(db), "owner", DAY, local(9, 1)).reason == expected


@pytest.mark.parametrize("slow", [False, True])
def test_stable_wake_waiting_for_account_checks_only_missing_stream_and_does_not_send(wake, monkeypatch, caplog, slow):
    if slow:
        monkeypatch.setattr(settings, "morning_wake_max_probes", 1)
    stable_summary(wake, offset=-42)
    caplog.set_level("INFO", logger="vitalis.scheduler")
    wake.now = local(9, 1)
    run_until(wake, local(9, 13))
    assert not morning_syncs(wake)
    assert [item[4] for item in wake.queued if item[0] == "readiness_probe"] == [local(9, 2), local(9, 12)]
    assert len(probes(wake)) == 1
    assert "sleep=stable" in caplog.text and "readiness=old_revision" in caplog.text
    assert "band=unchanged" in caplog.text
    assert "owner" not in caplog.text and "08:00" not in caplog.text
    _account_revision(wake, local(8))
    run_until(wake, local(9, 16))
    assert [item[4] for item in morning_syncs(wake)] == [local(9, 13)]


@pytest.mark.parametrize("problem", ["unusual", "failed", "empty", "corrected"])
def test_stale_account_alone_cannot_accelerate_an_unconfirmed_read(wake, problem):
    stable_summary(wake, offset=-42, duration=250 if problem == "unusual" else 425)
    wake.now = local(9, 1)
    run_until(wake, local(9, 3))
    if problem == "corrected":
        _account_sleep(wake, local(9, 2))
        read_sleep(wake, local(9, 3))
    if problem in ("failed", "empty"):
        with wake.factory.begin() as db:
            row = db.query(SyncAttempt).filter_by(trigger="morning_probe").one()
            if problem == "failed":
                row.status = "failed"
            else:
                db.query(SyncChunk).filter_by(attempt_id=row.id).one().stages = {"sleep_dates": []}
    run_until(wake, local(9, 15))
    assert not morning_syncs(wake)
    reads = [item[2] for item in wake.queued if item[0] == "readiness_probe"]
    # A corrected wake gets one new prefetch, but no accelerated retries.
    assert len(reads) == (2 if problem == "corrected" else 1)
    assert all(key.endswith(":1") for key in reads)


def test_readiness_budget_survives_restart_and_corrected_wake(wake, monkeypatch):
    stable_summary(wake, offset=-40)
    monkeypatch.setattr(jobs, "MAX_FAST_READINESS_READS", 2)
    wake.now = local(9, 1)
    with wake.factory.begin() as db:
        db.add(SyncAttempt(
            id="prior", user_id="owner", trigger="readiness_probe", trigger_ref=f"readiness-probe:{DAY}:2300:1",
            request_key="prior", window_start=local(0).replace(tzinfo=None),
            window_end=local(23).replace(tzinfo=None), status="succeeded", timezone="Asia/Shanghai",
            created_at=local(8, 20).replace(tzinfo=None),
        ))
    run_until(wake, local(9, 34))
    assert [item[4] for item in wake.queued if item[0] == "readiness_probe"] == [local(9, 2), local(9, 32)]
    assert not morning_syncs(wake)


def test_unknown_cloud_does_not_count_as_unchanged(wake, caplog):
    caplog.set_level("INFO", logger="vitalis.scheduler")
    stable_summary(wake, offset=-42)
    with wake.factory.begin() as db:
        row = db.query(SyncChunk).order_by(SyncChunk.started_at.desc()).first()
        row.stages = {**row.stages, "heart_rate_seen_until": {}}
    wake.now = local(9, 1)
    jobs.morning_wake_job(now=wake.now)
    assert "band=unknown" in caplog.text and "band=unchanged" not in caplog.text
    assert not morning_syncs(wake)


@pytest.mark.parametrize("issue", ["missing", "incomplete", "failed", "ahead"])
def test_readiness_retry_only_accelerates_for_recoverable_evidence(wake, issue, caplog):
    caplog.set_level("INFO", logger="vitalis.scheduler")
    _account_sleep(wake, local(8))
    read_sleep(wake, local(8, 15))
    upload_heart_rate(wake, local(8, 20), local(8, 21))
    read_sleep(wake, local(9))
    wake.now = local(9, 1)
    if issue == "incomplete":
        _account_revision(wake, local(8), omit="sleep_rhr")
    if issue == "ahead":
        _account_revision(wake, local(8), offset=22)
    run_until(wake, local(9, 3))
    if issue == "failed":
        with wake.factory.begin() as db:
            db.query(SyncAttempt).filter_by(trigger="readiness_probe").update({"status": "failed"})
    run_until(wake, local(9, 15))
    assert "band=advanced" in caplog.text
    assert sum(item[0] == "readiness_probe" for item in wake.queued) == (1 if issue in {"failed", "ahead"} else 2)
    assert not morning_syncs(wake)


@pytest.mark.parametrize("delay,active", [(30, False), (100, True), (100, False)])
@pytest.mark.parametrize("origin", ["readiness_probe", "morning_probe"])
def test_probe_analysis_yields_one_scheduler_tick_and_active_morning_only(wake, monkeypatch, delay, active, origin):
    from vitalis.adapters.persistence import HealthRepository, analysis_jobs, repositories
    monkeypatch.setattr(repositories, "ANALYSIS_REFRESH_DAYS", 100_000)
    now = local(9, 5).replace(tzinfo=None)
    monkeypatch.setattr(analysis_jobs, "_now", lambda: now)
    queue = analysis_jobs.SqlAnalysisJobRepository(wake.factory)
    with wake.factory.begin() as db:
        job = HealthRepository(db).enqueue_analysis_job(
            "owner", DAY, event_type="source_sync", source="zepp",
            execution_context={"origin": origin, "notification_policy": "suppress"},
        )
        job.created_at = now - timedelta(seconds=delay)
        if active:
            db.add(SyncAttempt(id="syncing", user_id="owner", trigger="morning", request_key="start",
                               window_start=local(0).replace(tzinfo=None), window_end=local(23).replace(tzinfo=None),
                               status="queued", created_at=now, timezone="Asia/Shanghai"))
    if delay == 30 or active:
        assert queue.claim(300) is None
        monkeypatch.setattr(analysis_jobs, "_now", lambda: now + timedelta(minutes=16))
    assert queue.claim(300).id == job.id


def test_partial_morning_keeps_retrying_without_another_immediate_full_sync(wake):
    store_sleep(wake, "08:00:00", 420)
    upload_heart_rate(wake, local(9), local(9))
    read_sleep(wake, local(9))
    wake.now, wake.status, wake.written = local(9, 1), "partial", 15
    assert jobs.morning_wake_job(now=wake.now) == 1
    assert jobs.morning_wake_job(now=local(9, 30)) == 0
    wake.now = local(9, 31)
    assert jobs.morning_wake_job(now=wake.now) == 1
    assert len(morning_syncs(wake)) == 2


def test_queued_source_analysis_waits_until_the_full_morning_sync_finishes(wake, monkeypatch):
    from vitalis.adapters.persistence import HealthRepository, analysis_jobs, repositories
    monkeypatch.setattr(repositories, "ANALYSIS_REFRESH_DAYS", 100_000)
    monkeypatch.setattr(analysis_jobs, "_now", lambda: local(9, 3).replace(tzinfo=None))
    queue = analysis_jobs.SqlAnalysisJobRepository(wake.factory)
    with wake.factory.begin() as db:
        repo = HealthRepository(db)
        db.add(SyncAttempt(
            id="syncing", user_id="owner", trigger="morning", request_key="start",
            window_start=local(0).replace(tzinfo=None), window_end=local(23).replace(tzinfo=None),
            status="queued", created_at=local(9, 1).replace(tzinfo=None), timezone="Asia/Shanghai",
        ))
        job = repo.enqueue_analysis_job(
            "owner", DAY, event_type="source_sync", source="zepp",
            execution_context={"origin": "morning", "notification_policy": "suppress"},
        )
    assert queue.claim(300) is None
    with wake.factory.begin() as db:
        db.get(SyncAttempt, "syncing").status = "succeeded"
    assert queue.claim(300).id == job.id


def test_last_failed_reread_invalidates_same_wake_before_delivery(wake, monkeypatch):
    from vitalis.adapters.persistence import HealthRepository

    store_sleep(wake, "08:00:00", 420)
    upload_heart_rate(wake, local(9), local(9))
    read_sleep(wake, local(9))
    monkeypatch.setattr(jobs, "_utc_now", lambda: local(9, 5))
    payload = {"features": {"sleep": {"wake_time": "08:00:00", "duration_minutes": 420}}}
    with wake.factory() as db:
        assert jobs._morning_snapshot_blocker(HealthRepository(db), "owner", DAY, payload) is None
    read_sleep(wake, local(9, 3))
    with wake.factory.begin() as db:
        chunk = db.query(SyncChunk).order_by(SyncChunk.started_at.desc()).first()
        chunk.status = "failed"
        chunk.parse_status = "failed"
    with wake.factory() as db:
        assert jobs._morning_snapshot_blocker(HealthRepository(db), "owner", DAY, payload) == "sleep_incomplete"


@pytest.mark.parametrize("sync_status", ["queued", "succeeded"])
def test_deferred_morning_does_not_preempt_its_own_sync_or_analysis(wake, monkeypatch, sync_status):
    from vitalis.adapters.persistence.models import AnalysisJob

    monkeypatch.setattr(settings, "push_user", "owner")
    with wake.factory.begin() as db:
        db.add(AnalysisRun(
            id="stale", user_id="owner", target_date=DAY, status="SUCCEEDED",
            started_at=local(9).replace(tzinfo=None),
            intelligence_version=contracts.INTELLIGENCE_VERSION,
            decision_policy_version=contracts.DECISION_POLICY_VERSION,
            evidence_version=contracts.EVIDENCE_VERSION,
        ))
        db.flush()
        db.add(NotificationDelivery(
            id="waiting", user_id="owner", analysis_run_id="stale", period="morning",
            target_date=DAY, status="deferred", last_error="stored_data_incomplete",
        ))
        db.add(SyncAttempt(
            id="retry", user_id="owner", trigger="morning", trigger_ref=f"morning:{DAY}:2", request_key="retry",
            window_start=local(0).replace(tzinfo=None), window_end=local(23).replace(tzinfo=None),
            status=sync_status, created_at=local(9, 32).replace(tzinfo=None), timezone="Asia/Shanghai",
        ))
        if sync_status == "succeeded":
            db.add(AnalysisJob(
                id="final", user_id="owner", target_date=DAY, status="queued",
                idempotency_key="final", request_hash="final", delivery_period="morning",
            ))
    monkeypatch.setattr("vitalis.application.jobs.create_analysis_job",
                        lambda *_: pytest.fail("redundant analysis ahead of a morning retry"))
    assert jobs._reconcile_deferred_reports_for_day(DAY, now=local(9, 34)) == 0


@pytest.mark.parametrize("reason", ["snapshot_unavailable", "sleep_incomplete", "stored_data_incomplete", None])
def test_missing_or_unusable_analysis_cannot_permanently_stall_the_report(wake, reason):
    store_sleep(wake, "08:00:00", 420)
    upload_heart_rate(wake, local(9), local(9))
    read_sleep(wake, local(9))
    wake.now, wake.status = local(9, 1), "succeeded"
    assert jobs.morning_wake_job(now=wake.now) == 1
    if reason:
        with wake.factory.begin() as db:
            db.add(AnalysisRun(
                id="stale", user_id="owner", target_date=DAY, status="SUCCEEDED",
                started_at=local(9, 2).replace(tzinfo=None),
                intelligence_version=contracts.INTELLIGENCE_VERSION,
                decision_policy_version=contracts.DECISION_POLICY_VERSION,
                evidence_version=contracts.EVIDENCE_VERSION,
            ))
            db.flush()
            db.add(NotificationDelivery(
                id="waiting", user_id="owner", analysis_run_id="stale",
                period="morning", target_date=DAY, status="deferred", last_error=reason,
            ))
    assert jobs.morning_wake_job(now=local(9, 2)) == 0
    wake.now = local(9, 31)
    assert jobs.morning_wake_job(now=wake.now) == 1
    assert len(morning_syncs(wake)) == 2
    assert jobs.morning_wake_job(now=local(9, 32)) == 0
