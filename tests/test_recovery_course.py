"""Synthetic consecutive nights and reports with a fixed observation cutoff."""
from dataclasses import replace
from datetime import timedelta

import pytest

from tests.test_daily_recovery_evidence import DAY, NOW, feedback, profile, run, stream
from vitalis.intelligence.evening_briefing import EveningBriefingEngine
from vitalis.intelligence.morning_briefing import MorningBriefingEngine
from vitalis.intelligence.report_presentation import daily_display_sections
from vitalis.intelligence.report_rendering import render_report


def nights(*pairs):
    raw = profile()
    raw.series["sleep_rhr"] = stream("sleep_rhr", "bpm", 55, 2, *(r for r, t in pairs))
    raw.series["skin_temp_delta"] = stream("skin_temp_delta", "C", 0, .1, *(t for r, t in pairs))
    raw.series["sleep_hrv"] = stream("sleep_hrv", "ms", 55, 3, 55)
    return raw


BASE, MILD, HIGH = (55, 0), (63, .45), (69, .95)


def test_analysis_saves_daytime_windows_without_a_new_vote():
    from tests.test_daytime import DAY as sample_day, profile as daytime_profile
    raw = nights(BASE, BASE, BASE)
    raw.as_of = NOW + timedelta(hours=5)
    before = run(raw)
    shift = DAY - sample_day
    clock_shift = shift + timedelta(hours=8)
    raw.daytime_windows = [
        replace(p, day=p.day + shift, first_observed_at=p.first_observed_at + clock_shift,
                observed_at=p.observed_at + clock_shift, fetched_at=p.fetched_at + clock_shift)
        for p in daytime_profile().daytime_windows
    ]
    report = run(raw)
    assert report.decision == before.decision
    assert report.features.recovery.daytime["elevated_windows"] == ["09:00–12:00"]
    assert "心率中位数" in render_report(EveningBriefingEngine().build(report)).content
    raw.daytime_windows[0] = replace(raw.daytime_windows[0], value=74)
    assert run(raw).features.recovery.daytime["summary"] is None
    raw.series["sleep_hrv"][0] = replace(raw.series["sleep_hrv"][0], value=99)
    context = run(raw).features.recovery.daytime
    assert context["elevated_windows"] == []
    assert "74" in context["summary"] and "70" in context["summary"]
    assert "未达到" in context["summary"] and "活动" in context["summary"]


@pytest.mark.parametrize("previous", [52, 63])
def test_a_new_adverse_metric_prevents_claiming_overall_improvement(previous):
    raw = nights(MILD, HIGH, HIGH)
    raw.series["sleep_hrv"][1] = replace(raw.series["sleep_hrv"][1], value=previous)
    raw.series["sleep_hrv"][0] = replace(raw.series["sleep_hrv"][0], value=46)
    report = run(raw)
    change = report.features.recovery.overnight_change
    assert change["state"] == "MIXED"
    assert "HRV 比前一晚更低" in change["summary"]
    assert "新出现" not in change["summary"]
    for model in (report, MorningBriefingEngine().build(report)):
        for fmt in ("markdown", "html"):
            text = render_report(model, fmt).content
            assert "HRV 比前一晚更低" in text
            assert f"前一晚 {previous} 毫秒" in text
    evening = EveningBriefingEngine().build(report)
    for fmt in ("markdown", "html"):
        text = render_report(evening, fmt).content
        assert "HRV 比前一晚更低" not in text and f"前一晚 {previous} 毫秒" not in text

    for flag in ("facts_only", "retrospective"):
        saved = MorningBriefingEngine().build(report).model_dump(mode="json")
        saved["delivery_metadata"] = {flag: True}
        for fmt in ("markdown", "html"):
            text = render_report(saved, fmt).content
            assert "HRV 比前一晚更低" not in text and f"前一晚 {previous} 毫秒" not in text
            assert "今天安排" not in text and "主要安排" not in text


def test_missing_yesterday_cannot_hide_a_low_hrv_today():
    raw = nights(BASE, BASE, HIGH)
    raw.series["sleep_hrv"][0] = replace(raw.series["sleep_hrv"][0], value=32)
    raw.series["sleep_hrv"].pop(1)
    course = run(raw).features.recovery.overnight_change
    assert course["state"] == "INSUFFICIENT_DATA"
    assert "回到" not in course["summary"]


