"""Readable comparisons from the saved night and daytime observations."""
from __future__ import annotations

from math import isfinite

from .report_formatting import number


REVIEW_SECTIONS = {"display_body_change", "display_daytime", "display_daytime_context"}


def _numeric(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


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
        values = item.get("values") or []
        if (item.get("status") != "AVAILABLE" or item.get("unit") != unit or item.get("metric") != metric
                or not isinstance(values, list) or len(values) != 3 or not all(map(_numeric, values))
                or not _numeric(item.get("baseline")) or not _valid_days(item.get("reference_days"))):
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


def review_sections(features: dict, *, qualified_hrv: bool, short_streak: bool) -> tuple[list[dict], set[str]]:
    recovery = features.get("recovery") or {}
    course = recovery.get("overnight_change") or {}
    daytime = recovery.get("daytime") or {}
    sections, shown, rows, changes = [], set(), [], []
    if course.get("summary"):
        summary = course["summary"]
        if course.get("state") == "WORSENING" and course.get("farther") == ["皮温偏差"]:
            summary = summary.replace("与前一晚相比，皮温偏差偏离加大", "昨夜皮温比前一晚更偏离平时")
        changes.append(summary)
        rows, shown = _night_rows(course, features.get("hrv") or {}, qualified_hrv)
    if not short_streak and "SLEEP_SHORT_DURATION" in (recovery.get("negative_signals") or []):
        sleep = features.get("sleep") or {}
        if _numeric(sleep.get("duration_minutes")) and sleep.get("status") in {None, "AVAILABLE"}:
            near = (sleep.get("duration_deviation") or {}).get("direction") == "near"
            changes.append("睡眠时长接近平时，但仍不足 7 小时。" if near else "昨夜睡眠不足 7 小时。")
    day = _daytime_section(daytime) if daytime.get("summary") else None
    if "windows" not in daytime and daytime.get("summary") and daytime.get("status") in {None, "AVAILABLE"}:
        changes.append(daytime["summary"])
    if changes:
        sections.append({"key": "display_body_change", "title": "身体状态变化", "facts": rows,
                         "interpretation": changes, "limitations": [], "display": True})
    if day:
        sections.append(day)
    return sections, shown
