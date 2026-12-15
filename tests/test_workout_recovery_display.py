from copy import deepcopy

import pytest

from tests.test_recovery_display import _daily
from vitalis.intelligence.evening_briefing import EveningBriefingEngine
from vitalis.intelligence.morning_briefing import MorningBriefingEngine
from vitalis.intelligence.public_reports import to_public_report_view
from vitalis.intelligence.report_rendering import render_report, visible_text


def _recorded():
    raw = _daily()
    reading = {
        "source": "zepp", "source_scope": "device", "device_id": "synthetic-id",
        "device_label": "腕表", "source_field": "SEC_HR", "status": "PARTIAL", "unit": "bpm",
        "end_bpm": 134, "points": [
            {"minute": 1, "bpm": 111, "drop_bpm": 23, "elapsed_seconds": 60, "offset_seconds": 0},
            {"minute": 3, "bpm": 135, "drop_bpm": -1, "elapsed_seconds": 167, "offset_seconds": -13},
        ],
    }
    other = {**reading, "device_label": "手环", "device_id": "synthetic-2",
             "points": [{"minute": 1, "bpm": 134, "drop_bpm": 0, "elapsed_seconds": 60, "offset_seconds": 0}]}
    raw["features"]["training"]["recent_workouts"] = [
        {"source": "zepp", "workout_id": "workout-1", "date": raw["date"], "type": "running",
         "title": "湖边跑", "duration_minutes": 30, "heart_rate_recovery": [reading, other]},
    ]
    return raw


@pytest.mark.parametrize("fmt", ["markdown", "html"])
def test_workout_heart_rate_changes_are_device_specific_and_missing_minutes_stay_missing(fmt):
    raw = _recorded()
    before = deepcopy(raw)
    evening = EveningBriefingEngine().build(raw)
    for model in (evening, raw):
        text = visible_text(render_report(model, fmt).content, fmt)
        assert "运动后心率" in text and "腕表" in text and "手环" in text
        assert "末段 134 次/分" in text and "1 分钟后下降 23" in text
        assert "167 秒后上升 1" in text and "1 分钟后持平" in text
        assert "2 分钟后" not in text and "synthetic-id" not in text
    assert "运动后心率" not in render_report(MorningBriefingEngine().build(raw), fmt).content
    assert before == raw


@pytest.mark.parametrize("flag", ["facts_only", "retrospective"])
def test_restricted_evening_omits_intervals_from_an_already_saved_briefing(flag):
    saved = EveningBriefingEngine().build_payload(_recorded())
    assert "运动后心率" in to_public_report_view(saved).model_dump_json()
    saved["delivery_metadata"] = {flag: True}
    for text in (render_report(saved).content, to_public_report_view(saved).model_dump_json()):
        assert "运动后心率" not in text and "末段 134" not in text
        assert "湖边跑" in text


def test_unavailable_or_ambiguous_points_never_get_a_fallback_result():
    raw = _recorded()
    groups = raw["features"]["training"]["recent_workouts"][0]["heart_rate_recovery"]
    groups[0]["source_scope"] = "unknown"
    groups[1]["status"] = "INSUFFICIENT_DATA"
    assert "运动后心率" not in render_report(EveningBriefingEngine().build(raw)).content