@pytest.mark.parametrize("history,state,phrase", [
    ((HIGH, BASE, BASE), "NEW_DEVIATION", "昨夜"),
    ((HIGH, HIGH, BASE), "PERSISTING", "仍"),
    ((HIGH, MILD, BASE), "WORSENING", "偏离加大"),
    ((MILD, HIGH, BASE), "IMPROVING", "仍偏离"),
    (((69, .45), (63, .95), BASE), "MIXED", "不一致"),
    ((BASE, HIGH, BASE), "RETURNING", "一晚"),
    ((BASE, BASE, HIGH), "BACK_IN_RANGE", "连续两晚"),
])
def test_recovery_course_only_describes_comparable_observations(history, state, phrase):
    report = run(nights(*history))
    course = report.features.recovery.overnight_change
    assert course["state"] == state
    assert phrase in course["summary"]
    assert course["date_basis"] == "sleep_day" and course["as_of"] == NOW.isoformat()
    assert {"resting_hr", "skin_temperature_delta"} <= set(course["evidence"])
    for item in course["evidence"].values():
        assert item["reference_days"] == 28 and item["coverage_ratio"] == 1
        assert item["reference_end"] < str(DAY - timedelta(days=2))
        assert len(item["values"]) == 3 and item["source"] == "zepp" and item["unit"]
    assert all(w not in course["summary"] for w in ("确诊", "痊愈", "恢复正常", "已康复"))


def test_missing_previous_night_or_changed_source_cannot_imply_recovery():
    for change in ({"fetched_at": NOW + timedelta(hours=1)}, {"source_scope": "unknown"},
                   {"device_id": "different"}, {"unit": "F"}):
        raw = nights(BASE, BASE, HIGH)
        p = raw.series["skin_temp_delta"]
        p[1] = replace(p[1], **change)
        course = run(raw).features.recovery.overnight_change
        assert course["state"] == "INSUFFICIENT_DATA"
        assert not course["summary"] or "不足" in course["summary"]


def test_no_resolution_from_an_isolated_hrv_spike_or_an_active_self_report():
    raw = nights(BASE, BASE, HIGH)
    raw.series["sleep_hrv"][0] = replace(raw.series["sleep_hrv"][0], value=98)
    assert run(raw).features.recovery.overnight_change["state"] != "BACK_IN_RANGE"
    raw = nights(BASE, BASE, HIGH)
    result = run(raw, feedback(behavior_tags=["illness"]))
    assert result.decision.action == "REST"
    assert "仍以" in result.features.recovery.overnight_change["summary"]
    for model in (result, MorningBriefingEngine().build(result), EveningBriefingEngine().build(result)):
        assert "恢复正常" not in render_report(model).content
    assert not run(nights(BASE, BASE, BASE)).features.recovery.overnight_change["summary"]


@pytest.mark.parametrize("history,state,when", [
    ((BASE, HIGH, BASE), "RETURNING", "昨夜"),
    ((BASE, BASE, HIGH), "BACK_IN_RANGE", "近两晚均"),
])
def test_morning_distinguishes_a_lifted_multi_signal_alert_from_a_low_hrv(history, state, when):
    raw = nights(*history)
    raw.series["sleep_hrv"][0] = replace(raw.series["sleep_hrv"][0], value=50)
    report = run(raw)
    course = report.features.recovery.overnight_change
    assert course["state"] == state and "回到个人范围" in course["summary"]
    assert report.features.hrv.deviation.direction == "below"
    saved = report.model_dump(mode="json")
    morning = MorningBriefingEngine().build(report)
    for template in ("html", "markdown"):
        text = render_report(morning, template).content
        assert f"{when}未再触发多项指标偏离提醒" in text
        assert "回到个人范围" not in text and "HRV 低于个人参照" in text
        assert course["summary"] in render_report(report, template).content
    assert report.model_dump(mode="json") == saved


def test_morning_lifted_alert_keeps_reported_discomfort():
    report = run(nights(BASE, BASE, HIGH), feedback(behavior_tags=["illness"]))
    morning = MorningBriefingEngine().build(report)
    assert "近两晚均未再触发多项指标偏离提醒，今天仍以你反馈的不适为准。" in render_report(morning).content


@pytest.mark.parametrize("template", ["html", "markdown"])
def test_morning_and_evening_show_their_own_part_of_the_daily_review(template):
    result = run(nights(MILD, HIGH, BASE))
    saved = result.model_dump(mode="json")
    recovery = saved["features"]["recovery"]
    summary = recovery["overnight_change"]["summary"]
    note = "下午心率偏高，日常活动也会影响心率。"
    recovery["daytime"] = {"status": "AVAILABLE", "summary": note}
    for report, nights_shown, days_shown in (
        (saved, 1, 1),
        (MorningBriefingEngine().build(saved), 1, 0),
        (EveningBriefingEngine().build(saved), 0, 1),
    ):
        body = render_report(report, template).content
        assert body.count(summary) == nights_shown and body.count(note) == days_shown
    for engine in (MorningBriefingEngine(), EveningBriefingEngine()):
        body = render_report(engine.build(saved, {"facts_only": True}), template).content
        assert summary not in body and note not in body
    facts_only = str(daily_display_sections(saved, facts_only=True))
    assert note not in facts_only and summary not in facts_only
