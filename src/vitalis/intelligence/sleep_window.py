"""Descriptive observations inside the account's main sleep interval."""
from collections import defaultdict
from datetime import UTC, datetime
from math import ceil
from statistics import median

from vitalis.time import local_sleep_window

from .contracts import SleepWindowObservation
from .localization import ZEPP_CLOUD_RESPIRATION
from .profile import RawDailyProfile, SeriesPoint, report_device_labels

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
    # Zepp uploads one rate per minute without its local device identity.
    # The cloud series alone does not establish an account fusion algorithm.
    return p.metric == "respiratory_rate" and not p.device_id and p.source_scope in {
        "unknown", "user_summary", "user_fused",
    }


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
            groups[point.metric, point.source_scope, point.device_id][slot].append(point)

    labels = report_device_labels(raw, (key for _, _, key in groups if key))
    observations = []
    for (metric, scope, device), slots in sorted(groups.items(), key=lambda item: (
        item[0][0] != "spo2", item[0][1], item[0][2] or "",
    )):
        # Count each sampled minute once. A disputed minute is not a new value.
        samples = [max(rows, key=lambda p: _utc(p.fetched_at)) for rows in slots.values()
                   if len({p.value for p in rows}) == 1]
        if len(samples) < 20:
            continue
        label = labels.get(device) or (ZEPP_CLOUD_RESPIRATION if scope == "unknown" else "Zepp 账户")
        observations.append(SleepWindowObservation(
            metric=metric, unit=samples[0].unit, sleep_day=raw.day, source="zepp",
            source_scope=scope, device_id=device, device_label=label,
            source_field=samples[0].source_field, qualification="vendor_recorded",
            window_start=start, window_end=end, window_minutes=minutes,
            first_observed_at=min(_utc(p.observed_at) for p in samples),
            observed_at=max(_utc(p.observed_at) for p in samples),
            fetched_at=max(_utc(p.fetched_at) for p in samples),
            sample_count=len(samples), coverage_ratio=round(len(samples) / minutes, 4),
            median=round(float(median(p.value for p in samples)), 1),
        ))
    return observations
