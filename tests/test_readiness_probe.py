"""An early watch-score read cannot confirm sleep or deliver a report."""

import base64
from datetime import date, timedelta
import json

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from vitalis.adapters.persistence import HealthRepository, init_db, models as orm, repositories
from vitalis.adapters.zepp import ZeppConnector
from vitalis.adapters.zepp.client import MockZeppClient, ZeppAuthError
from vitalis.adapters.zepp.fetcher import FetchWindow
from vitalis.adapters.zepp.sync_coordinator import ZeppSyncCoordinator
from vitalis.application.report_sources import report_source_view
from vitalis.config import settings
from vitalis.intelligence.analyzers import HrvAnalyzer, OvernightVitalsAnalyzer, SleepAnalyzer
from vitalis.intelligence.profile import ProfileLoader


ZONE = "Asia/Singapore"
DAY = date(2026, 9, 3)
WINDOW = FetchWindow.local_dates(DAY, DAY, ZONE)
NOW = WINDOW.start + timedelta(hours=9, minutes=20)
USER = "synthetic-readiness-probe"
CONTEXT = {"origin": "readiness_probe", "notification_policy": "suppress"}


@pytest.fixture
def sessions(monkeypatch):
    monkeypatch.setattr(repositories, "ANALYSIS_REFRESH_DAYS", 100_000)
    engine = create_engine("sqlite:///:memory:")
    init_db(engine)
    try:
        yield sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    finally:
        engine.dispose()


class WatchScore:
    source_mode = "mock"

    def __init__(self, failure=None):
        self.calls = []
        self.failure = failure

    def fetch_events(self, *args):
        self.calls.append(args)
        if self.failure:
            raise ZeppAuthError("synthetic read failed", kind=self.failure)
        return {"items": [{
            "eventType": "readiness", "subType": "watch_score",
            "timestamp": int((NOW - timedelta(minutes=1)).timestamp() * 1000),
            "value": {
                "deviceId": "app", "deviceSource": 2,
                "timestamp": int((NOW - timedelta(minutes=10)).timestamp() * 1000),
                "sleepHRV": 48, "skinTempCalibrated": -25,
            },
        }]}


def test_connector_probe_reads_only_watch_score_and_leaves_morning_to_the_scheduler(sessions, monkeypatch):
    monkeypatch.setattr(settings, "timezone", ZONE)
    monkeypatch.setattr("vitalis.time.local_today", lambda: DAY)
    connector = ZeppConnector(mock=True)
    with sessions.begin() as db:
        repo = HealthRepository(db)
        kwargs = dict(days=1, trigger="readiness_probe", trigger_ref=f"readiness-probe:{DAY}", repository=repo)
        attempt = connector.create_attempt(USER, **kwargs)
        assert attempt.options["decode_dense_files"] is False
        assert attempt.options["execution_context"] == CONTEXT
        assert connector.create_attempt(USER, **kwargs).id == attempt.id
        chunk, = repo.sync_chunks(attempt.id)
        assert chunk.health_stream == "daily_summary/readiness"

    client = WatchScore()
    coordinator = ZeppSyncCoordinator(connector=client, session_factory=sessions, wall_clock=lambda: NOW)
    monkeypatch.setattr(HealthRepository, "latest_browser_link",
                        lambda *_: pytest.fail("a watch-score probe must not update a browser login"))
    coordinator.run_attempt(attempt.id)
    assert client.calls == [("readiness", "watch_score", int(WINDOW.start.timestamp() * 1000),
                             int(WINDOW.end.timestamp() * 1000), 2000, True)]
    with sessions() as db:
        repo = HealthRepository(db)
        assert repo.sync_attempt(attempt.id).status == "succeeded"
        samples = db.scalars(select(orm.MetricSample)).all()
        assert {(row.metric, row.value, row.unit) for row in samples} == {
            ("sleep_hrv", 48, "ms"), ("skin_temp_delta", -0.25, "C"),
            ("skin_temperature_offset_raw", -25, "vendor_raw"),
        }
        assert all(row.source_scope == "user_summary" and row.fetched_at == NOW.replace(tzinfo=None)
                   for row in samples)
        assert repo.sleep_confirmation(USER, WINDOW.start, WINDOW.end, NOW) == (None, None)
        job, = db.scalars(select(orm.AnalysisJob).filter_by(target_date=DAY)).all()
        assert job.target_date == DAY and job.delivery_period is None and job.execution_context == CONTEXT
        assert repo.promote_queued_sync_analysis_job(USER, DAY, "morning", reason="scheduled") is None
        assert db.scalar(select(orm.NotificationDelivery)) is None


