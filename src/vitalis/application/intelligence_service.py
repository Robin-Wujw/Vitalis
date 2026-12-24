"""Explicit intelligence commands, read-only queries, and user actions."""

from datetime import date, datetime, timedelta, timezone
import hashlib
import logging
import json
from typing import Callable
from time import perf_counter
from uuid import uuid4

from vitalis.application.analysis import (
    AnalysisDataset,
    AnalysisPolicy,
    AnalysisRequest,
    analyze_with_trace,
    build_daily_profile,
    build_report_projections,
)
from vitalis.application.analysis_policy import (
    analysis_policy_digest,
    installed_analysis_rules_digest,
)
from vitalis.application.ports import (
    AnalysisJobRepository,
    IntelligenceUowFactory,
    JobClaim,
)
from vitalis.intelligence.evidence import EVIDENCE_REFS
from vitalis.intelligence.report_periods import (
    delivery_period_dates,
    resolve_month_period,
    resolve_week_period,
)

from vitalis.intelligence.context import AgentContextEngine
from vitalis.intelligence.contracts import (
    AgentContext,
    AnalysisResult,
    AnalysisRun,
    AnalysisRunStatus,
    DailyProfile,
    DECISION_EXPLANATION_SCHEMA_VERSION,
    DecisionExplanation,
    ExplanationSnapshotProvenance,
    HealthEvent,
    HealthEventResponse,
    HealthTimeline,
    MonthlyProfile,
    MorningBriefing,
    OpenHealthBundle,
    PersonalModel,
    PersonalAssociationProfile,
    RecommendationInstance,
    ReportBriefing,
    StrengthExerciseRecord,
    StrengthWorkoutConfirmationInput,
    SubjectiveFeedback,
    SubjectiveFeedbackInput,
    TrendResponse,
    TrainingPreferenceInput,
    TrainingPreferencePatch,
    TrainingPreferences,
    TrainingResponseProfile,
    UserProfile,
    UserProfilePatch,
    WeeklyProfile,
)
from vitalis.intelligence.lifecycle import EventLifecycleEngine
from vitalis.intelligence.morning_briefing import MorningBriefingEngine
from vitalis.intelligence.profile import ProfileLoader
from vitalis.intelligence.strength import normalize_exercise
from vitalis.intelligence.timeline import HealthTimelineEngine
from vitalis.resource_usage import current_rss_mb, peak_rss_mb, reset_peak_rss

log = logging.getLogger("vitalis.analysis")


class AnalysisInputChangedError(RuntimeError):
    """The analysis snapshot became stale before its outputs could publish."""


_DELIVERY_FAILURE_CODES = frozenset({
    "lease_expired_uncertain",
    "snapshot_unavailable",
    "delivery_disabled",
    "stale_report_date",
    "stale_plan_expired",
    "sleep_incomplete",
    "stored_data_incomplete",
    "worker_not_running",
    "delivery_not_created",
    "unusable_sync_state",
    "transport_ambiguous",
    "transport_rejected",
    "render_failed",
})


