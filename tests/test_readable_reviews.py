"""Reading order and comparisons in daily and evening reviews, with synthetic observations."""
from copy import deepcopy

import pytest
from markdown import markdown

from tests.test_recovery_display import _daily
from vitalis.intelligence.evening_briefing import EveningBriefingEngine
from vitalis.intelligence.morning_briefing import MorningBriefingEngine
from vitalis.intelligence.public_reports import to_public_report_view
from vitalis.intelligence.report_rendering import markdown_html_length, provider_text_length, render_report, visible_text


def review(*, elevated):
    raw = _daily()
    raw["report_context"]["target_day_complete"] = not elevated
    raw["decision"].update(action="RECOVERY", drivers=["BODY_SIGNAL_WARNING"])
    raw["events"] = [
        {"type": "BODY_SIGNAL_WARNING", "end_date": raw["date"],
         "summary": "连续两晚静息心率偏高、皮温偏高。",
         "evidence": [{"fact": "resting_hr"}, {"fact": "skin_temperature_delta"}]},
        {"type": "RHR_ELEVATED", "summary": "重复的静息心率提醒。"},
        {"type": "RECOVERY_SUPPRESSED", "summary": "多个恢复信号同时偏离个人基线。"},
    ]
    features = raw["features"]
    features["hrv"].update(status="AVAILABLE", preferred_metric="sleep_hrv", rhr_metric="sleep_rhr",
                           value_ms=49, rhr_bpm=66, rhr_deviation={"direction": "above"})
    features["sleep"].update(duration_minutes=399, duration_deviation={
        "direction": "near", "baseline_reference": 405, "percent": -1.5,
    })
    course = {
        "state": "IMPROVING", "summary": "与前一晚相比，皮温偏差更接近平时，部分指标仍偏离。",
        "evidence": {
            name: {"unit": unit, "metric": metric, "status": "AVAILABLE", "values": values,
                   "source": "zepp", "source_scope": "user_summary",
                   "baseline": ref, "reference_days": 24}
            for name, metric, unit, values, ref in [
                ("resting_hr", "sleep_rhr", "bpm", [57, 68, 66], 57),
                ("hrv", "sleep_hrv", "ms", [50, 48, 49], 50),
                ("skin_temperature_delta", "skin_temp_delta", "C", [0, .83, .38], 0),
            ]
        },
    }
    windows = []
    for start, end in [(9, 12), (12, 14), (14, 18)]:
        peak = elevated and start == 12
        metrics = {}
        for metric, unit, value, reference in [("heart_rate", "bpm", 96, 72), ("stress", "score", 64, 38)]:
            metrics[metric] = (
                {"status": "INSUFFICIENT_DATA", "reason": "insufficient_current_samples"}
                if elevated and start == 14 else
                {"status": "AVAILABLE", "unit": unit, "value": value if peak else reference,
                 "reference": reference, "reference_days": 22, "direction": "above" if peak else "near"}
            )
        windows.append({"window_label": f"{start:02}:00–{end:02}:00", "metrics": metrics,
                        "elevated": list(metrics) if peak else []})
    features["recovery"].update(
        negative_signals=["SLEEP_SHORT_DURATION"], overnight_change=course,
        daytime={"summary": "冗长的分时段文字。", "status": "AVAILABLE", "windows": windows, "window_days": 28},
    )
    return raw


@pytest.mark.parametrize("template", ["html", "markdown"])
def test_review_leads_with_change_and_comparable_numbers_before_workouts(template):
    raw = review(elevated=True)
    before = deepcopy(raw)
    text = visible_text(render_report(raw, template).content, template)
    assert text.index("连续两晚") < text.index("身体状态变化") < text.index("关键记录")
    assert text.index("皮温偏差更接近平时") < text.index("+0.38 ℃") < text.index("关键记录")
    assert "前一晚 +0.83 ℃" in text and "平时 57" in text
    assert text.index("12:00–14:00") < text.index("关键记录")
    assert "96 次/分" in text and "平时 72" in text and "64 分" in text and "平时 38" in text
    assert "22 天" in text and "活动" in text
    assert "14:00–18:00" not in text and "记录不足" not in text
    for repeated in ("冗长的分时段文字", "多个恢复信号", "重复的静息心率", "静息心率高于个人参照",
                     "分析仍提示", "正常：在你近期", "快照", "请记录", "今日自评"):
        assert repeated not in text
    assert "接近平时" in text and "不足 7 小时" in text
    assert text.count("6 小时 39 分钟") == 1 and text.count("入睡 23:40") == 1
    assert text.index("数据质量") > text.index("关键记录")
    assert raw == before


