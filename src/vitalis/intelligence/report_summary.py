"""Short morning/evening summaries of saved analysis, never a health engine.

Input is a saved DailyProfile payload (or its model); callers own channel wiring.
Directions, states and decisions are quoted, not recomputed from measurements or
thresholds. Events remain untouched for API/audit use. Evening text never carries
an expired daily plan forward as permission to train tomorrow.
"""
from __future__ import annotations

from typing import Any, Literal

from .localization import DRIVER_LABELS
from .report_formatting import number, payload_of

_DIRECTION = {"above": "高于", "near": "接近", "below": "低于"}
_SLEEP_DIRECTION = {"above": "多于", "near": "接近", "below": "少于"}
_BODY_LIMITS = ("BODY_SIGNAL_WARNING", "BODY_SIGNAL_WATCH")
BODY_EVENTS = (*_BODY_LIMITS, "HRV_UNUSUAL_HIGH")
_SELF_REPORTED = {"SELF_REPORTED_ILLNESS", "SELF_REPORTED_FATIGUE"}
_LIMITING_DRIVERS = _SELF_REPORTED | {*_BODY_LIMITS, "SLEEP_SHORT_STREAK"}


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _hrv_direction(hrv: dict[str, Any]) -> str | None:
    direction = hrv.get("fusion_direction")
    return direction if direction in _DIRECTION else _mapping(hrv.get("deviation")).get("direction")


def _hrv_conflict(hrv: dict[str, Any]) -> bool:
    return hrv.get("corroboration_status") in {"conflicting", "insufficient"} or bool(hrv.get("corroboration_affects_decision"))


def morning_hrv_contrast(raw: dict[str, Any]) -> str | None:
    """Pair a qualified sleep reading with the saved readiness trend, never the week-over-week median."""
    features = _mapping(raw.get("features"))
    recovery = _mapping(features.get("recovery"))
    hrv = _mapping(features.get("hrv"))
    state = recovery.get("readiness_hrv_state")
    direction = {"suppressed": "低于", "elevated": "高于"}.get(state)
    if state == "normal":
        # The state requires a streak. A saved factor can already describe
        # the first out-of-range weekly mean, without implying persistence.
        factors = recovery.get("readiness_factors") or []
        direction = next((word for word in ("低于", "高于")
                          if f"HRV 7 天均值{word}你 60 天的常态范围" in factors), None)
    if (not direction or hrv.get("preferred_metric") != "sleep_hrv" or _hrv_direction(hrv) != "near"
            or hrv.get("status") != "AVAILABLE" or hrv.get("value_ms") is None or _hrv_conflict(hrv)
            or "hrv" in (_mapping(raw.get("data_quality")).get("missing_required_signals") or [])
            or "hrv" in body_notice_metrics(raw)):
        return None
    return f"昨夜 HRV 接近平时，但近 7 天均值{direction}过去 60 天的常态范围"