@pytest.mark.parametrize("account_state", ["aligned", "old", "missing"])
def test_identical_band_reads_and_whole_revision_confirm_sleep_only_after_one_hour(sessions, monkeypatch, account_state):
    from vitalis.application.delivery_policy import missing_morning_signals

    proof_scope = "user_summary" if account_state == "aligned" else "device"
    monkeypatch.setattr(settings, "timezone", ZONE)
    wake = WINDOW.start + timedelta(hours=8)
    with sessions.begin() as db:
        HealthRepository(db).upsert_user(USER)
        for offset in range(1, 8):
            prior = DAY - timedelta(days=offset)
            db.add(orm.SleepRecord(user_id=USER, date=prior, data={
                "date": prior.isoformat(), "sleep_duration": 435, "source": "zepp", "source_scope": "user_fused",
            }))

    class StableWatch:
        source_mode = "mock"

        def fetch_band_data(self, *args):
            summary = {"tz": 28800, "isMerged": 1, "slp": {
                "isMerged": 1, "st": int((WINDOW.start + timedelta(minutes=30)).timestamp()),
                "ed": int(wake.timestamp()), "wk": 10, "is": 20, "lb": 5, "obt": 10, "ebt": 485,
            }}
            # Samples stop at 08:12 on every upload, including the final read.
            return {"data": {"items": [{
                "date": DAY.isoformat(),
                "summary": base64.b64encode(json.dumps(summary).encode()).decode(),
                "data_hr": base64.b64encode(bytes([0] * 470 + [65] * 23)).decode(),
            }]}}

        def fetch_events(self, *args):
            account = {
                "eventType": "readiness", "subType": "watch_score",
                "timestamp": int((wake + timedelta(minutes=2 if proof_scope == "user_summary" else -45)).timestamp() * 1000),
                "value": {
                    "deviceId": "app", "deviceSource": 2, "timestamp": int(WINDOW.start.timestamp() * 1000),
                    "sleepHRV": 48, "sleepRHR": 55, "skinTempCalibrated": 0,
                },
            }
            watch = {**account, "timestamp": int((wake + timedelta(minutes=1)).timestamp() * 1000),
                     "value": {**account["value"], "deviceId": "syntheticBand1", "deviceSource": 1,
                               "sleepHRV": 66, "sleepRHR": 46, "skinTempCalibrated": 30}}
            return {"items": [watch] if account_state == "missing" else [watch, account]}

    coordinator = ZeppSyncCoordinator(connector=StableWatch(), session_factory=sessions, wall_clock=lambda: now)
    for minute in (15, 17, 59, 60, 75):
        now = wake + timedelta(minutes=minute)
        prefetch = minute == 17
        trigger = "readiness_probe" if prefetch else "morning_probe"
        with sessions.begin() as db:
            attempt = coordinator.create_attempt(
                USER, window=WINDOW, timezone_name=ZONE, trigger=trigger, trigger_ref=f"{trigger}:{DAY}:{minute}",
                options={} if prefetch else {"sleep_only": True}, repository=HealthRepository(db),
            )
            attempt.created_at = now.replace(tzinfo=None)
        assert coordinator.run_attempt(attempt.id).success
        with sessions() as db:
            raw = ProfileLoader(HealthRepository(db)).load(USER, DAY, as_of=now, timezone_name=ZONE)
            view = report_source_view(raw)
            sleep, _ = SleepAnalyzer().analyze(view, {})
            assert sleep.recorded_after_wake_minutes == 12
            assert sleep.checked_after_wake_minutes == (15 if prefetch else minute)
            proof = sleep.wake_corroboration
            assert (proof is not None) is (minute >= 60)
            if proof is not None:
                assert proof.reference_nights == 7 and proof.reference_window_days == 14
                assert proof.reference_coverage == 0.5 and proof.median_duration_minutes == 435
                assert proof.stable_since == wake + timedelta(minutes=15)
                assert proof.checked_at == now
                assert proof.revision_scope == proof_scope
                assert proof.revision_at == wake + timedelta(minutes=2 if proof_scope == "user_summary" else 1)
                assert proof.fetched_at == wake + timedelta(minutes=17)
                # If the report source view selects different sleep facts, the
                # earlier matching reads cannot confirm the replacement.
                original = view.sleep_by_day[DAY]
                view.sleep_by_day[DAY] = {**original, "wake_time": "08:28:00"}
                assert not SleepAnalyzer().analyze(view, {})[0].finished
                view.sleep_by_day[DAY] = original
            assert sleep.finished is (minute >= 60)
            if minute >= 17:
                hrv = HrvAnalyzer().analyze(view, {})
                vitals = OvernightVitalsAnalyzer().analyze(view, {}, sleep)
                if account_state == "missing":
                    missing = missing_morning_signals({"features": {
                        "sleep": sleep.model_dump(mode="json"), "hrv": hrv.model_dump(mode="json"),
                        "overnight_vitals": vitals.model_dump(mode="json"),
                    }})
                    assert {"sleep_hrv", "sleep_rhr", "skin_temperature_delta_c"} <= set(missing)
                else:
                    assert (hrv.value_ms, hrv.rhr_bpm, vitals.skin_temperature_delta_c) == (48, 55, 0)
            assert db.scalar(select(orm.NotificationDelivery)) is None
            if minute == 15:
                job = db.scalar(select(orm.AnalysisJob).filter_by(target_date=DAY))
                assert job.execution_context == {"origin": "morning_probe", "notification_policy": "suppress"}


