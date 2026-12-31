"""Assemble application jobs and the verified external source adapter."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from functools import partial
from typing import Callable
from zoneinfo import ZoneInfo

from vitalis.adapters.persistence import HealthRepository, database, session_scope
from vitalis.adapters.persistence.health_reader import SqlHealthReader
from vitalis.adapters.persistence.intelligence_store import SqlIntelligenceStore
from vitalis.adapters.persistence.analysis_jobs import SqlAnalysisJobRepository
from vitalis.application.aggregation import RangeSummaryQuery
from vitalis.application.health_query import HealthQuery
from vitalis.application.product_tracking import ProductTrackingService
from vitalis.adapters.persistence.product_tracking import SqlProductTrackingStore
from vitalis.application.connector import HealthConnector
from vitalis.application.jobs import configure_analysis_jobs as bind_analysis_jobs
from vitalis.application.ports import (
    AnalysisJobRepository,
    AnalysisRunner,
    JobClaim,
    RangeSummaryReader,
)
from vitalis.application.connection import ConnectionService
from vitalis.application.source_accounts import SourceAccountService
from vitalis.application.sync import SyncService
from vitalis.application.sync_jobs import SyncJobService
from vitalis.application.intelligence_service import (
    IntelligenceAction,
    IntelligenceCommand,
    IntelligenceQuery,
)
from vitalis.config import settings
from vitalis.domain import ActivityRecord, NormalizedDaily, SleepRecord, TrainingRecord
from vitalis.adapters.zepp.catalog import load_catalog
from vitalis.time import local_today


def _intelligence_uow():
    return SqlIntelligenceStore(database.UnitOfWork).uow()


def get_intelligence_command(
    *, today_factory: Callable[[], date] | None = None,
    now_factory: Callable[[], datetime] | None = None,
) -> IntelligenceCommand:
    return IntelligenceCommand(
        _intelligence_uow,
        timezone_name=settings.timezone,
        catalog_revision=load_catalog().catalog_revision,
        today_factory=today_factory or local_today,
        now_factory=now_factory or (lambda: datetime.now(timezone.utc)),
        product_context_factory=lambda user_id, day, as_of: get_product_tracking_service(
            today_factory=today_factory or local_today,
            now_factory=now_factory or (lambda: datetime.now(timezone.utc)),
        ).analysis_context(user_id, day, as_of=as_of),
    )


def get_shadow_batch(
    *, now_factory: Callable[[], datetime] | None = None,
):
    from vitalis.application.shadow_batch import ShadowBatch

    return ShadowBatch(
        _intelligence_uow,
        timezone_name=settings.timezone,
        now_factory=now_factory or (lambda: datetime.now(timezone.utc)),
    )


def get_feedback_link_service():
    from vitalis.application.feedback_links import FeedbackLinkService

    return FeedbackLinkService(
        _intelligence_uow,
        save_feedback=get_intelligence_action()._save_feedback,
        now_factory=lambda: datetime.now(timezone.utc),
    )


def get_chart_input_service():
    from vitalis.application.chart_inputs import ChartInputService
    from vitalis.adapters.persistence.chart_inputs import SqlChartInputStore
    return ChartInputService(
        SqlChartInputStore(database.SessionLocal, timezone_name=settings.timezone),
        today_factory=local_today, timezone_name=settings.timezone,
    )


def get_chart_query():
    from vitalis.application.charts import ChartQuery
    from vitalis.adapters.persistence.chart_reader import SqlChartReader
    return ChartQuery(SqlChartReader(database.SessionLocal), timezone_name=settings.timezone)


def get_intelligence_query() -> IntelligenceQuery:
    return IntelligenceQuery(_intelligence_uow, today_factory=local_today)


def get_intelligence_action() -> IntelligenceAction:
    return IntelligenceAction(_intelligence_uow, today_factory=local_today)


def get_product_tracking_service(
    *, today_factory: Callable[[], date] | None = None,
    now_factory: Callable[[], datetime] | None = None,
) -> ProductTrackingService:
    return ProductTrackingService(
        SqlProductTrackingStore(database.SessionLocal, timezone_name=settings.timezone),
        today_factory=today_factory or local_today,
        now_factory=now_factory,
        timezone_name=settings.timezone,
    )


def _run_analysis(claim: JobClaim, *, repository: AnalysisJobRepository) -> str:
    return get_intelligence_command().analyze(
        claim.user_id, claim.target_date, job_claim=claim, job_repository=repository,
    ).run.id


def configure_analysis_jobs(
    *, repository: AnalysisJobRepository | None = None, runner: AnalysisRunner | None = None,
) -> None:
    """Connect the HTTP and worker entry points to the same durable queue."""
    store = repository if repository is not None else SqlAnalysisJobRepository(database.SessionLocal)
    bind_analysis_jobs(
        store,
        runner if runner is not None else partial(_run_analysis, repository=store),
    )


class _SqlRangeSummaryReader(RangeSummaryReader):
    """Compose the SQL repository into the application range-summary port."""

    def load_daily_records(
        self, user_id: str, start: date, end: date
    ) -> list[NormalizedDaily]:
        with session_scope() as db:
            repository = HealthRepository(db)
            sleeps = {
                date.fromisoformat(record["date"]): record
                for record in repository.sleep_range(user_id, start, end)
            }
            activities = {
                date.fromisoformat(record["date"]): record
                for record in repository.activity_range(user_id, start, end)
            }
            training = {
                date.fromisoformat(record["date"]): record
                for record in repository.training_range(user_id, start, end)
            }

        records: list[NormalizedDaily] = []
        day = start
        while day <= end:
            records.append(
                NormalizedDaily(
                    user_id=user_id,
                    date=day,
                    sleep=(
                        SleepRecord.model_validate(sleeps[day])
                        if day in sleeps
                        else None
                    ),
                    activity=(
                        ActivityRecord.model_validate(activities[day])
                        if day in activities
                        else None
                    ),
                    training=(
                        TrainingRecord.model_validate(training[day])
                        if day in training
                        else None
                    ),
                )
            )
            day += timedelta(days=1)
        return records


def _next_auto_sync() -> str:
    now = datetime.now(ZoneInfo(settings.timezone))
    candidate = now.replace(
        hour=settings.sync_cron_hour,
        minute=settings.sync_cron_minute,
        second=0,
        microsecond=0,
    )
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate.isoformat()


def get_health_query() -> HealthQuery:
    """Compose the stored raw-health query with the SQL reader adapter."""
    from vitalis.adapters.zepp.streams import WELLNESS_STREAMS

    return HealthQuery(
        SqlHealthReader(database.SessionLocal),
        timezone_name=settings.timezone,
        next_auto_sync_factory=_next_auto_sync,
        wake_poll_seconds=settings.morning_wake_poll_interval_seconds,
        wake_window_end=settings.morning_wake_end,
        source_catalog={item.label: {"stream": item.health_stream,
            "normalization": "raw_only" if item.raw_only else "typed",
            "empty_response": "unknown_not_confirmed_absence"} for item in WELLNESS_STREAMS},
    )


def get_xunji_review():
    from vitalis.adapters.xunji import XunjiFiles, query_movements, query_training
    from vitalis.adapters.zepp.catalog import LAP_62_NAMESPACE
    from vitalis.application.xunji import TrainingReview

    def active_account(user_id):
        with session_scope() as db:
            repo = HealthRepository(db)
            account = repo.source_account(user_id, "zepp", active_only=True)
            return account.id if account and repo.source_mode(user_id) == "real" else None

    catalog = load_catalog()
    zepp = {code: (entry.labels["zh-CN"], entry.canonical_exercise_id)
            for (namespace, code), entry in catalog.entries.items()
            if namespace == LAP_62_NAMESPACE and entry.verification == "verified"}
    return TrainingReview(XunjiFiles(settings.xunji_file), active_account,
                          get_workout_statistics().list_workouts, query_training, settings.timezone,
                          movements=query_movements, zepp=zepp, revision=catalog.catalog_revision)


def get_workout_statistics():
    from vitalis.application.workout_statistics import WorkoutStatistics
    from vitalis.adapters.zepp.parsers.workout_extras import workout_detail_catalog
    return WorkoutStatistics(SqlHealthReader(database.SessionLocal), detail_catalog=workout_detail_catalog())


def get_health_analytics():
    from vitalis.application.health_analytics import HealthAnalytics
    return HealthAnalytics(SqlHealthReader(database.SessionLocal), timezone_name=settings.timezone,
        cursor_secret=settings.token_encryption_key or "vitalis-synthetic-body-cursor")


def get_vendor_query():
    from vitalis.application.vendor_query import VendorQuery
    return VendorQuery(SqlHealthReader(database.SessionLocal))


def get_zepp_schema():
    from dataclasses import asdict
    from vitalis.application.zepp_capabilities import schema
    from vitalis.adapters.zepp.sport_types import load_sport_catalog
    from vitalis.adapters.zepp.streams import WELLNESS_STREAMS
    from vitalis.adapters.zepp.parsers.workout_extras import SUMMARY_METRICS
    sports = load_sport_catalog()
    return schema(sports={"cloud": {code: asdict(mode) for code, mode in sports.cloud_modes.items()},
        "device": {code: asdict(mode) for code, mode in sports.device_modes.items()}, "revision": sports.catalog_revision},
        wellness={spec.label: {"stream": spec.health_stream, "event_type": spec.event_type,
            "sub_type": spec.sub_type, "normalization": "raw_only" if spec.raw_only else "typed"} for spec in WELLNESS_STREAMS},
        workout={**get_workout_statistics().catalog(), "summary_fields": {name: {"source_field": spec[0],
            "unit": spec[1], "scale": spec[4]} for name, spec in SUMMARY_METRICS.items()}})


def list_delivery_alerts(user_id: str, *, limit: int = 100, status: str | None = None) -> list[dict]:
    """Return sanitized internal alerts through the composition root."""
    with database.session_scope() as db:
        rows = HealthRepository(db).delivery_alerts(user_id, limit=limit, status=status)
        return [
            {
                "alert_id": row.id,
                "event_key": row.event_key,
                "category": row.category,
                "reason": row.reason,
                "status": row.status,
                "period": row.period,
                "target_date": row.target_date,
                "observed_at": row.observed_at,
                "acknowledged_at": row.acknowledged_at,
                "created_at": row.created_at,
                "updated_at": row.updated_at,
                "external_channel": "unconfigured",
            }
            for row in rows
        ]


def get_range_summary() -> RangeSummaryQuery:
    """Return the range-summary use case with the production SQL reader."""
    return RangeSummaryQuery(_SqlRangeSummaryReader())


def get_source_account_service() -> SourceAccountService:
    """Compose source-account management with the SQL UnitOfWork adapter."""
    return SourceAccountService(database.UnitOfWork)


def get_connection_service(*, provider=None) -> ConnectionService:
    """Compose the grouped credential/pairing workflow and vendor ports."""
    connector = provider or get_connector("zepp")

    def create_attempt(
        user_id: str,
        *,
        days: int,
        trigger: str,
        trigger_ref: str | None = None,
        repository=None,
    ):
        create = getattr(connector, "create_attempt", None)
        if create is None:
            return None
        return create(
            user_id,
            days=days,
            trigger=trigger,
            trigger_ref=trigger_ref,
            repository=repository,
        )

    return ConnectionService(
        database.UnitOfWork,
        connector,
        sync_creator=create_attempt,
        pairing_ttl_minutes=settings.pairing_ttl_minutes,
        pairing_processing_lease_seconds=settings.pairing_processing_lease_seconds,
        pairing_rate_limit_attempts=settings.pairing_rate_limit_attempts,
        pairing_rate_limit_window_seconds=settings.pairing_rate_limit_window_seconds,
        timezone_name=settings.timezone,
    )


def get_sync_job_service(*, adapter=None) -> SyncJobService:
    """Compose the current durable sync-job use case and source adapter."""
    from vitalis.adapters.zepp.sync_coordinator import ZeppSyncJobAdapter

    return SyncJobService(
        adapter or ZeppSyncJobAdapter(connector_factory=get_connector)
    )


def get_coach_operation_service():
    """Compose scoped conversation requests; policy is reloaded on acceptance."""
    from vitalis.application.coach_operations import CoachOperationService
    from vitalis.adapters.persistence.coach_requests import CoachRequestRepository

    return CoachOperationService(
        CoachRequestRepository(session_scope, get_sync_job_service()), today=local_today,
    )


def get_demo_sync() -> SyncService:
    """Compose the synchronous synthetic demo with current SQL persistence."""
    return SyncService(
        get_connector("zepp", mock=True),
        database.UnitOfWork,
    )


def get_connector(source: str, **kwargs) -> HealthConnector:
    if source != "zepp":
        raise KeyError(f"unknown source: {source}")
    from vitalis.adapters.zepp import ZeppConnector

    return ZeppConnector(**kwargs)


def get_zepp_login_adapter():
    """Compose the official-web login adapter outside the API route layer."""
    from vitalis.adapters.zepp.login import ZeppLoginAdapter

    return ZeppLoginAdapter()


def available_sources() -> list[str]:
    return ["zepp"]