def _recovery_evidence(raw: dict[str, Any], *, hrv_contrast: str | None) -> tuple[list[str], list[str]]:
    """Use qualified saved directions; never give an absolute deviation a sign."""
    features = _mapping(raw.get("features"))
    hrv = _mapping(features.get("hrv"))
    sleep = _mapping(features.get("sleep"))
    recovery = _mapping(features.get("recovery"))
    states = _mapping(raw.get("states"))
    missing = _mapping(raw.get("data_quality")).get("missing_required_signals") or []
    negatives = recovery.get("negative_signals") or []
    short_streak = "SLEEP_SHORT_STREAK" in (_mapping(raw.get("decision")).get("drivers") or [])
    covered = body_notice_metrics(raw)
    evidence, gaps = [], []
    sleep_direction = _mapping(sleep.get("duration_deviation")).get("direction")
    if sleep_direction not in _DIRECTION and "SLEEP_SHORT_DURATION" not in negatives:
        sleep_direction = {"ABOVE_BASELINE": "above", "NEAR_BASELINE": "near", "BELOW_BASELINE": "below"}.get(states.get("sleep"))
    rows = (
        ("HRV", hrv, "value_ms", _hrv_direction(hrv), "HRV_BELOW_BASELINE", "below", "hrv", _DIRECTION),
        ("静息心率", hrv, "rhr_bpm", _mapping(hrv.get("rhr_deviation")).get("direction"),
         "RHR_ABOVE_BASELINE", "above", "resting_hr", _DIRECTION),
        ("睡眠时长", sleep, "duration_minutes", sleep_direction, "SLEEP_BELOW_BASELINE", "below", "sleep_duration", _SLEEP_DIRECTION),
    )
    for label, feature, value_key, direction, negative_code, negative_direction, metric, words in rows:
        short = "睡眠" if metric == "sleep_duration" else label
        if metric == "hrv" and hrv_contrast:
            continue
        if label == "HRV" and _hrv_conflict(hrv):
            gaps.append("HRV 来源方向冲突或互证不足，无法判断 HRV 恢复方向")
            continue
        # HrvFeatures.status qualifies HRV, not its independently saved RHR.
        unavailable = label != "静息心率" and feature.get("status") not in {None, "AVAILABLE"}
        if metric in missing or (feature and (feature.get(value_key) is None or unavailable)):
            gaps.append(f"{short}记录缺失或不可用，无法判断{short}相对平时的变化")
            continue
        if metric in covered:
            continue
        if metric == "sleep_duration" and short_streak:
            continue
        if direction not in words and negative_code in negatives:
            direction = negative_direction
        if direction in words:
            space = " " if label == "HRV" else ""
            evidence.append(f"{label}{space}{words[direction]}个人参照")
            if metric == "sleep_duration" and "SLEEP_SHORT_DURATION" in negatives and not short_streak:
                evidence[-1] += "（分析仍提示睡眠时长不足）"
        elif metric == "sleep_duration" and "SLEEP_SHORT_DURATION" in negatives:
            if not short_streak:
                evidence.append("分析提示睡眠时长不足")
        elif feature and feature.get(value_key) is not None:
            gaps.append(f"{short}个人参照不足，无法判断{short}相对平时的变化")
    return evidence, gaps


def _plan_summary(raw: dict[str, Any], kind: str, *, load_notice: str | None) -> str | None:
    """Keep specific restrictions; ordinary days need no boilerplate advice."""
    decision = _mapping(raw.get("decision"))
    plan = _mapping(decision.get("action_plan"))
    primary = _mapping(plan.get("primary_session"))
    action = decision.get("action")
    when = "今晚" if kind == "evening" else "今天"
    if plan.get("safety_status") == "LIMITED":
        stops = [str(item).split("。", 1)[0] for item in primary.get("stop_conditions") or [] if item]
        return f"训练限制：{stops[0]}。" if stops else "先遵守现有训练限制，不要加练。"
    if action == "REST" or primary.get("session_type") == "REST":
        if kind == "evening":
            return "今晚安排休息，不加练，也不用为了达标推迟上床。"
        return f"{when}安排休息，先别加练。"
    if action == "RECOVERY" or primary.get("session_type") == "RECOVERY":
        if kind == "evening":
            return "今晚不加练，睡前放松、按时休息。没做完的恢复活动不用补。"
        return f"{when}只安排恢复活动，不加练。"
    if load_notice:
        return f"{load_notice}，累了就适当休息。"
    return None


def current_body_signals(raw: dict[str, Any]) -> dict[str, str]:
    """Use the current observation, never a carried-forward event's lifetime."""
    day = raw.get("date")
    if not day:
        return {}
    return {
        event["type"]: str(event["summary"])
        for event in raw.get("events") or []
        if isinstance(event, dict) and event.get("type") in BODY_EVENTS
        and event.get("lifecycle") != "RESOLVED"
        and (event.get("lifecycle") != "IMPROVING" or str(event.get("last_observed_date")) == str(day))
        and str(event.get("end_date")) == str(day) and event.get("summary")
    }


