"""Daily summaries and the complete reader view share one saved decision."""
from copy import deepcopy
from datetime import date, datetime, time, timezone

import pytest

from tests.test_report_content import synthetic_daily_fixture
from vitalis.application.delivery_policy import prepare_delivery
from vitalis.intelligence.evening_briefing import EveningBriefingEngine
from vitalis.intelligence.morning_briefing import MorningBriefingEngine
from vitalis.intelligence.report_presentation import daily_profile_presentation
from vitalis.intelligence.public_reports import to_public_report_view
from vitalis.intelligence.report_rendering import render_report, visible_text
from vitalis.intelligence.report_summary import reader_briefing_summary


def _daily():
    raw = synthetic_daily_fixture()
    raw["features"]["recovery"].update(state="GOOD", readiness_score=93)
    raw["features"]["training"]["weekly_load"] = {
        "target_load": 315, "done_load": 0, "progress_ratio": 0,
        "today_minutes": 52, "today_target_load": 105, "remaining_load": 315,
        "sessions_left": 3, "days_left": 4, "status": "CATCH_UP", "status_label": "需要补齐",
    }
    plan = raw["decision"]["action_plan"]
    plan.update(optional_session=None, session_relationship="NONE")
    plan["primary_session"].update(title="恢复跑", total_duration_minutes=[28, 28])
    return raw


@pytest.mark.parametrize("state,direction", [("suppressed", "低于"), ("elevated", "高于")])
@pytest.mark.parametrize("template", ["html", "markdown"])
def test_morning_distinguishes_one_usual_night_from_a_week_outside_the_personal_range(state, direction, template):
    raw = _daily()
    factor = f"HRV 7 天均值{direction}你 60 天的常态范围"
    raw["features"]["recovery"].update(
        state="NORMAL", readiness_score=77, readiness_hrv_state=state,
        readiness_factors=[factor, "静息心率高于你平时"], wake_charge=80,
    )
    raw["features"]["hrv"].update(recent_7d_direction="near", recent_7d_median_ms=68)
    before = deepcopy(raw)
    report = MorningBriefingEngine().build(raw)
    combined = f"昨夜 HRV 接近平时，但近 7 天均值{direction}过去 60 天的常态范围"
    text = visible_text(render_report(report, template).content, template)
    assert text.index(combined) < text.index("关键记录")
    assert text.count("7 天均值") == 1 and "恢复状态平稳" not in text
    assert "准备度" in text and "77 分" in text and "Zepp 晨起 Charge 80" in text
    assert "71 毫秒" in text and "静息心率高于你平时" in text
    for view in (to_public_report_view(raw, "morning"), to_public_report_view(report)):
        assert combined in view.model_dump_json() and factor not in view.model_dump_json()
    assert raw == before
    assert "7 天均值" not in render_report(EveningBriefingEngine().build(raw), template).content
    for flag in ("facts_only", "retrospective"):
        restricted = {**report.model_dump(mode="json"), "delivery_metadata": {flag: True}}
        assert "7 天均值" not in render_report(restricted, template).content


def test_morning_does_not_infer_a_weekly_range_from_a_week_over_week_median_or_unqualified_hrv():
    raw = _daily()
    raw["features"]["hrv"].update(recent_7d_direction="below", recent_7d_median_ms=48)
    assert "7 天均值" not in "".join(reader_briefing_summary(raw))
    raw["features"]["recovery"].update(readiness_hrv_state="suppressed")
    raw["features"]["hrv"]["corroboration_status"] = "conflicting"
    text = "".join(reader_briefing_summary(raw))
    assert "无法判断 HRV" in text and "昨夜 HRV 接近平时" not in text
    raw["features"]["hrv"].update(corroboration_status="consistent", fusion_direction="below")
    text = "".join(reader_briefing_summary(raw))
    assert "HRV 低于个人参照" in text and "昨夜 HRV 接近平时" not in text


