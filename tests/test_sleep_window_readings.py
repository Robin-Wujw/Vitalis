"""Sleep-window observations supplement, never replace, the account analysis."""
import base64
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from tests.test_recovery_display import _daily
from vitalis.adapters.zepp.parser import ZeppParser
from vitalis.application.report_sources import report_source_view
from vitalis.intelligence.analyzers import OvernightVitalsAnalyzer, SleepAnalyzer
from vitalis.intelligence.evening_briefing import EveningBriefingEngine
from vitalis.intelligence.morning_briefing import MorningBriefingEngine
from vitalis.intelligence.profile import ProfileLoader, RawDailyProfile
from vitalis.intelligence.public_reports import to_public_report_view
from vitalis.intelligence.report_rendering import render_report, visible_text

DAY = date(2026, 9, 5)
START = datetime(2026, 9, 4, 15, tzinfo=UTC)  # 23:00 local
END = START + timedelta(hours=8)
CUTOFF = END + timedelta(hours=1)


def sample(minute, value=96, device="unit-a", *, metric="spo2", **updates):
    oxygen = metric == "spo2"
    row = {
        "metric": metric, "value": value, "unit": "%" if oxygen else "brpm", "source": "zepp",
        "source_field": "extra.spo2" if oxygen else "RespiratoryRate.measurements",
        "source_scope": "device" if device else "unknown", "device_id": device,
        "timestamp": (START + timedelta(minutes=minute)).replace(tzinfo=None),
        "fetched_at": CUTOFF.replace(tzinfo=None), "qualification": "vendor_recorded",
    }
    return SimpleNamespace(**{**row, **updates})


def analyze(samples, *, sleep_scope="user_fused", wake_time="07:00", cutoff=CUTOFF):
    queried = []

    def rows(user_id, metric, start, end):
        assert user_id == "synthetic"
        if metric == "respiratory_rate":
            queried.append((start, end))
        return [s for s in samples if s.metric == metric and start <= s.timestamp.replace(tzinfo=UTC) <= end]

    repo = SimpleNamespace(daily_features=lambda *a, **k: [], metric_sample_rows=rows)
    raw = RawDailyProfile("synthetic", DAY, as_of=cutoff, timezone_name="Asia/Singapore",
        sleep_by_day={DAY: {"source": "zepp", "source_scope": sleep_scope, "bedtime": "23:00",
                            "wake_time": wake_time, "sleep_duration": 450}})
    ProfileLoader(repo)._add_sample_metrics(raw, DAY - timedelta(days=90))
    assert len(queried) == 1 and queried[0][0] <= START and queried[0][1] - queried[0][0] <= timedelta(days=2)
    view = report_source_view(raw)
    assert "spo2" not in view.series and "respiratory_rate" not in view.series
    sleep, _ = SleepAnalyzer().analyze(view, {})
    vitals = OvernightVitalsAnalyzer().analyze(view, {}, sleep)
    assert vitals.respiratory_rate is None and vitals.oxygen.median_percent is None
    assert not vitals.oxygen.repeated_elevation and not vitals.outlier_labels
    return vitals.model_dump(mode="json")


def readings():
    return ([sample(i * 12) for i in range(40)]
            + [sample(i * 16, 98, "unit-b") for i in range(30)]
            + [sample(i, 15, None, metric="respiratory_rate") for i in range(480)])


def test_account_medians_use_distinct_minutes_and_remain_independent_of_odi():
    night = analyze(readings())["sleep_window_observations"]
    assert [x["metric"] for x in night] == ["spo2", "respiratory_rate"]
    oxygen, resp = night
    # Ten overlapping minutes have different values. Only 30 + 20 remain.
    assert oxygen["median"] == 96 and oxygen["sample_count"] == 50
    assert oxygen["coverage_ratio"] == round(50 / 480, 4)
    assert oxygen["source_scopes"] == ["device"]
    assert oxygen["contributing_device_ids"] == ["unit-a", "unit-b"]
    assert not resp["contributing_device_ids"]
    assert resp["source_scopes"] == ["unknown"] and resp["median"] == 15 and resp["sample_count"] == 480
    assert resp["unit"] == "brpm" and resp["coverage_ratio"] == 1
    for row in night:
        assert row["sleep_day"] == str(DAY) and row["window_minutes"] == 480
        assert row["source"] == "zepp" and row["qualification"] == "vendor_recorded"
        assert row["observed_at"] and row["fetched_at"] and row["window_start"] and row["window_end"]


def test_account_deduplicates_same_minute_and_accepts_disjoint_samples_without_hardware():
    rows = [sample(i, 96, "unit-a") for i in range(10)] + [sample(i, 96, "unit-b") for i in range(10)]
    assert not analyze(rows)["sleep_window_observations"]
    rows += [sample(i, 98, None) for i in range(10, 20)]
    oxygen, = analyze(rows)["sleep_window_observations"]
    assert oxygen["sample_count"] == 20 and oxygen["median"] == 97
    assert oxygen["source_scopes"] == ["device", "unknown"]


