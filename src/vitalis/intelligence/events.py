"""Explainable health-event detection over normalized facts and personal baselines."""

from datetime import date, timedelta
from hashlib import sha256
from statistics import median

from .baseline import BaselineEngine
from .contracts import (
    Availability,
    BaselineStats,
    ConfidenceBand,
    EventSeverity,
    HealthEvent,
    HealthEventEvidence,
    HrvFeatures,
    RecoveryFeatures,
    RecoveryState,
    TrainingFeatures,
    TrendFeature,
)
from .localization import CONFIDENCE_LABELS
from .profile import RawDailyProfile
from .trend import METRIC_LABELS, stream_daily_values


EVENT_LABELS = {
    "HRV_DROP": "心率变异性持续下降",
    "HRV_RECOVERY": "心率变异性持续恢复",
    "RHR_ELEVATED": "静息心率持续偏高",
    "SLEEP_DEFICIT": "持续睡眠不足",
    "SLEEP_IMPROVEMENT": "睡眠持续改善",
    "TRAINING_LOAD_SPIKE": "训练负荷明显增加",
    "TRAINING_GAP": "训练连续中断",
    "RECOVERY_SUPPRESSED": "恢复状态受抑制",
    "BODY_SIGNAL_WARNING": "多个身体信号同时偏离",
    "BODY_SIGNAL_WATCH": "昨夜多个身体信号明显偏离",
    "HRV_UNUSUAL_HIGH": "昨夜 HRV 异常升高",
    "ACTIVITY_DROP": "活动量明显下降",
    "ACTIVITY_SURGE": "活动量明显增加",
}
SEVERITY_LABELS = {
    EventSeverity.INFO: "提示",
    EventSeverity.MODERATE: "中等",
    EventSeverity.HIGH: "较高",
}


