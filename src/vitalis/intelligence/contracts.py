"""Versioned contracts shared by the intelligence engine and its consumers."""

from datetime import date, datetime, timezone
from enum import Enum
from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from vitalis.domain import StrengthSetObservation
from vitalis.domain.models import WorkoutRpe
from vitalis.intelligence.chart_contracts import Chart


DateValue = date


DAILY_SCHEMA_VERSION = "21.0"
WEEKLY_SCHEMA_VERSION = "12.0"
MONTHLY_SCHEMA_VERSION = "8.0"
INTELLIGENCE_VERSION = "25.0"
DECISION_POLICY_VERSION = "13.0"
EVIDENCE_VERSION = "2026-09a"
TRAINING_RESPONSE_SCHEMA_VERSION = "2.0"
PERSONAL_MODEL_SCHEMA_VERSION = "3.0"
ASSOCIATION_SCHEMA_VERSION = "2.0"
USER_PROFILE_SCHEMA_VERSION = "1.0"
AGENT_CONTEXT_SCHEMA_VERSION = "6.0"
RECOVERY_REVIEW_SCHEMA_VERSION = "1.0"
DECISION_EXPLANATION_SCHEMA_VERSION = "1.0"

ProfileValue = TypeVar("ProfileValue")


class Availability(str, Enum):
    AVAILABLE = "AVAILABLE"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"


class QualityStatus(str, Enum):
    SUFFICIENT = "SUFFICIENT"
    PARTIAL = "PARTIAL"
    INSUFFICIENT = "INSUFFICIENT"


class ConfidenceBand(str, Enum):
    NONE = "NONE"
    LOW = "LOW"
    MODERATE = "MODERATE"
    HIGH = "HIGH"


class DecisionAction(str, Enum):
    TRAIN_HARD = "TRAIN_HARD"
    TRAIN_NORMAL = "TRAIN_NORMAL"
    TRAIN_LIGHT = "TRAIN_LIGHT"
    RECOVERY = "RECOVERY"
    REST = "REST"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"


class RecoveryState(str, Enum):
    GOOD = "GOOD"
    NORMAL = "NORMAL"
    SUPPRESSED = "SUPPRESSED"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"


class SleepState(str, Enum):
    ABOVE_BASELINE = "ABOVE_BASELINE"
    NEAR_BASELINE = "NEAR_BASELINE"
    BELOW_BASELINE = "BELOW_BASELINE"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"


class LoadState(str, Enum):
    LOW = "LOW"
    NORMAL = "NORMAL"
    ELEVATED = "ELEVATED"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"


class TrendDirection(str, Enum):
    RISING = "RISING"
    STABLE = "STABLE"
    FALLING = "FALLING"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"


class EventSeverity(str, Enum):
    INFO = "INFO"
    MODERATE = "MODERATE"
    HIGH = "HIGH"


class AnalysisRunStatus(str, Enum):
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class Sex(str, Enum):
    FEMALE = "FEMALE"
    MALE = "MALE"
    INTERSEX = "INTERSEX"
    PREFER_NOT_TO_SAY = "PREFER_NOT_TO_SAY"


class ProfileSource(str, Enum):
    USER_CONFIRMED = "USER_CONFIRMED"


class ProfileField(BaseModel, Generic[ProfileValue]):
    value: ProfileValue
    source: ProfileSource
    confidence: ConfidenceBand
    revision: int = Field(ge=1)
    updated_at: datetime

    @field_validator("source", mode="before")
    @classmethod
    def validate_source(cls, value: object) -> ProfileSource:
        try:
            source = ProfileSource(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("profile field source must be USER_CONFIRMED") from exc
        if source is not ProfileSource.USER_CONFIRMED:
            raise ValueError("profile field source must be USER_CONFIRMED")
        return source


class UserProfile(BaseModel):
    schema_version: Literal["1.0"] = USER_PROFILE_SCHEMA_VERSION
    user_id: str
    revision: int = Field(default=0, ge=0)
    sex: ProfileField[Sex] | None = None
    confirmed_hrmax_bpm: ProfileField[int] | None = None
    sleep_target_minutes: ProfileField[int] | None = None


class UserProfilePatch(BaseModel):
    expected_revision: int = Field(ge=0)
    sex: Sex | None = None
    confirmed_hrmax_bpm: int | None = Field(default=None, ge=100, le=240)
    sleep_target_minutes: int | None = Field(default=None, ge=180, le=900)


class ProfileRevisionConflict(ValueError):
    def __init__(self, expected: int, actual: int):
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"用户档案版本冲突：期望 revision {expected}，当前为 {actual}"
        )


class MissingUserInput(BaseModel):
    field: Literal["sex", "confirmed_hrmax_bpm", "sleep_target_minutes"]
    label: str
    question: str
    reason: str
    blocking: bool = True
    required_for: list[str] = Field(default_factory=list, max_length=4)
    patch_path: Literal["/api/intelligence/profile"] = "/api/intelligence/profile"


class ContextProfile(BaseModel):
    revision: int = Field(ge=0)
    sex: Sex | None = None
    confirmed_hrmax_bpm: int | None = Field(default=None, ge=100, le=240)
    sleep_target_minutes: int | None = Field(default=None, ge=180, le=900)


class RecommendationStatus(str, Enum):
    PLANNED = "PLANNED"
    COMPLETED = "COMPLETED"


class RecoveryOutcome(str, Enum):
    RETURNED_TO_BASELINE = "RETURNED_TO_BASELINE"
    NOT_RETURNED = "NOT_RETURNED"
    CONFOUNDED = "CONFOUNDED"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"


class EventLifecycle(str, Enum):
    DETECTED = "DETECTED"
    PERSISTING = "PERSISTING"
    IMPROVING = "IMPROVING"
    RESOLVED = "RESOLVED"


class Provenance(BaseModel):
    source: str
    source_scope: str = "unknown"
    device_id: str | None = None


class MeasurementFact(BaseModel):
    metric: str
    value: float
    unit: str
    observed_at: datetime | date
    provenance: Provenance

    @field_validator("observed_at", mode="before")
    @classmethod
    def preserve_date_precision(cls, value: object) -> object:
        if isinstance(value, str) and len(value) == 10:
            return date.fromisoformat(value)
        return value


class Coverage(BaseModel):
    metric: str
    sample_count: int = Field(ge=0)
    distinct_days: int = Field(ge=0)
    first_observed_at: datetime | date | None = None
    last_observed_at: datetime | date | None = None
    device_ids: list[str] = Field(default_factory=list)


class QualityFlag(BaseModel):
    code: str
    severity: Literal["info", "warning", "error"]
    detail: str


class DeviceValidity(BaseModel):
    """Evidence metadata, never a synthetic measurement-quality probability."""

    device_id: str
    device_label: str | None = None
    measurement_site: Literal["upper_arm", "wrist", "unknown"] = "unknown"
    status: Literal["UNKNOWN", "SUPPORTED_BY_EVIDENCE", "LIMITED_BY_EVIDENCE"] = "UNKNOWN"
    evidence_refs: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class DataQuality(BaseModel):
    status: QualityStatus
    status_label: str = ""
    required_signals: list[str] = Field(default_factory=list)
    required_signal_labels: list[str] = Field(default_factory=list)
    missing_required_signals: list[str] = Field(default_factory=list)
    missing_required_signal_labels: list[str] = Field(default_factory=list)
    coverage: list[Coverage] = Field(default_factory=list)
    flags: list[QualityFlag] = Field(default_factory=list)
    device_validity: list[DeviceValidity] = Field(default_factory=list)


class BaselineStats(BaseModel):
    status: Availability
    metric: str
    source: str
    source_scope: str
    device_id: str | None
    unit: str
    window_days: Literal[7, 28]
    transform: Literal["identity", "natural_log"] = "identity"
    sample_count: int = Field(ge=0)
    distinct_days: int = Field(ge=0)
    minimum_days: int = Field(ge=1)
    coverage_ratio: float = Field(ge=0, le=1)
    median: float | None = None
    mad: float | None = None
    percentile_25: float | None = None
    percentile_75: float | None = None
    trend_per_day: float | None = None
    reference_value: float | None = Field(
        default=None,
        description="Median expressed in the original measurement unit",
    )


class Deviation(BaseModel):
    metric: str
    baseline_window_days: Literal[7, 21, 28]
    baseline_reference: float | None = None
    unit: str | None = None
    source: str | None = None
    source_scope: str | None = None
    device_id: str | None = None
    percent: float | None = None
    robust_z: float | None = None
    direction: Literal["above", "near", "below", "unknown"] = "unknown"


class TrendFeature(BaseModel):
    metric: str
    metric_label: str
    window_days: Literal[7, 28, 29, 30, 31, 60, 90]
    source: str
    source_scope: str
    device_id: str | None = None
    unit: str
    status: Availability
    status_label: str
    current_distinct_days: int = Field(ge=0)
    previous_distinct_days: int = Field(ge=0)
    minimum_days: int = Field(ge=1)
    coverage_ratio: float = Field(ge=0, le=1)
    period_start: DateValue | None = None
    period_end: DateValue | None = None
    reference_period_start: DateValue | None = None
    reference_period_end: DateValue | None = None
    expected_days: int = Field(default=0, ge=0)
    previous_expected_days: int = Field(default=0, ge=0)
    previous_coverage_ratio: float = Field(default=0, ge=0, le=1)
    comparison_available: bool = False
    comparison_basis: Literal["preceding_window", "unavailable"] = "unavailable"
    current_value: float | None = None
    current_median: float | None = None
    previous_median: float | None = None
    change_percent: float | None = None
    change_absolute: float | None = None
    slope_per_day: float | None = None
    variability_mad: float | None = None
    current_sample_count: int = Field(default=0, ge=0)
    previous_sample_count: int = Field(default=0, ge=0)
    current_expected_samples: int = Field(default=0, ge=0)
    previous_expected_samples: int = Field(default=0, ge=0)
    sample_coverage_ratio: float = Field(default=0, ge=0, le=1)
    previous_sample_coverage_ratio: float = Field(default=0, ge=0, le=1)
    sample_unit: str | None = None
    calendar_semantics: str = "calendar_day"
    qualification: str | None = None
    weight_basis: str | None = None
    exercise_id: str | None = None
    observed_at: datetime | date | None = None
    as_of: datetime | None = None
    direction: TrendDirection
    direction_label: str
    confidence: ConfidenceBand
    confidence_label: str


class HealthEventEvidence(BaseModel):
    fact: str
    fact_label: str
    value: float | str | None = None
    unit: str | None = None


class HealthEvent(BaseModel):
    id: str
    type: str
    type_label: str
    severity: EventSeverity
    severity_label: str
    metric: str | None = None
    metric_label: str | None = None
    start_date: date
    end_date: date
    duration_days: int = Field(ge=1)
    deviation_percent: float | None = None
    baseline_window_days: int | None = None
    confidence: ConfidenceBand
    confidence_label: str
    summary: str
    evidence: list[HealthEventEvidence] = Field(default_factory=list)
    lifecycle: EventLifecycle = EventLifecycle.DETECTED
    lifecycle_label: str = "已发现"
    last_observed_date: date | None = None
    last_evaluated_date: date | None = None
    resolved_at: date | None = None
    acknowledged: bool = False
    acknowledged_at: datetime | None = None


class HealthEventObservation(BaseModel):
    id: str
    analysis_run_id: str
    event_id: str
    user_id: str
    date: DateValue
    detected: bool
    previous_lifecycle: EventLifecycle | None = None
    lifecycle: EventLifecycle
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


EnergyRole = Literal["daily_total", "activity", "workout", "unspecified"]


class ActivityMetric(MeasurementFact):
    baseline_reference: float | None = None
    baseline_window_days: int | None = None
    baseline_distinct_days: int = Field(default=0, ge=0)
    deviation: Deviation | None = None


class EnergyObservation(ActivityMetric):
    role: EnergyRole = "unspecified"
    source_field: str | None = None
    estimated: bool = True
    limitations: list[str] = Field(default_factory=list)


class SampleWindowSummary(BaseModel):
    metric: str
    unit: str
    provenance: Provenance
    sample_count: int = Field(ge=0)
    observed_minutes: int = Field(ge=0)
    first_observed_at: datetime | None = None
    last_observed_at: datetime | None = None
    minimum: float | None = None
    maximum: float | None = None
    average: float | None = None
    truncated: bool = False
    limitations: list[str] = Field(default_factory=list)


class ActivityFeatures(BaseModel):
    status: Availability = Availability.INSUFFICIENT_DATA
    steps: ActivityMetric | None = None
    distance_km: ActivityMetric | None = None
    active_minutes: ActivityMetric | None = None
    energy: list[EnergyObservation] = Field(default_factory=list)
    heart_rate: SampleWindowSummary | None = None
    stress: SampleWindowSummary | None = None
    stress_summary: list[MeasurementFact] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class PeriodActivityMetric(BaseModel):
    metric: str
    unit: str
    provenance: Provenance
    role: EnergyRole | None = None
    source_field: str | None = None
    period_days: int = Field(ge=1)
    available_days: int = Field(ge=0)
    complete_days: int = Field(ge=0)
    previous_available_days: int = Field(default=0, ge=0)
    previous_complete_days: int = Field(default=0, ge=0)
    total: float | None = None
    average: float | None = None
    previous_total: float | None = None
    previous_average: float | None = None
    change_percent: float | None = None
    total_change_percent: float | None = None
    totals_are_partial: bool = True
    limitations: list[str] = Field(default_factory=list)


class WakeCorroboration(BaseModel):
    """One Zepp revision supports the wake time, independently of report metric selection."""

    source: Literal["zepp"] = "zepp"
    sleep_scope: Literal["user_fused"] = "user_fused"
    revision_scope: Literal["user_summary", "device"] = "user_summary"
    wake_at: datetime
    out_of_bed_at: datetime
    duration_minutes: float
    stable_since: datetime
    checked_at: datetime
    revision_at: datetime
    fetched_at: datetime
    reference_window_days: int
    reference_nights: int
    reference_coverage: float = Field(ge=0, le=1)
    median_duration_minutes: float


