"""Within-person, same-clock observations. They never enter the recovery score."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from math import isfinite
from statistics import median
from zoneinfo import ZoneInfo

from .profile import RawDailyProfile, SeriesPoint


DAYTIME_WINDOWS = ((9, 12), (12, 14), (14, 18), (18, 21))
REFERENCE_DAYS = 28
MINIMUM_DAYS = 14
POST_WORKOUT = timedelta(hours=1)
# Unit, source field, original qualification, plausible bounds, minimum change.
_METRICS = {
    "heart_rate": ("bpm", "band_data.data_hr", None, 25, 240, 8),
    "stress": ("score", "all_day_stress.data", "vendor_selected", 0, 100, 10),
}


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def completed_windows(raw: RawDailyProfile) -> list[tuple[int, int]]:
    if not raw.timezone_name:
        return []
    zone = ZoneInfo(raw.timezone_name)
    return [(a, b) for a, b in DAYTIME_WINDOWS
            if datetime.combine(raw.day, time(b), zone) <= _utc(raw.as_of)]


def _qualified(row) -> bool:
    if row.metric not in _METRICS:
        return False
    unit, field, qualification, low, high, _ = _METRICS[row.metric]
    return (
        row.source == "zepp" and row.source_scope in {"user_fused", "user_summary"}
        and row.unit == unit and row.source_field == field and row.qualification == qualification
        and isinstance(row.fetched_at, datetime) and low <= row.value <= high
    )


@dataclass(frozen=True, slots=True)
class DaytimePoint(SeriesPoint):
    partial: bool = False


def summarize_daytime_samples(rows, timezone_name: str, *, keep_partial: bool = False) -> list[DaytimePoint]:
    """Keep only one median per clock window and stream, never individual seconds."""
    zone = ZoneInfo(timezone_name)
    groups = defaultdict(lambda: defaultdict(list))
    for row in rows:
        if not _qualified(row) or _utc(row.timestamp) > _utc(row.fetched_at):
            continue
        local = _utc(row.timestamp).astimezone(zone)
        window = next((w for w in DAYTIME_WINDOWS if w[0] <= local.hour < w[1]), None)
        if window:
            key = (local.date(), window, row.metric, row.source_scope, row.device_id or None)
            groups[key][local.hour * 60 + local.minute].append(row)
    output = []
    for (day, (a, b), metric, scope, device), minutes in groups.items():
        # A burst must not cover the entire window or outweigh another minute.
        # Conflicting values for the same band clock slot have no winner.
        if metric == "heart_rate":
            minutes = {k: v for k, v in minutes.items() if len({r.value for r in v}) == 1}
        bins = Counter(m // 30 for m in minutes)
        partial = any(bins[i] < 2 for i in range(2 * a, 2 * b))
        if partial and not (keep_partial and metric == "heart_rate" and len(minutes) >= 2):
            continue
        valid = [row for group in minutes.values() for row in group]
        unit, field, qualification, *_ = _METRICS[metric]
        output.append(DaytimePoint(
            metric, median(median(r.value for r in group) for group in minutes.values()), unit, day,
            max(_utc(r.timestamp) for r in valid), "zepp", scope, device, source_field=field,
            qualification=qualification, sample_count=len(valid), observed_minutes=len(minutes),
            first_observed_at=min(_utc(r.timestamp) for r in valid),
            fetched_at=max(_utc(r.fetched_at) for r in valid), partial=partial,
        ))
    return output


def _stamp(value) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return _utc(value) if isinstance(value, datetime) else None


def _training_intervals(raw: RawDailyProfile, zone: ZoneInfo) -> list[tuple[datetime, datetime]]:
    """Only recorded activity can be excluded. Missing times do not imply rest."""
    intervals = []
    counts = Counter()
    cutoff = _utc(raw.as_of)
    for workout in raw.workouts:
        data = workout.get("data") or {}
        fetched = _stamp(workout.get("fetched_at") or data.get("fetched_at"))
        if workout.get("source") != "zepp" or (fetched and fetched > cutoff):
            continue
        start = _stamp(workout.get("started_at"))
        if not start or start > cutoff:
            continue
        day = start.astimezone(zone).date()
        counts[day] += 1
        end = _stamp(data.get("ended_at"))
        if not end or end <= start:
            seconds = data.get("elapsed_time_seconds") or (data.get("duration") or 0) * 60
            end = (start + timedelta(seconds=seconds)
                   if isinstance(seconds, (int, float)) and isfinite(seconds) and 0 < seconds <= 86400
                   else datetime.combine(day + timedelta(days=1), time.min, zone))
        intervals.append((start, end + POST_WORKOUT))
    for day, record in raw.training_by_day.items():
        # Derived summaries count the exact workouts inspected above. A nested
        # fetched_at can disqualify one even though it appears in that count.
        fetched = _stamp(record.get("fetched_at"))
        if record.get("source") != "zepp" or (fetched and fetched > cutoff):
            continue
        if (record.get("workout_count") or 0) > counts[day]:
            intervals.append((datetime.combine(day, time.min, zone),
                              datetime.combine(day + timedelta(days=1), time.min, zone)))
    return intervals


def _observation(point, expected_minutes):
    return dict(
        source=point.source, source_scope=point.source_scope, device_id=point.device_id,
        source_field=point.source_field, qualification=point.qualification, unit=point.unit,
        first_observed_at=_utc(point.first_observed_at).isoformat(),
        observed_at=_utc(point.observed_at).isoformat(), fetched_at=_utc(point.fetched_at).isoformat(),
        sample_count=point.sample_count, observed_minutes=point.observed_minutes,
        expected_minutes=expected_minutes, value=point.value,
        minute_coverage_ratio=round(point.observed_minutes / expected_minutes, 4),
    )


def _compare(raw, zone, metric, a, b, excluded):
    output = {"status": "INSUFFICIENT_DATA", "direction": None, "unit": _METRICS[metric][0]}
    if raw.day in excluded:
        return {**output, "reason": "training_overlap"}
    streams = defaultdict(lambda: defaultdict(list))
    partial = []
    for p in raw.daytime_windows:
        if (p.metric != metric or p.day in excluded or not _qualified(p)
                or not 0 <= (raw.day - p.day).days <= REFERENCE_DAYS
                or _utc(p.fetched_at) > _utc(raw.as_of) or not p.first_observed_at
                or not isinstance(p.observed_at, datetime) or (p.observed_minutes or 0) < 2):
            continue
        start = datetime.combine(p.day, time(a), zone)
        end = datetime.combine(p.day, time(b), zone)
        if not start <= _utc(p.first_observed_at) <= _utc(p.observed_at) < end or _utc(p.observed_at) > _utc(p.fetched_at):
            continue
        if isinstance(p, DaytimePoint) and p.partial:
            if metric == "heart_rate" and p.day == raw.day:
                partial.append(p)
            continue  # Never use partial observations as comparators or reference days.
        if p.observed_minutes >= 4 * (b - a):
            streams[(p.source_scope, p.device_id)][p.day].append(p)
    # A tie is ambiguous. Never build a baseline by stitching streams together.
    candidates = [{d: rows[0] for d, rows in stream.items() if len(rows) == 1}
                  for stream in streams.values() if len(stream.get(raw.day, [])) == 1]
    candidates.sort(key=len, reverse=True)
    if not candidates and len(partial) == 1 and not any(raw.day in stream for stream in streams.values()):
        output["partial_observation"] = _observation(partial[0], (b - a) * 60)
    if not candidates or (len(candidates) > 1 and len(candidates[0]) == len(candidates[1])):
        return {**output, "reason": "ambiguous_stream" if candidates else "insufficient_current_samples"}
    current = candidates[0].pop(raw.day)
    history = list(candidates[0].values())
    output.update(_observation(current, (b - a) * 60))
    output.update(
        reference_days=len(history), coverage_ratio=round(len(history) / REFERENCE_DAYS, 4),
        reference_sample_count=sum(p.sample_count for p in history),
        reference_observed_minutes=sum(p.observed_minutes for p in history),
    )
    if history:
        output.update(
            reference_first_observed_at=min(_utc(p.first_observed_at) for p in history).isoformat(),
            reference_last_observed_at=max(_utc(p.observed_at) for p in history).isoformat(),
            reference_fetched_at=max(_utc(p.fetched_at) for p in history).isoformat(),
        )
    if len(history) < MINIMUM_DAYS:
        return {**output, "reason": "insufficient_reference_days"}
    center = median(p.value for p in history)
    mad = median(abs(p.value - center) for p in history)
    threshold = max(_METRICS[metric][-1], 2 * 1.4826 * mad)
    difference = current.value - center
    output.update(status="AVAILABLE", reference=center, mad=mad, threshold=threshold, difference=difference,
                  direction="above" if difference >= threshold else "below" if difference <= -threshold else "near")
    return output


def _description(window):
    readings = []
    for metric in window["elevated"]:
        point = window["metrics"][metric]
        name, unit = ("心率", "次/分") if metric == "heart_rate" else ("Zepp 压力", "分")
        readings.append(f"{name}中位数 {point['value']:g} {unit}（平时 {point['reference']:g}，{point['reference_days']} 天可比）")
    caveat = "两者可能相关，也会受活动影响。" if len(readings) > 1 else "日常活动也会影响读数。"
    return f"{window['window_label']} {'、'.join(readings)}，高于过去 28 天的同一时段。{caveat}"


def daytime_summary(raw: RawDailyProfile, *, show_context: bool = False) -> dict:
    """Report completed local windows. These descriptive changes are not independent votes."""
    result = {
        "status": "INSUFFICIENT_DATA", "date_basis": "calendar_day", "date": raw.day.isoformat(),
        "timezone": raw.timezone_name, "as_of": _utc(raw.as_of).isoformat(),
        "reference_start": (raw.day - timedelta(days=REFERENCE_DAYS)).isoformat(),
        "reference_end": (raw.day - timedelta(days=1)).isoformat(), "window_days": REFERENCE_DAYS,
        "windows": [], "elevated_windows": [], "summary": None,
    }
    closed = completed_windows(raw)
    if not closed:
        return result
    zone = ZoneInfo(raw.timezone_name)
    training = _training_intervals(raw, zone)
    for a, b in closed:
        excluded = set()
        for offset in range(REFERENCE_DAYS + 1):
            day = raw.day - timedelta(days=offset)
            start, end = datetime.combine(day, time(a), zone), datetime.combine(day, time(b), zone)
            if any(x < end and y > start for x, y in training):
                excluded.add(day)
        metrics = {metric: _compare(raw, zone, metric, a, b, excluded) for metric in _METRICS}
        elevated = [metric for metric, item in metrics.items() if item["direction"] == "above"]
        label = f"{a:02}:00–{b:02}:00"
        window = {"start_hour": a, "end_hour": b, "window_label": label, "metrics": metrics, "elevated": elevated,
                  "reference_days_excluded_for_training": len(excluded - {raw.day})}
        result["windows"].append(window)
        if any(item["status"] == "AVAILABLE" for item in metrics.values()):
            result["status"] = "AVAILABLE"
        if elevated:
            result["elevated_windows"].append(label)
            result["summary"] = _description(window)
    if show_context and not result["summary"]:
        # All comparable periods, in chronological order. Do not pick a peak
        # or lower the alert threshold when an overnight change is present.
        readings = []
        for window in result["windows"]:
            item = window["metrics"]["heart_rate"]
            if item["status"] == "AVAILABLE":
                readings.append(f"{window['window_label']} {item['value']:g}（平时 {item['reference']:g}，{item['reference_days']} 天可比）")
        if readings:
            result["summary"] = ("分时心率中位数（次/分） " + "、".join(readings)
                                 + "。与过去 28 天同段相比，未达到偏高提醒门槛。日常活动也会影响心率。")
    return result
