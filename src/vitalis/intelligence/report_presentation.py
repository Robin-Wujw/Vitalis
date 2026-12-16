"""Pure projections for user-facing report presentation fields.

The functions here copy already-qualified profile values. They do not calculate
health scores, trends, prescriptions, or inferred exercise progress.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date, datetime
from math import isfinite
from typing import Any, Literal

from .localization import ACTION_LABELS, DRIVER_LABELS
from .period_activity import comparison_gate
from .readiness import DISPLAY_NORM, readiness_label
from .report_formatting import (
    date_text,
    duration_range_text,
    energy_label,
    evening_energy_lines,
    metric_label,
    minutes_precise_text,
    minutes_text,
    number,
    payload_of,
    timestamp_text,
    unique,
    value_with_unit,
)
from .report_recorded_context import recorded_context_sections
from .report_review import daytime_review, previous_night_value, review_sections
from .report_summary import (
    BODY_EVENTS,
    body_notice_metrics,
    current_body_notice,
    current_body_signals,
    exercise_replaced,
    morning_hrv_contrast,
    restricted_training,
)
from .strength import MUSCLE_LABELS

_INTERNAL_REFERENCE_WINDOW = re.compile(r"(?:近\s*4\s*周|(?:28|60|90)\s*[日天])")


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _integer(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _date_value(value: Any) -> str | None:
    parsed = _date(value)
    return parsed.isoformat() if parsed else None


def _same_day(value: Any, target: Any) -> bool:
    left, right = _date(value), _date(target)
    return left is not None and left == right


def _canonical(value: Any) -> str:
    return "".join(str(value or "").casefold().split()).replace("_", "")


def _context(payload: dict[str, Any]) -> dict[str, Any]:
    context = payload.get("report_context")
    return context if isinstance(context, dict) else {}


def _as_of(payload: dict[str, Any]) -> Any:
    return _context(payload).get("as_of")


def _reference_period(payload: dict[str, Any]) -> tuple[str | None, str | None]:
    """Read reference dates already resolved by the period engine."""
    context = _context(payload)
    candidates = [
        context.get("reference_period"),
        {
            "start": context.get("reference_period_start") or context.get("reference_start"),
            "end": context.get("reference_period_end") or context.get("reference_end"),
        },
    ]
    for reference in candidates:
        if not isinstance(reference, dict):
            continue
        start, end = reference.get("start"), reference.get("end")
        if _date(start) and _date(end):
            return _date_value(start), _date_value(end)
    return None, None


def _deviation_comparison(
    deviation: Any,
    payload: dict[str, Any],
    *,
    allow: bool = True,
) -> dict[str, Any] | None:
    """Project existing baseline fields without deriving a deviation."""
    if not allow or not isinstance(deviation, dict):
        return None
    reference = _number(deviation.get("baseline_reference"))
    change = _number(deviation.get("percent"))
    if reference is None and change is None:
        return None
    window = _integer(deviation.get("baseline_window_days"))
    start, end = _reference_period(payload)
    return {
        # Daily readers do not need the implementation window in the label;
        # retain the qualified value for API/audit consumers.
        "label": "个人参照",
        "reference_value": reference,
        "change_percent": change,
        "direction": deviation.get("direction"),
        "baseline_window_days": window,
        "reference_period_start": start,
        "reference_period_end": end,
    }


def _period_comparison(
    payload: dict[str, Any],
    reference_value: Any,
    change_percent: Any,
    *,
    eligible: bool = True,
) -> dict[str, Any] | None:
    """Project an existing eligible period comparison with explicit dates."""
    reference = _number(reference_value)
    change = _number(change_percent)
    if not eligible or reference is None or change is None:
        return None
    start, end = _reference_period(payload)
    if not start or not end:
        return None
    return {
        "label": "上期",
        "reference_value": reference,
        "change_percent": change,
        "reference_period_start": start,
        "reference_period_end": end,
    }


# Amounts read as more/less; rates and scores as higher/lower.
_AMOUNT_METRICS = {"sleep", "steps", "distance", "active_minutes", "strength", "running", "training"}
JUDGEMENT_PREFIXES = ("正常：", "偏高：", "偏低：", "偏多：", "偏少：", "无法判断：")


def _metric_judgement(key: str, comparison: dict[str, Any] | None) -> str | None:
    """One plain verdict with its basis, from the saved comparison direction only.

    The direction comes from the baseline engine (robust z beyond 0.75); no
    percentage threshold here turns into advice.
    """
    if not isinstance(comparison, dict):
        return None
    reference = _number(comparison.get("reference_value"))
    direction = str(comparison.get("direction") or "").lower()
    if not direction and str(comparison.get("label") or "") != "个人参照":
        return None
    if reference is None or direction not in {"above", "below", "near"}:
        return "无法判断：近期个人参照还不够。"
    if direction == "near":
        return "正常：在你近期的个人范围内。"
    amount = key in _AMOUNT_METRICS
    if direction == "above":
        return f"{'偏多' if amount else '偏高'}：超出你近期的个人范围。"
    return f"{'偏少' if amount else '偏低'}：低于你近期的个人范围。"


def _metric(
    key: str,
    label: str,
    value: Any,
    unit: str,
    *,
    digits: int = 0,
    comparison: dict[str, Any] | None = None,
    detail: str | None = None,
    gap: str | None = None,
) -> dict[str, Any]:
    judgement = _metric_judgement(key, comparison)
    if judgement:
        detail = f"{detail}；{judgement}" if detail else judgement
    return {
        "key": key,
        "label": label,
        "value": _number(value),
        "unit": unit,
        "digits": max(0, min(int(digits), 2)),
        "comparison": comparison,
        "detail": detail,
        "gap": gap,
    }


def _valid_metric(metric: dict[str, Any]) -> bool:
    return metric.get("value") is not None or bool(metric.get("gap"))


def _qualified_hrv(hrv: dict[str, Any]) -> bool:
    value = _number(hrv.get("value_ms"))
    if value is None or value <= 0:
        return False
    status = str(hrv.get("status") or "")
    if status and status not in {"AVAILABLE", "available"}:
        return False
    return (
        hrv.get("corroboration_status") not in {"conflicting", "insufficient"}
        and not bool(hrv.get("corroboration_affects_decision"))
    )


def _strength_sessions(training: dict[str, Any]) -> list[dict[str, Any]]:
    strength = training.get("strength") or {}
    if not isinstance(strength, dict):
        return []
    return [item for item in strength.get("recent_sessions") or [] if isinstance(item, dict)]


def _daily_strength_duration(training: dict[str, Any], target: Any) -> tuple[float | None, int]:
    direct = _number(training.get("strength_duration_minutes"))
    if direct is not None:
        return direct, _integer(training.get("strength_sessions")) or 0
    sessions = [item for item in _strength_sessions(training) if _same_day(item.get("date"), target)]
    durations = [_number(item.get("duration_minutes")) for item in sessions]
    known = [value for value in durations if value is not None and value >= 0]
    return (sum(known) if known and len(known) == len(durations) else None, len(sessions))


def _metric_deviation(metric: Any) -> dict[str, Any] | None:
    if not isinstance(metric, dict):
        return None
    deviation = metric.get("deviation")
    return deviation if isinstance(deviation, dict) else None


def _wake_charge_text(recovery: dict[str, Any]) -> str | None:
    """Zepp Hybrid Charge on waking against the user's own 60-day range."""
    value = _number(recovery.get("wake_charge"))
    if value is None:
        return None
    reference = _number(recovery.get("wake_charge_reference"))
    low, high = _number(recovery.get("wake_charge_low")), _number(recovery.get("wake_charge_high"))
    if reference is None or low is None or high is None:
        return f"Zepp 晨起 Charge {value:.0f}"
    state = "偏低" if value < low else "偏高" if value > high else "正常"
    return f"Zepp 晨起 Charge {value:.0f}（你平时 {reference:.0f}，{state}）"