class HealthEventEngine:
    def detect(
        self,
        raw: RawDailyProfile,
        baselines: dict[str, list[BaselineStats]],
        trends: list[TrendFeature],
        hrv: HrvFeatures,
        recovery: RecoveryFeatures,
        training: TrainingFeatures | None = None,
    ) -> list[HealthEvent]:
        events: list[HealthEvent] = []
        hrv_metric = hrv.preferred_metric
        outlier = recovery.readiness_component_provenance.get("hrv", {}).get("outlier")
        if outlier:
            events.append(_simple_event(
                raw.user_id, "HRV_UNUSUAL_HIGH", raw.day, raw.day,
                "昨夜 HRV 明显高于平时，原因不明，单凭这次升高无法判断恢复好坏。",
                ConfidenceBand.LOW, [
                    HealthEventEvidence(fact="sleep_hrv", fact_label="夜间 HRV 相对个人中位数",
                                        value=outlier["percent"], unit="%"),
                ], metric="sleep_hrv", baseline_window_days=28, deviation_percent=outlier["percent"],
                severity=EventSeverity.INFO,
            ))
        elif hrv_metric:
            baseline = _best_baseline(baselines, hrv_metric, hrv.preferred_device_id)
            if baseline:
                daily = _daily_for_baseline(raw, baseline)
                events.extend(_persistent_deviation_event(
                    raw.user_id,
                    raw.day,
                    daily,
                    baseline,
                    below_type="HRV_DROP",
                    above_type="HRV_RECOVERY",
                ))

        rhr_metric, rhr_baseline = _best_rhr_baseline(baselines)
        if rhr_metric and rhr_baseline:
            daily = _daily_for_baseline(raw, rhr_baseline)
            events.extend(_persistent_deviation_event(
                raw.user_id,
                raw.day,
                daily,
                rhr_baseline,
                below_type=None,
                above_type="RHR_ELEVATED",
            ))

        sleep_baseline = _best_baseline(baselines, "sleep_duration", None)
        if sleep_baseline:
            daily = _daily_for_baseline(raw, sleep_baseline)
            events.extend(_persistent_deviation_event(
                raw.user_id,
                raw.day,
                daily,
                sleep_baseline,
                below_type="SLEEP_DEFICIT",
                above_type="SLEEP_IMPROVEMENT",
                absolute_below=420,
            ))

        load_trend = _best_trend(trends, "training_load", 7)
        if (
            load_trend
            and load_trend.status == Availability.AVAILABLE
            and load_trend.change_percent is not None
            and load_trend.change_percent >= 25
        ):
            events.append(_period_event(
                raw.user_id,
                raw.day,
                "TRAINING_LOAD_SPIKE",
                "training_load",
                load_trend,
                summary=_load_spike_summary(load_trend, training),
            ))

        steps_trend = _best_trend(trends, "steps", 7)
        if steps_trend and steps_trend.status == Availability.AVAILABLE:
            if steps_trend.change_percent is not None and steps_trend.change_percent <= -25:
                events.append(_period_event(
                    raw.user_id, raw.day, "ACTIVITY_DROP", "steps", steps_trend
                ))
            elif steps_trend.change_percent is not None and steps_trend.change_percent >= 25:
                events.append(_period_event(
                    raw.user_id, raw.day, "ACTIVITY_SURGE", "steps", steps_trend
                ))

        workout_days = [
            item.get("local_day") for item in raw.workouts
            if isinstance(item.get("local_day"), date)
        ]
        recent_workout = any(
            raw.day - timedelta(days=6) <= workout_day <= raw.day
            for workout_day in workout_days
        )
        prior_workout = any(
            raw.day - timedelta(days=27) <= workout_day < raw.day - timedelta(days=6)
            for workout_day in workout_days
        )
        if not recent_workout and prior_workout:
            events.append(_simple_event(
                raw.user_id,
                "TRAINING_GAP",
                raw.day - timedelta(days=6),
                raw.day,
                "过去 7 天没有训练记录，但此前 21 天存在训练。",
                ConfidenceBand.HIGH,
                [HealthEventEvidence(
                    fact="workout_count_7d",
                    fact_label="近 7 天训练次数",
                    value=0,
                    unit="次",
                )],
            ))

        if recovery.state == RecoveryState.SUPPRESSED:
            events.append(_simple_event(
                raw.user_id,
                "RECOVERY_SUPPRESSED",
                raw.day,
                raw.day,
                "多个恢复信号同时偏离个人基线。",
                ConfidenceBand.HIGH if len(recovery.negative_signals) >= 3 else ConfidenceBand.MODERATE,
                [
                    HealthEventEvidence(
                        fact=code,
                        fact_label=label,
                    )
                    for code, label in zip(
                        recovery.negative_signals,
                        recovery.negative_signal_labels,
                    )
                ],
                severity=EventSeverity.HIGH if len(recovery.negative_signals) >= 3 else EventSeverity.MODERATE,
            ))
        severity_rank = {EventSeverity.INFO: 1, EventSeverity.MODERATE: 2, EventSeverity.HIGH: 3}
        return sorted(
            events,
            key=lambda item: (severity_rank[item.severity], item.type),
            reverse=True,
        )


def body_signal_evaluable(metric: str, item: dict, *, watch: bool) -> bool:
    """Data needed to test a signal, regardless of its value or direction."""
    if item.get("status") != "AVAILABLE":
        return False
    if watch and (item.get("robust_z") is None or item.get("reference_days", 0) < 21):
        return False
    return item.get("robust_z" if metric == "skin_temperature_delta" else "percent") is not None


