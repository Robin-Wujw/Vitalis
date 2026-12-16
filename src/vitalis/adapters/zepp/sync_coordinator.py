"""Durable, resumable Zepp synchronization coordinator.

The coordinator deliberately keeps network work outside SQLAlchemy transactions.  A
chunk is the unit of retry, fencing, and commit; completed chunks are never rolled
back when a later page fails.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import logging
import random as random_module
from threading import Event, Thread
import time
from typing import Any, Callable, Iterator
from uuid import uuid4

from sqlalchemy import or_, select, update

from vitalis.adapters.zepp.client import (
    SPORTS, WORKOUT_AGGREGATE_PLAN_VERSION, ZeppAPIClient, ZeppAuthError,
)
from vitalis.adapters.zepp.dense_hr import DenseHeartRateDecodeError
from vitalis.adapters.zepp.fetcher import (
    CHUNK_DAYS,
    DAY_MILLISECONDS,
    HEART_RATE_PAGE_LIMIT,
    SPO2_MAX_LOCAL_DAYS,
    DataFetcher,
    FetchWindow,
    FetchedRecord,
    RawRecord,
    _heart_rate_cursor,
    _heart_rate_items,
    _payload_items,
    _sport_history_next_cursor,
    _sport_history_page,
)
from vitalis.adapters.zepp.parser import ZeppParser
from vitalis.adapters.zepp.streams import WELLNESS_STREAMS
from vitalis.adapters.zepp.sync_manager import StreamReport, SyncManager, SyncReport
from vitalis.domain import DenseDataFile, User
from vitalis.adapters.persistence import HealthRepository
from vitalis.adapters.persistence.repositories import (
    SourceIdentityConflict,
    SyncIdempotencyConflict,
)
from vitalis.adapters.persistence.source_journal import (
    stage_dense_archive, stage_sync_record, sync_journal_context,
)
from vitalis.time import local_day
from vitalis.adapters.persistence import database
from vitalis.adapters.persistence import models as orm
from vitalis.application.ports import SyncJobCommand, SyncJobCreated
from vitalis.application.sync_jobs import (
    SyncJobAuthRequired,
    SyncJobConflict,
    SyncJobInvalid,
)
from vitalis.application.sync_types import SyncLease


PLAN_VERSION = WORKOUT_AGGREGATE_PLAN_VERSION
MAX_CHUNK_ATTEMPTS = 5
CHUNK_LEASE_SECONDS = 120
ATTEMPT_LEASE_SECONDS = 300
MAX_DETAIL_CHUNKS = 4
DETAIL_REFRESH_DAYS = 28

log = logging.getLogger("vitalis.sync")


class SyncCancelled(ZeppAuthError):
    def __init__(self, message: str = "同步已取消"):
        super().__init__(message, kind="cancelled")


class SyncDeadlineExceeded(ZeppAuthError):
    def __init__(self, message: str = "同步达到时间预算"):
        super().__init__(message, kind="timeout")


class StaleSyncLease(RuntimeError):
    """A worker lost its fencing lease before the finalize transaction."""


@dataclass(frozen=True)
class SyncControl:
    """Clock- and cancellation-aware request budget.

    ``deadline_at`` is the durable wall-clock deadline.  ``monotonic_clock`` is
    used for a local request slice so a wall-clock adjustment cannot extend a
    request indefinitely.
    """

    deadline_at: datetime | None = None
    cancel_check: Callable[[], bool] | None = None
    wall_clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    monotonic_clock: Callable[[], float] = time.monotonic
    slice_seconds: float = 30.0

    @staticmethod
    def budget_for_days(days: int) -> int:
        """Return a non-decreasing budget for a local-date window."""
        days = max(1, int(days))
        # Core sleep and daily-summary streams are split at local-day boundaries;
        # reserve enough wall time for the larger root manifest to drain fairly.
        return max(90, min(90 + days * 15, 20 * 60))

    def remaining_wall_seconds(self) -> float | None:
        if self.deadline_at is None:
            return None
        now = self.wall_clock()
        deadline = self.deadline_at
        if deadline.tzinfo is None:
            now = now.astimezone(timezone.utc).replace(tzinfo=None)
        return (deadline - now).total_seconds()

    def check(self) -> None:
        if self.cancel_check is not None and self.cancel_check():
            raise SyncCancelled()
        remaining = self.remaining_wall_seconds()
        if remaining is not None and remaining <= 0:
            raise SyncDeadlineExceeded()

    def monotonic_remaining(self, started_at: float) -> float:
        return max(0.0, self.slice_seconds - (self.monotonic_clock() - started_at))

    def request_timeout(self, maximum: float = 30.0, started_at: float | None = None) -> float:
        self.check()
        remaining = self.remaining_wall_seconds()
        timeout = min(float(maximum), float(self.slice_seconds))
        if started_at is not None:
            slice_remaining = self.monotonic_remaining(started_at)
            if slice_remaining <= 0:
                raise SyncDeadlineExceeded()
            timeout = min(timeout, slice_remaining)
        if remaining is not None:
            if remaining <= 0:
                raise SyncDeadlineExceeded()
            timeout = min(timeout, remaining)
        return timeout

    # Friendly alias used by callers/tests.
    remaining_seconds = remaining_wall_seconds


@dataclass
class _ChunkResult:
    record: FetchedRecord | None = None
    raw_records: int = 0
    next_cursor: Any | None = None
    archive: bytes | None = None
    decoded: Any | None = None
    error: Exception | None = None
    incomplete: bool = False
    incomplete_reason: str | None = None
    fetched_at: datetime | None = None


@dataclass(frozen=True)
class _ClaimedChunk:
    lease: SyncLease
    chunk: dict[str, Any]


def stable_chunk_key(
    stream: str,
    partition: str,
    start: datetime | None,
    end: datetime | None,
    cursor: Any | None,
) -> str:
    """Build the v1 stable key without depending on Python object repr."""
    def value(item: Any) -> str:
        if isinstance(item, datetime):
            normalized = item.replace(tzinfo=timezone.utc) if item.tzinfo is None else item
            return normalized.astimezone(timezone.utc).isoformat()
        if item is None:
            return ""
        return str(item)

    material = "|".join(("v1", stream, partition, value(start), value(end), value(cursor)))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class ZeppSyncCoordinator:
    """Plan and execute durable Zepp sync attempts."""

    def __init__(
        self,
        connector: Any | None = None,
        *,
        connector_factory: Callable[..., Any] | None = None,
        session_factory: Callable[[], Any] | None = None,
        clock: Callable[[], datetime] | None = None,
        wall_clock: Callable[[], datetime] | None = None,
        monotonic_clock: Callable[[], float] | None = None,
        random: Callable[[], float] | random_module.Random | None = None,
        random_fn: Callable[[], float] | None = None,
        lease_seconds: int = CHUNK_LEASE_SECONDS,
        attempt_lease_seconds: int = ATTEMPT_LEASE_SECONDS,
    ):
        self.connector = connector
        self.connector_factory = connector_factory
        self.session_factory = session_factory or database.SessionLocal
        selected_clock = wall_clock or clock
        if selected_clock is not None and not callable(selected_clock) and hasattr(selected_clock, "now"):
            selected_clock = selected_clock.now
        self.wall_clock = selected_clock or (lambda: datetime.now(timezone.utc))
        self.monotonic_clock = monotonic_clock or time.monotonic
        if random_fn is not None:
            self.random_fn = random_fn
        elif callable(random):
            self.random_fn = random
        elif random is not None and hasattr(random, "random"):
            self.random_fn = random.random
        else:
            self.random_fn = random_module.random
        self.lease_seconds = max(1, int(lease_seconds))
        self.attempt_lease_seconds = max(1, int(attempt_lease_seconds))

    @contextmanager
    def _session(self, *, execution_context: dict | None = None) -> Iterator[Any]:
        db = self.session_factory()
        previous_context = db.info.get("execution_context")
        had_context = "execution_context" in db.info
        if execution_context is not None:
            db.info["execution_context"] = dict(execution_context)
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            if had_context:
                db.info["execution_context"] = previous_context
            else:
                db.info.pop("execution_context", None)
            db.close()

    @staticmethod
    def _naive(value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value

    @staticmethod
    def _configured_timezone() -> str:
        from vitalis.config import settings

        return settings.timezone

    def _window(self, window: FetchWindow | tuple[datetime, datetime] | None, days: int | None) -> FetchWindow:
        if window is not None:
            if isinstance(window, FetchWindow):
                return window
            if isinstance(window, tuple) and len(window) == 2:
                return FetchWindow(start=window[0], end=window[1])
            raise ZeppAuthError("同步窗口格式无效", kind="invalid_request")
        if days is None:
            raise ZeppAuthError("同步窗口不能为空", kind="invalid_request")
        if not 1 <= int(days) <= 730:
            raise ZeppAuthError("同步天数必须在 1..730 之间", kind="invalid_request")
        from vitalis.time import local_today

        end_day = local_today()
        start_day = end_day - timedelta(days=int(days) - 1)
        return FetchWindow.local_dates(start_day, end_day)

    @staticmethod
    def _local_windows(
        window: FetchWindow, timezone_name: str | None = None,
        chunk_days: int = CHUNK_DAYS,
    ) -> list[FetchWindow]:
        return window.local_chunks(
            chunk_days, timezone_name or ZeppSyncCoordinator._configured_timezone()
        )

    @staticmethod
    def _spec(
        stream: str,
        partition: str,
        window: FetchWindow,
        *,
        cursor: Any = None,
        health_stream: str | None = None,
        ordinal: int = 0,
        allow_unavailable: bool = False,
        operation: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "stable_key": stable_chunk_key(stream, partition, window.start, window.end, cursor),
            "stream": stream,
            "health_stream": health_stream,
            "partition": partition,
            "ordinal": ordinal,
            "window_start": window.start,
            "window_end": window.end,
            "cursor": cursor,
            "allow_unavailable": allow_unavailable,
            "stages": {
                "operation": operation,
                "params": params,
                "fetch_status": "never",
                "parse_status": "never",
                "write_status": "never",
            },
        }

    @classmethod
    def _workout_specs(cls, window: FetchWindow, ordinal: int = 0) -> list[dict[str, Any]]:
        start_ts, end_ts = int(window.start.timestamp()), int(window.end.timestamp())
        return [
            cls._spec(
                "workouts", sport, window, cursor=end_ts,
                health_stream="workouts", ordinal=ordinal + index,
                allow_unavailable=True, operation="fetch_sport_history",
                params={
                    "sport": sport, "start_track_id": start_ts,
                    "stop_track_id": end_ts, "need_sub_data": 1,
                },
            )
            for index, sport in enumerate(SPORTS)
        ]

    @classmethod
    def _detail_spec(cls, window: FetchWindow, workout: Any, ordinal: int) -> dict[str, Any]:
        return cls._spec(
            "workout_detail", f"zepp:{workout.workout_id}", window,
            health_stream="workout_detail", ordinal=ordinal,
            operation="fetch_workout_detail",
            params={"workout_id": workout.workout_id, "source": workout.vendor_source},
        )

    @classmethod
    def _sleep_spec(
        cls, daily_window: FetchWindow, timezone_name: str, ordinal: int,
    ) -> dict[str, Any]:
        return cls._spec(
            "sleep", "sleep", daily_window, health_stream="sleep", ordinal=ordinal,
            allow_unavailable=True, operation="fetch_band_data",
            params={
                "from_date": daily_window.start_day(timezone_name),
                "to_date": daily_window.end_day(timezone_name),
                "query_type": "detail",
            },
        )

    def _manifest(
        self,
        window: FetchWindow,
        options: dict[str, Any],
        timezone_name: str | None = None,
    ) -> list[dict[str, Any]]:
        if options.get("raw_request") is not None:
            from vitalis.application.vendor_request import validate_raw_request
            request = validate_raw_request(options["raw_request"])
            return [self._spec("raw_request", "explicit", window,
                health_stream="raw_request", operation="fetch_raw", params=request)]
        if options.get("workout_only") is True:
            return self._workout_specs(window)
        timezone_name = timezone_name or self._configured_timezone()
        if options.get("sleep_only") is True:
            # A morning wake probe asks only for the band summary that carries
            # last night's sleep; everything else waits for the morning sync.
            return [
                self._sleep_spec(daily_window, timezone_name, ordinal)
                for ordinal, daily_window in enumerate(
                    self._local_windows(window, timezone_name, 1)
                )
            ]
        chunks = self._local_windows(window, timezone_name)
        manifest: list[dict[str, Any]] = []
        ordinal = 0

        for item in chunks:
            start_ts, end_ts = int(item.start.timestamp()), int(item.end.timestamp())
            start_ms, end_ms = int(item.start.timestamp() * 1000), int(item.end.timestamp() * 1000)
            manifest.append(self._spec(
                "heart_rate", "minute", item, cursor=start_ts,
                health_stream="heart_rate/minute_endpoint", ordinal=ordinal,
                allow_unavailable=False, operation="fetch_heart_rate",
                params={"cursor": start_ts, "end": end_ts, "limit": HEART_RATE_PAGE_LIMIT, "hr_type": 2},
            )); ordinal += 1
            for daily_window in self._local_windows(item, timezone_name, 1):
                manifest.append(self._sleep_spec(daily_window, timezone_name, ordinal)); ordinal += 1
            manifest.append(self._spec(
                "hrv", "hrv", item, health_stream="hrv", ordinal=ordinal,
                allow_unavailable=True, operation="fetch_hrv",
                params={"start_date": item.start_day(timezone_name), "end_date": item.end_day(timezone_name)},
            )); ordinal += 1
            for partition, event_type, health_stream in (
                ("dense_index", "second_heart_rate", "heart_rate/dense_file"),
                ("activity_origin_index", "active_origin_data", "activity/raw_file"),
            ):
                manifest.append(self._spec(
                    "dense_files", partition, item, health_stream=health_stream, ordinal=ordinal,
                    allow_unavailable=True, operation="fetch_file_info_events",
                    params={"event_type": event_type, "sub_type": "real_data", "from_ms": start_ms, "to_ms": end_ms, "limit": 2000},
                )); ordinal += 1

            daily_specs = (
                ("DailyHealth/summary", "DailyHealth", "summary", "daily_summary"),
                ("Charge/real_data", "Charge", "real_data", "daily_summary/charge_real_data"),
                ("readiness/watch_score", "readiness", "watch_score", "daily_summary/readiness"),
            )
            for partition, event_type, sub_type, health in daily_specs:
                daily_windows = (
                    self._local_windows(item, timezone_name, 1)
                    if partition == "DailyHealth/summary" else [item]
                )
                for daily_window in daily_windows:
                    manifest.append(self._spec(
                        "daily_summary", partition, daily_window, health_stream=health, ordinal=ordinal,
                        allow_unavailable=partition != "DailyHealth/summary", operation="fetch_events",
                        params={"event_type": event_type, "sub_type": sub_type,
                                "from_ms": int(daily_window.start.timestamp() * 1000),
                                "to_ms": int(daily_window.end.timestamp() * 1000),
                                "limit": 2000, "reverse": True},
                    )); ordinal += 1

            for spec in WELLNESS_STREAMS:
                label, surface, event_type, sub_type, health = spec.label, spec.surface, spec.event_type, spec.sub_type, spec.health_stream
                wellness_windows = (
                    self._local_windows(item, timezone_name, SPO2_MAX_LOCAL_DAYS)
                    if label == "spo2" else [item]
                )
                for wellness_window in wellness_windows:
                    wellness_start_ms = int(wellness_window.start.timestamp() * 1000)
                    wellness_end_ms = int(wellness_window.end.timestamp() * 1000)
                    request_start_ms = (
                        wellness_start_ms - DAY_MILLISECONDS
                        if label == "all_day_stress" else wellness_start_ms
                    )
                    request_end_ms = (
                        wellness_end_ms + DAY_MILLISECONDS
                        if label == "all_day_stress" else wellness_end_ms
                    )
                    manifest.append(self._spec(
                        "wellness", label, wellness_window, health_stream=health,
                        ordinal=ordinal, allow_unavailable=True,
                        operation="fetch_wellness",
                        params={
                            "label": label,
                            "surface": surface,
                            "event_type": event_type,
                            "sub_type": sub_type,
                            "limit": spec.limit,
                            "from_ms": request_start_ms,
                            "to_ms": request_end_ms,
                        },
                    )); ordinal += 1
            for subtype, health in (("odi", "wellness/spo2_odi"), ("osa_event", "wellness/spo2_osa")):
                for wellness_window in self._local_windows(
                    item, timezone_name, SPO2_MAX_LOCAL_DAYS
                ):
                    manifest.append(self._spec(
                        "wellness", f"spo2/{subtype}", wellness_window,
                        health_stream=health, ordinal=ordinal,
                        allow_unavailable=True,
                        operation="fetch_user_events_date_string",
                        params={
                            "event_type": "blood_oxygen",
                            "sub_type": subtype,
                            "from_date": wellness_window.start_day(timezone_name),
                            "to_date": wellness_window.end_day(timezone_name),
                            "time_zone": timezone_name,
                        },
                    )); ordinal += 1

        for statistic in ("SPORT_LOAD", "VO2_MAX"):
            manifest.append(self._spec(
                "daily_summary", f"watch/{statistic}", window,
                health_stream=f"daily_summary/{statistic.lower()}", ordinal=ordinal,
                allow_unavailable=True, operation="fetch_watch_statistics",
                params={"statistic": statistic, "start_day": window.start_day(timezone_name), "end_day": window.end_day(timezone_name), "limit": 900, "reverse": True},
            )); ordinal += 1

        manifest.extend(self._workout_specs(window, ordinal))
        ordinal += len(SPORTS)
        manifest.append(self._spec(
            "devices", "inventory", window, health_stream="devices", ordinal=ordinal,
            allow_unavailable=True, operation="fetch_devices", params={},
        ))
        manifest.append(self._spec(
            "profile", "profile", window, health_stream="profile", ordinal=ordinal + 1,
            allow_unavailable=True, operation="fetch_profile", params={},
        ))
        return manifest

    def create_attempt(
        self,
        user_id: str,
        window: FetchWindow | None = None,
        days: int | None = None,
        trigger: str = "manual",
        options: dict[str, Any] | None = None,
        *,
        timezone_name: str | None = None,
        trigger_ref: str | None = None,
        deadline_at: datetime | None = None,
        repository: HealthRepository | None = None,
    ) -> orm.SyncAttempt | None:
        options = dict(options or {})
        readiness_probe = trigger == "readiness_probe"
        if readiness_probe:
            # Restrict the internal probe before interpreting any caller options.
            if (set(options) - {"source_mode", "decode_dense_files", "execution_context"}
                    or options.get("decode_dense_files") is True):
                raise ZeppAuthError("晨间预取只允许读取当日 readiness", kind="invalid_request")
            options["execution_context"] = {"origin": trigger, "notification_policy": "suppress"}
        if trigger in {"morning", "morning_probe"}:
            # Source writes and the workout coverage ledger may be analysed
            # before the whole sync succeeds. They must never rearm a delivery.
            context = dict(options.get("execution_context") or {})
            options["completion_execution_context"] = context
            options["execution_context"] = {
                "origin": trigger, **context, "notification_policy": "suppress",
            }
        if options.get("raw_request") is not None:
            from vitalis.application.vendor_request import validate_raw_request
            options["raw_request"] = validate_raw_request(options["raw_request"])
            if trigger != "manual" or any(options.get(key) for key in ("streams", "workout_only", "detail_only", "sleep_only", "detail_backfill")):
                raise ZeppAuthError("raw requests require a standalone manual job", kind="invalid_request")
            options["decode_dense_files"] = False
        mode = self._source_mode()
        if options.get("source_mode", mode) != mode:
            raise ZeppAuthError("同步请求来源模式与连接器不一致", kind="invalid_request")
        options["source_mode"] = mode
        for name in ("workout_only", "detail_only", "sleep_only"):
            if not isinstance(options.get(name, False), bool):
                raise ZeppAuthError(f"{name} 必须是布尔值", kind="invalid_request")
        workout_only = options.get("workout_only") is True
        detail_only = options.get("detail_only") is True
        sleep_only = options.get("sleep_only") is True
        decode_dense = options.get("decode_dense_files")
        if decode_dense is not None and not isinstance(decode_dense, bool):
            raise ZeppAuthError("decode_dense_files 必须是布尔值或 null", kind="invalid_request")
        # Freeze auto mode before computing request identity. Explicit False is
        # metadata-only; specialized probes never acquire dense archive work.
        options["decode_dense_files"] = (
            not (sleep_only or readiness_probe or workout_only or detail_only)
            if decode_dense is None else decode_dense
        )
        if sleep_only != (trigger == "morning_probe"):
            raise ZeppAuthError("仅睡眠同步只用于晨报醒来探测", kind="invalid_request")
        if sleep_only and any(
            options.get(name) is True
            for name in ("workout_only", "detail_only", "detail_backfill", "decode_dense_files")
        ):
            raise ZeppAuthError("醒来探测只能同步睡眠", kind="invalid_request")
        if (workout_only or detail_only) and trigger != "manual":
            raise ZeppAuthError("仅运动/明细同步只能用于手动同步", kind="invalid_request")
        if workout_only and detail_only:
            raise ZeppAuthError("workout_only 与 detail_only 不能同时使用", kind="invalid_request")
        if (workout_only or detail_only) and options.get("decode_dense_files") is True:
            raise ZeppAuthError("仅运动/明细同步不能同时解码密集心率归档", kind="invalid_request")
        if detail_only and options.get("detail_backfill") is True:
            raise ZeppAuthError("detail_only 与 detail_backfill 不能同时使用", kind="invalid_request")
        detail_limit = MAX_DETAIL_CHUNKS
        if "detail_limit" in options:
            value = options["detail_limit"]
            if not detail_only or type(value) is not int or not 1 <= value <= MAX_DETAIL_CHUNKS:
                raise ZeppAuthError("detail_limit 仅支持手动明细同步的 1..4 整数", kind="invalid_request")
            detail_limit = value
        # An explicit maximum is semantically identical to the default; keep
        # it out of the request key so concurrent callers reuse one attempt.
        if detail_only and detail_limit == MAX_DETAIL_CHUNKS:
            options.pop("detail_limit", None)
        cutoff_value = options.get("detail_refresh_before")
        if cutoff_value is not None and not detail_only:
            raise ZeppAuthError("detail_refresh_before 只能用于明细同步", kind="invalid_request")
        refresh_before = None
        if cutoff_value is not None:
            if not isinstance(cutoff_value, str):
                raise ZeppAuthError("detail_refresh_before 必须是 UTC 时间", kind="invalid_request")
            try:
                refresh_before = datetime.fromisoformat(cutoff_value.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ZeppAuthError("detail_refresh_before 时间格式无效", kind="invalid_request") from exc
            if refresh_before.tzinfo is None:
                raise ZeppAuthError("detail_refresh_before 必须带时区", kind="invalid_request")
            refresh_before = refresh_before.astimezone(timezone.utc)
            if refresh_before > self.wall_clock():
                raise ZeppAuthError("detail_refresh_before 不能晚于当前时间", kind="invalid_request")
            options["detail_refresh_before"] = refresh_before.isoformat().replace("+00:00", "Z")
        window = self._window(window, days)
        timezone_name = timezone_name or self._configured_timezone()
        if readiness_probe:
            day = local_day(window.start, timezone_name)
            if window != FetchWindow.local_dates(day, day, timezone_name):
                raise ZeppAuthError("晨间预取仅支持单个完整本地日", kind="invalid_request")
            manifest = [item for item in self._manifest(window, options, timezone_name)
                        if item["health_stream"] == "daily_summary/readiness"]
        else:
            manifest = None if detail_only else self._manifest(window, options, timezone_name)
        if "streams" in options:
            selected = options["streams"]
            if (trigger != "manual" or workout_only or detail_only or sleep_only
                or options.get("detail_backfill") is True
                or not isinstance(selected, list) or not 1 <= len(selected) <= 32
                or any(not isinstance(item, str) or not 1 <= len(item) <= 64 for item in selected)):
                raise ZeppAuthError("streams 仅支持手动同步的 1..32 个数据流名称", kind="invalid_request")
            selected = sorted(set(selected))
            available = {item["health_stream"] for item in manifest}
            if set(selected) - available:
                raise ZeppAuthError("streams 包含未知数据流", kind="invalid_request")
            options["streams"] = selected
            manifest = [item for item in manifest if item["health_stream"] in selected]

        def enqueue(repo: HealthRepository) -> orm.SyncAttempt | None:
            local_manifest = manifest
            if detail_only:
                candidates = repo.pending_workout_details(
                    user_id, window.start, window.end, limit=detail_limit,
                    source="zepp", refresh_after=refresh_before,
                )
                local_manifest = [
                    self._detail_spec(window, workout, index)
                    for index, workout in enumerate(candidates)
                    if workout.workout_id and workout.vendor_source
                ]
                if not local_manifest:
                    return None
            return repo.create_or_reuse_sync_attempt(
                user_id,
                source="zepp",
                trigger=trigger,
                trigger_ref=trigger_ref,
                plan_version=PLAN_VERSION,
                window_start=window.start,
                window_end=window.end,
                timezone_name=timezone_name,
                options=options,
                deadline_at=deadline_at,
                manifest=local_manifest,
            )

        if repository is not None:
            return enqueue(repository)
        with self._session() as db:
            return enqueue(HealthRepository(db))

    def _cancel_requested(self, attempt_id: str) -> bool:
        with self._session() as db:
            row = HealthRepository(db).sync_attempt(attempt_id)
            return bool(row and row.cancel_requested_at is not None)

    def _control(self, attempt: dict[str, Any]) -> SyncControl:
        return SyncControl(
            deadline_at=attempt["deadline_at"],
            cancel_check=lambda: self._cancel_requested(attempt["id"]),
            wall_clock=self.wall_clock,
            monotonic_clock=self.monotonic_clock,
            slice_seconds=30.0,
        )

    def _source_mode(self) -> str:
        from vitalis.config import settings

        mode = getattr(self.connector, "source_mode", None)
        if mode is None:
            mode = "mock" if getattr(self.connector, "mock", settings.zepp_mock) else "real"
        if mode not in {"real", "mock"} or (
            settings.env not in {"dev", "test"} and mode != "real"
        ):
            raise ZeppAuthError("当前环境不允许该同步来源模式", kind="invalid_request")
        return mode

    def _connector_for(self, user_id: str) -> tuple[Any, bool]:
        if self.connector is not None:
            if hasattr(self.connector, "fetch_heart_rate"):
                return self.connector, False
            if hasattr(self.connector, "_client_for"):
                with self._session() as db:
                    return self.connector._client_for(
                        HealthRepository(db), User(id=user_id)
                    ), True
            return self.connector, False
        if self.connector_factory is not None:
            factory = self.connector_factory
            try:
                value = factory(user_id)
            except TypeError:
                value = factory()
            return value.connector if isinstance(value, DataFetcher) else value, True
        with self._session() as db:
            auth = HealthRepository(db).get_token(user_id, "zepp")
        if auth is None:
            raise ZeppAuthError("缺少 Zepp 凭据", kind="auth", needs_reauth=True)
        client = ZeppAPIClient(
            app_token=auth.access_token,
            user_id=auth.source_user_id or "me",
            region_host=auth.region_host or "api-mifitcn.zepp.com",
        )
        return client, True

    @staticmethod
    def _set_client_timeout(connector: Any, timeout: float) -> None:
        setter = getattr(connector, "set_timeout", None)
        if setter is not None:
            setter(timeout)

    @staticmethod
    def _set_client_request_budget(
        connector: Any,
        control: SyncControl,
        started_at: float,
    ) -> None:
        timeout = control.request_timeout(started_at=started_at)
        setter = getattr(connector, "set_request_budget", None)
        if setter is not None:
            setter(
                timeout=timeout,
                remaining_seconds=lambda: control.request_timeout(
                    started_at=started_at
                ),
                check=control.check,
            )
            return
        ZeppSyncCoordinator._set_client_timeout(connector, timeout)

    @staticmethod
    def _clear_client_request_budget(connector: Any) -> None:
        clear = getattr(connector, "clear_request_budget", None)
        if clear is not None:
            clear()

    def _fetch_chunk(
        self,
        chunk: dict[str, Any],
        control: SyncControl,
        connector: Any,
        timezone_name: str = "UTC",
    ) -> _ChunkResult:
        control.check()
        operation = chunk["stages"].get("operation")
        params = dict(chunk["stages"].get("params") or {})
        start = chunk["window_start"]
        end = chunk["window_end"]
        timezone_name = params.get("time_zone") or timezone_name or "UTC"

        def call(method: str, *args: Any, **kwargs: Any) -> Any:
            control.check()
            started_at = self.monotonic_clock()
            self._set_client_request_budget(connector, control, started_at)
            try:
                return getattr(connector, method)(*args, **kwargs)
            finally:
                self._clear_client_request_budget(connector)

        try:
            if operation in {"fetch_raw", "fetch_profile"}:
                payload = call("fetch_raw", params) if operation == "fetch_raw" else call("fetch_profile")
                stream = "raw_request" if operation == "fetch_raw" else "profile"
                key = f"raw_request:{chunk['id']}" if operation == "fetch_raw" else "profile"
                return _ChunkResult(FetchedRecord(RawRecord(stream, key, start, end, payload, "unverified")), 1)
            if operation == "fetch_devices":
                payload = call("fetch_devices")
                return _ChunkResult(FetchedRecord(RawRecord(
                    "devices", "device_inventory", start, end, payload
                )), 1)
            if operation == "fetch_heart_rate":
                cursor = int(chunk["cursor"] or params["cursor"])
                window_end = int(params["end"])
                payload = call(
                    "fetch_heart_rate", cursor, window_end,
                    HEART_RATE_PAGE_LIMIT, 2,
                )
                items = _heart_rate_items(payload)
                nxt = None
                incomplete = False
                incomplete_reason = None
                if len(items) >= HEART_RATE_PAGE_LIMIT:
                    candidate = _heart_rate_cursor(items)
                    if candidate is not None and cursor < candidate < window_end:
                        nxt = candidate
                    else:
                        incomplete = True
                        incomplete_reason = (
                            "heart_rate: full page made no in-window cursor progress"
                        )
                record = FetchedRecord(RawRecord(
                    "heart_rate", f"heart_rate:{int(start.timestamp())}:{int(end.timestamp())}",
                    start, end, payload,
                ), incomplete=incomplete, incomplete_reason=incomplete_reason)
                return _ChunkResult(
                    record, len(items), nxt, incomplete=incomplete,
                    incomplete_reason=incomplete_reason,
                )
            if operation == "fetch_band_data":
                payload = call("fetch_band_data", params["from_date"], params["to_date"], "detail", 8, 0)
                return _ChunkResult(FetchedRecord(RawRecord("sleep", f"band_data:detail:{params['from_date']}:{params['to_date']}", start, end, payload)), 1)
            if operation == "fetch_hrv":
                try:
                    payload = call(
                        "fetch_hrv",
                        params["start_date"],
                        params["end_date"],
                        timezone_name=timezone_name,
                    )
                except TypeError as exc:
                    if "timezone_name" not in str(exc) and "keyword" not in str(exc):
                        raise
                    payload = call(
                        "fetch_hrv", params["start_date"], params["end_date"]
                    )
                return _ChunkResult(FetchedRecord(RawRecord("hrv", f"events:hrv_sdnn:{params['start_date']}:{params['end_date']}", start, end, payload)), 1)
            if operation == "fetch_file_info_events":
                event_type = params["event_type"]
                payload = call("fetch_file_info_events", event_type, params["sub_type"], params["from_ms"], params["to_ms"], 2000)
                incomplete = len(_payload_items(payload)) >= 2000
                reason = "dense_files: response reached the 2000-item limit" if incomplete else None
                return _ChunkResult(FetchedRecord(RawRecord(
                    "dense_files", f"file_info:{event_type}:{start.date()}:{(end - timedelta(microseconds=1)).date()}",
                    start, end, payload, "indexed",
                ), incomplete=incomplete, incomplete_reason=reason), 1,
                    incomplete=incomplete, incomplete_reason=reason)
            if operation == "fetch_events":
                payload = call("fetch_events", params["event_type"], params["sub_type"], params["from_ms"], params["to_ms"], params.get("limit", 2000), params.get("reverse", True))
                key = f"events:{params['event_type']}:{params['sub_type']}:{params['from_ms']}:{params['to_ms']}"
                return _ChunkResult(FetchedRecord(RawRecord("daily_summary", key, start, end, payload)), 1)
            if operation == "fetch_watch_statistics":
                payload = call("fetch_watch_statistics", params["statistic"], params["start_day"], params["end_day"], params.get("limit", 900), params.get("reverse", True))
                key = f"WatchSportStatistics:{params['statistic']}:{params['start_day']}:{params['end_day']}"
                return _ChunkResult(FetchedRecord(RawRecord("daily_summary", key, start, end, payload)), 1)
            if operation == "fetch_wellness":
                limit = params.get("limit", 1000)
                if params["surface"] == "weight":
                    payload = call("fetch_weight_records", int(start.timestamp()), int(end.timestamp()), limit)
                elif params["surface"] == "user":
                    payload = call("fetch_user_events", params["event_type"], params["sub_type"], params["from_ms"], params["to_ms"], 1000, True)
                else:
                    payload = call("fetch_events", params["event_type"], params["sub_type"] or "real_data", params["from_ms"], params["to_ms"], 1000, True)
                item_count = len(_payload_items(payload))
                incomplete = item_count >= limit
                incomplete_reason = (
                    f"{params['label']}: response reached the {limit}-item limit"
                    if incomplete else None
                )
                key = f"wellness:{params['label']}:{params['surface']}:{start.date()}:{(end - timedelta(microseconds=1)).date()}"
                record = FetchedRecord(
                    RawRecord("wellness", key, start, end, payload, "unverified"),
                    incomplete=incomplete,
                    incomplete_reason=incomplete_reason,
                )
                return _ChunkResult(
                    record, 1, incomplete=incomplete,
                    incomplete_reason=incomplete_reason,
                )
            if operation == "fetch_user_events_date_string":
                if not isinstance(params.get("from_date"), str) or not isinstance(params.get("to_date"), str):
                    raise ZeppAuthError("同步任务格式不受支持，请创建新的同步任务", kind="invalid_request")
                request_timezone = timezone_name
                from_date = params["from_date"]
                to_date = params["to_date"]
                payload = call(
                    "fetch_user_events_date_string",
                    params["event_type"], params["sub_type"],
                    from_date, to_date, time_zone=request_timezone,
                )
                item_count = len(_payload_items(payload))
                incomplete = item_count >= 1000
                incomplete_reason = (
                    f"spo2/{params['sub_type']}: response reached the 1000-item limit"
                    if incomplete else None
                )
                key = f"wellness:spo2:user_day:{start.date()}:{(end - timedelta(microseconds=1)).date()}:{params['sub_type']}"
                record = FetchedRecord(
                    RawRecord("wellness", key, start, end, payload, "unverified"),
                    incomplete=incomplete,
                    incomplete_reason=incomplete_reason,
                )
                return _ChunkResult(
                    record, 1, incomplete=incomplete,
                    incomplete_reason=incomplete_reason,
                )
            if operation == "fetch_sport_history":
                cursor = int(chunk["cursor"] or params["stop_track_id"])
                payload = call("fetch_sport_history", params["sport"], params["start_track_id"], cursor, 1)
                items, cursor_value = _sport_history_page(payload)
                incomplete_reason = None
                if items is None:
                    incomplete_reason = (
                        "workouts: sport history response envelope is malformed"
                    )
                    next_cursor = None
                else:
                    next_cursor, incomplete_reason = _sport_history_next_cursor(
                        cursor_value,
                        start_track_id=int(params["start_track_id"]),
                        stop_track_id=cursor,
                        has_rows=bool(items),
                    )
                key = f"sport_history:{params['sport']}:{params['start_track_id']}:{cursor}"
                record = FetchedRecord(
                    RawRecord("workouts", key, start, end, payload),
                    incomplete=incomplete_reason is not None,
                    incomplete_reason=incomplete_reason,
                )
                return _ChunkResult(
                    record,
                    len(items or []),
                    next_cursor,
                    incomplete=incomplete_reason is not None,
                    incomplete_reason=incomplete_reason,
                )
            if operation == "fetch_workout_detail":
                payload = call("fetch_sport_detail", params["workout_id"], params["source"])
                key = f"workout_detail:{params['workout_id']}:{params['source']}"
                return _ChunkResult(FetchedRecord(RawRecord("workout_detail", key, start, end, payload)), 1)
            if operation == "fetch_dense_archive":
                archive = call("download_dense_file", params["file_type"], params["file_id"])
                return _ChunkResult(archive=archive, raw_records=1)
            raise ZeppAuthError(f"未知同步操作: {operation}", kind="invalid_request")
        except ZeppAuthError:
            raise
        except Exception as exc:
            raise ZeppAuthError(str(exc), kind="unknown") from exc

    @contextmanager
    def _lease_heartbeat(
        self,
        attempt_id: str,
        attempt_token: str,
        attempt_epoch: int,
        claim: _ClaimedChunk,
    ) -> Iterator[None]:
        """Renew both fencing leases while network/decode/write work is in flight."""
        stop = Event()
        lost = Event()
        interval = max(0.25, min(self.lease_seconds, self.attempt_lease_seconds) / 3)

        def renew() -> None:
            while not stop.wait(interval):
                try:
                    with self._session() as db:
                        repo = HealthRepository(db)
                        attempt_ok = repo.renew_sync_attempt_lease(
                            attempt_id, attempt_token, attempt_epoch,
                            now=self.wall_clock(), lease_seconds=self.attempt_lease_seconds,
                        )
                        chunk_ok = repo.renew_sync_chunk_lease(
                            claim.lease.entity_id, claim.lease.token, claim.lease.epoch,
                            now=self.wall_clock(), lease_seconds=self.lease_seconds,
                        )
                        if attempt_ok and chunk_ok:
                            continue
                        row = db.get(orm.SyncChunk, claim.lease.entity_id)
                        if row is not None and row.status != "running":
                            return
                        lost.set()
                        return
                except Exception:
                    # A concurrent write may briefly lock SQLite. Fencing at finalize
                    # remains authoritative if the next heartbeat cannot recover.
                    continue

        thread = Thread(target=renew, name=f"zepp-sync-lease-{claim.lease.entity_id}", daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=interval + 1)
        if lost.is_set():
            raise StaleSyncLease("sync lease ownership was lost during chunk execution")

    def _claim_attempt(self, attempt_id: str) -> tuple[dict[str, Any], str, int] | None:
        token = uuid4().hex
        now = self.wall_clock()
        with self._session() as db:
            repo = HealthRepository(db)
            if not repo.claim_sync_attempt(attempt_id, token, now=now, lease_seconds=self.attempt_lease_seconds):
                return None
            row = repo.sync_attempt(attempt_id)
            assert row is not None
            return ({"id": row.id, "user_id": row.user_id, "status": row.status,
                     "trigger": row.trigger, "created_at": row.created_at,
                     "window_start": row.window_start, "window_end": row.window_end,
                     "timezone": row.timezone or "UTC",
                     "deadline_at": row.deadline_at, "options": dict(row.options or {}),
                     "cancel_requested_at": row.cancel_requested_at}, token, row.lease_epoch)

    def _claim_chunk(
        self, attempt_id: str, attempt_token: str, attempt_epoch: int
    ) -> _ClaimedChunk | None:
        now = self.wall_clock()
        naive_now = self._naive(now)
        with self._session() as db:
            repo = HealthRepository(db)
            rows = db.execute(select(orm.SyncChunk).where(
                orm.SyncChunk.attempt_id == attempt_id,
                orm.SyncChunk.status.in_(("queued", "retry_wait", "running")),
                or_(orm.SyncChunk.next_retry_at.is_(None), orm.SyncChunk.next_retry_at <= naive_now),
                or_(orm.SyncChunk.lease_expires_at.is_(None), orm.SyncChunk.lease_expires_at <= naive_now),
            ).order_by(orm.SyncChunk.ordinal, orm.SyncChunk.id).limit(8)).scalars().all()
            for row in rows:
                token = uuid4().hex
                if not repo.claim_sync_chunk(
                    row.id, token, now=now, lease_seconds=self.lease_seconds,
                    attempt_lease_token=attempt_token, attempt_lease_epoch=attempt_epoch,
                ):
                    continue
                claimed = repo.sync_chunk(attempt_id, row.stable_key)
                assert claimed is not None
                return _ClaimedChunk(
                    SyncLease(claimed.id, token, claimed.lease_epoch, claimed.lease_expires_at),
                    {"id": claimed.id, "attempt_id": attempt_id, "stable_key": claimed.stable_key,
                     "stream": claimed.stream, "health_stream": claimed.health_stream,
                     "partition": claimed.partition, "ordinal": claimed.ordinal,
                     "window_start": claimed.window_start.replace(tzinfo=timezone.utc) if claimed.window_start else None,
                     "window_end": claimed.window_end.replace(tzinfo=timezone.utc) if claimed.window_end else None,
                     "cursor": claimed.cursor, "allow_unavailable": claimed.allow_unavailable,
                     "stages": dict(claimed.stages or {}), "attempt_count": claimed.attempt_count,
                     "raw_records": claimed.raw_records, "records_written": claimed.records_written},
                )
        return None

    def _backoff(self, attempt_count: int) -> datetime:
        base = min(1800.0, 30.0 * (2 ** max(0, attempt_count - 1)))
        delay = min(1800.0, base + max(0.0, min(1.0, float(self.random_fn()))) * base)
        return self.wall_clock() + timedelta(seconds=delay)

    @staticmethod
    def _failure_kind(exc: Exception) -> str:
        if isinstance(exc, DenseHeartRateDecodeError):
            return "unrecognized_payload"
        if isinstance(exc, ZeppAuthError):
            return exc.kind
        if exc.__class__.__name__ == "AuthRequired":
            return "auth"
        return "unknown"

    def _dynamic_specs(self, repo: HealthRepository, attempt: dict[str, Any], chunk: dict[str, Any], result: _ChunkResult) -> list[dict[str, Any]]:
        if attempt.get("options", {}).get("streams") is not None:
            return []
        if result.record is None or chunk["stream"] != "workouts" or result.next_cursor is not None:
            return []
        existing = repo.sync_chunks(attempt["id"])
        known = {row.partition for row in existing if row.stream == "workout_detail"}
        specs: list[dict[str, Any]] = []
        remaining = MAX_DETAIL_CHUNKS - len(known)
        if remaining <= 0:
            return specs

        detail_window = FetchWindow(chunk["window_start"], chunk["window_end"])
        trigger = attempt.get("trigger")
        options = attempt.get("options", {})
        explicit_window = options.get("detail_backfill") or options.get("workout_only")
        # Report syncs check their own local days. Leave older detail refresh
        # to the nightly run and ordinary manual sync, still capped per attempt.
        if trigger == "nightly" or (trigger == "manual" and not explicit_window):
            zone = attempt.get("timezone")
            end_day = date.fromisoformat(detail_window.end_day(zone))
            start_day = end_day - timedelta(days=DETAIL_REFRESH_DAYS - 1)
            detail_window = FetchWindow.local_dates(start_day, end_day, zone)
        refresh_after = (
            attempt.get("created_at")
            if trigger in {"manual", "nightly", "morning", "evening"} else None
        )

        known_workout_ids = {
            partition.split(":", 1)[1]
            for partition in known
            if partition.startswith("zepp:")
        }
        pending = repo.pending_workout_details(
            attempt["user_id"],
            detail_window.start,
            detail_window.end,
            limit=remaining,
            source="zepp",
            refresh_after=refresh_after,
            strength_only=False,
            exclude_workout_ids=known_workout_ids,
        )
        for workout in pending:
            if not workout.workout_id or not workout.vendor_source:
                continue
            part = f"zepp:{workout.workout_id}"
            if part in known:
                continue
            specs.append(self._detail_spec(
                detail_window, workout, 100000 + len(existing) + len(specs)
            ))
            known.add(part)
        return specs

    def _dense_archive_groups(
        self, attempt: dict[str, Any], result: _ChunkResult,
    ) -> dict[tuple[str, str], list[DenseDataFile]]:
        """Keep every row of a file when any indexed interval overlaps the request."""
        if result.record is None:
            return {}
        grouped: dict[tuple[str, str], list[DenseDataFile]] = {}
        index_stream = SyncManager._dense_index_stream(result.record)
        for item in ZeppParser().parse_dense_file_index(result.record.raw.payload, index_stream):
            if item.file_id:
                grouped.setdefault((item.file_type, item.file_id), []).append(item)
        start, end = self._naive(attempt["window_start"]), self._naive(attempt["window_end"])
        return {
            key: files for key, files in grouped.items()
            if any(
                (item.start_utc is None or self._naive(item.start_utc) < end)
                and (item.end_utc is None or self._naive(item.end_utc) >= start)
                for item in files
            )
        }

    @staticmethod
    def _dense_group_handled(indexed_files: list[DenseDataFile], existing: list[Any]) -> bool:
        return bool(indexed_files) and all(
            any(
                row.parse_status in {"decoded", "no_data"}
                and SyncManager._dense_index_covered(item, row)
                for row in existing
            )
            for item in indexed_files
        )

    def _archive_spec(self, repo: HealthRepository, attempt: dict[str, Any], chunk: dict[str, Any], result: _ChunkResult) -> list[dict[str, Any]]:
        if chunk["stream"] != "dense_files" or not result.record or not attempt["options"].get("decode_dense_files", False):
            return []
        index_stream = SyncManager._dense_index_stream(result.record)
        existing_chunks = repo.sync_chunks(attempt["id"])
        known = {
            ((row.stages or {}).get("params", {}).get("file_type"),
             (row.stages or {}).get("params", {}).get("file_id"))
            for row in existing_chunks if row.stream == "dense_archive"
        }
        specs = []
        # Queue the complete manifest; the existing dispatcher consumes one
        # independently fenced archive per turn. No downloads happen here.
        for (file_type, file_id), indexed_files in sorted(self._dense_archive_groups(attempt, result).items()):
            if not file_type or (file_type, file_id) in known:
                continue
            existing = repo.dense_data_file_group(
                attempt["user_id"], index_stream, file_id, source="zepp"
            )
            if self._dense_group_handled(indexed_files, existing):
                continue
            specs.append(self._spec(
                "dense_archive", f"{file_type}:{file_id}",
                FetchWindow(attempt["window_start"], attempt["window_end"]), cursor=file_id,
                health_stream="activity/raw_archive" if index_stream == "activity_origin" else "heart_rate/dense_archive",
                ordinal=200000 + len(known) + len(specs),
                operation="fetch_dense_archive", params={"file_type": file_type, "file_id": file_id, "index_stream": index_stream},
            ))
        return specs

    def _finish_chunk(
        self, repo: HealthRepository, claim: _ClaimedChunk, status: str, **values: Any,
    ) -> None:
        """Fence the last write, including time waiting for the database itself."""
        lease = claim.lease
        # A heartbeat may have renewed both leases while we fetched or parsed.
        # Read their persisted limits before finalize clears the child expiry.
        limits = repo.db.execute(select(
            orm.SyncAttempt.lease_expires_at, orm.SyncChunk.lease_expires_at,
        ).join(orm.SyncChunk, orm.SyncChunk.attempt_id == orm.SyncAttempt.id).where(
            orm.SyncChunk.id == lease.entity_id,
        )).one_or_none()
        if limits is None or None in limits or not repo.finalize_chunk(
            lease.entity_id, lease.token, lease.epoch, status, now=self.wall_clock(), **values,
        ):
            raise StaleSyncLease("chunk no longer owned at publication")
        if self._naive(self.wall_clock()) >= min(limits):
            raise StaleSyncLease("lease expired while publishing chunk")

    def _finalize_success(self, attempt: dict[str, Any], claim: _ClaimedChunk, result: _ChunkResult, connector: Any) -> bool:
        chunk = claim.chunk
        fetched_at = result.fetched_at or self.wall_clock()
        user = User(id=attempt["user_id"])
        report: StreamReport | None = None
        dense_written = 0
        if result.decoded is not None:
            decoded = result.decoded
            with self._session(execution_context=attempt.get("options", {}).get("execution_context") or {}) as db:
                repo = HealthRepository(db)
                journal = stage_dense_archive(repo, attempt["id"], chunk, result.archive, fetched_at=fetched_at)
                if journal is not None:
                    db.info["active_source_record_id"] = journal.id
                dense_written = repo.save_dense_data_files(decoded.files) + repo.save_metric_samples(decoded.samples)
                stages = {**chunk["stages"], "fetch_status": "success", "parse_status": "success", "write_status": "success"}
                now = self.wall_clock()
                repo.save_sync_stream_state(attempt["user_id"], chunk["health_stream"] or "heart_rate/dense_archive", fetch_status="success", parse_status="success", write_status="success", fetched_at=fetched_at, parsed_at=now, written_at=now, raw_records=result.raw_records, records_written=dense_written, attempt_id=attempt["id"])
                self._finish_chunk(repo, claim, "succeeded", stages=stages,
                                   raw_records=result.raw_records, records_written=dense_written)
            return True
        if result.record is not None and chunk["stream"] == "devices":
            devices = ZeppParser().parse_devices(result.record.raw.payload)
            with self._session(execution_context=attempt.get("options", {}).get("execution_context") or {}) as db:
                repo = HealthRepository(db)
                db.info["source_journal_context"] = sync_journal_context(repo, attempt["id"], fetched_at=fetched_at)
                journal = stage_sync_record(repo, user, result.record, None, fetched_at=fetched_at)
                if journal is not None:
                    db.info["active_source_record_id"] = journal.id
                from vitalis.adapters.persistence.source_snapshots import save_source_snapshot
                from vitalis.adapters.zepp.parsers.identity import devices as public_devices
                save_source_snapshot(repo, user.id, "devices", {"devices": public_devices(result.record.raw.payload)}, fetched_at=fetched_at)
                for device in devices:
                    device.user_id = attempt["user_id"]
                    repo.upsert_device(
                        device,
                        target_date=(
                            local_day(chunk["window_start"], attempt.get("timezone") or None)
                            if chunk.get("window_start") is not None else None
                        ),
                    )
                stages = {
                    **chunk["stages"], "fetch_status": "success",
                    "parse_status": "success", "write_status": "success",
                }
                now = self.wall_clock()
                repo.save_sync_stream_state(
                    attempt["user_id"], "devices", fetch_status="success",
                    parse_status="success", write_status="success", fetched_at=fetched_at,
                    parsed_at=now, written_at=now, raw_records=1,
                    records_written=len(devices), attempt_id=attempt["id"],
                )
                self._finish_chunk(repo, claim, "succeeded", stages=stages, raw_records=1,
                                   records_written=len(devices))
            return True
        if result.record is not None:
            manager = SyncManager(
                DataFetcher(connector, attempt.get("timezone") or "UTC"),
                dense_archive_budget=0,
            )
            with self._session(execution_context=attempt.get("options", {}).get("execution_context") or {}) as db:
                repo = HealthRepository(db)
                db.info["source_journal_context"] = sync_journal_context(repo, attempt["id"], fetched_at=fetched_at)
                report = manager._persist_record(result.record, repo, user, fetched_at=fetched_at)
                if (
                    chunk["stream"] == "workout_detail"
                    and attempt.get("options", {}).get("detail_only") is True
                    and report.status == "success"
                    and report.records_written == 0
                    and report.parse_status != "empty"
                ):
                    report.status = "failed"
                    report.error_kind = "unrecognized_payload"
                    report.message = "训练明细响应没有形成可保存的记录"
                incomplete = result.incomplete or result.record.incomplete
                incomplete_reason = (
                    result.incomplete_reason
                    or result.record.incomplete_reason
                    or "响应不完整，需要重试"
                )
                if chunk["stream"] == "dense_files" and report.status == "success":
                    groups = self._dense_archive_groups(attempt, result)
                    index_stream = SyncManager._dense_index_stream(result.record)
                    pending = [
                        key for key, files in groups.items()
                        if not self._dense_group_handled(files, repo.dense_data_file_group(
                            attempt["user_id"], index_stream, key[1], source="zepp"
                        ))
                    ]
                    if pending and (
                        not attempt["options"].get("decode_dense_files", False)
                        or any(not file_type for file_type, _file_id in pending)
                    ):
                        incomplete = True
                        incomplete_reason = "云端文件仅完成索引，仍有归档未解码"
                if incomplete and report.status == "success":
                    report.status = "unverified"
                    report.error_kind = "partial_coverage"
                    report.message = incomplete_reason
                optional_detail_limit = (
                    report.status == "failed"
                    and report.error_kind == "resource_limit"
                    and chunk["stream"] == "workout_detail"
                    and attempt.get("trigger") in {
                        "nightly", "morning", "evening", "weekly", "monthly",
                    }
                )
                if optional_detail_limit:
                    report.status = "unavailable"
                fetch_status = (
                    "failed" if report.status == "failed"
                    else "unavailable" if report.status == "unavailable"
                    else "partial" if incomplete else "success"
                )
                stage_status = {
                    **chunk["stages"],
                    "fetch_status": fetch_status,
                    "parse_status": report.parse_status or ("success" if report.status == "success" else "failed"),
                    "write_status": report.write_status or ("success" if report.status == "success" else "not_run"),
                    "capability": report.capability,
                    "incomplete": incomplete,
                    "incomplete_reason": incomplete_reason if incomplete else None,
                }
                if chunk["stream"] == "sleep":
                    # A device-only reading must break the chain of matching
                    # Zepp account summaries even if the values happen to agree.
                    main_sleep_by_day = {}
                    if report.status == "success" and not incomplete:
                        for day in report.sleep_dates:
                            sleep = repo.get_sleep(user.id, date.fromisoformat(day))
                            if sleep is not None and sleep.get("source_scope") == "user_fused":
                                main_sleep_by_day[day] = {
                                    key: sleep.get(key)
                                    for key in ("wake_time", "sleep_duration", "out_of_bed_at")
                                }
                    stage_status.update(
                        sleep_dates=report.sleep_dates,
                        heart_rate_seen_until=report.heart_rate_seen_until,
                        main_sleep_by_day=main_sleep_by_day,
                    )
                final_status = "succeeded"
                error_kind = report.error_kind
                error = report.message
                if report.status == "failed" or report.error_kind == "unrecognized_payload":
                    final_status = "failed"
                elif report.status == "unavailable":
                    final_status = "unavailable"
                if final_status == "unavailable" and not (
                    chunk["allow_unavailable"] or optional_detail_limit
                ):
                    final_status = "failed"
                repo.save_sync_stream_state(
                    attempt["user_id"], chunk["health_stream"] or chunk["stream"],
                    fetch_status=fetch_status,
                    parse_status=stage_status["parse_status"], write_status=stage_status["write_status"],
                    fetched_at=report.fetched_at or fetched_at, parsed_at=report.parsed_at, written_at=report.written_at,
                    raw_records=max(result.raw_records, report.raw_records), records_written=report.records_written,
                    error_kind=error_kind, message=error, attempt_id=attempt["id"],
                )
                if final_status == "succeeded" and result.next_cursor is not None:
                    params = dict(chunk["stages"].get("params") or {})
                    params["cursor"] = result.next_cursor
                    successor = self._spec(
                        chunk["stream"], chunk["partition"], FetchWindow(chunk["window_start"], chunk["window_end"]),
                        cursor=result.next_cursor, health_stream=chunk["health_stream"], ordinal=chunk["ordinal"] + 1,
                        allow_unavailable=chunk["allow_unavailable"], operation=chunk["stages"].get("operation", ""), params=params,
                    )
                    repo._ensure_sync_chunks(repo.sync_attempt(attempt["id"]), [successor])
                if final_status == "succeeded":
                    for spec in self._dynamic_specs(repo, attempt, chunk, result) + self._archive_spec(repo, attempt, chunk, result):
                        repo._ensure_sync_chunks(repo.sync_attempt(attempt["id"]), [spec])
                self._finish_chunk(
                    repo, claim, final_status, stages=stage_status,
                    raw_records=max(result.raw_records, report.raw_records),
                    records_written=report.records_written,
                    error_kind=error_kind, error=error,
                    optional_detail_limit=optional_detail_limit,
                )
                return True
        return False

    def _finalize_error(self, attempt: dict[str, Any], claim: _ClaimedChunk, exc: Exception) -> str:
        kind = self._failure_kind(exc)
        chunk = claim.chunk
        now = self.wall_clock()
        optional_detail_limit = (
            kind == "resource_limit" and chunk["stream"] == "workout_detail"
            and attempt.get("trigger") in {
                "nightly", "morning", "evening", "weekly", "monthly",
            }
        )
        if optional_detail_limit or (chunk["stream"] == "devices" and kind != "auth"):
            status, retry_at = "unavailable", None
        elif (kind in {"network", "service", "timeout"} and attempt.get("trigger") != "readiness_probe"
              and claim.chunk["attempt_count"] < MAX_CHUNK_ATTEMPTS):
            status = "retry_wait"
            retry_at = self._backoff(claim.chunk["attempt_count"])
        elif kind == "not_available" and chunk["allow_unavailable"]:
            status, retry_at = "unavailable", None
        else:
            status, retry_at = "failed", None
        decode_failed = isinstance(exc, DenseHeartRateDecodeError)
        stages = {
            **chunk["stages"],
            "fetch_status": "success" if decode_failed else "unavailable" if status == "unavailable" else "failed",
            "parse_status": "failed" if decode_failed else "not_run",
            "write_status": "not_run",
        }
        with self._session(execution_context=attempt.get("options", {}).get("execution_context") or {}) as db:
            repo = HealthRepository(db)
            finalized = repo.finalize_chunk(
                claim.lease.entity_id, claim.lease.token, claim.lease.epoch,
                status, now=now, next_retry_at=retry_at, stages=stages,
                error_kind=kind, error=str(exc),
                optional_detail_limit=optional_detail_limit,
            )
            if finalized:
                repo.save_sync_stream_state(
                    attempt["user_id"], chunk["health_stream"] or chunk["stream"],
                    fetch_status=stages["fetch_status"],
                    parse_status=stages["parse_status"], write_status="not_run", fetched_at=now,
                    parsed_at=now if decode_failed else None, written_at=None, raw_records=0, records_written=0,
                    error_kind=kind, message=str(exc), attempt_id=attempt["id"],
                )
        return "needs_reauth" if status == "failed" and kind == "auth" else status

    def _run_chunk(
        self,
        attempt: dict[str, Any],
        claim: _ClaimedChunk,
        control: SyncControl,
        connector: Any,
        attempt_token: str,
        attempt_epoch: int,
    ) -> str:
        try:
            with self._lease_heartbeat(
                attempt["id"], attempt_token, attempt_epoch, claim
            ):
                control.check()
                started = time.perf_counter()
                result = self._fetch_chunk(
                    claim.chunk, control, connector,
                    attempt.get("timezone") or "UTC",
                )
                result.fetched_at = self.wall_clock()
                fetched = time.perf_counter()
                control.check()
                if claim.chunk["stream"] == "dense_archive" and result.archive is not None:
                    # Fetching is outside a transaction; decoding is also completed before write commit.
                    params = claim.chunk["stages"].get("params") or {}
                    file_type = params.get("file_type", "")
                    index_stream = "activity_origin" if file_type == "ACTIVE_ORIGIN_DATA" else "second_heart_rate"
                    with self._session(execution_context=attempt.get("options", {}).get("execution_context") or {}) as db:
                        repo = HealthRepository(db)
                        indexed = repo.dense_data_file_group(attempt["user_id"], index_stream, params.get("file_id", ""), source="zepp")
                        device_aliases = (
                            SyncManager._dense_device_aliases(repo, attempt["user_id"])
                            if file_type == "ACTIVE_ORIGIN_DATA" else None
                        )
                    files = [DenseDataFile(
                        user_id=attempt["user_id"], source="zepp", stream=row.stream, file_id=row.file_id,
                        file_type=row.file_type, date=row.date, start_utc=row.start_utc.replace(tzinfo=timezone.utc) if row.start_utc else None,
                        end_utc=row.end_utc.replace(tzinfo=timezone.utc) if row.end_utc else None,
                        source_scope=row.source_scope, device_id=row.device_id, parse_status=row.parse_status, sample_count=row.sample_count,
                    ) for row in indexed if row.file_type == params.get("file_type")]
                    result.decoded = SyncManager._decode_dense_archive(
                        result.archive, files, file_type, attempt.get("timezone") or "UTC", device_aliases,
                    )
                    for sample in result.decoded.samples:
                        sample.user_id = attempt["user_id"]
                    for item in result.decoded.files:
                        item.user_id = attempt["user_id"]
                decoded = time.perf_counter()
                try:
                    if not self._finalize_success(attempt, claim, result, connector):
                        return "stale"
                finally:
                    done = time.perf_counter()
                    if done - started >= 1:
                        log.info(
                            "sync chunk stream=%s fetch_ms=%.0f decode_ms=%.0f publish_ms=%.0f",
                            claim.chunk["stream"], (fetched - started) * 1000,
                            (decoded - fetched) * 1000, (done - decoded) * 1000,
                        )
            return "succeeded"
        except Exception as exc:
            if isinstance(exc, StaleSyncLease):
                return "stale"
            if isinstance(exc, SyncCancelled):
                with self._session(execution_context=attempt.get("options", {}).get("execution_context") or {}) as db:
                    repo = HealthRepository(db)
                    repo.finalize_chunk(claim.lease.entity_id, claim.lease.token, claim.lease.epoch, "cancelled", now=self.wall_clock(), stages={**claim.chunk["stages"], "fetch_status": "cancelled", "parse_status": "not_run", "write_status": "not_run"}, error_kind="cancelled", error=str(exc))
                return "cancelled"
            return self._finalize_error(attempt, claim, exc)

    def _enqueue_scheduled_analysis_job(
        self, db, attempt: dict[str, Any], terminal_status: str
    ) -> None:
        """Write one scoped analysis request before terminal sync commit.

        Manual and connection flows use the same durable queue as scheduled
        reports.  The sync window and stream manifest are retained on the job so
        partial/cancelled attempts remain auditable without mutating snapshots.
        """
        if (attempt.get("options") or {}).get("raw_request") is not None:
            # Explicit raw reads retain payloads without changing normalized facts.
            return
        if terminal_status not in {
            "succeeded", "partial", "failed", "needs_reauth", "cancelled",
        }:
            return
        trigger = attempt.get("trigger")
        if trigger == "readiness_probe":
            # Changed readings already enqueue a suppressed source_sync job.
            # A probe can neither confirm sleep nor own the morning delivery.
            return
        options = attempt.get("options") or {}
        execution_context = options.get("execution_context") or {}
        if trigger == "morning":
            if terminal_status == "succeeded":
                execution_context = options.get("completion_execution_context", execution_context)
            else:
                execution_context = {**execution_context, "notification_policy": "suppress"}
            delivery_period = None if execution_context.get("notification_policy") == "suppress" else trigger
        elif trigger in {"nightly", "freshness", "morning_probe"}:
            delivery_period = None
        elif trigger in {"evening", "weekly", "monthly"}:
            delivery_period = trigger
        elif trigger in {"manual", "pairing_initial", "oauth_callback", "token_import"}:
            delivery_period = None
        else:
            return
        timezone_name = attempt.get("timezone") or None
        window_start = attempt["window_start"]
        window_end = attempt["window_end"]
        if window_start.tzinfo is None:
            window_start = window_start.replace(tzinfo=timezone.utc)
        if window_end.tzinfo is None:
            window_end = window_end.replace(tzinfo=timezone.utc)
        target_date = local_day(
            window_end - timedelta(microseconds=1), timezone_name
        )
        repository = HealthRepository(db)
        if trigger == "morning_probe":
            execution_context = options.get("completion_execution_context", execution_context)
            delivery = repository.notification_delivery_for_key(attempt["user_id"], target_date, "morning")
            if delivery is None or (delivery.status, delivery.last_error) != ("deferred", "sleep_incomplete"):
                return
            checked_at, data_until = repository.sleep_confirmation(
                attempt["user_id"], window_start, window_end, self.wall_clock(),
                attempt_id=attempt["id"],
            )
            if checked_at is None or data_until is None:
                return
            # A later complete response can confirm the same sleep facts without
            # changing them. Refresh the waiting report while keeping its one
            # existing delivery intent; ordinary pre-report probes do no work.
        affected_dates = {
            local_day(window_start, timezone_name),
            local_day(window_end - timedelta(microseconds=1), timezone_name),
        }
        affected_streams: set[str] = set()
        chunks = HealthRepository(db).sync_chunks(attempt["id"])
        sleep_days = [
            f"{local_day(chunk.window_start.replace(tzinfo=timezone.utc), timezone_name)}"
            f"={chunk.parse_status}/{chunk.records_written or 0}"
            for chunk in chunks
            if (chunk.health_stream or chunk.stream) == "sleep" and chunk.window_start is not None
        ]
        log.info(
            "sync finished: attempt=%s trigger=%s status=%s chunks=%s written=%s sleep=[%s] "
            "report_target=%s period=%s",
            attempt["id"], trigger, terminal_status, len(chunks),
            sum(chunk.records_written or 0 for chunk in chunks), ", ".join(sleep_days),
            target_date, delivery_period or "-",
        )
        if terminal_status in {"failed", "needs_reauth", "cancelled"} and not any(
            (chunk.records_written or 0) > 0 for chunk in chunks
        ):
            return
        for chunk in chunks:
            affected_streams.add(chunk.health_stream or chunk.stream)
            if chunk.window_start is not None:
                start = chunk.window_start.replace(tzinfo=timezone.utc)
                affected_dates.add(local_day(start, timezone_name))
            if chunk.window_end is not None:
                end = chunk.window_end.replace(tzinfo=timezone.utc)
                affected_dates.add(local_day(end - timedelta(microseconds=1), timezone_name))
        key = f"sync-analysis:{attempt['id']}:{target_date.isoformat()}:{delivery_period or '-'}"
        event_type = {
            "pairing_initial": "pairing_initial_sync",
            "oauth_callback": "oauth_callback_sync",
            "token_import": "token_import_sync",
        }.get(trigger, "sync_completion")
        if delivery_period is not None and repository.promote_queued_sync_analysis_job(
            attempt["user_id"],
            target_date,
            delivery_period,
            reason=f"{trigger} sync reached {terminal_status}",
            execution_context=execution_context,
        ) is not None:
            return
        repository.enqueue_analysis_job(
            attempt["user_id"],
            target_date,
            event_type=event_type,
            source="zepp",
            affected_dates=affected_dates,
            affected_streams=affected_streams,
            reason=f"{trigger} sync reached {terminal_status}",
            idempotency_key=key,
            delivery_period=delivery_period,
            execution_context=execution_context,
        )

    def _finish_attempt(self, attempt: dict[str, Any], token: str, epoch: int, *, timeout: bool = False) -> str:
        now = self.wall_clock()
        with self._session(execution_context=attempt.get("options", {}).get("execution_context") or {}) as db:
            repo = HealthRepository(db)
            row = repo.sync_attempt(attempt["id"])
            if row is None:
                return "missing"
            if (
                row.status != "running" or row.lease_token != token
                or row.lease_epoch != epoch
            ):
                return "stale"
            chunks = repo.sync_chunks(row.id)
            aggregate = repo.aggregate_sync_attempt(row.id)
            if row.cancel_requested_at is not None:
                return "cancelled" if repo.cancel_sync_attempt(
                    row.id, now=now, lease_token=token, lease_epoch=epoch
                ) else "stale"
            failed_chunks = [item for item in chunks if item.status == "failed"]
            if any(item.error_kind == "auth" for item in failed_chunks):
                ok = repo.finalize_attempt(
                    row.id, token, epoch, "needs_reauth", now=now,
                    error_kind="auth", error="Zepp 登录已失效，请重新登录",
                )
                return "needs_reauth" if ok else "stale"
            if timeout:
                terminal_status = "partial" if aggregate.completed_count else "failed"
                ok = repo.finalize_attempt(
                    row.id, token, epoch, terminal_status, now=now,
                    error_kind="timeout",
                    error="同步达到 hard deadline；已保留完成的 chunk",
                )
                if not ok:
                    return "stale"
                self._enqueue_scheduled_analysis_job(db, attempt, terminal_status)
                db.execute(update(orm.SyncChunk).where(
                    orm.SyncChunk.attempt_id == row.id,
                    orm.SyncChunk.status.in_(("queued", "retry_wait")),
                ).values(
                    status="cancelled", next_retry_at=None,
                    finished_at=self._naive(now), error_kind="timeout",
                    error="同步达到 hard deadline，未执行的 chunk 已终止",
                    updated_at=self._naive(now),
                ))
                return terminal_status
            # A failed or delayed endpoint cannot strand the other streams.
            if any(item.status in ("queued", "running") for item in chunks):
                return "queued" if repo.release_attempt_lease(
                    row.id, token, epoch, now=now, status="queued"
                ) else "stale"
            if any(item.status == "retry_wait" for item in chunks):
                next_at = min(
                    item.next_retry_at for item in chunks
                    if item.status == "retry_wait" and item.next_retry_at
                )
                ok = repo.finalize_attempt(
                    row.id, token, epoch, "retry_wait", now=now,
                    next_retry_at=next_at,
                    error_kind=next(
                        (item.error_kind for item in chunks if item.status == "retry_wait"),
                        "network",
                    ),
                    error="等待重试",
                )
                return "retry_wait" if ok else "stale"
            if failed_chunks:
                has_saved_facts = any(
                    item.status == "succeeded" and item.records_written > 0
                    and item.stream not in {"devices", "dense_files"}
                    for item in chunks
                )
                status = "partial" if has_saved_facts else "failed"
                failed = failed_chunks[0]
                ok = repo.finalize_attempt(
                    row.id, token, epoch, status, now=now,
                    error_kind=failed.error_kind or "unknown", error=failed.error,
                )
                if ok:
                    self._enqueue_scheduled_analysis_job(db, attempt, status)
                return status if ok else "stale"

            incomplete_chunks = [
                item for item in chunks
                if item.status == "succeeded"
                and (
                    item.fetch_status == "partial"
                    or (item.stages or {}).get("incomplete")
                    or item.error_kind == "partial_coverage"
                )
            ]
            if incomplete_chunks:
                first = incomplete_chunks[0]
                ok = repo.finalize_attempt(
                    row.id, token, epoch, "partial", now=now,
                    error_kind="partial_coverage",
                    error=first.error or "响应达到分页上限或分页游标没有进展；已保留已获取样本",
                )
                if ok:
                    self._enqueue_scheduled_analysis_job(db, attempt, "partial")
                return "partial" if ok else "stale"
            if row.plan_version == PLAN_VERSION and any(
                item.stream == "workouts" and item.partition in SPORTS
                and item.status == "unavailable" for item in chunks
            ):
                ok = repo.finalize_attempt(
                    row.id, token, epoch, "partial", now=now,
                    error_kind="partial_coverage",
                    error="全运动汇总来源不可用，训练历史尚未核验",
                )
                if ok:
                    self._enqueue_scheduled_analysis_job(db, attempt, "partial")
                return "partial" if ok else "stale"

            stream_statuses: dict[str, set[str]] = {}
            for item in chunks:
                stream_statuses.setdefault(
                    item.health_stream or item.stream, set()
                ).add(item.status)
            if any({"succeeded", "unavailable"} <= statuses for statuses in stream_statuses.values()):
                ok = repo.finalize_attempt(
                    row.id, token, epoch, "partial", now=now,
                    error_kind="partial_coverage",
                    error="同一数据流同时包含成功与不可用 chunk",
                )
                if ok:
                    self._enqueue_scheduled_analysis_job(db, attempt, "partial")
                return "partial" if ok else "stale"
            ok = repo.finalize_attempt(row.id, token, epoch, "succeeded", now=now)
            if ok:
                self._enqueue_scheduled_analysis_job(db, attempt, "succeeded")
            return "succeeded" if ok else "stale"

    def run_attempt(self, attempt_id: str, *, max_chunks: int | None = None) -> SyncReport:
        claimed = self._claim_attempt(attempt_id)
        if claimed is None:
            return self.report(attempt_id)
        attempt, token, epoch = claimed
        control = self._control(attempt)
        processed = 0
        terminal: str | None = None
        connector = None
        owned_connector = False
        try:
            while max_chunks is None or processed < max_chunks:
                control.check()
                with self._session() as db:
                    renewed = HealthRepository(db).renew_sync_attempt_lease(
                        attempt_id, token, epoch, now=self.wall_clock(),
                        lease_seconds=self.attempt_lease_seconds,
                    )
                if not renewed:
                    terminal = "stale"
                    break
                claim = self._claim_chunk(attempt_id, token, epoch)
                if claim is None:
                    break
                if connector is None:
                    try:
                        if attempt["options"].get("source_mode") != self._source_mode():
                            raise ZeppAuthError("排队任务来源模式与当前连接器不一致", kind="invalid_request")
                        with self._session() as db:
                            mode = HealthRepository(db).source_mode(attempt["user_id"])
                        if mode != attempt["options"]["source_mode"]:
                            raise ZeppAuthError("数据集来源模式与排队任务不一致", kind="invalid_request")
                        connector, owned_connector = self._connector_for(attempt["user_id"])
                    except Exception as exc:
                        terminal = self._finalize_error(attempt, claim, exc)
                        processed += 1
                        break
                outcome = self._run_chunk(
                    attempt, claim, control, connector, token, epoch
                )
                processed += 1
                if outcome in {"stale", "needs_reauth"}:
                    terminal = outcome
                    break
            if terminal != "stale":
                try:
                    terminal = self._finish_attempt(attempt, token, epoch)
                except (SyncCancelled, SyncDeadlineExceeded):
                    terminal = self._finish_attempt(attempt, token, epoch, timeout=True)
        except SyncCancelled:
            terminal = self._finish_attempt(attempt, token, epoch)
        except SyncDeadlineExceeded:
            terminal = self._finish_attempt(attempt, token, epoch, timeout=True)
        finally:
            if owned_connector and connector is not None:
                close = getattr(connector, "close", None)
                if close is not None:
                    close()
        if terminal in {"succeeded", "partial", "failed", "needs_reauth", "cancelled"}:
            self._apply_terminal_side_effect(attempt_id, terminal)
        return self.report(attempt_id)

    def drain_once(
        self, attempt_id: str | None = None, *, user_id: str | None = None,
    ) -> SyncReport | None:
        with self._session() as db:
            if attempt_id is None:
                now = self._naive(self.wall_clock())
                repo = HealthRepository(db)
                cancelled = db.execute(select(orm.SyncAttempt.id).where(
                    orm.SyncAttempt.source == "zepp",
                    orm.SyncAttempt.status == "running",
                    orm.SyncAttempt.cancel_requested_at.is_not(None),
                    orm.SyncAttempt.lease_expires_at <= now,
                ).limit(8)).scalars().all()
                for cancelled_id in cancelled:
                    repo.cancel_sync_attempt(cancelled_id, now=now)

                other = orm.SyncAttempt.__table__.alias("other_due_attempt")
                no_other_running = ~select(other.c.id).where(
                    other.c.user_id == orm.SyncAttempt.user_id,
                    other.c.source == orm.SyncAttempt.source,
                    other.c.status == "running",
                    other.c.id != orm.SyncAttempt.id,
                ).exists()
                conditions = [
                    orm.SyncAttempt.source == "zepp",
                    orm.SyncAttempt.status.in_(("queued", "running", "retry_wait")),
                    orm.SyncAttempt.cancel_requested_at.is_(None),
                ]
                if user_id is not None:
                    conditions.append(orm.SyncAttempt.user_id == user_id)
                row = db.execute(select(orm.SyncAttempt).where(
                    *conditions,
                    or_(orm.SyncAttempt.next_retry_at.is_(None), orm.SyncAttempt.next_retry_at <= now),
                    or_(orm.SyncAttempt.lease_expires_at.is_(None), orm.SyncAttempt.lease_expires_at <= now),
                    no_other_running,
                ).order_by(orm.SyncAttempt.updated_at, orm.SyncAttempt.created_at).limit(1)).scalar_one_or_none()
                if row is None:
                    return None
                attempt_id = row.id
        return self.run_attempt(attempt_id, max_chunks=1)

    def recover_due(self, user_id: str | None = None) -> list[SyncReport]:
        now = self._naive(self.wall_clock())
        with self._session() as db:
            conditions = [
                orm.SyncAttempt.source == "zepp",
                orm.SyncAttempt.status.in_(("queued", "running", "retry_wait")),
                orm.SyncAttempt.cancel_requested_at.is_(None),
                or_(orm.SyncAttempt.next_retry_at.is_(None), orm.SyncAttempt.next_retry_at <= now),
                or_(orm.SyncAttempt.lease_expires_at.is_(None), orm.SyncAttempt.lease_expires_at <= now),
            ]
            if user_id is not None:
                conditions.append(orm.SyncAttempt.user_id == user_id)
            rows = list(db.execute(select(orm.SyncAttempt).where(*conditions).order_by(
                orm.SyncAttempt.updated_at, orm.SyncAttempt.created_at
            )).scalars().all())
        return [self.run_attempt(row.id) for row in rows]

    def _apply_terminal_side_effect(self, attempt_id: str, status: str) -> None:
        """Project a fenced terminal transition onto pairing and browser links."""
        trigger = ""
        with self._session() as db:
            repo = HealthRepository(db)
            attempt = repo.sync_attempt(attempt_id)
            if attempt is None:
                return
            # Revoke/delete and terminal projection share the user-first lock
            # order; whichever wins the lock determines the final projection.
            if db.execute(select(orm.User.id).where(
                orm.User.id == attempt.user_id,
            ).with_for_update()).scalar_one_or_none() is None:
                return
            if attempt.source_account_id is not None:
                account = repo.source_account_by_id(attempt.source_account_id)
                if (
                    account is None
                    or account.status != "active"
                    or account.fence_epoch != attempt.source_account_epoch
                ):
                    # A revoked/refreshed account invalidates every projection
                    # from the old attempt, including needs_login transitions.
                    return
            trigger = attempt.trigger
            if trigger == "readiness_probe":
                return
            ref = attempt.trigger_ref or ""
            pairing_id = ref
            link_digest = None
            if "|" in ref:
                pairing_id, link_digest = ref.split("|", 1)
            elif trigger == "link_refresh" and ref:
                link_digest = ref
            if trigger.startswith("pairing") and pairing_id:
                pairing = repo.pairing_session(pairing_id)
                if pairing is not None and pairing.status != "revoked":
                    if status == "succeeded":
                        pairing.message = f"Zepp 已连接，首次同步写入 {attempt.records_written} 条记录"
                    elif status == "needs_reauth":
                        pairing.message = "Zepp 登录已失效，请重新登录"
                    elif status == "cancelled":
                        pairing.message = "首次同步已取消"
                    else:
                        pairing.message = "Zepp 已连接，但首次同步不完整，将稍后重试"
                    pairing.sync_attempt_id = attempt_id
            if link_digest is None:
                link = repo.latest_browser_link(attempt.user_id)
                link_digest = link.token_digest if link else None
            if link_digest:
                if status == "succeeded":
                    repo.mark_browser_link_synced(
                        link_digest,
                        f"同步完成，写入 {attempt.records_written} 条记录",
                        attempt_id,
                    )
                elif status == "needs_reauth":
                    repo.mark_browser_link_reauth(link_digest, "Zepp 登录已失效，请重新登录")
                elif status in {"partial", "failed", "cancelled"}:
                    repo.mark_browser_link_sync_failed(link_digest, "数据同步不完整，将稍后重试")

        # Scheduled analysis is durably queued by _finish_attempt before the
        # terminal sync transaction commits. No analysis or transport runs here.
        return

    def request_cancel(self, attempt_id: str, *, user_id: str | None = None) -> bool | None:
        now = self.wall_clock()
        with self._session() as db:
            repo = HealthRepository(db)
            if user_id is not None and repo.sync_attempt(attempt_id, user_id=user_id) is None:
                return None
            changed = repo.request_sync_cancel(
                attempt_id, user_id=user_id, now=now
            )
            repo.cancel_sync_attempt(
                attempt_id, user_id=user_id, now=now
            )
            return changed

    def public_status(self, attempt_id: str, user_id: str | None = None) -> dict[str, Any] | None:
        """Return a user-scoped projection with no lease tokens or raw errors."""
        state = self.status(attempt_id)
        if state is None or (user_id is not None and state["attempt"]["user_id"] != user_id):
            return None
        attempt = {key: value for key, value in state["attempt"].items() if key not in {"trigger_ref", "error", "error_kind"}}
        chunks = [
            {key: value for key, value in row.items() if key not in {"error", "error_kind", "stages"}}
            for row in state["chunks"]
        ]
        return {"attempt": attempt, "progress": state["progress"], "chunks": chunks}

    def status(self, attempt_id: str) -> dict[str, Any] | None:
        with self._session() as db:
            repo = HealthRepository(db)
            attempt = repo.sync_attempt(attempt_id)
            if attempt is None:
                return None
            aggregate = repo.aggregate_sync_attempt(attempt_id)
            chunks = [
                {"id": row.id, "stable_key": row.stable_key, "stream": row.stream, "health_stream": row.health_stream,
                 "partition": row.partition, "ordinal": row.ordinal, "status": row.status,
                 "fetch_status": row.fetch_status, "parse_status": row.parse_status, "write_status": row.write_status,
                 "stages": dict(row.stages or {}), "attempt_count": row.attempt_count,
                 "raw_records": row.raw_records, "records_written": row.records_written,
                 "next_retry_at": row.next_retry_at, "error_kind": row.error_kind, "error": row.error}
                for row in repo.sync_chunks(attempt_id)
            ]
            return {"attempt": {"id": attempt.id, "user_id": attempt.user_id, "status": attempt.status, "trigger": attempt.trigger, "trigger_ref": attempt.trigger_ref, "attempt_count": attempt.attempt_count, "retry_count": attempt.retry_count, "chunk_count": attempt.chunk_count, "completed_count": attempt.completed_count, "raw_records": attempt.raw_records, "records_written": attempt.records_written, "deadline_at": attempt.deadline_at, "next_retry_at": attempt.next_retry_at, "error_kind": attempt.error_kind, "error": attempt.error}, "progress": {**aggregate.as_dict(), "retry": aggregate.retrying_chunks, "retry_count": attempt.retry_count, "next_retry_at": attempt.next_retry_at}, "chunks": chunks}

    def report(self, attempt_id: str) -> SyncReport:
        state = self.status(attempt_id)
        if state is None:
            return SyncReport(False, message="同步尝试不存在")
        groups: dict[str, list[dict[str, Any]]] = {}
        for row in state["chunks"]:
            groups.setdefault(row["health_stream"] or row["stream"], []).append(row)
        streams: list[StreamReport] = []
        for stream, rows in sorted(groups.items()):
            failed = next((row for row in rows if row["status"] == "failed"), None)
            incomplete = next((
                row for row in rows
                if row["fetch_status"] == "partial"
                or (row.get("stages") or {}).get("incomplete")
                or row.get("error_kind") == "partial_coverage"
            ), None)
            unavailable = all(row["status"] == "unavailable" for row in rows)
            status = (
                "failed" if failed
                else "unavailable" if unavailable
                else "unverified" if incomplete
                else "success" if all(row["status"] in ("succeeded", "unavailable") for row in rows)
                else "unverified"
            )
            terminal = all(
                row["status"] in ("succeeded", "unavailable") for row in rows
            )
            fetch_status = (
                "failed" if failed
                else "unavailable" if unavailable
                else "partial" if incomplete
                else "success" if terminal else "partial"
            )
            capabilities = {
                (row.get("stages") or {}).get("capability")
                for row in rows
                if (row.get("stages") or {}).get("capability")
            }
            streams.append(StreamReport(
                stream=stream, status=status,
                records_written=sum(row["records_written"] or 0 for row in rows),
                raw_records=sum(row["raw_records"] or 0 for row in rows),
                capability=(
                    "unavailable" if status == "unavailable"
                    else "unverified" if "unverified" in capabilities
                    else "indexed" if "indexed" in capabilities
                    else "verified"
                ),
                needs_reauth=bool(failed and failed["error_kind"] == "auth"),
                message=(failed["error"] if failed else incomplete["error"] if incomplete else None),
                diagnostic_stream=stream,
                fetch_status=fetch_status,
                parse_status=(
                    "failed" if failed else SyncManager._aggregate_stage([
                        row["parse_status"] for row in rows
                    ])
                ),
                write_status=(
                    "failed" if failed else SyncManager._aggregate_stage([
                        row["write_status"] for row in rows
                    ])
                ),
                error_kind=(
                    failed["error_kind"] if failed
                    else "partial_coverage" if incomplete else None
                ),
            ))
        success = state["attempt"]["status"] == "succeeded"
        return SyncReport(success, streams=streams, records_written=sum(item.records_written for item in streams), message=state["attempt"].get("error"), progress=state["progress"])

    get_report = report
    cancel = request_cancel
    trigger = create_attempt


class ZeppSyncJobAdapter:
    """Application adapter for durable Zepp sync-job operations.

    This façade only translates the current application command and delegates
    chunk planning/execution to ``ZeppSyncCoordinator``.
    """

    def __init__(
        self,
        connector_factory: Callable[[str], Any],
        *,
        session_factory: Callable[[], Any] | None = None,
        coordinator_factory: Callable[[Any], ZeppSyncCoordinator] | None = None,
    ) -> None:
        self._connector_factory = connector_factory
        self._session_factory = session_factory or database.SessionLocal
        self._coordinator_factory = coordinator_factory

    def _connector(self, source: str) -> Any:
        try:
            return self._connector_factory(source)
        except KeyError as exc:
            raise SyncJobInvalid(f"unknown source: {source}") from exc

    def _coordinator(self, connector: Any) -> ZeppSyncCoordinator:
        if self._coordinator_factory is not None:
            return self._coordinator_factory(connector)
        from vitalis.config import settings

        return ZeppSyncCoordinator(
            connector=connector,
            lease_seconds=getattr(settings, "sync_lease_seconds", CHUNK_LEASE_SECONDS),
            attempt_lease_seconds=getattr(
                settings, "sync_attempt_lease_seconds", ATTEMPT_LEASE_SECONDS
            ),
        )

    def create(self, command: SyncJobCommand) -> SyncJobCreated:
        if command.source != "zepp":
            raise SyncJobInvalid(f"unknown source: {command.source}")
        connector = self._connector(command.source)
        if not getattr(connector, "mock", False):
            with self._session_factory() as db:
                if HealthRepository(db).get_token(command.user_id, command.source) is None:
                    raise SyncJobAuthRequired("Zepp 登录凭据缺失，请重新连接")

        window = None
        if command.from_date is not None and command.to_date is not None:
            from vitalis.config import settings

            window = FetchWindow.local_dates(
                command.from_date, command.to_date, settings.timezone
            )
        trigger_ref = "api:" + hashlib.sha256(
            command.idempotency_key.encode("utf-8")
        ).hexdigest()
        create_kwargs = {
            "days": command.days,
            "trigger": "manual",
            "trigger_ref": trigger_ref,
            "decode_dense_files": command.decode_dense_files,
            "detail_backfill": command.detail_backfill,
            "workout_only": command.workout_only,
            "detail_only": command.detail_only,
            "detail_refresh_before": command.detail_refresh_before,
            "detail_limit": command.detail_limit,
        }
        if command.streams is not None:
            create_kwargs["streams"] = list(command.streams)
        if command.raw_request is not None:
            create_kwargs["raw_request"] = dict(command.raw_request)
        if command.execution_context is not None:
            create_kwargs["execution_context"] = dict(command.execution_context)
        if window is not None:
            create_kwargs["window"] = window
        try:
            attempt = connector.create_attempt(command.user_id, **create_kwargs)
        except (SyncIdempotencyConflict, SourceIdentityConflict) as exc:
            raise SyncJobConflict(str(exc)) from exc
        except ZeppAuthError as exc:
            if exc.kind == "auth" and exc.needs_reauth:
                raise SyncJobAuthRequired(str(exc)) from exc
            raise SyncJobInvalid(str(exc)) from exc
        except ValueError as exc:
            raise SyncJobInvalid(str(exc)) from exc
        if attempt is None:
            raise SyncJobConflict("没有待补抓的训练详情")
        return SyncJobCreated(job_id=attempt.id, status=attempt.status)

    def status(self, user_id: str, job_id: str) -> dict[str, Any] | None:
        connector = self._connector("zepp")
        return self._coordinator(connector).public_status(job_id, user_id=user_id)

    def cancel(self, user_id: str, job_id: str) -> bool | None:
        connector = self._connector("zepp")
        return self._coordinator(connector).request_cancel(job_id, user_id=user_id)


# Short aliases make the control surface easy to discover from service imports.
Coordinator = ZeppSyncCoordinator
SyncCoordinator = ZeppSyncCoordinator

__all__ = [
    "Coordinator", "SyncControl", "SyncCoordinator", "ZeppSyncCoordinator",
    "ZeppSyncJobAdapter", "stable_chunk_key", "MAX_CHUNK_ATTEMPTS", "MAX_DETAIL_CHUNKS",
]