def test_morning_keeps_an_explicit_weekly_deviation_even_before_the_readiness_streak():
    raw = _daily()
    raw["features"]["recovery"].update(
        state="NORMAL", readiness_hrv_state="normal",
        readiness_factors=["HRV 7 天均值低于你 60 天的常态范围"],
    )
    report = MorningBriefingEngine().build(raw)
    assert "昨夜 HRV 接近平时，但近 7 天均值低于过去 60 天的常态范围" in report.alerts[0]
    assert "恢复状态平稳" not in report.alerts[0]
    assert render_report(report).content.count("7 天均值") == 1


@pytest.mark.parametrize("template", ["markdown", "html"])
@pytest.mark.parametrize("code,summary", [
    ("BODY_SIGNAL_WARNING", "连续两晚呼吸频率和皮温偏高。"),
    ("BODY_SIGNAL_WATCH", "昨晚静息心率偏高、HRV 偏低。"),
])
def test_current_body_signal_precedes_score_and_explains_the_single_saved_dose(template, code, summary):
    raw = _daily()
    raw["decision"]["drivers"] = [code]
    raw["events"] = [{"type": code, "end_date": raw["date"], "lifecycle": "PERSISTING",
                      "duration_days": 9, "summary": summary}]
    before = deepcopy(raw)
    report = MorningBriefingEngine().build(raw)
    body = render_report(report, template).content
    assert body.count(summary.rstrip("。")) == 1
    assert body.index(summary.rstrip("。")) < body.index("准备度")
    assert "今天只安排轻量训练" in report.alerts[0]
    assert "28 分钟" in body and "52 分钟" not in body
    assert "今天的份额" not in body and "需要补齐" not in body
    assert "连续 9" not in body and "恢复较好" not in body
    assert "训练以今天的限制为准" in body
    assert raw == before


@pytest.mark.parametrize("kind", ["morning", "evening"])
def test_current_subjective_warning_wins_over_score_and_stale_warning(kind):
    raw = _daily()
    raw["decision"].update(drivers=["SELF_REPORTED_ILLNESS"], action="REST", action_label="休息")
    raw["decision"]["action_plan"]["primary_session"].update(session_type="REST", title="休息")
    raw["events"] = [
        {"type": "BODY_SIGNAL_WARNING", "end_date": "2026-09-04", "summary": "过期的预警。"},
        {"type": "BODY_SIGNAL_WATCH", "end_date": raw["date"], "lifecycle": "RESOLVED", "summary": "已解除。"},
    ]
    lines = reader_briefing_summary(raw, kind=kind)
    assert "生病" in lines[0] and "休息" in lines[0]
    assert len(lines) <= 3
    assert all(word not in "".join(lines) for word in ("过期", "已解除", "恢复较好"))


def test_fatigue_and_the_saved_score_are_distinct_even_with_a_load_reminder():
    raw = _daily()
    raw["decision"]["drivers"] = ["SELF_REPORTED_FATIGUE"]
    raw["features"]["training"]["load_state"] = "ELEVATED"
    raw["report_context"]["daily_feedback"] = {"feeling_score": 2, "physical_fatigue": 4}
    lines = reader_briefing_summary(raw)
    assert "自评" in lines[0] and "轻量" in lines[0]
    assert "恢复较好" not in "".join(lines)


def test_evening_shows_today_load_and_actual_feeling_without_overnight_background_or_rescoring():
    raw = _daily()
    raw["report_context"]["daily_feedback"] = {"feeling_score": 4, "physical_fatigue": 2}
    report = EveningBriefingEngine().build(raw)
    text = "".join(report.alerts)
    assert "今日已记录训练负荷 62" in text
    assert "自评" in text and "感觉 4/5" in text and "身体疲劳 2/5" in text
    assert all(item not in text for item in ("昨夜", "HRV", "静息心率", "睡眠时长", "准备度", "恢复较好"))
    raw["report_context"]["daily_feedback"] = {"feeling_score": None, "physical_fatigue": None}
    raw["features"]["training"]["today_load"] = None
    assert reader_briefing_summary(raw, kind="evening") == []


