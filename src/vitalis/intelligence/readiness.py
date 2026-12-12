"""Comparable overnight signals, a relative score and independent safety limits."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from math import log
from statistics import fmean, median

from vitalis.time import local_clock_at

from .baseline import BaselineEngine

from .contracts import Availability, BaselineStats, ConfidenceBand, RecoveryState
from .events import detect_body_signal_warning
from .open_health.readiness import compute_composite_readiness
from .profile import RawDailyProfile, SeriesPoint

READINESS_VERSION = "readiness-3"
BODY_SIGNAL_VERSION = "body-signal-2"
# Displayed score: 70 + 0.9 x (composite - 50), so the personal norm is 70.
DISPLAY_NORM = 70
DISPLAY_SCALE = 0.9
PASS_FROM = 60
FAIR_FROM = 75
GOOD_FROM = 85
# Robust SD multiplier for the 60-day HRV normal range (smallest worthwhile
# change convention: half a standard deviation either side).
HRV_RANGE_SD = 0.5
HRV_RANGE_DAYS = 60
HRV_MEAN_DAYS = 7
# Metrics whose zero or negative values are real observations.
_SIGNED_METRICS = {"skin_temp_delta", "training_load", "sleep_bedtime_offset_minutes"}


def is_vendor_account_summary(source: str, scope: str, device_id: str | None) -> bool:
    """An explicit Zepp account source, not evidence of a fusion algorithm."""
    # An account-level record may retain a contributing device as metadata.
    # That identifier neither changes the scope nor verifies how Zepp combined it.
    return source == "zepp" and scope in {"user_summary", "user_fused"}


def _source_priority(source: str, scope: str, device_id: str | None) -> int:
    if is_vendor_account_summary(source, scope, device_id):
        return 3
    if device_id is not None and scope not in {"", "unknown"}:
        return 2
    return int(scope not in {"", "unknown"})


def select_analysis_stream(
    points: list[SeriesPoint], start: date, end: date, *, metric: str,
) -> tuple[list[SeriesPoint], dict]:
    """Choose one comparable stream for the entire window without ID tie-breaks.

    A current reading is required before considering history-only alternatives.
    Within that group, explicit account summaries precede identified devices,
    then other known scopes and finally unknown sources. Coverage breaks ties,
    never measured values, device names or input order. Equal evidence abstains.
    """
    streams: dict[tuple, list[SeriesPoint]] = defaultdict(list)
    for point in points:
        if start <= point.day <= end:
            streams[(point.source, point.source_scope, point.device_id, point.unit)].append(point)
    provenance = {
        "metric": metric, "source": None, "source_scope": None, "device_id": None, "unit": None,
        "window_start": start.isoformat(), "window_end": end.isoformat(),
        "distinct_days": 0, "sample_count": 0, "candidate_count": len(streams),
        "selection_reason": "no_data", "fusion_verified": False, "candidates": [],
    }
    if not streams:
        return [], provenance

    candidates = []
    for stream, samples in streams.items():
        source, scope, device_id, unit = stream
        days = {point.day for point in samples}
        sample_count = sum(point.sample_count for point in samples)
        coverage: dict[date, int] = defaultdict(int)
        observed_minutes: dict[date, set[str]] = defaultdict(set)
        for point in samples:
            if point.observed_minutes is not None:
                coverage[point.day] += point.observed_minutes
            elif isinstance(point.observed_at, datetime):
                observed_minutes[point.day].add(point.observed_at.replace(second=0, microsecond=0).isoformat())
        covered_minutes = sum(min(1440, coverage[day] + len(observed_minutes[day])) for day in days)
        priority = _source_priority(source, scope, device_id)
        reason = (
            "explicit_account_summary" if priority == 3
            else "best_covered_device_stream" if priority == 2
            else "known_scope_stream" if priority == 1
            else "unknown_source_only"
        )
        details = {
            "source": source, "source_scope": scope, "device_id": device_id, "unit": unit,
            "distinct_days": len(days), "sample_count": sample_count,
            "covered_minutes": covered_minutes, "target_day_present": end in days,
            "selection_reason": reason, "selected": False,
            "observed_start": min(point.observed_at.isoformat() for point in samples),
            "observed_end": max(point.observed_at.isoformat() for point in samples),
            "source_fields": sorted({point.source_field for point in samples if point.source_field}),
            "qualifications": sorted({point.qualification for point in samples if point.qualification}),
        }
        fetched = [point.fetched_at.isoformat() for point in samples if point.fetched_at]
        details["fetched_at"] = max(fetched) if fetched else None
        key = (end in days, priority, len(days), covered_minutes, sample_count)
        candidates.append((key, samples, details))
    best_key = max(item[0] for item in candidates)
    best = [item for item in candidates if item[0] == best_key]
    # Sorting is for stable audit output only, never to choose a device.
    provenance["candidates"] = sorted(
        (item[2] for item in candidates),
        key=lambda item: (item["source"], item["source_scope"], item["device_id"] or "", item["unit"]),
    )
    if len(best) != 1:
        provenance["selection_reason"] = "ambiguous_equal_coverage"
        for _, _, details in best:
            details["selection_reason"] = "ambiguous_equal_coverage"
        return [], provenance
    _, selected, details = best[0]
    details["selected"] = True
    provenance.update(details)
    return selected, provenance


def _canonical_daily(
    raw: RawDailyProfile, metrics: tuple[str, ...], start: date, end: date,
) -> tuple[str | None, dict[date, float], dict]:
    """Daily medians of one source for the first metric with eligible data."""
    for metric in metrics:
        points = [
            point for point in raw.series.get(metric, [])
            if start <= point.day <= end and (point.value > 0 or metric in _SIGNED_METRICS)
        ]
        if not points:
            continue
        selected, provenance = select_analysis_stream(points, start, end, metric=metric)
        daily: dict[date, list[float]] = defaultdict(list)
        for point in selected:
            daily[point.day].append(point.value)
        return metric, {day: float(median(values)) for day, values in daily.items()}, provenance
    return None, {}, {}


def _robust(values: list[float]) -> tuple[float, float] | None:
    if len(values) < 14:
        return None
    center = median(values)
    spread = 1.4826 * median(abs(value - center) for value in values)
    return center, spread


def _clamp(value: float) -> float:
    return round(min(100.0, max(0.0, value)), 1)


WAKE_CHARGE_DAYS = 60
WAKE_CHARGE_MIN_DAYS = 14


def _wake_charge_selection(raw: RawDailyProfile) -> tuple[dict[date, float], dict]:
    # A daily maximum may have occurred hours after waking. Daily features
    # lack the wake sample and cannot be used for this comparison.
    wakes = {d: local_clock_at(d, record.get("wake_time"), raw.timezone_name)
             for d, record in raw.sleep_by_day.items()}
    def distance(point):
        instant = point.observed_at
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=timezone.utc)
        return abs(instant - wakes[point.day]), instant

    points = [
        point for point in raw.series.get("hybrid_charge", [])
        if not point.is_daily_summary and not point.is_daily_feature
        and isinstance(point.observed_at, datetime) and wakes.get(point.day) is not None
        and distance(point)[0] <= timedelta(minutes=15)
    ]
    selected, provenance = select_analysis_stream(
        points, raw.day - timedelta(days=WAKE_CHARGE_DAYS), raw.day, metric="hybrid_charge",
    )
    by_day = {}
    for point in sorted(selected, key=distance):
        by_day.setdefault(point.day, float(point.value))
    provenance["aggregation"] = "nearest_wake_sample_within_15_minutes"
    provenance["wake_at"] = wakes[raw.day].isoformat() if wakes.get(raw.day) else None
    return by_day, provenance


def wake_charge_daily(raw: RawDailyProfile) -> dict[date, float]:
    """Comparable wake-time observations from a single timed stream."""
    return _wake_charge_selection(raw)[0]


def wake_charge_summary(raw: RawDailyProfile) -> dict:
    """The day's wake-up Charge with the median and 20th/80th percentile of
    the previous 60 days of the same source (none with fewer than 14 days)."""
    by_day, provenance = _wake_charge_selection(raw)
    history = sorted(
        value for day, value in by_day.items()
        if raw.day - timedelta(days=WAKE_CHARGE_DAYS) <= day < raw.day
    )
    output = {
        "wake_charge": by_day.get(raw.day),
        "wake_charge_reference": None, "wake_charge_low": None, "wake_charge_high": None,
        "wake_charge_provenance": provenance,
    }
    if len(history) >= WAKE_CHARGE_MIN_DAYS:
        pick = lambda q: history[int(q * (len(history) - 1))]
        output.update(
            wake_charge_reference=round(float(median(history)), 1),
            wake_charge_low=pick(0.2), wake_charge_high=pick(0.8),
        )
    return output



def unusual_high_hrv(daily: dict[date, float], day: date) -> dict | None:
    history = [v for d, v in daily.items() if day - timedelta(days=28) <= d < day]
    if day not in daily or len(history) < 21:
        return None
    center, spread = _robust(history)
    if not spread or not center:
        return None
    z = (daily[day] - center) / spread
    percent = (daily[day] - center) * 100 / center
    if z < 2.5 or percent < 20:
        return None
    return {"robust_z": round(z, 2), "percent": round(percent, 1),
            "baseline": center, "reference_days": len(history),
            "window_days": 28, "coverage_ratio": round(len(history) / 28, 4)}


def _hrv_component(raw: RawDailyProfile) -> dict:
    day = raw.day
    metric, daily, provenance = _canonical_daily(
        raw, ("sleep_hrv",), day - timedelta(days=HRV_RANGE_DAYS + HRV_MEAN_DAYS), day,
    )
    # An extreme rise has no reliable favourable interpretation. The same
    # exclusion is used for the vote and the explanatory event.
    outlier = unusual_high_hrv(daily, day)
    if day not in daily or outlier:
        return {"metric": metric, "score": None, "outlier": outlier, "provenance": provenance}
    # Qualify each earlier night against only what preceded that night.
    # Recheck the 7-day means, including the preceding streak, so a spike
    # cannot silently become a bonus the following morning.
    excluded = {d for d in daily if day - timedelta(days=20) <= d < day and unusual_high_hrv(daily, d)}
    provenance["excluded_high_days"] = sorted(d.isoformat() for d in excluded)
    ln_daily = {item: log(value) for item, value in daily.items() if value > 0 and item not in excluded}

    def mean7(end: date) -> float | None:
        values = [ln_daily[end - timedelta(days=offset)] for offset in range(HRV_MEAN_DAYS)
                  if end - timedelta(days=offset) in ln_daily]
        return fmean(values) if len(values) >= 4 else None

    reference = [value for item, value in ln_daily.items()
                 if day - timedelta(days=HRV_RANGE_DAYS) <= item < day]
    stats = _robust(reference)
    current = mean7(day)
    if stats is None or current is None or stats[1] == 0:
        return {"metric": metric, "score": None, "value": current, "range": None, "streak": 0,
                "provenance": provenance}
    center, spread = stats
    low, high = center - HRV_RANGE_SD * spread, center + HRV_RANGE_SD * spread
    streak = 0
    direction = current > high
    for offset in range(0, 14):
        value = mean7(day - timedelta(days=offset))
        if value is None or low <= value <= high or (value > high) != direction:
            break
        streak += 1
    z_week = (current - center) / spread
    z_night = (ln_daily[day] - center) / spread
    z = (z_week + z_night) / 2
    if z_night >= 0.75:
        sentence = "昨晚 HRV 高于你平时"
    elif z_night <= -0.75:
        sentence = "昨晚 HRV 低于你平时"
    else:
        sentence = (
            "HRV 7 天均值高于你 60 天的常态范围" if current > high
            else "HRV 7 天均值低于你 60 天的常态范围" if current < low
            else "HRV 7 天均值在你 60 天的常态范围内"
        )
    return {
        "metric": metric, "score": _clamp(50 + 20 * z), "value": round(current, 4),
        "range": (round(low, 4), round(high, 4)), "streak": streak, "z": round(z, 2),
        "z_night": round(z_night, 2) if z_night is not None else None, "sentence": sentence,
        "provenance": provenance,
    }


def _sleep_component(raw: RawDailyProfile) -> dict:
    day = raw.day
    _, duration, provenance = _canonical_daily(raw, ("sleep_duration",), day - timedelta(days=28), day)
    if day not in duration:
        return {"score": None, "provenance": provenance}
    history = [value for item, value in duration.items() if item < day]
    stats = _robust(history)
    if stats is None:
        return {"score": None, "provenance": provenance}
    need, spread = stats
    z = (duration[day] - need) / spread if spread else 0.0
    # Net difference from observed habit, not a physiological sleep requirement.
    debt_hours = max(0.0, sum(
        need - duration[item] for item in duration if day - timedelta(days=6) <= item <= day
    )) / 60
    _, bedtimes, bedtime_provenance = _canonical_daily(
        raw, ("sleep_bedtime_offset_minutes",), day - timedelta(days=6), day,
    )
    provenance["bedtime_provenance"] = bedtime_provenance
    bedtime_values = list(bedtimes.values())
    bedtime_spread = (
        1.4826 * median(abs(value - median(bedtime_values)) for value in bedtime_values)
        if len(bedtime_values) >= 4 else None
    )
    score = 50 + 15 * z - 6 * debt_hours - max(0.0, (bedtime_spread or 0) - 30) / 2
    if debt_hours >= 2:
        sentence = f"近 7 天累计少睡约 {debt_hours:.1f} 小时"
    elif z <= -0.75:
        sentence = "昨晚睡得比你平时少"
    elif bedtime_spread is not None and bedtime_spread > 45:
        sentence = "近一周入睡时间不太规律"
    elif z >= 0.75:
        sentence = "昨晚睡得比你平时多"
    else:
        sentence = "睡眠时长接近你平时的水平"
    return {
        "score": _clamp(score), "z": round(z, 2), "debt_hours": round(debt_hours, 1),
        "bedtime_spread_minutes": round(bedtime_spread, 1) if bedtime_spread is not None else None,
        "need_minutes": round(need, 1), "sentence": sentence, "provenance": provenance,
    }


def _rhr_component(raw: RawDailyProfile) -> dict:
    day = raw.day
    _, daily, provenance = _canonical_daily(raw, ("sleep_rhr",), day - timedelta(days=28), day)
    stats = _robust([value for item, value in daily.items() if item < day])
    if day not in daily or stats is None or stats[1] == 0:
        return {"score": None, "provenance": provenance}
    z = (daily[day] - stats[0]) / stats[1]
    sentence = (
        "静息心率高于你平时" if z > 0.75 else "静息心率低于你平时" if z < -0.75
        else "静息心率接近你平时"
    )
    return {"score": _clamp(50 - 20 * z), "z": round(z, 2), "sentence": sentence,
            "provenance": provenance}


def _load_component(raw: RawDailyProfile) -> dict:
    from .weekly_load import sum_load, verified_days

    end = raw.day - timedelta(days=1)
    start = raw.day - timedelta(days=28)
    verified = verified_days(raw)
    eligible = sum(start <= d <= end for d in verified)
    provenance = {
        "source": "zepp", "source_scope": "workout_summary", "metric": "training_load",
        "unit": "load", "window_start": start.isoformat(), "window_end": end.isoformat(),
        "distinct_days": eligible, "coverage_ratio": round(eligible / 28, 4),
        "sample_count": sum(start <= d <= end for d in raw.training_by_day),
    }
    total = sum_load(raw, start, end, verified) if eligible == 28 else None
    if total is None or total <= 0:
        return {"score": None, "provenance": provenance}
    recent = sum_load(raw, end - timedelta(days=6), end, verified)
    ratio = recent * 4 / total
    sentence = (
        "近 7 天负荷明显高于近 4 周平均" if ratio > 1.3
        else "近 7 天负荷低于近 4 周平均" if ratio < 0.8
        else "近 7 天负荷与近 4 周平均相当"
    )
    # 50 is the personal norm: an ordinary ratio is neutral, a fast rise
    # lowers readiness and a lighter week adds a little.
    score = 50 - 100 * (ratio - 1.3) if ratio > 1.3 else 55 if ratio < 0.8 else 50
    return {"score": _clamp(score), "acwr": round(ratio, 2), "sentence": sentence,
            "provenance": provenance}


def readiness_score(raw: RawDailyProfile) -> dict:
    """0–100 readiness from HRV status, sleep, resting HR and recent load."""
    components = {
        "hrv": _hrv_component(raw),
        "sleep": _sleep_component(raw),
        "rhr": _rhr_component(raw),
        "load": _load_component(raw),
    }
    hrv = components["hrv"]
    insight = compute_composite_readiness(
        {name: item.get("score") for name, item in components.items()},
        target_date=raw.day,
        hrv_value=hrv.get("value"),
        hrv_normal_range=hrv.get("range"),
        hrv_out_of_range_streak=hrv.get("streak", 0),
        profile_revision_used=raw.user_profile.revision,
    )
    present = {
        name: item for name, item in components.items()
        if item.get("score") is not None
    }
    factors = [
        item["sentence"]
        for _, item in sorted(present.items(), key=lambda pair: abs(pair[1]["score"] - 50), reverse=True)[:3]
    ]
    composite = insight.payload.composite_score
    confidence = (ConfidenceBand.NONE if composite is None else
                  ConfidenceBand.HIGH if len(present) == 4 else
                  ConfidenceBand.MODERATE if len(present) == 3 else ConfidenceBand.LOW)
    return {
        "version": READINESS_VERSION, "confidence": confidence.value,
        "insight": insight.model_dump(mode="json"),
        "composite": composite,
        "score": display_score(composite),
        "hrv_state": insight.payload.state,
        "factors": factors,
        "components": components,
    }


BODY_SIGNALS = {
    # signal name: (metrics in priority order, direction that signals strain)
    "resting_hr": (("sleep_rhr",), "above"),
    "hrv": (("sleep_hrv",), "below"),
    "respiratory_rate": (("respiratory_rate",), "above"),
    "skin_temperature_delta": (("skin_temp_delta",), "above"),
}


def body_signal_inputs(raw: RawDailyProfile, *, nights: int = 2) -> dict[str, dict]:
    """Use the 28 nights strictly before the observation window."""
    day = raw.day
    first = day - timedelta(days=nights - 1)
    start = first - timedelta(days=28)
    observations = [first + timedelta(days=i) for i in range(nights)]
    output = {}
    for name, (metrics, adverse) in BODY_SIGNALS.items():
        metric, daily, provenance = _canonical_daily(raw, metrics, start, day)
        reference = [v for d, v in daily.items() if d < first]
        item = output[name] = {
            "status": "INSUFFICIENT", "metric": metric, "provenance": provenance,
            "reference_start": start.isoformat(), "reference_end": (first - timedelta(days=1)).isoformat(),
            "reference_days": len(reference), "coverage_ratio": round(len(reference) / 28, 4),
            "nights": nights, "adverse": adverse,
        }
        if any(d not in daily for d in observations) or len(reference) < 14:
            continue
        center = median(reference)
        baseline = BaselineStats(
            status=Availability.AVAILABLE, metric=metric,
            source=provenance["source"], source_scope=provenance["source_scope"],
            device_id=provenance["device_id"], unit=provenance["unit"],
            window_days=28, sample_count=len(reference), distinct_days=len(reference),
            minimum_days=14, coverage_ratio=item["coverage_ratio"],
            median=center, mad=median(abs(value - center) for value in reference),
            reference_value=center,
        )
        deviations = [BaselineEngine.deviation(daily[d], baseline) for d in observations]
        directions = {v.direction for v in deviations}
        percents = [] if metric in _SIGNED_METRICS else [
            v.percent for v in deviations if v.percent is not None
        ]
        zs = [v.robust_z for v in deviations if v.robust_z is not None]
        item.update(
            status="AVAILABLE", direction=directions.pop() if len(directions) == 1 else "near",
            percent=round(fmean(percents), 2) if len(percents) == nights else None,
            robust_z=round(fmean(zs), 2) if len(zs) == nights else None,
            values=[round(daily[d], 3) for d in observations], baseline=round(center, 3),
        )
        if nights == 3:
            item["nightly_z"] = [v.robust_z for v in deviations]
            item["observations"] = [
                {"day": point.day.isoformat(), "observed_at": point.observed_at.isoformat(),
                 "fetched_at": point.fetched_at.isoformat() if point.fetched_at else None,
                 "source_field": point.source_field, "qualification": point.qualification}
                for point in raw.series[metric] if point.day in observations
                and all(getattr(point, key) == provenance[key] for key in ("source", "source_scope", "device_id", "unit"))
                and (point.value > 0 or metric in _SIGNED_METRICS)
            ]
    return output


def body_signal_warning(raw: RawDailyProfile) -> dict:
    inputs = body_signal_inputs(raw)
    nightly = body_signal_inputs(raw, nights=1)
    warning = detect_body_signal_warning(raw.user_id, raw.day, inputs)
    event = warning or detect_body_signal_warning(raw.user_id, raw.day, nightly, watch=True)
    return {
        "version": BODY_SIGNAL_VERSION, "event": event, "warning": warning is not None,
        "watch": event is not None and warning is None,
        "evidence": [item.model_dump(mode="json") for item in event.evidence] if event else [],
        "inputs": inputs, "nightly": nightly,
    }


def latest_value(points: list[SeriesPoint], day: date) -> float | None:
    """The vendor value for ``day`` (latest observation), for comparison only."""
    same_day = [point for point in points if point.day == day]
    if not same_day:
        return None
    latest = max(same_day, key=lambda point: str(point.observed_at))
    return latest.last_value if latest.last_value is not None else latest.value


def display_score(composite: float | None) -> int | None:
    if composite is None:
        return None
    return round(min(100.0, max(0.0, DISPLAY_NORM + DISPLAY_SCALE * (composite - 50))))


def readiness_band(score: int | None) -> str | None:
    """Recovery band of a displayed score."""
    if score is None:
        return None
    return "GOOD" if score >= GOOD_FROM else "SUPPRESSED" if score < PASS_FROM else "NORMAL"


def readiness_label(score: int | None) -> str | None:
    if score is None:
        return None
    return (
        "较好" if score >= GOOD_FROM else "还行" if score >= FAIR_FROM
        else "正常" if score >= PASS_FROM else "偏低"
    )


def apply_readiness(recovery, readiness: dict):
    """A score may tighten the decision, never erase an adverse vote."""
    from .localization import AVAILABILITY_LABELS, DRIVER_LABELS, RECOVERY_LABELS, labels

    components = readiness.get("components") or {}
    hrv = components.get("hrv", {})
    if hrv.get("outlier"):
        positive = [v for v in recovery.positive_signals if v != "HRV_ABOVE_BASELINE"]
        recovery = recovery.model_copy(update={
            "positive_signals": positive, "positive_signal_labels": labels(positive, DRIVER_LABELS),
        })
    score = readiness.get("score")
    band = readiness_band(score)
    state = recovery.state
    if state not in {RecoveryState.SUPPRESSED, RecoveryState.INSUFFICIENT_DATA} and band:
        state = RecoveryState(band)
    if components and score is None and state != RecoveryState.SUPPRESSED:
        state = RecoveryState.INSUFFICIENT_DATA
    status = Availability.INSUFFICIENT_DATA if state == RecoveryState.INSUFFICIENT_DATA else Availability.AVAILABLE
    if state == RecoveryState.GOOD and (recovery.negative_signals or hrv.get("outlier")
                                       or readiness.get("confidence") == ConfidenceBand.LOW):
        state = RecoveryState.NORMAL
    provenance = {name: item["provenance"] for name, item in components.items() if item.get("provenance")}
    if hrv.get("outlier"):
        provenance["hrv"] = {**provenance["hrv"], "outlier": hrv["outlier"]}
    return recovery.model_copy(update={
        "vote_state": recovery.state, "state": state, "state_label": RECOVERY_LABELS[state.value],
        "status": status, "status_label": AVAILABILITY_LABELS[status.value],
        "readiness_score": score, "readiness_confidence": ConfidenceBand(readiness.get("confidence", "NONE")),
        "readiness_factors": list(readiness.get("factors") or []),
        "readiness_hrv_state": readiness.get("hrv_state"),
        "readiness_component_provenance": provenance,
        "readiness_missing_components": list(
            ((readiness.get("insight") or {}).get("payload") or {}).get("missing_components") or []
        ),
    })