class SleepFeatures(BaseModel):
    status: Availability
    status_label: str = ""
    duration_minutes: int | None = None
    bedtime: str | None = None
    wake_time: str | None = None
    in_bed_at: datetime | None = None
    out_of_bed_at: datetime | None = None
    sleep_latency_minutes: float | None = Field(default=None, ge=0)
    out_of_bed_delay_minutes: float | None = Field(default=None, ge=0)
    time_in_bed_minutes: float | None = Field(default=None, gt=0)
    sleep_efficiency_percent: float | None = Field(default=None, ge=0, le=100)
    deep_minutes: int | None = None
    light_minutes: int | None = None
    rem_minutes: int | None = None
    awake_minutes: int | None = None
    vendor_sleep_score: int | None = None
    duration_deviation: Deviation | None = None
    regularity_minutes: float | None = None
    wake_count: int | None = Field(default=None, ge=0)
    wake_count_deviation: Deviation | None = None
    stage_timeline_available: bool = False
    stage_slice_count: int = Field(default=0, ge=0)
    usual_duration_minutes: float | None = Field(
        default=None, ge=0,
        description="Median asleep minutes of the 14 nights before; unknown below 5 nights",
    )
    recorded_after_wake_minutes: int | None = Field(
        default=None, ge=0,
        description="Minutes of device data after waking in the same successful sleep response; unknown without data",
    )
    checked_after_wake_minutes: int | None = Field(
        default=None, ge=0,
        description=(
            "Minutes from the wake time to the start of the latest successful read of this sleep from "
            "the source; unknown without a read"
        ),
    )
    finished: bool = Field(
        default=False,
        description="Rechecked after 60 minutes with either a full device hour or corroborated stable sleep",
    )
    wake_corroboration: WakeCorroboration | None = None
    limitations: list[str] = Field(default_factory=list)
    limitation_labels: list[str] = Field(default_factory=list)


class HrvStreamFeature(BaseModel):
    source: str = "unknown"
    source_scope: str = "unknown"
    unit: str = "ms"
    metric: Literal["hrv_rmssd", "hrv_sdnn", "sleep_hrv"]
    device_id: str | None = None
    device_label: str | None = None
    measurement_site: Literal["upper_arm", "wrist", "unknown"] = "unknown"
    value_ms: float
    ln_rmssd: float | None = None
    deviation: Deviation | None = None
    sample_count_today: int = Field(default=0, ge=0)
    baseline_distinct_days: int = Field(default=0, ge=0)
    selected: bool = False


class HrvCurvePoint(BaseModel):
    time: str
    median_ms: float = Field(gt=0)
    sample_count: int = Field(ge=1)


class DailyHrvCurveFeature(BaseModel):
    metric: Literal["hrv_rmssd"] = "hrv_rmssd"
    bin_minutes: Literal[1] = 1
    device_id: str | None = None
    device_label: str
    selection_basis: Literal["widest_target_day_coverage"] = "widest_target_day_coverage"
    sample_count: int = Field(ge=1)
    covered_minutes: int = Field(ge=1, le=1440)
    first_sample_time: str
    last_sample_time: str
    points: list[HrvCurvePoint] = Field(min_length=1, max_length=1440)


class DailySleepHrvPoint(BaseModel):
    date: DateValue
    value_ms: float = Field(gt=0)
    sample_count: int = Field(ge=1)


class DailySleepHrvTrendFeature(BaseModel):
    """One comparable nightly sleep-HRV value per local calendar day."""

    metric: Literal["sleep_hrv"] = "sleep_hrv"
    aggregation: Literal["daily_median"] = "daily_median"
    device_id: str | None = None
    device_label: str
    today_value_ms: float = Field(gt=0)
    today_sample_count: int = Field(ge=1)
    points: list[DailySleepHrvPoint] = Field(min_length=1, max_length=7)


class HeartRateCoverageFeature(BaseModel):
    """Indexed high-frequency coverage; values remain unavailable until decoded."""

    device_id: str
    device_label: str
    measurement_site: Literal["upper_arm", "wrist", "unknown"] = "unknown"
    today_coverage_minutes: float = Field(default=0, ge=0)
    coverage_hours_28d: float = Field(default=0, ge=0)
    covered_days_28d: int = Field(default=0, ge=0, le=28)
    file_count_28d: int = Field(default=0, ge=0)
    payload_decoded: bool = False


class NocturnalHeartRateFeature(BaseModel):
    status: Availability
    status_label: str = ""
    device_id: str | None = None
    device_label: str | None = None
    measurement_site: Literal["upper_arm", "wrist", "unknown"] = "unknown"
    median_bpm: float | None = Field(default=None, ge=1)
    low_5m_bpm: float | None = Field(default=None, ge=1)
    low_5m_time: str | None = None
    first_half_median_bpm: float | None = Field(default=None, ge=1)
    second_half_median_bpm: float | None = Field(default=None, ge=1)
    second_minus_first_bpm: float | None = None
    sample_count: int = Field(default=0, ge=0)
    coverage_ratio: float = Field(default=0, ge=0, le=1)
    baseline_median_bpm: float | None = Field(default=None, ge=1)
    baseline_nights: int = Field(default=0, ge=0, le=28)
    deviation_percent: float | None = None
    direction: Literal["above", "near", "below", "unknown"] = "unknown"


class HrvFeatures(BaseModel):
    status: Availability
    status_label: str = ""
    preferred_metric: Literal["hrv_rmssd", "hrv_sdnn", "sleep_hrv"] | None = None
    preferred_device_id: str | None = None
    preferred_device_label: str | None = None
    preferred_source: str | None = None
    preferred_source_scope: str | None = None
    value_ms: float | None = None
    ln_rmssd: float | None = None
    deviation: Deviation | None = None
    recent_7d_median_ms: float | None = Field(default=None, ge=0)
    previous_7d_median_ms: float | None = Field(default=None, ge=0)
    recent_7d_change_percent: float | None = None
    recent_7d_direction: Literal["above", "near", "below", "unknown"] = "unknown"
    recent_7d_days: int = Field(default=0, ge=0, le=7)
    previous_7d_days: int = Field(default=0, ge=0, le=7)
    fusion_method: Literal[
        "vendor_account_summary_with_device_audit",
        "canonical_device_with_corroboration",
    ] | None = None
    fusion_direction: Literal["above", "near", "below", "unknown"] = "unknown"
    fusion_confidence: ConfidenceBand = ConfidenceBand.NONE
    fusion_confidence_label: str = ""
    fusion_summary: str = ""
    corroboration_status: Literal[
        "not_available", "consistent", "conflicting", "insufficient"
    ] = "not_available"
    corroborating_stream_count: int = Field(default=0, ge=0)
    corroboration_affects_decision: bool = False
    rhr_bpm: float | None = None
    rhr_metric: Literal["sleep_rhr", "resting_hr", "nocturnal_heart_rate"] | None = None
    rhr_source_scope: str | None = None
    rhr_device_id: str | None = None
    rhr_deviation: Deviation | None = None
    nocturnal_heart_rate: NocturnalHeartRateFeature | None = None
    daily_curve: DailyHrvCurveFeature | None = None
    sleep_hrv_daily_trend: DailySleepHrvTrendFeature | None = None
    streams: list[HrvStreamFeature] = Field(default_factory=list)
    heart_rate_coverage: list[HeartRateCoverageFeature] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    limitation_labels: list[str] = Field(default_factory=list)


class OxygenFeatures(BaseModel):
    status: Availability
    status_label: str = ""
    device_id: str | None = None
    median_percent: float | None = Field(default=None, ge=50, le=100)
    lower_10th_percent: float | None = Field(default=None, ge=50, le=100)
    sample_count: int = Field(default=0, ge=0)
    measured_minutes: int | None = Field(default=None, ge=0)
    coverage_ratio: float | None = Field(default=None, ge=0, le=1)
    odi_events_per_hour: float | None = Field(default=None, ge=0)
    odi_events: int | None = Field(default=None, ge=0)
    odi_baseline: float | None = Field(default=None, ge=0)
    odi_deviation: Deviation | None = None
    repeated_elevation: bool = False
    interpretation: Literal[
        "within_personal_range",
        "single_night_elevation",
        "repeated_elevation",
        "insufficient",
    ] = "insufficient"
    limitations: list[str] = Field(default_factory=list)
    limitation_labels: list[str] = Field(default_factory=list)


class SleepWindowObservation(BaseModel):
    """Vitalis median of the Zepp account's observed minutes, independent of ODI."""

    metric: Literal["spo2", "respiratory_rate"]
    unit: Literal["%", "brpm"]
    sleep_day: date
    source: Literal["zepp"]
    source_scopes: list[Literal["device", "unknown", "user_summary", "user_fused"]] = Field(min_length=1)
    contributing_device_ids: list[str]
    source_field: str
    qualification: Literal["vendor_recorded"]
    window_start: datetime
    window_end: datetime
    window_minutes: int = Field(gt=0)
    first_observed_at: datetime
    observed_at: datetime
    fetched_at: datetime
    sample_count: int = Field(gt=0)
    coverage_ratio: float = Field(ge=0, le=1)
    median: float = Field(allow_inf_nan=False)


class OvernightVitalsFeatures(BaseModel):
    status: Availability
    status_label: str = ""
    respiratory_rate: float | None = Field(default=None, ge=1)
    respiratory_rate_deviation: Deviation | None = None
    skin_temperature_delta_c: float | None = None
    oxygen: OxygenFeatures
    sleep_window_observations: list[SleepWindowObservation] = Field(default_factory=list)
    outlier_labels: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    limitation_labels: list[str] = Field(default_factory=list)


class RecoveryFeatures(BaseModel):
    status: Availability
    status_label: str = ""
    state: RecoveryState
    state_label: str = ""
    positive_signals: list[str] = Field(default_factory=list)
    positive_signal_labels: list[str] = Field(default_factory=list)
    negative_signals: list[str] = Field(default_factory=list)
    negative_signal_labels: list[str] = Field(default_factory=list)
    vendor_readiness: float | None = None
    vendor_charge: float | None = None
    vendor_readiness_components: dict[str, float] = Field(default_factory=dict)
    vendor_charge_components: dict[str, float] = Field(default_factory=dict)
    vendor_provenance: dict[str, dict[str, Any]] = Field(default_factory=dict)
    wake_charge_provenance: dict[str, Any] = Field(default_factory=dict)
    readiness_component_provenance: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # Nearest observed Charge around waking and the user's comparable range
    # over the previous 60 days: median, 20th and 80th percentile.
    wake_charge: float | None = None
    wake_charge_reference: float | None = None
    wake_charge_low: float | None = None
    wake_charge_high: float | None = None
    body_signal_inputs: dict[str, dict[str, Any]] = Field(default_factory=dict)
    overnight_change: dict[str, Any] = Field(default_factory=dict)
    daytime: dict[str, Any] = Field(default_factory=dict)
    readiness_confidence: ConfidenceBand = ConfidenceBand.NONE
    readiness_score: int | None = Field(default=None, ge=0, le=100)
    readiness_factors: list[str] = Field(default_factory=list)
    readiness_hrv_state: str | None = None
    readiness_missing_components: list[str] = Field(default_factory=list)
    vote_state: RecoveryState | None = None
    limitations: list[str] = Field(default_factory=list)
    limitation_labels: list[str] = Field(default_factory=list)


class WorkoutFeature(BaseModel):
    workout_id: str | None = None
    source: str | None = None
    date: date
    vendor_reported_sets: int | None = Field(default=None, ge=1)
    started_at: datetime | None = None
    calories_kcal: float | None = Field(default=None, ge=0)
    distance_km: float | None = Field(default=None, ge=0)
    moving_time_seconds: float | None = Field(default=None, ge=0)
    paused_time_seconds: float | None = Field(default=None, ge=0)
    elapsed_time_seconds: float | None = Field(default=None, ge=0)
    rest_between_sets: dict[str, Any] | None = None
    fetched_at: datetime | None = None
    source_record_id: str | None = None
    type: str
    type_label: str
    sport_mode: str
    sport_mode_label: str
    training_family: str
    training_family_label: str
    recognition_confidence: str
    recognition_confidence_label: str
    recognition_source: str
    recognition_source_label: str
    vendor_type_id: int | None = None
    duration_minutes: int = Field(ge=0)
    vendor_load: float | None = Field(default=None, ge=0)
    heart_rate_avg_bpm: int | None = Field(default=None, ge=1)
    heart_rate_max_bpm: int | None = Field(default=None, ge=1)
    detail_available: bool = False
    session_rpe: WorkoutRpe | None = None
    heart_rate_recovery: list[dict[str, Any]] = Field(default_factory=list)


class RunningHeartRateZone(BaseModel):
    zone: Literal[1, 2, 3, 4, 5]
    label: str
    lower_bpm: int | None = Field(default=None, ge=1)
    upper_bpm: int | None = Field(default=None, ge=1)
    duration_seconds: int = Field(ge=0)
    share_percent: float = Field(ge=0, le=100)


class RunningSegment(BaseModel):
    kind: Literal["work", "recovery"]
    kind_label: str
    start_offset_seconds: int = Field(ge=0)
    end_offset_seconds: int = Field(ge=0)
    duration_seconds: int = Field(ge=1)
    average_speed_mps: float | None = Field(default=None, ge=0)
    average_pace_seconds_per_km: float | None = Field(default=None, ge=0)
    average_heart_rate_bpm: float | None = Field(default=None, ge=1)


class RunningKilometerSplit(BaseModel):
    index: int = Field(ge=1)
    distance_km: float = Field(gt=0, le=1)
    elapsed_seconds: float = Field(gt=0)
    moving_seconds: float = Field(gt=0)
    average_pace_seconds_per_km: float = Field(gt=0)
    average_heart_rate_bpm: float | None = Field(default=None, ge=1)
    maximum_heart_rate_bpm: float | None = Field(default=None, ge=1)
    elevation_gain_m: float | None = Field(default=None, ge=0)
    elevation_loss_m: float | None = Field(default=None, ge=0)


class ComparableRunBaseline(BaseModel):
    sample_count: int = Field(ge=3, le=10)
    window_days: Literal[180] = 180
    distance_tolerance_percent: Literal[20] = 20
    workout_sources: list[str] = Field(min_length=3, max_length=10)
    workout_ids: list[str] = Field(min_length=3, max_length=10)
    median_pace_seconds_per_km: float = Field(gt=0)
    pace_difference_percent: float
    median_heart_rate_bpm: float | None = Field(default=None, ge=1)
    heart_rate_difference_bpm: float | None = None
    median_power_watts: float | None = Field(default=None, ge=0)
    power_difference_percent: float | None = None
    comparison_basis: Literal["distance_matched", "same_heart_rate"] = "distance_matched"
    heart_rate_matched: bool = False


