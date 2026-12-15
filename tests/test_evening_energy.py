"""Keep Zepp's distinct account estimates together without assigning a calorie role."""
from copy import deepcopy

import pytest

from tests.test_report_content import synthetic_daily_fixture
from vitalis.intelligence.evening_briefing import EveningBriefingEngine
from vitalis.intelligence.report_rendering import render_report, visible_text


LABEL = "设备估算热量（统计范围待确认）"


def _evening(summary, fused):
    daily = synthetic_daily_fixture()
    energy = daily["features"]["activity"]["energy"]
    sample = energy.pop(0)
    energy.extend([
        {**sample, "source_field": "activity.calories", "value": fused},
        {**sample, "source_field": "totalCalories", "value": summary,
         "provenance": {"source": "zepp", "source_scope": "user_summary"}},
    ])
    return daily


@pytest.mark.parametrize("summary,fused,detail", [
    (310, 250, "Zepp 日汇总 310 千卡，融合记录 250 千卡，两者不相加"),
    (250.01, 250.02, "Zepp 日汇总 250.01 千卡，融合记录 250.02 千卡，两者不相加"),
    (250, 250, "250 千卡（Zepp 日汇总与融合记录一致）"),
    (0, 0, "0 千卡（Zepp 日汇总与融合记录一致）"),
    (0, None, "0 千卡"),
    (None, 250, "250 千卡"),
])
def test_evening_keeps_one_row_for_both_zepp_estimates(summary, fused, detail):
    daily = _evening(summary, fused)
    original = deepcopy(daily)
    report = EveningBriefingEngine().build_payload(daily)
    expected = f"{LABEL} {detail}"
    for key, end in [("activity", "。"), ("display_activity", "")]:
        facts = next(section["facts"] for section in report["sections"] if section["key"] == key)
        assert [fact for fact in facts if LABEL in fact] == [expected + end]
    for template in ("html", "markdown"):
        text = visible_text(render_report(report, template).content, template)
        assert text.count(LABEL) == 1 and detail in text
        assert text.count("本次训练估算热量") == 1 and "180 千卡" in text
        assert "560 千卡" not in text and "全天总消耗" not in text and "活动热量" not in text
    assert daily == original


@pytest.mark.parametrize("change,label", [
    ({"role": "daily_total"}, "全天总消耗（设备估算）"),
    ({"role": "activity"}, "活动热量（设备估算）"),
    ({"provenance": {"source": "other", "source_scope": "user_summary"}}, LABEL),
    ({"provenance": {"source": "zepp", "source_scope": "device"}}, LABEL),
    ({"source_field": "calories"}, LABEL),
])
def test_evening_keeps_known_roles_and_unrelated_sources_separate(change, label):
    daily = _evening(310, 250)
    daily["features"]["activity"]["energy"][-1].update(change)
    text = render_report(EveningBriefingEngine().build(daily)).content
    assert f"{label} 310 千卡" in text and f"{LABEL} 250 千卡" in text
    assert "Zepp 日汇总" not in text and "融合记录" not in text


def test_evening_avoids_pairing_conflicting_daily_summaries():
    daily = _evening(310, 250)
    energy = daily["features"]["activity"]["energy"]
    energy.append({**energy[-1], "value": 365})
    text = render_report(EveningBriefingEngine().build(daily)).content
    assert "融合记录" not in text
    assert all(f"{LABEL} {value} 千卡" in text for value in (310, 250, 365))