def _readiness_detail(payload: dict, recovery: dict, score: int, charge: str | None) -> str:
    confidence = recovery.get("readiness_confidence")
    norm = f"{DISPLAY_NORM} 是你的平常水平"
    if restricted_training(payload):
        lead = f"{norm}，训练以今天的限制为准"
    elif confidence in {"LOW", "NONE"} or "HRV_UNUSUAL_HIGH" in current_body_signals(payload):
        lead = norm
    else:
        lead = f"{readiness_label(score)}（{norm}）"
    parts = [lead]
    coverage = {"LOW": "依据有限", "MODERATE": "部分指标可用", "HIGH": "依据较完整", "NONE": "依据不足"}
    if confidence in coverage:
        parts.append(coverage[confidence])
    labels = {"hrv": "HRV", "rhr": "静息心率", "sleep": "睡眠", "load": "训练负荷"}
    missing = [labels[key] for key in recovery.get("readiness_missing_components") or [] if key in labels]
    if missing:
        parts.append("未计入" + (" " if missing[0] == "HRV" else "") + "、".join(missing))
    factors = [str(item) for item in recovery.get("readiness_factors") or [] if item]
    if morning_hrv_contrast(payload):
        factors = [item for item in factors if not item.startswith("HRV 7 天均值")]
    parts.extend(factors[:3])
    if charge:
        parts.append(charge)
    return "；".join(parts)


def _evening_goal(payload: dict, key: str, unit: str) -> dict | None:
    """Only show progress already paired by the recorded-context analyzer."""
    context = (payload.get("features") or {}).get("recorded_context") or {}
    candidates = []
    for item in context.get("goals") or []:
        if item.get("metric") != key or item.get("unit") != unit or not _same_day(item.get("latest_day"), payload.get("date")):
            continue
        target, actual = _number(item.get("latest_value")), _number(item.get("actual_value"))
        if target is None or actual is None or not isfinite(target) or not isfinite(actual) or target <= 0 or actual < 0:
            continue
        sources = (item.get("provenance") or {}, item.get("actual_provenance") or {})
        if any(p.get("source") != "zepp" or p.get("source_scope") not in {"user_fused", "user_summary"} for p in sources):
            continue
        candidates.append(item)
    return candidates[0] if len(candidates) == 1 else None


def _daily_metrics(payload: dict[str, Any], *, kind: str, facts_only: bool = False) -> list[dict[str, Any]]:
    features = payload.get("features") or {}
    sleep = features.get("sleep") or {}
    hrv = features.get("hrv") or {}
    activity = features.get("activity") or {}
    training = features.get("training") or {}
    target = payload.get("date")
    output: list[dict[str, Any]] = []

    if kind != "evening":
        sleep_value = _number(sleep.get("duration_minutes"))
        detail = None
        if sleep_value is not None:
            parts = []
            if sleep.get("bedtime"):
                parts.append(f"入睡 {str(sleep['bedtime'])[:5]}")
            if sleep.get("wake_time"):
                parts.append(f"醒来 {str(sleep['wake_time'])[:5]}")
            detail = "；".join(parts) or None
        output.append(_metric(
            "sleep", "睡眠时长", sleep_value, "min", digits=0,
            comparison=_deviation_comparison(sleep.get("duration_deviation"), payload) if sleep_value is not None else None,
            detail=detail,
            gap=None if sleep_value is not None else "昨晚睡眠记录尚未同步。",
        ))
        if (
            "SLEEP_SHORT_DURATION" in ((features.get("recovery") or {}).get("negative_signals") or [])
            or "SLEEP_SHORT_STREAK" in ((payload.get("decision") or {}).get("drivers") or [])
        ):
            output[0]["detail"] = detail

    if kind == "morning":
        recovery = {} if facts_only else features.get("recovery") or {}
        score = _integer(recovery.get("readiness_score"))
        charge = _wake_charge_text(recovery)
        if score is not None:
            output.insert(0, _metric(
                "readiness", "准备度", score, "score", digits=0,
                detail=_readiness_detail(payload, recovery, score, charge),
            ))
        elif charge:
            output.insert(0, _metric(
                "wake_charge", "Zepp 晨起 Charge", recovery.get("wake_charge"), "score", digits=0,
                detail=charge.split("（", 1)[1].rstrip("）") if "（" in charge else None,
            ))
        course = recovery.get("overnight_change") or {}
        newly_adverse = course.get("newly_adverse") or []
        rhr = _number(hrv.get("rhr_bpm"))
        if rhr is not None:
            previous = None
            if "静息心率偏高" in newly_adverse and hrv.get("rhr_metric") == "sleep_rhr":
                previous = previous_night_value(course, "resting_hr", "sleep_rhr", "bpm", rhr)
            output.append(_metric(
                "rhr", "静息心率", rhr, "bpm", digits=0,
                comparison=_deviation_comparison(hrv.get("rhr_deviation"), payload),
                detail=f"前一晚 {number(previous)} 次/分" if previous is not None else None,
            ))
        if _qualified_hrv(hrv):
            preferred_label = hrv.get("preferred_device_label")
            comparison = _deviation_comparison(hrv.get("deviation"), payload)
            if comparison and "HRV_UNUSUAL_HIGH" in current_body_signals(payload):
                comparison["neutral_display"] = True
            detail = preferred_label if preferred_label != "Zepp 厂商汇总" else None
            if "HRV偏低" in newly_adverse and hrv.get("preferred_metric") == "sleep_hrv":
                previous = previous_night_value(course, "hrv", "sleep_hrv", "ms", hrv["value_ms"])
                if previous is not None:
                    detail = "；".join(unique([detail, f"前一晚 {number(previous)} 毫秒"]))
            output.append(_metric(
                "hrv", "HRV", hrv.get("value_ms"), "ms", digits=0,
                comparison=comparison,
                detail=detail,
            ))
        if len(output) < 3:
            vitals = features.get("overnight_vitals") or {}
            oxygen = vitals.get("oxygen") or {}
            if oxygen.get("status") == "AVAILABLE" and _number(oxygen.get("median_percent")) is not None:
                output.append(_metric("oxygen", "夜间血氧中位数", oxygen["median_percent"], "%", digits=0))
        return output[:4]

    steps = activity.get("steps") if isinstance(activity, dict) else None
    steps_value = _number(steps.get("value")) if isinstance(steps, dict) else None
    day_complete = bool(_context(payload).get("target_day_complete", True))
    steps_comparison = _deviation_comparison(
        _metric_deviation(steps), payload, allow=day_complete,
    )
    if steps_value is not None:
        detail = None if day_complete else "今天还没过完，暂不和平时比较。"
        if kind == "evening":
            if not day_complete:
                detail = "已同步步数，后续可能更新。"
            goal = _evening_goal(payload, "step_goal", "steps")
            if goal and goal["actual_value"] == steps_value:
                detail = f"Zepp 当日目标 {number(goal['latest_value'], 0)} 步"
                if not day_complete:
                    detail += " · 已同步步数可能更新"
        output.append(_metric(
            "steps", "步数", steps_value, "steps", digits=0,
            comparison=steps_comparison,
            # A partial day is never compared with full days.
            detail=detail,
        ))
    strength_duration, session_count = _daily_strength_duration(training, target)
    if strength_duration is not None:
        output.append(_metric(
            "strength_duration", "力量训练时长", strength_duration, "min", digits=0,
            detail=f"{session_count} 场" if session_count else None,
        ))
    return output[:3]


def _period_activity_metric(activity: dict[str, Any], name: str) -> dict[str, Any] | None:
    for item in activity.get("metrics") or []:
        if isinstance(item, dict) and item.get("metric") == name:
            return item
    return None


def _period_days(payload: dict[str, Any], period: str) -> int:
    start, end = _date(payload.get("period_start")), _date(payload.get("period_end"))
    if start and end:
        return (end - start).days + 1
    return 7 if period == "weekly" else 28


def _reference_days(payload: dict[str, Any]) -> int:
    start, end = _reference_period(payload)
    if start and end:
        return (_date(end) - _date(start)).days + 1
    return 0


def _gate(days: int, payload: dict[str, Any]) -> int:
    if days < 1:
        return 0
    return comparison_gate(days, _context(payload).get("period_mode"))


def _period_sleep_metric(payload: dict[str, Any], facts: dict[str, Any], period: str) -> dict[str, Any]:
    sleep = facts.get("sleep") or {}
    value = _number(sleep.get("average_minutes"))
    previous = _number(sleep.get("previous_average_minutes"))
    change = _number(sleep.get("change_percent"))
    current_days = _integer(sleep.get("available_days"))
    period_days = _period_days(payload, period)
    current_gate, previous_gate = _gate(period_days, payload), _gate(_reference_days(payload), payload)
    eligible = (
        current_days is not None and current_days >= current_gate
        and _integer(sleep.get("previous_available_days")) is not None
        and previous_gate > 0
        and _integer(sleep.get("previous_available_days")) >= previous_gate
    )
    gap = None
    if value is None:
        gap = "本期没有可用睡眠平均值。"
    elif current_days is not None and current_days < current_gate:
        gap = f"本期睡眠仅有 {current_days}/{period_days} 晚，未达到趋势比较门槛。"
    return _metric(
        "sleep_average", "平均睡眠", value, "min", digits=0,
        comparison=_period_comparison(payload, previous, change, eligible=eligible),
        gap=gap,
    )