class RunningSessionAnalysis(BaseModel):
    workout_id: str
    source: str = "zepp"
    date: DateValue
    classification: Literal[
        "RECOVERY_RUN",
        "EASY_RUN",
        "STEADY_RUN",
        "TEMPO_RUN",
        "INTERVAL_RUN",
        "LONG_RUN",
        "UNCLASSIFIED",
    ]
    classification_label: str
    confidence: ConfidenceBand
    confidence_label: str
    duration_minutes: int = Field(ge=0)
    moving_duration_minutes: float | None = Field(default=None, ge=0)
    pause_duration_seconds: float | None = Field(default=None, ge=0)
    pace_basis: Literal["moving", "elapsed", "sample_median", "unavailable"] = "unavailable"
    distance_km: float | None = Field(default=None, ge=0)
    average_pace_seconds_per_km: float | None = Field(default=None, ge=0)
    median_speed_mps: float | None = Field(default=None, ge=0)
    median_cadence_spm: float | None = Field(default=None, ge=0)
    median_stride_length_cm: float | None = Field(default=None, ge=0)
    cadence_variability_percent: float | None = Field(default=None, ge=0)
    average_power_watts: float | None = Field(default=None, ge=0)
    median_equivalent_pace_seconds_per_km: float | None = Field(default=None, ge=0)
    median_ground_contact_time_ms: float | None = Field(default=None, ge=0)
    median_vertical_oscillation_mm: float | None = Field(default=None, ge=0)
    median_vertical_stride_ratio_percent: float | None = Field(default=None, ge=0)
    average_heart_rate_bpm: float | None = Field(default=None, ge=1)
    maximum_heart_rate_bpm: float | None = Field(default=None, ge=1)
    heart_rate_zone_source: Literal["device_workout", "lactate_threshold", "unavailable"] = "unavailable"
    heart_rate_zone_boundaries_bpm: list[int] = Field(default_factory=list)
    heart_rate_zones: list[RunningHeartRateZone] = Field(default_factory=list)
    cardiac_drift_percent: float | None = None
    comparable_baseline: ComparableRunBaseline | None = None
    segments: list[RunningSegment] = Field(default_factory=list, max_length=20)
    kilometer_splits: list[RunningKilometerSplit] = Field(default_factory=list, max_length=200)
    evidence: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    evaluation: "TrainingEvaluation | None" = None


class TrainingEvaluation(BaseModel):
    version: Literal["training-review-1"] = "training-review-1"
    state: Literal["AVAILABLE", "PARTIAL", "INSUFFICIENT_DATA"] = "PARTIAL"
    target_origin: Literal["recorded", "inferred", "unavailable"] = "unavailable"
    total_score: float | None = Field(default=None, ge=0, le=100)
    candidate_score: float | None = Field(default=None, ge=0, le=100)
    dimension_scores: dict[str, float | None] = Field(default_factory=dict)
    score_validation: Literal["unvalidated"] = "unvalidated"
    observations: list[str] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list, max_length=2)
    limitations: list[str] = Field(default_factory=list)


class RunningAnalysis(BaseModel):
    schema_version: Literal["4.0"] = "4.0"
    status: Availability
    status_label: str
    zone_method: Literal["device_workout", "lactate_threshold", "mixed", "unavailable"] = "unavailable"
    lactate_threshold_bpm: float | None = Field(default=None, ge=1)
    sessions_7d: int = Field(ge=0)
    duration_minutes_7d: int = Field(ge=0)
    distance_km_7d: float | None = Field(default=None, ge=0)
    sessions_28d: int = Field(ge=0)
    duration_minutes_28d: int = Field(ge=0)
    distance_km_28d: float | None = Field(default=None, ge=0)
    distance_change_percent: float | None = None
    session_type_counts_28d: dict[str, int] = Field(default_factory=dict)
    recent_sessions: list[RunningSessionAnalysis] = Field(default_factory=list, max_length=8)
    limitations: list[str] = Field(default_factory=list)
    performance: "RunningPerformance | None" = None


class CriticalSpeedEstimate(BaseModel):
    shadow_only: Literal[True] = True
    qualification: Literal["observed", "test"] = "observed"
    critical_speed_mps: float | None = Field(default=None, gt=0)
    critical_speed_interval_mps: tuple[float, float] | None = None
    uncertainty_method: str | None = None
    distance_capacity_m: float | None = Field(default=None, gt=0)
    sample_sessions: int = Field(default=0, ge=0)
    sample_points: int = Field(default=0, ge=0)
    fit_error_percent: float | None = Field(default=None, ge=0)
    leave_one_session_error_percent: float | None = Field(default=None, ge=0)
    evidence_workouts: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class RunningPerformanceCohort(BaseModel):
    cohort_id: str
    source: str
    source_scope: str = "unknown"
    time_basis: Literal["activity_day"] = "activity_day"
    observed_at: datetime | None = Field(default=None, description="Latest contributing activity start")
    fetched_at: datetime | None = Field(default=None, description="Latest fetch only when all contributing fetch times are known")
    device_id: str | None = None
    sport_mode: str
    window_start: DateValue
    window_end: DateValue
    sample_sessions: int = Field(ge=0)
    valid_minutes: float = Field(default=0, ge=0)
    speed: CriticalSpeedEstimate
    reference_heart_rate_bpm: float | None = None
    efficiency_speed_mps: float | None = Field(default=None, gt=0)
    durability_ratio: float | None = Field(default=None, gt=0)
    durability_sessions: int = Field(default=0, ge=0)
    durability_protocol: dict[str, int] = Field(default_factory=dict)
    baseline_version: str | None = None
    baseline_values: dict[str, float] = Field(default_factory=dict)
    candidate_index: float | None = Field(default=None, gt=0)
    limitations: list[str] = Field(default_factory=list)


class RunningPerformance(BaseModel):
    version: Literal["running-performance-1"] = "running-performance-1"
    shadow_only: Literal[True] = True
    validation_state: Literal["unvalidated"] = "unvalidated"
    composite_index: float | None = None
    cohorts: list[RunningPerformanceCohort] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


StrengthWeightBasis = Literal["per_hand", "total", "machine", "bodyweight", "assistance"]


class StrengthExerciseInput(BaseModel):
    exercise_name: str = Field(min_length=1, max_length=100)
    exercise_id: str | None = Field(default=None, max_length=100)
    sets: int | None = Field(default=None, ge=1, le=100)
    repetitions: int | None = Field(default=None, ge=1, strict=True)
    weight_kg: float | None = Field(default=None, ge=0, le=2000)
    weight_unit: str | None = Field(default=None, max_length=32)
    weight_basis: StrengthWeightBasis | None = None
    rpe: float | None = Field(default=None, ge=1, le=10)
    rir: float | None = Field(default=None, ge=0, le=10)
    rest_seconds: int | None = Field(default=None, ge=0, le=3600)


class StrengthWorkoutConfirmationInput(BaseModel):
    session_focus: Literal[
        "PUSH", "PULL", "LEGS", "UPPER", "LOWER", "FULL_BODY",
        "CHEST", "BACK", "SHOULDERS", "ARMS",
    ] | None = None
    exercises: list[StrengthExerciseInput] = Field(default_factory=list, max_length=50)


class StrengthExerciseRecord(BaseModel):
    id: str
    user_id: str
    workout_source: str = "zepp"
    workout_id: str
    order: int = Field(ge=1)
    exercise_name: str
    exercise_id: str | None = None
    session_focus: str | None = None
    movement_pattern: Literal[
        "squat",
        "hinge",
        "horizontal_push",
        "horizontal_pull",
        "vertical_push",
        "vertical_pull",
        "unilateral_leg",
        "core",
        "carry",
        "isolation",
        "unknown",
    ]
    movement_pattern_label: str
    muscle_groups: list[str] = Field(default_factory=list)
    muscle_group_labels: list[str] = Field(default_factory=list)
    sets: int | None = Field(default=None, ge=1)
    repetitions: int | None = Field(default=None, ge=1, strict=True)
    weight_kg: float | None = Field(default=None, ge=0)
    weight_unit: str | None = None
    weight_basis: StrengthWeightBasis | None = None
    rpe: float | None = Field(default=None, ge=1, le=10)
    rir: float | None = Field(default=None, ge=0, le=10)
    rest_seconds: int | None = Field(default=None, ge=0)
    source: Literal["user_confirmed", "vendor_explicit"]
    confidence: ConfidenceBand
    confidence_label: str
    canonical_qualified: bool = False
    volume_value: float | None = Field(default=None, ge=0)
    volume_unit: str | None = None
    volume_basis: StrengthWeightBasis | None = None
    estimated_1rm_kg: float | None = Field(default=None, ge=0)
    estimated_1rm_method: str | None = None
    estimated_1rm_evidence: list[str] = Field(default_factory=list)
    personal_record: bool = False
    personal_record_date: DateValue | None = None
    # Source time is retained when known; absent source time stays absent for stable output.
    created_at: datetime | None = None


class StrengthExerciseComparison(BaseModel):
    """Deterministic same-exercise comparison for one analyzed session."""

    exercise_id: str | None = None
    exercise_name: str
    reference_workout_source: str | None = None
    reference_workout_id: str | None = None
    reference_workout_date: DateValue | None = None
    current_repetitions: list[int | None] = Field(default_factory=list)
    previous_repetitions: list[int | None] = Field(default_factory=list)
    current_weights: list[float | None] = Field(default_factory=list)
    previous_weights: list[float | None] = Field(default_factory=list)
    weight_unit: str | None = None
    weight_basis: StrengthWeightBasis | None = None
    set_count: int | None = Field(default=None, ge=0)
    comparable: bool = False
    blocked_reason: str | None = None
    delta_total_repetitions: int | None = None


class ExerciseHypothesis(BaseModel):
    exercise_name: str | None = None
    movement_pattern: str = "unknown"
    movement_pattern_label: str = "动作模式未知"
    muscle_groups: list[str] = Field(default_factory=list)
    muscle_group_labels: list[str] = Field(default_factory=list)
    estimated_work_bouts: int | None = Field(default=None, ge=1)
    confidence: ConfidenceBand
    confidence_label: str
    source: Literal["heart_rate_structure", "rotation_history"]
    evidence: list[str] = Field(default_factory=list)


class MuscleLoadStatus(BaseModel):
    muscle_group: str
    muscle_group_label: str
    short_load: float | None = Field(default=None, ge=0)
    long_load: float | None = Field(default=None, ge=0)
    short_long_ratio: float | None = Field(default=None, ge=0)
    status: Literal["INCREASED", "SIMILAR", "DECREASED", "INSUFFICIENT_DATA"] = "INSUFFICIENT_DATA"
    status_label: str = "数据不足"
    freshness_days: int | None = Field(default=None, ge=0)
    qualified: bool = False
    limitations: list[str] = Field(default_factory=list)


class StrengthDoseCoverage(BaseModel):
    recorded_sets: int = Field(default=0, ge=0)
    mapped_sets: int = Field(default=0, ge=0)
    volume_sets: int = Field(default=0, ge=0)
    working_sets: int = Field(default=0, ge=0)
    reference_sets: int = Field(default=0, ge=0)
    unmapped_region_sets: int = Field(default=0, ge=0)
    unmapped_region_ids: list[int] = Field(default_factory=list)
    summary_sets: int | None = Field(default=None, ge=0)
    detail_complete: bool = False


class MuscleTrainingDose(BaseModel):
    muscle_group: str
    muscle_group_label: str
    side: Literal["left", "right", "bilateral", "unknown"] = "unknown"
    direct_sets: float = Field(default=0, ge=0)
    indirect_sets: float = Field(default=0, ge=0)
    equivalent_sets: float = Field(default=0, ge=0)
    working_sets_known: bool = False
    qualification: Literal["qualified", "vendor_reference"]
    mapping_version: str = "strength-knowledge-1"
    unit: Literal['sets'] = 'sets'
    time_basis: Literal['activity_day'] = 'activity_day'
    source: str = 'unknown'
    source_scope: str = 'unknown'
    observed_at: datetime | DateValue | None = None
    fetched_at: datetime | None = None


class FocusTrainingDose(BaseModel):
    focus: Literal['PUSH', 'PULL', 'LEGS']
    direct_sets: float = Field(default=0, ge=0)
    indirect_sets: float = Field(default=0, ge=0)
    unit: Literal['sets'] = 'sets'
    qualification: Literal['estimated'] = 'estimated'
    source: str = 'unknown'
    observed_at: datetime | DateValue | None = None
    fetched_at: datetime | None = None
    time_basis: Literal['activity_day'] = 'activity_day'


class StrengthFocusHistory(BaseModel):
    focus: str
    label: str
    last_main_day: DateValue | None = None
    last_contact_day: DateValue | None = None
    recent_direct_sets: float = Field(default=0, ge=0)
    recent_indirect_sets: float = Field(default=0, ge=0)
    recent_complete: bool = False
    recent_start: DateValue
    recent_end: DateValue
    baseline_start: DateValue
    baseline_end: DateValue
    baseline_sessions: int = 0
    baseline_missing_sessions: int = 0
    baseline_complete_weeks: int = 0
    baseline_verified_days: int = 0
    typical_session_sets: float | None = None
    typical_interval_days: float | None = None
    baseline_weekly_sets: float | None = None
    weekly_ratio: float | None = None
    estimated_equivalent_sets: float = 0
    qualification: Literal['estimated'] = 'estimated'
    unit: Literal['sets'] = 'sets'
    time_basis: Literal['activity_day'] = 'activity_day'
    sources: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class MuscleTrainingHistory(BaseModel):
    muscle_group: str
    muscle_group_label: str
    side: str
    last_main_day: DateValue | None = None
    last_contact_day: DateValue | None = None
    direct_sets_7d: float = 0
    indirect_sets_7d: float = 0
    estimated_sets_7d: float = 0
    typical_session_sets: float | None = None
    baseline_sessions: int = 0
    recent_sessions: int = 0
    history_start: DateValue
    history_end: DateValue
    sources: list[str] = Field(default_factory=list)
    qualification: Literal['estimated'] = 'estimated'
    unit: Literal['sets'] = 'sets'
    time_basis: Literal['activity_day'] = 'activity_day'


class StrengthFocusRecommendation(BaseModel):
    candidates: list[str] = Field(default_factory=list)
    alternative: str | None = None
    history: list[StrengthFocusHistory] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    status: Literal['PARTIAL', 'AVAILABLE', 'INSUFFICIENT_DATA'] = 'PARTIAL'