def detect_body_signal_warning(
    user_id: str,
    target_day: date,
    signals: dict[str, dict],
    *,
    watch: bool = False,
) -> HealthEvent | None:
    """A first-night heads-up needs two large deviations, one systemic.

    Keep the established sustained threshold and use the same adverse
    direction for the evidence and the decision. No favourable signs count.
    """
    names = {
        "resting_hr": "静息心率", "hrv": "HRV",
        "respiratory_rate": "呼吸频率", "skin_temperature_delta": "皮温偏差",
    }
    evidence = []
    reasons = []
    for metric, label in names.items():
        item = signals.get(metric) or {}
        adverse = "below" if metric == "hrv" else "above"
        if not body_signal_evaluable(metric, item, watch=watch) or item.get("direction") != adverse:
            continue
        percent, z = item.get("percent"), item.get("robust_z")
        if watch and abs(z) < 2:
            continue
        if metric == "skin_temperature_delta":
            if z < 1.5:
                continue
            value, unit = z, "z"
        else:
            if abs(percent) < 10:
                continue
            value, unit = percent, "%"
        evidence.append(HealthEventEvidence(fact=metric, fact_label=label, value=value, unit=unit))
        reasons.append("皮温偏高" if metric == "skin_temperature_delta" else
                       label + ("偏低" if adverse == "below" else "偏高"))
    if len(evidence) < 2:
        return None
    period = "昨夜" if watch else "连续两晚"
    return _simple_event(
        user_id, "BODY_SIGNAL_WATCH" if watch else "BODY_SIGNAL_WARNING",
        target_day, target_day,
        period + "、".join(reasons) + "。",
        ConfidenceBand.LOW if watch else ConfidenceBand.MODERATE,
        evidence, baseline_window_days=28,
        severity=EventSeverity.INFO if watch else EventSeverity.MODERATE,
    )


def _persistent_deviation_event(
    user_id: str,
    target_day: date,
    daily: dict[date, float],
    baseline: BaselineStats,
    *,
    below_type: str | None,
    above_type: str | None,
    absolute_below: float | None = None,
) -> list[HealthEvent]:
    directions: list[tuple[date, str, float]] = []
    for offset in range(0, 14):
        day = target_day - timedelta(days=offset)
        value = daily.get(day)
        if value is None:
            break
        deviation = BaselineEngine.deviation(value, baseline)
        direction = deviation.direction
        if absolute_below is not None and value < absolute_below:
            direction = "below"
        directions.append((day, direction, value))
    if not directions:
        return []
    target_direction = directions[0][1]
    event_type = below_type if target_direction == "below" else above_type if target_direction == "above" else None
    if event_type is None:
        return []
    persistent = []
    for item in directions:
        if item[1] != target_direction:
            break
        persistent.append(item)
    if len(persistent) < 3:
        return []
    values = [item[2] for item in persistent]
    center = median(values)
    deviation = BaselineEngine.deviation(center, baseline)
    severity = (
        EventSeverity.HIGH
        if len(persistent) >= 5 or abs(deviation.percent or 0) >= 20
        else EventSeverity.MODERATE
    )
    confidence = ConfidenceBand.HIGH if baseline.coverage_ratio >= 0.8 else ConfidenceBand.MODERATE
    start = persistent[-1][0]
    summary = (
        f"{METRIC_LABELS.get(baseline.metric, baseline.metric)}已连续 "
        f"{len(persistent)} 天{('低于' if target_direction == 'below' else '高于')}个人基线。"
    )
    return [_simple_event(
        user_id,
        event_type,
        start,
        target_day,
        summary,
        confidence,
        [
            HealthEventEvidence(
                fact="period_median",
                fact_label="事件期间中位数",
                value=round(float(center), 2),
                unit=baseline.unit,
            ),
            HealthEventEvidence(
                fact="baseline_reference",
                fact_label="28 天个人基线",
                value=baseline.reference_value,
                unit=baseline.unit,
            ),
        ],
        metric=baseline.metric,
        deviation_percent=deviation.percent,
        baseline_window_days=baseline.window_days,
        severity=severity,
    )]


_LOAD_SPIKE_ADVICE = "加量偏快；接下来几天先别再加量，留意疲劳和睡眠。"


def _load_spike_summary(trend: TrendFeature, training: TrainingFeatures | None) -> str:
    """Week-over-week growth placed against the 4-week context the analyzer saved.

    A light previous week turns any training into a huge percentage
    (2026-10-13: +1546 %), so growth of 100 % or more is said in words, and the
    verdict follows the comparison with the three weeks before when it exists.
    """
    days = trend.window_days
    change = trend.change_percent
    head = (
        f"近 {days} 天训练负荷比之前 {days} 天多一倍以上" if change >= 100
        else f"近 {days} 天训练负荷比之前 {days} 天多 {change:.0f}%"
    )
    deviation = training.load_deviation if training is not None else None
    if deviation is None or deviation.percent is None or deviation.direction not in {"above", "near", "below"}:
        return f"{head}，{_LOAD_SPIKE_ADVICE}"
    if deviation.direction == "above":
        return f"{head}，也比前 3 周的周平均高 {deviation.percent:.0f}%，{_LOAD_SPIKE_ADVICE}"
    context = "差不多" if deviation.direction == "near" else "还少"
    return f"{head}，但和前 3 周的周平均相比{context}，属于回到平时的训练量。"


