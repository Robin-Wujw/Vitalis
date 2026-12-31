"""Only an opted-in binding can probe Zepp, and only changes queue work."""
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from vitalis.adapters.persistence import HealthRepository, session_scope
from vitalis.adapters.zepp import ZeppConnector
from vitalis.adapters.zepp.workout_poll import poll_strength
from vitalis.config import settings
from vitalis.scheduler import jobs

DAY = date(2026, 7, 2)
NOW = datetime(2026, 7, 1, 16, 7, tzinfo=UTC)
ZONE = "Asia/Shanghai"


def test_fresh_worker_loads_zepp_before_immediate_jobs_share_the_import_lock():
    # Running this in pytest itself would hide the race behind its import cache.
    program = """
import sys
from vitalis.entrypoints import worker
from vitalis.scheduler import jobs
jobs.settings.zepp_mock = False
jobs.settings.xunji_file = "/fake/private"
jobs.settings.xunji_auto_refresh = True
def check_before_threads(self):
    assert self.get_job('workout_poll') and self.get_job('sync_dispatcher')
    assert 'vitalis.adapters.zepp.workout_poll' in sys.modules
    assert 'vitalis.adapters.zepp.parser' in sys.modules
    assert hasattr(sys.modules['vitalis.adapters.zepp.parser'], 'WorkoutDetailLimitError')
jobs.BackgroundScheduler.start = check_before_threads
worker.start_scheduler()
"""
    subprocess.run([sys.executable, "-B", "-c", program], check=True, timeout=45)


class Cloud:
    def __init__(self):
        self.calls = []
        self.items = []
        self.closed = False
        self.hook = None

    def set_timeout(self, timeout):
        self.timeout = timeout

    def fetch_sport_history(self, sport, start, stop, need_sub_data):
        self.calls.append((start, stop))
        if self.hook:
            self.hook()
        return {"data": {"items": self.items, "next": -1}}

    def close(self):
        self.closed = True

    def fetch_sport_detail(self, workout_id, source):
        row = [""] * 62
        row[:3] = ["1", "30", "-1"]
        row[21:24] = ["20", "8", "0"]
        row[28] = "3"
        return {"data": {"trackid": workout_id, "source": source, "lap": ",".join(row)}}


def item(minutes=1, sport=52):
    started = NOW - timedelta(minutes=minutes)
    return {"trackid": int(started.timestamp()), "type": sport,
            "start_time": started.isoformat(), "end_time": (started + timedelta(seconds=30)).isoformat(),
            "source": "watch", "total_group": 1, "strength_training_group": [{"actionType": 3, "count": 8}]}


@pytest.fixture()
def job(monkeypatch, request):
    owner = "poll-" + request.node.name[-52:]
    with session_scope() as db:
        repo = HealthRepository(db)
        repo.upsert_user(owner)
        repo.bind_source_mode(owner, "real")
        account = repo.ensure_source_account(owner, "zepp", "source-" + owner)
        ident = account.id
    monkeypatch.setattr(settings, "zepp_mock", False)
    monkeypatch.setattr(settings, "timezone", ZONE)
    cloud = Cloud()
    connector = ZeppConnector(mock=False)
    monkeypatch.setattr(connector, "_client_for", lambda db, user: cloud)
    saved = []
    review = SimpleNamespace(poll_owner=lambda: (owner, ident), zone=ZONE,
        workouts=lambda *a, **kw: {"workouts": saved, "coverage": {"truncated": False}, "total": len(saved)})
    return review, cloud, connector, saved, owner


def test_empty_and_unrelated_workouts_do_not_enqueue(job):
    review, cloud, connector, _, owner = job
    assert not poll_strength(review, connector, NOW)
    cloud.items = [item(sport=1), item(minutes=4000)]
    assert not poll_strength(review, connector, NOW)
    assert cloud.closed and len(cloud.calls) == 2 and cloud.timeout == 12
    with session_scope() as db:
        assert not HealthRepository(db).sync_attempts(owner, "zepp")


def test_new_workout_creates_suppressed_single_day_queue_and_deduplicates(job):
    review, cloud, connector, _, owner = job
    cloud.items = [item(), item()]
    assert poll_strength(review, connector, NOW)
    assert not poll_strength(review, connector, NOW)
    with session_scope() as db:
        repo = HealthRepository(db)
        attempt, = repo.sync_attempts(owner, "zepp")
        assert attempt.options["workout_only"] is True
        assert attempt.options["execution_context"]["notification_policy"] == "suppress"
        assert attempt.window_start.replace(tzinfo=UTC) == datetime(2026, 7, 1, 16, tzinfo=UTC)
        assert attempt.window_end - attempt.window_start == timedelta(days=1)
        assert {c.stream for c in repo.sync_chunks(attempt.id)} == {"workouts"}