class StrengthSessionAnalysis(BaseModel):
    vendor_reported_sets: int | None = Field(default=None, ge=1)
    workout_id: str
    source: str = "zepp"
    date: DateValue
    duration_minutes: int = Field(ge=0)
    focus: Literal[
        "PUSH", "PULL", "LEGS", "UPPER", "LOWER", "FULL_BODY",
        "CHEST", "BACK", "SHOULDERS", "ARMS", "UNKNOWN",
    ]
    focus_label: str
    confidence: ConfidenceBand
    confidence_label: str
    explicit_exercises: list[StrengthExerciseRecord] = Field(default_factory=list)
    observed_sets: list[StrengthSetObservation] = Field(default_factory=list)
    comparisons: list[StrengthExerciseComparison] = Field(default_factory=list)
    hypotheses: list[ExerciseHypothesis] = Field(default_factory=list)
    movement_patterns: list[str] = Field(default_factory=list)
    movement_pattern_labels: list[str] = Field(default_factory=list)
    muscle_groups: list[str] = Field(default_factory=list)
    muscle_group_labels: list[str] = Field(default_factory=list)
    total_sets: int | None = Field(default=None, ge=0)
    estimated_work_bouts: int | None = Field(default=None, ge=0)
    median_work_seconds: float | None = Field(default=None, ge=0)
    median_rest_seconds: float | None = Field(default=None, ge=0)
    average_heart_rate_bpm: float | None = Field(default=None, ge=1)
    maximum_heart_rate_bpm: float | None = Field(default=None, ge=1)
    heart_rate_zones: list[RunningHeartRateZone] = Field(default_factory=list)
    session_rpe: float | None = Field(default=None, ge=1, le=10)
    muscle_soreness: int | None = Field(default=None, ge=1, le=5)
    capacity_volume_kg: float | None = Field(default=None, ge=0)
    capacity_unit: str | None = None
    capacity_details: list[dict[str, Any]] = Field(default_factory=list)
    started_at: datetime | None = None
    fetched_at: datetime | None = None
    muscle_load: list[MuscleLoadStatus] = Field(default_factory=list)
    volume_by_basis: dict[str, float] = Field(default_factory=dict)
    dose_coverage: StrengthDoseCoverage = Field(default_factory=StrengthDoseCoverage)
    muscle_doses: list[MuscleTrainingDose] = Field(default_factory=list)
    reference_muscle_doses: list[MuscleTrainingDose] = Field(default_factory=list)
    focus_doses: list[FocusTrainingDose] = Field(default_factory=list)
    evaluation: TrainingEvaluation | None = None
    limitations: list[str] = Field(default_factory=list)


class MuscleRecoveryStatus(BaseModel):
    muscle_group: str
    muscle_group_label: str
    days_since_last_trained: int | None = Field(default=None, ge=0)
    last_session_rpe: float | None = Field(default=None, ge=1, le=10)
    latest_soreness: int | None = Field(default=None, ge=1, le=5)


class StrengthAnalysis(BaseModel):
    schema_version: Literal["4.0"] = "4.0"
    status: Availability
    status_label: str
    sessions_7d: int = Field(ge=0)
    sessions_28d: int = Field(ge=0)
    explicit_session_coverage: float = Field(ge=0, le=1)
    detected_split: Literal[
        "FULL_BODY", "UPPER_LOWER", "PUSH_PULL_LEGS", "FIVE_DAY", "UNRESOLVED"
    ] = "UNRESOLVED"
    detected_split_label: str = "尚未识别训练分化"
    split_confidence: ConfidenceBand = ConfidenceBand.NONE
    split_confidence_label: str = "无"
    next_focus: str | None = None
    next_focus_label: str | None = None
    recent_sessions: list[StrengthSessionAnalysis] = Field(default_factory=list, max_length=8)
    muscle_recovery: list[MuscleRecoveryStatus] = Field(default_factory=list)
    muscle_load: list[MuscleLoadStatus] = Field(default_factory=list)
    muscle_doses_7d: list[MuscleTrainingDose] = Field(default_factory=list)
    reference_muscle_doses_7d: list[MuscleTrainingDose] = Field(default_factory=list)
    alternative_focus: str | None = None
    next_focus_candidates: list[str] = Field(default_factory=list)
    focus_history: list[StrengthFocusHistory] = Field(default_factory=list)
    muscle_history: list[MuscleTrainingHistory] = Field(default_factory=list)
    history_sessions: int = 0
    history_start: DateValue | None = None
    next_focus_reasons: list[str] = Field(default_factory=list)
    recommendation_status: Literal["PARTIAL", "AVAILABLE", "INSUFFICIENT_DATA"] = "INSUFFICIENT_DATA"
    limitations: list[str] = Field(default_factory=list)


class TrainingStatusFeatures(BaseModel):
    """Longer-horizon fitness facts; never used as a same-day recovery score."""

    status: Availability
    status_label: str = ""
    vo2max_ml_kg_min: float | None = Field(default=None, gt=0)
    vo2max_observed_on: date | None = None
    vo2max_change_28d_percent: float | None = None
    lactate_threshold_hr_bpm: float | None = Field(default=None, gt=0)
    lactate_threshold_pace_seconds_per_km: float | None = Field(default=None, gt=0)
    lactate_threshold_observed_on: date | None = None
    lactate_threshold_pace_change_28d_percent: float | None = None
    pai_earned_7d: float | None = Field(default=None, ge=0)
    pai_low_7d: float | None = Field(default=None, ge=0)
    pai_medium_7d: float | None = Field(default=None, ge=0)
    pai_high_7d: float | None = Field(default=None, ge=0)
    dominant_pai_zone: Literal["low", "medium", "high"] | None = None
    dominant_pai_zone_label: str | None = None
    conclusions: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class WeeklyLoadPlan(BaseModel):
    """This calendar week's load target, progress and today's share.

    Loads are the vendor training-load index summed per local day.  The target
    follows the last four complete weeks; unknown days keep the plan absent
    rather than counting as rest.
    """

    week_start: date
    week_end: date
    target_load: float = Field(ge=0)
    chronic_weekly_load: float = Field(ge=0)
    done_load: float = Field(ge=0)
    today_load: float | None = Field(default=None, ge=0)
    remaining_load: float = Field(ge=0)
    progress_ratio: float = Field(ge=0)
    days_left: int = Field(ge=0)
    sessions_left: int = Field(ge=0)
    status: Literal["WEEK_START", "ON_TRACK", "CATCH_UP", "AHEAD", "OVER"]
    status_label: str
    acute_chronic_ratio: float | None = None
    load_tier: Literal["BUILDING", "MAINTAINING", "EXCESSIVE"] | None = None
    load_tier_label: str | None = None
    today_target_load: float | None = Field(default=None, ge=0)
    today_minutes: int | None = Field(default=None, ge=0)
    load_per_minute: float | None = Field(default=None, gt=0)
    reason: str


class RecordedTrainingTotal(BaseModel):
    value: float | None = Field(default=None, ge=0)
    unit: Literal["min", "km", "sets"]
    sample_count: int = Field(ge=0)
    total_count: int = Field(ge=1)
    status: Literal["AVAILABLE", "PARTIAL", "UNKNOWN"]


class TrainingGroupSummary(BaseModel):
    kind: str
    label: str
    session_count: int = Field(ge=1)
    duration: RecordedTrainingTotal
    distance: RecordedTrainingTotal | None = None
    sets: RecordedTrainingTotal | None = None
    records: list[dict[str, Any]] = Field(default_factory=list)


class TrainingDaySummary(BaseModel):
    date: DateValue
    date_basis: Literal["activity_day"] = "activity_day"
    timezone: str | None = None
    as_of: datetime
    coverage: Literal["recorded_sessions_only"] = "recorded_sessions_only"
    session_count: int = Field(ge=1)
    duration: RecordedTrainingTotal
    groups: list[TrainingGroupSummary]


class TrainingFeatures(BaseModel):
    status: Availability
    status_label: str = ""
    history_coverage: dict[str, Any] = Field(default_factory=dict)
    today_duration_minutes: int | None = None
    today_load: float | None = None
    today_workouts: int | None = None
    duration_7d: int | None = None
    load_7d: float | None = None
    load_7d_reference: float | None = None
    load_7d_change_percent: float | None = None
    load_28d: float | None = None
    aerobic_minutes_7d: int | None = None
    strength_sessions_7d: int | None = None
    days_since_last_strength: int | None = Field(default=None, ge=0)
    workout_type_counts_7d: dict[str, int] = Field(default_factory=dict)
    workout_type_labels_7d: dict[str, str] = Field(default_factory=dict)
    sport_mode_counts_7d: dict[str, int] = Field(default_factory=dict)
    recent_workouts: list[WorkoutFeature] = Field(default_factory=list)
    day_summaries: list[TrainingDaySummary] = Field(default_factory=list)
    running: RunningAnalysis | None = None
    strength: StrengthAnalysis | None = None
    training_status: TrainingStatusFeatures | None = None
    weekly_load: WeeklyLoadPlan | None = None
    load_deviation: Deviation | None = None
    load_state: LoadState = LoadState.INSUFFICIENT_DATA
    load_state_label: str = ""
    limitations: list[str] = Field(default_factory=list)
    limitation_labels: list[str] = Field(default_factory=list)


class RecordedMetric(BaseModel):
    """Bounded recorded context, never a readiness or training prescription."""
    metric: str
    unit: str
    provenance: Provenance
    qualification: str
    date_basis: Literal["sleep_day", "activity_day", "calendar_day"]
    period_start: date
    period_end: date
    sample_count: int = Field(ge=1)
    available_days: int = Field(ge=1)
    coverage_ratio: float = Field(ge=0, le=1)
    latest_value: float
    latest_day: date
    latest_observed_at: datetime | date
    latest_fetched_at: datetime | None = None
    source_field: str | None = None
    calculation_method: str | None = Field(
        default=None,
        description="For derived facts, the stable method used from the saved source fields; null for direct observations.",
    )
    calculation_source_fields: list[str] = Field(
        default_factory=list,
        description="Vendor/source fields required by calculation_method, when the value is derived.",
    )
    average: float | None = None
    reference_start: date | None = None
    reference_end: date | None = None
    previous_available_days: int = Field(default=0, ge=0)
    previous_sample_count: int = Field(default=0, ge=0)
    previous_coverage_ratio: float = Field(default=0, ge=0, le=1)
    previous_average: float | None = None
    change: float | None = None


class RecordedGoal(BaseModel):
    metric: str
    unit: str
    provenance: Provenance
    qualification: str
    date_basis: Literal["activity_day"] = "activity_day"
    period_start: date
    period_end: date
    available_days: int = Field(ge=1)
    sample_count: int = Field(ge=1)
    coverage_ratio: float = Field(ge=0, le=1)
    latest_value: float
    latest_day: date
    latest_observed_at: datetime | date
    latest_fetched_at: datetime | None = None
    source_field: str | None = None
    actual_value: float | None = None
    actual_observed_at: datetime | date | None = None
    actual_fetched_at: datetime | None = None
    actual_provenance: Provenance | None = None
    actual_qualification: str | None = None
    actual_source_field: str | None = None
    evaluated_days: int = Field(default=0, ge=0)
    met_days: int | None = Field(default=None, ge=0)
    evaluation_coverage_ratio: float = Field(default=0, ge=0, le=1)
    daily_progress: list[dict[str, Any]] = Field(default_factory=list)


class RecordedContext(BaseModel):
    metrics: list[RecordedMetric] = Field(default_factory=list)
    goals: list[RecordedGoal] = Field(default_factory=list)


class ProfileFeatures(BaseModel):
    recorded_context: RecordedContext = Field(default_factory=RecordedContext)
    activity: ActivityFeatures = Field(default_factory=ActivityFeatures)
    sleep: SleepFeatures
    hrv: HrvFeatures
    overnight_vitals: OvernightVitalsFeatures
    recovery: RecoveryFeatures
    training: TrainingFeatures


class ProfileStates(BaseModel):
    sleep: SleepState = SleepState.INSUFFICIENT_DATA
    recovery: RecoveryState = RecoveryState.INSUFFICIENT_DATA
    training_load: LoadState = LoadState.INSUFFICIENT_DATA
    sleep_label: str = ""
    recovery_label: str = ""
    training_load_label: str = ""


class TrainingStep(BaseModel):
    order: int = Field(ge=1)
    name: str
    duration_minutes: tuple[int, int] | None = None
    sets: int | None = Field(default=None, ge=1)
    repetitions: str | None = None
    load_kg: float | None = Field(default=None, ge=0)
    rest_seconds: tuple[int, int] | None = None
    intensity: str | None = None
    instructions: list[str] = Field(default_factory=list)
    target_repetitions: tuple[int, int] | None = None


class TrainingPreferenceInput(BaseModel):
    weekly_running_target: int = Field(default=3, ge=1, le=7)
    weekly_strength_target: int = Field(default=3, ge=1, le=7)
    rotation_policy: Literal["BALANCE", "ALTERNATE"] = "BALANCE"
    treadmill_available: bool = False
    bad_weather_running_policy: Literal["DEFER", "STRENGTH", "RECOVERY"] = "DEFER"
    available_weekdays: list[int] = Field(default_factory=list, max_length=7)
    max_session_minutes: int | None = Field(default=None, ge=20, le=180)
    running_experience: Literal["BEGINNER", "INTERMEDIATE", "ADVANCED"] | None = None
    strength_experience: Literal["BEGINNER", "INTERMEDIATE", "ADVANCED"] | None = None
    equipment: list[str] = Field(default_factory=list, max_length=30)
    pain_or_injury_status: Literal["NONE", "PRESENT", "UNKNOWN"] = "UNKNOWN"
    pain_or_injury_notes: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def validate_preferences(self):
        if len(set(self.available_weekdays)) != len(self.available_weekdays):
            raise ValueError("available_weekdays must not contain duplicates")
        if any(day < 1 or day > 7 for day in self.available_weekdays):
            raise ValueError("available_weekdays must use ISO weekday values 1 through 7")
        if self.pain_or_injury_status == "PRESENT" and not self.pain_or_injury_notes:
            raise ValueError("pain_or_injury_notes is required when pain or injury is present")
        return self