@pytest.mark.parametrize("template", ["html", "markdown"])
def test_briefings_separate_last_night_from_today_without_losing_tonight_limits(template):
    raw = review(elevated=True)
    raw["features"]["overnight_vitals"]["skin_temperature_delta_c"] = .38
    raw["report_context"]["signals"] = {"skin_temp_delta": [{
        "metric": "skin_temp_delta", "value": .38, "unit": "C", "calendar_semantics": "sleep_day",
        "status": "AVAILABLE", "source": "zepp", "source_scope": "user_summary",
    }]}
    before = deepcopy(raw)
    morning = MorningBriefingEngine().build(raw)
    evening = EveningBriefingEngine().build(raw)
    am, pm = (visible_text(render_report(p, template).content, template) for p in (morning, evening))
    assert am.count("+0.38 ℃") == 1 and "前一晚 +0.83 ℃" in am and "设备基线" in am
    assert "更接近平时" in am and "12:00–14:00" not in am and "静息心率高于个人参照" not in am
    assert "今天只安排恢复活动" in am and "今晚重点" not in am
    assert pm.index("12:00–14:00") < pm.index("关键记录")
    assert "96 次/分" in pm and "平时 72" in pm and "64 分" in pm and "平时 38" in pm
    assert pm.index("不加练") < pm.index("未同步或之后的训练尚未计入")
    assert "今晚重点" in pm and "今晚与明天" not in pm
    for text in (pm, to_public_report_view(raw, "evening").model_dump_json(),
                 to_public_report_view(evening).model_dump_json()):
        assert not any(t in text for t in ("皮温", "皮肤温度", "skin_temp", "昨夜恢复背景", "睡眠时长",
                                          "入睡 23:40", "HRV", "静息心率", "不足 7 小时"))
    assert raw == before


@pytest.mark.parametrize("value,shown", [(0, "+0.00 ℃"), (-.27, "-0.27 ℃"), (None, None)])
def test_morning_skin_temperature_without_an_alert_shows_only_observed_deviation(value, shown):
    raw = _daily()
    raw["features"]["overnight_vitals"]["skin_temperature_delta_c"] = value
    text = render_report(MorningBriefingEngine().build(raw)).content
    if shown:
        assert shown in text and "设备基线" in text and "前一晚" not in text
    else:
        assert "皮温" not in text
    assert "体温" not in text


@pytest.mark.parametrize("field,bad", [("unit", "F"), ("source_scope", "device"),
                                      ("values", [0, .83, .91]), ("reference_days", 0)])
def test_morning_does_not_mix_unusable_comparison_with_account_temperature(field, bad):
    raw = review(elevated=False)
    raw["features"]["overnight_vitals"]["skin_temperature_delta_c"] = .38
    raw["features"]["recovery"]["overnight_change"]["evidence"]["skin_temperature_delta"][field] = bad
    text = render_report(MorningBriefingEngine().build(raw)).content
    assert "+0.38 ℃" in text and "+0.83 ℃" not in text and "+0.91 ℃" not in text


@pytest.mark.parametrize("flag", ["facts_only", "retrospective"])
def test_restricted_morning_keeps_measured_sleep_times_without_comparisons(flag):
    raw = review(elevated=True)
    raw["features"]["sleep"].update(bedtime="23:40", wake_time="06:55")
    engine = MorningBriefingEngine()
    saved = engine.build_payload(raw)
    saved["delivery_metadata"] = {flag: True}
    for report in (saved, engine.build(raw, {flag: True})):
        for fmt in ("markdown", "html"):
            text = visible_text(render_report(report, fmt).content, fmt)
            assert "入睡 23:40" in text and "醒来 06:55" in text
            assert "个人参照" not in text and "在你近期的个人范围内" not in text


