from datetime import date, datetime, time, timedelta
import re
from unittest.mock import patch

from vitalis.adapters.zepp.client import SPORTS
from vitalis.adapters.zepp.fetcher import FetchWindow
from vitalis.intelligence.evening_briefing import EveningBriefingEngine
from vitalis.intelligence.monthly_briefing import MonthlyBriefingEngine
from vitalis.intelligence.morning_briefing import MorningBriefingEngine
from vitalis.bootstrap import get_intelligence_command
from vitalis.intelligence.weekly_briefing import WeeklyBriefingEngine
from vitalis.domain import ActivityRecord, DailyMetric, MetricSample, NormalizedDaily, SleepRecord, Workout
from vitalis.adapters import daily_push
from vitalis.intelligence.report_rendering import render_report
from vitalis.adapters.zepp.sync_coordinator import PLAN_VERSION, stable_chunk_key
from vitalis.adapters.persistence import HealthRepository, session_scope
from vitalis.adapters.persistence.database import get_engine
from vitalis.time import local_day_utc_bounds, local_timezone


TARGET = date(2026, 8, 28)


def synthetic_pipeline_example(*, morning=False, explicit_strength=True, history_complete=True):
    """Generate examples from synthetic storage, not handwritten conclusions."""
    engine = get_engine()
    if engine.dialect.name != "sqlite" or engine.url.database not in (None, "", ":memory:"):
        raise RuntimeError("Synthetic report examples require an in-memory database")
    user = f"synthetic-report-pipeline-{morning}-{explicit_strength}-{history_complete}"
    day_start, day_end = local_day_utc_bounds(TARGET)
    analysis_time = day_start + timedelta(hours=9, minutes=30) if morning else day_end + timedelta(minutes=10)
    with session_scope() as db:
        repo = HealthRepository(db)
        repo.delete_for_user(user)
        repo.upsert_user(user)
        for offset in range(56):
            day = TARGET - timedelta(days=offset)
            include_activity = not morning or offset != 0
            repo.save_daily(NormalizedDaily(
                user_id=user, date=day,
                sleep=SleepRecord(user_id=user, date=day, source_scope="user_fused", sleep_duration=450,
                                  bedtime=time(23), wake_time=time(7), awake=30),
                activity=ActivityRecord(
                    user_id=user, date=day, source_scope="device", device_id="synthetic-watch", steps=5000, calories=400,
                    distance_km=3.5, active_minutes=0, resting_hr=57,
                    observed_fields=["steps", "calories", "distance_km", "resting_hr"],
                ) if include_activity else None,
            ))
            # Provide a measurable personal range without adding a workout today.
            variation = 0 if offset == 0 else (-1) ** offset
            values = [("sleep_hrv", 64 + 3 * variation, "ms"), ("sleep_rhr", 57 + 2 * variation, "bpm")]
            if include_activity:
                values += [("steps", 8200, "steps"), ("calories", 700, "kcal"),
                           ("active_minutes", 48, "min"), ("distance", 6200, "m")]
            repo.save_daily_metrics([
                DailyMetric(user_id=user, date=day, metric=metric, value=value,
                            unit=unit, source_scope="user_fused",
                            source_field="activeMinutes" if metric == "active_minutes" else None)
                for metric, value, unit in values
            ])
        affected = set()
        for offset, kind, family, label, calories, distance in (
            (0, "strength", "strength", "力量训练", 330, None),
            (2, "running", "aerobic", "户外跑", 380, 7.1),
        ):
            if morning and offset == 0:
                continue
            day = TARGET - timedelta(days=offset)
            start, _ = local_day_utc_bounds(day)
            affected |= repo.save_workout(Workout(
                user_id=user, workout_id=f"synthetic-{kind}", type=kind,
                training_family=family, sport_mode_label=label,
                started_at=start + timedelta(hours=18), duration=45, load=50,
                calories=calories, distance_km=distance, vendor_source=kind,
                heart_rate_avg=110 if family == "strength" else 145,
                vendor_reported_sets=(4 if explicit_strength else 24) if family == "strength" else None,
                observed_fields=["calories"] + (["distance_km"] if distance is not None else []),
            ))
        if morning and not history_complete:
            yesterday = TARGET - timedelta(days=1)
            start, _ = local_day_utc_bounds(yesterday)
            affected |= repo.save_workout(Workout(
                user_id=user, workout_id="synthetic-yesterday", type="strength",
                training_family="strength", sport_mode_label="力量训练",
                started_at=start + timedelta(hours=18), duration=38, load=40,
                calories=190, vendor_source="strength", observed_fields=["calories"],
            ))
        repo.rebuild_training_days(user, affected)
        if not morning:
            repo.save_workout_detail(user, "synthetic-strength", {
                "schema_version": "4.0",
                "strength_sets": [
                    {"exercise_name": "卧推", "exercise_id": "bench_press", "repetitions": 8, "weight_kg": 40}
                    for _ in range(4)
                ] if explicit_strength else [],
            }, fetched_at=analysis_time - timedelta(minutes=5))
            repo.save_daily_metrics([
                DailyMetric(user_id=user, date=TARGET, metric=metric, value=value,
                            unit=unit, source_scope="user_fused")
                for metric, value, unit in (
                    ("stress", 32, "score"), ("stress_relaxed_pct", 60, "%"),
                    ("stress_normal_pct", 30, "%"), ("stress_medium_pct", 8, "%"),
                    ("stress_high_pct", 2, "%"),
                )
            ])
            repo.save_metric_samples([
                MetricSample(user_id=user, metric=metric, timestamp=day_start + timedelta(minutes=minute),
                             value=value, unit=unit, source_scope="user_fused")
                for minute in range(8 * 60, 22 * 60, 15)
                for metric, value, unit in (
                    ("heart_rate", 110 if 18 * 60 <= minute < 19 * 60 else 72 + (minute // 60) % 7, "bpm"),
                    ("stress", 32 + (minute // 60) % 5, "score"),
                )
            ])
        window = FetchWindow.local_dates(TARGET - timedelta(days=55), TARGET)
        specs = [{
            "stable_key": stable_chunk_key("workouts", sport, window.start, window.end, None),
            "stream": "workouts", "partition": sport, "ordinal": index,
            "window_start": window.start, "window_end": window.end, "allow_unavailable": True,
        } for index, sport in enumerate(SPORTS)]
        # The report sync also reads the target day's sleep, an hour or more after the wake.
        specs.append({
            "stable_key": stable_chunk_key("sleep", "sleep", day_start, day_end, None),
            "stream": "sleep", "health_stream": "sleep", "partition": "sleep", "ordinal": len(SPORTS),
            "window_start": day_start, "window_end": day_end, "allow_unavailable": True,
        })
        attempt = repo.create_or_reuse_sync_attempt(
            user, plan_version=PLAN_VERSION, window_start=window.start,
            window_end=window.end, manifest=specs, timezone_name=str(local_timezone()),
        )
        finished = (analysis_time - timedelta(minutes=1)).replace(tzinfo=None)
        attempt.created_at = finished - timedelta(minutes=1)
        attempt.status = "succeeded" if history_complete else "partial"
        attempt.finished_at = finished
        for chunk in repo.sync_chunks(attempt.id):
            unavailable = not history_complete and chunk.partition == SPORTS[-1]
            chunk.status = "unavailable" if unavailable else "succeeded"
            chunk.fetch_status = "unavailable" if unavailable else "success"
            chunk.parse_status = "not_run" if unavailable else "success" if chunk.partition in {"run", "strength", "sleep"} else "empty"
            chunk.write_status = "success" if chunk.parse_status == "success" else "not_run"
            chunk.finished_at = finished
            if chunk.stream == "sleep":
                chunk.started_at = finished - timedelta(seconds=1)
                chunk.records_written = 1
                chunk.stages = {
                    "sleep_dates": [TARGET.isoformat()],
                    "heart_rate_seen_until": {TARGET.isoformat(): (day_start + timedelta(hours=9)).isoformat()},
                }

    class ExampleClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(analysis_time.timestamp(), tz=tz)

    with patch("vitalis.bootstrap.datetime", ExampleClock), patch("vitalis.intelligence.contracts.datetime", ExampleClock):
        return get_intelligence_command().analyze(user, TARGET)


def test_daily_renderer_accepts_the_real_daily_profile_and_coverage_list():
    analyzed = synthetic_pipeline_example()
    assert isinstance(analyzed.daily.data_quality.coverage, list)
    rendered = render_report(analyzed.daily, target="markdown")
    assert rendered.title.startswith("Vitalis 日报 ·")
    assert "关键记录" in rendered.content and "数据质量：" in rendered.content
    # Audit listings (every saved fact, sample counts, versions) stay in the API payload.
    assert "已保存事实" not in rendered.content and "版本与修正记录" not in rendered.content


def test_stored_observations_reach_analysis_and_all_four_reports():
    analyzed = synthetic_pipeline_example()
    activity = analyzed.daily.features.activity
    assert activity.steps.value == 8200
    assert activity.distance_km.value == 6.2
    assert activity.active_minutes.value == 48
    daily_energy = [item for item in activity.energy if item.role != "workout"]
    assert len(daily_energy) == 1 and daily_energy[0].value == 700
    assert daily_energy[0].role == "unspecified"
    workouts = analyzed.daily.features.training.recent_workouts
    assert sorted(item.calories_kcal for item in workouts) == [330, 380]
    # Calendar reports end before the target's local week/month. The two
    # target-day workouts remain available to the daily/evening projection,
    # while the completed period facts correctly exclude them.
    assert analyzed.weekly.facts.training.workout_calories_kcal is None
    assert analyzed.weekly.period_start == date(2026, 8, 17)
    assert analyzed.weekly.period_end == date(2026, 8, 23)
    assert analyzed.monthly.facts.training.unknown_days == 3
    assert analyzed.monthly.facts.training.rest_days == 28
    assert analyzed.monthly.period_start == date(2026, 7, 1)
    assert analyzed.monthly.period_end == date(2026, 7, 31)
    assert activity.stress_summary
    morning = MorningBriefingEngine().build(analyzed.daily)
    evening = EveningBriefingEngine().build(analyzed.daily)
    weekly = WeeklyBriefingEngine().build(analyzed.weekly)
    monthly = MonthlyBriefingEngine().build(analyzed.monthly)
    for report in (morning, evening, weekly, monthly):
        assert report.sections and "feedback_prompt" not in report.model_dump()
        text = report.model_dump_json()
        assert "训练后告诉我" not in text and "Zepp 厂商汇总" not in text
    text = evening.model_dump_json()
    assert "步数 8,200" in text and "活动距离 6.2" in text
    assert "700" in text and "卧推" in text and "活动时长" in text
    assert all(f"第 {order} 组：卧推；8 次；40 千克" in text for order in range(1, 5))
    assert "放松区间" in text
    assert weekly.period_end == date(2026, 8, 23)
    assert monthly.period_end == date(2026, 7, 31)


def test_morning_pipeline_does_not_require_a_workout_today():
    analyzed = synthetic_pipeline_example(morning=True)
    assert analyzed.daily.features.training.today_workouts is None
    assert analyzed.daily.features.recovery.readiness_score is not None
    assert analyzed.daily.report_context["target_day_complete"] is False
    report = MorningBriefingEngine().build(analyzed.daily)
    assert report.action_plan.primary_session is not None
    assert next(section for section in report.sections if section.key == "today_plan").facts
    assert "feedback_prompt" not in report.model_dump()


def test_unverified_history_keeps_observed_yesterday_facts_in_real_morning_html(monkeypatch, tmp_path):
    analyzed = synthetic_pipeline_example(morning=True, history_complete=False)
    daily = analyzed.daily
    assert daily.report_context["training_history"]["prior_7d_verified"] is False
    assert daily.report_context["previous_day_activity"]["date"] == (TARGET - timedelta(days=1)).isoformat()
    received = []

    class CapturePush:
        def __init__(self, pushplus_token):
            assert pushplus_token == "synthetic-token"

        def push_daily_profile(self, user_id, payload, period):
            assert user_id == daily.user_id and period == "morning"
            briefing = MorningBriefingEngine().build_payload(payload, payload.get("delivery_metadata"))
            rendered = render_report(briefing, target="html")
            received.append((rendered.title, rendered.content, briefing))
            return {"_pushplus_handler": "ok"}

    monkeypatch.setattr(daily_push, "local_today", lambda: TARGET)
    monkeypatch.setattr(daily_push, "PushService", CapturePush)
    result = daily_push.deliver_daily_report(
        daily.user_id, "synthetic-token", daily.model_dump(mode="json"),
        period="morning", target_date=TARGET, state_dir=tmp_path, test_delivery=True,
    )

    assert result["status"] == "test_accepted" and result["mode"] == "facts_only"
    title, html, briefing = received[0]
    visible = re.sub(r"<[^>]+>", "", html)
    assert title.startswith("Vitalis 晨报")
    assert "昨天的活动" in visible and "步数 8,200 步" in visible
    assert "设备估算热量（统计范围待确认） 700 千卡" in visible
    assert "力量训练" in visible and "38 分钟" in visible
    assert "本次训练估算热量 190 千卡" in visible
    assert "今天的安排" not in visible and "action_plan" not in repr(briefing)
    assert briefing["summary"] == ["部分运动记录来源还未查全；已记录的训练照常展示，今天暂不生成训练安排。"]
    assert not list(tmp_path.glob("*.sent"))
