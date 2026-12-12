"""Synthetic, time-ordered checks for decisions before and after a bad night."""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest

from vitalis.application.analysis import AnalysisDataset, AnalysisPolicy, AnalysisRequest, analyze
from vitalis.intelligence.contracts import SubjectiveFeedback, TrainingPreferences
from vitalis.intelligence.profile import RawDailyProfile, SeriesPoint
from vitalis.intelligence.readiness import body_signal_warning, readiness_score, wake_charge_summary


DAY = date(2026, 8, 17)
NOW = datetime(2026, 8, 17, 9, tzinfo=timezone.utc)
ACCOUNT = {"source": "zepp", "source_scope": "user_summary"}


def ago(n):
    return DAY - timedelta(days=n)


def stream(metric, unit, center, variation, *latest):
    return [
        SeriesPoint(metric, latest[i] if i < len(latest) else center + (-1)**i * variation,
                    unit, ago(i), ago(i), **ACCOUNT)
        for i in range(65)
    ]


def profile(nights=0):
    raw = RawDailyProfile("demo", DAY, NOW, "UTC", training_preferences=TrainingPreferences(user_id="demo"))
    raw.sleep_by_day = {
        ago(i): dict(date=ago(i), sleep_duration=480 + (-1)**i * 20, wake_time="07:00", **ACCOUNT)
        for i in range(65)
    }
    raw.series = {
        "sleep_rhr": stream("sleep_rhr", "bpm", 55, 2, *([65] * nights)),
        "sleep_hrv": stream("sleep_hrv", "ms", 55, 3, 64),
        "skin_temp_delta": stream("skin_temp_delta", "C", 0, .1, *([.8] * nights)),
    }
    raw.training_history_coverage = {"prior_7d_verified": True, "verified_days": [ago(i) for i in range(36)]}
    return raw


def run(raw, *feedback):
    request = AnalysisRequest(raw.user_id, DAY, "demo-run", raw.as_of, "UTC")
    return analyze(AnalysisDataset(raw, response_feedback=feedback), request, AnalysisPolicy("UTC")).daily


def feedback(**values):
    return SubjectiveFeedback(id="sample", user_id="demo", date=DAY, created_at=NOW, **values)


@pytest.mark.parametrize("nights,code", [(1, "BODY_SIGNAL_WATCH"), (2, "BODY_SIGNAL_WARNING")])
def test_strong_paired_deviation_is_visible_even_with_high_hrv(nights, code):
    raw = profile(nights)
    report = run(raw)
    event = next(item for item in report.events if item.type == code)
    assert event.end_date == DAY and event.baseline_window_days == 28
    assert "静息心率" in event.summary and "皮温" in event.summary
    assert {i.fact for i in event.evidence} == {"resting_hr", "skin_temperature_delta"}
    assert report.decision.action == "TRAIN_LIGHT" and code in report.decision.drivers
    assert report.decision.action_plan.optional_session is None
    assert report.features.recovery.body_signal_inputs["resting_hr"]["reference_days"] == 28
    assert body_signal_warning(raw)["warning"] is (nights == 2)


def test_no_alert_for_lone_or_stale_signal_and_no_future_observations():
    raw = profile(1)
    raw.series["sleep_rhr"][0] = replace(raw.series["sleep_rhr"][0], fetched_at=NOW + timedelta(hours=1))
    assert not any(e.type.startswith("BODY_SIGNAL") for e in run(raw).events)
    raw = profile(1)
    raw.series["sleep_hrv"] = stream("sleep_hrv", "ms", 60, 3, 35)
    raw.series["skin_temp_delta"] = stream("skin_temp_delta", "C", 0, .1, -.6)
    raw.series["sleep_rhr"] = stream("sleep_rhr", "bpm", 55, 2, 42)
    assert body_signal_warning(raw)["event"] is None


