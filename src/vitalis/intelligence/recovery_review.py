"""Replay qualified nights at one cutoff. Descriptive only, with no decision vote."""

from collections import defaultdict
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from itertools import groupby
from math import isfinite
from typing import Literal

from pydantic import BaseModel, Field

from vitalis.time import local_day

from .contracts import (
    DECISION_POLICY_VERSION, EVIDENCE_VERSION, INTELLIGENCE_VERSION,
    RECOVERY_REVIEW_SCHEMA_VERSION,
)
from .events import body_signal_evaluable
from .profile import RawDailyProfile, SeriesPoint
from .readiness import BODY_SIGNAL_VERSION, body_signal_warning
from .signals import SIGNAL_REGISTRY


WINDOW = 28
_DAY = timedelta(days=1)
# Only these three readings share a Zepp readiness revision. Daily respiration
# and activity resting HR are not interchangeable with that night's readings.
_FIELDS = {
    "sleep_hrv": ("hrv", "sleepHRV"),
    "sleep_rhr": ("resting_hr", "sleepRHR"),
    "skin_temp_delta": ("skin_temperature_delta", "skinTempCalibrated"),
}


class Reading(BaseModel):
    value: float
    unit: str
    source: str
    source_scope: str
    device_id: str | None
    source_field: str
    qualification: str
    observed_at: datetime
    fetched_at: datetime
    baseline: float | None
    reference_start: date
    reference_end: date
    reference_days: int
    coverage_ratio: float
    comparison_nights: int
    compared_values: list[float]
    robust_z: float | None
    percent: float | None


class Minutes(BaseModel):
    day: date
    date_basis: Literal["sleep_day", "activity_day"]
    value: float
    unit: Literal["min"] = "min"
    source: str
    source_scope: str
    device_id: str | None
    source_field: str
    observed_at: date
    fetched_at: datetime | None
    qualification: str | None


class NightSummary(BaseModel):
    day: date
    status: Literal["WATCH", "WARNING", "NO_ALERT", "INSUFFICIENT_DATA"]
    signals: list[str]
    stream: int | None
    limitations: list[str]


class Night(NightSummary):
    readings: dict[str, Reading]
    sleep: Minutes | None
    previous_training: Minutes | None


class TimelineNight(NightSummary):
    values: dict[str, float]
    sleep_minutes: float | None
    prior_activity_day_training_minutes: float | None


class EpisodeWeek(BaseModel):
    """Only the matched part of a Monday-to-Sunday week, never the whole week."""
    week_start: date
    start: date
    end: date
    sleep_days: int
    sleep_coverage: float
    sleep_minutes_range: tuple[float, float] | None


class Episode(BaseModel):
    # First and last trigger, not onset and resolution of an illness.
    start: date
    last_signal: date
    flagged_days: int
    signals: list[str]
    sustained: bool
    week_parts: list[EpisodeWeek]


class ReviewSummary(BaseModel):
    schema_version: Literal["1.0"] = RECOVERY_REVIEW_SCHEMA_VERSION
    intelligence_version: str = INTELLIGENCE_VERSION
    decision_policy_version: str = DECISION_POLICY_VERSION
    evidence_version: str = EVIDENCE_VERSION
    rule: str = BODY_SIGNAL_VERSION
    analysis_run_id: str
    source_mode: Literal["real", "mock", "replay", "unknown"]
    generated_at: datetime
    timezone: str
    period_start: date
    period_end: date
    date_basis: Literal["sleep_day"] = "sleep_day"
    qualification: Literal["retrospective_only"] = "retrospective_only"
    comparable_days: int
    coverage_ratio: float
    observed_days: dict[str, int]
    episodes: list[Episode] = Field(max_length=WINDOW)


class RecoveryReview(ReviewSummary):
    user_id: str
    nights: list[Night] = Field(min_length=WINDOW, max_length=WINDOW)


