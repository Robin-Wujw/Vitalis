"""Load normalized records into an analysis-ready, identity-isolated profile."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
import logging
from statistics import median
import sys
from typing import TYPE_CHECKING

from vitalis.intelligence.contracts import (
    Coverage,
    DataQuality,
    DeviceValidity,
    MeasurementFact,
    EnergyObservation,
    Provenance,
    SampleWindowSummary,
    QualityFlag,
    QualityStatus,
    ProfileSource,
    Sex,
    TrainingPreferences,
    UserProfile,
    WakeCorroboration,
)
if TYPE_CHECKING:
    from vitalis.adapters.persistence import HealthRepository

from vitalis.domain.features import DAILY_FEATURE_METRICS, DETAIL_DAYS
from vitalis.time import local_day, local_day_utc_bounds, local_sleep_window, local_timezone
from .facts import facts_for_day
from .localization import QUALITY_LABELS, SIGNAL_LABELS, labels
from .open_health.common import OpenHealthObservation
from .report_periods import resolve_month_period


PROFILE_SAMPLE_METRICS = (
    "weight", "height", "bmi",
    "hrv_rmssd",
    "hrv_sdnn",
    "spo2",
    "spo2_apnea_low",
    "readiness",
    "physical_readiness",
    "mental_readiness",
    "hrv_readiness",
    "rhr_readiness",
    "skin_temp_readiness",
    "ahi_readiness",
    "afib_readiness",
    "skin_temp_delta",
    "skin_temp_baseline_delta",
    "sleep_hrv",
    "sleep_rhr",
    "hrv_baseline",
    "rhr_baseline",
    "hybrid_charge",
    "physical_charge",
    "mental_charge",
    "stress",
)
PROFILE_HISTORY_DAYS = 180
DETAIL_WORKOUTS_PER_FAMILY = 8
log = logging.getLogger("vitalis.intelligence.profile")


@dataclass(frozen=True, slots=True)
class SeriesPoint:
    metric: str
    value: float
    unit: str
    day: date
    observed_at: datetime | date
    source: str
    source_scope: str
    device_id: str | None = None
    source_field: str | None = None
    # A daily feature stands for ``sample_count`` samples of one local day;
    # a single sample leaves the summary fields unset.
    sample_count: int = 1
    observed_minutes: int | None = None
    last_value: float | None = None
    first_observed_at: datetime | None = None
    maximum: float | None = None
    fetched_at: datetime | None = None
    qualification: str | None = None
    is_daily_summary: bool = False
    journal_record_id: str | None = None

    @property
    def is_daily_feature(self) -> bool:
        return self.observed_minutes is not None


@dataclass
class RawDailyProfile:
    user_id: str
    day: date
    as_of: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    timezone_name: str | None = None
    training_history_coverage: dict = field(default_factory=dict)
    report_context: dict = field(default_factory=dict)
    series: dict[str, list[SeriesPoint]] = field(default_factory=dict)
    # Display-only source observations stay outside the account analysis series.
    sleep_window_samples: list[SeriesPoint] = field(default_factory=list)
    heart_rate_samples: list[SeriesPoint] = field(default_factory=list)
    # Separate physical-device measurements, exclusively for descriptive
    # workout recovery. Never feed account signals, readiness, or baselines.
    workout_heart_rates: list[SeriesPoint] = field(default_factory=list)
    chart_samples: dict[str, list[SeriesPoint]] = field(default_factory=dict)
    chart_naps: dict[date, list[dict]] = field(default_factory=dict)
    chart_band_records: list[dict] = field(default_factory=list)
    chart_inputs: dict = field(default_factory=dict)
    chart_baselines: dict = field(default_factory=dict)
    report_chart_raw: RawDailyProfile | None = field(default=None, repr=False)
    # Device-data watermark from the same response that last wrote this sleep;
    # later independent heart-rate uploads cannot confirm an older sleep read.
    heart_rate_seen_until: datetime | None = None
    # Request start of that complete, successful sleep response.
    sleep_checked_at: datetime | None = None
    wake_corroboration: WakeCorroboration | None = None
    sleep_by_day: dict[date, dict] = field(default_factory=dict)
    activity_by_day: dict[date, dict] = field(default_factory=dict)
    training_by_day: dict[date, dict] = field(default_factory=dict)
    workouts: list[dict] = field(default_factory=list)
    running_model_baselines: dict[str, dict] = field(default_factory=dict)
    running_model_samples_complete: bool = True
    feedback_by_workout: dict[tuple[str, str], list] = field(default_factory=dict)
    training_preferences: TrainingPreferences | None = None
    user_profile: UserProfile = field(default_factory=lambda: UserProfile(user_id=""))
    device_models: dict[str, str] = field(default_factory=dict)
    device_inventory: list[dict] = field(default_factory=list)
    dense_heart_rate_coverage: dict[str, dict] = field(default_factory=dict)
    facts: dict[str, list[MeasurementFact]] = field(default_factory=dict)
    energy_observations: list[EnergyObservation] = field(default_factory=list)
    sample_window_summaries: dict[str, SampleWindowSummary] = field(default_factory=dict)
    daytime_windows: list[SeriesPoint] = field(default_factory=list)
    data_quality: DataQuality | None = None
    open_health_observations: list[OpenHealthObservation] = field(default_factory=list)
    open_health_load_workouts: list = field(default_factory=list)
    open_health_load_queried_days: list[date] = field(default_factory=list)
    open_health_load_upstream_coverage_verified: bool = False
    open_health_load_truncated: bool = False
    open_health_rhr_by_day: dict[date, float] = field(default_factory=dict)
    open_health_input_failed: bool = False


class ProfileLoader:
    """Build one local identity's profile without cross-user reconciliation."""

    def __init__(
        self,
        repo: HealthRepository,
        *,
        detail_days: int = DETAIL_DAYS,
        shadow_inputs: bool = False,
    ):
        """``shadow_inputs`` adds the open-health inputs the off-peak batch
        needs; the daily report path leaves them out."""
        self.repo = repo
        self.detail_days = max(1, detail_days)
        self.shadow_inputs = shadow_inputs

    def load(
        self,
        user_id: str,
        day: date,
        history_days: int = PROFILE_HISTORY_DAYS,
        profile: UserProfile | None = None,
        as_of: datetime | None = None,
        timezone_name: str | None = None,
    ) -> RawDailyProfile:
        start = day - timedelta(days=history_days - 1)
        cutoff = as_of or datetime.now(timezone.utc)
        cutoff = cutoff.replace(tzinfo=timezone.utc) if cutoff.tzinfo is None else cutoff.astimezone(timezone.utc)
        zone_name = timezone_name or str(local_timezone())
        raw = RawDailyProfile(
            user_id=user_id,
            day=day,
            as_of=cutoff,
            timezone_name=zone_name,
        )
        raw.user_profile = profile or self.repo.user_profile(user_id)
        raw.training_preferences = self.repo.training_preferences(user_id)
        raw.sleep_by_day = _records_by_day(self.repo.sleep_range(user_id, start, day))
        day_start, day_end = local_day_utc_bounds(day, zone_name)
        raw.sleep_checked_at, raw.heart_rate_seen_until = self.repo.sleep_confirmation(
            user_id, day_start, day_end, cutoff,
        )
        raw.wake_corroboration = self.repo.wake_corroboration(
            user_id, day, timezone_name=zone_name, until=cutoff,
            checked_at=raw.sleep_checked_at, data_until=raw.heart_rate_seen_until,
        )
        raw.activity_by_day = _records_by_day(self.repo.activity_range(user_id, start, day))
        raw.training_by_day = _records_by_day(self.repo.training_range(user_id, start, day))
        coverage_start = min(
            start,
            day - timedelta(days=55),
            resolve_month_period(day).reference_start,
        )
        raw.training_history_coverage = self.repo.training_history_coverage(
            user_id, coverage_start, day, cutoff, timezone_name=zone_name
        )
        verified = _coverage_dates(raw.training_history_coverage.get("verified_days", []))
        raw.training_history_coverage["prior_7d_verified"] = all(
            day - timedelta(days=offset) in verified
            for offset in range(1, 8)
        )

        self._add_record_series(raw)
        self._add_daily_metrics(raw, start)
        self._add_sample_metrics(raw, start)
        self._add_heart_rate_samples(raw, start)
        self._add_sample_window_summaries(raw)
        if not self.shadow_inputs:
            self._add_daytime_windows(raw, start)
        self._add_chart_inputs(raw, start)
        if self.shadow_inputs:
            try:
                self._add_open_health_inputs(raw)
            except Exception:
                # Shadow-only inputs must never prevent the core profile from loading.
                raw.open_health_input_failed = True
                log.exception("open health input loading failed: user=%s day=%s", user_id, day)
        self._add_device_context(raw)
        workout_rows = [
            row
            for row in self.repo.workouts(user_id, start, day, timezone_name=zone_name)
            if row.started_at and start <= local_day(row.started_at, raw.timezone_name) <= day
            and _observed_key(row.started_at) <= cutoff.replace(tzinfo=None)
        ]
        detail_keys: list[tuple[str, str]] = []
        for workout_type in ("running", "strength"):
            family_rows = [
                row for row in workout_rows
                if row.detail_synced
                and row.started_at
                and local_day(row.started_at, raw.timezone_name) >= day - timedelta(days=41 if workout_type == "running" else 27)
                and str((row.data or {}).get("type") or "").lower() == workout_type
            ]
            detail_keys.extend(
                (row.source, row.workout_id)
                for row in (family_rows if workout_type == "running" else family_rows[:DETAIL_WORKOUTS_PER_FAMILY])
            )
        samples_by_workout: dict[tuple[str, str], list] = defaultdict(list)
        model_samples = self.repo.workout_metric_samples_for_workouts(user_id, detail_keys, limit=2_000_001)
        raw.running_model_samples_complete = len(model_samples) < 2_000_001
        for sample in model_samples:
            samples_by_workout[(sample.source, sample.workout_id)].append(sample)
        workout_keys = [(row.source, row.workout_id) for row in workout_rows]
        exercises_by_workout = self.repo.strength_exercises_for_workout_keys(
            user_id, workout_keys
        )
        raw.workouts = [
            {
                "workout_id": row.workout_id,
                "started_at": row.started_at,
                "source": row.source,
                "vendor_source": row.vendor_source,
                "local_day": (
                    local_day(row.started_at, raw.timezone_name)
                    if row.started_at else None
                ),
                "detail_available": row.detail_synced,
                "detail": row.detail or None,
                "samples": samples_by_workout.get((row.source, row.workout_id), []),
                "confirmed_exercises": exercises_by_workout.get(
                    (row.source, row.workout_id), []
                ),
                "data": row.data or {},
            }
            for row in workout_rows
        ]
        if not self.shadow_inputs:
            self._add_workout_heart_rates(raw)
        raw.running_model_baselines = self.repo.running_performance_baselines(user_id, day, cutoff)
        linked = {
            (r.linked_workout_source, r.linked_workout_id): r
            for r in self.repo.recommendations(user_id, start, day)
            if r.linked_workout_source and r.linked_workout_id
            and r.completed_at and _observed_key(r.completed_at) <= cutoff.replace(tzinfo=None)
        }
        for workout in raw.workouts:
            recommendation = linked.get((workout["source"], workout["workout_id"]))
            if recommendation and _observed_key(recommendation.created_at) < _observed_key(workout["started_at"]):
                plan = recommendation.decision.action_plan
                expected = str(workout["data"].get("type") or "").upper()
                candidates = [p for p in (plan.primary_session, plan.optional_session) if p and p.session_type == expected]
                if len(candidates) == 1:
                    workout["training_target"] = {"recommendation_id": recommendation.id,
                        "recorded_at": recommendation.created_at, "session": candidates[0].model_dump(mode="python")}
        self._add_energy_observations(raw)
        raw.facts = facts_for_day(raw)
        raw.data_quality = self._quality(raw)
        raw.report_context = {
            "source_mode": self.repo.source_mode(user_id),
            "as_of": cutoff.isoformat(),
            "timezone": raw.timezone_name,
            "target_date": day.isoformat(),
            "target_day_complete": day < local_day(cutoff, raw.timezone_name),
            "training_history": raw.training_history_coverage,
            "latest_observations": {
                metric: max(points, key=lambda item: _observed_key(item.observed_at)).observed_at.isoformat()
                for metric, points in raw.series.items() if points
            },
            "observation_time_note": "日期级汇总仅表示所属日期，不代表精确测量时刻；生成时间不等于数据更新时间。",
        }
        return raw

    def _add_open_health_inputs(self, raw: RawDailyProfile) -> None:
        """Build isolated nightly observations and the explicit 42-day load input."""
        nightly_start = raw.day - timedelta(days=27)
        nightly_days = [
            nightly_start + timedelta(days=index) for index in range(28)
        ]

        def stream_key(point: SeriesPoint) -> tuple[str, str, str | None]:
            return point.source, point.source_scope, point.device_id

        fused_rmssd_streams: dict[
            tuple[str, str, str | None], dict[date, list[SeriesPoint]]
        ] = defaultdict(lambda: defaultdict(list))
        for point in raw.series.get("sleep_hrv", []):
            if (
                nightly_start <= point.day <= raw.day
                and point.value > 0
                and _is_vendor_fused_stream(stream_key(point))
            ):
                fused_rmssd_streams[stream_key(point)][point.day].append(point)
        canonical_fused_rmssd = _canonical_stream(
            fused_rmssd_streams, required_day=raw.day
        )

        rmssd_streams: dict[tuple[str, str, str | None], dict[date, list[SeriesPoint]]] = defaultdict(lambda: defaultdict(list))
        for point in raw.series.get("hrv_rmssd", []):
            sleep_day = _sleep_day_for_point(
                point, raw.sleep_by_day, raw.timezone_name
            )
            if (
                sleep_day is not None
                and nightly_start <= sleep_day <= raw.day
                and point.value > 0
            ):
                rmssd_streams[stream_key(point)][sleep_day].append(point)

        valid_rmssd_streams = {}
        for key, by_day in rmssd_streams.items():
            valid_days = {
                observation_day: points
                for observation_day, points in by_day.items()
                if len(points) >= 3 and _observed_span_minutes(points) >= 30
            }
            if valid_days:
                valid_rmssd_streams[key] = valid_days
        canonical_rmssd = _canonical_stream(
            valid_rmssd_streams, required_day=raw.day
        )

        rhr_streams: dict[tuple[str, str, str | None], dict[date, list[SeriesPoint]]] = defaultdict(lambda: defaultdict(list))
        for metric in ("sleep_rhr", "resting_hr"):
            candidate: dict[tuple[str, str, str | None], dict[date, list[SeriesPoint]]] = defaultdict(lambda: defaultdict(list))
            for point in raw.series.get(metric, []):
                if nightly_start <= point.day <= raw.day and point.value > 0:
                    candidate[stream_key(point)][point.day].append(point)
            if candidate:
                rhr_streams = candidate
                break
        canonical_rhr = _canonical_stream(rhr_streams, required_day=raw.day)
        resp_streams: dict[tuple[str, str, str | None], dict[date, list[SeriesPoint]]] = defaultdict(lambda: defaultdict(list))
        for point in raw.series.get("respiratory_rate", []):
            if nightly_start <= point.day <= raw.day and point.value > 0:
                resp_streams[stream_key(point)][point.day].append(point)
        canonical_resp = _canonical_stream(resp_streams, required_day=raw.day)

        observations = []
        for observation_day in nightly_days:
            sleep = raw.sleep_by_day.get(observation_day, {})
            source_key = (
                canonical_fused_rmssd
                or canonical_rmssd
                or canonical_rhr
                or canonical_resp
            )
            if canonical_fused_rmssd:
                rmssd_points = fused_rmssd_streams.get(
                    canonical_fused_rmssd, {}
                ).get(observation_day, [])
                rmssd_span = None
            else:
                rmssd_points = (
                    valid_rmssd_streams.get(canonical_rmssd, {})
                    if canonical_rmssd else {}
                ).get(observation_day, [])
                if not (
                    len(rmssd_points) >= 3
                    and _observed_span_minutes(rmssd_points) >= 30
                ):
                    rmssd_points = []
                rmssd_span = (
                    _observed_span_minutes(rmssd_points) if rmssd_points else None
                )
            rhr_key = canonical_rhr if canonical_rhr == source_key else None
            resp_key = canonical_resp if canonical_resp == source_key else None
            rhr_points = (rhr_streams.get(rhr_key, {}) if rhr_key else {}).get(observation_day, [])
            resp_points = (resp_streams.get(resp_key, {}) if resp_key else {}).get(observation_day, [])
            observations.append(OpenHealthObservation.model_validate({
                "date": observation_day,
                "rmssd_ms": _median_value(rmssd_points),
                "rhr_bpm": _median_value(rhr_points),
                "respiratory_rate": _median_value(resp_points),
                "sleep_minutes": _numeric(sleep.get("sleep_duration")),
                "time_in_bed_minutes": _numeric(sleep.get("time_in_bed_minutes")),
                "bedtime": sleep.get("bedtime"),
                "wake_time": sleep.get("wake_time"),
                "nap_minutes": _numeric(sleep.get("nap_minutes")),
                "naps_known": bool(sleep.get("naps_known")) or _numeric(sleep.get("nap_minutes")) is not None or sleep.get("has_nap") is not None,
                "source": source_key[0] if source_key else str(sleep.get("source", "zepp")),
                "source_scope": source_key[1] if source_key else "nightly_observation",
                "device_id": source_key[2] if source_key else None,
                "sleep_source": str(sleep.get("source", "zepp")),
                "sleep_source_scope": str(sleep.get("source_scope", "normalized_daily_record")),
                "sleep_device_id": sleep.get("device_id") or None,
                "sample_count": (
                    None if canonical_fused_rmssd else len(rmssd_points) or None
                ),
                "span_minutes": rmssd_span,
            }))
        raw.open_health_observations = observations

        load_start = raw.day - timedelta(days=41)
        sex = raw.user_profile.sex
        hrmax = raw.user_profile.confirmed_hrmax_bpm
        load_profile_ready = (
            sex is not None
            and sex.value == Sex.MALE
            and sex.source == ProfileSource.USER_CONFIRMED
            and hrmax is not None
            and hrmax.source == ProfileSource.USER_CONFIRMED
        )
        raw.open_health_load_workouts = (
            self.repo.open_health_load_inputs(
                raw.user_id,
                load_start,
                raw.day,
                metric="heart_rate",
                timezone_name=raw.timezone_name,
                as_of=raw.as_of,
            )
            if load_profile_ready
            else []
        )
        raw.open_health_load_truncated = bool(
            getattr(raw.open_health_load_workouts, "truncated", False)
        )
        verified_days = _coverage_dates(
            raw.training_history_coverage.get("verified_days", [])
        )
        target_days = {
            load_start + timedelta(days=offset)
            for offset in range((raw.day - load_start).days + 1)
        }
        raw.open_health_load_queried_days = sorted(verified_days & target_days)
        raw.open_health_load_upstream_coverage_verified = (
            target_days <= verified_days
            and not raw.training_history_coverage.get("truncated", False)
            and not raw.training_history_coverage.get("budget_exhausted", False)
        )
        if getattr(raw.open_health_load_workouts, "summary_truncated", False):
            raw.open_health_load_queried_days = []
            raw.open_health_load_upstream_coverage_verified = False
        raw.open_health_rhr_by_day = {}
        for metric in ("sleep_rhr", "resting_hr"):
            values = _canonical_daily_values(
                raw.series.get(metric, []), load_start, raw.day
            )
            if values:
                raw.open_health_rhr_by_day = values
                break

    def _add_device_context(self, raw: RawDailyProfile) -> None:
        raw.device_inventory = [{"source": row.source, "device_id": row.device_id, "model": row.model,
                                 "aliases": list(row.aliases or [])}
                                for row in self.repo.devices(raw.user_id) if row.device_id]
        raw.device_models = {row["device_id"].upper(): row["model"] for row in raw.device_inventory}
        alias_models = defaultdict(set)
        for row in raw.device_inventory:
            for alias in row["aliases"]:
                alias_models[str(alias).upper()].add(row["model"])
        for alias, models in alias_models.items():
            if len(models) == 1:
                raw.device_models.setdefault(alias, next(iter(models)))
        start = raw.day - timedelta(days=27)
        files = self.repo.dense_data_files(
            raw.user_id, "second_heart_rate", start, raw.day, limit=20_000
        )
        range_start, _ = local_day_utc_bounds(start, raw.timezone_name)
        _, range_end = local_day_utc_bounds(raw.day, raw.timezone_name)
        day_start, day_end = local_day_utc_bounds(raw.day, raw.timezone_name)
        range_start = range_start.replace(tzinfo=None)
        range_end = range_end.replace(tzinfo=None)
        day_start = day_start.replace(tzinfo=None)
        day_end = day_end.replace(tzinfo=None)
        for row in files:
            if not row.device_id:
                continue
            device_id = row.device_id.upper()
            item = raw.dense_heart_rate_coverage.setdefault(device_id, {
                "file_count_28d": 0,
                "covered_days": set(),
                "intervals_28d": [],
                "today_intervals": [],
                "payload_decoded": False,
            })
            item["file_count_28d"] += 1
            if row.date:
                item["covered_days"].add(row.date)
            if row.start_utc and row.end_utc and row.end_utc > row.start_utc:
                interval = (
                    max(row.start_utc, range_start),
                    min(row.end_utc, range_end),
                )
                if interval[1] > interval[0]:
                    item["intervals_28d"].append(interval)
                today_interval = (
                    max(row.start_utc, day_start),
                    min(row.end_utc, day_end),
                )
                if today_interval[1] > today_interval[0]:
                    item["today_intervals"].append(today_interval)
            item["payload_decoded"] = (
                item["payload_decoded"] or row.parse_status == "decoded"
            )
        for item in raw.dense_heart_rate_coverage.values():
            item["coverage_seconds_28d"] = _merged_interval_seconds(
                item.pop("intervals_28d")
            )
            item["today_coverage_seconds"] = _merged_interval_seconds(
                item.pop("today_intervals")
            )
        # A similar prefix/suffix is not evidence of the same physical device.
        # Unmatched observed identifiers remain separately visible in chart routes.

    def _add_record_series(self, raw: RawDailyProfile) -> None:
        for day, record in raw.sleep_by_day.items():
            source = record.get("source", "zepp")
            scope = record.get("source_scope", "normalized_daily_record")
            device_id = record.get("device_id") or None
            for metric, field, unit in (
                ("sleep_duration", "sleep_duration", "min"),
                ("deep_sleep", "deep_sleep", "min"),
                ("rem_sleep", "rem_sleep", "min"),
                ("light_sleep", "light_sleep", "min"),
                ("awake", "awake", "min"),
                ("sleep_score", "sleep_score", "score"),
                ("sleep_wake_count", "wake_count", "count"),
                ("sleep_latency_minutes", "sleep_latency_minutes", "min"),
                ("out_of_bed_delay_minutes", "out_of_bed_delay_minutes", "min"),
                ("time_in_bed_minutes", "time_in_bed_minutes", "min"),
                ("sleep_efficiency_percent", "sleep_efficiency_percent", "%"),
            ):
                # SleepRecord keeps an explicit zero distinct from an absent stage.
                _append(
                    raw,
                    metric,
                    record.get(field),
                    unit,
                    day,
                    source,
                    scope,
                    device_id,
                    source_field=f"sleep.{field}",
                    fetched_at=_summary_datetime(record.get("fetched_at")),
                    qualification="verified_timing_identity" if field in {
                        "sleep_latency_minutes", "out_of_bed_delay_minutes",
                        "time_in_bed_minutes", "sleep_efficiency_percent"} else None,
                )
            window = local_sleep_window(
                day, record.get("bedtime"), record.get("wake_time"),
                raw.timezone_name,
            )
            if window is not None:
                bedtime, wake_time = window
                bedtime_minutes = bedtime.hour * 60 + bedtime.minute
                # A local midnight origin keeps 23:55 and 00:05 adjacent.
                bedtime_offset = (bedtime_minutes + 720) % 1440 - 720
                for metric, value, field in (
                    ("sleep_bedtime_offset_minutes", bedtime_offset, "bedtime"),
                    ("sleep_wake_time_minutes", wake_time.hour * 60 + wake_time.minute, "wake_time"),
                ):
                    _append(
                        raw, metric, value, "min_from_midnight", day, source,
                        scope, device_id, source_field=f"sleep.{field}",
                    )
        for day, record in raw.activity_by_day.items():
            source = record.get("source", "zepp")
            scope = record.get("source_scope", "normalized_daily_record")
            device_id = record.get("device_id") or None
            for metric, field, unit in (
                ("steps", "steps", "steps"),
                ("distance_km", "distance_km", "km"),
                ("active_minutes", "active_minutes", "min"),
                ("calories", "calories", "kcal"),
            ):
                value = record.get(field)
                if _record_field_observed(record, field, value):
                    _append(
                        raw, metric, value, unit, day, source, scope, device_id,
                        source_field=f"activity.{field}",
                    )
            resting_hr = record.get("resting_hr")
            if _record_field_observed(record, "resting_hr", resting_hr):
                _append(
                    raw, "resting_hr", resting_hr, "bpm", day, source, scope, device_id,
                    source_field="activity.resting_hr", positive=True,
                )
        for day, record in raw.training_by_day.items():
            source = record.get("source", "canonical_workouts")
            scope = record.get("source_scope", "normalized_daily_record")
            device_id = record.get("device_id") or None
            _append(
                raw,
                "training_load",
                record.get("total_load"),
                "load",
                day,
                source,
                scope,
                device_id,
                source_field="training.total_load",
            )
            _append(
                raw,
                "training_duration",
                record.get("total_duration"),
                "min",
                day,
                source,
                scope,
                device_id,
                source_field="training.total_duration",
            )

    def _add_daily_metrics(self, raw: RawDailyProfile, start: date) -> None:
        for row in self.repo.daily_metrics(raw.user_id, start, raw.day):
            source_scope = row.source_scope
            metric = row.metric
            value = row.value
            unit = row.unit
            if metric == "distance":
                if unit == "m":
                    metric, value, unit = "distance_km", value / 1000, "km"
                elif unit == "km":
                    metric = "distance_km"
                else:
                    continue
            _append(
                raw,
                metric,
                value,
                unit,
                row.date,
                row.source,
                source_scope,
                row.device_id or None,
                positive=False,
                source_field=row.source_field or f"daily.{metric}",
                observed_at=row.observed_at,
                fetched_at=row.fetched_at,
                qualification=row.qualification,
                is_daily_summary=True,
            )

    def _add_sample_metrics(self, raw: RawDailyProfile, start: date) -> None:
        start_at, _ = local_day_utc_bounds(start, raw.timezone_name)
        _, end_at = local_day_utc_bounds(raw.day, raw.timezone_name)
        end_at = min(end_at - timedelta(microseconds=1), raw.as_of)
        if end_at < start_at:
            return
        # Dense streams read full samples only for the detail days; older
        # days come from the daily features written with the samples.
        detail_start = max(start, raw.day - timedelta(days=self.detail_days - 1))
        detail_start_at, _ = local_day_utc_bounds(detail_start, raw.timezone_name)
        for metric in PROFILE_SAMPLE_METRICS:
            sample_start_at = start_at
            if metric in DAILY_FEATURE_METRICS:
                sample_start_at = detail_start_at
                features = self.repo.daily_features(
                    raw.user_id, metric, start, detail_start - timedelta(days=1),
                    timezone_name=raw.timezone_name,
                )
                covered = {
                    (row.day, row.source, row.source_scope, row.device_id or None, row.unit)
                    for row in features
                }
                # A vendor daily summary in the same stream is one value among
                # a day's many samples; next to a single feature it would weigh
                # as much as all of them, so the feature stands for that day.
                if covered and metric in raw.series:
                    raw.series[metric] = [
                        point for point in raw.series[metric]
                        if not point.is_daily_summary
                        or (point.day, point.source, point.source_scope, point.device_id, point.unit) not in covered
                    ]
                for row in features:
                    raw.series.setdefault(metric, []).append(SeriesPoint(
                        metric=metric,
                        value=row.median,
                        unit=_intern(row.unit),
                        day=row.day,
                        observed_at=row.last_observed_at,
                        source=_intern(row.source),
                        source_scope=_intern(row.source_scope),
                        device_id=_intern(row.device_id or None),
                        source_field=f"sample.{metric}",
                        sample_count=row.sample_count,
                        observed_minutes=row.observed_minutes,
                        last_value=row.last_value,
                        first_observed_at=row.first_observed_at,
                        maximum=row.maximum,
                    ))
            if end_at < sample_start_at:
                continue
            for row in self.repo.metric_sample_rows(
                raw.user_id, metric, sample_start_at, end_at
            ):
                _append(
                    raw,
                    row.metric,
                    row.value,
                    row.unit,
                    local_day(row.timestamp, raw.timezone_name),
                    row.source,
                    row.source_scope,
                    row.device_id or None,
                    observed_at=row.timestamp,
                    positive=False,
                    source_field=row.source_field or f"sample.{row.metric}",
                    fetched_at=row.fetched_at,
                    qualification=row.qualification,
                )

        raw.sleep_window_samples = [p for p in raw.series.get("spo2", [])
                                    if not p.is_daily_feature and not p.is_daily_summary]
        # The daily respiratory summary cannot identify observations during sleep.
        # Read only the two local days which can contain the wake-date window.
        previous_start, _ = local_day_utc_bounds(raw.day - timedelta(days=1), raw.timezone_name)
        for row in self.repo.metric_sample_rows(
            raw.user_id, "respiratory_rate", max(start_at, previous_start), end_at
        ):
            raw.sleep_window_samples.append(SeriesPoint(
                row.metric, row.value, row.unit, local_day(row.timestamp, raw.timezone_name),
                row.timestamp, row.source, row.source_scope, row.device_id or None,
                source_field=row.source_field, fetched_at=row.fetched_at, qualification=row.qualification,
            ))

    def _add_energy_observations(self, raw: RawDailyProfile) -> None:
        """Materialize one canonical daily energy stream plus separate workouts."""
        from .activity import stream_priority, workout_calories_kcal

        by_day: dict[date, dict[tuple, list[SeriesPoint]]] = defaultdict(
            lambda: defaultdict(list)
        )
        for point in raw.series.get("calories", []):
            by_day[point.day][(
                point.source, point.source_scope, point.device_id, point.unit,
            )].append(point)

        observations: list[EnergyObservation] = []
        for observation_day, streams in by_day.items():
            if not streams:
                continue
            stream = max(streams, key=stream_priority)
            points = streams[stream]
            observations.append(EnergyObservation(
                metric="calories",
                value=round(float(median(point.value for point in points)), 3),
                unit=stream[3],
                observed_at=max(points, key=lambda point: _observed_key(point.observed_at)).observed_at,
                provenance=Provenance(
                    source=stream[0], source_scope=stream[1], device_id=stream[2],
                ),
                role="unspecified",
                source_field=next(
                    (point.source_field for point in points if point.source_field),
                    "series.calories",
                ),
                estimated=True,
                limitations=["energy_role_unverified"],
            ))

        for workout in raw.workouts:
            value = workout_calories_kcal(workout.get("data") or {})
            if value is None:
                continue
            started_at = workout.get("started_at")
            workout_day = workout.get("local_day")
            if workout_day is None and isinstance(started_at, datetime):
                workout_day = local_day(started_at, raw.timezone_name)
            if not isinstance(workout_day, date):
                continue
            source = str(workout.get("source") or "unknown")
            observations.append(EnergyObservation(
                metric="calories",
                value=value,
                unit="kcal",
                observed_at=started_at if isinstance(started_at, datetime) else workout_day,
                provenance=Provenance(
                    source=source, source_scope="workout_summary", device_id=None,
                ),
                role="workout",
                source_field="workout.calories",
                estimated=True,
                limitations=["vendor_energy_estimate"],
            ))
        raw.energy_observations = sorted(
            observations,
            key=lambda item: (
                _observed_key(item.observed_at), item.role, item.provenance.source,
                item.provenance.source_scope, item.provenance.device_id or "",
            ),
        )

    def _add_daytime_windows(self, raw: RawDailyProfile, start: date) -> None:
        from .daytime import DAYTIME_WINDOWS, REFERENCE_DAYS, completed_windows, summarize_daytime_samples

        windows = completed_windows(raw)
        if not windows:
            return
        zone = local_timezone(raw.timezone_name)
        for metric in ("heart_rate", "stress"):
            for offset in range(min(REFERENCE_DAYS, (raw.day - start).days) + 1):
                day = raw.day - timedelta(days=offset)
                rows = self.repo.daytime_sample_rows(
                    raw.user_id, metric, datetime.combine(day, time(DAYTIME_WINDOWS[0][0]), zone),
                    datetime.combine(day, time(windows[-1][1]), zone), raw.as_of,
                )
                summaries = summarize_daytime_samples(rows, raw.timezone_name, keep_partial=not offset)
                raw.daytime_windows.extend(summaries)
                if not offset and not any(not point.partial for point in summaries):
                    break  # Display-only fragments need no history.

    def _add_sample_window_summaries(self, raw: RawDailyProfile) -> None:
        """Load target-day sample windows without treating them as all-day coverage."""
        start_at, _ = local_day_utc_bounds(raw.day, raw.timezone_name)
        _, end_at = local_day_utc_bounds(raw.day, raw.timezone_name)
        end_at = min(end_at, raw.as_of)
        if end_at <= start_at:
            return
        rows = self.repo.metric_window_summaries(
            raw.user_id,
            ("heart_rate", "stress"),
            start_at,
            end_at,
            as_of=raw.as_of,
        )
        from .activity import stream_priority

        selected: dict[str, dict] = {}
        for row in rows:
            metric = str(row.get("metric") or "")
            if metric not in {"heart_rate", "stress"}:
                continue
            candidate = {
                **row,
                "source": str(row.get("source") or "unknown"),
                "source_scope": str(row.get("source_scope") or "unknown"),
                "device_id": row.get("device_id") or None,
                "unit": str(row.get("unit") or ""),
            }
            current = selected.get(metric)
            candidate_key = stream_priority((
                candidate["source"], candidate["source_scope"],
                candidate["device_id"], candidate["unit"],
            ))
            current_key = (
                stream_priority((
                    current["source"], current["source_scope"],
                    current["device_id"], current["unit"],
                )) if current else None
            )
            if current is None or candidate_key > current_key:
                selected[metric] = candidate
        raw.sample_window_summaries = {
            metric: SampleWindowSummary(
                metric=metric,
                unit=row["unit"],
                provenance=Provenance(
                    source=row["source"],
                    source_scope=row["source_scope"],
                    device_id=row["device_id"],
                ),
                sample_count=max(int(row.get("sample_count") or 0), 0),
                observed_minutes=max(int(row.get("observed_minutes") or 0), 0),
                first_observed_at=_summary_datetime(row.get("first_observed_at")),
                last_observed_at=_summary_datetime(row.get("last_observed_at")),
                minimum=_summary_number(row.get("minimum")),
                maximum=_summary_number(row.get("maximum")),
                average=_summary_number(row.get("average")),
                truncated=bool(row.get("truncated", False)),
                limitations=list(row.get("limitations") or []),
            )
            for metric, row in selected.items()
        }

    def _add_chart_inputs(self, raw: RawDailyProfile, start: date) -> None:
        """Load bounded recent detail for charts, without widening analysis reads."""
        start_at, _ = local_day_utc_bounds(raw.day, raw.timezone_name)
        _, end_at = local_day_utc_bounds(raw.day, raw.timezone_name)
        cutoff = min(end_at - timedelta(microseconds=1), raw.as_of)
        if cutoff >= start_at:
            raw.chart_samples["heart_rate"] = [
                SeriesPoint("heart_rate", float(value), unit, local_day(stamp, raw.timezone_name),
                            stamp, source, scope, device)
                for stamp, value, source, scope, device, unit in self.repo.heart_rate_minute_medians(
                    raw.user_id, start_at, cutoff
                )
            ]
            for metric in ("stress", "hrv_rmssd", "hybrid_charge", "physical_charge", "mental_charge"):
                raw.chart_samples[metric] = [p for p in raw.series.get(metric, [])
                    if p.day == raw.day and isinstance(p.observed_at, datetime) and not p.is_daily_feature]
            # Minute respiration is kept out of the daily analysis series.
            raw.chart_samples["respiratory_rate"] = [
                p for p in raw.sleep_window_samples if p.metric == "respiratory_rate" and p.day == raw.day
            ]
        band_records = getattr(self.repo, "band_source_records", None)
        if callable(band_records):
            raw.chart_band_records = band_records(raw.user_id, start, raw.day, as_of=raw.as_of)
        naps = getattr(self.repo, "nap_range", None)
        if callable(naps):
            raw.chart_naps = naps(raw.user_id, start, raw.day, raw.as_of)
        inputs = getattr(self.repo, "chart_input_snapshot", None)
        if callable(inputs):
            raw.chart_inputs = inputs(raw.user_id, start, raw.day, as_of=raw.as_of, timezone_name=raw.timezone_name)

    def _add_workout_heart_rates(self, raw: RawDailyProfile) -> None:
        from .workout_recovery import recovery_window

        for item in raw.workouts:
            bounds = recovery_window(raw, item)
            if bounds is None:
                continue
            start, _, end = bounds
            for row in self.repo.workout_heart_rate_rows(raw.user_id, start, end, raw.as_of):
                raw.workout_heart_rates.append(SeriesPoint(
                    "heart_rate", row.value, "bpm", item["local_day"], row.timestamp, "zepp", "device", row.device_id,
                    source_field=row.source_field or "SEC_HR", qualification="device_observed",
                    fetched_at=row.fetched_at, journal_record_id=row.journal_record_id,
                ))

    def _add_heart_rate_samples(self, raw: RawDailyProfile, start: date) -> None:
        heart_rate_start = max(start, raw.day - timedelta(days=27))
        minute_values: dict[
            tuple[datetime, str, str, str | None, str], float
        ] = {}
        for sleep_day, record in raw.sleep_by_day.items():
            if not heart_rate_start <= sleep_day <= raw.day:
                continue
            window = local_sleep_window(
                sleep_day,
                record.get("bedtime"),
                record.get("wake_time"),
                raw.timezone_name,
            )
            if window is None:
                continue
            start_at, end_at = (
                value.astimezone(timezone.utc) for value in window
            )
            end_at = min(end_at, raw.as_of)
            if end_at <= start_at:
                continue
            for minute, value, source, source_scope, device_id, unit in (
                self.repo.heart_rate_minute_medians(
                    raw.user_id, start_at, end_at
                )
            ):
                minute_values[(
                    minute,
                    source,
                    source_scope,
                    device_id,
                    unit,
                )] = value
        raw.heart_rate_samples = [
            SeriesPoint(
                metric="heart_rate",
                value=float(value),
                unit=_intern(unit),
                day=local_day(minute, raw.timezone_name),
                observed_at=minute,
                source=_intern(source),
                source_scope=_intern(source_scope),
                device_id=_intern(device_id),
            )
            for (minute, source, source_scope, device_id, unit), value
            in sorted(
                minute_values.items(),
                key=lambda item: (
                    item[0][0],
                    item[0][1],
                    item[0][2],
                    item[0][3] or "",
                    item[0][4],
                ),
            )
        ]

    def _quality(self, raw: RawDailyProfile) -> DataQuality:
        # HRV is optional for the profile as a whole; recovery/HRV analyzers
        # retain their own gates and report insufficient data when needed.
        required = ["sleep_duration"]
        missing = []
        if not _has_day(raw.series.get("sleep_duration", []), raw.day):
            missing.append("sleep_duration")

        if not missing:
            status = QualityStatus.SUFFICIENT
        elif len(missing) < len(required):
            status = QualityStatus.PARTIAL
        else:
            status = QualityStatus.INSUFFICIENT

        coverage = []
        for metric, points in sorted(raw.series.items()):
            if not points:
                continue
            observed = sorted((point.observed_at for point in points), key=_observed_key)
            coverage.append(Coverage(
                metric=metric,
                sample_count=sum(point.sample_count for point in points),
                distinct_days=len({point.day for point in points}),
                first_observed_at=observed[0],
                last_observed_at=observed[-1],
                device_ids=sorted({point.device_id for point in points if point.device_id}),
            ))

        flags = [
            QualityFlag(
                code="MISSING_REQUIRED_SIGNAL",
                severity="error",
                detail=f"缺少当天{SIGNAL_LABELS.get(metric, metric)}观测值。",
            )
            for metric in missing
        ]
        identity = self.repo.identity_context(raw.user_id)
        if identity["shared_local_user_count"] > 1:
            flags.append(QualityFlag(
                code="SOURCE_IDENTITY_SHARED",
                severity="warning",
                detail=(
                    "同一厂商身份关联了多个本地用户；本档案仅使用当前指定用户，"
                    "未合并其他历史。"
                ),
            ))
        if any(
            point.source_scope == "device" and not point.device_id
            for points in raw.series.values()
            for point in points
        ):
            flags.append(QualityFlag(
                code="UNKNOWN_DEVICE_ATTRIBUTION",
                severity="warning",
                detail="部分设备级观测值缺少设备标识。",
            ))
        device_ids = sorted({
            point.device_id
            for points in raw.series.values()
            for point in points
            if point.device_id
        } | set(raw.dense_heart_rate_coverage))
        return DataQuality(
            status=status,
            status_label=QUALITY_LABELS[status.value],
            required_signals=required,
            required_signal_labels=labels(required, SIGNAL_LABELS),
            missing_required_signals=missing,
            missing_required_signal_labels=labels(missing, SIGNAL_LABELS),
            coverage=coverage,
            flags=flags,
            device_validity=[_device_validity(raw, device_id) for device_id in device_ids],
        )