def test_evening_step_target_needs_a_matching_today_observation():
    raw = _daily()
    steps = raw["features"]["activity"]["steps"]["value"]
    goal = {"metric": "step_goal", "unit": "steps", "latest_day": raw["date"], "latest_value": 8512,
            "actual_value": steps, "provenance": {"source": "zepp", "source_scope": "user_summary"},
            "actual_provenance": {"source": "zepp", "source_scope": "user_fused"}}
    raw["features"]["recorded_context"] = {"goals": [goal]}
    def text():
        return render_report(EveningBriefingEngine().build(raw)).content
    assert "Zepp 当日目标 8,512 步" in text() and "还差" not in text()
    goal["actual_provenance"]["source_scope"] = "device"
    assert "8,512" not in text()
    goal["actual_provenance"]["source_scope"] = "user_fused"
    goal["actual_value"] = None
    assert "8,512" not in text()
    goal.update(latest_day="2026-09-04", actual_value=steps)
    assert "8,512" not in text()


def test_evening_burning_minutes_use_only_the_paired_zepp_target_and_verified_counter():
    raw = _daily()
    goal = {"metric": "active_minutes_goal", "unit": "min", "latest_day": raw["date"],
            "latest_value": 35, "actual_value": 0, "actual_source_field": "totalBurningDuration",
            "provenance": {"source": "zepp", "source_scope": "user_summary"},
            "actual_provenance": {"source": "zepp", "source_scope": "user_fused"}}
    raw["features"]["recorded_context"] = {"goals": [goal]}
    def text():
        return render_report(EveningBriefingEngine().build(raw)).content
    assert "Zepp 燃脂时间目标 35 分钟" in text() and "已记录 0 分钟" in text()
    assert "燃脂时间" not in render_report(MorningBriefingEngine().build(raw)).content
    goal["actual_source_field"] = "activeMinutes"
    assert "燃脂时间" not in text()
    goal.update(actual_source_field="totalBurningDuration", actual_value=None)
    assert "燃脂时间" not in text()


def test_no_alert_keeps_every_comparable_slot_and_explains_the_limit():
    raw = review(elevated=False)
    text = render_report(raw).content
    assert text.index("关键记录") < text.index("09:00–12:00") < text.index("12:00–14:00") < text.index("14:00–18:00")
    assert "未达到" in text and "心率中位数" in text and "近 28 天" in text
    assert "冗长的分时段文字" not in text
    assert "快照" not in text


def test_evening_shows_a_table_only_when_all_daytime_slots_are_comparable():
    raw = review(elevated=False)
    raw["events"] = []
    raw["features"]["recovery"]["overnight_change"] = {}
    daytime = raw["features"]["recovery"]["daytime"]
    daytime["summary"] = None
    daytime["windows"].append({**deepcopy(daytime["windows"][-1]), "window_label": "18:00–21:00"})
    text = render_report(EveningBriefingEngine().build(raw)).content
    assert "分时心率中位数" in text and "09:00–12:00" in text and "12:00–14:00" in text
    assert "14:00–18:00" in text and "18:00–21:00" in text and "平时 72" in text and "22 天" in text
    assert "全天正常" not in text
    for p in (raw, MorningBriefingEngine().build(raw), EveningBriefingEngine().build(raw, {"facts_only": True})):
        assert "分时心率中位数" not in render_report(p).content


