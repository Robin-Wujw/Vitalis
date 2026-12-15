"""Choose a single Zepp estimate in evening briefings, preserving the original facts."""
from copy import deepcopy

import pytest

from tests.test_report_content import synthetic_daily_fixture
from vitalis.intelligence.evening_briefing import EveningBriefingEngine
from vitalis.intelligence.public_reports import to_public_report_view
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
    (310, 250, "310 千卡"),
    (220, 380, "220 千卡"),
    (250, 250, "250 千卡"),
    (0, 0, "0 千卡"),
    (0, 240, "0 千卡"),
    (0, None, "0 千卡"),
    (None, 250, "250 千卡"),
])
def test_evening_prefers_daily_summary_then_fused_estimate(summary, fused, detail):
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
        assert "融合记录" not in text and "不相加" not in text
        assert text.count("本次训练估算热量") == 1 and "180 千卡" in text
        assert "560 千卡" not in text and "全天总消耗" not in text and "活动热量" not in text
    assert daily == original


@pytest.mark.parametrize("change,label", [
    ({"role": "daily_total"}, "全天总消耗（设备估算）"),
    ({"role": "activity"}, "活动热量（设备估算）"),
    ({"provenance": {"source": "other", "source_scope": "user_summary"}}, LABEL),
    ({"provenance": {"source": "zepp", "source_scope": "device"}}, LABEL),
])
def test_evening_keeps_known_roles_and_unrelated_sources_separate(change, label):
    daily = _evening(310, 250)
    daily["features"]["activity"]["energy"][-1].update(change)
    text = render_report(EveningBriefingEngine().build(daily)).content
    assert f"{label} 310 千卡" in text and f"{LABEL} 250 千卡" in text
    assert "Zepp 日汇总" not in text and "融合记录" not in text


def test_evening_prefers_the_unique_fused_estimate_for_conflicting_daily_summaries():
    daily = _evening(310, 250)
    energy = daily["features"]["activity"]["energy"]
    energy.append({**energy[-1], "value": 365})
    text = render_report(EveningBriefingEngine().build(daily)).content
    assert "融合记录" not in text
    assert text.count(LABEL) == 1 and f"{LABEL} 250 千卡" in text


@pytest.mark.parametrize("field", ["calories", "calorie", "totalCalories"])
def test_zepp_daily_aliases_keep_one_estimate_even_on_a_facts_only_evening(field):
    daily = _evening(200, 250)
    daily["features"]["activity"]["energy"][-1]["source_field"] = field
    text = render_report(EveningBriefingEngine().build(daily, {"facts_only": True})).content
    assert text.count(LABEL) == 1 and f"{LABEL} 200 千卡" in text and "250 千卡" not in text


def test_no_arbitrary_choice_when_both_account_streams_conflict():
    daily = _evening(200, 250)
    energy = daily["features"]["activity"]["energy"]
    energy.extend([{**energy[-1], "value": 220}, {**energy[-2], "value": 260}])
    text = render_report(EveningBriefingEngine().build(daily)).content
    assert LABEL not in text and "本次训练估算热量" in text


@pytest.mark.parametrize("layer", ["signals", "facts", "features"])
@pytest.mark.parametrize("reverse", [True, False])
def test_evening_view_selects_one_account_estimate_without_changing_daily_facts(layer, reverse):
    daily = _evening(310, 250)
    energy = daily["features"]["activity"]["energy"]
    if reverse:
        energy.reverse()
    estimates = [{"metric": "calories", "value": item["value"], "unit": "kcal", **item["provenance"]}
                 for item in energy if item["role"] != "workout"]
    daily["report_context"].pop("signals", None)
    if layer == "signals":
        daily["report_context"]["signals"] = {"calories": estimates}
    elif layer == "facts":
        daily["facts"] = {"calories": estimates}
    original = deepcopy(daily)
    report = EveningBriefingEngine().build_payload(daily)
    if layer == "signals":
        assert [item["value"] for item in report["report_context"]["signals"]["calories"]] == [310]
    for view, has_numeric in [(to_public_report_view(daily, "evening"), True),
                              (to_public_report_view(report), layer == "signals")]:
        values = [item["value"] for block in view.blocks for item in block.facts
                  if item["metric"] == "calories" and item.get("source_scope") in {"user_summary", "user_fused"}]
        assert values == ([310] if has_numeric else [])
        assert "250 千卡" not in view.model_dump_json()
    assert daily == original