def _period_metrics(payload: dict[str, Any], period: str) -> list[dict[str, Any]]:
    facts = payload.get("facts") or {}
    activity = facts.get("activity") or {}
    training = facts.get("training") or {}
    output = [_period_sleep_metric(payload, facts, period)]
    current_gate = _gate(_period_days(payload, period), payload)
    previous_gate = _gate(_reference_days(payload), payload)

    steps_item = _period_activity_metric(activity, "steps")
    if steps_item is not None:
        steps_value = _number(steps_item.get("average"))
        previous = _number(steps_item.get("previous_average"))
        change = _number(steps_item.get("change_percent"))
        complete = _integer(steps_item.get("complete_days"))
        previous_complete = _integer(steps_item.get("previous_complete_days"))
        limitations = " ".join(str(item) for item in steps_item.get("limitations") or [])
        eligible = (
            complete is not None and complete >= current_gate
            and previous_complete is not None and previous_gate > 0
            and previous_complete >= previous_gate
            and "来源不同" not in limitations
        )
        output.append(_metric(
            "steps_average", "平均步数", steps_value, "steps/day", digits=0,
            comparison=_period_comparison(payload, previous, change, eligible=eligible),
            gap=None if steps_value is not None else "本期没有可用步数平均值。",
        ))
    else:
        steps_value = _number(activity.get("average_steps"))
        if steps_value is not None:
            available = _integer(activity.get("available_days"))
            previous_available = _integer(activity.get("previous_available_days"))
            eligible = (
                available is not None and available >= current_gate
                and previous_available is not None and previous_gate > 0
                and previous_available >= previous_gate
            )
            output.append(_metric(
                "steps_average", "平均步数", steps_value, "steps/day", digits=0,
                comparison=_period_comparison(
                    payload, activity.get("previous_average_steps"),
                    activity.get("steps_change_percent"), eligible=eligible,
                ),
            ))
        else:
            active_item = _period_activity_metric(activity, "active_minutes")
            active_value = _number(active_item.get("average")) if active_item else _number(activity.get("active_minutes"))
            if active_value is not None:
                complete = _integer(active_item.get("complete_days")) if active_item else None
                previous_complete = _integer(active_item.get("previous_complete_days")) if active_item else None
                eligible = (
                    complete is not None and complete >= current_gate
                    and previous_complete is not None and previous_gate > 0
                    and previous_complete >= previous_gate
                )
                output.append(_metric(
                    "activity_average", "平均活动时长", active_value, "min", digits=0,
                    comparison=_period_comparison(
                        payload,
                        active_item.get("previous_average") if active_item else None,
                        active_item.get("change_percent") if active_item else None,
                        eligible=eligible,
                    ),
                ))

    strength_sessions = _number(training.get("strength_sessions"))
    if strength_sessions is not None:
        eligible = training.get("strength_sessions_comparison_eligible") is True
        output.append(_metric(
            "strength_frequency", "力量训练频次", strength_sessions, "sessions", digits=0,
            comparison=_period_comparison(
                payload, training.get("previous_strength_sessions"),
                training.get("strength_sessions_change_percent"), eligible=eligible,
            ),
        ))
    return [item for item in output if _valid_metric(item)][:3]


def _workout_key(item: dict[str, Any]) -> tuple[str, str] | None:
    source, workout_id = item.get("source"), item.get("workout_id")
    if source in (None, "") or workout_id in (None, ""):
        return None
    return str(source), str(workout_id)


def _workout_title(item: dict[str, Any]) -> str:
    return str(item.get("sport_mode_label") or item.get("type_label") or item.get("title") or "训练")


def _pace_text(value: Any) -> str | None:
    numeric = _number(value)
    if numeric is None or numeric < 0:
        return None
    total = int(numeric)
    return f"{total // 60}:{total % 60:02d}/公里"


def _running_facts(session: dict[str, Any]) -> list[str]:
    facts = []
    for key, label, unit, digits in (("moving_duration_minutes", "实际运动", "分钟", 1), ("distance_km", "距离", "公里", 2)):
        if key == "moving_duration_minutes":
            shown = minutes_precise_text(session.get(key))
            if shown is not None:
                facts.append(f"{label} {shown}")
        else:
            shown = number(session.get(key), digits)
            if shown is not None:
                facts.append(f"{label} {shown} {unit}")
    pace = _pace_text(session.get("average_pace_seconds_per_km"))
    if pace:
        label = {"moving": "运动配速", "elapsed": "全程平均配速（含暂停）", "sample_median": "采样速度折算配速"}.get(session.get("pace_basis"), "平均配速")
        facts.append(f"{label} {pace}")
    if (paused := number(session.get("pause_duration_seconds"))) is not None:
        facts.append(f"暂停 {paused} 秒")
    for key, label in (("average_heart_rate_bpm", "平均心率"), ("maximum_heart_rate_bpm", "最高心率")):
        shown = number(session.get(key), 0)
        if shown is not None:
            facts.append(f"{label} {shown} 次/分钟")
    return facts


def _generic_facts(workout: dict[str, Any]) -> list[str]:
    facts = []
    strength = workout.get("training_family") == "strength"
    for key, label in (("elapsed_time_seconds", "全程时间"), ("moving_time_seconds", "运动时间"),
                       ("paused_time_seconds", "暂停")):
        if workout.get("type") == "running" and key != "elapsed_time_seconds":
            continue
        format_as_minutes_seconds = True
        if format_as_minutes_seconds:
            if strength:
                label = {"moving_time_seconds": "运动计时（含组间休息）",
                         "paused_time_seconds": "计时暂停（不含组间休息）"}.get(key, label)
            if (shown := _workout_seconds(workout.get(key))) is not None:
                facts.append(f"{label} {shown}")
        elif (shown := number(workout.get(key))) is not None:
            facts.append(f"{label} {shown} 秒")
    if strength and isinstance(rest := workout.get("rest_between_sets"), dict):
        if (shown := _workout_seconds(rest.get("value"))) is not None:
            facts.append(f"组间休息 {shown}")
    effort = workout.get("session_rpe") or {}
    if isinstance(effort, dict) and (rating := number(effort.get("value"))) is not None:
        source = (
            f"{'Zepp' if effort.get('source') == 'zepp' else effort.get('source', '设备')} 记录"
            if effort.get("source_scope") == "workout_summary" else "你的反馈"
        )
        facts.append(f"主观用力 RPE {rating}/10（{source}；越高越吃力）")
    shown = number(workout.get("distance_km"), 2)
    if shown is not None and workout.get("training_family") != "strength":
        facts.append(f"距离 {shown} 公里")
    for key, label in (("heart_rate_avg_bpm", "平均心率"), ("heart_rate_max_bpm", "最高心率")):
        shown = number(workout.get(key), 0)
        if shown is not None:
            facts.append(f"{label} {shown} 次/分钟")
    calories = number(workout.get("calories_kcal"))
    if calories is not None:
        facts.append(f"本次训练估算热量 {calories} 千卡")
    return facts


def _workout_seconds(value: Any) -> str | None:
    """Format saved seconds with hour carry and one decimal when needed."""
    if (numeric := _number(value)) is None or not isfinite(numeric) or numeric < 0:
        return None
    ticks = round(numeric * 10)
    total_minutes, remaining = divmod(ticks, 600)
    hours, minutes = divmod(total_minutes, 60)
    seconds = f"{remaining / 10:g} 秒"
    if hours:
        return f"{hours} 小时 {minutes} 分 {seconds}"
    return f"{minutes} 分 {seconds}"


def _set_from_item(item: dict[str, Any], order: int) -> dict[str, Any]:
    repetitions = _integer(item.get("repetitions"))
    weight_value = _number(item.get("weight_value"))
    weight_unit = item.get("weight_unit")
    if weight_value is None:
        weight_value = _number(item.get("weight_kg"))
        weight_unit = "kg" if weight_value is not None else None
    return {
        "order": _integer(item.get("order")) or order,
        "repetitions": repetitions,
        "weight_value": weight_value,
        "weight_unit": str(weight_unit) if weight_unit not in (None, "") else None,
        "weight_basis": item.get("weight_basis"),
        "duration_seconds": _integer(item.get("duration_seconds")),
        "rest_seconds": _integer(item.get("rest_seconds")),
    }