@pytest.mark.parametrize("elevated", [False, True])
def test_incomplete_evening_keeps_readings_together_without_a_fragment_of_a_table(elevated):
    raw = review(elevated=elevated)
    windows = raw["features"]["recovery"]["daytime"]["windows"]
    windows[-1]["metrics"] = {
        k: {"status": "INSUFFICIENT_DATA", "reason": "insufficient_current_samples"}
        for k in ("heart_rate", "stress")
    }
    windows.append({**windows[-1], "window_label": "18:00–21:00"})
    assert "12:00–14:00" in render_report(raw).content  # daily comparison stays detailed
    payload = EveningBriefingEngine().build_payload(raw)
    for text in (render_report(payload).content, visible_text(render_report(payload, "html").content, "html"),
                 to_public_report_view(payload).model_dump_json(), to_public_report_view(raw, "evening").model_dump_json()):
        assert all(s not in text for s in ("14:00–18:00", "18:00–21:00", "记录不足，无法比较", "全天正常", "未达到心率偏高"))
        if elevated:
            assert "12:00–14:00" in text and "上午 72" not in text
        else:
            assert "上午 72" in text and "午间 72" in text and "平时 72" not in text
    assert windows[-1]["metrics"]["heart_rate"]["reason"] == "insufficient_current_samples"


def test_evening_partial_median_keeps_sampling_details_out_of_the_briefing():
    raw = review(elevated=False)
    daytime = raw["features"]["recovery"]["daytime"]
    daytime.update(status="INSUFFICIENT_DATA", timezone="Asia/Singapore", summary=None)
    windows = daytime["windows"]
    windows[0]["metrics"]["heart_rate"].update(status="INSUFFICIENT_DATA", reason="insufficient_reference_days",
                                               reference_days=3, direction=None)
    windows[1]["metrics"]["heart_rate"] = {"status": "INSUFFICIENT_DATA", "reason": "training_overlap"}
    windows[2]["metrics"]["heart_rate"] = {
        "status": "INSUFFICIENT_DATA", "reason": "insufficient_current_samples",
        "partial_observation": {"unit": "bpm", "value": 89, "observed_minutes": 16,
                                "first_observed_at": "2026-09-05T06:10:00Z", "observed_at": "2026-09-05T08:52:00Z"}}
    report = EveningBriefingEngine().build_payload(raw)
    for fmt in ("html", "markdown"):
        text = visible_text(render_report(report, fmt).content, fmt)
        assert "上午 72 · 下午 89" in text
        assert all(x not in text for x in ("仅统计", "14:10–16:52", "16 分钟"))
        assert all(x not in text for x in ("午间", "偏高", "平时 72", "近 28 天", "14:00–18:00"))
        for restriction in ("facts_only", "retrospective"):
            assert "下午 89" not in render_report({**report, "delivery_metadata": {restriction: True}}, fmt).content
    assert windows[2]["metrics"]["heart_rate"]["partial_observation"]["observed_minutes"] == 16
    assert "仅统计" not in to_public_report_view(report).model_dump_json()


def test_evening_highlights_a_marked_low_window_even_with_a_later_stress_alert():
    raw = review(elevated=False)
    windows = raw["features"]["recovery"]["daytime"]["windows"]
    windows[0]["metrics"]["heart_rate"].update(value=60, direction="below")
    text = render_report(EveningBriefingEngine().build(raw)).content
    assert "09:00–12:00 · 心率低于平时" in text and "60 次/分" in text and "平时 72" in text
    assert "12:00–14:00" not in text and "偏高" not in text
    windows[1]["elevated"] = ["stress"]
    windows[1]["metrics"]["stress"].update(value=75, direction="above")
    text = render_report(EveningBriefingEngine().build(raw)).content
    assert "12:00–14:00 压力偏高" in text and "09:00–12:00 心率偏低" in text
    assert "60 次/分" in text and "75 分" in text