@pytest.mark.parametrize("options", [
    {"streams": ["daily_summary/readiness"]}, {"streams": ["sleep"]}, {"sleep_only": True},
    {"workout_only": True}, {"detail_only": True}, {"detail_backfill": True},
    {"decode_dense_files": True}, {"decode_dense_files": "false"}, {"raw_request": {}},
])
def test_probe_cannot_be_combined_with_other_sync_modes(sessions, options):
    coordinator = ZeppSyncCoordinator(connector=WatchScore(), session_factory=sessions)
    with pytest.raises(ZeppAuthError) as err:
        coordinator.create_attempt(USER, window=WINDOW, timezone_name=ZONE, trigger="readiness_probe", options=options)
    assert err.value.kind == "invalid_request"


def test_manual_selection_of_readiness_keeps_its_own_context_and_identity(sessions):
    coordinator = ZeppSyncCoordinator(connector=WatchScore(), session_factory=sessions)
    probe = coordinator.create_attempt(USER, window=WINDOW, timezone_name=ZONE, trigger="readiness_probe")
    context = {"origin": "conversation", "root_id": "synthetic", "notification_policy": "suppress"}
    manual = coordinator.create_attempt(
        USER, window=WINDOW, timezone_name=ZONE, trigger="manual",
        options={"streams": ["daily_summary/readiness"], "execution_context": context},
    )
    assert manual.id != probe.id and manual.trigger == "manual"
    assert manual.options["execution_context"] == context
    assert probe.options["execution_context"] == CONTEXT


@pytest.mark.parametrize("window", [
    FetchWindow(WINDOW.start, WINDOW.end + timedelta(days=1)),
    FetchWindow(WINDOW.start + timedelta(minutes=1), WINDOW.end),
    FetchWindow(WINDOW.start + timedelta(hours=1), WINDOW.end + timedelta(hours=1)),
])
def test_probe_is_limited_to_one_whole_local_day(sessions, window):
    coordinator = ZeppSyncCoordinator(connector=WatchScore(), session_factory=sessions)
    with pytest.raises(ZeppAuthError) as err:
        coordinator.create_attempt(USER, window=window, timezone_name=ZONE, trigger="readiness_probe")
    assert err.value.kind == "invalid_request"