def _exercise_name(item: dict[str, Any]) -> str:
    value = item.get("exercise_name") or item.get("exercise_id")
    if value not in (None, ""):
        return str(value)
    code = item.get("vendor_exercise_code")
    return f"动作代码 {code}（名称未确认）" if code is not None else "动作名称未确认"


def _exercise_identity(item: dict[str, Any]) -> str:
    return _canonical(item.get("exercise_id") or item.get("exercise_name") or item.get("vendor_exercise_code"))


def _expanded_sets(item: dict[str, Any]) -> list[dict[str, Any]]:
    explicit_sets = item.get("sets")
    if isinstance(explicit_sets, list):
        return [_set_from_item(row, index) for index, row in enumerate(explicit_sets, 1) if isinstance(row, dict)]
    count = _integer(explicit_sets) or 1
    return [_set_from_item(item, index) for index in range(1, max(count, 1) + 1)]


def _exercise_comparison(group: dict[str, Any], comparisons: list[dict[str, Any]]) -> tuple[str | None, str | None]:
    for item in comparisons:
        if not isinstance(item, dict) or item.get("comparable") is not True:
            continue
        identity = _canonical(item.get("exercise_id") or item.get("exercise_name") or item.get("name"))
        if identity and identity != group.get("_identity"):
            continue
        delta = _number(item.get("delta_total_repetitions"))
        reference_date = _date_value(item.get("reference_workout_date"))
        if delta in (None, 0) or not reference_date:
            continue
        count = item.get("set_count")
        if count is not None and count != len(group["sets"]):
            continue
        repetitions = item.get("current_repetitions")
        if repetitions is not None and repetitions != [row.get("repetitions") for row in group["sets"]]:
            continue
        direction = "增加" if delta > 0 else "减少"
        return f"同样重量和组数下，总次数{direction} {number(abs(delta), 0)} 次。", reference_date
    return None, None