class TrainingPreferencePatch(BaseModel):
    """Partial preference update; cross-field rules are checked after merge."""

    weekly_running_target: int | None = Field(default=None, ge=1, le=7)
    weekly_strength_target: int | None = Field(default=None, ge=1, le=7)
    rotation_policy: Literal["BALANCE", "ALTERNATE"] | None = None
    treadmill_available: bool | None = None
    bad_weather_running_policy: Literal["DEFER", "STRENGTH", "RECOVERY"] | None = None
    available_weekdays: list[int] | None = Field(default=None, max_length=7)
    max_session_minutes: int | None = Field(default=None, ge=20, le=180)
    running_experience: Literal["BEGINNER", "INTERMEDIATE", "ADVANCED"] | None = None
    strength_experience: Literal["BEGINNER", "INTERMEDIATE", "ADVANCED"] | None = None
    equipment: list[str] | None = Field(default=None, max_length=30)
    pain_or_injury_status: Literal["NONE", "PRESENT", "UNKNOWN"] | None = None
    pain_or_injury_notes: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def validate_patch(self):
        if self.available_weekdays is not None:
            if len(set(self.available_weekdays)) != len(self.available_weekdays):
                raise ValueError("available_weekdays must not contain duplicates")
            if any(day < 1 or day > 7 for day in self.available_weekdays):
                raise ValueError("available_weekdays must use ISO weekday values 1 through 7")
        return self


class TrainingPreferences(TrainingPreferenceInput):
    user_id: str
    primary_goal: Literal["HEALTH"] = "HEALTH"
    primary_goal_label: str = "综合健康优先"
    running_required: Literal[True] = True
    strength_required: Literal[True] = True
    updated_at: datetime | None = None


class PlannedSession(BaseModel):
    role: Literal["PRIMARY", "OPTIONAL"]
    role_label: str
    session_type: Literal["RUNNING", "STRENGTH", "RECOVERY", "REST"]
    session_type_label: str
    code: str
    title: str
    focus: str
    goal: str
    intensity: Literal["high", "moderate", "low", "none"]
    intensity_label: str
    total_duration_minutes: tuple[int, int] | None = None
    target_heart_rate_bpm: tuple[int, int] | None = None
    target_rir: tuple[float, float] | None = None
    steps: list[TrainingStep] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    evidence_ref_ids: list[str] = Field(default_factory=list)
    personalization_reasons: list[str] = Field(default_factory=list)
    progression: list[str] = Field(default_factory=list)
    stop_conditions: list[str] = Field(default_factory=list)


class ConcurrentWeeklyBalance(BaseModel):
    running_completed_7d: int = Field(ge=0)
    running_target_7d: int = Field(ge=1)
    running_completed_28d: int = Field(ge=0)
    running_target_28d: int = Field(ge=4)
    strength_completed_7d: int = Field(ge=0)
    strength_target_7d: int = Field(ge=1)
    strength_completed_28d: int = Field(ge=0)
    strength_target_28d: int = Field(ge=4)
    running_due: bool
    strength_due: bool


class ActionPlan(BaseModel):
    schema_version: Literal["2.0"] = "2.0"
    goal: Literal["HEALTH_FIRST_CONCURRENT"] = "HEALTH_FIRST_CONCURRENT"
    goal_label: str = "综合健康优先，跑步与力量并行"
    valid_for_date: DateValue
    expires_at: datetime
    safety_status: Literal["CLEAR", "LIMITED", "UNKNOWN"]
    safety_status_label: str
    weekly_balance: ConcurrentWeeklyBalance
    primary_session: PlannedSession | None = None
    optional_session: PlannedSession | None = None
    session_relationship: Literal["ADDITION", "ALTERNATIVE", "NONE"] = "NONE"
    session_relationship_label: str
    conflict_checks: list[str] = Field(default_factory=list)
    missing_input_gates: list[str] = Field(default_factory=list)


class DecisionEvidenceFact(BaseModel):
    code: str
    label: str
    value: float | int | str | bool | list[int] | None = None
    unit: str | None = None
    baseline_reference: float | None = None
    baseline_window_days: Literal[7, 21, 28] | None = None
    deviation_percent: float | None = None
    robust_z: float | None = None
    direction: Literal["above", "near", "below", "unknown"] | None = None
    source: str | None = None
    source_scope: str | None = None
    device_id: str | None = None


class DecisionGateEvidence(BaseModel):
    code: str
    label: str
    triggered: bool
    observed_value: float | int | str | bool | list[int] | None = None
    expected_condition: str
    observed_at: datetime | None = None


class DecisionEvidence(BaseModel):
    facts: list[DecisionEvidenceFact] = Field(default_factory=list)
    gates: list[DecisionGateEvidence] = Field(default_factory=list)


class TrainingDecision(BaseModel):
    recommendation_id: str
    action: DecisionAction
    action_label: str = ""
    confidence: ConfidenceBand
    confidence_label: str = ""
    drivers: list[str] = Field(default_factory=list)
    driver_labels: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    limitation_labels: list[str] = Field(default_factory=list)
    rule_ids: list[str] = Field(default_factory=list)
    evidence: DecisionEvidence = Field(default_factory=DecisionEvidence)
    action_plan: ActionPlan


class EvidenceRef(BaseModel):
    id: str
    title: str
    url: str
    applies_to: list[str] = Field(default_factory=list)


class WeeklyDataQuality(BaseModel):
    status: QualityStatus
    status_label: str
    sleep_days: int = Field(ge=0, le=7)
    hrv_days: int = Field(ge=0, le=7)
    activity_days: int = Field(ge=0, le=7)
    training_days: int = Field(ge=0, le=7)
    confidence: ConfidenceBand
    confidence_label: str
    limitations: list[str] = Field(default_factory=list)


class WeeklySleepFacts(BaseModel):
    available_days: int = Field(ge=0, le=7)
    previous_available_days: int = Field(default=0, ge=0, le=7)
    average_minutes: float | None = None
    median_minutes: float | None = None
    previous_average_minutes: float | None = None
    change_percent: float | None = None
    bedtime_regularity_minutes: float | None = None
    late_bedtime_days: int = Field(default=0, ge=0, le=7)
    # Median sleep midpoint in minutes from local midnight (negative before it).
    midpoint_minutes: float | None = None


class WeeklyRecoveryFacts(BaseModel):
    hrv_available_days: int = Field(ge=0, le=7)
    hrv_metric: str | None = None
    hrv_metric_label: str | None = None
    hrv_device_id: str | None = None
    hrv_median_ms: float | None = None
    hrv_previous_median_ms: float | None = None
    hrv_change_percent: float | None = None
    sleep_hrv_device_id: str | None = None
    sleep_hrv_daily: list[DailySleepHrvPoint] = Field(default_factory=list, max_length=7)
    rhr_available_days: int = Field(ge=0, le=7)
    rhr_metric: str | None = None
    rhr_median_bpm: float | None = None
    rhr_previous_median_bpm: float | None = None
    rhr_change_percent: float | None = None


class SessionRpeRecord(BaseModel):
    workout_id: str
    workout_source: str
    date: date
    rating: WorkoutRpe


class SessionRpeSummary(BaseModel):
    period_start: date
    period_end: date
    workout_count: int = Field(ge=0)
    rated_workouts: int = Field(ge=0)
    average_rpe: float | None = Field(default=None, ge=1, le=10)
    high_effort_workouts: int = Field(default=0, ge=0)
    ratings: list[SessionRpeRecord] = Field(default_factory=list)
    source_counts: dict[str, int] = Field(default_factory=dict)


class PeriodTrainingDetails(BaseModel):
    session_rpe_summary: SessionRpeSummary | None = None
    vendor_reported_sets: int | None = Field(default=None, ge=0)
    vendor_sets_sessions: int = Field(default=0, ge=0)
    running_sessions: int | None = Field(default=None, ge=0)
    running_distance_km: float | None = Field(default=None, ge=0)
    running_duration_minutes: float | None = Field(default=None, ge=0)
    running_classification_counts: dict[str, int] = Field(default_factory=dict)
    strength_duration_minutes: float | None = Field(default=None, ge=0)
    strength_explicit_sessions: int | None = Field(default=None, ge=0)
    strength_sets: int | None = Field(default=None, ge=0)
    workout_calories_kcal: float | None = Field(default=None, ge=0)
    workout_calories_sessions: int = Field(default=0, ge=0)
    limitations: list[str] = Field(default_factory=list)


class WeeklyTrainingFacts(PeriodTrainingDetails):
    workout_count: int = Field(ge=0)
    training_days: int = Field(ge=0, le=7)
    record_days: int = Field(default=0, ge=0, le=7)
    unknown_days: int = Field(default=7, ge=0, le=7)
    coverage_status: Literal["COMPLETE", "PARTIAL", "UNKNOWN"] = "UNKNOWN"
    totals_are_partial: bool = True
    rest_days: int | None = Field(default=None, ge=0, le=7)
    duration_minutes: int | None = Field(default=None, ge=0)
    vendor_load: float | None = Field(default=None, ge=0)
    previous_vendor_load: float | None = Field(default=None, ge=0)
    load_change_percent: float | None = None
    aerobic_minutes: int | None = Field(default=None, ge=0)
    strength_sessions: int | None = Field(default=None, ge=0)
    sport_mode_counts: dict[str, int] = Field(default_factory=dict)


class WeeklyActivityFacts(BaseModel):
    metrics: list[PeriodActivityMetric] = Field(default_factory=list)
    available_days: int = Field(ge=0, le=7)
    previous_available_days: int = Field(default=0, ge=0, le=7)
    total_steps: int | None = Field(default=None, ge=0)
    average_steps: float | None = Field(default=None, ge=0)
    previous_average_steps: float | None = Field(default=None, ge=0)
    steps_change_percent: float | None = None
    active_minutes: int | None = Field(default=None, ge=0)


class WeeklyFeedbackFacts(BaseModel):
    response_count: int = Field(ge=0)
    average_session_rpe: float | None = Field(default=None, ge=1, le=10)
    average_physical_fatigue: float | None = Field(default=None, ge=1, le=5)
    average_mental_state: float | None = Field(default=None, ge=1, le=5)
    average_muscle_soreness: float | None = Field(default=None, ge=1, le=5)


class WeeklyFacts(BaseModel):
    recorded_context: RecordedContext = Field(default_factory=RecordedContext)
    sleep: WeeklySleepFacts
    recovery: WeeklyRecoveryFacts
    training: WeeklyTrainingFacts
    activity: WeeklyActivityFacts
    feedback: WeeklyFeedbackFacts


class WeeklyInferences(BaseModel):
    trends: list[TrendFeature] = Field(default_factory=list)
    events: list[HealthEvent] = Field(default_factory=list)
    key_changes: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class WeeklyRecommendation(BaseModel):
    priority: int = Field(ge=1)
    code: str
    title: str
    action: str
    reasons: list[str] = Field(default_factory=list)


class WeeklyActions(BaseModel):
    recommendations: list[WeeklyRecommendation] = Field(default_factory=list)


class WeeklyProfile(BaseModel):
    schema_version: str = WEEKLY_SCHEMA_VERSION
    analysis_run_id: str
    intelligence_version: str = INTELLIGENCE_VERSION
    decision_policy_version: str = DECISION_POLICY_VERSION
    evidence_version: str = EVIDENCE_VERSION
    user_id: str
    period_start: date
    period_end: date
    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    data_quality: WeeklyDataQuality
    report_context: dict[str, Any] = Field(default_factory=dict)
    facts: WeeklyFacts
    inferences: WeeklyInferences
    actions: WeeklyActions
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    charts: list[Chart] = Field(default_factory=list)
    open_health_period_summary: "OpenHealthPeriodSummary | None" = None
    open_health_coverage: dict[str, "OpenHealthCoverage"] = Field(default_factory=dict)


class MonthlyDataQuality(BaseModel):
    status: QualityStatus
    status_label: str
    sleep_days: int = Field(ge=0, le=31)
    hrv_days: int = Field(ge=0, le=31)
    activity_days: int = Field(ge=0, le=31)
    training_record_days: int = Field(ge=0, le=31)
    training_days: int | None = Field(default=None, ge=0, le=31)
    confidence: ConfidenceBand
    confidence_label: str
    limitations: list[str] = Field(default_factory=list)


class MonthlySleepFacts(BaseModel):
    available_days: int = Field(ge=0, le=31)
    previous_available_days: int | None = Field(default=None, ge=0, le=31)
    average_minutes: float | None = None
    median_minutes: float | None = None
    previous_average_minutes: float | None = None
    change_percent: float | None = None
    bedtime_regularity_minutes: float | None = None


class MonthlyRecoveryStreamFacts(BaseModel):
    metric: str
    metric_label: str
    source: str
    source_scope: str
    device_id: str | None = None
    unit: str
    available_days: int = Field(ge=0, le=31)
    previous_available_days: int = Field(ge=0, le=31)
    median: float | None = None
    previous_median: float | None = None
    change_percent: float | None = None


class MonthlyRecoveryFacts(BaseModel):
    streams: list[MonthlyRecoveryStreamFacts] = Field(default_factory=list)


class MonthlyTrainingFacts(PeriodTrainingDetails):
    record_days: int = Field(ge=0, le=31)
    unknown_days: int = Field(default=31, ge=0, le=31)
    coverage_status: Literal["COMPLETE", "PARTIAL", "UNKNOWN"] = "UNKNOWN"
    totals_are_partial: bool = True
    workout_count: int | None = Field(default=None, ge=0)
    training_days: int | None = Field(default=None, ge=0, le=31)
    rest_days: int | None = Field(default=None, ge=0, le=31)
    duration_minutes: int | None = Field(default=None, ge=0)
    vendor_load: float | None = Field(default=None, ge=0)
    previous_vendor_load: float | None = Field(default=None, ge=0)
    load_change_percent: float | None = None
    aerobic_minutes: int | None = Field(default=None, ge=0)
    strength_sessions: int | None = Field(default=None, ge=0)
    sport_mode_counts: dict[str, int] = Field(default_factory=dict)


class MonthlyActivityFacts(BaseModel):
    metrics: list[PeriodActivityMetric] = Field(default_factory=list)
    available_days: int = Field(ge=0, le=31)
    previous_available_days: int = Field(default=0, ge=0, le=31)
    total_steps: int | None = Field(default=None, ge=0)
    average_steps: float | None = Field(default=None, ge=0)
    previous_average_steps: float | None = Field(default=None, ge=0)
    steps_change_percent: float | None = None
    active_minutes: int | None = Field(default=None, ge=0)


