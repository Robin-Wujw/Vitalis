"""Zepp 同步管理器：对齐 ZeppBridge sync/mod.rs。

负责按顺序拉取 8 条数据流、逐流报告、超时控制、可取消。
"""
from __future__ import annotations

from contextlib import ExitStack
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from sqlalchemy.exc import SQLAlchemyError

from vitalis.adapters.zepp.client import ZeppAuthError
from vitalis.adapters.zepp.dense_hr import decode_sec_hr_archive
from vitalis.adapters.zepp.fetcher import (
    DataFetcher,
    FetchBatch,
    FetchedRecord,
    FetchWindow,
    PartialFetchError,
)
from vitalis.adapters.zepp.parser import WorkoutDetailLimitError, ZeppParser
from vitalis.adapters.zepp.streams import RAW_ONLY_WELLNESS
from vitalis.adapters.zepp.parsers.workout_detail import ParseContext, ParseResult, parse_workout_detail
from vitalis.adapters.zepp.workout_streaming import SampleSpool, SpoolPayload
from vitalis.domain import (
    DailyMetric,
    DenseDataFile,
    MetricSample,
    NormalizedDaily,
    User,
)
from vitalis.adapters.persistence import HealthRepository
from vitalis.time import local_day


log = logging.getLogger("vitalis.sync")
_user_sync_locks_guard = threading.Lock()
_user_sync_locks: dict[str, threading.Lock] = {}
WORKOUT_DETAIL_BATCH_SIZE = 4
DENSE_ARCHIVE_BATCH_SIZE = 1


def _sync_lock_for_user(user_id: str) -> threading.Lock:
    with _user_sync_locks_guard:
        return _user_sync_locks.setdefault(user_id, threading.Lock())


@dataclass
class StreamReport:
    stream: str
    status: str  # success / failed / unavailable / unverified
    records_written: int = 0
    raw_records: int = 0
    capability: str = "verified"
    needs_reauth: bool = False
    message: str | None = None
    diagnostic_stream: str | None = None
    fetch_status: str = "success"
    parse_status: str = "never"
    write_status: str = "never"
    fetched_at: datetime | None = None
    parsed_at: datetime | None = None
    written_at: datetime | None = None
    error_kind: str | None = None
    diagnostics: list["StreamReport"] = field(default_factory=list)
    sleep_dates: list[str] = field(default_factory=list)
    heart_rate_seen_until: dict[str, str] = field(default_factory=dict)


@dataclass
class _PreparedRecord:
    detail_result: ParseResult | None = None
    raw_only: bool = False
    context: ParseContext | None = None
    spool: SampleSpool | None = None
    digest: tuple[str, int] | None = None
    metrics: list[DailyMetric] = field(default_factory=list)
    samples: list[MetricSample] = field(default_factory=list)


@dataclass
class _StreamWriteResult:
    written: int
    parsed: int
    sleep_dates: list[str] = field(default_factory=list)
    heart_rate_seen_until: dict[str, str] = field(default_factory=dict)


@dataclass
class SyncReport:
    success: bool
    streams: list[StreamReport] = field(default_factory=list)
    records_written: int = 0
    message: str | None = None
    progress: dict = field(default_factory=dict)

    @property
    def needs_reauth(self) -> bool:
        return any(stream.needs_reauth for stream in self.streams)

    @property
    def blocking_streams(self) -> list[StreamReport]:
        return [
            stream for stream in self.streams
            if stream.status not in {"success", "unavailable"}
        ]

    @property
    def error_kind(self) -> str | None:
        if self.needs_reauth:
            return "auth"
        for stream in self.blocking_streams:
            if stream.error_kind:
                return stream.error_kind
        return None


@dataclass
class SyncProgress:
    stream: str
    current: int
    total: int
    message: str


class DenseArchiveFetchError(ZeppAuthError):
    """Dense archive download failed before decoding began."""


