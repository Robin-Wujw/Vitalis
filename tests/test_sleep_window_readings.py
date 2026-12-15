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


def analyze(samples, *, sleep_scope="user_fused", wake_time="07:00", models=None, cutoff=CUTOFF):
    queried = []

    def rows(user_id, metric, start, end):
        assert user_id == "synthetic"
        if metric == "respiratory_rate":
            queried.append((start, end))
        return [s for s in samples if s.metric == metric and start <= s.timestamp.replace(tzinfo=UTC) <= end]

    repo = SimpleNamespace(daily_features=lambda *a, **k: [], metric_sample_rows=rows)
    raw = RawDailyProfile("synthetic", DAY, as_of=cutoff, timezone_name="Asia/Singapore",
        sleep_by_day={DAY: {"source": "zepp", "source_scope": sleep_scope, "bedtime": "23:00",
                            "wake_time": wake_time, "sleep_duration": 450}},
        device_models=models or {"UNIT-A": "腕表", "UNIT-B": "手环"})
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


def test_saved_coverage_is_per_device_and_independent_of_odi_or_calendar_summary():
    night = analyze(readings())["sleep_window_observations"]
    assert len(night) == 3
    by_device = {r["device_id"]: r for r in night}
    assert by_device["unit-a"]["median"] == 96 and by_device["unit-a"]["sample_count"] == 40
    assert by_device["unit-b"]["median"] == 98 and by_device["unit-b"]["sample_count"] == 30
    resp = by_device[None]
    assert resp["source_scope"] == "unknown" and resp["median"] == 15 and resp["sample_count"] == 480
    assert resp["unit"] == "brpm" and resp["coverage_ratio"] == 1
    for row in night:
        assert row["sleep_day"] == str(DAY) and row["window_minutes"] == 480
        assert row["source"] == "zepp" and row["qualification"] == "vendor_recorded"
        assert row["observed_at"] and row["fetched_at"] and row["window_start"] and row["window_end"]


def test_no_padding_with_stale_unknown_conflicting_or_out_of_window_samples():
    rows = [sample(i) for i in range(20)]
    rows += [sample(19, 90), sample(18), sample(-1), sample(480), sample(20, 101),
             sample(21, fetched_at=CUTOFF + timedelta(seconds=1)), sample(22, fetched_at=None),
             sample(23, fetched_at=START), sample(24, device=None), sample(25, source="other"),
             sample(26, source_field="osa_event"), sample(27, qualification=None), sample(28, unit="score"),
             sample(29, device="unit-b"), sample(30, value=0)]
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
    assert "血氧" in text and "中位数" in text and "腕表" in text and "手环" in text
    assert "96%" in text and "98%" in text and "40" in text and "30" in text
    assert "呼吸频率" in text and "15 次/分" in text and "Zepp 云端（不分设备）" in text
    assert "unit-a" not in text and "unit-b" not in text
    assert "血氧" not in visible_text(render_report(EveningBriefingEngine().build(raw), fmt).content, fmt)
    for flag in ("retrospective", "facts_only"):
        restricted = morning.model_dump(mode="json")
        restricted["delivery_metadata"] = {flag: True}
        assert "Zepp 云端（不分设备）" not in render_report(restricted, fmt).content


def test_cloud_minutes_are_separate_from_explicit_device_and_account_sources():
    rows = [sample(i, 14, None, metric="respiratory_rate") for i in range(20)]
    rows += [sample(i, 16, "unit-a", metric="respiratory_rate") for i in range(20)]
    rows += [sample(i, 15, None, metric="respiratory_rate", source_scope="user_fused") for i in range(20)]
    observations = analyze(rows, models={"UNIT-A": "腕表"})["sleep_window_observations"]
    assert {(r["source_scope"], r["device_label"], r["median"]) for r in observations} == {
        ("unknown", "Zepp 云端（不分设备）", 14), ("device", "腕表", 16), ("user_fused", "Zepp 账户", 15),
    }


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
    assert obs["source_scope"] == "unknown" and obs["device_id"] is None
    assert obs["device_label"] == "Zepp 云端（不分设备）"


def test_two_devices_with_the_same_name_remain_distinguishable():
    results = analyze(readings(), models={"UNIT-A": "Watch", "UNIT-B": "Watch"})["sleep_window_observations"]
    assert len({r["device_label"] for r in results if r["device_id"]}) == 2


def test_device_identifier_is_never_used_as_a_reader_label():
    result = analyze(readings(), models={"UNIT-A": "unit-a", "UNIT-B": "unit-b"})
    for item in result["sleep_window_observations"]:
        if item["device_id"]:
            assert item["device_id"] not in item["device_label"]
    assert all("血氧下降指数" in s for s in result["oxygen"]["limitation_labels"] if "缺少" in s)