def current_body_notice(raw: dict[str, Any]) -> str | None:
    signals = current_body_signals(raw)
    drivers = _mapping(raw.get("decision")).get("drivers") or []
    codes = BODY_EVENTS if _SELF_REPORTED.isdisjoint(drivers) else _BODY_LIMITS
    return next((signals[code] for code in codes if code in signals), None)


def body_notice_metrics(raw: dict[str, Any]) -> set[str]:
    """Only drop duplicate directions actually covered by the selected current notice."""
    notice = current_body_notice(raw)
    if not notice:
        return set()
    for event in raw.get("events") or []:
        if (isinstance(event, dict) and event.get("type") in BODY_EVENTS and event.get("summary") == notice
                and str(event.get("end_date")) == str(raw.get("date")) and event.get("lifecycle") != "RESOLVED"):
            return {item["fact"] for item in event.get("evidence") or [] if isinstance(item, dict) and item.get("fact")}
    return set()


def exercise_replaced(decision: dict[str, Any]) -> bool:
    plan = _mapping(decision.get("action_plan"))
    return (
        decision.get("action") in {"REST", "RECOVERY", "INSUFFICIENT_DATA"}
        or _mapping(plan.get("primary_session")).get("session_type") in {"REST", "RECOVERY"}
    )


def restricted_training(raw: dict[str, Any]) -> bool:
    """Only honor saved limits, without deriving a new training decision."""
    decision = _mapping(raw.get("decision"))
    return (
        exercise_replaced(decision)
        or _mapping(decision.get("action_plan")).get("safety_status") == "LIMITED"
        or not _LIMITING_DRIVERS.isdisjoint(decision.get("drivers") or [])
        or bool(current_body_signals(raw).keys() & _BODY_LIMITS)
    )


def _priority_notice(raw: dict[str, Any], kind: str) -> str | None:
    decision = _mapping(raw.get("decision"))
    drivers = decision.get("drivers") or []
    reasons = []
    if "SELF_REPORTED_ILLNESS" in drivers:
        reasons.append("你反馈身体不适（生病）")
    elif "SELF_REPORTED_FATIGUE" in drivers:
        reasons.append("你的自评提示状态不佳")
    for code in ("SLEEP_SHORT_STREAK", "WEEKLY_LOAD_LIMIT"):
        if code in drivers:
            reasons.append(DRIVER_LABELS[code])
    notice = current_body_notice(raw) if kind == "morning" else None
    if notice:
        reasons.append(notice.rstrip("。"))
    if kind == "evening" and not reasons and restricted_training(raw) and decision.get("action") == "TRAIN_LIGHT":
        return _plan_summary(raw, kind, load_notice=None) or "今晚先不加练。"
    if not reasons:
        return None
    restriction = _plan_summary(raw, kind, load_notice=None)
    if restriction:
        reasons.append(restriction.rstrip("。"))
    elif "SLEEP_SHORT_STREAK" in drivers:
        reasons.append("今天先不加量" if kind == "morning" else "今晚先不加练")
    elif restricted_training(raw) and decision.get("action") == "TRAIN_LIGHT":
        reasons.append("今天只安排轻量训练" if kind == "morning" else "今晚先不加练")
    return "，".join(reasons) + "。"


def _evening_observations(training: dict[str, Any], context: dict[str, Any]) -> list[str]:
    observations = []
    load = number(training.get("today_load"))
    if load is not None:
        observations.append(f"今日已记录训练负荷 {load}")
    feedback = _mapping(context.get("daily_feedback"))
    ratings = [
        f"{label} {value}/5"
        for key, label in (("feeling_score", "感觉"), ("physical_fatigue", "身体疲劳"))
        if (value := number(feedback.get(key), 0)) is not None
    ]
    if ratings:
        observations.append("今日自评" + "、".join(ratings))
    return observations