class MonthlyFeedbackFacts(BaseModel):
    response_count: int = Field(ge=0)
    average_session_rpe: float | None = Field(default=None, ge=1, le=10)
    average_physical_fatigue: float | None = Field(default=None, ge=1, le=5)
    average_mental_state: float | None = Field(default=None, ge=1, le=5)
    average_muscle_soreness: float | None = Field(default=None, ge=1, le=5)


class MonthlyFacts(BaseModel):
    sleep: MonthlySleepFacts
    recovery: MonthlyRecoveryFacts
    training: MonthlyTrainingFacts
    activity: MonthlyActivityFacts
    feedback: MonthlyFeedbackFacts


class PersonalAssociation(BaseModel):
    id: str
    status: Availability
    status_label: str
    predictor_metric: str
    predictor_metric_label: str
    predictor_source: str
    predictor_source_scope: str
    predictor_device_id: str | None = None
    predictor_unit: str
    outcome_metric: str
    outcome_metric_label: str
    outcome_source: str
    outcome_source_scope: str
    outcome_device_id: str | None = None
    outcome_unit: str
    lag_days: Literal[0, 1]
    window_days: Literal[60, 90]
    predictor_day_semantics: Literal["calendar_day", "sleep_day", "activity_day"] = "calendar_day"
    outcome_day_semantics: Literal["calendar_day", "sleep_day", "activity_day"] = "calendar_day"
    pairing_rule: Literal[
        "same_calendar_day",
        "same_sleep_day",
        "same_activity_day",
        "sleep_day_d_to_calendar_day_d_plus_1",
        "activity_day_d_to_sleep_day_d_plus_1",
        "activity_day_d_to_calendar_day_d_plus_1",
        "calendar_day_d_to_sleep_day_d_plus_1",
    ] = "same_calendar_day"
    hypothesis_id: str = ""
    hypothesis_rationale: str = ""
    period_start: DateValue | None = None
    period_end: DateValue | None = None
    as_of: datetime | None = None
    expected_days: int = Field(default=0, ge=0)
    expected_pair_days: int = Field(default=0, ge=0)
    paired_days: int = Field(ge=0)
    analyzed_pair_days: int = Field(default=0, ge=0)
    sample_count: int = Field(default=0, ge=0)
    minimum_paired_days: int = Field(ge=1)
    coverage_ratio: float = Field(ge=0, le=1)
    analyzed_coverage_ratio: float = Field(default=0, ge=0, le=1)
    method: Literal["SPEARMAN"] = "SPEARMAN"
    coefficient: float | None = Field(default=None, ge=-1, le=1)
    confidence: ConfidenceBand
    confidence_label: str
    p_value: float | None = Field(default=None, ge=0, le=1)
    q_value: float | None = Field(default=None, ge=0, le=1)
    p_value_method: str | None = None
    permutation_count: int = Field(default=0, ge=0)
    permutation_block_days: int | None = Field(default=None, ge=1)
    permutation_seed: int | None = Field(default=None, ge=0)
    fdr_method: Literal["BENJAMINI_HOCHBERG"] = "BENJAMINI_HOCHBERG"
    fdr_significant: bool = False
    family_id: str = "personal_association_v1"
    family_size: int = Field(default=0, ge=0)
    tested_count: int = Field(default=0, ge=0)
    direction: Literal["POSITIVE", "NEGATIVE", "NEUTRAL", "INSUFFICIENT_DATA"]
    direction_label: str
    strength: Literal["WEAK", "MODEST", "MODERATE", "STRONG", "INSUFFICIENT_DATA"]
    strength_label: str
    predictor_median: float | None = None
    outcome_median: float | None = None
    confounded_pair_days: int = Field(default=0, ge=0)
    confounded_ratio: float = Field(default=0, ge=0, le=1)
    confounding_unknown_pair_days: int = Field(default=0, ge=0)
    confounding_policy: str = "exclude_known_training_overlap"
    gate_reasons: list[str] = Field(default_factory=list)
    summary: str
    limitations: list[str] = Field(default_factory=list)
    association_only: Literal[True] = True


class PersonalAssociationProfile(BaseModel):
    schema_version: str = ASSOCIATION_SCHEMA_VERSION
    analysis_run_id: str
    intelligence_version: str = INTELLIGENCE_VERSION
    decision_policy_version: str = DECISION_POLICY_VERSION
    evidence_version: str = EVIDENCE_VERSION
    user_id: str
    date: DateValue
    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    period_start: DateValue | None = None
    period_end: DateValue | None = None
    as_of: datetime | None = None
    family_id: str = "personal_association_v1"
    family_size: int = Field(default=0, ge=0)
    tested_count: int = Field(default=0, ge=0)
    fdr_method: Literal["BENJAMINI_HOCHBERG"] = "BENJAMINI_HOCHBERG"
    associations: list[PersonalAssociation] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class MonthlyInferences(BaseModel):
    trends: list[TrendFeature] = Field(default_factory=list)
    events: list[HealthEvent] = Field(default_factory=list)
    personal_associations: list[PersonalAssociation] = Field(default_factory=list)
    key_changes: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class MonthlyActions(BaseModel):
    recommendations: list[WeeklyRecommendation] = Field(default_factory=list)


class MonthlyProfile(BaseModel):
    schema_version: str = MONTHLY_SCHEMA_VERSION
    analysis_run_id: str
    intelligence_version: str = INTELLIGENCE_VERSION
    decision_policy_version: str = DECISION_POLICY_VERSION
    evidence_version: str = EVIDENCE_VERSION
    user_id: str
    period_start: date
    period_end: date
    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    data_quality: MonthlyDataQuality
    report_context: dict[str, Any] = Field(default_factory=dict)
    facts: MonthlyFacts
    inferences: MonthlyInferences
    actions: MonthlyActions
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    charts: list[Chart] = Field(default_factory=list)
    open_health_period_summary: "OpenHealthPeriodSummary | None" = None
    open_health_coverage: dict[str, "OpenHealthCoverage"] = Field(default_factory=dict)


_KNOWN_SORENESS_PARTS = frozenset({
    "neck", "shoulders", "chest", "back", "lower_back", "arms",
    "elbows", "wrists", "core", "hips", "glutes", "quadriceps",
    "hamstrings", "knees", "calves", "ankles", "feet",
})


class SubjectiveFeedbackInput(BaseModel):
    date: DateValue | None = None
    feeling_score: int | None = Field(default=None, ge=1, le=5, strict=True)
    soreness_parts: list[str] = Field(default_factory=list, max_length=12)
    behavior_tags: list[Literal["alcohol", "late_dinner", "caffeine", "illness", "travel"]] = Field(default_factory=list, max_length=5)
    workout_source: str | None = Field(default=None, min_length=1, max_length=32)
    workout_id: str | None = Field(default=None, max_length=128)
    recommendation_id: str | None = Field(default=None, max_length=64)
    session_rpe: float | None = Field(default=None, ge=1, le=10)
    physical_fatigue: int | None = Field(default=None, ge=1, le=5)
    mental_state: int | None = Field(default=None, ge=1, le=5)
    muscle_soreness: int | None = Field(default=None, ge=1, le=5)
    notes: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def require_observation(self):
        if any(part not in _KNOWN_SORENESS_PARTS for part in self.soreness_parts):
            raise ValueError("soreness_parts contains an unsupported body part")
        if len(set(self.soreness_parts)) != len(self.soreness_parts):
            raise ValueError("soreness_parts must not contain duplicates")
        if len(set(self.behavior_tags)) != len(self.behavior_tags):
            raise ValueError("behavior_tags must not contain duplicates")
        if not any((
            self.feeling_score is not None,
            bool(self.soreness_parts),
            bool(self.behavior_tags),
            self.session_rpe is not None,
            self.physical_fatigue is not None,
            self.mental_state is not None,
            self.muscle_soreness is not None,
            bool(self.notes and self.notes.strip()),
        )):
            raise ValueError("至少填写一项主观反馈")
        if self.notes is not None:
            self.notes = self.notes.strip() or None
        if self.session_rpe is not None and not self.workout_id:
            raise ValueError("训练 RPE 必须关联一次已完成训练")
        if self.workout_id and not self.workout_source:
            raise ValueError("关联训练时必须提供 workout_source")
        if self.workout_source and not self.workout_id:
            raise ValueError("workout_source 必须与 workout_id 同时提供")
        if self.recommendation_id and not self.workout_id:
            raise ValueError("建议反馈必须同时关联已完成训练")
        return self


class SubjectiveFeedback(BaseModel):
    id: str
    user_id: str
    date: DateValue
    feeling_score: int | None = Field(default=None, ge=1, le=5, strict=True)
    soreness_parts: list[str] = Field(default_factory=list, max_length=12)
    behavior_tags: list[Literal["alcohol", "late_dinner", "caffeine", "illness", "travel"]] = Field(default_factory=list, max_length=5)
    workout_source: str | None = None
    workout_id: str | None = None
    recommendation_id: str | None = None
    session_rpe: float | None = Field(default=None, ge=1, le=10)
    physical_fatigue: int | None = Field(default=None, ge=1, le=5)
    mental_state: int | None = Field(default=None, ge=1, le=5)
    muscle_soreness: int | None = Field(default=None, ge=1, le=5)
    notes: str | None = Field(default=None, max_length=500)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class DailyProfile(BaseModel):
    schema_version: Literal["21.0"] = DAILY_SCHEMA_VERSION
    analysis_run_id: str
    intelligence_version: Literal["25.0"] = INTELLIGENCE_VERSION
    decision_policy_version: Literal["13.0"] = DECISION_POLICY_VERSION
    evidence_version: Literal["2026-09a"] = EVIDENCE_VERSION
    user_id: str
    date: DateValue
    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    data_quality: DataQuality
    report_context: dict[str, Any] = Field(default_factory=dict)
    facts: dict[str, list[MeasurementFact]] = Field(default_factory=dict)
    baselines: dict[str, list[BaselineStats]] = Field(default_factory=dict)
    features: ProfileFeatures
    trends: list[TrendFeature] = Field(default_factory=list)
    events: list[HealthEvent] = Field(default_factory=list)
    states: ProfileStates
    decision: TrainingDecision
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    charts: list[Chart] = Field(default_factory=list)
    open_health_insights: "OpenHealthBundle | None" = None


class ReportMetricComparison(BaseModel):
    neutral_display: bool = False
    label: str
    reference_value: float | None = None
    change_percent: float | None = None
    reference_period_start: DateValue | None = None
    reference_period_end: DateValue | None = None


class ReportMetric(BaseModel):
    key: str
    label: str
    value: float | None = None
    unit: str
    digits: int = Field(default=0, ge=0, le=2)
    comparison: ReportMetricComparison | None = None
    detail: str | None = None
    gap: str | None = None


class ReportSet(BaseModel):
    order: int = Field(ge=1)
    repetitions: int | None = Field(default=None, ge=0)
    weight_value: float | None = Field(default=None, ge=0)
    weight_unit: str | None = None
    weight_basis: str | None = None
    duration_seconds: int | None = Field(default=None, ge=0)
    rest_seconds: int | None = Field(default=None, ge=0)


class ReportExercise(BaseModel):
    name: str
    exercise_id: str | None = None
    set_count: int = Field(ge=0)
    sets: list[ReportSet] = Field(default_factory=list)
    comparison: str | None = None
    reference_date: DateValue | None = None


class ReportWorkout(BaseModel):
    source: str | None = None
    workout_id: str | None = None
    title: str
    date: DateValue
    started_at: datetime | None = None
    duration_minutes: float | None = Field(default=None, ge=0)
    facts: list[str] = Field(default_factory=list)
    recovery_facts: list[str] = Field(default_factory=list)
    exercises: list[ReportExercise] = Field(default_factory=list)


class ReportSection(BaseModel):
    key: str
    title: str
    facts: list[str] = Field(default_factory=list)
    interpretation: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    display: bool = False


class ReportBriefing(BaseModel):
    schema_version: Literal["1.0"] = "1.0"
    period: Literal["evening", "weekly", "monthly"]
    analysis_run_id: str
    user_id: str
    date: DateValue
    period_start: DateValue
    period_end: DateValue
    generated_at: datetime | None = None
    report_context: dict[str, Any] = Field(default_factory=dict)
    data_quality: dict[str, Any] = Field(default_factory=dict)
    headline: str = "已记录数据回顾"
    as_of: datetime | None = None
    metrics: list[ReportMetric] = Field(default_factory=list)
    findings: list[str] = Field(default_factory=list)
    training: list[ReportWorkout] = Field(default_factory=list)
    training_summary: TrainingDaySummary | None = None
    suggestions: list[str] = Field(default_factory=list)
    alerts: list[str] = Field(default_factory=list)
    summary: list[str] = Field(default_factory=list)
    sections: list[ReportSection] = Field(default_factory=list)
    charts: list[Chart] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_period(self):
        if self.date != self.period_end:
            raise ValueError("报告日期必须与报告周期结束日期一致")
        days = (self.period_end - self.period_start).days + 1
        if self.period == "evening" and days != 1:
            raise ValueError("晚间报告必须覆盖 1 天")
        if self.period == "weekly" and days != 7:
            raise ValueError("周报必须覆盖 7 天")
        if self.period == "monthly" and not 28 <= days <= 31:
            raise ValueError("月报必须覆盖 28 至 31 天")
        return self


class MorningBriefingReason(BaseModel):
    text: str


