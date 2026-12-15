"""Late training is compared to the report actually sent, never a clock guess."""
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy.orm import sessionmaker

from vitalis.adapters.persistence import HealthRepository, session_scope
from vitalis.bootstrap import get_intelligence_command
from vitalis.domain import DailyMetric
from vitalis.domain.models import Workout
from vitalis.intelligence.evening_briefing import EveningBriefingEngine
from vitalis.intelligence.morning_briefing import MorningBriefingEngine
from vitalis.intelligence.report_rendering import render_report


DAY = date(2026, 10, 17)
EVENING = datetime(2026, 10, 17, 15, 5, tzinfo=timezone.utc)
MORNING = datetime(2026, 10, 18, 1, 30, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def isolated_store(monkeypatch):
    from vitalis.adapters.persistence import database

    engine = database._create_engine("sqlite:///:memory:")
    database.init_db(engine)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(
        bind=engine, expire_on_commit=False, autoflush=False,
    ))
    try:
        yield
    finally:
        engine.dispose()


def test_morning_compares_late_training_to_sent_evening_even_after_reanalysis():
    user = f"late-training-{uuid4().hex}"
    with session_scope() as db:
        repo = HealthRepository(db)
        repo.upsert_user(user)
        repo.bind_source_mode(user, "mock")
    sent = get_intelligence_command(now_factory=lambda: EVENING).analyze(user, DAY)
    with session_scope() as db:
        repo = HealthRepository(db)
        delivery = repo.enqueue_notification_delivery(user, sent.run.id, "evening", DAY)
        delivery.status = "accepted"
        delivery.provider_id = "synthetic-provider"
        repo.analysis_run(user, sent.run.id).config_digest = "previous-release-rules"
        repo.save_workout(Workout(
            user_id=user, workout_id="late-strength", source="zepp",
            started_at=EVENING - timedelta(minutes=35),
            ended_at=EVENING + timedelta(minutes=15), duration=50,
            type="strength", training_family="strength", sport_mode_label="力量训练",
        ))
    revised = get_intelligence_command(now_factory=lambda: MORNING).analyze(user, DAY)
    result = get_intelligence_command(now_factory=lambda: MORNING).analyze(user, DAY + timedelta(days=1))
    updates = result.daily.report_context["late_training_updates"]
    assert updates["previous_analysis_run_id"] == sent.run.id != revised.run.id
    assert updates["date"] == DAY.isoformat()
    assert updates["items"][0]["change"] == "added"
    assert updates["items"][0]["workout"]["duration_minutes"] == 50
    for facts_only in (False, True):
        briefing = MorningBriefingEngine().build_payload(
            result.daily.model_dump(mode="json"), {"facts_only": facts_only},
        )
        for target in ("markdown", "html"):
            content = render_report(briefing, target).content
            assert "较昨晚晚报补入力量训练 50 分钟，已纳入本次分析" in content
    with session_scope() as db:
        delivery = HealthRepository(db).notification_delivery_for_key(user, DAY, "evening")
        assert delivery.status == "accepted" and delivery.analysis_run_id == sent.run.id


@pytest.mark.parametrize("status,scope,steps,shown", [
    ("accepted", "user_summary", 6200, True), ("delivered", "user_summary", 3500, True),
    ("accepted", "user_summary", 4000, False), ("accepted", "user_fused", 6200, False),
    ("uncertain", "user_summary", 6200, False),
])
def test_morning_only_mentions_a_revision_to_the_same_sent_step_total(status, scope, steps, shown):
    user = f"synthetic-steps-{uuid4().hex}"
    def record(value, source_scope, stamp):
        return DailyMetric(user_id=user, date=DAY, metric="steps", value=value, unit="steps",
                           source_scope=source_scope, fetched_at=stamp)
    with session_scope() as db:
        repo = HealthRepository(db)
        repo.upsert_user(user)
        repo.bind_source_mode(user, "mock")
        repo.save_daily_metrics([record(4000, scope, EVENING)])
    sent = get_intelligence_command(now_factory=lambda: EVENING).analyze(user, DAY)
    with session_scope() as db:
        repo = HealthRepository(db)
        delivery = repo.enqueue_notification_delivery(user, sent.run.id, "evening", DAY)
        delivery.status, delivery.provider_id = status, "synthetic"
        repo.save_daily_metrics([record(steps, "user_summary", MORNING)])
    result = get_intelligence_command(now_factory=lambda: MORNING).analyze(user, DAY + timedelta(days=1))
    context = result.daily.report_context
    assert ("late_step_update" in context) == shown
    if shown:
        assert context["late_step_update"]["previous_analysis_run_id"] == sent.run.id
        assert context["late_step_update"]["calendar_semantics"] == "activity_day"
    report = MorningBriefingEngine().build_payload(result.daily)
    for fmt in ("markdown", "html"):
        text = render_report(report, fmt).content
        assert ("昨日步数" in text) == shown
        if shown:
            assert f"4,000 步更新为 {steps:,} 步" in text
        assert "昨天的活动" not in text and "多走" not in text
        assert "昨日步数" not in render_report({**report, "delivery_metadata": {"retrospective": True}}, fmt).content