class RecoveryReviewView(ReviewSummary):
    state: Literal["current", "queued", "running", "stale", "failed"]
    failure_code: str | None
    next_action: str
    last_good_snapshot: dict
    stale_since: datetime | None
    job_id: str | None
    timeline: list[TimelineNight] = Field(min_length=WINDOW, max_length=WINDOW)
    latest: Night
    nights: list[Night] | None = Field(default=None, max_length=7)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _eligible(raw: RawDailyProfile, point: SeriesPoint, metric: str) -> bool:
    definition = SIGNAL_REGISTRY[metric]
    rule = definition.qualification
    return (
        point.metric == metric and point.is_daily_summary and point.source == "zepp"
        and point.source_scope in {"user_summary", "user_fused"}
        and point.unit == definition.unit and point.source_field == _FIELDS[metric][1]
        and point.qualification == "vendor_reference"
        and isinstance(point.observed_at, datetime) and isinstance(point.fetched_at, datetime)
        and local_day(point.observed_at, raw.timezone_name) == point.day
        and _utc(point.observed_at) <= _utc(point.fetched_at) <= _utc(raw.as_of)
        and not isinstance(point.value, bool) and isfinite(point.value) and point.value != 255
        and (rule.minimum is None or point.value >= rule.minimum)
        and (rule.maximum is None or point.value <= rule.maximum)
        and (metric == "skin_temp_delta" or point.value > 0)
    )


def _indexed(raw: RawDailyProfile, start: date):
    """One summary per metric/night. Conflicting revisions or streams abstain."""
    rows = defaultdict(dict)
    gaps = defaultdict(set)
    for metric in _FIELDS:
        for p in raw.series.get(metric, ()):
            if not start <= p.day <= raw.day or not p.is_daily_summary:
                continue
            if not _eligible(raw, p, metric):
                gaps[p.day].add("unqualified_reading")
                continue
            if metric in rows[p.day]:
                gaps[p.day].add("ambiguous_revision")
                rows[p.day][metric] = None
            else:
                rows[p.day][metric] = p
    for day, values in rows.items():
        values = {m: p for m, p in values.items() if p is not None}
        identities = {(p.source_scope, p.device_id, _utc(p.observed_at)) for p in values.values()}
        if len(identities) > 1:
            gaps[day].add("unaligned_streams")
            values = {}
        rows[day] = values
    return rows, gaps


def _minutes(point: SeriesPoint | None, basis: str) -> Minutes | None:
    # Durations are context only. An absent workout summary is not a rest day.
    if point is None or point.unit != "min" or not 0 < point.value <= 1440:
        return None
    return Minutes(day=point.day, date_basis=basis, value=point.value, source=point.source,
                   source_scope=point.source_scope, device_id=point.device_id, source_field=point.source_field,
                   observed_at=point.day, fetched_at=point.fetched_at, qualification=point.qualification)


def _can_test(items: dict, *, watch: bool) -> bool:
    return sum(body_signal_evaluable(k, v, watch=watch) for k, v in items.items()) >= 2