def _numeric(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _in_sleep_window(
    point: SeriesPoint,
    record: dict,
    *,
    sleep_day: date | None = None,
    timezone_name: str | None = None,
) -> bool:
    if not isinstance(point.observed_at, datetime):
        return False
    window = local_sleep_window(
        sleep_day or point.day,
        record.get("bedtime"),
        record.get("wake_time"),
        timezone_name,
    )
    if window is None:
        return False
    start, end = window
    timestamp = point.observed_at
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return start <= timestamp.astimezone(timezone.utc) < end


def _sleep_day_for_point(
    point: SeriesPoint,
    records: dict[date, dict],
    timezone_name: str | None = None,
) -> date | None:
    for candidate in (point.day, point.day + timedelta(days=1)):
        record = records.get(candidate)
        if record and _in_sleep_window(
            point,
            record,
            sleep_day=candidate,
            timezone_name=timezone_name,
        ):
            return candidate
    return None


def _observed_span_minutes(points: list[SeriesPoint]) -> float:
    timestamps = [point.observed_at for point in points if isinstance(point.observed_at, datetime)]
    if len(timestamps) < 2:
        return 0.0
    return (max(timestamps) - min(timestamps)).total_seconds() / 60.0


def _median_value(points: list[SeriesPoint]) -> float | None:
    return float(median(point.value for point in points)) if points else None


def _canonical_stream(
    streams: dict, *, required_day: date | None = None
) -> tuple | None:
    candidates = [
        key for key in streams
        if required_day is None or required_day in streams[key]
    ]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda key: (
            int(_is_vendor_fused_stream(key)),
            len(streams[key]),
            sum(len(points) for points in streams[key].values()),
            tuple(value or "" for value in key),
        ),
    )