def _workout(key="one", **overrides):
    return {"workout_id": key, "source": "zepp", "date": DAY.isoformat(),
            "started_at": "2026-10-17T14:30:00Z", "duration_minutes": 50,
            "sport_mode_label": "力量训练", "vendor_load": None, **overrides}


def _comparison(previous, current, **overrides):
    from vitalis.intelligence.training_updates import compare_evening_training

    baseline = {"user_id": "owner", "date": DAY.isoformat(), "analysis_run_id": "sent",
                "as_of": EVENING.isoformat(), "workouts": previous, **overrides}
    return compare_evening_training(
        user_id="owner", day=DAY + timedelta(days=1), as_of=MORNING,
        workouts=current, previous=baseline,
    )


def test_same_instant_in_different_timezones_preserves_the_step_update():
    from vitalis.intelligence.training_updates import compare_evening_steps

    point = {"metric": "steps", "value": 120, "unit": "steps", "observed_at": DAY.isoformat(),
             "provenance": {"source": "zepp", "source_scope": "user_fused"}}
    previous = {"user_id": "owner", "date": DAY.isoformat(), "analysis_run_id": "sent",
                "as_of": EVENING.isoformat(), "steps": point}
    current = {"user_id": "owner", "date": DAY.isoformat(), "as_of": MORNING.isoformat(),
               "activity": {"steps": dict(point, value=240)}}
    local = MORNING.astimezone(timezone(timedelta(hours=8)))
    args = dict(user_id="owner", day=DAY + timedelta(days=1), as_of=local, previous=previous)
    assert compare_evening_steps(activity=current, **args)["value"] == 240
    for bad in ("", EVENING.isoformat(), local.replace(tzinfo=None).isoformat()):
        assert compare_evening_steps(activity=dict(current, as_of=bad), **args) is None


def test_equal_late_sessions_are_not_lost_when_morning_omits_yesterdays_full_workouts():
    from tests.test_report_content import synthetic_daily_fixture

    raw = synthetic_daily_fixture("complete")
    raw["date"] = "2026-10-18"
    workouts = [_workout("first", started_at="2026-10-17T07:00:00Z"), _workout("second")]
    raw["features"]["training"]["recent_workouts"] = workouts
    raw["report_context"]["late_training_updates"] = _comparison([], workouts)
    text = render_report(MorningBriefingEngine().build_payload(raw)).content
    assert "较昨晚晚报补入力量训练共 2 场，每场 50 分钟" in text
    assert "昨天已记录的训练" not in text


def test_training_comparison_keeps_source_identity_and_measured_changes_only():
    original = _workout()
    assert _comparison([original], [deepcopy(original)]) is None
    revised = _comparison([original], [_workout(duration_minutes=60)])
    assert revised["items"][0]["change"] == "updated"
    assert revised["items"][0]["previous"]["duration_minutes"] == 50
    assert _comparison([original], [_workout(source="other")])["items"][0]["change"] == "added"
    assert _comparison([original], [_workout(recognition_confidence="HIGH")]) is None
    assert _comparison([], [_workout(date="2026-10-18")]) is None
    assert _comparison([], [_workout(workout_id="")]) is None