@pytest.mark.parametrize("template", ["html", "markdown"])
def test_evening_retains_each_marked_heart_rate_and_only_latest_high_stress(template):
    raw = review(elevated=False)
    windows = raw["features"]["recovery"]["daytime"]["windows"]
    for w, value in zip(windows, (96, 61, 87), strict=True):
        w["metrics"]["heart_rate"].update(value=value, direction="below" if value == 61 else "above")
        if value != 61:
            w["elevated"].append("heart_rate")
    for w, score in zip(windows[:2], (68, 73), strict=True):
        w["metrics"]["stress"].update(value=score, direction="above")
        w["elevated"].append("stress")
    before = deepcopy(raw)
    payload = EveningBriefingEngine().build_payload(raw)
    text = visible_text(render_report(payload, template).content, template)
    expected = ["09:00–12:00 心率偏高", "12:00–14:00 心率偏低", "12:00–14:00 压力偏高", "14:00–18:00 心率偏高"]
    assert text.index(expected[0]) < text.index(expected[1]) < text.index(expected[2]) < text.index(expected[3]) < text.index("关键记录")
    for view in (text, to_public_report_view(payload).model_dump_json(), to_public_report_view(raw, "evening").model_dump_json()):
        assert all(v in view for v in (*expected, "96 次/分", "61 次/分", "87 次/分", "73 分", "平时 72", "平时 38"))
        assert "68 分" not in view and "仅统计" not in view
    assert text.count("比较近 28 天同一时段") == 1
    for limit in (6500, 9000, 18000):
        shortened = visible_text(render_report(payload, template, max_length=limit).content, template)
        assert sum(item in shortened for item in expected) in (0, len(expected))
        assert (expected[0] in shortened) == ("比较近 28 天同一时段" in shortened)
    for flag in ("facts_only", "retrospective"):
        restricted = {**payload, "delivery_metadata": {flag: True}}
        assert not any(v in render_report(restricted, template).content for v in expected)
    assert raw == before


def test_later_stress_does_not_hide_an_earlier_high_heart_rate_or_promote_partial_samples():
    raw = review(elevated=False)
    morning, noon, afternoon = raw["features"]["recovery"]["daytime"]["windows"]
    morning["metrics"]["heart_rate"].update(value=95, direction="above")
    morning["elevated"] = ["heart_rate"]
    noon["metrics"]["heart_rate"].update(value=110, status="INSUFFICIENT_DATA", direction=None)
    afternoon["metrics"]["stress"].update(value=71, direction="above")
    afternoon["elevated"] = ["stress"]
    text = render_report(EveningBriefingEngine().build(raw)).content
    assert "09:00–12:00 心率偏高" in text and "14:00–18:00 压力偏高" in text
    assert "95 次/分" in text and "71 分" in text and "110 次/分" not in text
    assert "两项读数可能相关" not in text
    daily = render_report(raw).content
    assert "14:00–18:00 · 压力偏高" in daily and "95 次/分" not in daily


def test_evening_distinguishes_report_cutoff_from_observation_clocks_and_avoids_catch_up():
    raw = review(elevated=False)
    raw["report_context"].update(timezone="Asia/Singapore", as_of="2026-09-05T15:06:00+00:00",
                                 target_day_complete=False)
    raw["features"]["activity"].update(
        heart_rate={"sample_count": 5, "last_observed_at": "2026-09-05T07:47:00", "average": 71},
        stress={"sample_count": 2, "last_observed_at": "2026-09-05T06:23:00Z", "average": 32})
    for fmt in ("html", "markdown"):
        text = visible_text(render_report(EveningBriefingEngine().build(raw), fmt).content, fmt)
        assert "心率采样至 15:47" in text and "压力采样至 14:23" in text and "23:06" in text
        assert "不加练" in text and "睡前" in text and "补足" not in text
        assert "已同步步数" in text
        assert "心率采样至" not in render_report(MorningBriefingEngine().build(raw), fmt).content


@pytest.mark.parametrize("flag", ["facts_only", "retrospective"])
def test_late_restrictions_hide_both_comparison_sections(flag):
    for raw in (review(elevated=True), EveningBriefingEngine().build_payload(review(elevated=True))):
        raw["delivery_metadata"] = {flag: True}
        text = render_report(raw).content + to_public_report_view(raw).model_dump_json()
        for forbidden in ("冗长的分时段文字", "身体状态变化", "+0.83 ℃", "平时 72", "偏差更接近", "不足 7 小时", "今晚只安排"):
            assert forbidden not in text


def test_unusable_streams_do_not_gain_comparisons_or_receive_a_false_all_clear():
    raw = review(elevated=False)
    raw["features"]["hrv"]["corroboration_status"] = "conflicting"
    change = raw["features"]["recovery"]["overnight_change"]
    change["evidence"]["skin_temperature_delta"]["unit"] = "F"
    text = render_report(raw).content
    assert "+0.38 ℃" not in text and "49 毫秒" not in text
    assert "无异常" not in text