def _period_summary(event_type: str, trend: TrendFeature) -> str:
    """The change in plain words: how big, what it means, and what to do next."""
    days = trend.window_days
    change = trend.change_percent
    if event_type == "ACTIVITY_DROP":
        return f"近 {days} 天步数比之前 {days} 天少 {abs(change):.0f}%，日常活动明显减少。"
    if event_type == "ACTIVITY_SURGE":
        return f"近 {days} 天步数比之前 {days} 天多 {change:.0f}%，日常活动明显增加。"
    return f"{trend.metric_label}较前一周期变化 {change:+.1f}%。"


def _period_event(
    user_id: str,
    target_day: date,
    event_type: str,
    metric: str,
    trend: TrendFeature,
    *,
    summary: str | None = None,
) -> HealthEvent:
    return _simple_event(
        user_id,
        event_type,
        target_day - timedelta(days=trend.window_days - 1),
        target_day,
        summary or _period_summary(event_type, trend),
        trend.confidence,
        [
            HealthEventEvidence(
                fact="period_change",
                fact_label="较前一周期变化",
                value=trend.change_percent,
                unit="%",
            )
        ],
        metric=metric,
        deviation_percent=trend.change_percent,
        severity=EventSeverity.MODERATE,
    )


def _simple_event(
    user_id: str,
    event_type: str,
    start: date,
    end: date,
    summary: str,
    confidence: ConfidenceBand,
    evidence: list[HealthEventEvidence],
    *,
    metric: str | None = None,
    deviation_percent: float | None = None,
    baseline_window_days: int | None = None,
    severity: EventSeverity = EventSeverity.MODERATE,
) -> HealthEvent:
    identity = sha256(
        f"{user_id}|{event_type}|{metric or ''}|{start.isoformat()}".encode("utf-8")
    ).hexdigest()[:24]
    return HealthEvent(
        id=identity,
        type=event_type,
        type_label=EVENT_LABELS[event_type],
        severity=severity,
        severity_label=SEVERITY_LABELS[severity],
        metric=metric,
        metric_label=METRIC_LABELS.get(metric) if metric else None,
        start_date=start,
        end_date=end,
        duration_days=(end - start).days + 1,
        deviation_percent=deviation_percent,
        baseline_window_days=baseline_window_days,
        confidence=confidence,
        confidence_label=CONFIDENCE_LABELS[confidence.value],
        summary=summary,
        evidence=evidence,
    )


def _best_baseline(
    baselines: dict[str, list[BaselineStats]],
    metric: str,
    device_id: str | None,
) -> BaselineStats | None:
    candidates = [
        item for item in baselines.get(metric, [])
        if item.window_days == 28
        and item.status == Availability.AVAILABLE
        and (device_id is None or item.device_id == device_id)
    ]
    return max(candidates, key=lambda item: item.distinct_days, default=None)


def _best_rhr_baseline(
    baselines: dict[str, list[BaselineStats]],
) -> tuple[str | None, BaselineStats | None]:
    for metric in ("sleep_rhr", "resting_hr"):
        baseline = _best_baseline(baselines, metric, None)
        if baseline:
            return metric, baseline
    return None, None


def _daily_for_baseline(raw: RawDailyProfile, baseline: BaselineStats) -> dict[date, float]:
    streams = stream_daily_values(raw.series.get(baseline.metric, []))
    return streams.get(
        (baseline.source, baseline.source_scope, baseline.device_id, baseline.unit),
        {},
    )


def _best_trend(
    trends: list[TrendFeature],
    metric: str,
    window_days: int,
) -> TrendFeature | None:
    candidates = [
        item for item in trends
        if item.metric == metric and item.window_days == window_days
    ]
    return max(candidates, key=lambda item: item.current_distinct_days, default=None)