def _feedback_request_hash(feedback_input: SubjectiveFeedbackInput) -> str:
    """Hash the validated request body using the current idempotency contract."""
    payload = json.dumps(
        feedback_input.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


DAILY_ANALYSIS_BUDGET_SECONDS = 30.0
DAILY_ANALYSIS_BUDGET_MB = 150.0


def analysis_cost(seconds: float, peak_mb: float | None, start_mb: float | None = None) -> dict:
    """Record one run's cost and name each daily-path budget it exceeded.

    ``peak_rss_mb`` is the process peak during the run; the memory budget
    applies to what the analysis added over the resident size at its start,
    so a larger long-lived worker does not count against the analysis.
    """
    exceeded = []
    if seconds > DAILY_ANALYSIS_BUDGET_SECONDS:
        exceeded.append(f"time>{DAILY_ANALYSIS_BUDGET_SECONDS:g}s")
    added = peak_mb - start_mb if peak_mb is not None and start_mb is not None else peak_mb
    if added is not None and added > DAILY_ANALYSIS_BUDGET_MB:
        exceeded.append(f"memory>{DAILY_ANALYSIS_BUDGET_MB:g}MB")
    if exceeded:
        log.warning(
            "daily analysis over budget: %s (%.1fs, peak %s MB)",
            ",".join(exceeded), seconds, peak_mb,
        )
    return {
        "compute_seconds": round(seconds, 2),
        "peak_rss_mb": peak_mb,
        "budget_exceeded": ",".join(exceeded) or None,
    }


class IntelligenceCommand:
    """Run deterministic analysis and persist an immutable result set."""

    def __init__(
        self,
        uow_factory: IntelligenceUowFactory,
        *,
        timezone_name: str,
        catalog_revision: str,
        today_factory: Callable[[], date],
        now_factory: Callable[[], datetime],
        product_context_factory: Callable[[str, date, datetime], dict] | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._timezone = timezone_name
        self._catalog_revision = catalog_revision
        self._today_factory = today_factory
        self._now_factory = now_factory
        self._product_context_factory = product_context_factory

    def analyze(
        self, user_id: str, day: date | None = None, *,
        job_claim: JobClaim | None = None,
        job_repository: AnalysisJobRepository | None = None,
        execution_context: dict | None = None,
    ) -> AnalysisResult:
        target = day or self._today_factory()
        if (job_claim is None) != (job_repository is None):
            raise ValueError("job claim and repository must be provided together")
        if job_claim is not None and (
            job_claim.user_id != user_id or job_claim.target_date != target
        ):
            raise ValueError("job claim does not match analysis request")
        execution_context = dict(job_claim.execution_context or {}) if job_claim is not None else dict(execution_context or {})
        run = AnalysisRun(
            id=uuid4().hex,
            user_id=user_id,
            target_date=target,
            status=AnalysisRunStatus.RUNNING,
            started_at=self._now_factory(),
        )
        clock_start = perf_counter()
        reset_peak_rss()
        start_rss = current_rss_mb()
        try:
            with self._uow_factory() as uow:
                repo = uow.repository
                if job_claim is not None:
                    if not repo.user_exists(user_id):
                        raise ValueError("user not found")
                else:
                    repo.upsert_user(user_id)
                profile = repo.user_profile(user_id)
                run.profile_revision_used = profile.revision
                run.input_revision_used = repo.analysis_input_revision(user_id)
                run.config_digest = analysis_policy_digest(
                    self._timezone,
                    run.intelligence_version,
                    run.decision_policy_version,
                    run.evidence_version,
                    self._catalog_revision,
                    installed_analysis_rules_digest(),
                )
                row = repo.create_analysis_run(run, execution_context=execution_context)
                run.input_manifest = repo.save_analysis_input_manifest(
                    row, run.started_at, timezone_name=self._timezone,
                )
                run.input_manifest_hash = str(run.input_manifest.get("manifest_hash") or "")
                if job_claim is not None and not job_repository.attach_run(
                    uow.transaction, job_claim, run.id
                ):
                    raise RuntimeError("analysis job claim is no longer current")
                uow.commit()

            research_results = {}
            if execution_context.get("refresh_research") is True:
                from .shadow_batch import ShadowBatch

                research_results = ShadowBatch(self._uow_factory,
                    timezone_name=self._timezone, now_factory=lambda: run.started_at,
                ).calculate(user_id, target)

            with self._uow_factory() as uow:
                repo = uow.repository
                raw = ProfileLoader(repo).load(
                    user_id,
                    target,
                    profile=profile,
                    as_of=run.started_at,
                    timezone_name=self._timezone,
                )
                identity = repo.identity_context(user_id)
                previous_evening_report = repo.sent_evening_report(
                    user_id, target - timedelta(days=1), as_of=run.started_at,
                )
                response_feedback = repo.subjective_feedback(
                    user_id, target - timedelta(days=179), target
                )
                for item in response_feedback:
                    if item.workout_id and item.workout_source:
                        raw.feedback_by_workout.setdefault(
                            (item.workout_source, item.workout_id), []
                        ).append(item)
                weekly_period = resolve_week_period(target)
                monthly_period = resolve_month_period(target)
                weekly_feedback = [
                    item.model_dump(mode="json")
                    for item in response_feedback
                    if weekly_period.start <= item.date <= weekly_period.end
                ]
                monthly_feedback = [
                    item.model_dump(mode="json")
                    for item in response_feedback
                    if monthly_period.start <= item.date <= monthly_period.end
                ]
                recommendation_by_workout = repo.recommendations_for_workout_keys(
                    user_id,
                    [
                        (str(item.get("source") or "zepp"), item["workout_id"])
                        for item in raw.workouts if item.get("workout_id")
                    ],
                )
                prior_events = repo.health_events_as_of(user_id, target)
                product_context = (
                    self._product_context_factory(user_id, target, run.started_at)
                    if self._product_context_factory is not None
                    else {}
                )
                model_row = repo.latest_shadow_result(user_id, "response_model", target)
                tracking_row = repo.latest_shadow_result(user_id, "tracking", target)
                prediction_quality = {
                    "response_model": model_row.payload if model_row is not None else None,
                    "tracking": tracking_row.payload if tracking_row is not None else None,
                }
                prediction_quality.update({kind: payload
                    for kind, (_, payload) in research_results.items() if kind in prediction_quality})

            trace = analyze_with_trace(
                AnalysisDataset(
                    raw=raw,
                    identity=identity,
                    previous_evening_report=previous_evening_report,
                    response_feedback=tuple(response_feedback),
                    weekly_feedback=tuple(weekly_feedback),
                    monthly_feedback=tuple(monthly_feedback),
                    recommendation_by_workout=recommendation_by_workout,
                    prior_events=tuple(prior_events),
                    product_contexts={
                        "daily": product_context,
                        "weekly": product_context,
                        "monthly": {**product_context, "prediction_quality": prediction_quality},
                    },
                ),
                AnalysisRequest(
                    user_id=user_id,
                    target_date=target,
                    analysis_run_id=run.id,
                    as_of=run.started_at,
                    timezone=self._timezone,
                    profile_revision=run.profile_revision_used or 0,
                    input_revision=run.input_revision_used,
                    config_digest=run.config_digest,
                ),
                AnalysisPolicy(
                    timezone=self._timezone,
                    evidence_refs=tuple(EVIDENCE_REFS),
                ),
                daily_builder=self._build_daily_from_raw,
            )
            computed = trace.result
            daily = computed.daily
            weekly = computed.weekly
            monthly = computed.monthly
            recommendation = computed.recommendation
            training_responses = computed.training_responses
            association_profile = computed.personal_associations
            personal_model = computed.personal_model
            open_health_bundle = computed.open_health_insights
            morning_briefing = computed.morning_briefing
            response_profile = TrainingResponseProfile(
                analysis_run_id=run.id,
                user_id=user_id,
                date=target,
                generated_at=raw.as_of,
                responses=training_responses,
            )
            with self._uow_factory() as uow:
                repo = uow.repository
                if not repo.lock_analysis_scope(
                    user_id, run.input_revision_used, target,
                ):
                    raise AnalysisInputChangedError("分析输入在计算期间发生变化，请重新运行")
                current_digest = analysis_policy_digest(
                    self._timezone,
                    run.intelligence_version,
                    run.decision_policy_version,
                    run.evidence_version,
                    self._catalog_revision,
                    installed_analysis_rules_digest(),
                )
                if current_digest != run.config_digest:
                    raise AnalysisInputChangedError("分析配置在计算期间发生变化，请重新运行")
                if job_claim is not None:
                    if not job_repository.succeed(uow.transaction, job_claim, run.id):
                        raise RuntimeError("analysis job claim is no longer current")
                for kind, (version, payload) in research_results.items():
                    repo.save_shadow_result(user_id, target, kind, version, payload)
                persisted_events = EventLifecycleEngine().reconcile(
                    repo,
                    run.id,
                    user_id,
                    target,
                    list(trace.detected_events),
                )
                if persisted_events != daily.events:
                    daily = daily.model_copy(update={"events": persisted_events})
                    weekly, monthly, morning_briefing = build_report_projections(
                        run.id,
                        trace.prepared_raw,
                        daily,
                        association_profile.associations,
                        weekly_feedback,
                        monthly_feedback,
                        tuple(EVIDENCE_REFS),
                        open_health_bundle,
                    )
                repo.save_recommendation(recommendation)
                self._save_snapshot(repo, run.id, daily, "daily", target, target)
                self._save_snapshot(
                    repo, run.id, trace.recovery_review, "recovery_review",
                    trace.recovery_review.period_start, target,
                )
                self._save_snapshot(
                    repo,
                    run.id,
                    weekly,
                    "weekly",
                    weekly.period_start,
                    weekly.period_end,
                )
                self._save_snapshot(
                    repo,
                    run.id,
                    monthly,
                    "monthly",
                    monthly.period_start,
                    monthly.period_end,
                )
                self._save_snapshot(
                    repo,
                    run.id,
                    response_profile,
                    "training_responses",
                    target - timedelta(days=89),
                    target,
                )
                self._save_snapshot(
                    repo,
                    run.id,
                    association_profile,
                    "personal_associations",
                    target - timedelta(days=89),
                    target,
                )
                self._save_snapshot(
                    repo,
                    run.id,
                    personal_model,
                    "personal_model",
                    target,
                    target,
                )
                if job_claim is None:
                    repo.resolve_analysis_jobs_for_run(
                        user_id, target, run.id,
                        input_revision=run.input_revision_used, execution_context=execution_context,
                    )
                row = repo.complete_analysis_run(
                    run.id, AnalysisRunStatus.SUCCEEDED.value,
                    cost=analysis_cost(perf_counter() - clock_start, peak_rss_mb(), start_rss),
                )
                if execution_context.get("notification_policy") != "suppress":
                    for delivery_period in ("morning", "evening"):
                        repo.rearm_unavailable_notification_deliveries(
                            user_id,
                            run.id,
                            target,
                            period=delivery_period,
                        )
                    repo.refresh_existing_calendar_notification_deliveries(
                        user_id, run.id, target
                    )
                    if job_claim is not None and job_claim.delivery_period in {
                        "morning", "evening", "weekly", "monthly",
                    }:
                        _, report_end = delivery_period_dates(
                            job_claim.delivery_period, target
                        )
                        repo.enqueue_notification_delivery(
                            user_id,
                            run.id,
                            job_claim.delivery_period,
                            report_end,
                        )
                completed_run = _run_from_row(row)
                uow.commit()
            return AnalysisResult(
                run=completed_run,
                daily=daily,
                weekly=weekly,
                monthly=monthly,
                recommendation=recommendation,
                training_responses=training_responses,
                personal_model=personal_model,
                personal_associations=association_profile,
                open_health_insights=open_health_bundle,
                morning_briefing=morning_briefing,
            )
        except Exception as exc:
            with self._uow_factory() as uow:
                repo = uow.repository
                prior_run = repo.analysis_run(user_id, run.id)
                if prior_run is not None and prior_run.status == AnalysisRunStatus.RUNNING.value:
                    safe_error = (
                        "analysis_input_changed"
                        if isinstance(exc, AnalysisInputChangedError)
                        else "analysis_failed"
                    )
                    repo.complete_analysis_run(
                        run.id, AnalysisRunStatus.FAILED.value, safe_error,
                        cost=analysis_cost(perf_counter() - clock_start, peak_rss_mb(), start_rss),
                    )
                    uow.commit()
            raise

    @staticmethod
    def _save_snapshot(repo, run_id, profile, profile_type, period_start, period_end):
        repo.save_analysis_snapshot(
            run_id,
            profile.user_id,
            profile_type,
            period_start,
            period_end,
            profile.schema_version,
            profile.intelligence_version,
            profile.decision_policy_version,
            profile.evidence_version,
            profile.model_dump(mode="json"),
        )

    @staticmethod
    def _build_daily_from_raw(analysis_run_id: str, raw, identity: dict) -> DailyProfile:
        """Pure daily builder retained as the existing fencing test seam."""
        return build_daily_profile(analysis_run_id, raw, identity)


class IntelligenceQuery:
    """Read already persisted intelligence without triggering analysis."""

    def __init__(
        self,
        uow_factory: IntelligenceUowFactory,
        *,
        today_factory: Callable[[], date],
    ) -> None:
        self._uow_factory = uow_factory
        self._today_factory = today_factory

    @staticmethod
    def _snapshot_metadata(row) -> dict:
        return {
            "analysis_run_id": row.analysis_run_id,
            "profile_type": row.profile_type,
            "period_start": row.period_start,
            "period_end": row.period_end,
            "generated_at": row.generated_at.replace(tzinfo=timezone.utc),
            "schema_version": row.schema_version,
            "intelligence_version": row.intelligence_version,
            "decision_policy_version": row.decision_policy_version,
            "evidence_version": row.evidence_version,
        }

    def research(self, user_id: str, kind: str, start: date, end: date) -> dict:
        from .shadow_batch import shadow_report

        with self._uow_factory() as uow:
            rows = [(row.day, row.payload) for row in
                uow.repository.shadow_results(user_id, kind, start, end)]
        count = len({day for day, _ in rows})
        return {"user_id": user_id, "from": start, "to": end,
            "time_basis": "calendar_day", "qualification": "shadow_only_unvalidated",
            "sample_count": count, "coverage": count / ((end - start).days + 1),
            "summary": shadow_report(kind, rows)}

    @staticmethod
    def _payload_with_state(payload: dict, state: dict) -> dict:
        # Keep the existing facts/sections at the top level while exposing a
        # stable state envelope to API clients that opt into the state endpoint.
        return {**payload, **state}

    @staticmethod
    def _attach_report_state(profile, state: dict):
        context = dict(getattr(profile, "report_context", {}) or {})
        context["report_state"] = {
            "state": state.get("state"),
            "failure_code": state.get("failure_code"),
            "last_good_snapshot": state.get("last_good_snapshot"),
            "stale_since": state.get("stale_since"),
            "job_id": state.get("job_id"),
            "next_action": state.get("next_action"),
        }
        return profile.model_copy(update={"report_context": context})

    def report_state(
        self, user_id: str, profile_type: str, day: date | None = None
    ) -> dict:
        target = day or self._today_factory()
        if profile_type not in {"daily", "weekly", "monthly", "recovery_review"}:
            raise ValueError("unsupported analysis snapshot type")
        with self._uow_factory() as uow:
            repo = uow.repository
            if profile_type in {"daily", "recovery_review"}:
                current = repo.latest_analysis_snapshot(user_id, profile_type, target)
                last_good = repo.latest_good_analysis_snapshot(user_id, profile_type, target)
            else:
                current = repo.latest_analysis_snapshot_for_target(user_id, profile_type, target)
                last_good = repo.latest_good_analysis_snapshot_for_target(
                    user_id, profile_type, target
                )
            selected = last_good or current
            current_exists = (
                current is not None
                and selected is not None
                and selected.analysis_run_id == current.analysis_run_id
            )
            good_meta = self._snapshot_metadata(selected) if selected else None
            good_run = repo.analysis_run(user_id, selected.analysis_run_id) if selected else None
            jobs = [
                item for item in repo.analysis_jobs_for_target(user_id, target)
                if item.status in {"queued", "running", "failed"} and (
                    good_run is None
                    or (
                        item.input_revision is not None
                        and item.input_revision > good_run.input_revision_used
                    )
                    or item.event_type == "explicit_analysis" and (
                        item.created_at > (good_run.completed_at or good_run.started_at)
                    )
                )
            ]
            job = next((item for item in jobs if item.status == "running"), None)
            job = job or next((item for item in jobs if item.status == "queued"), None)
            job = job or next((item for item in jobs if item.status == "failed"), None)
            stale_since = min(
                (item.stale_since for item in jobs if item.stale_since is not None),
                default=None,
            )
            payload = dict(selected.payload or {}) if selected else {}
            failure_code = None
            if job is not None and job.status == "failed":
                failure_code = (
                    "analysis_input_changed"
                    if job.error == "analysis_input_changed"
                    else "analysis_failed"
                )
            job_data = {"id": job.id, "status": job.status} if job is not None else None

        if job_data is not None and job_data["status"] in {"queued", "running"}:
            state_name = job_data["status"]
            next_action = "wait_for_analysis"
        elif job_data is not None and job_data["status"] == "failed":
            state_name = "failed"
            next_action = "retry_analysis"
        elif current_exists:
            state_name = "current"
            next_action = "none"
            stale_since = None
        elif good_meta is not None:
            state_name = "stale"
            next_action = "retry_analysis"
        else:
            state_name = "missing"
            next_action = "enqueue_analysis"
        if stale_since is not None and stale_since.tzinfo is None:
            stale_since = stale_since.replace(tzinfo=timezone.utc)
        state = {
            "state": state_name,
            "failure_code": failure_code,
            "last_good_snapshot": good_meta,
            "stale_since": stale_since,
            "job_id": job_data["id"] if job_data else None,
            "next_action": next_action,
        }
        return self._payload_with_state(payload, state)

    def profile(self, user_id: str) -> UserProfile:
        with self._uow_factory() as uow:
            return uow.repository.user_profile(user_id)

    def daily(self, user_id: str, day: date | None = None) -> DailyProfile | None:
        state = self.report_state(user_id, "daily", day)
        if state["last_good_snapshot"] is None:
            return None
        return self._attach_report_state(DailyProfile.model_validate(state), state)

    def recovery_review(
        self, user_id: str, day: date | None = None, *, start: date | None = None, end: date | None = None,
    ) -> dict | None:
        """Return one compact saved review and an optional same-run detail slice."""
        from vitalis.intelligence.recovery_review import WINDOW

        target = day or self._today_factory()
        if (start is not None or end is not None) and (
            start is None or end is None or not 0 <= (end - start).days < 7
            or end > target or (target - start).days >= WINDOW
        ):
            raise ValueError("逐夜明细需在同一份 28 天回顾内，起止日期齐全且最多 7 天")
        state = self.report_state(user_id, "recovery_review", target)
        if state["last_good_snapshot"] is None:
            return None
        nights = state.pop("nights")
        state.pop("user_id")
        state["latest"] = nights[-1]
        state["timeline"] = [
            {
                "day": n["day"], "status": n["status"], "signals": n["signals"],
                "stream": n["stream"], "limitations": n["limitations"],
                "values": {name: r["value"] for name, r in n["readings"].items()},
                "sleep_minutes": n["sleep"]["value"] if n["sleep"] else None,
                "prior_activity_day_training_minutes": n["previous_training"]["value"] if n["previous_training"] else None,
            }
            for n in nights
        ]
        if start is not None:
            state["nights"] = [n for n in nights if start.isoformat() <= n["day"] <= end.isoformat()]
        return state

    def morning_briefing(
        self, user_id: str, day: date | None = None
    ) -> MorningBriefing | None:
        daily = self.daily(user_id, day)
        return MorningBriefingEngine().build(daily) if daily is not None else None

    def evening_briefing(
        self, user_id: str, day: date | None = None
    ) -> ReportBriefing | None:
        from vitalis.intelligence.evening_briefing import EveningBriefingEngine

        daily = self.daily(user_id, day)
        return EveningBriefingEngine().build(daily) if daily is not None else None

    def weekly_briefing(
        self, user_id: str, day: date | None = None
    ) -> ReportBriefing | None:
        from vitalis.intelligence.weekly_briefing import WeeklyBriefingEngine

        weekly = self.weekly(user_id, day)
        return WeeklyBriefingEngine().build(weekly) if weekly is not None else None

    def monthly_briefing(
        self, user_id: str, day: date | None = None
    ) -> ReportBriefing | None:
        from vitalis.intelligence.monthly_briefing import MonthlyBriefingEngine

        monthly = self.monthly(user_id, day)
        return MonthlyBriefingEngine().build(monthly) if monthly is not None else None

    def weekly(self, user_id: str, day: date | None = None) -> WeeklyProfile | None:
        state = self.report_state(user_id, "weekly", day)
        if state["last_good_snapshot"] is None:
            return None
        return self._attach_report_state(WeeklyProfile.model_validate(state), state)

    def monthly(self, user_id: str, day: date | None = None) -> MonthlyProfile | None:
        state = self.report_state(user_id, "monthly", day)
        if state["last_good_snapshot"] is None:
            return None
        return self._attach_report_state(MonthlyProfile.model_validate(state), state)

    def running(
        self, user_id: str, day: date | None = None, *, include_research: bool = False,
    ) -> dict | None:
        """Project saved running facts; never fit models or request new analysis."""
        daily = self.daily(user_id, day)
        if daily is None:
            return None
        result = daily.model_dump(mode="json", include={
            "user_id", "date", "generated_at", "analysis_run_id",
            "report_context", "data_quality",
        })
        running = daily.features.training.running
        result["running"] = (
            running.model_dump(mode="json", exclude={"performance"})
            if running is not None else None
        )
        result["recorded_effort"] = [
            workout.model_dump(mode="json", include={"workout_id", "source", "date", "session_rpe"})
            for workout in daily.features.training.recent_workouts if workout.type == "running"
        ]
        result["classification_basis"] = "inferred_not_user_goal"
        result["classification_use"] = (
            "Heart-rate/speed classification is not a measured effort or race qualification; "
            "compare saved session RPE and zone source before judging intensity."
        )
        result["trends"] = [
            trend.model_dump(mode="json") for trend in daily.trends
            if trend.metric.startswith("running_")
        ]
        if include_research:
            performance = running.performance if running is not None else None
            result["research"] = {
                "performance": (
                    performance.model_dump(mode="json") if performance is not None else None
                ),
            }
        return result

    def trends(self, user_id: str, day: date | None = None) -> TrendResponse | None:
        daily = self.daily(user_id, day)
        if daily is None:
            return None
        return TrendResponse(
            user_id=user_id,
            date=daily.date,
            generated_at=daily.generated_at,
            trends=daily.trends,
        )

    def events(
        self,
        user_id: str,
        start: date,
        end: date,
        event_type: str | None = None,
    ) -> HealthEventResponse:
        if start > end:
            raise ValueError("开始日期不能晚于结束日期")
        with self._uow_factory() as uow:
            events = uow.repository.health_events(user_id, start, end, event_type)
        return HealthEventResponse(
            user_id=user_id,
            period_start=start,
            period_end=end,
            events=events,
        )

    def explain(self, user_id: str, day: date | None = None) -> DecisionExplanation | None:
        profile = self.daily(user_id, day)
        if profile is None:
            return None
        return DecisionExplanation(
            schema_version=DECISION_EXPLANATION_SCHEMA_VERSION,
            user_id=user_id,
            date=profile.date,
            snapshot=ExplanationSnapshotProvenance(
                analysis_run_id=profile.analysis_run_id,
                generated_at=profile.generated_at,
                schema_version=profile.schema_version,
                intelligence_version=profile.intelligence_version,
                decision_policy_version=profile.decision_policy_version,
                evidence_version=profile.evidence_version,
                data_quality=profile.data_quality,
                report_state=profile.report_context.get("report_state", {}),
            ),
            facts=profile.decision.evidence.facts,
            gates=profile.decision.evidence.gates,
            inferences=profile.decision.driver_labels,
            limitations=profile.decision.limitation_labels,
            action=profile.decision,
            evidence_refs=profile.evidence_refs,
        )

    def context(self, user_id: str, day: date | None = None) -> AgentContext | None:
        target = day or self._today_factory()
        with self._uow_factory() as uow:
            repo = uow.repository
            daily_row = repo.latest_analysis_snapshot(user_id, "daily", target)
            if daily_row is None:
                return None
            weekly_row = repo.analysis_snapshot_for_run_on_or_before(
                user_id, "weekly", target, daily_row.analysis_run_id
            )
            model_row = repo.analysis_snapshot_for_run(
                user_id, "personal_model", target, daily_row.analysis_run_id
            )
            if weekly_row is None or model_row is None:
                return None
            daily = DailyProfile.model_validate(daily_row.payload)
            weekly = WeeklyProfile.model_validate(weekly_row.payload)
            personal_model = PersonalModel.model_validate(model_row.payload)
            # Open-health insights come from the off-peak shadow batch; the
            # context marks them stale when they are not for this day.
            shadow_row = repo.latest_shadow_result(user_id, "open_health", target)
            if shadow_row is not None:
                daily = daily.model_copy(update={
                    "open_health_insights": OpenHealthBundle.model_validate(shadow_row.payload),
                })
            weekly_period = resolve_week_period(target)
            feedback = repo.subjective_feedback(
                user_id, weekly_period.start, weekly_period.end
            )
            events = repo.health_events_as_of(user_id, target)
            profile = repo.user_profile(user_id)
        return AgentContextEngine().build(
            daily, weekly, events, feedback, personal_model, profile
        )

    def timeline(
        self,
        user_id: str,
        start: date,
        end: date,
        limit: int = 100,
    ) -> HealthTimeline:
        if start > end:
            raise ValueError("开始日期不能晚于结束日期")
        with self._uow_factory() as uow:
            repo = uow.repository
            row = repo.latest_analysis_snapshot_on_or_before(
                user_id, "training_responses", end
            )
            response_profile = (
                TrainingResponseProfile.model_validate(row.payload) if row else None
            )
            monthly_row = repo.latest_analysis_snapshot_on_or_before(
                user_id, "monthly", end
            )
            monthly = MonthlyProfile.model_validate(monthly_row.payload) if monthly_row else None
            association_row = repo.latest_analysis_snapshot_on_or_before(
                user_id, "personal_associations", end
            )
            associations = (
                PersonalAssociationProfile.model_validate(association_row.payload)
                if association_row else None
            )
            return HealthTimelineEngine().build(
                repo,
                user_id,
                start,
                end,
                response_profile,
                monthly,
                associations,
                limit,
            )

    def feedback(
        self,
        user_id: str,
        start: date,
        end: date,
    ) -> list[SubjectiveFeedback]:
        with self._uow_factory() as uow:
            return uow.repository.subjective_feedback(user_id, start, end)

    def training_preferences(self, user_id: str) -> TrainingPreferences:
        with self._uow_factory() as uow:
            return uow.repository.training_preferences(user_id)

    def recommendation(
        self, user_id: str, recommendation_id: str
    ) -> RecommendationInstance | None:
        with self._uow_factory() as uow:
            return uow.repository.recommendation(user_id, recommendation_id)

    def training_responses(
        self, user_id: str, day: date | None = None
    ) -> TrainingResponseProfile | None:
        target = day or self._today_factory()
        with self._uow_factory() as uow:
            repo = uow.repository
            row = repo.latest_analysis_snapshot(user_id, "training_responses", target)
            row = row or repo.latest_good_analysis_snapshot(user_id, "training_responses", target)
            return TrainingResponseProfile.model_validate(row.payload) if row else None

    def personal_model(
        self, user_id: str, day: date | None = None
    ) -> PersonalModel | None:
        target = day or self._today_factory()
        with self._uow_factory() as uow:
            repo = uow.repository
            row = repo.latest_analysis_snapshot(user_id, "personal_model", target)
            row = row or repo.latest_good_analysis_snapshot(user_id, "personal_model", target)
            return PersonalModel.model_validate(row.payload) if row else None

    def personal_associations(
        self, user_id: str, day: date | None = None
    ) -> PersonalAssociationProfile | None:
        target = day or self._today_factory()
        with self._uow_factory() as uow:
            repo = uow.repository
            row = repo.latest_analysis_snapshot(user_id, "personal_associations", target)
            row = row or repo.latest_good_analysis_snapshot(
                user_id, "personal_associations", target
            )
            return PersonalAssociationProfile.model_validate(row.payload) if row else None

    def deliveries(self, user_id: str, limit: int = 100) -> list[dict]:
        """Return user-scoped delivery state without lease or provider errors.

        A report that never got a delivery intent (worker down, no analysis)
        appears as ``missed`` from its stored target-missed alert.
        """
        with self._uow_factory() as uow:
            rows = uow.repository.notification_deliveries(user_id, limit=limit)
            known = {(row.period, row.target_date) for row in rows}
            missed = [
                {
                    "delivery_id": None,
                    "analysis_run_id": None,
                    "target_date": alert.target_date,
                    "period": alert.period,
                    "status": "missed",
                    "failure_code": (
                        cause if (cause := (alert.payload or {}).get("cause"))
                        in _DELIVERY_FAILURE_CODES else None
                    ),
                    "provider_id": None,
                    "provider_status": None,
                    "template": None,
                    "renderer_version": None,
                    "content_sha256": None,
                    "attempt_count": 0,
                    "send_attempt_count": 0,
                    "poll_attempt_count": 0,
                    "next_attempt_at": None,
                    "next_poll_at": None,
                    "created_at": alert.created_at,
                    "updated_at": alert.updated_at,
                }
                for alert in uow.repository.delivery_alerts(user_id, limit=limit)
                if alert.reason == "delivery_target_missed"
                and (alert.period, alert.target_date) not in known
                and (alert.payload or {}).get("delivery_present") is False
            ]
            delivered = [
                {
                    "delivery_id": row.id,
                    "analysis_run_id": row.analysis_run_id,
                    "target_date": row.target_date,
                    "period": row.period,
                    "status": row.status,
                    "failure_code": (
                        row.last_error
                        if row.last_error in _DELIVERY_FAILURE_CODES else None
                    ),
                    "provider_id": row.provider_id,
                    "provider_status": row.provider_status,
                    "template": row.template,
                    "renderer_version": row.renderer_version,
                    "content_sha256": row.content_sha256,
                    "attempt_count": row.attempt_count,
                    "send_attempt_count": row.send_attempt_count,
                    "poll_attempt_count": row.poll_attempt_count,
                    "next_attempt_at": row.next_attempt_at,
                    "next_poll_at": row.next_poll_at,
                    "created_at": row.created_at,
                    "updated_at": row.updated_at,
                }
                for row in rows
            ]
            if not missed:
                return delivered
            merged = sorted(
                delivered + missed,
                key=lambda item: (item["target_date"], item["period"]),
            )
            merged.sort(key=lambda item: item["target_date"], reverse=True)
            return merged[:limit]


class IntelligenceAction:
    """Persist explicit user actions without running health analysis."""

    def __init__(
        self,
        uow_factory: IntelligenceUowFactory,
        *,
        today_factory: Callable[[], date],
    ) -> None:
        self._uow_factory = uow_factory
        self._today_factory = today_factory

    def _enqueue_input(
        self,
        repository,
        user_id: str,
        target_date: date,
        *,
        event_type: str,
        streams: set[str],
        affected_dates: set[date] | None = None,
        reason: str,
    ) -> None:
        repository.enqueue_analysis_job(
            user_id,
            target_date,
            event_type=event_type,
            source="user",
            affected_dates=affected_dates or {target_date},
            affected_streams=streams,
            reason=reason,
        )

    def patch_profile(
        self, user_id: str, profile_patch: UserProfilePatch
    ) -> UserProfile:
        with self._uow_factory() as uow:
            repo = uow.repository
            repo.upsert_user(user_id)
            before = repo.user_profile(user_id)
            result = repo.patch_user_profile(user_id, profile_patch)
            if result.revision != before.revision:
                target = self._today_factory()
                self._enqueue_input(
                    repo, user_id, target, event_type="profile",
                    streams={"profile", "recommendation"},
                    reason="user profile changed",
                )
            uow.commit()
            return result

    def acknowledge_event(self, user_id: str, event_id: str) -> HealthEvent | None:
        with self._uow_factory() as uow:
            result = uow.repository.acknowledge_health_event(user_id, event_id)
            uow.commit()
            return result

    def complete_recommendation(
        self,
        user_id: str,
        recommendation_id: str,
        workout_id: str,
        workout_source: str = "zepp",
    ) -> RecommendationInstance:
        with self._uow_factory() as uow:
            result = uow.repository.link_recommendation(
                user_id, recommendation_id, workout_id, workout_source
            )
            uow.commit()
            return result

    def log_feedback(
        self,
        user_id: str,
        feedback_input: SubjectiveFeedbackInput,
        *,
        idempotency_key: str | None = None,
    ) -> SubjectiveFeedback:
        """Validate and persist feedback, including any idempotency ledger write."""
        request_hash = (
            _feedback_request_hash(feedback_input)
            if idempotency_key is not None
            else None
        )
        with self._uow_factory() as uow:
            repo = uow.repository
            if idempotency_key is None:
                result = self._save_feedback(repo, user_id, feedback_input)
            else:
                result = repo.create_or_reuse_feedback_request(
                    user_id,
                    idempotency_key,
                    request_hash,
                    lambda: self._save_feedback(repo, user_id, feedback_input),
                )
            uow.commit()
            return result

    def _save_feedback(
        self,
        repository: object,
        user_id: str,
        feedback_input: SubjectiveFeedbackInput,
    ) -> SubjectiveFeedback:
        target = feedback_input.date or self._today_factory()
        if feedback_input.workout_id and not repository.workout(
            user_id,
            feedback_input.workout_id,
            source=feedback_input.workout_source or "",
        ):
            raise ValueError("指定训练不存在或不属于当前用户")
        if feedback_input.recommendation_id:
            recommendation = repository.recommendation(
                user_id, feedback_input.recommendation_id
            )
            if recommendation is None:
                raise ValueError("训练建议不存在或不属于当前用户")
            if (
                recommendation.linked_workout_source != feedback_input.workout_source
                or recommendation.linked_workout_id != feedback_input.workout_id
            ):
                raise ValueError("训练反馈与建议关联的训练不一致")
        feedback = SubjectiveFeedback(
            id=uuid4().hex,
            user_id=user_id,
            date=target,
            **feedback_input.model_dump(exclude={"date"}),
        )
        return repository.save_subjective_feedback(feedback)

    def confirm_strength_workout(
        self,
        user_id: str,
        workout_id: str,
        confirmation: StrengthWorkoutConfirmationInput,
        workout_source: str = "zepp",
    ) -> list[StrengthExerciseRecord]:
        with self._uow_factory() as uow:
            repo = uow.repository
            workout = repo.workout(user_id, workout_id, source=workout_source)
            if workout is None:
                raise ValueError("指定训练不存在或不属于当前用户")
            data = workout.data or {}
            if data.get("training_family") != "strength" and data.get("type") != "strength":
                raise ValueError("指定训练不是力量训练")
            exercises = [
                normalize_exercise(
                    user_id,
                    workout_id,
                    order,
                    item,
                    confirmation.session_focus,
                    workout_source=workout_source,
                )
                for order, item in enumerate(confirmation.exercises, start=1)
            ]
            result = repo.replace_strength_exercises(
                user_id, workout_id, exercises, workout_source
            )
            uow.commit()
            return result

    def set_training_preferences(
        self, user_id: str, preferences: TrainingPreferenceInput
    ) -> TrainingPreferences:
        with self._uow_factory() as uow:
            repo = uow.repository
            repo.upsert_user(user_id)
            before = repo.training_preferences(user_id)
            result = repo.save_training_preferences(user_id, preferences)
            if result.model_dump(mode="json", exclude={"updated_at"}) != before.model_dump(
                mode="json", exclude={"updated_at"}
            ):
                self._enqueue_input(
                    repo, user_id, self._today_factory(), event_type="preferences",
                    streams={"preferences", "recommendation"},
                    reason="training preferences changed",
                )
            uow.commit()
            return result

    def patch_training_preferences(
        self, user_id: str, patch: TrainingPreferencePatch
    ) -> TrainingPreferences:
        with self._uow_factory() as uow:
            repo = uow.repository
            repo.upsert_user(user_id)
            before = repo.training_preferences(user_id)
            result = repo.patch_training_preferences(user_id, patch)
            if result.model_dump(mode="json", exclude={"updated_at"}) != before.model_dump(
                mode="json", exclude={"updated_at"}
            ):
                self._enqueue_input(
                    repo, user_id, self._today_factory(), event_type="preferences",
                    streams={"preferences", "recommendation"},
                    reason="training preferences changed",
                )
            uow.commit()
            return result


def _run_from_row(row) -> AnalysisRun:
    return AnalysisRun(
        id=row.id,
        user_id=row.user_id,
        target_date=row.target_date,
        status=AnalysisRunStatus(row.status),
        started_at=row.started_at.replace(tzinfo=timezone.utc),
        completed_at=(
            row.completed_at.replace(tzinfo=timezone.utc) if row.completed_at else None
        ),
        intelligence_version=row.intelligence_version,
        decision_policy_version=row.decision_policy_version,
        evidence_version=row.evidence_version,
        error=row.error,
        profile_revision_used=row.profile_revision_used,
        input_revision_used=row.input_revision_used,
        config_digest=row.config_digest,
        input_manifest=row.input_manifest or {},
        input_manifest_hash=row.input_manifest_hash or "",
    )
