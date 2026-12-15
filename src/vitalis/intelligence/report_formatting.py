"""Small helpers shared by deterministic report projections."""
from __future__ import annotations

from datetime import date, datetime, timezone
from math import isfinite
from typing import Any
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from vitalis.time import local_timezone


def payload_of(value: Any) -> dict[str, Any]:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return dict(value or {})


def unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(item for item in values if item))


def number(value: Any, digits: int = 1) -> str | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    if digits == 0:
        return f"{value:,.0f}"
    if float(value).is_integer():
        return f"{value:,.0f}"
    return f"{value:,.{digits}f}"


def percent(value: Any) -> str | None:
    text = number(value, 1)
    return f"{text}%" if text is not None else None


def value_with_unit(value: Any, unit: str | None, digits: int = 1) -> str | None:
    if unit in {"min", "minutes"}:
        # ``minutes_text`` already includes the appropriate unit after carrying
        # values of an hour or more.  Appending ``分钟`` here produced output
        # such as ``7 小时 6 分钟 分钟`` in period reports.
        return minutes_text(value)
    shown = number(value, digits)
    if shown is None:
        return None
    labels = {
        "ms": "毫秒", "bpm": "次/分钟", "brpm": "次/分钟",
        "kcal": "千卡", "steps": "步", "min": "分钟", "km": "公里",
    }
    name = labels.get(unit, unit) if unit else "单位未记录"
    return f"{shown} {name}"


def date_text(value: Any) -> str:
    if isinstance(value, (date, datetime)):
        return value.isoformat()[:10]
    return str(value or "日期未提供")


def minutes_text(value: Any) -> str | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    total = int(value)
    hours, minutes = divmod(total, 60)
    if hours and minutes:
        return f"{hours} 小时 {minutes} 分钟"
    if hours:
        return f"{hours} 小时"
    return f"{minutes} 分钟"


def minutes_precise_text(value: Any) -> str | None:
    """Format recorded minute values without discarding their tenth-minute precision."""
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not isfinite(float(value)):
        return None
    rounded = round(float(value), 1)
    if rounded.is_integer():
        return minutes_text(int(rounded))
    if rounded < 60:
        return f"{number(rounded, 1)} 分钟"
    hours, minutes = divmod(rounded, 60)
    hour_text = number(hours, 0)
    minute_text = number(minutes, 1)
    if hour_text is None or minute_text is None:
        return None
    return f"{hour_text} 小时 {minute_text} 分钟"


def duration_range_text(value: Any) -> str | None:
    """Format a minute range with hour carry while keeping short ranges compact."""
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    low, high = value
    if any(not isinstance(item, (int, float)) or isinstance(item, bool) for item in (low, high)):
        return None
    low_text, high_text = minutes_text(low), minutes_text(high)
    if low_text is None or high_text is None:
        return None
    if float(low) < 60 and float(high) < 60:
        low_number, high_number = number(low, 0), number(high, 0)
        if low_number is not None and high_number is not None:
            return f"{low_number if low_number == high_number else low_number + '–' + high_number} 分钟"
    return low_text if low_text == high_text else f"{low_text}–{high_text}"


def range_text(value: Any, unit: str) -> str | None:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    low, high = (number(item) for item in value)
    if low is None or high is None:
        return None
    return f"{low if low == high else low + '–' + high} {unit}"