def test_only_newly_covered_minutes_are_attached_to_yesterdays_training_in_the_morning():
    from tests.test_report_content import synthetic_daily_fixture

    early = {"minute": 1, "drop_bpm": 12, "elapsed_seconds": 60, "offset_seconds": 0,
             "fetched_at": EVENING.isoformat()}
    late = {**early, "minute": 2, "elapsed_seconds": 120, "drop_bpm": 23, "fetched_at": MORNING.isoformat()}
    group = {"source": "zepp", "source_scope": "device", "unit": "bpm", "device_id": "synthetic",
             "device_label": "腕表", "end_bpm": 150, "end_fetched_at": EVENING.isoformat(),
             "status": "PARTIAL", "points": [early]}
    old = _workout(heart_rate_recovery=[group])
    new = _workout(heart_rate_recovery=[{**group, "points": [early, late]}])
    change = _comparison([old], [new])
    assert change and not change["items"] and change["late_recovery"]
    assert _comparison([new], [new]) is None and _comparison([_workout()], [old]) is None
    assert _comparison([old], [new], user_id="other") is None
    switched = _workout(heart_rate_recovery=[{
        **group, "device_id": "other-alias", "physical_device_id": "synthetic",
        "points": [{**early, "fetched_at": MORNING.isoformat()}],
    }])
    assert _comparison([old], [switched]) is None
    incoming = _workout(heart_rate_recovery=[{**group, "workout_fetched_at": MORNING.isoformat()}])
    assert _comparison([], [incoming])["late_recovery"]
    raw = synthetic_daily_fixture("complete")
    raw["date"] = "2026-10-18"
    raw["features"]["training"]["recent_workouts"] = [new]
    raw["report_context"]["late_training_updates"] = change
    report = MorningBriefingEngine().build_payload(raw)
    for fmt in ("markdown", "html"):
        text = render_report(report, fmt).content
        assert "昨晚晚报后补齐" in text and "2 分钟后下降 23" in text
        assert "1 分钟后下降 12" not in text and "较昨晚晚报更新" not in text
        assert "2 分钟后下降 23" not in render_report({**report, "delivery_metadata": {"facts_only": True}}, fmt).content


def test_updated_training_notice_preserves_new_value_without_claiming_a_new_session():
    from tests.test_report_content import synthetic_daily_fixture

    payload = synthetic_daily_fixture("complete")
    payload["date"] = "2026-10-18"
    payload["features"]["training"]["recent_workouts"] = [_workout(duration_minutes=60)]
    payload["report_context"]["late_training_updates"] = _comparison(
        [_workout()], [_workout(duration_minutes=60)],
    )
    text = render_report(MorningBriefingEngine().build_payload(payload)).content
    assert "较昨晚晚报更新力量训练 1 小时" in text
    assert "补入力量训练" not in text


@pytest.mark.parametrize("override", [
    {"user_id": "someone-else"}, {"date": "2026-10-16"},
    {"as_of": "2026-10-19T00:00:00Z"}, {"as_of": None},
])
def test_unqualified_previous_report_never_claims_late_training(override):
    assert _comparison([], [_workout()], **override) is None


@pytest.mark.parametrize("status", ["pending", "failed", "uncertain", "deferred"])
def test_unsent_or_uncertain_report_is_not_a_sent_training_baseline(status):
    user = f"unsent-training-{uuid4().hex}"
    with session_scope() as db:
        repo = HealthRepository(db)
        repo.upsert_user(user)
    result = get_intelligence_command(now_factory=lambda: EVENING).analyze(user, DAY)
    with session_scope() as db:
        repo = HealthRepository(db)
        repo.enqueue_notification_delivery(user, result.run.id, "evening", DAY).status = status
        db.flush()
        assert repo.sent_evening_report(user, DAY, as_of=MORNING) is None


def test_evening_states_scope_and_keeps_next_day_advice_provisional():
    from tests.test_report_content import synthetic_daily_fixture

    payload = synthetic_daily_fixture("complete")
    payload["features"]["training"]["strength"]["recent_sessions"] = [{
        "date": payload["date"], "comparisons": [{
            "comparable": True, "delta_total_repetitions": 2,
            "reference_workout_date": "2026-09-01", "exercise_name": "深蹲",
        }],
    }]
    report = EveningBriefingEngine().build_payload(payload)
    assert report["suggestions"]
    for target in ("markdown", "html"):
        content = render_report(report, target).content
        assert "未同步或之后的训练尚未计入" in content
        assert "明日安排暂定" in content
    facts = EveningBriefingEngine().build_payload(payload, {"facts_only": True})
    assert facts["suggestions"] == []
