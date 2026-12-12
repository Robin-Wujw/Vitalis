"""Saved changes stay in the full daily and evening reports only."""

from copy import deepcopy

import pytest

from tests.test_recovery_display import _daily
from vitalis.intelligence.evening_briefing import EveningBriefingEngine
from vitalis.intelligence.morning_briefing import MorningBriefingEngine
from vitalis.intelligence.public_reports import to_public_report_view
from vitalis.intelligence.report_rendering import render_report


OVERNIGHT = "昨夜的两项偏离均比前一晚小。"
DAYTIME = "下午心率高于过去 28 天的同一时段。"


def saved():
    raw = _daily()
    raw["features"]["recovery"].update(
        overnight_change={"summary": OVERNIGHT}, daytime={"summary": DAYTIME},
    )
    return raw


@pytest.mark.parametrize("kind,prebuilt", [("daily", False), ("evening", False), ("evening", True)])
def test_public_body_change_is_an_interpretation_and_appears_once(kind, prebuilt):
    raw = saved()
    if prebuilt:
        raw = EveningBriefingEngine().build_payload(raw)
    report = to_public_report_view(raw, kind)
    patterns = next(block for block in report.blocks if block.section_id == "patterns")
    for line in (OVERNIGHT, DAYTIME):
        assert patterns.interpretation.count(line) == 1
        assert report.model_dump_json().count(line) == 1


@pytest.mark.parametrize("kind", ["daily", "evening"])
@pytest.mark.parametrize("flag", ["facts_only", "retrospective"])
def test_later_delivery_restrictions_hide_saved_interpretation_everywhere(kind, flag):
    raw = saved()
    if kind == "evening":
        raw = EveningBriefingEngine().build_payload(raw)
    raw["delivery_metadata"] = {flag: True}
    before = deepcopy(raw)
    for content in (to_public_report_view(raw, kind).model_dump_json(), render_report(raw).content):
        assert OVERNIGHT not in content and DAYTIME not in content
    assert raw == before


def test_morning_excludes_body_change_even_from_a_reused_section():
    raw = saved()
    morning = MorningBriefingEngine().build_payload(raw)
    morning["sections"].append({
        "key": "display_body_change", "title": "身体状态变化", "display": True,
        "facts": [], "interpretation": [OVERNIGHT, DAYTIME], "limitations": [],
    })
    for content in (to_public_report_view(raw, "morning").model_dump_json(),
                    to_public_report_view(morning).model_dump_json(), render_report(morning).content):
        assert OVERNIGHT not in content and DAYTIME not in content