def test_yesterdays_changed_action_is_found_across_midnight(job):
    review, cloud, connector, saved, owner = job
    cloud.items = [item(15)]
    from vitalis.adapters.zepp.parser import ZeppParser
    workout, = ZeppParser().parse_sport_history({"data": {"items": cloud.items}}, sport_hint="run")
    saved.append({**workout.model_dump(mode="json"), "detail_available": True,
                  "strength_details": {"strength_sets": [{"order": 1}]}})
    assert not poll_strength(review, connector, NOW)
    cloud.items[0]["strength_training_group"][0]["actionType"] = 62
    assert poll_strength(review, connector, NOW)
    with session_scope() as db:
        attempt, = HealthRepository(db).sync_attempts(owner, "zepp")
        assert attempt.window_start.replace(tzinfo=UTC) == datetime(2026, 6, 30, 16, tzinfo=UTC)


@pytest.mark.parametrize("older", [[], [{"order": 1, "vendor_exercise_code": 66, "repetitions": 8}],
                                   [{"order": 1, "vendor_exercise_code": 3, "repetitions": 9}]])
def test_changed_summary_does_not_hide_old_nonempty_detail(job, older):
    from vitalis.adapters.zepp.parser import ZeppParser

    review, cloud, connector, saved, _ = job
    cloud.items = [item()]
    workout, = ZeppParser().parse_sport_history({"data": {"items": cloud.items}}, sport_hint="run")
    sets = [dict(x, source="lap_62") for x in older] or [
        {"order": 1, "source": "lap_62"}, {"order": 2, "source": "lap_62"}]
    saved.append({**workout.model_dump(mode="json"), "detail_available": True,
                  "strength_details": {"strength_sets": sets}})
    assert poll_strength(review, connector, NOW) == 1


def test_late_end_time_only_refreshes_the_same_workout(job):
    from vitalis.adapters.zepp.parser import ZeppParser

    review, cloud, connector, saved, _ = job
    cloud.items = [item()]
    workout, = ZeppParser().parse_sport_history({"data": {"items": cloud.items}}, sport_hint="run")
    assert workout.ended_at is not None
    saved.append({**workout.model_dump(mode="json"), "ended_at": None, "detail_available": True,
                  "strength_details": {"strength_sets": [{"order": 1}]}})
    assert poll_strength(review, connector, NOW) == 1


def test_rotation_while_network_in_flight_discards_observation(job):
    review, cloud, connector, _, owner = job
    cloud.items = [item()]

    def rotate():
        with session_scope() as db:
            HealthRepository(db).source_account(owner, "zepp").fence_epoch += 1
    cloud.hook = rotate
    assert not poll_strength(review, connector, NOW)
    with session_scope() as db:
        assert not HealthRepository(db).sync_attempts(owner, "zepp")


def test_poll_to_durable_sync_to_private_preview(job, tmp_path):
    from vitalis.adapters.xunji import XunjiFiles
    from vitalis.adapters.zepp.sync_coordinator import ZeppSyncCoordinator
    from vitalis.application.xunji import TrainingReview
    from vitalis.bootstrap import get_workout_statistics

    bound, cloud, connector, _, owner = job
    cloud.items = [item()]
    review = TrainingReview(
        XunjiFiles(tmp_path / "test"), lambda _: bound.poll_owner()[1],
        get_workout_statistics().list_workouts,
        lambda key, day: {"trains": [], "truncated": False}, ZONE,
        movements=lambda key: {"movements": [{"name": "杠铃深蹲"}], "custom_movements": []},
        zepp={3: ("杠铃深蹲", "barbell_squat")}, revision="test",
    )
    review.connect(owner, "example", DAY - timedelta(days=1))
    assert poll_strength(review, connector, NOW) == 1
    with session_scope() as db:
        attempt_id = HealthRepository(db).sync_attempts(owner, "zepp")[0].id
    report = ZeppSyncCoordinator(connector=connector).run_attempt(attempt_id)
    assert report.success
    assert review.prepare(DAY)
    result = review.compare(owner, DAY)
    assert result["preview"]["state"] == "ready"
    movement, = result["preview"]["train"]["movements"]
    assert movement["name"] == "杠铃深蹲" and movement["sets"][0]["reps"] == 8
    assert poll_strength(review, connector, NOW + timedelta(minutes=5)) == 0


def test_connection_errors_do_not_print_private_payload(monkeypatch, caplog):
    from vitalis import bootstrap
    def fail():
        raise RuntimeError("secret data")
    monkeypatch.setattr(bootstrap, "get_xunji_review", fail)
    jobs.workout_poll_job()
    assert "secret data" not in caplog.text


def test_poll_only_registered_for_explicit_real_binding(monkeypatch):
    monkeypatch.setattr(jobs.BackgroundScheduler, "start", lambda self: None)
    monkeypatch.setattr(settings, "zepp_mock", False)
    monkeypatch.setattr(settings, "xunji_file", "/fake/private")
    monkeypatch.setattr(settings, "xunji_auto_refresh", False)
    assert jobs.start_scheduler().get_job("workout_poll") is None
    monkeypatch.setattr(settings, "xunji_auto_refresh", True)
    active = jobs.start_scheduler()
    assert active.get_job("workout_poll").trigger.interval == timedelta(minutes=5)
    assert active.get_job("xunji_review").trigger.interval == timedelta(minutes=1)
    monkeypatch.setattr(settings, "zepp_mock", True)
    assert jobs.start_scheduler().get_job("workout_poll") is None