class MorningBriefing(BaseModel):
    """Non-persistent full or facts-only projection of one DailyProfile."""

    schema_version: Literal["4.0"] = "4.0"
    analysis_run_id: str
    user_id: str
    date: DateValue
    generated_at: datetime
    decision_action: DecisionAction
    action_label: str
    action_plan: ActionPlan | None = None
    period: Literal["morning"] = "morning"
    report_context: dict[str, Any] = Field(default_factory=dict)
    headline: str = "昨夜记录与今日重点"
    as_of: datetime | None = None
    metrics: list[ReportMetric] = Field(default_factory=list)
    findings: list[str] = Field(default_factory=list)
    training: list[ReportWorkout] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)
    alerts: list[str] = Field(default_factory=list)
    summary: list[str] = Field(default_factory=list)
    sections: list[ReportSection] = Field(default_factory=list)
    charts: list[Chart] = Field(default_factory=list)
    observations: list[MorningBriefingReason] = Field(default_factory=list)
    key_reasons: list[MorningBriefingReason] = Field(default_factory=list)
    cautions: list[str] = Field(default_factory=list)
    data_quality: DataQuality
    evidence: DecisionEvidence

    @model_validator(mode="before")
    @classmethod
    def validate_delivery_mode(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        context = value.get("report_context") or {}
        metadata = context.get("delivery_metadata") if isinstance(context, dict) else None
        facts_only = isinstance(metadata, dict) and bool(metadata.get("facts_only"))
        if facts_only and value.get("action_plan") is not None:
            raise ValueError("facts-only morning reports cannot contain an action plan")
        if not facts_only and value.get("action_plan") is None:
            raise ValueError("full morning reports require an action plan")
        return value


class TrendResponse(BaseModel):
    user_id: str
    date: DateValue
    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    trends: list[TrendFeature] = Field(default_factory=list)


class HealthEventResponse(BaseModel):
    user_id: str
    period_start: DateValue
    period_end: DateValue
    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    events: list[HealthEvent] = Field(default_factory=list)


class ExplanationSnapshotProvenance(BaseModel):
    analysis_run_id: str
    generated_at: datetime
    schema_version: str
    intelligence_version: str
    decision_policy_version: str
    evidence_version: str
    data_quality: DataQuality
    report_state: dict[str, Any] = Field(default_factory=dict)


class DecisionExplanation(BaseModel):
    schema_version: Literal["1.0"]
    user_id: str
    date: DateValue
    snapshot: ExplanationSnapshotProvenance
    facts: list[DecisionEvidenceFact]
    gates: list[DecisionGateEvidence]
    inferences: list[str]
    limitations: list[str]
    action: TrainingDecision
    evidence_refs: list[EvidenceRef]


class ContextCurrent(BaseModel):
    analysis_run_id: str
    date: DateValue
    data_quality_status: QualityStatus
    data_quality_label: str
    sleep_minutes: int | None = None
    hrv_metric: str | None = None
    hrv_value_ms: float | None = None
    hrv_device_id: str | None = None
    hrv_source: str | None = None
    hrv_source_scope: str | None = None
    rhr_source_scope: str | None = None
    rhr_device_id: str | None = None
    rhr_bpm: float | None = None
    recovery_state: RecoveryState
    recovery_state_label: str
    training_load_state: LoadState
    training_load_state_label: str
    action: DecisionAction
    action_label: str
    confidence: ConfidenceBand
    confidence_label: str
    recommendation_id: str
    primary_session_title: str | None = None
    optional_session_title: str | None = None
    driver_labels: list[str] = Field(default_factory=list, max_length=5)
    limitation_labels: list[str] = Field(default_factory=list, max_length=5)


class ContextEvent(BaseModel):
    id: str
    type: str
    type_label: str
    lifecycle: EventLifecycle
    lifecycle_label: str
    severity: EventSeverity
    summary: str
    acknowledged: bool


class ContextFeedback(BaseModel):
    id: str
    date: DateValue
    workout_source: str | None = None
    workout_id: str | None = None
    session_rpe: float | None = None
    physical_fatigue: int | None = None
    mental_state: int | None = None
    muscle_soreness: int | None = None


class ContextRecent(BaseModel):
    period_start: DateValue
    period_end: DateValue
    sleep_average_minutes: float | None = None
    hrv_change_percent: float | None = None
    rhr_change_percent: float | None = None
    workout_count: int = Field(ge=0)
    training_duration_minutes: int | None = Field(ge=0)
    sport_mode_counts: dict[str, int] = Field(default_factory=dict)
    active_events: list[ContextEvent] = Field(default_factory=list, max_length=5)
    feedback: list[ContextFeedback] = Field(default_factory=list, max_length=5)


class ContextTrend(BaseModel):
    metric: str
    metric_label: str
    source: str = "unknown"
    source_scope: str = "unknown"
    unit: str | None = None
    window_days: Literal[7, 28, 29, 30, 31, 60, 90]
    device_id: str | None = None
    change_percent: float | None = None
    direction: TrendDirection
    direction_label: str
    confidence: ConfidenceBand
    confidence_label: str


class ContextPatternMetric(BaseModel):
    metric: str
    device_id: str | None = None
    median: float | None = None
    unit: str
    sample_count: int = Field(ge=0)
    coverage_ratio: float = Field(ge=0, le=1)


class ContextPattern(BaseModel):
    group_type: Literal["training_family", "sport_mode"]
    group_key: str
    group_label: str
    response_count: int = Field(ge=0)
    confidence: ConfidenceBand
    confidence_label: str
    metrics: list[ContextPatternMetric] = Field(default_factory=list, max_length=3)


class ContextAssociation(BaseModel):
    id: str
    predictor_metric_label: str
    outcome_metric_label: str
    predictor_source: str
    predictor_source_scope: str
    predictor_device_id: str | None = None
    outcome_source: str
    outcome_source_scope: str
    outcome_device_id: str | None = None
    lag_days: Literal[0, 1]
    window_days: Literal[60, 90]
    coefficient: float
    direction_label: str
    strength_label: str
    confidence: ConfidenceBand
    confidence_label: str
    summary: str


class ContextPersonal(BaseModel):
    patterns: list[ContextPattern] = Field(default_factory=list, max_length=6)
    associations: list[ContextAssociation] = Field(default_factory=list, max_length=6)
    limitations: list[str] = Field(default_factory=list, max_length=3)


class AgentContext(BaseModel):
    schema_version: Literal["6.0"] = AGENT_CONTEXT_SCHEMA_VERSION
    user_id: str
    date: DateValue
    current: ContextCurrent
    recent: ContextRecent
    trend: list[ContextTrend] = Field(default_factory=list, max_length=12)
    personal: ContextPersonal
    profile: ContextProfile
    missing_inputs: list[MissingUserInput] = Field(default_factory=list, max_length=3)
    open_health_summary: "OpenHealthSummary | None" = None
    insights_stale: bool = False


class TimelineItem(BaseModel):
    id: str
    type: Literal[
        "analysis",
        "recommendation",
        "workout",
        "feedback",
        "event_transition",
        "training_response",
        "monthly_summary",
        "personal_association",
    ]
    date: DateValue
    title: str
    summary: str
    references: dict[str, str] = Field(default_factory=dict)
    details: dict[str, Any] = Field(default_factory=dict)


class HealthTimeline(BaseModel):
    user_id: str
    period_start: DateValue
    period_end: DateValue
    items: list[TimelineItem] = Field(default_factory=list, max_length=100)


class EventAcknowledgement(BaseModel):
    status: Literal["acknowledged"] = "acknowledged"
    event: HealthEvent


class RecommendationInstance(BaseModel):
    id: str
    analysis_run_id: str
    user_id: str
    date: DateValue
    decision: TrainingDecision
    linked_workout_source: str | None = None
    linked_workout_id: str | None = None
    completion_status: RecommendationStatus = RecommendationStatus.PLANNED
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    completed_at: datetime | None = None


TrainingWindowStatus = Literal["not_due", "missing", "partial", "available", "confounded"]


class TrainingDoseMetric(BaseModel):
    """A dose component with its own units and evidence denominator."""

    metric: str
    value: float | None = Field(default=None, allow_inf_nan=False)
    unit: str
    source: str
    source_scope: str
    device_id: str | None = None
    source_field: str | None = None
    observed_at: datetime | date | None = None
    fetched_at: datetime | None = None
    as_of: datetime | None = None
    status: Literal["missing", "partial", "available"]
    observed: int = Field(ge=0)
    expected: int = Field(ge=0)
    coverage: float | None = Field(default=None, ge=0, le=1)
    limitations: list[str] = Field(default_factory=list)


class TrainingDoseQuality(BaseModel):
    """Evidence coverage for a workout dose; absent fields remain unknown."""

    status: Literal["missing", "partial", "available"]
    status_label: str = ""
    source: str | None = None
    source_scope: str | None = None
    as_of: datetime | date | None = None
    observed_fields: list[str] = Field(default_factory=list)
    expected_fields: list[str] = Field(default_factory=list)
    observations: list[TrainingDoseMetric] = Field(default_factory=list)
    observed: int = Field(ge=0)
    expected: int = Field(ge=0)
    coverage: float = Field(ge=0, le=1)
    limitations: list[str] = Field(default_factory=list)


class WorkoutExposure(BaseModel):
    workout_id: str
    source: str = "zepp"
    source_scope: str = "workout_summary"
    date: DateValue
    observed_at: datetime | date | None = None
    as_of: datetime | date | None = None
    type: str
    sport_mode: str
    sport_mode_label: str
    training_family: str
    training_family_label: str
    duration_minutes: int | None = Field(default=None, ge=0)
    vendor_load: float | None = Field(default=None, ge=0)
    heart_rate_avg_bpm: int | None = Field(default=None, ge=1)
    heart_rate_max_bpm: int | None = Field(default=None, ge=1)
    sets: int | None = Field(default=None, ge=1)
    repetitions_total: int | None = Field(default=None, ge=1)
    repetitions_by_set: list[int | None] = Field(default_factory=list)
    vendor_reported_sets: int | None = Field(default=None, ge=1)
    started_at: datetime | None = None
    ended_at: datetime | None = None
    fetched_at: datetime | None = None
    observed_fields: list[str] = Field(default_factory=list)
    dose_quality: TrainingDoseQuality | None = None


class ResponseMetricObservation(BaseModel):
    metric: str
    source: str | None = None
    source_scope: str | None = None
    device_id: str | None = None
    unit: str
    calendar_semantics: Literal["calendar_day", "sleep_day"] = "calendar_day"
    as_of: datetime | None = None
    observed_at: datetime | date | None = None
    fetched_at: datetime | None = None
    source_fields: list[str] = Field(default_factory=list)
    status: Availability
    value: float | None = Field(default=None, allow_inf_nan=False)
    baseline: float | None = Field(default=None, allow_inf_nan=False)
    deviation: float | None = Field(default=None, allow_inf_nan=False)
    coverage: float | None = Field(default=None, ge=0, le=1)
    observed: int = Field(default=0, ge=0, le=1)
    expected: int = Field(default=1, ge=0, le=1)
    sample_count: int = Field(default=0, ge=0)
    baseline_window_days: Literal[28] = 28
    baseline_observed_days: int = Field(default=0, ge=0, le=28)
    baseline_expected_days: Literal[28] = 28
    baseline_coverage: float = Field(default=0, ge=0, le=1)
    confidence: ConfidenceBand = ConfidenceBand.NONE
    baseline_reference: float | None = Field(default=None, allow_inf_nan=False)
    deviation_percent: float | None = Field(default=None, allow_inf_nan=False)
    robust_z: float | None = Field(default=None, allow_inf_nan=False)
    direction: Literal["above", "near", "below", "unknown"] = "unknown"
    limitations: list[str] = Field(default_factory=list)

    @field_validator("observed_at", mode="before")
    @classmethod
    def preserve_observation_date(cls, value: object) -> object:
        if isinstance(value, str) and len(value) == 10:
            return date.fromisoformat(value)
        return value

    @model_validator(mode="after")
    def validate_denominator(self):
        if self.observed > self.expected:
            raise ValueError("response observation exceeds its due denominator")
        return self


class TrainingResponseDay(BaseModel):
    day_offset: Literal[0, 1, 2, 3]
    date: DateValue
    calendar_semantics: Literal["activity_day"] = "activity_day"
    status: TrainingWindowStatus = "missing"
    status_label: str = ""
    as_of: datetime | None = None
    window_start: datetime | None = None
    window_end: datetime | None = None
    coverage: float | None = Field(default=None, ge=0, le=1)
    observed: int = Field(default=0, ge=0)
    expected: int = Field(default=0, ge=0)
    comparable_count: int = Field(default=0, ge=0)
    observations: list[ResponseMetricObservation] = Field(default_factory=list)
    feedback: list[SubjectiveFeedback] = Field(default_factory=list)
    overlapping_workout_ids: list[str] = Field(default_factory=list)
    confounding_reasons: list[str] = Field(default_factory=list)
    training_history_verified: bool | None = None
    confidence: ConfidenceBand = ConfidenceBand.NONE
    dose_quality: TrainingDoseQuality | None = None
    limitations: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_denominator(self):
        if self.observed > self.expected or self.comparable_count > self.observed:
            raise ValueError("training window counts exceed their denominator")
        if self.status == "not_due" and (self.observed or self.expected):
            raise ValueError("not_due windows have no due denominator")
        return self


class TrainingResponse(BaseModel):
    analysis_run_id: str
    user_id: str
    exposure: WorkoutExposure
    recommendation_id: str | None = None
    feedback: list[SubjectiveFeedback] = Field(default_factory=list)
    response_days: list[TrainingResponseDay] = Field(default_factory=list)
    missing_windows: list[str] = Field(default_factory=list)
    overlapping_workout_ids: list[str] = Field(default_factory=list)
    confounding_reasons: list[str] = Field(default_factory=list)
    recovery_status: RecoveryOutcome
    recovery_status_label: str
    recovery_hours: int | None = Field(default=None, ge=0)
    initial_recovery_offset: Literal[1, 2, 3] | None = None
    initial_recovery_hours: int | None = Field(default=None, ge=0)
    sustained_recovery_status: Literal[
        "sustained", "not_sustained", "not_due", "insufficient_data", "confounded"
    ] = "insufficient_data"
    sustained_recovery_offset: Literal[1, 2, 3] | None = None
    sustained_recovery_hours: int | None = Field(default=None, ge=0)
    sustained_through_offset: Literal[2, 3] | None = None
    recovery_time_basis: Literal["calendar_day_offset"] = "calendar_day_offset"
    recovery_evaluable_windows: int = Field(default=0, ge=0, le=3)
    recovery_expected_windows: int = Field(default=0, ge=0, le=3)
    as_of: datetime | None = None
    confidence: ConfidenceBand
    confidence_label: str
    coverage: float | None = Field(default=None, ge=0, le=1)
    observed: int = Field(default=0, ge=0)
    expected: int = Field(default=0, ge=0)
    limitations: list[str] = Field(default_factory=list)
    association_only: Literal[True] = True


class TrainingResponseProfile(BaseModel):
    schema_version: Literal["2.0"] = TRAINING_RESPONSE_SCHEMA_VERSION
    analysis_run_id: str
    intelligence_version: str = INTELLIGENCE_VERSION
    decision_policy_version: str = DECISION_POLICY_VERSION
    evidence_version: str = EVIDENCE_VERSION
    user_id: str
    date: DateValue
    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    responses: list[TrainingResponse] = Field(default_factory=list)


class PersonalMetricStats(BaseModel):
    metric: str
    source: str | None = None
    source_scope: str | None = None
    device_id: str | None = None
    unit: str
    input_unit: str | None = None
    calendar_semantics: Literal["calendar_day", "sleep_day", "activity_day"] = "calendar_day"
    day_offset: Literal[0, 1, 2, 3] | None = None
    as_of: datetime | None = None
    median: float | None = Field(default=None, allow_inf_nan=False)
    mad: float | None = Field(default=None, allow_inf_nan=False)
    percentile_25: float | None = Field(default=None, allow_inf_nan=False)
    percentile_75: float | None = Field(default=None, allow_inf_nan=False)
    minimum: float | None = Field(default=None, allow_inf_nan=False)
    maximum: float | None = Field(default=None, allow_inf_nan=False)
    sample_count: int = Field(ge=0)
    observed_count: int = Field(default=0, ge=0)
    eligible_count: int = Field(ge=0)
    not_due_count: int = Field(default=0, ge=0)
    coverage_ratio: float = Field(ge=0, le=1)
    distribution: dict[str, int] = Field(default_factory=dict)
    confounded_count: int = Field(default=0, ge=0)
    confidence: ConfidenceBand = ConfidenceBand.NONE
    denominator_basis: Literal["due_stream_windows", "sessions", "due_feedback_contexts"] = "due_stream_windows"

    @model_validator(mode="after")
    def validate_denominator(self):
        if self.sample_count > self.eligible_count or self.observed_count > self.eligible_count:
            raise ValueError("personal samples exceed their eligible denominator")
        return self


class PersonalWindowSummary(BaseModel):
    day_offset: Literal[0, 1, 2, 3]
    response_count: int = Field(ge=0)
    not_due_count: int = Field(default=0, ge=0)
    missing_count: int = Field(default=0, ge=0)
    partial_count: int = Field(default=0, ge=0)
    available_count: int = Field(default=0, ge=0)
    confounded_count: int = Field(default=0, ge=0)
    observed: int = Field(default=0, ge=0)
    expected: int = Field(default=0, ge=0)
    comparable_count: int = Field(default=0, ge=0)
    coverage: float | None = Field(default=None, ge=0, le=1)
    as_of: datetime | None = None


class PersonalResponsePattern(BaseModel):
    group_type: Literal["training_family", "sport_mode"]
    group_key: str
    group_label: str
    response_count: int = Field(ge=0)
    metrics: list[PersonalMetricStats] = Field(default_factory=list)
    feedback_distributions: list[PersonalMetricStats] = Field(default_factory=list)
    window_summaries: list[PersonalWindowSummary] = Field(default_factory=list)
    confounded_response_count: int = Field(default=0, ge=0)
    confounded_ratio: float = Field(default=0, ge=0, le=1)
    confidence: ConfidenceBand
    confidence_label: str
    association_only: Literal[True] = True


class PersonalModel(BaseModel):
    schema_version: Literal["3.0"] = PERSONAL_MODEL_SCHEMA_VERSION
    analysis_run_id: str
    user_id: str
    date: DateValue
    feedback_days: int = Field(default=0, ge=0)
    prediction_status: Literal["ACCUMULATING", "ACTIVE", "REFUSED"] = "ACCUMULATING"
    prediction_limitation: str = "需要至少 60 个带反馈日期，且预测必须优于明天等于今天的基线。"
    intelligence_version: str = INTELLIGENCE_VERSION
    decision_policy_version: str = DECISION_POLICY_VERSION
    evidence_version: str = EVIDENCE_VERSION
    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    baselines: list[BaselineStats] = Field(default_factory=list)
    long_term_trends: list[TrendFeature] = Field(default_factory=list)
    training_response_patterns: list[PersonalResponsePattern] = Field(default_factory=list)
    response_window_summaries: list[PersonalWindowSummary] = Field(default_factory=list)
    subjective_feedback_distributions: list[PersonalMetricStats] = Field(default_factory=list)
    personal_associations: list[PersonalAssociation] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)

    association_only: Literal[True] = True