def test_watch_does_not_need_yesterdays_measurement_or_use_thin_history():
    raw = profile(1)
    raw.series["sleep_rhr"][2] = replace(raw.series["sleep_rhr"][2], value=55)
    del raw.series["sleep_rhr"][1]
    assert body_signal_warning(raw)["event"].type == "BODY_SIGNAL_WATCH"
    raw.series["sleep_rhr"] = raw.series["sleep_rhr"][:14]
    assert body_signal_warning(raw)["event"] is None


@pytest.mark.parametrize("values,driver", [
    ({"behavior_tags": ["illness"]}, "SELF_REPORTED_ILLNESS"),
    ({"feeling_score": 1}, "SELF_REPORTED_FATIGUE"),
    ({"physical_fatigue": 5}, "SELF_REPORTED_FATIGUE"),
])
def test_explicit_current_discomfort_takes_priority_even_with_good_device_signals(values, driver):
    report = run(profile(), feedback(**values))
    assert driver in report.decision.drivers
    assert report.decision.action == "REST"
    assert report.decision.action_plan.optional_session is None
    assert report.report_context["daily_feedback"]["source"] == "user"
    assert report.decision.evidence.gates[0].triggered


def test_no_feedback_leak_across_time_or_people_and_later_notes_preserve_scores():
    bad = feedback(behavior_tags=["illness"])
    neutral = feedback(feeling_score=4)
    earlier = neutral.model_copy(update={"created_at": NOW - timedelta(minutes=5)})
    rows = [bad.model_copy(update=update) for update in (
        {"user_id": "other"}, {"date": ago(1)}, {"created_at": NOW + timedelta(minutes=5)},
    )]
    result = run(profile(), earlier, *rows, feedback(notes="note"))
    assert result.decision == run(profile()).decision
    assert result.report_context["daily_feedback"]["feeling_score"] == 4
    assert "daily_feedback" not in run(profile()).report_context


def test_only_verified_previous_training_days_can_contribute_to_morning_score():
    raw = profile()
    raw.training_by_day = {ago(i): {"total_load": 50, "source": "zepp"} for i in (1, 8, 15, 22)}
    raw.training_by_day[DAY] = {"total_load": 150, "source": "zepp"}
    assert readiness_score(raw)["components"]["load"]["acwr"] == 1
    raw.training_history_coverage["verified_days"].remove(ago(12))
    assert readiness_score(raw)["components"]["load"]["score"] is None


def test_no_grade_for_load_only_or_a_single_fresh_metric():
    raw = profile()
    raw.series = {"training_load": stream("training_load", "load", 30, 2)}
    raw.sleep_by_day = {DAY: raw.sleep_by_day[DAY]}
    raw.sleep_by_day[DAY]["sleep_duration"] = 280
    result = run(raw)
    assert result.features.recovery.readiness_score is None
    assert result.decision.action == "INSUFFICIENT_DATA"
    raw.series["sleep_hrv"] = stream("sleep_hrv", "ms", 50, 2)[1:]
    raw.series["sleep_rhr"] = stream("sleep_rhr", "bpm", 50, 2)
    assert readiness_score(raw)["score"] is None


def test_short_sleep_streak_survives_high_hrv_but_not_a_gap():
    raw = profile()
    for i in range(3):
        raw.sleep_by_day[ago(i)]["sleep_duration"] = 405
    result = run(raw)
    assert "SLEEP_SHORT_STREAK" in result.decision.drivers
    assert result.decision.action in {"TRAIN_LIGHT", "RECOVERY", "REST"}
    del raw.sleep_by_day[ago(1)]
    assert "SLEEP_SHORT_STREAK" not in run(raw).decision.drivers