@pytest.mark.parametrize("session_type,label", [("REST", "休息"), ("RECOVERY", "恢复性活动")])
def test_final_rest_or_recovery_plan_overrides_training_headline_and_weekly_suggestion(session_type, label):
    raw = _daily()
    raw["decision"].update(action="TRAIN_NORMAL", action_label="正常训练")
    raw["decision"]["action_plan"]["primary_session"].update(session_type=session_type, title=label)
    report = MorningBriefingEngine().build(raw)
    assert report.action_label == label and label in report.headline
    body = render_report(report, "html").content
    for unwanted in ("正常训练", "今天的份额", "需要补齐", "计划分", "52 分钟"):
        assert unwanted not in body


def test_facts_only_does_not_publish_the_composite_or_charge_comparison():
    raw = _daily()
    raw["features"]["recovery"].update(wake_charge=80, wake_charge_reference=60, wake_charge_low=50, wake_charge_high=70)
    report = MorningBriefingEngine().build(raw, {"facts_only": True, "coverage_reason": "prior_7d_unverified"})
    assert all(item.key not in {"readiness", "wake_charge"} for item in report.metrics)
    assert "准备度" not in render_report(report).content


def test_unconfirmed_sleep_defers_interpretation_but_keeps_the_evening_review():
    raw = _daily()
    day = date.fromisoformat(raw["date"])
    raw["features"]["sleep"].update(status="AVAILABLE", wake_time="07:30", finished=False)
    raw["features"]["hrv"].update(status="AVAILABLE", value_ms=83)
    raw["report_context"]["training_history"] = {"prior_7d_verified": True}
    raw["decision"]["drivers"] = ["SLEEP_SHORT_STREAK"]
    raw["events"] = [{"type": "HRV_UNUSUAL_HIGH", "end_date": raw["date"],
                      "summary": "昨夜 HRV 明显高于平时，单凭这次升高无法判断恢复好坏。"}]

    def scheduled(period, hour):
        return prepare_delivery(
            raw, period=period, target_date=day, today=day, timezone="UTC",
            as_of=datetime.combine(day, time(hour, 10), timezone.utc), scheduled_delivery=True,
        )

    assert scheduled("morning", 10)["status"] == "deferred"
    assert scheduled("morning", 13)["reason"] == "sleep_incomplete"
    evening = scheduled("evening", 23)
    assert not evening["facts_only"]
    report = EveningBriefingEngine().build(evening["payload"])
    assert "连续三晚" in report.alerts[0] and "今晚先不加练" in report.alerts[0]
    assert "HRV" not in "".join(report.alerts)
    assert "今日已记录训练负荷 62" in "".join(report.alerts)


@pytest.mark.parametrize("confidence,missing,expected", [
    ("LOW", ["hrv", "sleep"], ["依据有限", "HRV", "睡眠"]),
    ("MODERATE", ["load"], ["训练负荷"]),
    ("HIGH", [], ["依据较完整"]),
])
def test_morning_card_discloses_coverage_not_a_pass_mark(confidence, missing, expected):
    raw = _daily()
    raw["features"]["recovery"].update(
        readiness_confidence=confidence, readiness_missing_components=missing,
    )
    report = MorningBriefingEngine().build(raw)
    detail = report.metrics[0].detail
    assert all(word in detail for word in expected)
    assert "及格" not in detail
    if confidence == "LOW":
        assert "恢复较好" not in "".join(report.alerts)


def test_final_recovery_drops_an_obsolete_optional_workout():
    raw = synthetic_daily_fixture()
    raw["decision"]["action_plan"]["primary_session"].update(session_type="RECOVERY", title="恢复性活动")
    body = render_report(MorningBriefingEngine().build(raw)).content
    assert "恢复性活动" in body
    assert "拉类力量训练" not in body and "可选安排" not in body