def test_no_padding_with_stale_invalid_conflicting_or_out_of_window_samples():
    rows = [sample(i) for i in range(20)]
    rows += [sample(19, 90), sample(18), sample(-1), sample(480), sample(20, 101),
             sample(21, fetched_at=CUTOFF + timedelta(seconds=1)), sample(22, fetched_at=None),
             sample(23, fetched_at=START), sample(24, device=None, source_scope="device"), sample(25, source="other"),
             sample(26, source_field="osa_event"), sample(27, qualification=None), sample(28, unit="score"),
             sample(29, device="unit-b", source="other"), sample(30, value=0)]
    assert analyze(rows)["sleep_window_observations"] == []
    result = analyze(rows + [sample(32)])["sleep_window_observations"]
    assert len(result) == 1 and result[0]["sample_count"] == 20
    assert not analyze(rows, sleep_scope="device")["sleep_window_observations"]
    assert not analyze(readings(), wake_time="10:00")["sleep_window_observations"]


@pytest.mark.parametrize("fmt", ["html", "markdown"])
def test_sleep_time_measurements_have_explicit_origins_and_do_not_spill_into_evening(fmt):
    raw = _daily()
    raw["features"]["overnight_vitals"] = analyze(readings())
    morning = MorningBriefingEngine().build(raw)
    text = visible_text(render_report(morning, fmt).content, fmt)
    assert "主睡时段采样中位数" in text and "Zepp" in text
    assert text.count("血氧") == 1 and "96%" in text
    assert text.count("呼吸频率") == 1 and "15 次/分" in text
    assert "分钟有记录" not in text + to_public_report_view(morning).model_dump_json()
    daily = visible_text(render_report(raw, fmt).content, fmt)
    assert "50 分钟有记录" in daily and "480 分钟有记录" in daily
    assert not any(word in text for word in ("unit-a", "unit-b", "不分设备", "设备归属", "设备未标明"))
    evening = visible_text(render_report(EveningBriefingEngine().build(raw), fmt).content, fmt)
    assert "血氧" not in evening and "呼吸频率" not in evening
    for flag in ("retrospective", "facts_only"):
        restricted = morning.model_dump(mode="json")
        restricted["delivery_metadata"] = {flag: True}
        assert "主睡时段采样中位数" not in render_report(restricted, fmt).content


def test_morning_oxygen_observations_leave_sample_counts_in_the_daily_analysis():
    raw = _daily()
    oxygen = raw["features"]["overnight_vitals"]["oxygen"]
    oxygen.update(status="AVAILABLE", median_percent=97, measured_minutes=40, sample_count=48, coverage_ratio=.1)
    report = MorningBriefingEngine().build(raw).model_dump_json()
    assert "夜间血氧中位数 97%" in report and "40 分钟有记录" not in report
    assert oxygen["measured_minutes"] == 40 and oxygen["sample_count"] == 48


def test_zepp_minute_series_takes_precedence_over_device_copies():
    rows = [sample(i, 14, None, metric="respiratory_rate") for i in range(20)]
    rows += [sample(i, 16, "unit-a", metric="respiratory_rate") for i in range(20)]
    ref, = analyze(rows)["sleep_window_observations"]
    assert ref["source_scopes"] == ["unknown"] and ref["median"] == 14 and ref["sample_count"] == 20
    rows += [sample(i, 15, None, metric="respiratory_rate", source_scope="user_fused") for i in range(20)]
    ref, = analyze(rows)["sleep_window_observations"]
    assert ref["source_scopes"] == ["user_fused"] and ref["median"] == 15 and ref["sample_count"] == 20


def test_daily_review_does_not_repeat_an_existing_overnight_comparison():
    from vitalis.intelligence.report_review import review_sections

    course = {"summary": "昨夜接近平时。", "evidence": {"respiratory_rate": {
        "metric": "respiratory_rate", "unit": "brpm", "status": "AVAILABLE", "values": [14, 14, 15],
        "baseline": 14, "reference_days": 21,
    }}}
    features = {"overnight_vitals": analyze(readings()), "recovery": {"overnight_change": course}}
    sections, _ = review_sections(features, qualified_hrv=False, short_streak=False)
    text = " ".join(fact for section in sections for fact in section["facts"])
    assert text.count("呼吸频率") == 1 and "21 晚" in text and "血氧" in text


def test_utc_buckets_cross_local_midnight_and_keep_the_wake_day_cutoff():
    midnight = END + timedelta(hours=1)  # 08:00 local
    first, second = bytearray(1440), bytearray(1440)
    first[899] = 40  # Before bedtime
    first[900:910] = bytes([12]) * 10
    first[-5:] = bytes([14]) * 5
    second[:5] = bytes([16]) * 5
    second[60] = 40  # At wake
    items = [{"eventType": "RespiratoryRate", "subType": "real_data",
              "timestamp": int(anchor.timestamp() * 1000),
              "value": {"measurements": base64.b64encode(buf).decode(),
                        "timeZone": [{"period": [0, 1439], "offset": 28800}]}}
             for anchor, buf in [(midnight, second), (midnight - timedelta(days=1), first)]]
    _, samples = ZeppParser.parse_wellness({"items": items}, "wellness:respiratory_rate:v2:synthetic")
    assert len(samples) == 22
    cutoff = midnight + timedelta(hours=2)
    rows = [SimpleNamespace(**{**p.model_dump(), "timestamp": p.timestamp.replace(tzinfo=None),
                              "fetched_at": cutoff, "source": "zepp"}) for p in samples]
    result = analyze(rows, wake_time="09:00", cutoff=cutoff)["sleep_window_observations"]
    assert len(result) == 1
    obs = result[0]
    assert obs["sample_count"] == 20 and obs["median"] == 13 and obs["window_minutes"] == 600
    assert obs["source_scopes"] == ["unknown"]
