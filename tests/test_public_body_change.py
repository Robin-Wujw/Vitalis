"""Morning and evening project distinct changes from the same daily record."""

from copy import deepcopy

import pytest

from tests.test_recovery_display import _daily
from vitalis.intelligence.evening_briefing import EveningBriefingEngine
from vitalis.intelligence.morning_briefing import MorningBriefingEngine
from vitalis.intelligence.public_reports import to_public_report_view
from vitalis.intelligence.report_rendering import render_report


OVERNIGHT = "昨夜的两项偏离均比前一晚小。"
DAYTIME = "下午心率高于过去 28 天的同一时段。"
REPORTS = [("daily", False), ("morning", False), ("morning", True), ("evening", False), ("evening", True)]


def saved():
    raw = _daily()
    raw["features"]["recovery"].update(
        overnight_change={"summary": OVERNIGHT}, daytime={"summary": DAYTIME},
    )
    return raw


def _payload(kind, prebuilt):
    raw = saved()
    if not prebuilt:
        return raw
    engine = MorningBriefingEngine() if kind == "morning" else EveningBriefingEngine()
    return engine.build_payload(raw)


@pytest.mark.parametrize("kind,prebuilt", REPORTS)
def test_public_body_change_is_an_interpretation_and_appears_once(kind, prebuilt):
    raw = _payload(kind, prebuilt)
    before = deepcopy(raw)
    report = to_public_report_view(raw, kind)
    patterns = next(block for block in report.blocks if block.section_id == "patterns")
    for line, expected in ((OVERNIGHT, kind != "evening"), (DAYTIME, kind != "morning")):
        assert patterns.interpretation.count(line) == int(expected)
        assert report.model_dump_json().count(line) == int(expected)
    assert raw == before


@pytest.mark.parametrize("kind,prebuilt", REPORTS)
@pytest.mark.parametrize("flag", ["facts_only", "retrospective"])
def test_later_delivery_restrictions_hide_saved_interpretation_everywhere(kind, prebuilt, flag):
    raw = _payload(kind, prebuilt)
    raw["delivery_metadata"] = {flag: True}
    before = deepcopy(raw)
    contents = [to_public_report_view(raw, kind).model_dump_json()]
    if prebuilt or kind == "daily":
        contents.extend(render_report(raw, template).content for template in ("markdown", "html"))
    for content in contents:
        assert OVERNIGHT not in content and DAYTIME not in content
    assert raw == before


def test_morning_shows_only_its_own_overnight_review_even_with_a_reused_daily_section():
    raw = saved()
    morning = MorningBriefingEngine().build_payload(raw)
    assert [item["key"] for item in morning["sections"]].count("display_overnight") == 1
    morning["sections"].append({
        "key": "display_body_change", "title": "身体状态变化", "display": True,
        "facts": [], "interpretation": [OVERNIGHT, DAYTIME], "limitations": [],
    })
    for content in (to_public_report_view(raw, "morning").model_dump_json(),
                    to_public_report_view(morning).model_dump_json(), render_report(morning).content):
        assert content.count(OVERNIGHT) == 1 and DAYTIME not in content


@pytest.mark.parametrize("flag", ["facts_only", "retrospective"])
def test_late_morning_restriction_hides_training_steps_and_scored_recommendations(flag):
    morning = MorningBriefingEngine().build_payload(saved())
    assert any(section["key"].startswith("display_coaching_") for section in morning["sections"])
    morning["delivery_metadata"] = {flag: True}
    for fmt in ("markdown", "html"):
        text = render_report(morning, fmt).content
        assert "怎么练" not in text and "今天安排" not in text and "准备度" not in text


def test_evening_coverage_omits_night_only_profile_requirements_without_regrading():
    raw = saved()
    raw["data_quality"] = {
        "status": "INSUFFICIENT", "required_signals": ["sleep_duration"],
        "required_signal_labels": ["睡眠时长"], "missing_required_signals": ["sleep_duration"],
        "missing_required_signal_labels": ["睡眠时长"],
        "coverage": [{"metric": "skin_temp_delta"}, {"metric": "sleep_hrv"}, {"metric": "stress"}],
        "flags": [{"code": "MISSING_REQUIRED_SIGNAL", "detail": "缺少当天睡眠时长观测值。"},
                  {"code": "UNKNOWN_DEVICE_ATTRIBUTION", "detail": "设备归属不明。"}],
    }
    for value in (raw, EveningBriefingEngine().build_payload(raw)):
        quality = to_public_report_view(value, "evening").data_quality
        assert "睡眠" not in str(quality) and "sleep_" not in str(quality)
        assert quality["coverage"] == [{"metric": "stress"}]
        assert quality["flags"] == [raw["data_quality"]["flags"][1]]
        assert quality["status"] == "INSUFFICIENT"
    assert to_public_report_view(raw, "daily").data_quality == raw["data_quality"]