def repetitions_text(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    return f"{text} 次" if re.fullmatch(r"\d+(?:\s*[-–~]\s*\d+)?", text) else text


def observed_exercise_name(item: dict[str, Any]) -> str:
    name = item.get("exercise_name") or item.get("exercise_id")
    if name:
        return str(name)
    code = item.get("vendor_exercise_code")
    return f"动作代码 {code}（名称未确认）" if code is not None else "动作名称未确认"


def observed_strength_summary(items: list[dict[str, Any]]) -> str:
    blocks: list[tuple[str, int]] = []
    for item in items:
        name = observed_exercise_name(item)
        if blocks and blocks[-1][0] == name:
            blocks[-1] = (name, blocks[-1][1] + 1)
        else:
            blocks.append((name, 1))
    return "、".join(f"{name} {count} 组" for name, count in blocks)


def clock_text(value: Any) -> str | None:
    if not value:
        return None
    text = str(value)
    return text[:5]


def baseline_text(deviation: dict[str, Any] | None, *, noun: str = "个人基线") -> str:
    if not isinstance(deviation, dict):
        return "尚无足够的同源个人参照，暂不比较"
    value = deviation.get("percent")
    direction = deviation.get("direction")
    reference = deviation.get("baseline_reference")
    details = []
    if isinstance(reference, (int, float)) and not isinstance(reference, bool):
        unit = deviation.get("unit")
        shown = minutes_text(reference) if unit == "min" else number(reference)
        unit_label = {"ms": "毫秒", "bpm": "次/分钟", "brpm": "次/分钟", "km": "公里", "kcal": "千卡", "steps": "步"}.get(unit, "")
        window = deviation.get("baseline_window_days")
        prefix = f"近 {window} 日" if window else "近期"
        details.append(f"{prefix}{noun}约 {shown}{(' ' + unit_label) if unit_label else ''}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        details.append(f"较{noun} {float(value):+.1f}%")
    else:
        labels = {"above": "高于", "below": "低于", "near": "接近"}
        if direction in labels:
            details.append(f"{labels[direction]}{noun}")
    return "，".join(details) if details else "尚无足够的同源个人参照，暂不比较"


def metric_label(metric: str | None, *, overnight: bool = False) -> str:
    labels = {
        "sleep_hrv": "睡眠 HRV",
        "hrv_rmssd": "HRV（RMSSD）",
        "hrv_sdnn": "HRV（SDNN）",
        "steps": "步数",
        "distance": "活动距离",
        "distance_km": "活动距离",
        "active_minutes": "活动时长",
        "calories": "热量记录",
        "heart_rate": "心率记录",
        "stress": "压力记录",
        "resting_hr": "静息心率",
        "sleep_rhr": "睡眠静息心率",
        "nocturnal_heart_rate": "夜间心率",
        "respiratory_rate": "呼吸频率",
    }
    label = labels.get(metric or "", "HRV" if metric is None else "其他观测")
    # RMSSD/SDNN may be all-day streams; only an explicitly selected sleep_hrv
    # value is named as a sleep signal in the user-facing report.
    return label


def coverage_text(status: Any, record_days: Any, unknown_days: Any, period_days: int) -> str:
    record = number(record_days, 0)
    unknown = number(unknown_days, 0)
    if status == "COMPLETE" and record is not None:
        return f"训练记录覆盖完整（{record}/{period_days} 天）。"
    if status == "PARTIAL" and record is not None and unknown is not None:
        return f"训练记录已核实 {record}/{period_days} 天，{unknown} 天未核实。"
    return "训练记录覆盖尚未核实。"


def timestamp_text(value: Any, zone: str | None = None, *, short: bool = False) -> str:
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        target = ZoneInfo(zone) if zone else local_timezone()
        return parsed.astimezone(target).strftime("%m-%d %H:%M" if short else "%Y-%m-%d %H:%M %z")
    except (ValueError, TypeError, ZoneInfoNotFoundError):
        return "时间未确认"


def as_of_line(context: dict[str, Any]) -> str | None:
    value = context.get("as_of")
    if not value:
        return None
    shown = timestamp_text(value, context.get("timezone"))
    suffix = "；当日记录仍可能更新" if context.get("target_day_complete") is False else ""
    return f"数据截至 {shown}{suffix}。"


def running_class_label(code: str) -> str:
    from .running import CLASSIFICATION_LABELS

    return CLASSIFICATION_LABELS.get(code, "课型未确认")


def energy_label(role: str | None) -> str:
    return {
        "daily_total": "全天总消耗（设备估算）",
        "activity": "活动热量（设备估算）",
        "workout": "本次训练估算热量",
        "unspecified": "设备估算热量（统计范围待确认）",
    }.get(role or "unspecified", "设备估算热量（统计范围待确认）")


def evening_energy_lines(energy: list[dict]) -> list[str]:
    """Pair only the two unclassified Zepp account estimates for this activity day."""
    lines, daily, fused = [], [], []
    for item in energy:
        role, value = item.get("role"), item.get("value")
        if role == "workout" or not isinstance(value, (int, float)) or isinstance(value, bool) or not isfinite(value):
            continue
        shown = value_with_unit(value, item.get("unit"))
        if not shown:
            continue
        source = item.get("provenance") or {}
        if (role == "unspecified" and item.get("metric") == "calories" and item.get("unit") == "kcal"
                and source.get("source") == "zepp" and not source.get("device_id")):
            origin = source.get("source_scope"), item.get("source_field")
            if origin == ("user_summary", "totalCalories"):
                daily.append((len(lines), value, shown))
            elif origin == ("user_fused", "activity.calories"):
                fused.append((len(lines), value, shown))
        lines.append(f"{energy_label(role)} {shown}")

    if len(daily) == len(fused) == 1:
        i, daily_value, summary = daily[0]
        j, fused_value, activity = fused[0]
        if daily_value == fused_value:
            detail = f"{summary}（Zepp 日汇总与融合记录一致）"
        else:
            if summary == activity:  # Preserve differences hidden by ordinary display rounding.
                summary, activity = f"{daily_value:,} 千卡", f"{fused_value:,} 千卡"
            detail = f"Zepp 日汇总 {summary}，融合记录 {activity}，两者不相加"
        lines[min(i, j)] = f"{energy_label('unspecified')} {detail}"
        del lines[max(i, j)]
    return lines