@pytest.mark.parametrize(("failure", "expected"), [("network", "failed"), ("auth", "needs_reauth")])
def test_failed_probe_never_retries_over_the_morning_sync_or_enqueues_delivery(sessions, failure, expected):
    client = WatchScore(failure)
    coordinator = ZeppSyncCoordinator(connector=client, session_factory=sessions, wall_clock=lambda: NOW)
    attempt = coordinator.create_attempt(
        USER, window=WINDOW, timezone_name=ZONE, trigger="readiness_probe",
        options={"execution_context": {"origin": "manual", "notification_policy": "send"}},
    )
    assert attempt.options["execution_context"] == CONTEXT
    coordinator.run_attempt(attempt.id)
    assert len(client.calls) == 1
    with sessions() as db:
        assert HealthRepository(db).sync_attempt(attempt.id).status == expected
        assert db.scalar(select(orm.AnalysisJob)) is None
        assert db.scalar(select(orm.NotificationDelivery)) is None


@pytest.mark.parametrize(("failure", "suppress", "expected"), [
    ("vendor_response", False, "partial"), ("vendor_response", False, "failed"),
    ("auth", False, "needs_reauth"),
    (None, False, "succeeded"), (None, True, "succeeded"),
])
def test_only_successful_morning_completion_can_schedule_delivery(sessions, monkeypatch, failure, suppress, expected):
    monkeypatch.setattr(settings, "timezone", ZONE)

    class MorningClient(MockZeppClient):
        def fetch_band_data(self, *args):
            if failure:
                raise ZeppAuthError("synthetic read failed", kind=failure)
            return super().fetch_band_data(*args)

    coordinator = ZeppSyncCoordinator(
        connector=MorningClient(timezone_name=ZONE), session_factory=sessions, wall_clock=lambda: NOW,
    )
    context = {"origin": "synthetic", "notification_policy": "suppress"} if suppress else {}
    attempt = coordinator.create_attempt(
        USER, window=WINDOW, timezone_name=ZONE, trigger="morning", options={"execution_context": context},
    )
    # An inventory update alone is retained, but cannot make a failed health
    # read a partial health sync.
    first_stream = "devices" if expected == "failed" else "heart_rate"
    with sessions.begin() as db:
        # Leave one actual source write and the final band read to run. Keep
        # workout chunks so completion also invalidates training coverage.
        for chunk in HealthRepository(db).sync_chunks(attempt.id):
            if chunk.stream == first_stream:
                chunk.ordinal = 0
            elif chunk.stream != "sleep":
                chunk.status = "succeeded"
    first = coordinator.run_attempt(attempt.id, max_chunks=1)
    assert first.progress["status"] == "queued"
    with sessions() as db:
        assert db.scalar(select(orm.Device if first_stream == "devices" else orm.MetricSample)) is not None
        source_job, = db.scalars(select(orm.AnalysisJob).filter_by(target_date=DAY)).all()
        assert source_job.delivery_period is None
        assert source_job.execution_context.get("notification_policy") == "suppress"

    assert coordinator.run_attempt(attempt.id).progress["status"] == expected
    with sessions() as db:
        jobs = db.scalars(select(orm.AnalysisJob).filter_by(target_date=DAY)).all()
        silent = [job for job in jobs if job.execution_context.get("notification_policy") == "suppress"]
        assert silent and all(job.delivery_period is None for job in silent)
        assert source_job.id in {job.id for job in silent}
        if expected == "succeeded" and not suppress:
            delivery, = [job for job in jobs if job not in silent]
            assert delivery.delivery_period == "morning"
            assert delivery.priority > max(job.priority for job in silent)
        else:
            assert len(silent) == len(jobs)
        assert db.scalar(select(orm.NotificationDelivery)) is None