class LinkRecommendationInput(BaseModel):
    workout_source: str = Field(min_length=1, max_length=32)
    workout_id: str = Field(min_length=1, max_length=128)


class AnalysisRun(BaseModel):
    id: str
    user_id: str
    target_date: DateValue
    status: AnalysisRunStatus
    started_at: datetime
    completed_at: datetime | None = None
    intelligence_version: str = INTELLIGENCE_VERSION
    decision_policy_version: str = DECISION_POLICY_VERSION
    evidence_version: str = EVIDENCE_VERSION
    error: str | None = None
    profile_revision_used: int | None = Field(default=0, ge=0)
    input_revision_used: int = Field(default=0, ge=0)
    config_digest: str = Field(default="", min_length=0, max_length=64)
    input_manifest: dict[str, Any] = Field(default_factory=dict)
    input_manifest_hash: str = Field(default="", max_length=64)


class AnalysisResult(BaseModel):
    run: AnalysisRun
    daily: DailyProfile
    weekly: WeeklyProfile
    monthly: MonthlyProfile
    recommendation: RecommendationInstance
    training_responses: list[TrainingResponse] = Field(default_factory=list)
    personal_model: PersonalModel
    personal_associations: PersonalAssociationProfile
    open_health_insights: "OpenHealthBundle | None" = None
    morning_briefing: MorningBriefing


# Open Health Insights 1.0 is intentionally isolated from the Daily/Weekly/Monthly
# schemas. It is a shadow-only contract and must not drive DecisionEngine actions.
OPEN_HEALTH_SCHEMA_VERSION = "1.0"


class OpenHealthStatus(str, Enum):
    AVAILABLE = "AVAILABLE"
    PARTIAL = "PARTIAL"
    REFUSED = "REFUSED"


class OpenHealthRefusalReason(BaseModel):
    code: str
    detail: str
    missing_inputs: list[str] = Field(default_factory=list)


class OpenHealthProvenance(BaseModel):
    source: str
    source_scope: str = "unknown"
    device_id: str | None = None
    module: str | None = None
    algorithm: str | None = None
    upstream_revision: str | None = None


class ReadinessInsight(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_date: DateValue
    stream: Literal["ln_rmssd"] = "ln_rmssd"
    ln_rmssd: float | None = None
    baseline_ln_rmssd: float | None = None
    delta: float | None = None
    swc: float | None = None
    state: Literal["suppressed", "normal", "elevated", "unavailable"] = "unavailable"
    history_nights: int = Field(default=0, ge=0)
    prior_nights: int = Field(default=0, ge=0)
    rr_available: bool = True
    composite_score: int | None = Field(default=None, ge=0, le=100)
    component_scores: dict[str, float] = Field(default_factory=dict)
    applied_weights: dict[str, float] = Field(default_factory=dict)
    missing_components: list[str] = Field(default_factory=list)
    driver_labels: list[str] = Field(default_factory=list, max_length=3)
    hrv_normal_low: float | None = None
    hrv_normal_high: float | None = None
    hrv_out_of_range_streak: int = Field(default=0, ge=0)


class AnomalyInsight(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_date: DateValue
    dimensions: list[Literal["ln_rmssd", "rhr", "resp"]] = Field(default_factory=list)
    score: float | None = None
    threshold: float | None = None
    flagged: bool = False
    streak_days: int = Field(default=0, ge=0)
    gap_reset: bool = False
    dimension_scores: dict[str, float] = Field(default_factory=dict)
    method: Literal["robust_mahalanobis"] = "robust_mahalanobis"
    diagnostic: Literal[False] = False


class SleepRegularityInsight(BaseModel):
    model_config = ConfigDict(extra="forbid")

    window_days: Literal[7, 28]
    minimum_nights: Literal[5, 14]
    available_nights: int = Field(default=0, ge=0)
    bedtime_circular_mad_minutes: float | None = None
    wake_circular_mad_minutes: float | None = None
    midpoint_circular_mad_minutes: float | None = None
    status: Literal["AVAILABLE", "REFUSED"] = "REFUSED"


class SleepInsight(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_date: DateValue
    time_in_bed_minutes: float | None = None
    sleep_minutes: float | None = None
    efficiency: float | None = None
    bedtime: str | None = None
    wake_time: str | None = None
    midpoint: str | None = None
    regularity: list[SleepRegularityInsight] = Field(default_factory=list)
    target_minutes: int | None = None
    target_met: bool | None = None
    target_gap_minutes: float | None = None
    target_status: Literal["AVAILABLE", "REFUSED"] = "REFUSED"
    naps_known: bool = False
    nap_minutes: float | None = None


class WorkoutTrimpInsight(BaseModel):
    """One workout's Banister TRIMP result, independent of report wording."""

    model_config = ConfigDict(extra="forbid")

    workout_id: str
    source: str
    date: DateValue
    trimp: float | None = Field(default=None, ge=0)
    rhr_bpm: float | None = Field(default=None, ge=1)
    hrmax_bpm: float | None = Field(default=None, ge=1)
    selected_source_scope: str | None = None
    selected_device_id: str | None = None
    sample_count: int = Field(default=0, ge=0)
    credited_minutes: float = Field(default=0, ge=0)
    active_duration_minutes: float = Field(default=0, ge=0)
    coverage_ratio: float = Field(default=0, ge=0, le=1)
    clamped_high_hr_points: int = Field(default=0, ge=0)
    lower_bound: bool = False


class TrainingLoadDailyPoint(BaseModel):
    """A natural-calendar-day load value; unknown is distinct from zero rest."""

    model_config = ConfigDict(extra="forbid")

    date: DateValue
    status: Literal["REST", "SCORED", "UNKNOWN"]
    trimp: float | None = Field(default=None, ge=0)
    workout_count: int = Field(default=0, ge=0)
    scored_workout_count: int = Field(default=0, ge=0)
    unknown_workout_count: int = Field(default=0, ge=0)
    atl: float | None = Field(default=None, ge=0)
    ctl: float | None = Field(default=None, ge=0)
    tsb: float | None = None
    lower_bound: bool = False


class TrainingLoadInsight(BaseModel):
    """Forty-two natural days of TRIMP and Banister impulse-response load."""

    model_config = ConfigDict(extra="forbid")

    target_date: DateValue
    period_start: DateValue
    period_end: DateValue
    window_days: Literal[42] = 42
    daily_points: list[TrainingLoadDailyPoint] = Field(default_factory=list, max_length=42)
    atl: float | None = Field(default=None, ge=0)
    ctl: float | None = Field(default=None, ge=0)
    tsb: float | None = None
    atl_tau_days: Literal[7] = 7
    ctl_tau_days: Literal[42] = 42
    coverage_ratio: float = Field(default=0, ge=0, le=1)
    recent_7d_coverage_ratio: float = Field(default=0, ge=0, le=1)
    detail_coverage_ratio: float = Field(default=0, ge=0, le=1)
    unknown_dates: list[DateValue] = Field(default_factory=list, max_length=42)
    workout_trimp: list[WorkoutTrimpInsight] = Field(default_factory=list)
    lower_bound: bool = False


# Stable aliases for callers that use the shorter daily-point terminology.
DailyTrimpPoint = TrainingLoadDailyPoint
DailyLoadPoint = TrainingLoadDailyPoint
DailyTrainingLoadPoint = TrainingLoadDailyPoint


OpenHealthPayload = (
    ReadinessInsight
    | AnomalyInsight
    | SleepInsight
    | WorkoutTrimpInsight
    | TrainingLoadInsight
)


class OpenHealthInsights(BaseModel):
    schema_version: Literal["1.0"] = OPEN_HEALTH_SCHEMA_VERSION
    algorithm_id: str
    version: Literal["1.0"] = OPEN_HEALTH_SCHEMA_VERSION
    upstream_revision: str
    shadow_only: Literal[True] = True
    status: OpenHealthStatus
    tier: str
    inputs_used: list[str] = Field(default_factory=list)
    coverage: dict[str, Any] = Field(default_factory=dict)
    confidence: float | ConfidenceBand = ConfidenceBand.NONE
    drivers: list[str] = Field(default_factory=list)
    note: str | None = None
    refusal_reason: OpenHealthRefusalReason | None = None
    provenance: list[OpenHealthProvenance] = Field(default_factory=list)
    profile_revision_used: int = Field(default=0, ge=0)
    payload: OpenHealthPayload | None = None


class OpenHealthBundle(BaseModel):
    schema_version: Literal["1.0"] = OPEN_HEALTH_SCHEMA_VERSION
    target_date: DateValue
    profile_revision_used: int = Field(default=0, ge=0)
    readiness: OpenHealthInsights | None = None
    anomaly: OpenHealthInsights | None = None
    sleep: OpenHealthInsights | None = None
    training_load: OpenHealthInsights | None = None


class OpenHealthCoverage(BaseModel):
    """Typed coverage summary used by period reports, not a recomputation."""

    window_days: int = Field(ge=0)
    observed_days: int = Field(ge=0)
    required_days: int = Field(ge=0)
    ratio: float = Field(ge=0, le=1)
    status: OpenHealthStatus


class OpenHealthPeriodSummary(BaseModel):
    period_start: DateValue
    period_end: DateValue
    period_days: int = Field(ge=0)
    scope: Literal["TARGET_DAY_WITH_PERIOD_COVERAGE"] = "TARGET_DAY_WITH_PERIOD_COVERAGE"
    target_date: DateValue
    status: OpenHealthStatus
    drivers: list[str] = Field(default_factory=list, max_length=4)
    refusal_reasons: list[OpenHealthRefusalReason] = Field(default_factory=list, max_length=4)


class OpenHealthSummary(BaseModel):
    """Compact Context projection; never contains the full OpenHealthBundle."""

    profile_revision_used: int = Field(default=0, ge=0)
    status: OpenHealthStatus
    readiness_state: str | None = None
    anomaly_flagged: bool | None = None
    load_status: OpenHealthStatus | None = None
    drivers: list[str] = Field(default_factory=list, max_length=2)
    refusal_reasons: list[OpenHealthRefusalReason] = Field(default_factory=list, max_length=4)
    missing_inputs: list[str] = Field(default_factory=list, max_length=8)


# Resolve forward references used by the versioned report/context contracts.
DailyProfile.model_rebuild()
WeeklyProfile.model_rebuild()
MonthlyProfile.model_rebuild()
AgentContext.model_rebuild()
AnalysisResult.model_rebuild()