def _exercise_groups(items: list[dict[str, Any]], comparisons: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        identity = _exercise_identity(item)
        if groups and groups[-1]["_identity"] == identity:
            groups[-1]["sets"].extend(_expanded_sets(item))
        else:
            groups.append({"_identity": identity, "name": _exercise_name(item), "exercise_id": item.get("exercise_id"), "sets": _expanded_sets(item)})
    output = []
    for group in groups:
        comparison, reference_date = _exercise_comparison(group, comparisons or [])
        output.append({"name": group["name"], "exercise_id": group.get("exercise_id"), "set_count": len(group["sets"]), "sets": group["sets"], "comparison": comparison, "reference_date": reference_date})
    return output


def _confirmed_and_vendor(exercises: list[dict[str, Any]]) -> list[dict[str, Any]]:
    confirmed = [item for item in exercises if item.get("source") == "user_confirmed"]
    if not confirmed:
        return exercises
    identities = {_exercise_identity(item) for item in confirmed}
    return [item for item in exercises if item.get("source") == "user_confirmed" or _exercise_identity(item) not in identities]


def _strength_exercises(session: dict[str, Any]) -> list[dict[str, Any]]:
    explicit = [item for item in session.get("explicit_exercises") or [] if isinstance(item, dict)]
    observed = [item for item in session.get("observed_sets") or [] if isinstance(item, dict)]
    if any(item.get("source") == "user_confirmed" for item in explicit) or not observed:
        return _exercise_groups(_confirmed_and_vendor(explicit), session.get("comparisons"))
    return _exercise_groups(observed, session.get("comparisons"))


def _strength_facts(session: dict[str, Any]) -> list[str]:
    facts = []
    sets = _integer(session.get("vendor_reported_sets"))
    if sets is not None:
        facts.append(f"设备记录组数 {sets} 组")
    for key, label in (("average_heart_rate_bpm", "平均心率"), ("maximum_heart_rate_bpm", "最高心率")):
        shown = number(session.get(key), 0)
        if shown is not None:
            facts.append(f"{label} {shown} 次/分钟")
    return facts


def _workout_projection(item: dict[str, Any], *, facts: list[str] | None = None, exercises: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    workout_date = _date_value(item.get("date"))
    if workout_date is None:
        return None
    return {"source": item.get("source"), "workout_id": item.get("workout_id"), "title": _workout_title(item), "date": workout_date, "started_at": item.get("started_at"), "duration_minutes": _number(item.get("duration_minutes")), "facts": unique(facts or []), "exercises": exercises or []}


def workout_recovery_lines(workout: dict) -> list[str]:
    lines = []
    for group in workout.get("heart_rate_recovery") or []:
        label, end = group.get("device_label"), group.get("end_bpm")
        if (group.get("source") != "zepp" or group.get("source_scope") != "device" or not label
                or not group.get("device_id") or group.get("unit") != "bpm"
                or group.get("status") not in {"AVAILABLE", "PARTIAL"} or _number(end) is None):
            continue
        changes = []
        for point in group.get("points") or []:
            drop, elapsed = _number(point.get("drop_bpm")), _number(point.get("elapsed_seconds"))
            minute = point.get("minute")
            if drop is None or elapsed is None or minute not in (1, 2, 3):
                continue
            timing = f"{minute} 分钟" if point.get("offset_seconds") == 0 else f"{number(elapsed)} 秒"
            change = "持平" if drop == 0 else f"{'下降' if drop > 0 else '上升'} {number(abs(drop))}"
            changes.append(f"{timing}后{change}")
        if changes:
            lines.append(f"运动后心率 · {label}｜末段 {number(end)} 次/分，" + "，".join(changes))
    return lines


def _training_projection(payload: dict[str, Any]) -> list[dict[str, Any]]:
    training = (payload.get("features") or {}).get("training") or {}
    target = payload.get("date")
    generic = [item for item in training.get("recent_workouts") or [] if isinstance(item, dict) and _same_day(item.get("date"), target)]
    running = [item for item in ((training.get("running") or {}).get("recent_sessions") or []) if isinstance(item, dict) and _same_day(item.get("date"), target)]
    strength = [item for item in ((training.get("strength") or {}).get("recent_sessions") or []) if isinstance(item, dict) and _same_day(item.get("date"), target)]
    specialists = running + strength
    by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in specialists:
        key = _workout_key(item)
        if key is not None:
            by_key.setdefault(key, []).append(item)
    output: list[dict[str, Any]] = []
    consumed: set[int] = set()
    for workout in generic:
        matched = None
        key = _workout_key(workout)
        if key is not None and len(by_key.get(key, [])) == 1:
            matched = by_key[key][0]
            consumed.add(id(matched))
        facts = _generic_facts(workout)
        exercises: list[dict[str, Any]] = []
        if matched is not None:
            if matched in running:
                facts.extend(_running_facts(matched))
            else:
                facts.extend(_strength_facts(matched))
                exercises = _strength_exercises(matched)
        projected = _workout_projection(workout, facts=facts, exercises=exercises)
        if projected is not None:
            projected["recovery_facts"] = workout_recovery_lines(workout)
            output.append(projected)
    for item in specialists:
        if id(item) in consumed:
            continue
        projected = dict(item)
        if item in running:
            projected["title"] = (item.get("classification_label") or "跑步专项") if item.get("confidence") in {"MODERATE", "HIGH"} else "跑步课型暂不确定"
            workout = _workout_projection(projected, facts=_running_facts(item))
        else:
            projected["title"] = item.get("focus_label") or "力量训练"
            workout = _workout_projection(projected, facts=_strength_facts(item), exercises=_strength_exercises(item))
        if workout is not None:
            output.append(workout)
    return output


def _strength_change_texts(payload: dict[str, Any]) -> tuple[list[str], list[str]]:
    findings, suggestions = [], []
    target = payload.get("date")
    training = (payload.get("features") or {}).get("training") or {}
    for session in _strength_sessions(training):
        if not _same_day(session.get("date"), target):
            continue
        for comparison in session.get("comparisons") or []:
            if not isinstance(comparison, dict) or comparison.get("comparable") is not True:
                continue
            delta = _number(comparison.get("delta_total_repetitions"))
            refdate = _date_value(comparison.get("reference_workout_date"))
            name = comparison.get("exercise_name") or comparison.get("exercise_id")
            if delta in (None, 0) or not refdate or not name:
                continue
            direction = "增加" if delta > 0 else "减少"
            amount = number(abs(delta), 0)
            findings.append(f"同样重量和组数下，{name}总次数较{refdate}{direction}{amount}次")
    if findings:
        suggestions.append("下次训练重点观察同样重量下的组次记录")
    return unique(findings), unique(suggestions)


def _findings(payload: dict[str, Any]) -> list[str]:
    return unique([str(item) for item in (payload.get("inferences") or {}).get("key_changes") or [] if item])[:4]


def _suggestions(payload: dict[str, Any]) -> list[str]:
    output = []
    coaching = []
    for item in (payload.get("actions") or {}).get("recommendations") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("code") or "") == "MONTHLY_INSUFFICIENT_DATA":
            continue
        action = item.get("action")
        if action:
            line = f"{item.get('title')}：{action}" if item.get("title") else str(action)
            if str(item.get("code") or "").startswith("WEEKLY_COACH_"):
                coaching.append(line)
            else:
                output.append(line)
    return unique(output)[:2] + unique(coaching)


def _period_alerts(payload: dict[str, Any]) -> list[str]:
    return unique([str(item["summary"]) for item in (payload.get("inferences") or {}).get("events") or [] if isinstance(item, dict) and str(item.get("severity") or "").upper() in {"HIGH", "CRITICAL"} and item.get("summary")])[:3]


def _daily_alerts(payload: dict[str, Any], *, facts_only: bool) -> list[str]:
    if facts_only:
        metadata = _context(payload).get("delivery_metadata") or {}
        return ["本次同步未完整完成，仅使用已保存的数据。"] if metadata.get("sync_degraded") else []
    notice = current_body_notice(payload)
    covered = body_notice_metrics(payload)
    # A persistent RHR event can cover more days than the combined notice.
    other = [
        str(item["summary"]) for item in payload.get("events") or []
        if isinstance(item, dict) and item.get("type") not in BODY_EVENTS
        and not (item.get("type") == "RECOVERY_SUPPRESSED" and len(covered) > 1)
        and not (item.get("type") == "RHR_ELEVATED" and "resting_hr" in covered and not item.get("start_date"))
        and item.get("lifecycle") != "RESOLVED" and item.get("summary")
    ]
    return unique(([notice] if notice else []) + other)[:3]


def _range_text(value: Any, unit: str) -> str | None:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    low, high = _number(value[0]), _number(value[1])
    if low is None or high is None:
        return None
    low_text, high_text = number(low), number(high)
    return f"{low_text if low_text == high_text else low_text + '–' + high_text} {unit}"


def _verified_safety_event(payload: dict[str, Any]) -> bool:
    safety_types = {"PAIN_OR_INJURY", "INJURY", "SAFETY_GATE", "SAFETY_EVENT"}
    return any(isinstance(event, dict) and event.get("lifecycle") != "RESOLVED" and str(event.get("type") or "").upper() in safety_types for event in payload.get("events") or [])


def morning_action_label(decision: dict[str, Any]) -> str:
    """A final rest or recovery session takes precedence over the earlier plan."""
    action = decision.get("action")
    primary = (decision.get("action_plan") or {}).get("primary_session") or {}
    if action in {"TRAIN_HARD", "TRAIN_NORMAL", "TRAIN_LIGHT"} and primary.get("session_type") in {"REST", "RECOVERY"}:
        return ACTION_LABELS[primary["session_type"]]
    return decision.get("action_label") or "暂不生成训练建议"


def _plan_suggestion(session: dict[str, Any], *, include_safety: bool) -> str | None:
    title = session.get("title") or session.get("session_type_label")
    if not title:
        return None
    parts = [str(title)]
    duration = duration_range_text(session.get("total_duration_minutes"))
    if duration:
        parts.append(duration)
    if session.get("intensity_label"):
        parts.append(str(session["intensity_label"]))
    if include_safety:
        parts.extend(str(stop) for stop in session.get("stop_conditions") or [] if stop)
    return " · ".join(parts)


def _daily_suggestions(payload: dict[str, Any]) -> list[str]:
    decision = payload.get("decision") or {}
    if decision.get("action") == "INSUFFICIENT_DATA":
        return []
    plan = decision.get("action_plan") or {}
    include_safety = plan.get("safety_status") == "LIMITED" or _verified_safety_event(payload)
    output = []
    if (_context(payload).get("delivery_metadata") or {}).get("retrospective"):
        return []
    keys = ("primary_session",) if exercise_replaced(decision) else ("primary_session", "optional_session")
    for key in keys:
        session = plan.get(key)
        if isinstance(session, dict):
            suggestion = _plan_suggestion(session, include_safety=include_safety)
            if suggestion:
                prefix = "主要安排" if key == "primary_session" else "可选安排"
                if key == "optional_session" and plan.get("session_relationship") == "ALTERNATIVE":
                    prefix = "替代选择（与主要安排二选一）"
                output.append(f"{prefix}：{suggestion}")
    primary = plan.get("primary_session") or {}
    muscles = [
        str(reason).rstrip("。") for reason in primary.get("personalization_reasons") or []
        if primary.get("session_type") == "STRENGTH" and str(reason).startswith(("今天适合练", "避开"))
    ]
    weekly = _weekly_load_lines(payload, morning=True)
    relationship = plan.get("session_relationship_label") if "optional_session" in keys and plan.get("optional_session") else None
    return (
        unique(output)[:2] + (["；".join(muscles)] if muscles else [])
        + ([str(relationship)] if relationship and plan.get("session_relationship") == "ADDITION" else [])
        + (["；".join(weekly[:2])] if weekly else [])
    )


def daily_coaching_sections(payload: Any) -> list[dict[str, Any]]:
    """Format saved session steps; no exercise, dose or recovery is inferred here."""
    raw = payload_of(payload)
    metadata = _context(raw).get("delivery_metadata") or {}
    if metadata.get("facts_only") or metadata.get("retrospective"):
        return []
    decision = raw.get("decision") or {}
    if exercise_replaced(decision):
        return []
    plan = decision.get("action_plan") or {}
    training = (raw.get("features") or {}).get("training") or {}
    weekly_reason = (training.get("weekly_load") or {}).get("reason")
    sections = []
    for key, label in (("primary_session", "主要安排"), ("optional_session", "可选安排")):
        session = plan.get(key) or {}
        if session.get("session_type") not in {"RUNNING", "STRENGTH"}:
            continue
        if key == "optional_session" and plan.get("session_relationship") == "ALTERNATIVE":
            label = "替代选择（二选一）"
        lines = [f"训练重点：{session['focus']}"] if session.get("focus") else []
        for step in session.get("steps") or []:
            parts = [str(step.get("name") or "训练步骤")]
            sets = _integer(step.get("sets"))
            if sets is not None:
                parts.append(f"{sets} 组")
            if step.get("repetitions"):
                parts.append(str(step["repetitions"]))
            duration = duration_range_text(step.get("duration_minutes"))
            if duration:
                parts.append(duration)
            rest = _range_text(step.get("rest_seconds"), "秒")
            if rest:
                parts.append(f"组间休息 {rest}")
            if step.get("intensity"):
                parts.append(str(step["intensity"]))
            parts.extend(str(item) for item in step.get("instructions") or [])
            lines.append(" · ".join(parts))
        reasons = [
            str(item) for item in session.get("personalization_reasons") or []
            if str(item) != weekly_reason
            and not _INTERNAL_REFERENCE_WINDOW.search(str(item))
            and not str(item).startswith(("今天适合练", "避开", "近 7 天跑步/力量"))
        ][:2]
        sections.append({
            "key": f"display_coaching_{key}", "title": f"{label}怎么练",
            "facts": lines, "interpretation": unique(reasons + list(session.get("progression") or [])),
            "limitations": list(session.get("stop_conditions") or []), "display": True,
        })
    return sections


def _weekly_load_lines(payload: dict[str, Any], *, morning: bool) -> list[str]:
    weekly = ((payload.get("features") or {}).get("training") or {}).get("weekly_load")
    if not isinstance(weekly, dict) or _number(weekly.get("target_load")) is None:
        return []
    # The final session already contains its duration after all limits. A weekly
    # estimate must never restore a longer run or tell the reader to catch up.
    progress = f"本周负荷目标 {number(weekly['target_load'], 0)}"
    if (done := number(weekly.get("done_load"), 0)) is not None:
        progress += f"，已完成 {done}"
        if (ratio := _number(weekly.get("progress_ratio"))) is not None:
            progress += f"（{ratio:.0%}）"
    lines = [progress]
    if not restricted_training(payload) and weekly.get("status") != "CATCH_UP":
        if weekly.get("status_label"):
            lines[0] += f"，{weekly['status_label']}"
        decision = payload.get("decision") or {}
        if morning and decision.get("action") in {"TRAIN_NORMAL", "TRAIN_HARD"}:
            if (target := number(weekly.get("today_target_load"), 0)) is not None:
                lines.append(f"今天的份额约 {target}")
        elif not morning and (remaining := _number(weekly.get("remaining_load"))):
            later_days = max(0, (_integer(weekly.get("days_left")) or 0) - 1)
            if later_days:
                lines.append(f"本周还剩 {number(remaining, 0)}，留给接下来的 {later_days} 天")
    if _number(weekly.get("acute_chronic_ratio")) is not None and weekly.get("load_tier_label"):
        lines.append(f"近 7 天对近 4 周负荷比 {weekly['acute_chronic_ratio']:.2f}（{weekly['load_tier_label']}）")
    return lines


def _recovery_conflict_finding(payload: dict[str, Any]) -> list[str]:
    hrv = (payload.get("features") or {}).get("hrv") or {}
    if hrv.get("corroboration_affects_decision") or hrv.get("corroboration_status") == "conflicting":
        return ["HRV 记录存在来源分歧，分别保留，不合并比较。"]
    return []


def _morning_findings(payload: dict[str, Any]) -> list[str]:
    decision = payload.get("decision") or {}
    return unique(_recovery_conflict_finding(payload) + [str(item) for item in decision.get("driver_labels") or [] if item])[:3]


def _pressure_display_section(payload: dict[str, Any], *, evening: bool) -> dict[str, Any] | None:
    activity = (payload.get("features") or {}).get("activity") or {}
    facts = []
    labels = {"stress": "平均压力评分", "stress_min": "最低压力评分", "stress_max": "最高压力评分", "stress_relaxed_pct": "放松区间", "stress_normal_pct": "正常区间", "stress_medium_pct": "中等压力区间", "stress_high_pct": "高压力区间"}
    for item in activity.get("stress_summary") or []:
        if not isinstance(item, dict) or item.get("metric") not in labels:
            continue
        shown = number(item.get("value"))
        if shown is not None:
            suffix = "%" if str(item.get("metric")).endswith("_pct") else ""
            facts.append(f"{labels[item['metric']]} {shown}{suffix}")
    limitations = []
    if not any(str(line).startswith("平均压力评分") for line in facts):
        stress = activity.get("stress") or {}
        average = number(stress.get("average"))
        if average is not None and stress.get("sample_count"):
            facts.append(f"已采样时段压力均值 {average}（设备参考值）")
            limitations.append("仅描述有记录的时段，不代表全天连续监测。")
            if stress.get("truncated"):
                limitations.append("压力采样未覆盖全部记录。")
    heart = activity.get("heart_rate") or {}
    if isinstance(heart, dict):
        average = number(heart.get("average"))
        if average is not None:
            facts.append(f"心率记录均值 {average} 次/分钟")
    if evening:
        context = _context(payload)
        clocks = []
        for metric, label in (("heart_rate", "心率"), ("stress", "压力")):
            stream = activity.get(metric) or {}
            if not stream.get("sample_count") or not stream.get("last_observed_at"):
                continue
            stamp = timestamp_text(stream["last_observed_at"], context.get("timezone"))
            if stamp.startswith(f"{date_text(payload.get('date'))} "):
                clocks.append(f"{label}采样至 {stamp[11:16]}")
        if clocks:
            facts.insert(0, " · ".join(clocks))
    if not facts:
        return None
    return {"key": "display_signals", "title": "日内记录", "facts": facts, "interpretation": [], "limitations": limitations, "display": True}


def _strength_next_advice(strength: dict[str, Any]) -> list[str]:
    """Project saved scheduling facts; keep dose/history audit in the snapshot."""
    labels = {'PUSH': '胸肩、三头肌', 'PULL': '背部、二头肌', 'LEGS': '腿臀'}
    candidates = strength.get('next_focus_candidates') or []
    if not candidates and strength.get('next_focus'):
        candidates = [strength['next_focus']]
    names = unique([labels[item] for item in candidates if item in labels])
    if not names:
        # The scheduler already records the actionable restriction when abstaining.
        return list(strength.get('next_focus_reasons') or [])[:1]
    suffix = '，择一' if len(names) > 1 else ''
    return ['下次力量建议：' + '或'.join(names) + suffix + '。']


def _review_advice(session: dict[str, Any]) -> list[str]:
    routine = {
        "先按已记录组数比较近期训练量；标记热身组可以进一步提高估算准确度。",
        "下次开始前明确本场目标类型、时长与强度，便于评价完成情况。",
    }
    return unique([str(item) for item in (session.get("evaluation") or {}).get("suggestions") or [] if item and item not in routine])


def _strength_review_restricted(session: dict[str, Any]) -> bool:
    soreness = _number(session.get("muscle_soreness"))
    rpe = _number(session.get("session_rpe"))
    return (soreness is not None and soreness >= 4) or (rpe is not None and rpe >= 9)


def _strength_display_section(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Expose qualified strength capacity without interpreting unknown vendor codes."""
    training = (payload.get("features") or {}).get("training") or {}
    target = payload.get("date")
    sessions = [
        item for item in _strength_sessions(training)
        if _same_day(item.get("date"), target)
    ]
    if not sessions:
        return None
    allow_progression = not restricted_training(payload) and not any(_strength_review_restricted(item) for item in sessions)
    facts: list[str] = []
    limitations: list[str] = []
    for session in sessions:
        for item in session.get("capacity_details") or []:
            name = item["exercise_name"]
            basis = {"per_hand": "单手记录重量", "total": "记录总重", "machine": "器械标称重量"}.get(item.get("weight_basis"), "已记录重量")
            line = f"{name}容量 {number(item['volume'])} kg·次（{basis}）"
            if _number(item.get('estimated_1rm')) is not None:
                line += f"；估算 1RM {number(item['estimated_1rm'])} kg（仅估算）"
            facts.append(line + '。')
        coverage = session.get('dose_coverage') or {}
        if coverage.get('recorded_sets'):
            facts.append(f"本次记录 {coverage['recorded_sets']} 组，以下按动作估算肌群训练量。")
            if coverage.get('volume_sets'):
                facts.append(f"其中 {coverage['volume_sets']} 组有明确重量容量。")
        for field in ('muscle_doses', 'reference_muscle_doses'):
            primary, secondary = [], []
            doses = sorted(session.get(field) or [], key=lambda d: -d.get('direct_sets', 0))
            for dose in doses:
                side = {'left': '左侧', 'right': '右侧', 'bilateral': '双侧'}.get(dose.get('side'), '')
                label = side + dose['muscle_group_label']
                if dose.get('direct_sets', 0) > 0:
                    primary.append(f"{label} {number(dose['direct_sets'])} 组")
                if dose.get('indirect_sets', 0) > 0:
                    secondary.append(f"{label} {number(dose['indirect_sets'])} 组")
            primary = unique(primary)
            secondary = unique(secondary)
            parts = []
            if primary:
                parts.append('本次主要练到' + '、'.join(primary))
            if secondary:
                parts.append('、'.join(secondary) + '辅助参与')
            if parts:
                source = 'Zepp 动作目录' if field == 'reference_muscle_doses' else '已记录动作'
                facts.append(f"根据{source}，" + '；'.join(parts) + '。')
                limitations.append('同一组可涉及多个肌群，各肌群组数不能相加作为总组数；实际刺激随动作和用力变化。')
        for load in session.get("muscle_load") or []:
            if not isinstance(load, dict) or load.get("qualified") is not True:
                continue
            label = load.get("muscle_group_label") or MUSCLE_LABELS.get(load.get("muscle_group"), load.get("muscle_group"))
            ratio = _number(load.get("short_long_ratio"))
            status = load.get("status_label")
            if label and ratio is not None and status:
                facts.append(f"{label}近期训练接触比 {ratio:.2f}（{status}）。")
        # Missing-detail and calculation diagnostics stay in the saved analysis.
        # Keep qualified capacity caveats above and actionable saved advice.
        if allow_progression or _strength_review_restricted(session):
            for suggestion in _review_advice(session):
                facts.append('建议：' + suggestion)
    strength = training.get('strength') or {}
    if not restricted_training(payload):
        facts.extend(_strength_next_advice(strength))
    if not facts and not limitations:
        return None
    return {
        "key": "display_strength_card", "title": "力量重点", "facts": unique(facts),
        "interpretation": [], "limitations": unique(limitations), "display": True,
    }


def _running_display_section(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Expose saved running analytics without inventing a new comparator."""
    training = (payload.get("features") or {}).get("training") or {}
    target = payload.get("date")
    sessions = [
        item for item in ((training.get("running") or {}).get("recent_sessions") or [])
        if isinstance(item, dict) and _same_day(item.get("date"), target)
    ]
    if not sessions:
        return None
    timed = [item for item in sessions if _number(item.get("duration_minutes")) is not None]
    if len(sessions) > 1 and len(timed) != len(sessions):
        return None
    session = max(timed, key=lambda item: item["duration_minutes"]) if timed else sessions[0]
    facts: list[str] = []
    drift = _number(session.get("cardiac_drift_percent"))
    if drift is not None:
        facts.append(f"跑步心率漂移 {drift:+.1f}%。")
    baseline = session.get("comparable_baseline")
    if isinstance(baseline, dict):
        current_pace = _pace_text(session.get("average_pace_seconds_per_km"))
        reference_pace = _pace_text(baseline.get("median_pace_seconds_per_km"))
        if current_pace and reference_pace:
            parts = ["相近距离的近期配速对照", f"当前 {current_pace}", f"对照中位 {reference_pace}"]
            # Retain intensity context; distance matching never implies equal HR.
            reference_hr = _number(baseline.get("median_heart_rate_bpm"))
            current_hr = _number(session.get("average_heart_rate_bpm"))
            if current_hr is not None and reference_hr is not None:
                parts.append(f"当前/对照平均心率 {number(current_hr, 0)} / {number(reference_hr, 0)} 次/分钟")
            facts.append("；".join(parts) + "。")
    if not restricted_training(payload):
        facts.extend('建议：' + item for item in _review_advice(session)[:1])
    if not facts:
        return None
    if len(sessions) > 1:
        duration = minutes_text(session.get("duration_minutes"))
        facts.insert(0, f"以下为当天最长一段跑步（{duration}）的分析。")
    return {
        "key": "display_running_card", "title": "跑步重点", "facts": unique(facts),
        "interpretation": [], "limitations": [], "display": True,
    }


def measured_metrics(metrics: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep observations, clock times and source labels when delivery loses its interpretation."""
    output = []
    for metric in metrics:
        if metric.get("key") in {"readiness", "wake_charge"}:
            continue
        detail = metric.get("detail")
        if isinstance(detail, str):
            detail = "；".join(
                part for part in detail.split("；") if not part.startswith((*JUDGEMENT_PREFIXES, "前一晚 "))
            ) or None
        output.append({**metric, "comparison": None, "detail": detail})
    return output


def daily_presentation(payload: Any, *, kind: Literal["daily", "morning", "evening"] = "daily", facts_only: bool = False) -> dict[str, Any]:
    raw = payload_of(payload)
    metrics = _daily_metrics(raw, kind=kind, facts_only=facts_only)
    if facts_only:
        metrics = measured_metrics(metrics)
    if kind == "morning":
        decision = {} if facts_only else raw.get("decision") or {}
        action_label = morning_action_label(decision)
        headline = "已记录昨夜事实，今天暂不生成训练安排" if facts_only or decision.get("action") == "INSUFFICIENT_DATA" else f"今天安排：{action_label}"
        # Yesterday's workouts are listed once, in the morning's observed-training section.
        return {"headline": headline, "as_of": _as_of(raw), "metrics": metrics, "findings": [] if facts_only else _morning_findings(raw), "training": [], "suggestions": [] if facts_only else _daily_suggestions(raw), "alerts": _daily_alerts(raw, facts_only=facts_only)}
    findings, suggestions = ([], []) if facts_only else _strength_change_texts(raw)
    training = _training_projection(raw)
    training_summary = next((item for item in (((raw.get("features") or {}).get("training") or {}).get("day_summaries") or []) if _same_day(item.get("date"), raw.get("date"))), None)
    if facts_only:
        for workout in training:
            workout["recovery_facts"] = []
            for exercise in workout.get("exercises") or []:
                exercise["comparison"] = None
                exercise["reference_date"] = None
    headline = "已记录训练与活动事实" if facts_only else ("今日训练与活动回顾" if training else "今日活动回顾")
    recovery = (raw.get("features") or {}).get("recovery") or {}
    if not facts_only and (recovery.get("daytime") or {}).get("summary"):
        headline = "今日状态与活动回顾"
    elif findings:
        for session in _strength_sessions((raw.get("features") or {}).get("training") or {}):
            if not _same_day(session.get("date"), raw.get("date")):
                continue
            change = next((item for item in session.get("comparisons") or [] if item.get("comparable") and item.get("delta_total_repetitions")), None)
            if change:
                name = change.get("exercise_name") or change.get("exercise_id") or "力量训练"
                headline = f"{name}总次数{'增加' if change['delta_total_repetitions'] > 0 else '减少'}"
                break
    if kind == "daily" and not facts_only:
        findings = unique(findings + _recovery_conflict_finding(raw))
    return {"headline": headline, "as_of": _as_of(raw), "metrics": metrics, "findings": findings, "training": training, "training_summary": training_summary, "suggestions": suggestions, "alerts": _daily_alerts(raw, facts_only=False)}


def period_presentation(payload: Any, period: str) -> dict[str, Any]:
    raw = payload_of(payload)
    return {"headline": "本周睡眠与训练结构" if period == "weekly" else "本月睡眠与训练结构", "as_of": _as_of(raw), "metrics": _period_metrics(raw, period), "findings": _findings(raw), "training": [], "suggestions": _suggestions(raw), "alerts": _period_alerts(raw)}


def internal_sections(sections: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**dict(section), "display": False} for section in sections]


def daily_display_sections(payload: Any, *, evening: bool = False, facts_only: bool = False) -> list[dict[str, Any]]:
    """Select measured, user-useful facts for the public report body."""
    raw = payload_of(payload)
    features = raw.get("features") or {}
    sections: list[dict[str, Any]] = []
    hrv = features.get("hrv") or {}
    shown = set()
    metadata = _context(raw).get("delivery_metadata") or raw.get("delivery_metadata") or {}
    if not (facts_only or raw.get("facts_only") or metadata.get("facts_only") or metadata.get("retrospective")):
        if evening:
            sections = daytime_review(features, evening=True)
        else:
            sections, shown = review_sections(
                features, qualified_hrv=_qualified_hrv(hrv),
                short_streak="SLEEP_SHORT_STREAK" in ((raw.get("decision") or {}).get("drivers") or []),
            )
    if not evening:
        # Key metrics already carry sleep, steps, and their comparisons.
        recovery_facts = []
        if "hrv" not in shown and _qualified_hrv(hrv):
            recovery_facts.append(f"{metric_label(hrv.get('preferred_metric'))} {number(hrv.get('value_ms'))} 毫秒")
        if "resting_hr" not in shown and _number(hrv.get("rhr_bpm")) is not None:
            recovery_facts.append(f"{metric_label(hrv.get('rhr_metric') or 'resting_hr')} {number(hrv['rhr_bpm'])} 次/分钟")
        vitals = features.get("overnight_vitals") or {}
        oxygen = vitals.get("oxygen") or {}
        if _number(oxygen.get("median_percent")) is not None:
            recovery_facts.append(f"夜间血氧中位数 {number(oxygen['median_percent'])}%")
        if recovery_facts:
            sections.append({"key": "display_recovery", "title": "昨夜恢复背景", "facts": recovery_facts, "interpretation": [], "limitations": [], "display": True})
    activity = features.get("activity") or {}
    training = features.get("training") or {}
    activity_facts = []
    workout_duration = _number(training.get("today_duration_minutes"))
    if workout_duration is None:
        durations = [
            _number(item.get("duration_minutes"))
            for item in training.get("recent_workouts") or []
            if isinstance(item, dict) and _same_day(item.get("date"), raw.get("date"))
        ]
        known_durations = [value for value in durations if value is not None and value >= 0]
        if known_durations and len(known_durations) == len(durations):
            workout_duration = sum(known_durations)
    for key, label, unit, digits in (("distance_km", "活动距离", "公里", 2), ("active_minutes", "活动时长", "分钟", 0)):
        item = activity.get(key) or {}
        value = _number(item.get("value")) if isinstance(item, dict) else None
        if key == "active_minutes" and value is not None and workout_duration is not None and value < workout_duration:
            continue
        if value is not None:
            shown = minutes_text(value) if key == "active_minutes" else number(value, digits)
            if shown is not None:
                activity_facts.append(f"{label} {shown}" if key == "active_minutes" else f"{label} {shown} {unit}")
    if evening:
        activity_facts.extend(evening_energy_lines(activity.get("energy") or []))
    else:
        for item in activity.get("energy") or []:
            if item.get("role") == "workout":
                continue
            shown = value_with_unit(item.get("value"), item.get("unit"))
            if shown:
                activity_facts.append(f"{energy_label(item.get('role'))} {shown}")
    if activity_facts:
        sections.append({
            "key": "display_activity", "title": "日常活动与能量", "facts": unique(activity_facts),
            "interpretation": [], "limitations": [], "display": True,
        })
    if evening:
        goal = _evening_goal(raw, "active_minutes_goal", "min")
        if goal and goal.get("actual_source_field") == "totalBurningDuration":
            sections.extend(recorded_context_sections({"goals": [goal]}))
    pressure = _pressure_display_section(raw, evening=evening)
    if pressure:
        sections.append(pressure)
    if not facts_only:
        muscle_lines = []
        strength = training.get("strength") or {}
        for session in _strength_sessions(training):
            if _same_day(session.get("date"), raw.get("date")) and session.get("explicit_exercises"):
                labels = session.get("muscle_group_labels") or []
                if labels:
                    muscle_lines.append("本次已记录肌群：" + "、".join(str(label) for label in labels))
        if muscle_lines:
            if strength.get("detected_split") not in {None, "UNRESOLVED"} and strength.get("detected_split_label"):
                muscle_lines.append(f"已识别分化：{strength['detected_split_label']}")
            sections.append({
                "key": "display_muscle_review", "title": "肌群分化回顾", "facts": unique(muscle_lines),
                "interpretation": [], "limitations": [], "display": True,
            })
        running_card = _running_display_section(raw)
        if running_card:
            sections.append(running_card)
        strength_card = _strength_display_section(raw)
        if strength_card:
            sections.append(strength_card)
        weekly = _weekly_load_lines(raw, morning=False)
        if weekly:
            sections.append({
                "key": "display_weekly_load", "title": "本周负荷", "facts": weekly,
                "interpretation": [], "limitations": [], "display": True,
            })
    return sections


_DAILY_FACT_LABELS = {
    "sleep_duration": "睡眠时长",
    "sleep_score": "设备睡眠评分",
    "training_load": "训练负荷",
    "training_duration": "训练时长",
}


def _daily_fact_line(key: str, value: Any, timezone_name: str | None) -> str | None:
    """Expose one saved measurement with its unit, observation time, and source."""
    if not isinstance(value, dict):
        return None
    metric = value.get("metric") or key
    label = _DAILY_FACT_LABELS.get(str(metric), metric_label(metric))
    shown = value_with_unit(value.get("value"), value.get("unit"))
    if value.get("unit") in {"min", "minutes"} and _number(value.get("value")) is not None:
        shown = minutes_text(value["value"])
    parts = [f"{label} {shown}" if shown is not None else f"{label} 未记录"]
    if value.get("observed_at"):
        observed_at = value["observed_at"]
        if isinstance(observed_at, str) and len(observed_at) == 10:
            parts.append(f"所属日期 {observed_at}")
        else:
            parts.append(f"观测于 {timestamp_text(observed_at, timezone_name)}")
    provenance = value.get("provenance") or {}
    source = provenance.get("source")
    if source:
        source_label = "Zepp" if source == "zepp" else str(source)
        parts.append(f"来源 {source_label}")
    return " · ".join(parts)


def _daily_sleep_section(features: dict[str, Any], timezone_name: str | None = None) -> dict[str, Any]:
    sleep = features.get("sleep") or {}
    facts = []
    from .report_recorded_context import sleep_timing_lines
    facts.extend(sleep_timing_lines(sleep, detailed=True, timezone_name=timezone_name))
    # The sleep tile owns duration and clock times whenever duration is known.
    if _number(sleep.get("duration_minutes")) is None:
        for key, label in (("bedtime", "入睡"), ("wake_time", "醒来")):
            if sleep.get(key):
                facts.append(f"{label} {str(sleep[key])[:5]}")
    for key, label in (("deep_minutes", "深睡"), ("light_minutes", "浅睡"), ("rem_minutes", "快速眼动睡眠"), ("awake_minutes", "夜间清醒")):
        value = minutes_text(sleep.get(key))
        if value:
            facts.append(f"{label} {value}")
    if sleep.get("wake_count") is not None:
        facts.append(f"夜间醒来 {sleep['wake_count']} 次")
    if sleep.get("vendor_sleep_score") is not None:
        facts.append(f"设备睡眠评分 {number(sleep['vendor_sleep_score'], 0)}/100")
    if sleep.get("regularity_minutes") is not None:
        facts.append(f"近期入睡时间每天大约相差 {number(sleep['regularity_minutes'])} 分钟")
    return {"key": "daily_sleep", "title": "睡眠详情", "facts": facts, "interpretation": [], "limitations": [], "display": bool(facts)}


def _daily_quality_section(raw: dict[str, Any]) -> dict[str, Any] | None:
    quality = raw.get("data_quality") or {}
    context = _context(raw)
    facts = []
    status = quality.get("status_label") or quality.get("status")
    if status:
        facts.append(f"数据质量：{status}")
    missing = quality.get("missing_required_signal_labels") or quality.get("missing_required_signals") or []
    if missing:
        facts.append("缺失必需信号：" + "、".join(str(item) for item in missing))
    coverage = quality.get("coverage") or []
    if isinstance(coverage, dict):
        coverage = [coverage] if "metric" in coverage else list(coverage.values())
    for item in coverage:
        if not isinstance(item, dict):
            continue
        metric = metric_label(item.get("metric"))
        sample_count = item.get("sample_count")
        distinct_days = item.get("distinct_days")
        detail = []
        if sample_count is not None:
            detail.append(f"{sample_count} 条样本")
        if distinct_days is not None:
            detail.append(f"{distinct_days} 个观测日")
        if detail:
            facts.append(f"{metric}：" + "，".join(detail))
    if context.get("target_day_complete") is False:
        facts.append("目标日仍可能有晚到记录。")
    if not facts:
        return None
    return {"key": "daily_quality", "title": "数据质量与覆盖", "facts": unique(facts), "interpretation": [], "limitations": [], "display": True}


def _daily_audit_section(raw: dict[str, Any]) -> dict[str, Any] | None:
    facts = []
    for key, label in (("schema_version", "日报 schema"), ("intelligence_version", "智能分析版本"),
                       ("decision_policy_version", "决策策略版本"), ("evidence_version", "证据版本")):
        if raw.get(key):
            facts.append(f"{label} {raw[key]}")
    metadata = raw.get("metadata") or {}
    if isinstance(metadata, dict):
        for key, label in (("profile_revision_used", "档案修订"), ("input_revision_used", "输入修订"),
                           ("correction_chain", "修正链"), ("supersedes", "替代快照")):
            value = metadata.get(key)
            if value not in (None, "", []):
                facts.append(f"{label} {value}")
    if not facts:
        return None
    return {"key": "daily_audit", "title": "版本与修正记录", "facts": facts, "interpretation": [], "limitations": [], "display": True}


def daily_profile_presentation(payload: Any) -> dict[str, Any]:
    """Project a complete DailyProfile without borrowing the evening briefing."""
    raw = payload_of(payload)
    base = daily_presentation(raw)
    if "SLEEP_SHORT_STREAK" in ((raw.get("decision") or {}).get("drivers") or []):
        base["alerts"] = unique([*base["alerts"], DRIVER_LABELS["SLEEP_SHORT_STREAK"] + "。"])
    context = _context(raw)
    features = raw.get("features") or {}
    timezone_name = context.get("timezone") or "UTC"
    fact_lines = []
    for key, values in (raw.get("facts") or {}).items():
        if not isinstance(values, list):
            continue
        fact_lines.extend(
            line for value in values
            if (line := _daily_fact_line(key, value, timezone_name)) is not None
        )
    sections = [_daily_sleep_section(features, timezone_name)]
    sections.extend(recorded_context_sections(features.get("recorded_context") or {}))
    sections.extend(daily_display_sections(raw))
    if fact_lines:
        sections.append({"key": "daily_facts", "title": "已保存事实", "facts": unique(fact_lines), "interpretation": [], "limitations": [], "display": True})
    quality = _daily_quality_section(raw)
    if quality:
        sections.append(quality)
    audit = _daily_audit_section(raw)
    if audit:
        sections.append(audit)
    return {
        **base,
        "headline": "全天记录回顾" if context.get("target_day_complete") is True else "当日已同步记录",
        "findings": unique(base.get("findings") or []),
        "suggestions": [],
        "sections": sections,
    }


__all__ = ["daily_display_sections", "daily_presentation", "daily_profile_presentation", "internal_sections", "period_presentation"]