def _is_vendor_fused_stream(key: tuple[str, str, str | None]) -> bool:
    source, scope, device_id = key
    return (
        source == "zepp"
        and scope in {"user_fused", "user_summary"}
    )


def _canonical_daily_values(
    points: list[SeriesPoint], start: date, end: date
) -> dict[date, float]:
    streams: dict[tuple[str, str, str | None], dict[date, list[SeriesPoint]]] = defaultdict(lambda: defaultdict(list))
    for point in points:
        if start <= point.day <= end and point.value > 0:
            streams[(point.source, point.source_scope, point.device_id)][point.day].append(point)
    key = _canonical_stream(streams)
    if key is None:
        return {}
    return {
        day: float(median(item.value for item in values))
        for day, values in streams[key].items()
    }


def _coverage_dates(values) -> set[date]:
    """Normalize ledger dates before comparing them with local calendar days."""
    output = set()
    for value in values or []:
        if type(value) is date:
            output.add(value)
            continue
        try:
            output.add(date.fromisoformat(str(value)[:10]))
        except (TypeError, ValueError):
            continue
    return output


def _records_by_day(records: list[dict]) -> dict[date, dict]:
    output = {}
    for record in records:
        value = record.get("date")
        if isinstance(value, str):
            value = date.fromisoformat(value)
        if isinstance(value, date):
            output[value] = record
    return output


