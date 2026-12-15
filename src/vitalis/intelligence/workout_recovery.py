"""Descriptive heart-rate changes around a recorded end, isolated by physical device."""
from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from math import isfinite

from vitalis.time import local_day_utc_bounds

from .profile import RawDailyProfile, SeriesPoint, report_device_labels

_FIELDS = {"SEC_HR", "ACTIVE_ORIGIN_DATA.content[3]"}
_END_SECONDS = 30
_MINUTES = (1, 2, 3)
# Half of a one-minute sampling period. An observation on the shared
# boundary of two targets is assigned only once.
_TOLERANCE = 30


def _stamp(value) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def _pause_free(item: dict, start: datetime, lower: datetime, end: datetime, cutoff: datetime) -> bool:
    total = item["data"].get("paused_time_seconds")
    pauses = (item.get("detail") or {}).get("pauses") or []
    if pauses:
        fetched = _stamp(item["detail"].get("fetched_at"))
        if not fetched or not end <= fetched <= cutoff:
            return False
    if total is not None and (not _number(total) or total < 0 or (total > 0 and not pauses)):
        return False
    known = 0
    for pause in pauses:
        if not isinstance(pause, dict):
            return False
        at, duration = _stamp(pause.get("started_at")), pause.get("duration_seconds")
        if not at or not start <= at <= end or not _number(duration) or not 0 <= duration <= 86400:
            return False
        if duration and at + timedelta(seconds=duration) > lower:
            return False
        known += duration
    return total is None or abs(total - known) <= 1


def recovery_window(raw: RawDailyProfile, item: dict) -> tuple[datetime, datetime, datetime] | None:
    """Use a verified end only. Stop before midnight and any subsequent workout."""
    activity_day = item.get("local_day")
    if (not raw.timezone_name or activity_day not in (raw.day, raw.day - timedelta(days=1))
            or item.get("source") != "zepp" or not item.get("workout_id")):
        return None
    data = item.get("data") or {}
    start, end = _stamp(item.get("started_at")), _stamp(data.get("ended_at"))
    fetched = _stamp(data.get("fetched_at"))
    cutoff = _stamp(raw.as_of)
    if not (start and end and fetched and cutoff and start < end <= fetched <= cutoff):
        return None
    day_start, midnight = local_day_utc_bounds(activity_day, raw.timezone_name)
    if not day_start <= start < end < midnight:
        return None
    lower = max(start, end - timedelta(seconds=_END_SECONDS))
    if not _pause_free(item, start, lower, end, cutoff):
        return None
    stop = midnight
    for other in raw.workouts:
        if other is item or other.get("source") != "zepp":
            continue
        other_data = other.get("data") or {}
        other_fetch = _stamp(other_data.get("fetched_at"))
        at = _stamp(other.get("started_at"))
        if not at or at > cutoff or (other_fetch and other_fetch > cutoff):
            continue
        if at <= end:
            previous_end = _stamp(other_data.get("ended_at"))
            if (previous_end and previous_end > start) or (not previous_end and at >= day_start):
                return None
        else:
            stop = min(stop, at)
    upper = min(cutoff, stop - timedelta(microseconds=1),
                end + timedelta(seconds=60 * _MINUTES[-1] + _TOLERANCE))
    return (lower, end, upper) if upper > end else None