def test_afternoon_charge_does_not_rewrite_wake_or_change_decision():
    raw = profile()
    raw.as_of = NOW + timedelta(hours=12)
    before = run(raw)
    raw.series["hybrid_charge"] = [
        SeriesPoint("hybrid_charge", 45, "score", DAY, NOW - timedelta(hours=2), **ACCOUNT),
        SeriesPoint("hybrid_charge", 99, "score", DAY, NOW + timedelta(hours=6), **ACCOUNT),
    ]
    assert wake_charge_summary(raw)["wake_charge"] == 45
    assert run(raw).features.recovery.readiness_score == before.features.recovery.readiness_score
    del raw.series["hybrid_charge"][0]
    assert wake_charge_summary(raw)["wake_charge"] is None


def test_unusually_high_hrv_is_context_not_a_recovery_bonus_or_illness():
    raw = profile()
    raw.series["sleep_hrv"] = stream("sleep_hrv", "ms", 55, 3, 82)
    result = run(raw)
    codes = {e.type for e in result.events}
    assert "HRV_UNUSUAL_HIGH" in codes
    assert not codes.intersection({"HRV_RECOVERY", "BODY_SIGNAL_WARNING", "BODY_SIGNAL_WATCH"})
    assert "HRV_ABOVE_BASELINE" not in result.features.recovery.positive_signals
    assert readiness_score(raw)["components"]["hrv"]["score"] is None
    raw.series["sleep_hrv"] = stream("sleep_hrv", "ms", 55, 3, 59)
    assert "HRV_UNUSUAL_HIGH" not in {e.type for e in run(raw).events}
    assert readiness_score(raw)["components"]["hrv"]["score"] > 50


def test_late_nightly_hrv_is_not_an_early_warning():
    raw = profile()
    for i in range(3):
        raw.sleep_by_day[ago(i)]["sleep_duration"] = 400
    hrv = raw.series["sleep_hrv"] = stream("sleep_hrv", "ms", 50, 2, 72)
    hrv[0] = replace(hrv[0], fetched_at=NOW + timedelta(hours=3))
    morning = run(raw)
    assert "SLEEP_SHORT_STREAK" in morning.decision.drivers
    assert "HRV_UNUSUAL_HIGH" not in {e.type for e in morning.events}
    assert "hrv" in morning.features.recovery.readiness_missing_components
    raw.as_of = NOW + timedelta(hours=4)
    later = run(raw)
    assert "HRV_UNUSUAL_HIGH" in {e.type for e in later.events}
    assert "SLEEP_SHORT_STREAK" in later.decision.drivers
    assert later.decision.action not in {"TRAIN_NORMAL", "TRAIN_HARD"}


def test_load_and_first_sleep_cannot_release_a_training_plan():
    raw = profile()
    raw.series = {}
    raw.sleep_by_day = {DAY: dict(raw.sleep_by_day[DAY], sleep_duration=280)}
    raw.training_by_day = {
        ago(i): {"total_load": 80, "workout_count": 1, "total_duration": 40, "source": "zepp"}
        for i in (3, 10, 17, 24, 31)
    }
    report = run(raw)
    assert report.features.recovery.readiness_score is None
    assert report.decision.action == "INSUFFICIENT_DATA"
    assert report.decision.action_plan.primary_session is None
    assert report.features.recovery.status == "INSUFFICIENT_DATA"


def test_warning_still_applies_when_current_observation_marked_improving():
    from vitalis.intelligence.report_summary import current_body_signals
    event = {"type": "BODY_SIGNAL_WARNING", "summary": "连续两晚偏离个人范围。",
             "lifecycle": "IMPROVING", "last_observed_date": str(DAY), "end_date": str(DAY)}
    assert current_body_signals({"date": str(DAY), "events": [event]})
    assert not current_body_signals({"date": str(ago(-1)), "events": [event]})