def _merged_interval_seconds(intervals: list[tuple[datetime, datetime]]) -> float:
    if not intervals:
        return 0.0
    ordered = sorted(intervals)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        previous_start, previous_end = merged[-1]
        if start <= previous_end:
            merged[-1] = (previous_start, max(previous_end, end))
        else:
            merged.append((start, end))
    return sum((end - start).total_seconds() for start, end in merged)


def report_device_labels(raw: RawDailyProfile, identifiers: Iterable[str]) -> dict[str, str]:
    """Keep parallel devices distinct without exposing their identifiers in text."""
    def normalized(value):
        return "".join(c for c in str(value).casefold() if c.isalnum())

    ids = set(identifiers)
    hidden = {normalized(key) for key in ids}
    for row in raw.device_inventory:
        hidden.update(normalized(k) for k in [row.get("device_id"), *(row.get("aliases") or [])] if k)
    models = {}
    for key in sorted(ids):
        model = raw.device_models.get(key.upper())
        text = normalized(model or "")
        models[key] = model if text and not any(k and k in text for k in hidden) else "设备"
    counts = Counter(models.values())
    return {key: f"{label} {i}" if label == "设备" or counts[label] > 1 else label
            for i, (key, label) in enumerate(models.items(), 1)}


def device_label(raw: RawDailyProfile, device_id: str | None) -> str:
    if not device_id:
        return "来源未标识设备"
    model = raw.device_models.get(device_id.upper())
    if model:
        return model
    all_ids = sorted({
        point.device_id
        for points in raw.series.values()
        for point in points
        if point.device_id
    } | set(raw.dense_heart_rate_coverage))
    index = all_ids.index(device_id) if device_id in all_ids else len(all_ids)
    return f"未识别设备 {chr(ord('A') + min(index, 25))}"