def reader_briefing_summary(
    payload: Any, *, kind: Literal["morning", "evening"] = "morning", facts_only: bool = False,
) -> list[str]:
    """Return at most three reader sentences, without altering saved facts/plans.

    A facts-only or retrospective delivery emits no interpretations or advice.
    No steps/completeness badges, vendor score substitution, new thresholds,
    fatigue diagnosis, training doses, or general safety assurances are added.
    """
    if kind not in {"morning", "evening"}:
        raise ValueError("reader summaries are only for morning and evening briefings")
    raw = payload_of(payload)
    context = _mapping(raw.get("report_context"))
    metadata = _mapping(context.get("delivery_metadata"))
    if facts_only or raw.get("facts_only") or metadata.get("facts_only") or metadata.get("retrospective"):
        return []
    features = _mapping(raw.get("features"))
    recovery = _mapping(features.get("recovery"))
    training = _mapping(features.get("training"))
    contrast = morning_hrv_contrast(raw) if kind == "morning" else None
    evidence, gaps = _recovery_evidence(raw, hrv_contrast=contrast) if kind == "morning" else ([], [])
    priority = _priority_notice(raw, kind)
    lines = [priority] if priority else []
    state = recovery.get("state") or _mapping(raw.get("states")).get("recovery")
    score = number(recovery.get("readiness_score"), 0)
    # State is already resolved by analysis, including readiness vs vote-state
    # differences. A high HRV or low RHR is never relabelled as adverse evidence.
    status = {"GOOD": "恢复较好", "NORMAL": "恢复状态平稳", "SUPPRESSED": "恢复判断偏弱"}.get(state)
    observations = ["、".join(evidence)] if evidence else []
    if contrast:
        observations.insert(0, contrast)
        if state != "SUPPRESSED":
            status = None
    if kind == "evening":
        observations = _evening_observations(training, context)
    elif score is None and recovery.get("readiness_confidence") == "NONE":
        gaps.insert(0, "可比较的恢复指标不足，准备度暂不评分")
    elif score and status and not priority and (
        state == "SUPPRESSED" or (
            not restricted_training(raw) and recovery.get("readiness_confidence") not in {"LOW", "NONE"}
        )
    ):
        observations.append(f"准备度 {score}/100，{status}")
    if observations:
        lines.append(("，" if kind == "evening" else "；").join(observations) + "。")
    events = [event for event in raw.get("events") or [] if isinstance(event, dict)]
    load_event = next((event for event in events if event.get("type") == "TRAINING_LOAD_SPIKE"
                       and event.get("lifecycle") not in {"RESOLVED", "IMPROVING"}), None)
    load_notice = None
    if load_event:
        comparisons = [item for item in raw.get("trends") or [] if isinstance(item, dict)
                       and item.get("metric") == "training_load" and item.get("status") == "AVAILABLE"
                       and item.get("window_days") == 7 and item.get("change_percent") is not None]
        comparison = next((item for item in comparisons if item.get("change_percent") == load_event.get("deviation_percent")), None)
        change = number(comparison.get("change_percent"), 0) if comparison else None
        load_notice = (f"近 7 天训练负荷比前 7 天增加 {change}%" if change else "最近加量比较快")
    elif (
        training.get("load_state") == "ELEVATED"
        or _mapping(raw.get("states")).get("training_load") == "ELEVATED"
        or "TRAINING_LOAD_ELEVATED" in (recovery.get("negative_signals") or [])
    ):
        load_notice = "最近练得比较多"
    history = _mapping(training.get("history_coverage"))
    if history.get("prior_7d_verified") is False:
        gaps.append("此前 7 天训练记录尚未查全，无法判断这段训练量是否完整")
    action = _plan_summary(raw, kind, load_notice=load_notice)
    if action and not priority:
        lines.append(action)
    if gaps:
        lines.append("；".join(gaps) + "。")
    return lines