def test_standard_plan_keeps_the_saved_load_share_without_an_extra_duration():
    raw = _daily()
    raw["decision"].update(action="TRAIN_NORMAL", action_label="正常训练")
    raw["features"]["training"]["weekly_load"].update(status="ON_TRACK", status_label="进度正常")
    body = render_report(MorningBriefingEngine().build(raw)).content
    assert "今天的份额约 105" in body
    assert "28 分钟" in body and "52 分钟" not in body


@pytest.mark.parametrize("kind", ["morning", "evening"])
def test_saved_short_sleep_streak_is_visible_without_inferring_a_diagnosis(kind):
    raw = _daily()
    raw["decision"]["drivers"] = ["SLEEP_SHORT_STREAK"]
    raw["features"]["recovery"]["negative_signals"] = ["SLEEP_SHORT_DURATION"]
    raw["features"]["sleep"]["duration_minutes"] = 390
    lines = reader_briefing_summary(raw, kind=kind)
    assert "连续三晚睡眠不足 7 小时" in lines[0]
    assert ("今天先不加量" if kind == "morning" else "今晚先不加练") in lines[0]
    assert "睡眠时长不足" not in "".join(lines)
    assert "生病" not in "".join(lines) and "恢复较好" not in "".join(lines)
    raw["decision"]["drivers"].append("SELF_REPORTED_ILLNESS")
    raw["decision"]["action"] = "REST"
    lines = reader_briefing_summary(raw, kind=kind)
    assert "生病" in lines[0] and "休息" in lines[0] and "连续三晚" in lines[0]
    assert len(lines) <= 3


def test_only_current_body_warning_shows_in_daily_alerts():
    raw = _daily()
    raw["events"] = [
        {"type": "BODY_SIGNAL_WARNING", "end_date": "2026-09-04", "summary": "旧记录。"},
        {"type": "BODY_SIGNAL_WATCH", "end_date": raw["date"], "summary": "昨夜静息心率和皮温偏高。"},
    ]
    assert daily_profile_presentation(raw)["alerts"] == ["昨夜静息心率和皮温偏高。"]


@pytest.mark.parametrize("location", ["top_level", "context"])
def test_facts_only_mode_also_applies_when_set_on_saved_payload(location):
    raw = _daily()
    if location == "top_level":
        raw["facts_only"] = True
    else:
        raw["report_context"]["delivery_metadata"] = {"facts_only": True}
    report = MorningBriefingEngine().build(raw)
    assert report.action_plan is None
    assert "准备度" not in render_report(report).content


def test_morning_unusual_hrv_is_neutral_and_secondary_to_a_direct_warning():
    raw = _daily()
    note = "昨夜 HRV 明显高于平时，暂不解读为恢复改善。"
    raw["events"] = [{"type": "HRV_UNUSUAL_HIGH", "summary": note, "end_date": raw["date"]}]
    lines = reader_briefing_summary(raw)
    assert note in lines[0] and "恢复较好" not in "".join(lines)
    assert "降低" not in "".join(lines) and "休息" not in "".join(lines)
    raw["decision"]["drivers"] = ["SLEEP_SHORT_STREAK"]
    lines = reader_briefing_summary(raw)
    assert note.rstrip("。") in lines[0] and "连续三晚" in lines[0]
    warning = "连续两晚呼吸频率和皮温偏高。"
    raw["events"].append({"type": "BODY_SIGNAL_WARNING", "summary": warning, "end_date": raw["date"]})
    lines = reader_briefing_summary(raw)
    assert warning.rstrip("。") in lines[0] and note not in "".join(lines)
    raw["events"].pop()
    raw["decision"]["drivers"] = ["SELF_REPORTED_FATIGUE"]
    lines = reader_briefing_summary(raw)
    assert "自评" in lines[0] and note not in "".join(lines)