def test_shadow_comparison_uses_independent_vote_and_keeps_first_night_separate(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock
    from vitalis.application import shadow_batch

    repo = Mock()
    repo.latest_analysis_snapshot.return_value = SimpleNamespace(payload={
        "features": {"recovery": {"state": "NORMAL", "vote_state": "SUPPRESSED"}},
    })
    repo.subjective_feedback.return_value = []
    repo.shadow_results.return_value = []
    raw = profile(1)
    monkeypatch.setattr(shadow_batch.ProfileLoader, "load", lambda *args, **kwargs: raw)
    batch = shadow_batch.ShadowBatch(lambda: nullcontext(SimpleNamespace(repository=repo)),
                                    timezone_name="UTC", now_factory=lambda: NOW)
    result = batch.calculate(raw.user_id, DAY)
    assert result["feeling_calibration"][1]["state"] == "INSUFFICIENT_DATA"
    assert result["readiness"][1]["comparison"]["vote_state"] == "SUPPRESSED"
    report = shadow_batch.shadow_report("body_signal", [(DAY, result["body_signal"][1])])
    assert report["watch_days"][0]["date"] == DAY.isoformat()
    assert report["warning_days"] == []


def test_prior_high_outlier_cannot_inflate_this_weeks_hrv():
    raw = profile()
    raw.series["sleep_hrv"] = stream("sleep_hrv", "ms", 55, 3, 55, 150)
    value = readiness_score(raw)["components"]["hrv"]["score"]
    raw.series["sleep_hrv"].pop(1)
    assert value == readiness_score(raw)["components"]["hrv"]["score"]


def test_stale_feedback_projection_cannot_be_used_as_input():
    raw = profile()
    raw.report_context["daily_feedback"] = {"calendar_day": ago(1).isoformat(), "illness": True}
    assert run(raw).decision == run(profile()).decision


def test_naive_utc_charge_samples_match_local_wake_and_never_a_later_peak():
    raw = profile()
    raw.timezone_name = "Asia/Shanghai"
    raw.series["hybrid_charge"] = [
        SeriesPoint("hybrid_charge", 55, "score", DAY, datetime(2026, 8, 16, 23), **ACCOUNT),
        SeriesPoint("hybrid_charge", 90, "score", DAY, datetime(2026, 8, 17, 7), **ACCOUNT),
    ]
    assert wake_charge_summary(raw)["wake_charge"] == 55


@pytest.mark.parametrize("nightly,unusual", [(59, False), (60, True)])
def test_high_hrv_threshold_includes_exactly_twenty_percent(nightly, unusual):
    raw = profile()
    raw.series["sleep_hrv"] = stream("sleep_hrv", "ms", 50, 2, nightly)
    result = run(raw)
    assert ("HRV_UNUSUAL_HIGH" in {e.type for e in result.events}) is unusual
    assert ("HRV_ABOVE_BASELINE" in result.features.recovery.positive_signals) is not unusual
    assert (readiness_score(raw)["components"]["hrv"]["score"] is None) is unusual


def test_weekly_catch_up_cannot_increase_a_restricted_session(monkeypatch):
    # Friday with no workouts this week and a verified workout on each of the last four Saturdays.
    monkeypatch.setattr(f"{__name__}.DAY", date(2026, 8, 21))
    monkeypatch.setattr(f"{__name__}.NOW", NOW.replace(day=21))
    raw = profile(1)
    original = run(raw).decision.action_plan.primary_session
    raw.training_by_day = {
        ago(i): {"total_load": 200, "workout_count": 1, "total_duration": 120, "source": "zepp"}
        for i in (6, 13, 20, 27)
    }
    result = run(raw)
    weekly = result.features.training.weekly_load
    assert weekly.status == "CATCH_UP" and weekly.today_minutes > original.total_duration_minutes[1]
    assert "BODY_SIGNAL_WATCH" in result.decision.drivers and result.decision.action == "TRAIN_LIGHT"
    plan = result.decision.action_plan
    assert weekly.reason not in plan.primary_session.personalization_reasons
    assert plan.primary_session.total_duration_minutes == original.total_duration_minutes
    assert plan.optional_session is None
