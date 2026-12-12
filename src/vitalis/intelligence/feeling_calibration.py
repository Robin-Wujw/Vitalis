"""Shadow-only comparison of early readings with explicit, later self-reports."""

from collections import defaultdict
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from math import isfinite
from zoneinfo import ZoneInfo

from .contracts import SubjectiveFeedback
from .profile import RawDailyProfile
from .readiness import body_signal_warning, unusual_high_hrv


VERSION = "feeling-calibration-1"
_DAYS = 120
_CUTOFF = time(14)
_WARMUP = 40
_MIN_GROUP = 8
_METRICS = {
    "sleep_hrv": ("ms", "sleepHRV"),
    "sleep_rhr": ("bpm", "sleepRHR"),
    "skin_temp_delta": ("C", "skinTempCalibrated"),
}


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _labels(raw, feedback, zone):
    values = defaultdict(dict)
    for row in sorted(feedback, key=lambda r: (_utc(r.created_at), r.id)):
        stamp = _utc(row.created_at).astimezone(zone)
        if (row.user_id != raw.user_id or not 1 <= (raw.day - row.date).days <= _DAYS
                or stamp.date() != row.date or stamp.time() <= _CUTOFF or stamp > _utc(raw.as_of)):
            continue
        if row.feeling_score is not None:
            values[row.date]["feeling"] = row.feeling_score
        if row.physical_fatigue is not None:
            values[row.date]["fatigue"] = row.physical_fatigue
        if "illness" in row.behavior_tags:
            values[row.date]["illness"] = True
    for day in sorted(values):
        item = values[day]
        if (item.get("illness") or ("fatigue" in item and item["fatigue"] >= 4)
                or ("feeling" in item and item["feeling"] <= 2)):
            yield day, 1
        elif "feeling" in item and item["feeling"] >= 4:
            yield day, 0


def _group(raw: RawDailyProfile, day: date, zone: ZoneInfo) -> str | None:
    """Replay only the showable vendor night summaries known by this day's cutoff."""
    cutoff = datetime.combine(day, _CUTOFF, zone)
    if cutoff > _utc(raw.as_of):
        return None
    series = {}
    start = day - timedelta(days=29)
    for metric, (unit, field) in _METRICS.items():
        points = [
            p for p in raw.series.get(metric, ())
            if start <= p.day <= day and p.is_daily_summary and p.source == "zepp"
            and p.source_scope == "user_summary" and p.source_field == field and p.unit == unit
            and p.qualification == "vendor_reference" and isfinite(p.value)
            and (metric == "skin_temp_delta" or p.value > 0)
            and isinstance(p.observed_at, datetime) and p.fetched_at is not None
            and _utc(p.observed_at).astimezone(zone).date() == p.day
            and _utc(p.observed_at) <= _utc(p.fetched_at) <= cutoff
        ]
        current = [p for p in points if p.day == day]
        if len(current) != 1:
            return None
        points = [p for p in points if p.device_id == current[0].device_id]
        if len({p.day for p in points}) != len(points):
            return None
        series[metric] = points
    body = body_signal_warning(replace(raw, day=day, as_of=cutoff, series=series))
    for name in ("hrv", "resting_hr", "skin_temperature_delta"):
        item = body["nightly"][name]
        if item["reference_days"] < 21 or item.get("robust_z") is None:
            return None
    if body["warning"] or body["watch"]:
        return "paired"
    if unusual_high_hrv({p.day: p.value for p in series["sleep_hrv"]}, day):
        return "high_hrv_without_pair"
    return "other"


def feeling_calibration(raw: RawDailyProfile, feedback: list[SubjectiveFeedback]) -> dict:
    """Validate against the personal historical rate before exposing a research estimate."""
    result = {
        "version": VERSION, "state": "INSUFFICIENT_DATA", "estimate": None,
        "target": "explicit_afternoon_discomfort_or_fatigue", "qualification": "shadow_only_unvalidated",
        "date_basis": "calendar_day", "signal_basis": "sleep_day", "timezone": raw.timezone_name,
        "source": "zepp.user_summary", "label_source": "user", "as_of": raw.as_of.isoformat(),
        "signal_cutoff_local": _CUTOFF.isoformat(), "date": raw.day.isoformat(),
        "window_days": _DAYS, "reference_start": (raw.day - timedelta(days=_DAYS)).isoformat(),
        "reference_end": (raw.day - timedelta(days=1)).isoformat(),
        "eligible_days": 0, "excluded_signal_days": 0, "discomfort_days": 0, "coverage_ratio": 0,
        "group": None, "group_days": 0, "group_validation_days": 0, "validation_days": 0,
        "brier": None, "baseline_brier": None, "group_brier": None, "group_baseline_brier": None,
    }
    if not raw.timezone_name:
        return result
    zone = ZoneInfo(raw.timezone_name)
    current = _group(raw, raw.day, zone)
    groups = defaultdict(list)
    n = positives = evaluated = validation_positive = 0
    group_n = 0
    group_error = group_baseline_error = 0.
    error = baseline_error = 0.

    def estimate(group):
        # Shrink sparse groups toward the prior personal rate.
        return (sum(groups[group]) + _MIN_GROUP * positives / n) / (len(groups[group]) + _MIN_GROUP)

    for day, target in _labels(raw, feedback, zone):
        group = _group(raw, day, zone)
        if group is None:
            result["excluded_signal_days"] += 1
            continue
        if n >= _WARMUP:
            loss = (estimate(group) - target) ** 2
            baseline_loss = (positives / n - target) ** 2
            error += loss
            baseline_error += baseline_loss
            if group == current:
                group_n += 1
                group_error += loss
                group_baseline_error += baseline_loss
            evaluated += 1
            validation_positive += target
        groups[group].append(target)
        n += 1
        positives += target
    result.update(eligible_days=n, discomfort_days=positives, coverage_ratio=round(n / _DAYS, 4),
                  group=current, group_days=len(groups.get(current, ())), validation_days=evaluated,
                  group_validation_days=group_n)
    if (n < 60 or min(positives, n - positives) < 10
            or min(validation_positive, evaluated - validation_positive) < 3):
        return result
    result.update(brier=round(error / evaluated, 5), baseline_brier=round(baseline_error / evaluated, 5))
    if result["brier"] >= result["baseline_brier"]:
        result["state"] = "NO_VALIDATED_GAIN"
    elif result["group_days"] >= _MIN_GROUP and group_n >= 5:
        result.update(group_brier=round(group_error / group_n, 5),
                      group_baseline_brier=round(group_baseline_error / group_n, 5))
        if result["group_brier"] < result["group_baseline_brier"]:
            result.update(state="SHADOW_ONLY", estimate=round(estimate(current), 3))
        else:
            result["state"] = "NO_VALIDATED_GAIN"
    return result