class SyncManager:
    """同步管理器（同步版本，适配 httpx 同步客户端）。"""

    def __init__(
        self,
        fetcher: DataFetcher,
        cancel_event: threading.Event | None = None,
        dense_archive_budget: int = DENSE_ARCHIVE_BATCH_SIZE,
    ):
        self.fetcher = fetcher
        self._cancel = cancel_event or threading.Event()
        self._dense_archive_budget = max(int(dense_archive_budget), 0)
        self._dense_archives_remaining = self._dense_archive_budget
        self._defer_workout_rebuild = False
        self._deferred_workout_days: set = set()

    def request_cancel(self) -> None:
        self._cancel.set()

    def sync_report(
        self,
        user: User,
        days: int | None = None,
        repo: HealthRepository | None = None,
        on_progress: Callable[[SyncProgress], None] | None = None,
        window: FetchWindow | None = None,
    ) -> SyncReport:
        """执行一次完整同步，返回逐流报告。"""
        run_lock = _sync_lock_for_user(user.id)
        run_lock.acquire()
        streams: list[StreamReport] = []
        active_stream = "initialization"
        try:
            self._cancel.clear()
            self._dense_archives_remaining = self._dense_archive_budget
            if window is None:
                if days is None:
                    raise ZeppAuthError("同步窗口不能为空", kind="invalid_request")
                window = FetchWindow.days_back(days)
            window_days = max(
                1,
                round((window.end - window.start).total_seconds() / (24 * 60 * 60)),
            )
            self._refresh_devices(repo, user)
            started = time.monotonic()
            budget = 90 if window_days <= 7 else min(45 + window_days * 3, 20 * 60)
            deadline = started + budget

            def emit(stream: str, current: int, total: int, message: str) -> None:
                if on_progress:
                    on_progress(SyncProgress(stream=stream, current=current, total=total, message=message))

            def check() -> None:
                if self._cancel.is_set():
                    raise ZeppAuthError("同步已取消", kind="cancelled")
                if time.monotonic() > deadline:
                    raise ZeppAuthError(
                        "同步超时，已停止后续请求",
                        kind="timeout",
                    )

            # 1. heart_rate (core)
            active_stream = "heart_rate"
            emit("heart_rate", 1, 8, "正在同步心率")
            check()
            try:
                records = self.fetcher.fetch_heart_rate_records(window)
                streams.append(self._persist_records("heart_rate", records, repo, user))
            except ZeppAuthError as exc:
                if exc.kind in {"cancelled", "timeout"}:
                    raise
                streams.append(self._stream_failure_report("heart_rate", exc, repo, user))

            # 2. daily_summary (core)
            active_stream = "daily_summary"
            emit("daily_summary", 2, 8, "正在同步每日概览")
            check()
            try:
                records = self.fetcher.fetch_daily_statistics_records(window)
                streams.append(self._persist_records("daily_summary", records, repo, user))
            except ZeppAuthError as exc:
                if exc.kind in {"cancelled", "timeout"}:
                    raise
                streams.append(self._stream_failure_report("daily_summary", exc, repo, user))

            # 3. workouts (core)
            active_stream = "workouts"
            emit("workouts", 3, 8, "正在同步运动")
            check()
            try:
                records = self.fetcher.fetch_workout_records(window)
                streams.append(self._persist_records("workouts", records, repo, user))
            except ZeppAuthError as exc:
                if exc.kind in {"cancelled", "timeout"}:
                    raise
                if exc.kind == "not_available":
                    streams.append(self._unavailable_report("workouts", exc))
                else:
                    streams.append(self._stream_failure_report("workouts", exc, repo, user))

            # 4. sleep (optional)
            active_stream = "sleep"
            emit("sleep", 4, 8, "正在同步睡眠")
            check()
            try:
                records = self.fetcher.fetch_sleep_records(window)
                streams.append(self._persist_records("sleep", records, repo, user))
            except ZeppAuthError as exc:
                if exc.kind in {"cancelled", "timeout"}:
                    raise
                if exc.kind == "not_available":
                    streams.append(self._unavailable_report("sleep", exc))
                else:
                    streams.append(self._stream_failure_report("sleep", exc, repo, user))

            # 5. hrv (optional)
            active_stream = "hrv"
            emit("hrv", 5, 8, "正在同步心率变异性")
            check()
            try:
                records = self.fetcher.fetch_hrv_records(window)
                streams.append(self._persist_records("hrv", records, repo, user))
            except ZeppAuthError as exc:
                if exc.kind in {"cancelled", "timeout"}:
                    raise
                if exc.kind == "not_available":
                    streams.append(self._unavailable_report("hrv", exc))
                else:
                    streams.append(self._stream_failure_report("hrv", exc, repo, user))

            # 6. wellness (optional: stress, SpO2, respiration, PAI, RMSSD)
            active_stream = "wellness"
            emit("wellness", 6, 8, "正在同步压力、血氧等指标")
            check()
            try:
                records = self.fetcher.fetch_wellness_records(window)
                if records:
                    streams.append(self._persist_records("wellness", records, repo, user))
                else:
                    streams.append(StreamReport(
                        stream="wellness", status="unavailable", capability="unavailable",
                        message="当前账号没有返回可选健康指标",
                        diagnostic_stream="wellness", fetch_status="unavailable",
                        fetched_at=datetime.now(timezone.utc), error_kind="not_available",
                    ))
            except ZeppAuthError as exc:
                if exc.kind in {"cancelled", "timeout"}:
                    raise
                if exc.kind == "not_available":
                    streams.append(self._unavailable_report("wellness", exc))
                else:
                    streams.append(self._stream_failure_report("wellness", exc, repo, user))

            # 7. dense_files
            active_stream = "dense_files"
            emit("dense_files", 7, 8, "正在同步高频心率文件索引")
            check()
            try:
                records = self.fetcher.fetch_dense_file_records(window)
                if records:
                    streams.append(self._persist_records("dense_files", records, repo, user))
                else:
                    streams.append(StreamReport(
                        stream="dense_files", status="unavailable", capability="unavailable",
                        message="当前账号没有返回高频心率文件索引",
                        diagnostic_stream="dense_files", fetch_status="unavailable",
                        fetched_at=datetime.now(timezone.utc), error_kind="not_available",
                    ))
            except ZeppAuthError as exc:
                if exc.kind in {"cancelled", "timeout"}:
                    raise
                if exc.kind == "not_available":
                    streams.append(self._unavailable_report("dense_files", exc))
                else:
                    streams.append(self._stream_failure_report("dense_files", exc, repo, user))

            # 8. workout_detail is intentionally last: a slow historical detail
            # upgrade must not block sleep, HRV, oxygen, or other daily health data.
            active_stream = "workout_detail"
            emit("workout_detail", 8, 8, "正在同步运动明细")
            try:
                check()
                records = self._fetch_pending_workout_details(
                    window, repo, user, check=check
                )
                if not records:
                    streams.append(
                        StreamReport(
                            stream="workout_detail",
                            status="success",
                            records_written=0,
                            raw_records=0,
                            message="没有待拉取的运动明细",
                            diagnostic_stream="workout_detail",
                            fetch_status="success",
                            parse_status="success",
                            write_status="no_change",
                            fetched_at=datetime.now(timezone.utc),
                            parsed_at=datetime.now(timezone.utc),
                        )
                    )
                else:
                    streams.append(self._persist_records("workout_detail", records, repo, user))
            except ZeppAuthError as exc:
                if exc.kind in {"cancelled", "timeout"}:
                    raise
                if exc.kind == "not_available":
                    streams.append(self._unavailable_report("workout_detail", exc))
                else:
                    streams.append(self._stream_failure_report("workout_detail", exc, repo, user))

            blocking = [
                stream for stream in streams
                if stream.status not in {"success", "unavailable"}
            ]
            success = not blocking
            total_written = sum(s.records_written for s in streams)
            self._save_stream_health(repo, user, streams)

            return SyncReport(
                success=success,
                streams=streams,
                records_written=total_written,
                message=(
                    "至少一个数据流失败或不完整；已保存成功写入，后续将继续增量同步"
                    if blocking else None
                ),
            )
        except ZeppAuthError as exc:
            if not any(
                report.stream == active_stream and report.fetch_status == "failed"
                for report in streams
            ):
                streams.append(
                    self._stream_failure_report(active_stream, exc, repo, user)
                )
            self._save_stream_health(repo, user, streams)
            if exc.kind == "timeout":
                return SyncReport(
                    success=False,
                    streams=streams,
                    records_written=sum(item.records_written for item in streams),
                    message="同步达到时间预算；已保存此前完成的数据流，后续将继续增量同步",
                )
            raise
        finally:
            run_lock.release()

    # ---- internal ----

    def _refresh_devices(
        self, repo: HealthRepository | None, user: User
    ) -> None:
        connector = getattr(self.fetcher, "connector", None)
        if repo is None or connector is None or not hasattr(connector, "fetch_devices"):
            return
        try:
            payload = connector.fetch_devices()
        except ZeppAuthError:
            # Device naming enriches provenance but must not block health streams.
            return
        for device in ZeppParser().parse_devices(payload):
            device.user_id = user.id
            repo.upsert_device(device)

    def _fetch_pending_workout_details(
        self,
        window: FetchWindow,
        repo: HealthRepository | None,
        user: User,
        check: Callable[[], None] | None = None,
    ) -> list[FetchedRecord]:
        """从已同步的 workouts 中提取未拉明细的条目。

        Only workouts with a vendor `source` can be used by the detail API.
        """
        if repo is None:
            return []
        pending = repo.pending_workout_details(
            user.id, window.start, window.end, limit=WORKOUT_DETAIL_BATCH_SIZE
        )
        records: list[FetchedRecord] = []
        for workout in pending:
            if check:
                check()
            if not workout.vendor_source:
                continue
            records.append(self.fetcher.fetch_workout_detail(
                workout.workout_id,
                workout.vendor_source,
                workout.started_at or window.start,
                None,
            ))
        return records

    def _persist_records(
        self, stream: str, records: list[FetchedRecord], repo: HealthRepository | None, user: User
    ) -> StreamReport:
        coverage = records if isinstance(records, FetchBatch) else None
        aggregate = StreamReport(stream=stream, status="success", records_written=0, raw_records=0)
        if not records:
            now = datetime.now(timezone.utc)
            return StreamReport(
                stream=stream,
                status="success",
                records_written=0,
                raw_records=0,
                diagnostic_stream=stream,
                fetch_status="success",
                parse_status="empty",
                write_status="not_run",
                fetched_at=now,
                parsed_at=now,
            )
        if stream == "dense_files":
            records = list(reversed(records))
        successes = 0
        notices = 0
        capabilities: list[str] = []
        deferred_workouts = stream == "workouts" and repo is not None
        if deferred_workouts:
            self._defer_workout_rebuild = True
            self._deferred_workout_days = set()
        try:
            for rec in records:
                one = self._persist_record(rec, repo, user)
                aggregate.diagnostics.append(one)
                aggregate.records_written += one.records_written
                aggregate.raw_records += one.raw_records
                capabilities.append(one.capability)
                if one.status == "success":
                    successes += 1
                else:
                    notices += 1
                    aggregate.status = one.status
                    aggregate.capability = one.capability
                    aggregate.message = one.message
                    aggregate.error_kind = one.error_kind
                    aggregate.needs_reauth = aggregate.needs_reauth or one.needs_reauth
        except Exception:
            self._defer_workout_rebuild = False
            self._deferred_workout_days = set()
            raise
        if deferred_workouts:
            self._defer_workout_rebuild = False
            aggregate.records_written += repo.rebuild_training_days(
                user.id, self._deferred_workout_days
            )
            self._deferred_workout_days = set()
        if successes > 0:
            aggregate.status = "unverified" if notices else "success"
            aggregate.capability = (
                "unverified"
                if notices or any(value != "verified" for value in capabilities)
                else "verified"
            )
            if notices > 0:
                aggregate.message = f"已解析部分数据；{notices} 个响应不完整或无法识别"
        aggregate.fetched_at = max(
            (item.fetched_at for item in aggregate.diagnostics if item.fetched_at),
            default=None,
        )
        aggregate.parsed_at = max(
            (item.parsed_at for item in aggregate.diagnostics if item.parsed_at),
            default=None,
        )
        aggregate.written_at = max(
            (item.written_at for item in aggregate.diagnostics if item.written_at),
            default=None,
        )
        aggregate.fetch_status = (
            "success" if any(item.fetch_status == "success" for item in aggregate.diagnostics)
            else "failed"
        )
        aggregate.parse_status = self._aggregate_stage(
            [item.parse_status for item in aggregate.diagnostics]
        )
        aggregate.write_status = self._aggregate_stage(
            [item.write_status for item in aggregate.diagnostics]
        )
        if coverage is not None:
            aggregate.diagnostics.extend(
                StreamReport(
                    stream=stream,
                    status="unavailable",
                    capability="unavailable",
                    message=message,
                    diagnostic_stream=diagnostic,
                    fetch_status="unavailable",
                    fetched_at=datetime.now(timezone.utc),
                    error_kind="not_available",
                )
                for diagnostic, message in coverage.unavailable_capabilities
            )
        if coverage is not None and coverage.partial:
            aggregate.status = "unverified"
            aggregate.capability = "unverified"
            aggregate.fetch_status = "partial"
            aggregate.error_kind = "partial_coverage"
            aggregate.message = (
                f"{coverage.successful_chunks}/{coverage.expected_chunks} 个分块成功；"
                f"{coverage.unavailable_chunks} 个分块不可用"
            )
        return aggregate

    def _prepare_record(
        self, record: FetchedRecord, repo: HealthRepository, user: User, resources: ExitStack,
    ) -> _PreparedRecord:
        """Prepare independent high-volume inputs without writing to the health DB."""
        prepared = _PreparedRecord()
        raw = record.raw
        parser = ZeppParser()
        if raw.stream == "workout_detail":
            workout_id, prepared.context = self._workout_detail_inputs(record, repo, user)
            prepared.detail_result = parse_workout_detail(raw.payload, prepared.context)
            if isinstance(raw.payload, SpoolPayload) and prepared.detail_result.detail is not None:
                from vitalis.adapters.persistence.workout_detail_writer import staged_sample_digest

                prepared.spool = resources.enter_context(SampleSpool())
                for sample in prepared.detail_result.detail.samples:
                    prepared.spool.add(sample)
                prepared.digest = staged_sample_digest(prepared.spool, workout_id)
        elif raw.stream == "heart_rate":
            prepared.samples = parser.parse_heart_rate_samples(raw.payload)
        elif raw.stream == "hrv":
            prepared.samples = parser.parse_hrv_samples(raw.payload, "hrv_sdnn")
        elif raw.stream == "wellness":
            parts = raw.source_key.split(":")
            if len(parts) > 1 and parts[1] in RAW_ONLY_WELLNESS and parser._items(raw.payload):
                prepared.raw_only = True
                return prepared
            prepared.metrics, prepared.samples = parser.parse_wellness(
                raw.payload, raw.source_key, timezone_name=getattr(self.fetcher, "timezone_name", None),
            )
        return prepared

    def _persist_record(
        self, record: FetchedRecord, repo: HealthRepository | None, user: User,
        *, fetched_at: datetime | None = None,
    ) -> StreamReport:
        report = StreamReport(
            stream=record.raw.stream,
            status="success",
            records_written=0,
            raw_records=1,
            capability=record.raw.capability,
            diagnostic_stream=self._diagnostic_stream(record),
            fetched_at=fetched_at or datetime.now(timezone.utc),
        )
        from vitalis.adapters.persistence.source_journal import (
            stage_spooled_sync_record,
            stage_sync_record,
        )

        with ExitStack() as resources:
            cleanup = getattr(record.raw.payload, "cleanup", None)
            if callable(cleanup):
                resources.callback(cleanup)
            if repo is None:
                return report

            # Keep the original response even when the parser refuses it.
            # Database failures must still abort the entire chunk.
            started = time.perf_counter()
            parse_error = None
            try:
                prepared = self._prepare_record(record, repo, user, resources)
            except SQLAlchemyError:
                raise
            except Exception as exc:
                prepared = _PreparedRecord()
                parse_error = exc
            ready = time.perf_counter()
            stage = stage_spooled_sync_record if isinstance(record.raw.payload, SpoolPayload) else stage_sync_record
            journal = stage(repo, user, record, self.fetcher, fetched_at=report.fetched_at)
            staged = time.perf_counter()
            result = self._publish_record(record, repo, user, report, journal, prepared, parse_error)
            done = time.perf_counter()
            if done - started >= 1:
                log.info(
                    "sync response stream=%s prepare_ms=%.0f journal_ms=%.0f apply_ms=%.0f",
                    record.raw.stream, (ready - started) * 1000, (staged - ready) * 1000, (done - staged) * 1000,
                )
            return result

    def _publish_record(
        self, record: FetchedRecord, repo: HealthRepository, user: User,
        report: StreamReport, journal, prepared: _PreparedRecord, parse_error: Exception | None,
    ) -> StreamReport:
        journal_context = getattr(getattr(repo, "db", None), "info", {})
        had_source_record = "active_source_record_id" in journal_context
        previous_source_record = journal_context.get("active_source_record_id")
        if journal is not None:
            journal_context["active_source_record_id"] = journal.id
        try:
            if parse_error is not None:
                raise parse_error
            detail_result = prepared.detail_result
            if record.raw.stream == "raw_request":
                report.parse_status = "retained_raw"
                report.write_status = "success"
                report.capability = "unverified"
                report.parsed_at = report.written_at = datetime.now(timezone.utc)
                return report
            if prepared.raw_only:
                report.parse_status = "retained_raw"
                report.write_status = "not_run"
                report.capability = "unverified"
                report.parsed_at = datetime.now(timezone.utc)
                return report
            if detail_result is not None and detail_result.status == "unrecognized":
                report.status = "unverified"
                report.capability = "unverified"
                report.parsed_at = datetime.now(timezone.utc)
                report.parse_status = "unrecognized"
                report.write_status = "not_run"
                report.error_kind = "unrecognized_payload"
                report.message = "训练明细响应无法识别"
                return report
            result = self._write_stream_result(
                record, repo, user, prepared=prepared, fetched_at=report.fetched_at,
                sleep_dates=report.sleep_dates,
                heart_rate_seen_until=report.heart_rate_seen_until,
            )
            written, parsed = result.written, result.parsed
            report.sleep_dates = result.sleep_dates
            report.heart_rate_seen_until = result.heart_rate_seen_until
            report.records_written = written
            report.parsed_at = datetime.now(timezone.utc)
            if detail_result is not None:
                report.parse_status = detail_result.status
                if written > 0:
                    report.write_status = "success"
                    report.written_at = report.parsed_at
                elif parsed > 0:
                    report.write_status = "no_change"
                else:
                    report.write_status = "not_run"
            elif written > 0:
                report.parse_status = "success"
                report.write_status = "success"
                report.written_at = report.parsed_at
            elif parsed > 0:
                report.parse_status = "success"
                report.write_status = "no_change"
            elif self._is_recognized_empty_all_day_stress(record):
                report.parse_status = "empty"
                report.write_status = "not_run"
            elif self._is_recognized_empty_response(record):
                report.parse_status = "empty"
                report.write_status = "not_run"
            else:
                report.parse_status = "unrecognized"
                report.write_status = "not_run"
                report.status = "unverified"
                report.capability = "unverified"
                report.error_kind = "unrecognized_payload"
                report.message = "云端返回了记录，但当前解析器没有产生结构化数据"
        except SQLAlchemyError:
            raise
        except DenseArchiveFetchError as exc:
            report.status = "failed"
            report.capability = "unavailable"
            report.needs_reauth = exc.needs_reauth
            report.message = str(exc)
            report.diagnostic_stream = "heart_rate/dense_archive"
            report.fetch_status = "failed"
            report.parse_status = "not_run"
            report.write_status = "not_run"
            report.error_kind = exc.kind
        except WorkoutDetailLimitError as exc:
            report.status = "failed"
            report.capability = "unavailable"
            report.fetch_status = "failed"
            report.message = str(exc)
            report.parsed_at = datetime.now(timezone.utc)
            report.parse_status = "failed"
            report.write_status = "not_run"
            report.error_kind = "resource_limit"
        except ZeppAuthError as exc:
            report.status = "failed"
            report.capability = "unavailable"
            report.fetch_status = "failed"
            report.needs_reauth = exc.needs_reauth
            report.message = str(exc)
            report.parsed_at = datetime.now(timezone.utc)
            report.parse_status = "failed"
            report.write_status = "not_run"
            report.error_kind = exc.kind
        except Exception as exc:
            report.status = "failed"
            report.capability = "unavailable"
            report.fetch_status = "failed"
            report.message = str(exc)
            report.parsed_at = datetime.now(timezone.utc)
            report.parse_status = "failed"
            report.write_status = "not_run"
            report.error_kind = self._error_kind(exc, "parse")
        finally:
            if had_source_record:
                journal_context["active_source_record_id"] = previous_source_record
            else:
                journal_context.pop("active_source_record_id", None)
        return report

    @staticmethod
    def _is_recognized_empty_response(record: FetchedRecord) -> bool:
        """Accept only a successful envelope with an explicit empty row list."""
        payload = record.raw.payload
        if not isinstance(payload, dict):
            return False

        def successful_envelope(value: dict) -> bool:
            code = value.get("code")
            if code is not None:
                if isinstance(code, (int, float)) and not isinstance(code, bool):
                    if code not in (0, 1, 200):
                        return False
                elif isinstance(code, str):
                    normalized = code.strip().lower()
                    if normalized not in {"0", "1", "200", "0000", "ok", "success"}:
                        return False
                else:
                    return False
            if value.get("success") is False:
                return False
            for key in ("error", "errorCode", "error_code", "errCode", "err_code"):
                marker = value.get(key)
                if marker not in (None, "", False, 0, "0", {}):
                    return False
            status = value.get("status")
            if isinstance(status, str):
                normalized = status.strip().lower()
                if normalized in {"error", "failed", "failure"}:
                    return False
                if normalized.isdigit() and int(normalized) >= 400:
                    return False
            elif isinstance(status, (int, float)) and status >= 400:
                return False
            return True

        if not successful_envelope(payload):
            return False
        nested_data = payload.get("data")
        if isinstance(nested_data, dict) and not successful_envelope(nested_data):
            return False

        rows: list[list[object]] = []
        for key in ("items", "records", "results", "list", "data"):
            value = payload.get(key)
            if isinstance(value, list):
                rows.append(value)
            elif isinstance(value, dict):
                for inner_key in ("items", "records", "results", "list", "summary"):
                    inner = value.get(inner_key)
                    if isinstance(inner, list):
                        rows.append(inner)
        return bool(rows) and all(not values for values in rows)

    @staticmethod
    def _is_recognized_empty_all_day_stress(record: FetchedRecord) -> bool:
        """Accept a valid padded stress response with no in-window output."""
        if (
            record.raw.stream != "wellness"
            or not record.raw.source_key.startswith("wellness:all_day_stress:")
        ):
            return False
        return ZeppParser.is_recognized_all_day_stress_payload(record.raw.payload)

    @staticmethod
    def _workout_detail_inputs(
        record: FetchedRecord, repo: HealthRepository, user: User
    ) -> tuple[str, ParseContext]:
        parts = record.raw.source_key.split(":", 2)
        workout_id = parts[1] if len(parts) >= 2 else ""
        data = repo.workout_summary_data(user.id, workout_id, source="zepp") if workout_id else {}
        return workout_id, ParseContext(
            summary_end=ZeppParser._parse_datetime_value(data.get("ended_at")),
            training_family=data.get("training_family"),
        )

    @staticmethod
    def _dense_index_stream(record: FetchedRecord) -> str:
        return (
            "activity_origin" if record.raw.source_key.startswith("file_info:active_origin_data:")
            else "second_heart_rate"
        )

    @staticmethod
    def _dense_device_aliases(repo: HealthRepository, user_id: str) -> dict[str, str]:
        candidates: dict[str, set[str]] = {}
        for row in repo.devices(user_id):
            if row.source != "zepp" or not row.device_id:
                continue
            canonical = row.device_id.upper()
            for alias in [row.device_id, *(row.aliases or [])]:
                if alias:
                    candidates.setdefault(str(alias).upper(), set()).add(canonical)
        return {alias: next(iter(ids)) for alias, ids in candidates.items() if len(ids) == 1}

    @staticmethod
    def _decode_dense_archive(
        archive: bytes, files: list[DenseDataFile], file_type: str,
        timezone_name: str | None = None, device_aliases: dict[str, str] | None = None,
    ):
        if file_type == "ACTIVE_ORIGIN_DATA":
            from vitalis.adapters.zepp.raw_activity import decode_activity_archive

            return decode_activity_archive(
                archive, files, timezone_name=timezone_name or "UTC",
                device_aliases=device_aliases,
            )
        if file_type == "SEC_HR":
            return decode_sec_hr_archive(archive, files)
        raise ZeppAuthError("云端文件类型不受支持", kind="unrecognized_payload")

    @staticmethod
    def _dense_utc(value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)

    @classmethod
    def _dense_start_identity(cls, item) -> tuple:
        start = cls._dense_utc(item.start_utc)
        return (start, None if start is not None else item.date)

    @classmethod
    def _dense_index_covered(cls, item, stored) -> bool:
        """A handled start alone cannot prove that a later end was decoded."""
        if (cls._dense_start_identity(item) != cls._dense_start_identity(stored)
            or (item.device_id or "") != (stored.device_id or "")
            or item.file_type != stored.file_type
            or item.source_scope != stored.source_scope):
            return False
        incoming_end, stored_end = cls._dense_utc(item.end_utc), cls._dense_utc(stored.end_utc)
        if incoming_end is None or stored_end is None:
            return incoming_end == stored_end
        return incoming_end <= stored_end

    def _write_stream(self, record: FetchedRecord, repo: HealthRepository, user: User) -> int:
        """将单条记录写入存储，返回写入条数。"""
        return self._write_stream_result(record, repo, user).written

    def _write_stream_result(
        self, record: FetchedRecord, repo: HealthRepository, user: User,
        *, prepared: _PreparedRecord | None = None, fetched_at: datetime | None = None,
        sleep_dates: list[str] | None = None,
        heart_rate_seen_until: dict[str, str] | None = None,
    ) -> _StreamWriteResult:
        """Write one response and retain its counts and sleep confirmation evidence."""
        if prepared is None:
            with ExitStack() as resources:
                return self._write_stream_result(
                    record, repo, user, prepared=self._prepare_record(record, repo, user, resources), fetched_at=fetched_at,
                    sleep_dates=sleep_dates, heart_rate_seen_until=heart_rate_seen_until,
                )
        stream = record.raw.stream
        payload = record.raw.payload
        parser = ZeppParser()
        written = 0
        parsed = 0
        # Update the caller's evidence as each write succeeds. A later parse
        # failure must still identify the sleep this response already replaced.
        sleep_dates = [] if sleep_dates is None else sleep_dates
        heart_rate_seen_until = {} if heart_rate_seen_until is None else heart_rate_seen_until

        if stream == "profile":
            from vitalis.adapters.zepp.parsers.identity import profile
            from vitalis.adapters.persistence.source_snapshots import save_source_snapshot
            data = profile(payload)
            if data:
                parsed = 1
                written = save_source_snapshot(repo, user.id, "profile", data)
        elif stream == "sleep":
            # Preserve each source before the legacy daily projection selects
            # one record. Two devices on the same date must not erase each other.
            save_source = getattr(repo, "save_band_source", None)
            if callable(save_source):
                for item in parser._band_items(payload):
                    single = {"data": {"items": [item]}}
                    item_sleeps, item_activities = parser.parse_band(single, timezone_name=getattr(self.fetcher, "timezone_name", None))
                    for kind, records in (("sleep", item_sleeps), ("activity", item_activities)):
                        for day, value in records.items():
                            value.user_id = user.id
                            data = value.model_dump(mode="json")
                            if kind == "activity":
                                from vitalis.adapters.zepp.parsers.activity import band_activity
                                data["band_activity"] = band_activity(item, parser._base64_summary(item) or {})
                            written += save_source(user.id, day, kind, data)
                    for day, naps in parser.parse_band_naps(single, timezone_name=getattr(self.fetcher, "timezone_name", None)).items():
                        scope, device_id = parser._band_provenance(item, parser._base64_summary(item) or {}, sleep=True)
                        written += save_source(user.id, day, "naps", {"source": "zepp", "source_scope": scope,
                            "device_id": device_id, "naps": [n.model_dump(mode="json") for n in naps]})
            sleeps, activities = parser.parse_band(payload, timezone_name=getattr(self.fetcher, "timezone_name", None))
            nap_days = parser.parse_band_naps(payload, timezone_name=getattr(self.fetcher, "timezone_name", None))
            for day, naps in nap_days.items():
                save_naps = getattr(repo, "save_naps", None)
                if callable(save_naps):
                    written += save_naps(user.id, day, naps)
            for day, sleep in sleeps.items():
                sleep.user_id = user.id
                daily = NormalizedDaily(user_id=user.id, date=day, sleep=sleep)
                repo.save_daily(daily)
                written += 1
                sleep_dates.append(day.isoformat())
            # band_data 中同时也含 activity
            for day, act in activities.items():
                act.user_id = user.id
                repo.save_daily(NormalizedDaily(user_id=user.id, date=day, activity=act))
                written += 1
            heart_rate = parser.parse_band_heart_rate(
                payload, timezone_name=getattr(self.fetcher, "timezone_name", None),
            )
            parsed = len(sleeps) + len(activities) + len(heart_rate) + len(nap_days)
            for sample in heart_rate:
                sample.user_id = user.id
            written += repo.save_metric_samples(heart_rate)
            for sample in heart_rate:
                day = local_day(sample.timestamp, getattr(self.fetcher, "timezone_name", None)).isoformat()
                observed = sample.timestamp.astimezone(timezone.utc).isoformat()
                heart_rate_seen_until[day] = max(heart_rate_seen_until.get(day, ""), observed)

        elif stream == "workouts":
            parts = record.raw.source_key.split(":", 2)
            sport_hint = parts[1] if len(parts) >= 2 else ""
            workouts = [
                workout
                for workout in parser.parse_sport_history(payload, sport_hint=sport_hint)
                if workout.workout_id
            ]
            unique = {
                (workout.source, workout.workout_id): workout
                for workout in workouts
            }
            parsed = len(unique)
            affected_days = set()
            for workout in unique.values():
                workout.user_id = user.id
                affected_days.update(repo.save_workout(workout))
                written += 1
            if self._defer_workout_rebuild:
                self._deferred_workout_days.update(affected_days)
            else:
                written += repo.rebuild_training_days(user.id, affected_days)

        elif stream == "workout_detail":
            workout_id, context = self._workout_detail_inputs(record, repo, user)
            if context != prepared.context:
                raise ValueError("workout summary changed during detail preparation")
            result = prepared.detail_result
            assert result is not None
            if result.status == "unrecognized" or result.detail is None:
                return _StreamWriteResult(0, 0)
            detail = result.detail
            parsed = int(bool(workout_id))
            if prepared.spool is not None:
                from vitalis.adapters.persistence.workout_detail_writer import write_streamed_workout_detail

                written, _ = write_streamed_workout_detail(
                    repo, user.id, workout_id,
                    detail.model_dump(mode="json", exclude={"samples"}),
                    prepared.spool, source="zepp", fetched_at=fetched_at, staged_digest=prepared.digest,
                )
            else:
                written = int(bool(workout_id) and repo.save_workout_detail(
                    user.id,
                    workout_id,
                    detail.model_dump(mode="json", exclude={"samples"}),
                    samples=detail.samples,
                    source="zepp", fetched_at=fetched_at,
                ))

        elif stream in {"heart_rate", "hrv"}:
            samples = prepared.samples
            parsed = len(samples)
            for sample in samples:
                sample.user_id = user.id
            written = repo.save_metric_samples(samples)

        elif stream == "daily_summary":
            # Store vendor daily metrics independently from computed Vitalis scores.
            metrics = parser.parse_daily_metrics(payload, timezone_name=getattr(self.fetcher, "timezone_name", None), source_key=record.raw.source_key)
            for metric in metrics:
                metric.user_id = user.id
            readiness_revisions = parser.parse_readiness_revisions(payload, timezone_name=getattr(self.fetcher, "timezone_name", None))
            readiness_metrics = [m for m in metrics if m.revision_at is not None or (m.source_field in {
                "rdnsScore", "watchScore", "readinessScore", "readiness", "phyScore", "mentScore", "hrvScore", "rhrScore", "skinTempScore", "ahiScore", "afibScore",
                "skinTempCalibrated", "skinTempBaseLine", "sleepHRV", "sleepRHR", "hrvBaseline", "rhrBaseline",
            } and readiness_revisions)]
            written += repo.save_daily_metrics([m for m in metrics if m not in readiness_metrics])
            charge_samples = parser.parse_charge_samples(payload)
            for sample in charge_samples:
                sample.user_id = user.id
            written += repo.save_metric_samples(charge_samples)
            readiness_samples = parser.parse_readiness_samples(payload, timezone_name=getattr(self.fetcher, "timezone_name", None))
            parsed = len(metrics) + len(charge_samples) + len(readiness_samples)
            for sample in readiness_samples:
                sample.user_id = user.id
            replace_readiness = getattr(repo, "replace_readiness", None)
            if callable(replace_readiness) and readiness_revisions:
                written += replace_readiness(user.id, readiness_revisions, readiness_metrics, readiness_samples,
                    timezone_name=getattr(self.fetcher, "timezone_name", None) or "UTC")
                parsed += len(readiness_revisions)
            else:
                written += repo.save_daily_metrics(readiness_metrics)
                written += repo.save_metric_samples(readiness_samples)

        elif stream == "wellness":
            metrics, samples = prepared.metrics, prepared.samples
            if record.raw.source_key.startswith("wellness:all_day_stress:"):
                metrics = [
                    metric for metric in metrics
                    if record.raw.start_utc
                    <= datetime.combine(
                        metric.date, datetime.min.time(), tzinfo=timezone.utc
                    )
                    < record.raw.end_utc
                ]
            elif record.raw.source_key.startswith("wellness:exertion:"):
                metrics = [metric for metric in metrics if metric.observed_at is not None
                    and record.raw.start_utc <= metric.observed_at < record.raw.end_utc]
            samples = [
                sample for sample in samples
                if record.raw.start_utc <= sample.timestamp < record.raw.end_utc
            ]
            parsed = len(metrics) + len(samples)
            for metric in metrics:
                metric.user_id = user.id
            for sample in samples:
                sample.user_id = user.id
            if record.raw.source_key.startswith("wellness:pai:"):
                from vitalis.adapters.persistence.pai_revisions import replace_pai

                revisions = parser.latest_pai_records(payload, getattr(self.fetcher, "timezone_name", None))
                parsed += len(revisions)
                written = replace_pai(repo, user.id, revisions, metrics)
            else:
                written = repo.save_daily_metrics(metrics)
            written += repo.save_metric_samples(samples)

        elif stream == "dense_files":
            index_stream = self._dense_index_stream(record)
            files = parser.parse_dense_file_index(payload, index_stream)
            parsed = len(files)
            for item in files:
                item.user_id = user.id
            grouped: dict[tuple[str, str], list] = {}
            for item in files:
                grouped.setdefault((item.file_type, item.file_id), []).append(item)
            written = 0
            ordered_groups = sorted(
                grouped.items(),
                key=lambda item: max(
                    (file.start_utc or datetime.min.replace(tzinfo=timezone.utc))
                    for file in item[1]
                ),
                reverse=True,
            )
            for (file_type, file_id), indexed_files in ordered_groups:
                existing = repo.dense_data_file_group(
                    user.id, index_stream, file_id, source="zepp"
                )
                if indexed_files and all(
                    any(row.parse_status in {"decoded", "no_data"}
                        and self._dense_index_covered(item, row) for row in existing)
                    for item in indexed_files
                ):
                    continue
                # An index can grow under the same file ID and start/device key.
                # Persist that new range as pending, without erasing decoded
                # status for an identical (or narrower) response on another day.
                updates = []
                for item in indexed_files:
                    previous = next((row for row in existing if
                        self._dense_start_identity(item) == self._dense_start_identity(row)
                        and (item.device_id or "") == (row.device_id or "")), None)
                    if previous is not None and self._dense_index_covered(item, previous):
                        continue
                    if (previous is not None and previous.end_utc is not None
                        and item.end_utc is not None
                        and previous.file_type == item.file_type
                        and previous.source_scope == item.source_scope):
                        item = item.model_copy(update={"end_utc": max(
                            self._dense_utc(item.end_utc), self._dense_utc(previous.end_utc)
                        )})
                    updates.append(item)
                if self._dense_archives_remaining <= 0:
                    written += repo.save_dense_data_files(updates)
                    continue
                mapping_files = {
                    (row.start_utc, row.device_id): DenseDataFile(
                        user_id=row.user_id,
                        source=row.source,
                        stream=row.stream,
                        file_id=row.file_id,
                        file_type=row.file_type,
                        date=row.date,
                        start_utc=(
                            row.start_utc.replace(tzinfo=timezone.utc)
                            if row.start_utc else None
                        ),
                        end_utc=(
                            row.end_utc.replace(tzinfo=timezone.utc)
                            if row.end_utc else None
                        ),
                        source_scope=row.source_scope,
                        device_id=row.device_id,
                        parse_status=row.parse_status,
                        sample_count=row.sample_count,
                    )
                    for row in existing
                }
                for item in indexed_files:
                    start_key = (
                        item.start_utc.astimezone(timezone.utc).replace(tzinfo=None)
                        if item.start_utc and item.start_utc.tzinfo
                        else item.start_utc
                    )
                    mapping_files[(start_key, item.device_id or "")] = item
                try:
                    archive = self.fetcher.fetch_dense_file_archive(file_type, file_id)
                except ZeppAuthError as exc:
                    raise DenseArchiveFetchError(
                        str(exc), kind=exc.kind, needs_reauth=exc.needs_reauth
                    ) from exc
                self._dense_archives_remaining -= 1
                decoded = self._decode_dense_archive(
                    archive, list(mapping_files.values()), file_type,
                    getattr(self.fetcher, "timezone_name", None),
                    self._dense_device_aliases(repo, user.id) if file_type == "ACTIVE_ORIGIN_DATA" else None,
                )
                for sample in decoded.samples:
                    sample.user_id = user.id
                # A multi-day backfill can contain millions of samples. Persist and
                # release each archive instead of retaining the whole window in RAM.
                written += repo.save_dense_data_files(decoded.files)
                written += repo.save_metric_samples(decoded.samples)

        return _StreamWriteResult(written, parsed, sorted(sleep_dates), heart_rate_seen_until)

    def _stream_failure_report(
        self,
        stream: str,
        error: Exception,
        repo: HealthRepository | None,
        user: User,
    ) -> StreamReport:
        if isinstance(error, PartialFetchError):
            report = self._persist_records(stream, error.records, repo, user)
            report.status = "failed"
            report.capability = "unavailable"
            report.needs_reauth = error.needs_reauth
            report.message = str(error)
            report.fetch_status = "failed"
            report.error_kind = error.kind
            return report
        return self._failure_report(stream, error)

    def _failure_report(self, stream: str, error: Exception) -> StreamReport:
        msg = str(error)
        needs_reauth = isinstance(error, ZeppAuthError) and error.needs_reauth
        return StreamReport(
            stream=stream,
            status="failed",
            records_written=0,
            raw_records=0,
            capability="unavailable",
            needs_reauth=needs_reauth,
            message=msg,
            diagnostic_stream=stream,
            fetch_status="failed",
            fetched_at=datetime.now(timezone.utc),
            error_kind=self._error_kind(error, "fetch"),
        )

    def _unavailable_report(self, stream: str, error: Exception) -> StreamReport:
        return StreamReport(
            stream=stream,
            status="unavailable",
            records_written=0,
            raw_records=0,
            capability="unavailable",
            message=str(error),
            diagnostic_stream=stream,
            fetch_status="unavailable",
            fetched_at=datetime.now(timezone.utc),
            error_kind="not_available",
        )

    @staticmethod
    def _aggregate_stage(statuses: list[str]) -> str:
        for status in ("failed", "unrecognized", "success", "no_change", "retained_raw", "empty", "not_run", "never"):
            if status in statuses:
                return status
        return "never"

    @staticmethod
    def _diagnostic_stream(record: FetchedRecord) -> str:
        if record.raw.stream == "wellness":
            parts = record.raw.source_key.split(":")
            if len(parts) > 1 and parts[1]:
                if parts[1] == "spo2":
                    subtype = parts[-1] if parts else ""
                    if subtype == "odi":
                        return "wellness/spo2_odi"
                    if subtype == "osa_event":
                        return "wellness/spo2_osa"
                    return "wellness/spo2_point"
                return f"wellness/{parts[1]}"
        if record.raw.stream == "heart_rate":
            return "heart_rate/minute_endpoint"
        if record.raw.stream == "dense_files":
            if record.raw.source_key.startswith("file_info:active_origin_data:"):
                return "activity/raw_file"
            if "second_heart_rate" in record.raw.source_key:
                return "heart_rate/dense_file"
        return record.raw.stream

    @staticmethod
    def _error_kind(error: Exception, stage: str) -> str:
        if isinstance(error, ZeppAuthError):
            return error.kind
        return "unrecognized_payload" if stage == "parse" else "unknown"

    def _save_stream_health(
        self,
        repo: HealthRepository | None,
        user: User,
        reports: list[StreamReport],
    ) -> None:
        if repo is None:
            return
        flattened = []
        for report in reports:
            flattened.extend(report.diagnostics)
            # Aggregate states are saved last so same-named child responses do
            # not overwrite the stream-level result.
            flattened.append(report)
        for report in flattened:
            stream = report.diagnostic_stream or report.stream
            repo.save_sync_stream_state(
                user.id,
                stream,
                fetch_status=report.fetch_status,
                parse_status=report.parse_status,
                write_status=report.write_status,
                fetched_at=report.fetched_at,
                parsed_at=report.parsed_at,
                written_at=report.written_at,
                raw_records=report.raw_records,
                records_written=report.records_written,
                error_kind=report.error_kind,
                message=report.message,
            )