def device_measurement_site(raw: RawDailyProfile, device_id: str | None) -> str:
    model = raw.device_models.get((device_id or "").upper(), "").lower()
    if "helio strap" in model:
        return "upper_arm"
    if "balance 2" in model:
        return "wrist"
    return "unknown"


def _device_validity(raw: RawDailyProfile, device_id: str) -> DeviceValidity:
    label = device_label(raw, device_id)
    site = device_measurement_site(raw, device_id)
    if site == "upper_arm":
        return DeviceValidity(
            device_id=device_id,
            device_label=label,
            measurement_site=site,
            status="LIMITED_BY_EVIDENCE",
            evidence_refs=[
                "ARM_PPG_OH1_2019",
                "ARM_WRIST_PPG_2025",
                "PPG_ERROR_SOURCES_2020",
                "PRV_HRV_REVIEW_2013",
            ],
            limitations=[
                "上臂 PPG 形态有外部心率验证，但不是 Helio Strap 型号专项验证",
                "PPG 脉率变异性不能在所有场景下等同于 ECG HRV",
            ],
        )
    if site == "wrist":
        return DeviceValidity(
            device_id=device_id,
            device_label=label,
            measurement_site=site,
            status="LIMITED_BY_EVIDENCE",
            evidence_refs=["WRIST_PPG_META_2020", "PPG_ERROR_SOURCES_2020"],
            limitations=["腕部 PPG 误差随活动类型和运动伪影变化"],
        )
    return DeviceValidity(
        device_id=device_id,
        device_label=label,
        measurement_site="unknown",
    )