def test_evening_keeps_current_limits_without_repeating_overnight_warnings():
    raw = _daily()
    raw["events"] = [{"type": "HRV_UNUSUAL_HIGH", "end_date": raw["date"], "summary": "昨夜 HRV 明显升高。"}]
    lines = reader_briefing_summary(raw, kind="evening")
    assert lines == ["今日已记录训练负荷 62。"]
    raw["events"].append({"type": "BODY_SIGNAL_WARNING", "end_date": raw["date"],
                          "summary": "连续两晚呼吸频率和皮温偏高。"})
    for drivers, expected in (([], "不加练"), (["SLEEP_SHORT_STREAK"], "连续三晚"),
                              (["SELF_REPORTED_FATIGUE"], "自评")):
        raw["decision"]["drivers"] = ["BODY_SIGNAL_WARNING", *drivers]
        lines = reader_briefing_summary(raw, kind="evening")
        assert expected in lines[0] and "不加练" in lines[0]
        assert "今日已记录训练负荷 62" in "".join(lines)
        assert all(word not in "".join(lines) for word in ("HRV", "呼吸频率", "皮温", "恢复较好"))


def test_low_evidence_explains_abstention_even_when_vendor_charge_is_present():
    raw = _daily()
    raw["features"]["recovery"].update(
        readiness_score=None, readiness_confidence="NONE", state="INSUFFICIENT_DATA",
        wake_charge=90, readiness_missing_components=["hrv", "rhr"],
    )
    raw["decision"].update(action="INSUFFICIENT_DATA", action_label="数据不足")
    raw["decision"]["action_plan"].update(primary_session=None)
    report = MorningBriefingEngine().build(raw)
    assert "准备度暂不评分" in "".join(report.alerts)
    assert report.metrics[0].key == "wake_charge" and "Zepp" in report.metrics[0].label
    assert report.suggestions == []


def test_over_target_explains_recovery_without_a_second_load_reminder():
    raw = _daily()
    raw["decision"].update(action="RECOVERY", drivers=["WEEKLY_LOAD_LIMIT"])
    raw["decision"]["action_plan"]["primary_session"].update(session_type="RECOVERY")
    raw["features"]["training"]["load_state"] = "ELEVATED"
    text = "".join(reader_briefing_summary(raw))
    assert "本周负荷已超过目标" in text and "只安排恢复活动" in text
    assert "最近练得比较多" not in text


def test_unusual_high_hrv_keeps_the_arrow_and_loses_the_favorable_color():
    raw = _daily()
    raw["features"]["hrv"]["deviation"].update(direction="above", percent=35.2)
    event = {"type": "HRV_UNUSUAL_HIGH", "end_date": raw["date"], "summary": "昨夜 HRV 明显偏高。"}
    raw["events"] = [event]
    report = MorningBriefingEngine().build(raw)
    body = render_report(report, "html").content
    assert "较好" not in report.metrics[0].detail
    assert 'color:#4a5964;font-weight:600">↑ 35.2%' in body
    event["end_date"] = "2026-09-04"
    updated = MorningBriefingEngine().build(raw)
    assert 'color:#127a3e;font-weight:600">↑ 35.2%' in render_report(updated, "html").content


def test_several_limits_combine_into_one_final_action():
    raw = _daily()
    raw["decision"].update(action="REST", action_label="休息",
                           drivers=["SELF_REPORTED_FATIGUE", "SLEEP_SHORT_STREAK", "BODY_SIGNAL_WARNING"])
    raw["decision"]["action_plan"]["primary_session"].update(session_type="REST", title="休息")
    raw["events"] = [{"type": "BODY_SIGNAL_WARNING", "summary": "连续两晚呼吸频率和皮温偏高。", "end_date": raw["date"]}]
    first = reader_briefing_summary(raw)[0]
    assert "自评" in first and "连续三晚" in first and "连续两晚" in first
    assert first.endswith("安排休息，先别加练。") and first.count("休息") == 1
    assert "不加量" not in first and "轻量" not in first
