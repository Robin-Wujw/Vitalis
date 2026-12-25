"""存储层 ORM 模型。

表（对应架构文档）：
- users                用户
- devices              设备
- sleep_records        睡眠
- activity_records     活动
- training_records     训练

健康数据用 JSON 列存统一 Schema（Vitalis Schema）字段，保证跨厂商可扩展，
同时保留结构化列便于按日期/用户查询。
"""

from datetime import date, datetime

from sqlalchemy import Boolean, CheckConstraint, Date, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.ext.associationproxy import association_proxy
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import JSON

from .database import Base
from .snapshot_payload import SnapshotPayload


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "source_mode IS NULL OR source_mode IN ('real', 'mock', 'replay')",
            name="ck_users_source_mode",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    analysis_input_revision: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    source_mode: Mapped[str | None] = mapped_column(String(16), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    source_accounts: Mapped[list["SourceAccount"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

class SourceAccount(Base):
    """One vendor identity owned by one local user.

    ``fence_epoch`` changes whenever the account is revoked, reactivated, or its
    substantive credential is refreshed. Sync attempts snapshot it so an old
    worker cannot publish after an ownership or credential-generation change.
    """

    __tablename__ = "source_accounts"
    __table_args__ = (
        UniqueConstraint("user_id", "source", name="uq_source_accounts_user_source"),
        UniqueConstraint("source", "vendor_id", name="uq_source_accounts_vendor_identity"),
        CheckConstraint(
            "status IN ('active', 'revoked')",
            name="ck_source_accounts_status",
        ),
        CheckConstraint("fence_epoch >= 0", name="ck_source_accounts_fence_epoch"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    source: Mapped[str] = mapped_column(String(32), default="zepp", index=True)
    vendor_id: Mapped[str] = mapped_column(String(128), index=True)
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    fence_epoch: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    user: Mapped[User] = relationship(back_populates="source_accounts")
    credential: Mapped["AuthToken | None"] = relationship(
        back_populates="source_account",
        uselist=False,
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class AccessToken(Base):
    """Revocable API bearer credential; the raw token is never persisted."""

    __tablename__ = "access_tokens"

    token_digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    scopes: Mapped[list[str]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class SourceSnapshot(Base):
    """Sanitized latest vendor metadata, separate from the user's confirmed profile."""
    __tablename__ = "source_snapshots"
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    source: Mapped[str] = mapped_column(String(32), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    data: Mapped[dict] = mapped_column(JSON, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    source_record_id: Mapped[str | None] = mapped_column(String(64), nullable=True)


class Device(Base):
    __tablename__ = "devices"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    source: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(128), default="")
    device_id: Mapped[str] = mapped_column(String(128), default="")
    aliases: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    connected_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class SleepRecord(Base):
    __tablename__ = "sleep_records"
    __table_args__ = (
        UniqueConstraint("user_id", "date", name="uq_sleep_record_day"),
        {"info": {"timescale": True}},
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    data: Mapped[dict] = mapped_column(JSON, comment="Vitalis SleepRecord schema")


class ActivityRecord(Base):
    __tablename__ = "activity_records"
    __table_args__ = (
        UniqueConstraint("user_id", "date", name="uq_activity_record_day"),
        {"info": {"timescale": True}},
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    data: Mapped[dict] = mapped_column(JSON, comment="Vitalis ActivityRecord schema")


class TrainingRecord(Base):
    __tablename__ = "training_records"
    __table_args__ = (
        UniqueConstraint("user_id", "date", name="uq_training_record_day"),
        {"info": {"timescale": True}},
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    data: Mapped[dict] = mapped_column(JSON, comment="Vitalis TrainingRecord schema")


class MetricSample(Base):
    """Timestamped vendor-neutral measurements such as heart rate and SpO2."""

    __tablename__ = "metric_samples"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "source", "metric", "timestamp", "source_scope", "device_id",
            "source_record_id", "sample_ordinal", name="uq_metric_sample",
        ),
        Index(
            "ix_metric_samples_user_metric_timestamp",
            "user_id",
            "metric",
            "timestamp",
        ),
        {"info": {"timescale": True}},
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    source: Mapped[str] = mapped_column(String(32), default="zepp")
    metric: Mapped[str] = mapped_column(String(64), index=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime, index=True)
    value: Mapped[float] = mapped_column(Float)
    unit: Mapped[str] = mapped_column(String(24), default="")
    source_scope: Mapped[str] = mapped_column(String(24), default="unknown")
    device_id: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    source_record_id: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    sample_ordinal: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    source_field: Mapped[str | None] = mapped_column(String(128), nullable=True)
    qualification: Mapped[str | None] = mapped_column(String(48), nullable=True)
    revision_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    journal_record_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    contributing_device_id: Mapped[str | None] = mapped_column(String(128), nullable=True)


class DailySignalFeature(Base):
    """One local day of one dense sample stream, written with its samples.

    Daily analysis reads these rows instead of re-reading months of raw
    samples.  ``timezone`` records the local-day convention; a reader using a
    different zone must not reuse the row.
    """

    __tablename__ = "daily_signal_features"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "metric", "day", "timezone", "source", "source_scope",
            "device_id", "unit", name="uq_daily_signal_feature",
        ),
        Index("ix_daily_signal_features_user_metric_day", "user_id", "metric", "day"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    metric: Mapped[str] = mapped_column(String(64), nullable=False)
    day: Mapped[date] = mapped_column(Date, nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    source_scope: Mapped[str] = mapped_column(String(24), nullable=False)
    device_id: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    unit: Mapped[str] = mapped_column(String(24), default="", nullable=False)
    sample_count: Mapped[int] = mapped_column(Integer, nullable=False)
    rejected_count: Mapped[int] = mapped_column(Integer, nullable=False)
    observed_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    median: Mapped[float] = mapped_column(Float, nullable=False)
    minimum: Mapped[float] = mapped_column(Float, nullable=False)
    maximum: Mapped[float] = mapped_column(Float, nullable=False)
    last_value: Mapped[float] = mapped_column(Float, nullable=False)
    first_observed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_observed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class DailyMetric(Base):
    """Sparse daily values such as readiness, stress, PAI and VO2 max."""

    __tablename__ = "daily_metrics"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "source", "date", "metric", "source_scope", "device_id",
            name="uq_daily_metric",
        ),
        {"info": {"timescale": True}},
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    source: Mapped[str] = mapped_column(String(32), default="zepp")
    date: Mapped[date] = mapped_column(Date, index=True)
    metric: Mapped[str] = mapped_column(String(64), index=True)
    value: Mapped[float] = mapped_column(Float)
    unit: Mapped[str] = mapped_column(String(24), default="")
    source_scope: Mapped[str] = mapped_column(String(24), default="unknown")
    device_id: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    source_field: Mapped[str | None] = mapped_column(String(128), nullable=True)
    qualification: Mapped[str | None] = mapped_column(String(48), nullable=True)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revision_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    source_record_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    contributing_device_id: Mapped[str | None] = mapped_column(String(128), nullable=True)


class DenseDataFile(Base):
    """Indexed vendor file whose payload has not necessarily been decoded."""

    __tablename__ = "dense_data_files"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "source", "stream", "file_id", "start_identity", "device_id",
            name="uq_dense_data_file",
        ),
        {"info": {"timescale": True}},
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    source: Mapped[str] = mapped_column(String(32), default="zepp")
    stream: Mapped[str] = mapped_column(String(64), index=True)
    file_id: Mapped[str] = mapped_column(String(256))
    file_type: Mapped[str] = mapped_column(String(64), default="")
    date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    start_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    start_identity: Mapped[str] = mapped_column(String(96), default="missing", nullable=False)
    end_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    source_scope: Mapped[str] = mapped_column(String(24), default="unknown")
    device_id: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    parse_status: Mapped[str] = mapped_column(String(24), default="indexed", index=True)
    sample_count: Mapped[int] = mapped_column(Integer, default=0)


class Workout(Base):
    """One workout summary plus normalized detail metadata when available."""

    __tablename__ = "workouts"
    __table_args__ = (
        UniqueConstraint("user_id", "source", "workout_id", name="uq_workout"),
        {"info": {"timescale": True}},
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    source: Mapped[str] = mapped_column(String(32), default="zepp")
    workout_id: Mapped[str] = mapped_column(String(128), index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    vendor_source: Mapped[str | None] = mapped_column(String(128), nullable=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    detail: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    detail_synced: Mapped[bool] = mapped_column(Boolean, default=False)


class WorkoutMetricSample(Base):
    """Typed high-frequency observations from one workout detail payload."""

    __tablename__ = "workout_metric_samples"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "source", "workout_id", "metric", "timestamp",
            "source_scope", "device_id", "sample_ordinal", name="uq_workout_metric_sample",
        ),
        {"info": {"timescale": True}},
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    source: Mapped[str] = mapped_column(String(32), default="zepp")
    workout_id: Mapped[str] = mapped_column(String(128), index=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime, index=True)
    metric: Mapped[str] = mapped_column(String(48), index=True)
    value: Mapped[float] = mapped_column(Float)
    unit: Mapped[str] = mapped_column(String(24))
    source_scope: Mapped[str] = mapped_column(String(32), default="unknown")
    device_id: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    sample_ordinal: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class WorkerHeartbeat(Base):
    """Last observed worker activity, distinct from source-data freshness."""

    __tablename__ = "worker_heartbeats"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class DeliveryAlertEvent(Base):
    """Durable, user-scoped alert raised by an internal health evaluator.

    The event key is the business identity of one incident. It is unique only
    within a user so the same scheduled period or analysis job can exist for
    separate local users without leaking or coalescing their state.
    """

    __tablename__ = "delivery_alert_events"
    __table_args__ = (
        UniqueConstraint("user_id", "event_key", name="uq_delivery_alert_user_event"),
        CheckConstraint(
            "category IN ('delivery', 'worker', 'analysis', 'provider')",
            name="ck_delivery_alert_category",
        ),
        CheckConstraint(
            "status IN ('pending', 'suppressed', 'acknowledged')",
            name="ck_delivery_alert_status",
        ),
        Index("ix_delivery_alert_user_status", "user_id", "status"),
        Index(
            "ix_delivery_alert_user_target",
            "user_id", "target_date", "period",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    event_key: Mapped[str] = mapped_column(String(192))
    category: Mapped[str] = mapped_column(String(32), index=True)
    reason: Mapped[str] = mapped_column(String(64), index=True)
    period: Mapped[str | None] = mapped_column(String(16), nullable=True)
    target_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    suppressed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class SyncStreamState(Base):
    """Latest fetch/parse/write state for one user-owned source stream."""

    __tablename__ = "sync_stream_states"
    __table_args__ = (
        UniqueConstraint("user_id", "source", "stream", name="uq_sync_stream_state"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    source: Mapped[str] = mapped_column(String(32), default="zepp")
    stream: Mapped[str] = mapped_column(String(96), index=True)
    fetch_status: Mapped[str] = mapped_column(String(24), default="never")
    parse_status: Mapped[str] = mapped_column(String(24), default="never")
    write_status: Mapped[str] = mapped_column(String(24), default="never")
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    parsed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    written_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_sample_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    raw_records: Mapped[int] = mapped_column(Integer, default=0)
    records_written: Mapped[int] = mapped_column(Integer, default=0)
    error_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempt_id: Mapped[str | None] = mapped_column(
        ForeignKey("sync_attempts.id"), nullable=True, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class SyncAttempt(Base):
    """Durable owner record for one source synchronization attempt."""

    __tablename__ = "sync_attempts"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'running', 'retry_wait', 'succeeded', "
            "'partial', 'failed', 'needs_reauth', 'cancelled')",
            name="ck_sync_attempt_status",
        ),
        CheckConstraint("window_end > window_start", name="ck_sync_attempt_window"),
        CheckConstraint(
            "attempt_count >= 0 AND retry_count >= 0 AND chunk_count >= 0 "
            "AND completed_count >= 0 AND raw_records >= 0 AND records_written >= 0",
            name="ck_sync_attempt_counts",
        ),
        CheckConstraint(
            "(lease_token IS NULL AND lease_expires_at IS NULL) OR "
            "(lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)",
            name="ck_sync_attempt_lease",
        ),
        CheckConstraint(
            "status != 'retry_wait' OR next_retry_at IS NOT NULL",
            name="ck_sync_attempt_retry_time",
        ),
        Index("ix_sync_attempts_user_source_status", "user_id", "source", "status"),
        Index("ix_sync_attempts_source_account_status", "source_account_id", "status"),
        Index("ix_sync_attempts_lease", "status", "lease_expires_at"),
        Index(
            "uq_sync_attempt_running",
            "user_id",
            "source",
            unique=True,
            sqlite_where=text("status = 'running'"),
            postgresql_where=text("status = 'running'"),
        ),
        Index(
            "uq_sync_attempt_active_request",
            "user_id",
            "source",
            "request_key",
            unique=True,
            sqlite_where=text("status IN ('queued', 'running', 'retry_wait')"),
            postgresql_where=text("status IN ('queued', 'running', 'retry_wait')"),
        ),
        Index(
            "uq_api_sync_idempotency",
            "user_id", "source", "trigger_ref",
            unique=True,
            sqlite_where=text("trigger = 'manual' AND trigger_ref LIKE 'api:%'"),
            postgresql_where=text("trigger = 'manual' AND trigger_ref LIKE 'api:%'"),
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    source: Mapped[str] = mapped_column(String(32), default="zepp", index=True)
    source_account_id: Mapped[str | None] = mapped_column(
        ForeignKey("source_accounts.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    source_account_epoch: Mapped[int | None] = mapped_column(Integer, nullable=True)
    trigger: Mapped[str] = mapped_column(String(24), default="manual")
    trigger_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    plan_version: Mapped[str] = mapped_column(String(32), default="zepp-sync-v1")
    request_key: Mapped[str] = mapped_column(String(64), index=True)
    window_start: Mapped[datetime] = mapped_column(DateTime, index=True)
    window_end: Mapped[datetime] = mapped_column(DateTime, index=True)
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    options: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(24), default="queued", index=True)
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_epoch: Mapped[int] = mapped_column(Integer, default=0)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    completed_count: Mapped[int] = mapped_column(Integer, default=0)
    raw_records: Mapped[int] = mapped_column(Integer, default=0)
    records_written: Mapped[int] = mapped_column(Integer, default=0)
    error_kind: Mapped[str | None] = mapped_column(String(48), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    source_account: Mapped["SourceAccount | None"] = relationship()


class SyncChunk(Base):
    """Durable manifest item and independently leased source work unit."""

    __tablename__ = "sync_chunks"
    __table_args__ = (
        UniqueConstraint("attempt_id", "stable_key", name="uq_sync_chunk_stable_key"),
        CheckConstraint(
            "status IN ('queued', 'running', 'retry_wait', 'succeeded', "
            "'unavailable', 'failed', 'cancelled')",
            name="ck_sync_chunk_status",
        ),
        CheckConstraint(
            "(window_start IS NULL AND window_end IS NULL) OR "
            "(window_start IS NOT NULL AND window_end IS NOT NULL AND window_end > window_start)",
            name="ck_sync_chunk_window",
        ),
        CheckConstraint(
            "ordinal >= 0 AND attempt_count >= 0 AND raw_records >= 0 "
            "AND records_written >= 0",
            name="ck_sync_chunk_counts",
        ),
        CheckConstraint(
            "(lease_token IS NULL AND lease_expires_at IS NULL) OR "
            "(lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)",
            name="ck_sync_chunk_lease",
        ),
        CheckConstraint(
            "status != 'retry_wait' OR next_retry_at IS NOT NULL",
            name="ck_sync_chunk_retry_time",
        ),
        Index("ix_sync_chunks_attempt_status", "attempt_id", "status"),
        Index("ix_sync_chunks_lease", "status", "lease_expires_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    attempt_id: Mapped[str] = mapped_column(
        ForeignKey("sync_attempts.id", ondelete="CASCADE"), index=True
    )
    stable_key: Mapped[str] = mapped_column(String(256))
    stream: Mapped[str] = mapped_column(String(96), index=True)
    health_stream: Mapped[str | None] = mapped_column(String(128), nullable=True)
    partition: Mapped[str] = mapped_column(String(128), default="")
    ordinal: Mapped[int] = mapped_column(Integer, default=0)
    window_start: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    window_end: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cursor: Mapped[object | None] = mapped_column(JSON, nullable=True)
    allow_unavailable: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(24), default="queued", index=True)
    fetch_status: Mapped[str] = mapped_column(String(24), default="never")
    parse_status: Mapped[str] = mapped_column(String(24), default="never")
    write_status: Mapped[str] = mapped_column(String(24), default="never")
    stages: Mapped[dict] = mapped_column(JSON, default=dict)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    lease_token: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_epoch: Mapped[int] = mapped_column(Integer, default=0)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    raw_records: Mapped[int] = mapped_column(Integer, default=0)
    records_written: Mapped[int] = mapped_column(Integer, default=0)
    error_kind: Mapped[str | None] = mapped_column(String(48), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)


class StrengthExercise(Base):
    """One explicit strength exercise attached to a user-owned workout."""

    __tablename__ = "strength_exercises"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "workout_source", "workout_id", "order",
            name="uq_strength_exercise_order",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    workout_source: Mapped[str] = mapped_column(String(32), index=True)
    workout_id: Mapped[str] = mapped_column(String(128), index=True)
    order: Mapped[int] = mapped_column(Integer)
    exercise_name: Mapped[str] = mapped_column(String(100))
    exercise_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    session_focus: Mapped[str | None] = mapped_column(String(24), nullable=True)
    movement_pattern: Mapped[str] = mapped_column(String(32), index=True)
    movement_pattern_label: Mapped[str] = mapped_column(String(40))
    muscle_groups: Mapped[list] = mapped_column(JSON, default=list)
    muscle_group_labels: Mapped[list] = mapped_column(JSON, default=list)
    sets: Mapped[int | None] = mapped_column(Integer, nullable=True)
    repetitions: Mapped[int | None] = mapped_column(Integer, nullable=True)
    weight_kg: Mapped[float | None] = mapped_column(Float, nullable=True)
    weight_unit: Mapped[str | None] = mapped_column(String(32), nullable=True)
    weight_basis: Mapped[str | None] = mapped_column(String(16), nullable=True)
    rpe: Mapped[float | None] = mapped_column(Float, nullable=True)
    rir: Mapped[float | None] = mapped_column(Float, nullable=True)
    rest_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source: Mapped[str] = mapped_column(String(24))
    confidence: Mapped[str] = mapped_column(String(16))
    confidence_label: Mapped[str] = mapped_column(String(16))
    canonical_qualified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    volume_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    volume_unit: Mapped[str | None] = mapped_column(String(24), nullable=True)
    volume_basis: Mapped[str | None] = mapped_column(String(16), nullable=True)
    estimated_1rm_kg: Mapped[float | None] = mapped_column(Float, nullable=True)
    estimated_1rm_method: Mapped[str | None] = mapped_column(String(32), nullable=True)
    estimated_1rm_evidence: Mapped[list] = mapped_column(JSON, default=list)
    personal_record: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    personal_record_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class StrengthCorrectionRevision(Base):
    """Immutable revision of a user-confirmed workout exercise list."""

    __tablename__ = "strength_correction_revisions"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "workout_source", "workout_id", "revision",
            name="uq_strength_correction_revision",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    workout_source: Mapped[str] = mapped_column(String(32))
    workout_id: Mapped[str] = mapped_column(String(128))
    revision: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16))
    payload: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class TrainingPreference(Base):
    """Current health-first concurrent training constraints for one local user."""

    __tablename__ = "training_preferences"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    weekly_running_target: Mapped[int] = mapped_column(Integer)
    weekly_strength_target: Mapped[int] = mapped_column(Integer)
    rotation_policy: Mapped[str] = mapped_column(String(24), default="BALANCE")
    treadmill_available: Mapped[bool] = mapped_column(Boolean, default=False)
    bad_weather_running_policy: Mapped[str] = mapped_column(String(24), default="DEFER")
    available_weekdays: Mapped[list] = mapped_column(JSON, default=list)
    max_session_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    running_experience: Mapped[str | None] = mapped_column(String(24), nullable=True)
    strength_experience: Mapped[str | None] = mapped_column(String(24), nullable=True)
    equipment: Mapped[list] = mapped_column(JSON, default=list)
    pain_or_injury_status: Mapped[str] = mapped_column(String(16))
    pain_or_injury_notes: Mapped[str | None] = mapped_column(String(500), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class UserProfile(Base):
    """Current user-confirmed profile values, versioned as one aggregate."""

    __tablename__ = "user_profiles"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    schema_version: Mapped[str] = mapped_column(String(16), default="1.0")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class UserProfileRevision(Base):
    """Immutable change record for one user profile revision."""

    __tablename__ = "user_profile_revisions"
    __table_args__ = (
        UniqueConstraint("user_id", "revision", name="uq_user_profile_revision"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    revision: Mapped[int] = mapped_column(Integer)
    changed_fields: Mapped[list] = mapped_column(JSON, default=list)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class HealthEventRecord(Base):
    """A deterministic, explainable event emitted by the intelligence engine."""

    __tablename__ = "health_events"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    event_type: Mapped[str] = mapped_column(String(64), index=True)
    metric: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    start_date: Mapped[date] = mapped_column(Date, index=True)
    end_date: Mapped[date] = mapped_column(Date, index=True)
    lifecycle: Mapped[str] = mapped_column(String(16), index=True)
    last_observed_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    last_evaluated_date: Mapped[date] = mapped_column(Date, index=True)
    resolved_at: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class HealthEventObservation(Base):
    """Immutable per-analysis observation of one event lifecycle."""

    __tablename__ = "health_event_observations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    analysis_run_id: Mapped[str] = mapped_column(String(64), index=True)
    event_id: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    detected: Mapped[bool] = mapped_column(Boolean)
    previous_lifecycle: Mapped[str | None] = mapped_column(String(16), nullable=True)
    lifecycle: Mapped[str] = mapped_column(String(16), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime)


class AnalysisJob(Base):
    """Durable request to execute the existing intelligence pipeline."""

    __tablename__ = "analysis_jobs"
    execution_context: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uq_analysis_job_request"),
        CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed')",
            name="ck_analysis_job_status",
        ),
        CheckConstraint("attempt_count >= 0 AND lease_epoch >= 0", name="ck_analysis_job_counts"),
        CheckConstraint(
            "delivery_period IS NULL OR delivery_period IN ('morning', 'evening', 'weekly', 'monthly')",
            name="ck_analysis_job_delivery_period",
        ),
        CheckConstraint(
            "(status = 'running' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL) OR "
            "(status != 'running' AND lease_token IS NULL AND lease_expires_at IS NULL)",
            name="ck_analysis_job_lease",
        ),
        Index("ix_analysis_jobs_status_created", "status", "created_at"),
        Index("ix_analysis_jobs_status_lease", "status", "lease_expires_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    target_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(16), default="queued")
    idempotency_key: Mapped[str] = mapped_column(String(128))
    request_hash: Mapped[str] = mapped_column(String(64))
    priority: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    delivery_period: Mapped[str | None] = mapped_column(String(16), nullable=True)
    run_id: Mapped[str | None] = mapped_column(
        ForeignKey("analysis_runs.id"), nullable=True, index=True
    )
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_epoch: Mapped[int] = mapped_column(Integer, default=0)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Input-scope metadata makes each invalidation auditable without making the
    # immutable report snapshot mutable or relying on the user's global revision.
    event_type: Mapped[str | None] = mapped_column(String(48), nullable=True, index=True)
    source: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    affected_dates: Mapped[list | None] = mapped_column(JSON, nullable=True)
    affected_streams: Mapped[list | None] = mapped_column(JSON, nullable=True)
    affected_start: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    affected_end: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    # Revision at the moment this scoped invalidation was recorded.  It is a
    # fencing cursor, not a global freshness predicate.
    input_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    stale_since: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class NotificationDelivery(Base):
    """Durable delivery intent for one saved analysis run and report period."""

    __tablename__ = "notification_deliveries"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "target_date", "period", name="uq_notification_delivery"
        ),
        CheckConstraint(
            "status IN ('pending', 'running', 'accepted', 'delivered', 'failed', 'uncertain', 'deferred')",
            name="ck_notification_delivery_status",
        ),
        CheckConstraint(
            "period IN ('morning', 'evening', 'weekly', 'monthly')",
            name="ck_notification_delivery_period",
        ),
        CheckConstraint(
            "attempt_count >= 0 AND send_attempt_count >= 0 AND poll_attempt_count >= 0",
            name="ck_notification_delivery_attempts",
        ),
        CheckConstraint(
            "(status = 'running' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL) OR "
            "(status != 'running' AND lease_token IS NULL AND lease_expires_at IS NULL)",
            name="ck_notification_delivery_lease",
        ),
        Index("ix_notification_delivery_due", "status", "next_attempt_at"),
        Index("ix_notification_delivery_poll", "status", "next_poll_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    analysis_run_id: Mapped[str] = mapped_column(ForeignKey("analysis_runs.id"), index=True)
    period: Mapped[str] = mapped_column(String(16))
    target_date: Mapped[date] = mapped_column(Date, index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    send_attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    poll_attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    send_attempt_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    poll_attempt_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    provider_id: Mapped[str | None] = mapped_column(String(256), nullable=True, index=True)
    provider_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    template: Mapped[str | None] = mapped_column(String(16), nullable=True)
    renderer_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    content_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_kind: Mapped[str | None] = mapped_column(String(8), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    next_poll_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    last_error: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AnalysisRun(Base):
    """One auditable execution of the deterministic intelligence pipeline."""

    __tablename__ = "analysis_runs"
    execution_context: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    target_date: Mapped[date] = mapped_column(Date, index=True)
    status: Mapped[str] = mapped_column(String(16), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    intelligence_version: Mapped[str] = mapped_column(String(32))
    decision_policy_version: Mapped[str] = mapped_column(String(32))
    evidence_version: Mapped[str] = mapped_column(String(32))
    error: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    profile_revision_used: Mapped[int | None] = mapped_column(Integer, nullable=True, default=0)
    input_revision_used: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    config_digest: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    input_manifest: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    input_manifest_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    compute_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    peak_rss_mb: Mapped[float | None] = mapped_column(Float, nullable=True)
    budget_exceeded: Mapped[str | None] = mapped_column(String(128), nullable=True)


class ShadowResult(Base):
    """One off-peak shadow computation for a user and day; never rendered."""

    __tablename__ = "shadow_results"
    __table_args__ = (
        UniqueConstraint("user_id", "day", "kind", name="uq_shadow_result"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    day: Mapped[date] = mapped_column(Date, nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    version: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    computed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class FeedbackLink(Base):
    """One-time signed link from a pushed report to its feedback page.

    Only the token digest is stored; the token itself lives in the link.
    """

    __tablename__ = "feedback_links"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    token_digest: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    target_date: Mapped[date] = mapped_column(Date, nullable=False)
    period: Mapped[str] = mapped_column(String(16), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class ReplayApplication(Base):
    """A replayed projection written over a user's facts, with the rows it replaced."""

    __tablename__ = "replay_applications"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_user_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    replay_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    # gzip+base64 JSON of the replaced rows; health data, never logged.
    previous_rows: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    undone_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AnalysisSnapshot(Base):
    """Immutable structured output produced by exactly one analysis run."""

    __tablename__ = "analysis_snapshots"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    analysis_run_id: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    profile_type: Mapped[str] = mapped_column(String(32), index=True)
    period_start: Mapped[date] = mapped_column(Date, index=True)
    period_end: Mapped[date] = mapped_column(Date, index=True)
    schema_version: Mapped[str] = mapped_column(String(16))
    intelligence_version: Mapped[str] = mapped_column(String(32))
    decision_policy_version: Mapped[str] = mapped_column(String(32))
    evidence_version: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict] = mapped_column(SnapshotPayload())
    generated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class RecommendationInstance(Base):
    """A daily decision identity explicitly linked to at most one completed workout."""

    __tablename__ = "recommendation_instances"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "linked_workout_source", "linked_workout_id",
            name="uq_recommendation_completed_workout",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    analysis_run_id: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    decision: Mapped[dict] = mapped_column(JSON)
    linked_workout_source: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    linked_workout_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    completion_status: Mapped[str] = mapped_column(String(16), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class SubjectiveFeedback(Base):
    """User-entered perception data kept separate from wearable facts."""

    __tablename__ = "subjective_feedback"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    workout_source: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    workout_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    recommendation_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    feeling_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    soreness_parts: Mapped[list] = mapped_column(JSON, default=list)
    behavior_tags: Mapped[list] = mapped_column(JSON, default=list)
    session_rpe: Mapped[float | None] = mapped_column(Float, nullable=True)
    physical_fatigue: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mental_state: Mapped[int | None] = mapped_column(Integer, nullable=True)
    muscle_soreness: Mapped[int | None] = mapped_column(Integer, nullable=True)
    notes: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class FeedbackRequest(Base):
    """Committed feedback request identity; the feedback row is written in the same transaction."""

    __tablename__ = "feedback_requests"
    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uq_feedback_request_user_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    request_hash: Mapped[str] = mapped_column(String(64))
    feedback_id: Mapped[str | None] = mapped_column(
        ForeignKey("subjective_feedback.id", ondelete="CASCADE"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AuthToken(Base):
    """Encrypted vendor credential linked to exactly one SourceAccount."""

    __tablename__ = "auth_tokens"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    source_account_id: Mapped[str] = mapped_column(
        ForeignKey("source_accounts.id", ondelete="CASCADE"), unique=True, index=True
    )
    access_token: Mapped[str] = mapped_column(Text)
    refresh_token: Mapped[str] = mapped_column(Text, default="")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    scope: Mapped[str] = mapped_column(String(256), default="")
    region_host: Mapped[str] = mapped_column(String(256), default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    source_account: Mapped[SourceAccount] = relationship(back_populates="credential")

    # These are read-only convenience accessors, not persisted identity columns.
    user_id = association_proxy("source_account", "user_id")
    source = association_proxy("source_account", "source")
    source_user_id = association_proxy("source_account", "vendor_id")


class OAuthState(Base):
    """扫码授权临时 state（防 CSRF + 回调时定位用户）。"""

    __tablename__ = "oauth_states"
    __table_args__ = (CheckConstraint("sync_days BETWEEN 1 AND 730", name="ck_oauth_sync_days"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True, comment="state 值")
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    source: Mapped[str] = mapped_column(String(32), default="zepp")
    sync_days: Mapped[int] = mapped_column(Integer, default=180, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class ZeppPairingSession(Base):
    """One-time pairings and scoped device sessions share expiry, revocation and login leases."""

    __tablename__ = "zepp_pairing_sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(24), default="waiting", index=True)
    message: Mapped[str] = mapped_column(String(512), default="")
    sync_days: Mapped[int] = mapped_column(Integer, default=180)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    processing_started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    processing_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    processing_epoch: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    rate_window_started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    rate_window_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sync_attempt_id: Mapped[str | None] = mapped_column(
        ForeignKey("sync_attempts.id"), nullable=True, index=True
    )


# Register the separately maintained conversation budget table in shared metadata.
from .coach_requests import CoachRequest  # noqa: E402,F401


class ZeppBrowserLink(Base):
    """Long-lived, revocable link to a user-controlled browser extension."""

    __tablename__ = "zepp_browser_links"

    token_digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(24), default="connected", index=True)
    message: Mapped[str] = mapped_column(String(512), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    sync_attempt_id: Mapped[str | None] = mapped_column(
        ForeignKey("sync_attempts.id"), nullable=True, index=True
    )