def test_only_qualified_elevated_readings_are_named():
    raw = review(elevated=True)
    window = raw["features"]["recovery"]["daytime"]["windows"][1]
    window["metrics"]["heart_rate"]["unit"] = "ms"
    text = render_report(raw).content
    assert "12:00–14:00 · 压力偏高" in text
    assert "96 次/分" not in text and "64 分" in text
    window["metrics"]["stress"]["reference_days"] = 0
    text = render_report(raw).content
    assert "64 分" not in text and "冗长的分时段文字" not in text


def test_short_streak_has_one_explanation_and_is_visible_without_feeling():
    raw = review(elevated=False)
    raw["decision"]["drivers"].append("SLEEP_SHORT_STREAK")
    for payload in (raw, EveningBriefingEngine().build(raw)):
        text = render_report(payload).content
        assert "连续三晚睡眠不足 7 小时" in text
        assert text.count("不足 7 小时") == 1


def test_skin_change_retains_an_explicit_personal_caveat():
    raw = review(elevated=False)
    course = raw["features"]["recovery"]["overnight_change"]
    course.update(state="WORSENING", farther=["皮温偏差"],
                  summary="与前一晚相比，皮温偏差偏离加大，今天仍以你反馈的不适为准。")
    course["evidence"]["skin_temperature_delta"]["values"] = [0, .33, .82]
    text = render_report(raw).content
    assert "皮温偏差偏离" not in text
    assert "仍以你反馈的不适为准" in text


def test_isolated_hrv_does_not_hide_a_separate_recovery_alert():
    raw = review(elevated=False)
    raw["events"][0].update(type="HRV_UNUSUAL_HIGH", summary="昨夜 HRV 异常升高。", evidence=[{"fact": "hrv"}])
    assert "多个恢复信号" in render_report(raw).content


@pytest.mark.parametrize("elevated", [True, False])
def test_measure_comparison_rows_after_markdown_conversion(elevated):
    text = render_report(review(elevated=elevated)).content
    assert markdown_html_length(text) - provider_text_length(markdown(text)) in (0, 1)


def test_additional_days_in_a_persistent_warning_survive_deduplication():
    raw = review(elevated=False)
    raw["events"][1].update(start_date="2026-09-01", end_date=raw["date"],
                            summary="静息心率已连续 5 天高于个人基线。")
    assert "连续 5 天" in render_report(raw).content


def test_budget_never_detaches_a_daytime_warning_from_its_context():
    payload = EveningBriefingEngine().build_payload(review(elevated=True))
    for limit in (6500, 9000, 18000):
        text = visible_text(render_report(payload, "html", max_length=limit).content, "html")
        assert ("心率和压力偏高" in text) == ("96 次/分" in text) == ("两项读数可能相关" in text)


def test_clocks_keep_the_local_date_and_workout_time_is_not_repeated():
    raw = review(elevated=False)
    raw["report_context"]["timezone"] = "Asia/Singapore"
    raw["features"]["sleep"].update(in_bed_at="2026-09-04T15:20:00Z", out_of_bed_at="2026-09-04T23:05:00Z",
                                    sleep_latency_minutes=20, out_of_bed_delay_minutes=10)
    workout = raw["features"]["training"]["recent_workouts"][0]
    workout.update(started_at="2026-09-05T09:00:00Z", elapsed_time_seconds=2700)
    text = render_report(raw).content
    assert "2026-09-05 · 数据截至 2026-09-06 06:00" in text
    assert "上床 09-04 23:20" in text and "离床 09-05 07:05" in text
    assert "入睡用时 20 分钟；醒后至离床 10 分钟" not in text
    assert "2026-09-05 17:00" in text and "17:00 · 45 分钟" not in text
    assert "全程时间 45 分 0 秒" in text
    assert "今日状态与活动回顾" in render_report(EveningBriefingEngine().build(raw)).content