def _pair(stream: dict, end: datetime, upper: datetime) -> dict | None:
    # Duplicates with different readings at the same instant have no winner.
    samples = {stamp: min(rows, key=lambda r: (_stamp(r.fetched_at), r.journal_record_id or ""))
               for stamp, rows in stream.items() if len({r.value for r in rows}) == 1}
    at = max((stamp for stamp in samples if stamp <= end), default=None)
    if at is None:
        return None
    anchor = samples[at]
    points = []
    used = set()
    for minute in _MINUTES:
        target = end + timedelta(minutes=minute)
        if target > upper:
            continue
        candidates = [stamp for stamp in samples if stamp > end and stamp not in used
                      and abs((stamp - target).total_seconds()) <= _TOLERANCE]
        if not candidates:
            continue
        stamp = min(candidates, key=lambda t: (abs(t - target), t))
        used.add(stamp)
        row = samples[stamp]
        points.append({
            "minute": minute, "bpm": row.value, "drop_bpm": anchor.value - row.value,
            "elapsed_seconds": (stamp - end).total_seconds(), "offset_seconds": (stamp - target).total_seconds(),
            "observed_at": stamp, "fetched_at": _stamp(row.fetched_at), "journal_record_id": row.journal_record_id,
        })
    missing = [minute for minute in _MINUTES if not any(p["minute"] == minute for p in points)]
    return {
        "status": "INSUFFICIENT_DATA" if not points else "PARTIAL" if missing else "AVAILABLE",
        "device_id": anchor.device_id, "source": anchor.source, "source_scope": anchor.source_scope,
        "source_field": anchor.source_field, "qualification": anchor.qualification, "unit": anchor.unit,
        "ended_at": end, "end_bpm": anchor.value, "end_observed_at": at, "end_fetched_at": _stamp(anchor.fetched_at),
        "end_journal_record_id": anchor.journal_record_id, "end_offset_seconds": (at - end).total_seconds(),
        "end_window_seconds": _END_SECONDS, "tolerance_seconds": _TOLERANCE,
        "points": points, "missing_minutes": missing, "sample_count": len(points),
        "expected_count": len(_MINUTES), "coverage_ratio": round(len(points) / len(_MINUTES), 4),
        "limitations": ["device_observations_not_standardized_test", "post_activity_unknown"],
    }


def workout_heart_rate_recovery(raw: RawDailyProfile, item: dict) -> list[dict]:
    """Select a single archive per device; never substitute a workout source code or account data."""
    window = recovery_window(raw, item)
    if window is None:
        return []
    lower, end, upper = window
    streams: dict[tuple[str, str], dict[datetime, list[SeriesPoint]]] = defaultdict(lambda: defaultdict(list))
    for row in raw.workout_heart_rates:
        if (row.metric != "heart_rate" or row.unit != "bpm" or row.source != "zepp" or row.day != item["local_day"]
                or row.source_scope != "device" or not (row.device_id or "").strip()
                or row.source_field not in _FIELDS or row.qualification != "device_observed"
                or row.is_daily_summary or row.is_daily_feature or row.sample_count != 1
                or not _number(row.value) or not 25 <= row.value <= 240):
            continue
        stamp, fetched = _stamp(row.observed_at), _stamp(row.fetched_at)
        if stamp and fetched and lower <= stamp <= upper and stamp <= fetched <= _stamp(raw.as_of):
            streams[(row.device_id, row.source_field)][stamp].append(row)
    # Resolve inventory aliases only after each exact stream has been paired.
    owners = defaultdict(set)
    for record in raw.device_inventory:
        identity = record.get("device_id")
        if record.get("source") == "zepp" and identity:
            for alias in [identity, *(record.get("aliases") or [])]:
                if alias:
                    owners[str(alias).upper()].add(identity)
    by_device = defaultdict(list)
    for (device, _), stream in streams.items():
        if result := _pair(stream, end, upper):
            matches = owners.get(device.upper(), set())
            owner = next(iter(matches)) if len(matches) == 1 else device
            by_device[owner].append(result)
    output = []
    for device, label in report_device_labels(raw, by_device).items():
        best = max(by_device[device], key=lambda r: (r["sample_count"], r["source_field"] == "SEC_HR", r["device_id"]))
        best["device_label"] = label
        best["physical_device_id"] = device
        best["workout_fetched_at"] = _stamp(item["data"]["fetched_at"])
        if (item.get("detail") or {}).get("pauses"):
            best["pause_fetched_at"] = _stamp(item["detail"]["fetched_at"])
        if item["data"].get("paused_time_seconds") is None:
            best["limitations"].append("pause_coverage_unknown")
        output.append(best)
    return output
