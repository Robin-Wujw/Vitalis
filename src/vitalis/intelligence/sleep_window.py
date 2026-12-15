"""Descriptive observations inside the account's main sleep interval."""
from collections import defaultdict
from datetime import UTC, datetime
from math import ceil
from statistics import median

from vitalis.time import local_sleep_window

from .contracts import SleepWindowObservation
from .profile import RawDailyProfile, SeriesPoint

_STREAMS = {
    "spo2": ("extra.spo2", "%", 50, 100),
    "respiratory_rate": ("RespiratoryRate.measurements", "brpm", 4, 60),
}


def _utc(stamp: datetime) -> datetime:
    return stamp.astimezone(UTC) if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def _eligible(p: SeriesPoint) -> bool:
    if (p.source != "zepp" or p.metric not in _STREAMS or p.qualification != "vendor_recorded"
            or p.is_daily_summary or p.is_daily_feature or not isinstance(p.observed_at, datetime)
            or not isinstance(p.fetched_at, datetime)):
        return False
    field, unit, low, high = _STREAMS[p.metric]
    if (p.source_field != field or p.unit != unit or isinstance(p.value, bool)
            or not isinstance(p.value, (int, float)) or not low <= p.value <= high):
        return False
    if p.source_scope == "device":
        return bool(p.device_id)
    return not p.device_id and p.source_scope in {"unknown", "user_summary", "user_fused"}


def _priority(p: SeriesPoint) -> int:
    if p.source_scope in {"user_summary", "user_fused"}:
        return 2
    # Zepp already publishes a single respiratory value per minute on this stream.
    if p.metric == "respiratory_rate" and p.source_scope == "unknown":
        return 1
    return 0


def sleep_window_observations(raw: RawDailyProfile) -> list[SleepWindowObservation]:
    sleep = raw.sleep_by_day.get(raw.day) or {}
    if sleep.get("source") != "zepp" or sleep.get("source_scope") not in {"user_summary", "user_fused"}:
        return []
    window = local_sleep_window(raw.day, sleep.get("bedtime"), sleep.get("wake_time"), raw.timezone_name)
    if not window:
        return []
    start, end = map(_utc, window)
    cutoff = _utc(raw.as_of)
    if end > cutoff:
        return []
    minutes = ceil((end - start).total_seconds() / 60)
    groups = defaultdict(lambda: defaultdict(list))
    for point in raw.sleep_window_samples:
        if not _eligible(point):
            continue
        stamp = _utc(point.observed_at)
        if start <= stamp < end and stamp <= _utc(point.fetched_at) <= cutoff:
            slot = int((stamp - start).total_seconds() // 60)
            groups[point.metric][slot].append(point)

    observations = []
    for metric in _STREAMS:
        # Count each minute once, but retain provenance for all agreeing sources.
        samples = []
        values = []
        for rows in groups[metric].values():
            priority = max(map(_priority, rows))
            selected = [p for p in rows if _priority(p) == priority]
            if len({p.value for p in selected}) == 1:
                values.append(selected[0].value)
                samples.extend(selected)
        if len(values) < 20:
            continue
        observations.append(SleepWindowObservation(
            metric=metric, unit=samples[0].unit, sleep_day=raw.day, source="zepp",
            source_scopes=sorted({p.source_scope for p in samples}),
            contributing_device_ids=sorted({p.device_id for p in samples if p.device_id}),
            source_field=samples[0].source_field, qualification="vendor_recorded",
            window_start=start, window_end=end, window_minutes=minutes,
            first_observed_at=min(_utc(p.observed_at) for p in samples),
            observed_at=max(_utc(p.observed_at) for p in samples),
            fetched_at=max(_utc(p.fetched_at) for p in samples),
            sample_count=len(values), coverage_ratio=round(len(values) / minutes, 4),
            median=round(float(median(values)), 1),
        ))
    return observations