def _night(raw, day, rows, limitations, sleep, training, streams) -> Night:
    points = rows.get(day, {})
    readings = {}
    signals = []
    status = "INSUFFICIENT_DATA"
    stream = None
    if points:
        first = next(iter(points.values()))
        stream = streams.setdefault((first.source_scope, first.device_id), len(streams) + 1)
        # Restrict each rolling reference to this night's actual device and scope.
        series = {m: [q for i in range(30) if (q := rows.get(day - i * _DAY, {}).get(m))
                      and (q.source_scope, q.device_id) == (p.source_scope, p.device_id)]
                  for m, p in points.items()}
        result = body_signal_warning(replace(raw, day=day, series=series))
        signals = [item["fact"] for item in result["evidence"]]
        one = _can_test(result["nightly"], watch=True)
        two = _can_test(result["inputs"], watch=False)
        use_pair = result["warning"] or (not one and two)
        for metric, p in points.items():
            name = _FIELDS[metric][0]
            item = result["inputs" if use_pair else "nightly"][name]
            readings[name] = Reading(
                value=p.value, unit=p.unit, source=p.source, source_scope=p.source_scope,
                device_id=p.device_id, source_field=p.source_field, qualification=p.qualification,
                observed_at=_utc(p.observed_at), fetched_at=_utc(p.fetched_at),
                reference_start=item["reference_start"], reference_end=item["reference_end"],
                reference_days=item["reference_days"], coverage_ratio=item["coverage_ratio"],
                comparison_nights=item["nights"], compared_values=item.get("values", []),
                baseline=item.get("baseline"), robust_z=item.get("robust_z"), percent=item.get("percent"),
            )
            if item["status"] != "AVAILABLE":
                limitations.add("insufficient_reference_or_observations")
            elif name == "skin_temperature_delta" and item["robust_z"] is None:
                limitations.add("flat_temperature_reference")
        if result["warning"]:
            status = "WARNING"
        elif result["watch"]:
            status = "WATCH"
        elif one or two:
            status = "NO_ALERT"
    if status == "INSUFFICIENT_DATA":
        limitations.add("no_evaluable_pair")
    if len(points) < len(_FIELDS):
        limitations.add("incomplete_night")
    return Night(day=day, stream=stream, status=status, signals=signals, readings=readings,
                 sleep=_minutes(sleep.get(day), "sleep_day"),
                 previous_training=_minutes(training.get(day - _DAY), "activity_day"),
                 limitations=sorted(limitations))


def _week_part(monday: date, nights: list[Night]) -> EpisodeWeek:
    sleep = [n.sleep for n in nights if n.sleep is not None]
    streams = {(s.source, s.source_scope, s.device_id, s.qualification) for s in sleep}
    minutes = [s.value for s in sleep]
    return EpisodeWeek(
        week_start=monday, start=nights[0].day, end=nights[-1].day, sleep_days=len(sleep),
        sleep_coverage=round(len(sleep) / len(nights), 4),
        sleep_minutes_range=(min(minutes), max(minutes)) if len(streams) == 1 else None,
    )


def _episodes(nights: list[Night]) -> list[Episode]:
    # Every date has a row, including absent nights, so gaps break a run.
    episodes = []
    for stream, rows in groupby(nights, key=lambda n: n.stream if n.signals else None):
        if stream is None:
            continue
        segment = list(rows)
        weeks = groupby(segment, key=lambda n: n.day - n.day.weekday() * _DAY)
        episodes.append(Episode(
            start=segment[0].day, last_signal=segment[-1].day, flagged_days=len(segment),
            signals=sorted({signal for n in segment for signal in n.signals}),
            sustained=any(n.status == "WARNING" for n in segment),
            week_parts=[_week_part(monday, list(part)) for monday, part in weeks],
        ))
    return episodes


def build_recovery_review(raw: RawDailyProfile, run_id: str) -> RecoveryReview:
    """Consume only the already cutoff-filtered account report source view."""
    start = raw.day - (WINDOW - 1) * _DAY
    rows, gaps = _indexed(raw, start - 29 * _DAY)
    sleep = {p.day: p for p in raw.series.get("sleep_duration", ()) if p.source_field == "sleep.sleep_duration"}
    training = {p.day: p for p in raw.series.get("training_duration", ()) if p.source_field == "training.total_duration"}
    streams = {}
    nights = [_night(raw, d, rows, gaps[d], sleep, training, streams)
              for d in (start + i * _DAY for i in range(WINDOW))]
    count = sum(n.status != "INSUFFICIENT_DATA" for n in nights)
    return RecoveryReview(
        user_id=raw.user_id, analysis_run_id=run_id, generated_at=raw.as_of, timezone=raw.timezone_name,
        source_mode=raw.report_context.get("source_mode") or "unknown",
        period_start=start, period_end=raw.day, comparable_days=count, coverage_ratio=round(count / WINDOW, 4),
        observed_days={name: sum(name in n.readings for n in nights) for name, _ in _FIELDS.values()},
        episodes=_episodes(nights), nights=nights,
    )
