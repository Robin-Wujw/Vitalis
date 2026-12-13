"""Offline WAL checks for report sync and per-response publication."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import sqlite3
from threading import Event
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import sessionmaker

from tests.test_workout_detail_streaming import START, _record, _run_payload
from vitalis.adapters.persistence import HealthRepository, database, init_db, models as orm
from vitalis.adapters.zepp import sync_manager
from vitalis.adapters.zepp.fetcher import FetchWindow, FetchedRecord, RawRecord
from vitalis.adapters.persistence.source_journal import SourceJournalRecord
from vitalis.adapters.zepp.sync_coordinator import StaleSyncLease, ZeppSyncCoordinator, _ChunkResult
from vitalis.adapters.zepp.workout_streaming import SampleSpool, spool_bytes
from vitalis.domain import WORKOUT_DETAIL_SCHEMA_VERSION, MetricSample, User, Workout, WorkoutType

UID = "synthetic-window"
WORKOUT = str(int(START.timestamp()))
DAY = START.date()


@pytest.fixture
def wal(tmp_path):
    path = tmp_path / "worker.sqlite"
    engine = database._create_engine(f"sqlite:///{path.as_posix()}")
    init_db(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    heartbeat = sqlite3.connect(path, timeout=.05)
    assert heartbeat.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    try:
        with factory.begin() as db:
            repo = HealthRepository(db)
            repo.upsert_user(UID)
            repo.bind_source_mode(UID, "mock")
            repo.save_workout(Workout(
                user_id=UID, workout_id=WORKOUT, started_at=START, duration=30,
                type=WorkoutType.RUNNING, vendor_source="cloud",
            ))
            db.add(orm.WorkerHeartbeat(name="offline", last_seen_at=START.replace(tzinfo=None)))
        yield factory, heartbeat
    finally:
        heartbeat.close()
        engine.dispose()


def _pulse(heartbeat):
    try:
        with heartbeat:
            heartbeat.execute("UPDATE worker_heartbeats SET last_seen_at=CURRENT_TIMESTAMP WHERE name='offline'")
    except sqlite3.OperationalError as exc:
        if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
            raise
        return False
    return True


@pytest.mark.parametrize("trigger,window_days,days", [
    ("morning", 2, 2), ("morning", 8, 8), ("evening", 1, 1), ("nightly", 7, 28), ("manual", 1, 28),
])
def test_report_sync_only_refreshes_details_for_its_window(wal, trigger, window_days, days):
    factory, _ = wal
    end = DAY + timedelta(days=12)
    window = FetchWindow.local_dates(end - timedelta(days=window_days - 1), end, "UTC")
    with factory.begin() as db:
        repo = HealthRepository(db)
        # Previously synchronized detail outside the report window, plus a missing one today.
        repo.save_workout_detail(UID, WORKOUT, {"schema_version": WORKOUT_DETAIL_SCHEMA_VERSION}, fetched_at=START)
        repo.save_workout(Workout(
            user_id=UID, workout_id="recent", started_at=window.end - timedelta(hours=2),
            duration=15, type=WorkoutType.RUNNING, vendor_source="cloud",
        ))
        attempt = dict(id="example", user_id=UID, trigger=trigger, timezone="UTC", options={},
                       created_at=window.end.replace(tzinfo=None))
        specs = ZeppSyncCoordinator()._dynamic_specs(
            repo, attempt, dict(stream="workouts", window_start=window.start, window_end=window.end),
            _ChunkResult(record=FetchedRecord(RawRecord("workouts", "sport_history:run",
                                                       window.start, window.end, {"data": {}}))),
        )
        assert {s["partition"] for s in specs} == ({"zepp:recent", f"zepp:{WORKOUT}"} if days == 28 else {"zepp:recent"})
        assert (specs[0]["window_end"] - specs[0]["window_start"]).days == days


def test_slow_detail_parse_and_sample_staging_leave_the_heartbeat_writable(wal, monkeypatch):
    factory, heartbeat = wal
    real_parse = sync_manager.parse_workout_detail
    real_add = SampleSpool.add
    pulses = []

    def parse(*args, **kwargs):
        pulses.append(("parse", _pulse(heartbeat)))
        return real_parse(*args, **kwargs)

    def add(self, sample):
        if self.total == 256:
            pulses.append(("stage", _pulse(heartbeat)))
        real_add(self, sample)

    monkeypatch.setattr(sync_manager, "parse_workout_detail", parse)
    monkeypatch.setattr(SampleSpool, "add", add)
    spool = spool_bytes(_run_payload(600), max_bytes=1_000_000)
    with factory.begin() as db:
        manager = sync_manager.SyncManager(SimpleNamespace(connector=SimpleNamespace(source_mode="mock")))
        report = manager._persist_record(_record(WORKOUT, spool), HealthRepository(db), User(id=UID))
        assert report.status == "success"
    assert pulses == [("parse", True), ("stage", True)]
    assert not spool.path.exists()


def test_repeat_detail_with_existing_journal_rolls_back_on_outer_failure(wal):
    factory, _ = wal
    manager = sync_manager.SyncManager(SimpleNamespace(connector=SimpleNamespace(source_mode="mock")))

    def persist(db):
        record = _record(WORKOUT, spool_bytes(_run_payload(60), max_bytes=1_000_000))
        report = manager._persist_record(record, HealthRepository(db), User(id=UID))
        assert report.status == "success"

    with factory.begin() as db:
        persist(db)
    with factory() as db:
        previous = HealthRepository(db).workout(UID, WORKOUT).detail
    with pytest.raises(RuntimeError, match="synthetic rollback"), factory.begin() as db:
        persist(db)
        raise RuntimeError("synthetic rollback")
    with factory() as db:
        assert HealthRepository(db).workout(UID, WORKOUT).detail == previous


def test_concurrent_summary_correction_discards_prepared_detail(wal, monkeypatch):
    factory, _ = wal
    parse = sync_manager.parse_workout_detail

    def change_summary(payload, context):
        with factory.begin() as other:
            workout = HealthRepository(other).workout(UID, WORKOUT)
            workout.data = {**workout.data, "training_family": "strength"}
        return parse(payload, context)

    monkeypatch.setattr(sync_manager, "parse_workout_detail", change_summary)
    manager = sync_manager.SyncManager(SimpleNamespace(connector=SimpleNamespace(source_mode="mock")))
    with factory.begin() as db:
        repo = HealthRepository(db)
        cached = repo.workout(UID, WORKOUT)
        record = _record(WORKOUT, spool_bytes(_run_payload(60), max_bytes=1_000_000))
        report = manager._persist_record(record, repo, User(id=UID))
        assert report.status == "failed" and not cached.detail_synced
    with factory() as db:
        assert db.scalar(select(orm.WorkoutMetricSample)) is None
        assert not HealthRepository(db).workout(UID, WORKOUT).detail_synced


def test_dense_batch_uses_bounded_sql_and_idempotent_per_user_invalidation(wal):
    factory, _ = wal
    statements = []
    engine = factory.kw["bind"]

    @event.listens_for(engine, "before_cursor_execute")
    def observe(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO metric_samples"):
            statements.append((len(statement), len(parameters), executemany))

    samples = [
        MetricSample(user_id=UID, timestamp=START + timedelta(seconds=n), metric="stress", value=21, unit="score")
        for n in range(1500)
    ]
    with factory.begin() as db:
        repo = HealthRepository(db)
        repo.upsert_user("second")
        second = samples[0].model_copy(update={"user_id": "second"})
        assert repo.save_metric_samples([second, *samples]) == 1501
        revision = repo.analysis_input_revision("second")
        first = repo.analysis_input_revision(UID)
        samples[0].value = 32
        repo.save_metric_samples([*samples, second])
        assert repo.analysis_input_revision("second") == revision
        assert repo.analysis_input_revision(UID) == first + 1
        repo.save_metric_samples(samples)
        assert repo.analysis_input_revision(UID) == first + 1
        assert db.scalar(select(orm.DailySignalFeature.maximum).filter_by(user_id=UID)) == 32
    assert statements and all(size < 4096 and count <= 500 for size, count, _ in statements)
    assert any(many for _, _, many in statements)


def test_parse_failure_keeps_the_raw_response_without_blocking_heartbeat(wal, monkeypatch):
    factory, heartbeat = wal
    pulses = []

    def fail(payload):
        pulses.append(_pulse(heartbeat))
        raise ValueError("synthetic")

    monkeypatch.setattr(sync_manager.ZeppParser, "parse_heart_rate_samples", staticmethod(fail))
    record = FetchedRecord(RawRecord("heart_rate", "heart_rate:test", START, START + timedelta(hours=1), {}))
    with factory.begin() as db:
        manager = sync_manager.SyncManager(SimpleNamespace(connector=SimpleNamespace(source_mode="mock")))
        report = manager._persist_record(record, HealthRepository(db), User(id=UID))
        assert report.parse_status == "failed" and report.records_written == 0
    with factory() as db:
        assert db.scalar(select(SourceJournalRecord.stream)) == "heart_rate"
        assert db.scalar(select(orm.MetricSample)) is None
    assert pulses == [True]


@pytest.mark.parametrize("stream,delay_sql", [
    ("dense_archive", "INSERT"), ("heart_rate", "INSERT"), ("devices", "INSERT"),
    ("heart_rate", "UPDATE sync_chunks"), ("dense_archive", "INSERT INTO sync_stream_states"),
])
def test_lease_expiring_during_persistence_rolls_back_entire_chunk(wal, stream, delay_sql):
    factory, _ = wal
    now = START
    coordinator = ZeppSyncCoordinator(session_factory=factory, wall_clock=lambda: now, lease_seconds=2)
    with factory.begin() as db:
        repo = HealthRepository(db)
        attempt_id = repo.create_or_reuse_sync_attempt(
            UID, window_start=START, window_end=START + timedelta(hours=1),
            options={"source_mode": "mock"},
            manifest=[{"stable_key": "synthetic", "stream": stream, "stages": {}}],
        ).id
        before = repo.analysis_input_revision(UID)
        jobs = set(db.scalars(select(orm.AnalysisJob.id)))
    attempt, token, epoch = coordinator._claim_attempt(attempt_id)
    claim = coordinator._claim_chunk(attempt_id, token, epoch)

    @event.listens_for(factory.kw["bind"], "after_cursor_execute")
    def delay(conn, cursor, statement, parameters, context, executemany):
        nonlocal now
        if statement.startswith(delay_sql):
            now = START + timedelta(seconds=3)

    if stream == "dense_archive":
        sample = MetricSample(user_id=UID, timestamp=START, metric="stress", value=20, unit="score")
        result = _ChunkResult(decoded=SimpleNamespace(files=[], samples=[sample]), raw_records=1)
    else:
        payload = {"items": [{"heartRateData": "SA==", "generatedTime": START.isoformat()}]} if stream == "heart_rate" else {"items": []}
        result = _ChunkResult(record=FetchedRecord(RawRecord(
            stream, "test", START, START + timedelta(hours=1), payload,
        )))
    with pytest.raises(StaleSyncLease):
        coordinator._finalize_success(attempt, claim, result, SimpleNamespace(source_mode="mock"))
    with factory() as db:
        assert db.get(orm.SyncChunk, claim.lease.entity_id).status == "running"
        assert db.scalar(select(SourceJournalRecord)) is None
        assert db.scalar(select(orm.MetricSample)) is None
        assert db.scalar(select(orm.DailySignalFeature)) is None
        assert HealthRepository(db).analysis_input_revision(UID) == before
        assert set(db.scalars(select(orm.AnalysisJob.id))) == jobs


@pytest.mark.parametrize("streamed", [True, False])
def test_workout_refresh_uses_response_time_not_write_time(wal, streamed):
    factory, _ = wal
    manager = sync_manager.SyncManager(SimpleNamespace(connector=SimpleNamespace(source_mode="mock")))
    payload = _run_payload(60)
    record = _record(WORKOUT, spool_bytes(payload, max_bytes=1_000_000) if streamed else json.loads(payload))
    with factory.begin() as db:
        repo = HealthRepository(db)
        report = manager._persist_record(record, repo, User(id=UID), fetched_at=START)
        assert report.status == "success"
        assert repo.workout(UID, WORKOUT).detail["fetched_at"] == START.isoformat().replace("+00:00", "Z")


def test_large_batch_releases_writer_before_worker_busy_timeout(wal):
    factory, _ = wal
    engine = factory.kw["bind"]
    start, waiting = Event(), Event()
    samples = [
        MetricSample(user_id=UID, timestamp=START + timedelta(seconds=n), metric="stress", value=21, unit="score")
        for n in range(15_000)
    ]

    def pulse():
        heartbeat = sqlite3.connect(engine.url.database, timeout=30)
        try:
            assert start.wait(10)
            before = time.monotonic()
            waiting.set()
            assert _pulse(heartbeat)
            return time.monotonic() - before
        finally:
            heartbeat.close()

    @event.listens_for(engine, "after_cursor_execute")
    def writing(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO metric_samples") and not start.is_set():
            start.set()
            assert waiting.wait(10)

    with ThreadPoolExecutor(max_workers=1) as executor:
        heartbeat = executor.submit(pulse)
        with factory.begin() as db:
            assert HealthRepository(db).save_metric_samples(samples) == len(samples)
        assert heartbeat.result(timeout=31) < 30


def test_slow_preparation_logs_durations_without_identifiers(wal, monkeypatch, caplog):
    factory, _ = wal
    ticks = iter([0.0, 2.0, 2.1, 2.2])
    monkeypatch.setattr(sync_manager, "time", SimpleNamespace(perf_counter=lambda: next(ticks)))
    manager = sync_manager.SyncManager(SimpleNamespace(connector=SimpleNamespace(source_mode="mock")))
    with factory.begin() as db, caplog.at_level("INFO", logger="vitalis.sync"):
        record = FetchedRecord(RawRecord("heart_rate", "secret-key", START, START + timedelta(hours=1), {"items": []}))
        manager._persist_record(record, HealthRepository(db), User(id=UID))
    assert "stream=heart_rate prepare_ms=2000 journal_ms=100 apply_ms=100" in caplog.text
    assert UID not in caplog.text and "secret-key" not in caplog.text
