"""Readable comparisons from the saved night and daytime observations."""
from __future__ import annotations

from math import isfinite

from .report_formatting import number


DAYTIME_SECTIONS = {"display_daytime", "display_daytime_context"}
REVIEWS_BY_PERIOD = {
    "morning": {"display_overnight", "display_sleep_samples"},
    "daily": {"display_body_change", "display_sleep_samples", *DAYTIME_SECTIONS},
    "evening": DAYTIME_SECTIONS,
}
REVIEW_SECTIONS = set.union(*REVIEWS_BY_PERIOD.values())


def _numeric(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def _night_values(item: dict, metric: str, unit: str) -> list:
    values = item.get("values")
    if (item.get("status") != "AVAILABLE" or item.get("unit") != unit or item.get("metric") != metric
            or not isinstance(values, list) or len(values) != 3 or not all(map(_numeric, values))
            or not _numeric(item.get("baseline")) or not _valid_days(item.get("reference_days"))):
        return []
    return values


def _night_rows(course: dict, hrv: dict, qualified_hrv: bool) -> tuple[list[str], set[str]]:
    """Use one saved three-night stream per row. Never attach its baseline to another reading."""
    evidence = course.get("evidence") or {}
    rows, shown = [], set()
    for key, metric, unit, label, display_unit in (
        ("skin_temperature_delta", "skin_temp_delta", "C", "皮温偏差", "℃"),
        ("resting_hr", "sleep_rhr", "bpm", "静息心率", "次/分"),
        ("hrv", "sleep_hrv", "ms", "睡眠 HRV", "毫秒"),
        ("respiratory_rate", "respiratory_rate", "brpm", "呼吸频率", "次/分"),
    ):
        item = evidence.get(key) or {}
        values = _night_values(item, metric, unit)
        if not values:
            continue
        previous, current = values[-2:]
        if key == "hrv" and (not qualified_hrv or hrv.get("preferred_metric") != metric or current != hrv.get("value_ms")):
            continue
        if key == "resting_hr" and (hrv.get("rhr_metric") != metric or current != hrv.get("rhr_bpm")):
            continue
        if key == "skin_temperature_delta":
            value, reference = f"{current:+.2f}", f"前一晚 {previous:+.2f} ℃"
        else:
            value = number(current)
            reference = f"平时 {number(item['baseline'])}（{item['reference_days']} 晚）"
            if course.get("newly_adverse"):
                reference = f"前一晚 {number(previous)} {display_unit} · {reference}"
        rows.append(f"{label}｜{value} {display_unit}｜{reference}")
        shown.add(key)
    return rows, shown


def _valid_days(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _night_summary(course: dict) -> str:
    summary = course.get("summary") or ""
    if course.get("state") == "WORSENING" and course.get("farther") == ["皮温偏差"]:
        return summary.replace("与前一晚相比，皮温偏差偏离加大", "昨夜皮温比前一晚更偏离平时")
    return summary


def previous_night_value(course: dict, key: str, metric: str, unit: str, current: float) -> float | None:
    item = (course.get("evidence") or {}).get(key) or {}
    values = _night_values(item, metric, unit)
    if (values and item.get("source") == "zepp" and item.get("source_scope") == "user_summary"
            and not item.get("device_id") and values[-1] == current):
        return values[-2]
    return None


def _sleep_samples(features: dict, *, shown: set[str] | None = None) -> list[dict]:
    observations = (features.get("overnight_vitals") or {}).get("sleep_window_observations") or []
    rows = []
    for item in observations:
        if shown and item.get("metric") in shown:
            continue
        value, count = item.get("median"), item.get("sample_count")
        if item.get("source") != "zepp" or not _numeric(value) or not _valid_days(count):
            continue
        if item.get("metric") == "spo2" and item.get("unit") == "%":
            reading = f"血氧｜{number(value)}%"
        elif item.get("metric") == "respiratory_rate" and item.get("unit") == "brpm":
            reading = f"呼吸频率｜{number(value)} 次/分"
        else:
            continue
        rows.append(f"{reading}｜{count} 分钟有记录")
    if not rows:
        return []
    return [{"key": "display_sleep_samples", "title": "主睡时段采样中位数 · Zepp", "facts": rows,
             "interpretation": [], "limitations": [], "display": True}]


def morning_review(features: dict) -> list[dict]:
    """The key records already carry sleep, HRV and RHR. Keep the Zepp offset even on uneventful nights."""
    course = (features.get("recovery") or {}).get("overnight_change") or {}
    vitals = features.get("overnight_vitals") or {}
    current = vitals.get("skin_temperature_delta_c")
    rows = []
    if vitals.get("status") == "AVAILABLE" and _numeric(current):
        previous = previous_night_value(course, "skin_temperature_delta", "skin_temp_delta", "C", current)
        reference = "相对设备基线"
        if previous is not None:
            reference += f" · 前一晚 {previous:+.2f} ℃"
        rows.append(f"皮温偏差｜{current:+.2f} ℃｜{reference}")
    summary = _night_summary(course)
    sections = []
    if rows or summary:
        sections.append({"key": "display_overnight", "title": "昨夜身体变化", "facts": rows,
                         "interpretation": [summary] if summary else [], "limitations": [], "display": True})
    return sections + _sleep_samples(features)


def _daytime_section(daytime: dict) -> dict | None:
    """Keep the chosen alert or the complete ordered set of comparable heart-rate periods."""
    if daytime.get("status") != "AVAILABLE" or not _valid_days(daytime.get("window_days")):
        return None
    windows = daytime.get("windows") or []
    alert = next((w for w in reversed(windows) if w.get("elevated")), None)
    rows, labels = [], []
    for window in [alert] if alert else windows:
        for metric in window.get("elevated") or ["heart_rate"]:
            if metric not in {"heart_rate", "stress"} or not window.get("window_label"):
                continue
            point = (window.get("metrics") or {}).get(metric) or {}
            heart = metric == "heart_rate"
            if (point.get("status") != "AVAILABLE" or point.get("unit") != ("bpm" if heart else "score")
                    or not _valid_days(point.get("reference_days")) or point["reference_days"] > daytime["window_days"]
                    or not all(_numeric(point.get(k)) for k in ("value", "reference"))
                    or point.get("direction") not in ({"above"} if alert else {"near", "below"})):
                continue
            labels.append("心率" if heart else "压力")
            label = ("心率中位数" if heart else "Zepp 压力") if alert else window["window_label"]
            value = f"{number(point['value'], 2)} {'次/分' if heart else '分'}"
            reference = f"平时 {number(point['reference'], 2)}（{point['reference_days']} 天）"
            rows.append(f"{label}｜{value}｜{reference}")
    if not rows:
        return None
    if alert:
        title = f"{alert['window_label']} · {'和'.join(labels)}偏高"
        note = "两项读数可能相关，也会受活动影响。" if len(rows) == 2 else "日常活动也会影响读数。"
    else:
        title = "分时心率中位数"
        note = "可比时段均未达到心率偏高提醒门槛。日常活动也会影响心率。"
    limits = [f"比较近 {daytime['window_days']} 天同一时段的中位数。{note}"]
    return {"key": "display_daytime" if alert else "display_daytime_context", "title": title,
            "facts": rows, "interpretation": [], "limitations": limits, "display": True}


def daytime_review(features: dict) -> list[dict]:
    """Even a quiet evening can have comparable, completed daytime windows."""
    daytime = (features.get("recovery") or {}).get("daytime") or {}
    if "windows" not in daytime and daytime.get("summary") and daytime.get("status") in {None, "AVAILABLE"}:
        return [{"key": "display_daytime", "title": "日间变化", "facts": [],
                 "interpretation": [daytime["summary"]], "limitations": [], "display": True}]
    day = _daytime_section(daytime)
    return [day] if day else []


def review_sections(features: dict, *, qualified_hrv: bool, short_streak: bool) -> tuple[list[dict], set[str]]:
    recovery = features.get("recovery") or {}
    course = recovery.get("overnight_change") or {}
    sections, shown, rows, changes = [], set(), [], []
    if course.get("summary"):
        changes.append(_night_summary(course))
        rows, shown = _night_rows(course, features.get("hrv") or {}, qualified_hrv)
    if not short_streak and "SLEEP_SHORT_DURATION" in (recovery.get("negative_signals") or []):
        sleep = features.get("sleep") or {}
        if _numeric(sleep.get("duration_minutes")) and sleep.get("status") in {None, "AVAILABLE"}:
            near = (sleep.get("duration_deviation") or {}).get("direction") == "near"
            changes.append("睡眠时长接近平时，但仍不足 7 小时。" if near else "昨夜睡眠不足 7 小时。")
    if changes:
        sections.append({"key": "display_body_change", "title": "身体状态变化", "facts": rows,
                         "interpretation": changes, "limitations": [], "display": True})
    sections.extend(_sleep_samples(features, shown=shown))
    if (recovery.get("daytime") or {}).get("summary"):
        sections.extend(daytime_review(features))
    return sections, shown