def _intern(value):
    """Share the few distinct source/unit/device strings across many points."""
    return sys.intern(value) if isinstance(value, str) else value


def _append(
    raw: RawDailyProfile,
    metric: str,
    value: object,
    unit: str,
    day: date,
    source: str,
    source_scope: str,
    device_id: str | None = None,
    *,
    observed_at: datetime | date | None = None,
    positive: bool = False,
    source_field: str | None = None,
    fetched_at: datetime | None = None,
    qualification: str | None = None,
    is_daily_summary: bool = False,
) -> None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return
    numeric = float(value)
    if positive and numeric <= 0:
        return
    raw.series.setdefault(metric, []).append(SeriesPoint(
        metric=_intern(metric),
        value=numeric,
        unit=_intern(unit),
        day=day,
        observed_at=observed_at or day,
        source=_intern(source),
        source_scope=_intern(source_scope),
        device_id=_intern(device_id),
        source_field=_intern(source_field),
        fetched_at=fetched_at,
        qualification=qualification,
        is_daily_summary=is_daily_summary,
    ))


def _record_field_observed(record: dict, field: str, value: object) -> bool:
    observed_fields = record.get("observed_fields")
    if isinstance(observed_fields, (list, tuple, set)):
        if field in observed_fields:
            return True
        if observed_fields:
            return False
    if isinstance(observed_fields, dict):
        return bool(observed_fields.get(field))
    # Positive values in pre-marker JSON remain usable; legacy zero is unknown.
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def _summary_number(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _summary_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _has_day(points: list[SeriesPoint], day: date) -> bool:
    return any(point.day == day for point in points)


def _observed_key(value: datetime | date) -> datetime:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    return datetime.combine(value, time.min)
