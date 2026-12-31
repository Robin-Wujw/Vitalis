"""Scheduled durable synchronization and profile jobs."""

import logging
import os
from dataclasses import dataclass
from pathlib import Path
import socket
import time
from datetime import date, datetime, timedelta, timezone

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

# The dispatcher and workout poll start on separate threads. Finish loading
# Zepp's package resources on the main thread before either job can run.
from vitalis.adapters.zepp.workout_poll import poll_strength
from vitalis.config import settings
from vitalis.application.delivery_policy import EVENING_SCHEDULE

log = logging.getLogger("vitalis.scheduler")

# The evening report is a cron job; the morning follows the wake window below.
EVENING_REPORT_SYNC_DAYS = 1
CATCH_UP_GRACE = timedelta(minutes=2)
MORNING_PROBE_TRIGGER = "morning_probe"
MORNING_REPORT_SYNC_DAYS = 2
READINESS_PROBE_TRIGGER = "readiness_probe"
SLOW_PROBE_INTERVAL = timedelta(minutes=30)
MAX_STABILITY_PROBES = 2
STABLE_READINESS_INTERVAL = timedelta(minutes=10)
MAX_FAST_READINESS_READS = 30
MORNING_WAKE_CHECK_SECONDS = 60
# Off-peak shadow batch: after the nightly sync, before the earliest wake window.
SHADOW_BATCH_TIME = (3, 30)
_ACTIVE_SYNC_STATES = {"queued", "running", "retry_wait"}
# The 30 s heartbeat logs memory every 20 beats, about every 10 minutes.
HEARTBEATS_PER_MEMORY_LOG = 20
_heartbeats = 0


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _memory_text() -> str:
    """This process's RSS/swap and its cgroup usage against memory.high, for logs."""
    fields: dict[str, int] = {}
    try:
        with open("/proc/self/status", encoding="ascii") as handle:
            for line in handle:
                key, _, value = line.partition(":")
                if key in {"VmRSS", "VmSwap"}:
                    fields[key] = int(value.split()[0]) // 1024
    except (OSError, ValueError, IndexError):
        return "memory=unavailable"
    text = f"rss={fields.get('VmRSS', '?')}MB swap={fields.get('VmSwap', '?')}MB"
    try:
        with open("/proc/self/cgroup", encoding="ascii") as handle:
            path = next(line for line in handle if line.startswith("0::"))[3:].strip()
        base = Path("/sys/fs/cgroup") / path.lstrip("/")
        current = int((base / "memory.current").read_text()) // 2**20
        high = (base / "memory.high").read_text().strip()
        events = dict(
            line.split() for line in (base / "memory.events").read_text().splitlines()
        )
        high_text = high if high == "max" else f"{int(high) // 2**20}MB"
        text += f" cgroup={current}MB high={high_text} high_events={events.get('high', '0')}"
    except (OSError, ValueError, StopIteration):
        pass
    return text


def _release_memory() -> None:
    """Hand memory freed by an analysis back to the OS so a long-lived worker stays small."""
    import gc

    gc.collect()
    try:
        import ctypes

        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass


def _notify_systemd(message: str) -> bool:
    """Send one sd_notify datagram when systemd supervises this process."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address or not hasattr(socket, "AF_UNIX"):
        return False
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
            notify.connect(address)
            notify.sendall(message.encode("ascii"))
    except OSError:
        log.warning("systemd notify failed: %s", message)
        return False
    return True


def _get_authorized_users() -> set[str]:
    from sqlalchemy import select

    from vitalis.adapters.persistence import session_scope
    from vitalis.adapters.persistence.models import (
        AuthToken as OrmAuthToken,
    )
    from vitalis.adapters.persistence.models import (
        SourceAccount as OrmSourceAccount,
    )
    from vitalis.adapters.persistence.models import (
        User as OrmUser,
    )

    statement = (
        select(OrmSourceAccount.user_id)
        .join(
            OrmAuthToken,
            OrmAuthToken.source_account_id == OrmSourceAccount.id,
        )
        .join(OrmUser, OrmUser.id == OrmSourceAccount.user_id)
        .where(
            OrmSourceAccount.source == "zepp",
            OrmSourceAccount.status == "active",
            OrmSourceAccount.revoked_at.is_(None),
            OrmAuthToken.access_token.is_not(None),
            OrmAuthToken.access_token != "",
        )
        .distinct()
    )
    with session_scope() as db:
        return set(db.execute(statement).scalars())


def _create_attempt(
    user_id: str,
    days: int,
    trigger: str,
    *,
    trigger_ref: str | None = None,
    repository=None,
    sleep_only: bool = False,
    target_date: date | None = None,
):
    from vitalis.bootstrap import get_connector
    connector = get_connector("zepp")
    create = getattr(connector, "create_attempt", None)
    if create is None:
        return None
    kwargs = {
        "days": days,
        "trigger": trigger,
        "trigger_ref": trigger_ref or user_id,
    }
    if repository is not None:
        kwargs["repository"] = repository
    if sleep_only:
        kwargs["sleep_only"] = True
    if target_date is not None:
        from vitalis.adapters.zepp.fetcher import FetchWindow

        kwargs["window"] = FetchWindow.local_dates(
            target_date - timedelta(days=days - 1), target_date, settings.timezone,
        )
    return create(user_id, **kwargs)


def _sync_user(
    user_id: str,
    days: int,
    label: str,
    *,
    trigger_ref: str | None = None,
    repository=None,
    sleep_only: bool = False,
    target_date: date | None = None,
) -> str | None:
    """Create a ledger entry only; the dispatcher owns network execution."""
    if trigger_ref is None and repository is None and not sleep_only and target_date is None:
        attempt = _create_attempt(user_id, days, trigger=label)
    else:
        attempt = _create_attempt(
            user_id,
            days,
            trigger=label,
            trigger_ref=trigger_ref,
            repository=repository,
            sleep_only=sleep_only,
            target_date=target_date,
        )
    attempt_id = attempt.id if attempt is not None else None
    if label not in {MORNING_PROBE_TRIGGER, READINESS_PROBE_TRIGGER, "morning"}:
        log.info("%s queued: user=%s attempt=%s", label, user_id, attempt_id)
    return attempt_id


def nightly_sync_job() -> None:
    """Create the configured nightly attempts."""
    for user_id in _get_authorized_users():
        try:
            _sync_user(user_id, days=7, label="nightly")
        except Exception:
            log.exception("nightly sync enqueue failed: user=%s", user_id)
    dispatcher_job()


def _profile_push_job(period: str, sync_days: int) -> None:
    """Queue one scheduled sync whose terminal state creates the report job."""
    users = _get_authorized_users()
    log.info("%s report job started: users=%s sync_days=%s", period, len(users), sync_days)
    for user_id in users:
        try:
            _sync_user(user_id, days=sync_days, label=period)
        except Exception:
            log.exception("%s sync enqueue failed: user=%s", period, user_id)
    dispatcher_job()


def _morning_window(day: date) -> dict[str, datetime]:
    """Today's morning report times as aware UTC instants."""
    from vitalis.application.delivery_policy import scheduled_report_window

    window = scheduled_report_window(
        day, "morning", settings.timezone,
        morning_window=settings.morning_wake_window(),
    )
    return {
        key: datetime.fromisoformat(window[key].replace("Z", "+00:00"))
        for key in ("scheduled_for", "deadline_at")
    }


def morning_wake_job(now: datetime | None = None) -> int:
    """Wait for complete morning data throughout the report day, including after restart."""
    from zoneinfo import ZoneInfo

    current = now or _utc_now()
    today = current.astimezone(ZoneInfo(settings.timezone)).date()
    window = _morning_window(today)
    if not window["scheduled_for"] <= current < window["deadline_at"]:
        return 0
    queued = 0
    for user_id in sorted(_get_authorized_users()):
        try:
            queued += int(_morning_wake_step(
                user_id, today, current,
            ) is not None)
        except Exception:
            log.exception("morning wake step failed: user=%s", user_id)
    return queued


@dataclass(frozen=True)
class MorningCheck:
    reason: str | None
    settles_at: datetime | None
    checked_at: datetime | None
    data_until: datetime | None
    sleep: str
    readiness: str = "unchecked"
    band: str = "unknown"
    recheck_at: datetime | None = None

    def log_wait(self, action: str) -> None:
        log.info("morning waiting: sleep=%s readiness=%s band=%s next=%s",
                 self.sleep, self.readiness, self.band, action)


def _morning_confirmation(repo, user_id: str, today: date, now: datetime) -> MorningCheck:
    """Use the same latest-read evidence before starting sync and before sending."""
    from vitalis.application.delivery_policy import morning_sleep_has_ended, morning_wake_settles_at
    from vitalis.time import local_day_utc_bounds

    wake_time, sleep_minutes = repo.sleep_wake_summary(user_id, today)
    start, end = local_day_utc_bounds(today, settings.timezone)
    checked_at, data_until = repo.sleep_confirmation(user_id, start, end, now)
    params = {"timezone": settings.timezone, "morning_window": settings.morning_wake_window()}
    settles_at = morning_wake_settles_at(today, wake_time, sleep_minutes, **params)
    if settles_at is None or settles_at > now:
        return MorningCheck(None, settles_at, checked_at, data_until,
                            "no_candidate" if settles_at is None else "waiting_hour")
    if morning_sleep_has_ended(
        today, wake_time, sleep_minutes, data_until=data_until, checked_at=checked_at, **params,
    ):
        return MorningCheck("device_hour", settles_at, checked_at, data_until, "confirmed", band="covered")
    evidence = repo.wake_corroboration_status(
        user_id, today, timezone_name=settings.timezone, until=now,
        checked_at=checked_at, data_until=data_until,
    )
    reason = None
    if evidence.proof:
        reason = "stable_sleep_device" if evidence.proof.revision_scope == "device" else "stable_sleep"
    return MorningCheck(
        reason, settles_at, checked_at, data_until,
        evidence.sleep, evidence.readiness, evidence.band, evidence.recheck_at,
    )


def _morning_analysis_pending(repo, user_id: str, day: date) -> bool:
    return any(
        job.delivery_period == "morning" and job.status in {"queued", "running"}
        for job in repo.analysis_jobs_for_target(user_id, day)
    )


def _morning_wake_step(user_id: str, today: date, now: datetime) -> str | None:
    """Queue at most one read, using persisted attempts to pace retries."""
    from vitalis.adapters.persistence import HealthRepository, session_scope
    from vitalis.intelligence.sleep_completion import SETTLED_WAKE_MINUTES
    from vitalis.time import local_clock_at

    with session_scope() as db:
        repo = HealthRepository(db)
        delivery = repo.notification_delivery_for_key(user_id, today, "morning")
        if delivery is not None and (
            delivery.status != "deferred" or delivery.last_error not in {
                "sleep_incomplete", "stored_data_incomplete", "snapshot_unavailable",
            }
        ):
            return None
        attempts = repo.sync_attempts_for_trigger_prefix(user_id, "zepp", {
            "morning": f"morning:{today}:",
            MORNING_PROBE_TRIGGER: f"morning-probe:{today}:",
            READINESS_PROBE_TRIGGER: f"readiness-probe:{today}:",
        })
        if any(row.status in _ACTIVE_SYNC_STATES for row in attempts):
            return None
        syncs = [row for row in attempts if row.trigger == "morning"]
        probes = [row for row in attempts if row.trigger == MORNING_PROBE_TRIGGER]
        prefetches = [row for row in attempts if row.trigger == READINESS_PROBE_TRIGGER]
        current = now.astimezone(timezone.utc).replace(tzinfo=None)
        last = syncs[-1] if syncs else None
        retry_due = True
        waiting_for_sleep = delivery is not None and delivery.last_error == "sleep_incomplete"
        if last is not None:
            immediate_retry = len(syncs) == 1 and not last.records_written and last.status in {"failed", "cancelled"}
            retry_due = immediate_retry or current >= (last.finished_at or last.created_at) + SLOW_PROBE_INTERVAL
            if not retry_due and not waiting_for_sleep:
                return None
            if last.status == "succeeded" and _morning_analysis_pending(repo, user_id, today):
                return None

        check = _morning_confirmation(repo, user_id, today, now)
        checked_at, data_until = check.checked_at, check.data_until
        settles_at, recheck_at = check.settles_at, check.recheck_at
        if check.reason:
            if not retry_due:
                return None
            if (waiting_for_sleep and last is not None and last.status == "succeeded"
                    and checked_at is not None and now < checked_at + timedelta(minutes=5)):
                # Give a successful follow-up probe time to refresh the existing
                # delivery. An abandoned analysis must not block it indefinitely.
                return None
            # The usual two days cover yesterday and today. Include the rest of
            # the required week only if the workout ledger has an older gap.
            history = repo.training_history_coverage(
                user_id, today - timedelta(days=7), today - timedelta(days=MORNING_REPORT_SYNC_DAYS),
                now, timezone_name=settings.timezone,
            )
            days = MORNING_REPORT_SYNC_DAYS if history["status"] == "COMPLETE" else 8
            _sync_user(
                user_id, days=days, label="morning",
                trigger_ref=f"morning:{today}:{len(syncs) + 1}", repository=repo,
            )
            log.info("morning report sync queued: reason=%s probes=%s", check.reason, len(probes))
            return "morning"

        latest = probes[-1].created_at if probes else None
        fast_until = local_clock_at(today, settings.morning_wake_end, settings.timezone)
        slow = now >= fast_until or len(probes) >= settings.morning_wake_max_probes
        interval = SLOW_PROBE_INTERVAL if slow else timedelta(seconds=settings.morning_wake_poll_interval_seconds)
        settled = None if settles_at is None else settles_at.astimezone(timezone.utc).replace(tzinfo=None)
        confirm = settled is not None and settled <= current and (latest is None or latest < settled)
        if confirm or latest is None or current >= latest + interval:
            check.log_wait("band")
            _sync_user(
                user_id, days=1, label=MORNING_PROBE_TRIGGER,
                trigger_ref=f"morning-probe:{today}:{len(probes) + 1}",
                repository=repo, sleep_only=True,
            )
            return "probe"

        # Fetch the separate overnight metrics while the wake is settling. A
        # corrected wake gets its own read; repeated stale uploads are paced.
        if settles_at is None or checked_at is None or data_until is None:
            return None
        wake_at = settles_at - timedelta(minutes=SETTLED_WAKE_MINUTES)
        if not wake_at <= data_until <= checked_at <= now:
            return None
        prefix = f"readiness-probe:{today}:{wake_at:%H%M}:"
        reads = [row for row in prefetches if row.trigger_ref.startswith(prefix)]
        # Slow polling can otherwise delay each missing stability read by half
        # an hour. Count these separately across restarts and corrected wakes.
        # A failed or empty attempt must not borrow the previous sleep read.
        if (slow and reads and reads[-1].status == "succeeded"
                and recheck_at is not None and now >= recheck_at
                and probes[-1].status == "succeeded" and checked_at.replace(tzinfo=None) >= latest):
            extra_prefix = f"morning-probe:{today}:stable:"
            extras = sum(row.trigger_ref.startswith(extra_prefix) for row in probes)
            if extras < MAX_STABILITY_PROBES:
                check.log_wait("stable_repeat")
                _sync_user(
                    user_id, days=1, label=MORNING_PROBE_TRIGGER,
                    trigger_ref=f"{extra_prefix}{extras + 1}", repository=repo, sleep_only=True,
                )
                return "probe"
        # Account revisions and the band upload can advance independently.
        # Reuse persisted attempts across restarts and changes of wake time.
        fast_readiness = (
            check.sleep == "stable" and check.readiness in {"old_revision", "missing", "incomplete"}
            and len(prefetches) < MAX_FAST_READINESS_READS
            and probes[-1].status == "succeeded" and checked_at.replace(tzinfo=None) >= latest
            and (not reads or reads[-1].status == "succeeded")
        )
        retry_interval = timedelta(hours=1) if slow else SLOW_PROBE_INTERVAL
        if fast_readiness:
            retry_interval = STABLE_READINESS_INTERVAL
        if reads and (now < settles_at or current < reads[-1].created_at + retry_interval):
            return None
        if prefetches and current < prefetches[-1].created_at + timedelta(minutes=5):
            return None
        check.log_wait("readiness_fast" if fast_readiness else "readiness")
        _sync_user(user_id, days=1, label=READINESS_PROBE_TRIGGER,
                   trigger_ref=f"{prefix}{len(reads) + 1}", repository=repo)
        return "readiness_probe"


def evening_analysis_job() -> None:
    _profile_push_job("evening", sync_days=EVENING_REPORT_SYNC_DAYS)


def catch_up_scheduled_reports() -> int:
    """Queue a missed evening sync while its report is still deliverable.

    The scheduler keeps cron state in memory, so a worker that was frozen or
    restarted across the scheduled time would otherwise skip that report. Only the
    PushPlus delivery owner is caught up, since the missed report is what
    matters. A run counts once its scheduled sync or delivery intent exists;
    catch-up keeps the original report date across midnight until its deadline. The
    morning needs no catch-up: its wake window job resumes from stored state.
    """
    from zoneinfo import ZoneInfo

    from sqlalchemy import select

    from vitalis.adapters.persistence import session_scope
    from vitalis.adapters.persistence.models import NotificationDelivery, SyncAttempt
    from vitalis.application.delivery_policy import scheduled_report_window
    from vitalis.time import local_day_utc_bounds

    if not settings.push_user or not settings.pushplus_token:
        return 0
    now = _utc_now()
    zone = ZoneInfo(settings.timezone)
    today = now.astimezone(zone).date()
    queued = 0
    period = "evening"
    for target in (today - timedelta(days=1), today):
        window = scheduled_report_window(target, period, settings.timezone)
        scheduled = datetime.fromisoformat(window["scheduled_for"].replace("Z", "+00:00"))
        deadline = datetime.fromisoformat(window["deadline_at"].replace("Z", "+00:00"))
        if not scheduled + CATCH_UP_GRACE <= now < deadline:
            continue
        user_id = settings.push_user
        if user_id not in _get_authorized_users():
            return queued
        _, sync_end = local_day_utc_bounds(target, settings.timezone)
        with session_scope() as db:
            ran = db.execute(select(SyncAttempt.id).where(
                SyncAttempt.user_id == user_id,
                SyncAttempt.trigger == period,
                SyncAttempt.trigger_ref == user_id,
                SyncAttempt.created_at >= scheduled.replace(tzinfo=None),
                SyncAttempt.window_end == sync_end.replace(tzinfo=None),
            ).limit(1)).first() or db.execute(select(NotificationDelivery.id).where(
                NotificationDelivery.user_id == user_id,
                NotificationDelivery.target_date == target,
                NotificationDelivery.period == period,
            ).limit(1)).first()
        if ran:
            continue
        log.warning("%s report run was missed; catching up: user=%s", period, user_id)
        try:
            _sync_user(user_id, days=EVENING_REPORT_SYNC_DAYS, label=period, target_date=target)
            queued += 1
        except Exception:
            log.exception("%s catch-up enqueue failed: user=%s", period, user_id)
    return queued


def weekly_analysis_job() -> None:
    _profile_push_job("weekly", sync_days=8)


def monthly_analysis_job() -> None:
    _profile_push_job("monthly", sync_days=2)


def freshness_job(now: datetime | None = None) -> int:
    """Re-fetch a stale stream once; record a stream alert if it stays stale."""
    from vitalis.adapters.persistence import HealthRepository, session_scope
    from vitalis.application.data_freshness import freshness_actions
    from vitalis.bootstrap import get_health_query

    current = now or _utc_now()
    stored = 0
    for user_id in _get_authorized_users():
        try:
            status = get_health_query().data_status(user_id)
            with session_scope() as db:
                markers = HealthRepository(db).delivery_alert_markers(
                    user_id, ("freshness_refetch:", "stream_stale:"),
                )
            for action, event_key, payload in freshness_actions(status["streams"], markers, current):
                if action == "refetch":
                    payload = {**payload, "attempt_id": _sync_user(user_id, days=2, label="freshness")}
                with session_scope() as db:
                    HealthRepository(db).create_delivery_alert(
                        user_id, event_key=event_key, category="provider",
                        reason="stream_refetch_queued" if action == "refetch" else "stream_stale",
                        observed_at=current, payload=payload,
                        status="suppressed" if action == "refetch" else "pending",
                    )
                stored += 1
                log.warning(
                    "stream freshness: action=%s stream=%s age_s=%s",
                    action, payload["stream"], payload["age_seconds"],
                )
        except Exception:
            log.exception("freshness check failed: user=%s", user_id)
    if stored:
        dispatcher_job()
    return stored


RELOGIN_LINK_MINUTES = 24 * 60


def reauth_job(now: datetime | None = None) -> int:
    """Renew an expired Zepp credential, or send a phone re-login link once a day."""
    from vitalis.adapters.notifications import PushMessage, PushService
    from vitalis.adapters.persistence import HealthRepository, session_scope
    from vitalis.application.connection import ConnectionOperationError
    from vitalis.bootstrap import get_connection_service, get_zepp_login_adapter
    from vitalis.time import local_day

    current = now or _utc_now()
    handled = 0
    for user_id in _get_authorized_users():
        try:
            with session_scope() as db:
                repo = HealthRepository(db)
                attempts = repo.sync_attempts(user_id, source="zepp", limit=1)
                expired = bool(attempts) and attempts[0].status == "needs_reauth"
                token = repo.get_token(user_id, "zepp") if expired else None
                event_key = f"credential_expired:{local_day(current, settings.timezone).isoformat()}"
                notified = repo.delivery_alert(user_id, event_key) is not None
            if not expired:
                continue
            if token is not None and token.refresh_token:
                adapter = get_zepp_login_adapter()
                try:
                    attempt_id = get_connection_service().refresh_login(user_id, adapter)
                    log.info("zepp credential renewed: user=%s attempt=%s", user_id, attempt_id)
                    handled += 1
                    continue
                except ConnectionOperationError as exc:
                    if not exc.needs_reauth:
                        log.warning("Zepp renewal not confirmed; will check again on the next scheduled run")
                        continue
                    log.warning("Zepp renewal requires a new login")
                except Exception:
                    log.warning("Zepp renewal unavailable; keeping the current connection")
                    continue
                finally:
                    adapter.close()
            if notified or not settings.public_url:
                continue
            pairing = get_connection_service().create_pairing(user_id, ttl_minutes=RELOGIN_LINK_MINUTES)
            url = f"{settings.public_url}{pairing['login_url']}"
            PushService().push(PushMessage(
                title="Vitalis · Zepp 需要重新登录",
                body=(
                    "Zepp 登录已失效，同步暂停。请在 24 小时内用手机打开下面的链接，"
                    f"输入 Zepp 账号和密码重新连接：\n\n[重新登录 Zepp]({url})\n"
                ),
                user_id=user_id,
            ))
            with session_scope() as db:
                HealthRepository(db).create_delivery_alert(
                    user_id, event_key=event_key, category="provider",
                    reason="credential_expired", observed_at=current, status="pending",
                )
            log.warning("zepp re-login link sent: user=%s", user_id)
            handled += 1
        except Exception:
            log.exception("reauth check failed: user=%s", user_id)
    return handled


def shadow_batch_job(day: date | None = None) -> int:
    """Off-peak shadow analysis for the previous local day (never rendered)."""
    from vitalis.bootstrap import get_shadow_batch
    from vitalis.time import local_today

    target = day or local_today() - timedelta(days=1)
    batch = get_shadow_batch()
    done = 0
    for user_id in _get_authorized_users():
        try:
            batch.run(user_id, target)
            done += 1
        except Exception:
            log.exception("shadow batch failed: user=%s day=%s", user_id, target)
        finally:
            _release_memory()
    return done


def worker_heartbeat_job() -> None:
    """Record worker liveness independently of a potentially slow sync pass.

    Each written heartbeat also feeds the systemd watchdog, so a worker that
    stops making progress (for example frozen under memory.high) is restarted.
    """
    from vitalis.adapters.persistence import session_scope
    from vitalis.adapters.persistence.models import WorkerHeartbeat

    global _heartbeats
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with session_scope() as db:
        row = db.get(WorkerHeartbeat, "primary")
        if row is None:
            db.add(WorkerHeartbeat(name="primary", last_seen_at=now))
        else:
            row.last_seen_at = now
    _notify_systemd("WATCHDOG=1")
    if _heartbeats % HEARTBEATS_PER_MEMORY_LOG == 0:
        log.info("worker alive: %s", _memory_text())
    _heartbeats += 1


MAX_NOTIFICATION_ATTEMPTS = 3
NOTIFICATION_LEASE_SECONDS = 300


def _morning_snapshot_blocker(repo, user_id: str, day: date, payload: dict) -> str | None:
    """Check for new evidence between the analysis and the send lease."""
    sleep = repo.get_sleep(user_id, day)
    saved = (payload.get("features") or {}).get("sleep") or {}
    syncs = repo.sync_attempts_for_trigger_prefix(user_id, "zepp", {"morning": f"morning:{day}:"})
    if syncs and syncs[-1].status != "succeeded":
        return "stored_data_incomplete"
    if sleep is not None or syncs:
        if not sleep or (
            sleep.get("wake_time") != saved.get("wake_time")
            or sleep.get("sleep_duration") != saved.get("duration_minutes")
        ):
            return "sleep_incomplete"
        if not _morning_confirmation(repo, user_id, day, _utc_now()).reason:
            return "sleep_incomplete"
    return None


def drain_notification_deliveries(*, max_deliveries: int = 1) -> int:
    """Claim durable intents and complete sends; accepted rows are only polled."""
    from vitalis.adapters.daily_push import DailyPushDeliveryError, _provider_result
    from vitalis.adapters.persistence import HealthRepository, session_scope
    from vitalis.adapters.persistence.models import NotificationDelivery

    if not isinstance(max_deliveries, int) or max_deliveries < 1:
        raise ValueError("max_deliveries must be positive")
    drained = 0
    for _ in range(max_deliveries):
        with session_scope() as db:
            row = HealthRepository(db).claim_notification_delivery(
                lease_seconds=NOTIFICATION_LEASE_SECONDS,
                max_attempts=MAX_NOTIFICATION_ATTEMPTS,
            )
            if row is None:
                break
            delivery = {
                "id": row.id, "user_id": row.user_id,
                "analysis_run_id": row.analysis_run_id, "period": row.period,
                "target_date": row.target_date, "lease_token": row.lease_token,
                "send_attempt_id": row.send_attempt_id,
            }
        status = "failed"
        error = "render_failed"
        next_attempt_at = None
        render = {}
        provider = {}
        if (
            not settings.push_user or not settings.pushplus_token
            or settings.push_user != delivery["user_id"]
            or (delivery["period"] == "weekly" and not settings.weekly_report_enabled)
            or (delivery["period"] == "monthly" and not settings.monthly_report_enabled)
        ):
            status, error = "deferred", "delivery_disabled"
        else:
            try:
                with session_scope() as db:
                    repo = HealthRepository(db)
                    snapshot = repo.notification_delivery_snapshot(
                        delivery["id"], delivery["user_id"], delivery["analysis_run_id"],
                        delivery["lease_token"],
                    )
                    payload = dict(snapshot.payload) if snapshot is not None else None
                    blocked = None
                    if payload is not None and delivery["period"] == "morning":
                        blocked = _morning_snapshot_blocker(repo, delivery["user_id"], delivery["target_date"], payload)
                if payload is None or blocked:
                    status, error = "deferred", blocked or "snapshot_unavailable"
                else:
                    from vitalis.adapters import daily_push
                    if delivery["period"] in {"weekly", "monthly"}:
                        try:
                            service = daily_push.PushService(
                                pushplus_token=settings.pushplus_token,
                                pushplus_access_key=settings.pushplus_access_key,
                                send_attempt_id=delivery["send_attempt_id"],
                            )
                        except TypeError:
                            service = daily_push.PushService(pushplus_token=settings.pushplus_token)
                        result = (
                            service.push_weekly_profile(delivery["user_id"], payload)
                            if delivery["period"] == "weekly"
                            else service.push_monthly_profile(delivery["user_id"], payload)
                        )
                    else:
                        # Preserve the shared date, sleep, history, and plan-expiry
                        # gates while the scheduler remains the lease owner.
                        result = daily_push.deliver_daily_report(
                            delivery["user_id"], settings.pushplus_token, payload,
                            period=delivery["period"], target_date=delivery["target_date"],
                            scheduled_delivery=True, send_attempt_id=delivery["send_attempt_id"],
                        )
                    if result.get("status") == "deferred":
                        status, error = "deferred", result.get("reason", "render_failed")
                    else:
                        provider = _provider_result(result)
                        render = result.get("_render") or {}
                        status = provider["status"]
                        error = None if status in {"accepted", "delivered"} else (
                            "transport_ambiguous" if status == "uncertain" else "transport_rejected"
                        )
            except DailyPushDeliveryError as exc:
                status = "uncertain" if exc.ambiguous else "failed"
                error = "transport_ambiguous" if exc.ambiguous else "transport_rejected"
            except Exception:
                status, error = "failed", "render_failed"

        if status == "failed":
            with session_scope() as db:
                current = db.get(NotificationDelivery, delivery["id"])
                if current is not None and current.attempt_count < MAX_NOTIFICATION_ATTEMPTS:
                    next_attempt_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(
                        seconds=min(3600, 60 * (2 ** max(0, current.attempt_count - 1)))
                    )
        log.info(
            "notification delivery %s %s: status=%s reason=%s",
            delivery["period"], delivery["target_date"], status, error or "-",
        )
        next_poll_at = None
        if status == "accepted" and provider.get("provider_id") and getattr(settings, "pushplus_access_key", ""):
            next_poll_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(
                seconds=getattr(settings, "pushplus_query_interval_seconds", 60)
            )
        with session_scope() as db:
            HealthRepository(db).complete_notification_delivery(
                delivery["id"], delivery["lease_token"], status,
                error=error, next_attempt_at=next_attempt_at, next_poll_at=next_poll_at,
                provider_id=provider.get("provider_id"), provider_status=provider.get("provider_status"),
                template=render.get("template"), renderer_version=render.get("renderer_version"),
                content_sha256=render.get("content_sha256"), send_attempt_id=delivery["send_attempt_id"],
            )
        drained += 1
    return drained


def drain_notification_polls(*, max_polls: int = 1) -> int:
    """Query accepted PushPlus messages without ever re-POSTing them."""
    from vitalis.adapters.notifications import PushService
    from vitalis.adapters.persistence import HealthRepository, session_scope
    from vitalis.adapters.persistence.models import NotificationDelivery

    if not isinstance(max_polls, int) or max_polls < 1:
        raise ValueError("max_polls must be positive")
    if not settings.push_user or not settings.pushplus_token or not getattr(settings, "pushplus_access_key", ""):
        return 0
    drained = 0
    for _ in range(max_polls):
        with session_scope() as db:
            row = HealthRepository(db).claim_notification_poll(
                user_id=settings.push_user,
                lease_seconds=NOTIFICATION_LEASE_SECONDS,
                max_attempts=getattr(settings, "pushplus_query_max_attempts", MAX_NOTIFICATION_ATTEMPTS),
            )
            if row is None:
                break
            info = {
                "id": row.id, "token": row.lease_token, "provider_id": row.provider_id,
                "poll_attempt_id": row.poll_attempt_id,
            }
        result = PushService(
            pushplus_token=settings.pushplus_token,
            pushplus_access_key=getattr(settings, "pushplus_access_key", ""),
        ).query_pushplus(info["provider_id"], poll_attempt_id=info["poll_attempt_id"])
        status = result.get("status", "accepted")
        next_poll_at = None
        next_attempt_at = None
        if status == "accepted":
            next_poll_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(
                seconds=getattr(settings, "pushplus_query_interval_seconds", 60)
            )
        elif status == "failed":
            with session_scope() as db:
                current = db.get(NotificationDelivery, info["id"])
                if current is not None and current.attempt_count < MAX_NOTIFICATION_ATTEMPTS:
                    next_attempt_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(
                        seconds=min(3600, 60 * (2 ** max(0, current.attempt_count - 1)))
                    )
        with session_scope() as db:
            HealthRepository(db).complete_notification_delivery(
                info["id"], info["token"], status,
                error=("transport_ambiguous" if status == "uncertain" else None),
                next_attempt_at=next_attempt_at, next_poll_at=next_poll_at,
                provider_id=info["provider_id"], provider_status=result.get("provider_status"),
                poll_attempt_id=info["poll_attempt_id"],
            )
        drained += 1
    return drained


def reconcile_deferred_daily_reports() -> int:
    """Rearm a waiting report only when all required observations are available."""
    from vitalis.time import local_today

    if not settings.push_user or not settings.pushplus_token:
        return 0
    today = local_today()
    now = _utc_now()
    return sum(
        _reconcile_deferred_reports_for_day(target, now=now)
        for target in (today - timedelta(days=1), today)
    )


def _reconcile_deferred_reports_for_day(target: date, *, now: datetime) -> int:
    """Include yesterday's evening intent until its finite delivery deadline."""
    import hashlib

    from sqlalchemy import select

    from vitalis.adapters.persistence import HealthRepository, session_scope
    from vitalis.adapters.persistence.models import AnalysisJob, NotificationDelivery, User
    from vitalis.adapters.persistence.repositories import _current_analysis_config_digest
    from vitalis.application.delivery_policy import (
        has_same_day_facts,
        scheduled_report_window,
        stored_profile_is_usable,
    )
    from vitalis.application.jobs import create_analysis_job

    deadline = _morning_window(target)["deadline_at"]
    evening_window = scheduled_report_window(target, "evening", settings.timezone)
    evening_scheduled = datetime.fromisoformat(
        evening_window["scheduled_for"].replace("Z", "+00:00")
    )
    evening_deadline = datetime.fromisoformat(
        evening_window["deadline_at"].replace("Z", "+00:00")
    )
    periods = ["morning"]
    if evening_scheduled <= now < evening_deadline:
        periods.append("evening")
    changed = 0
    with session_scope() as db:
        repo = HealthRepository(db)
        owner = db.get(User, settings.push_user)
        if owner is None:
            return 0
        rows = db.execute(select(NotificationDelivery).where(
            NotificationDelivery.user_id == owner.id,
            NotificationDelivery.target_date == target,
            NotificationDelivery.period.in_(periods),
            NotificationDelivery.status == "deferred",
            NotificationDelivery.last_error.in_((
                "snapshot_unavailable",
                "sleep_incomplete",
                "stored_data_incomplete",
            )),
        ).order_by(NotificationDelivery.created_at).limit(2)).scalars().all()
        if not rows:
            return 0
        pending = ", ".join(f"{row.period}:{row.last_error}" for row in rows)
        if now >= deadline:
            changed += repo.expire_morning_deferred_notification_delivery(
                owner.id, target, now=now
            )
            if changed:
                log.info("deferred reports [%s]: morning expired at deadline", pending)
            rows = [row for row in rows if row.period != "morning"]
            if not rows:
                return changed
        snapshot = repo.latest_analysis_snapshot(owner.id, "daily", target)
        if snapshot is None:
            if all(row.period == "morning" for row in rows):
                # A retry updates the input revision after every batch. Its own
                # final analysis takes precedence over silent recovery work.
                syncs = repo.sync_attempts_for_trigger_prefix(owner.id, "zepp", {"morning": f"morning:{target}:"})
                if any(s.status in _ACTIVE_SYNC_STATES for s in syncs) or _morning_analysis_pending(repo, owner.id, target):
                    return changed
            material = (
                f"{owner.id}:{target}:{owner.analysis_input_revision}:"
                f"{_current_analysis_config_digest()}"
            )
            key = "daily-recovery:" + hashlib.sha256(material.encode()).hexdigest()
            if db.execute(select(AnalysisJob.id).where(
                AnalysisJob.user_id == owner.id,
                AnalysisJob.idempotency_key == key,
            )).first() is not None:
                return changed
            user_id = owner.id
        else:
            for row in rows:
                usable = (
                    stored_profile_is_usable(snapshot.payload, target, row.period)
                    and has_same_day_facts(snapshot.payload)
                )
                if row.period == "morning" and _morning_snapshot_blocker(repo, owner.id, target, snapshot.payload):
                    continue
                if usable:
                    changed += repo.rearm_unavailable_notification_deliveries(
                        owner.id, snapshot.analysis_run_id, target, period=row.period,
                    )
            if changed:
                log.info("deferred reports [%s]: %s intents updated", pending, changed)
            return changed
    create_analysis_job(user_id, target, key)
    log.info("deferred reports [%s]: recovery analysis queued", pending)
    return 1


def dispatcher_job() -> int:
    """Drain due sync, analysis, and delivery work in one worker-owned pass."""
    from vitalis.adapters.zepp.sync_coordinator import ZeppSyncCoordinator
    from vitalis.application.jobs import drain_analysis_jobs
    from vitalis.bootstrap import configure_analysis_jobs, get_connector

    configure_analysis_jobs()
    reconcile_deferred_daily_reports()
    started = time.monotonic()
    analysis_drained = drain_analysis_jobs(max_jobs=1)
    if analysis_drained:
        _release_memory()
        log.info(
            "analysis dispatcher drained jobs=%s seconds=%.1f %s",
            analysis_drained, time.monotonic() - started, _memory_text(),
        )
    notification_drained = drain_notification_deliveries(max_deliveries=1)
    poll_drained = drain_notification_polls(max_polls=1)
    if notification_drained or poll_drained:
        log.info(
            "notification dispatcher drained sends=%s polls=%s",
            notification_drained, poll_drained,
        )
    coordinator = ZeppSyncCoordinator(
        connector=get_connector("zepp"),
        lease_seconds=getattr(settings, "sync_lease_seconds", 120),
        attempt_lease_seconds=getattr(settings, "sync_attempt_lease_seconds", 300),
    )
    drained = 0
    # A bounded, fair pass prevents one backlog from monopolizing the worker.
    for _ in range(max(1, settings.sync_dispatcher_batch_chunks)):
        report = coordinator.drain_once()
        if report is None:
            break
        drained += 1
    if drained:
        log.info("sync dispatcher drained chunks=%s", drained)
    return drained + analysis_drained + notification_drained + poll_drained


def workout_poll_job() -> None:
    from vitalis.bootstrap import get_connector, get_xunji_review

    try:
        count = poll_strength(get_xunji_review(), get_connector("zepp"), _utc_now())
        log.info("Zepp strength poll complete, queued=%d", count)
    except Exception as exc:
        log.warning("Zepp strength poll unavailable type=%s", type(exc).__name__)


def xunji_review_job() -> None:
    """Run separately from delivery. Never write to either training source."""
    from vitalis.application.xunji import XunjiError
    from vitalis.bootstrap import get_xunji_review
    from vitalis.time import local_today

    try:
        review = get_xunji_review()
        today = local_today()
        review.prepare(today)
        if settings.xunji_auto_refresh:
            review.prepare(today - timedelta(days=1))
    except XunjiError as exc:
        log.warning("Xunji comparison unavailable status=%s", exc.status)


def start_scheduler() -> BackgroundScheduler:
    scheduler = BackgroundScheduler(timezone=settings.timezone)
    if settings.xunji_file and not settings.zepp_mock:
        if settings.xunji_auto_refresh:
            scheduler.add_job(workout_poll_job, IntervalTrigger(minutes=5, timezone=settings.timezone),
                              id="workout_poll", max_instances=1, coalesce=True, next_run_time=_utc_now())
        scheduler.add_job(xunji_review_job, IntervalTrigger(minutes=1 if settings.xunji_auto_refresh else 5,
                                                           timezone=settings.timezone),
                          id="xunji_review", max_instances=1, coalesce=True)
    scheduler.add_job(
        nightly_sync_job,
        CronTrigger(
            hour=settings.sync_cron_hour, minute=settings.sync_cron_minute,
            timezone=settings.timezone,
        ),
        id="nightly_sync", misfire_grace_time=3600,
        max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        evening_analysis_job,
        CronTrigger(hour=EVENING_SCHEDULE.hour, minute=EVENING_SCHEDULE.minute, timezone=settings.timezone),
        id="evening_analysis", misfire_grace_time=1800,
        max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        catch_up_scheduled_reports,
        IntervalTrigger(minutes=5, timezone=settings.timezone),
        id="report_catch_up", misfire_grace_time=60,
        max_instances=1, coalesce=True,
        next_run_time=datetime.now(timezone.utc),
    )
    scheduler.add_job(
        morning_wake_job,
        IntervalTrigger(seconds=MORNING_WAKE_CHECK_SECONDS, timezone=settings.timezone),
        id="morning_wake", misfire_grace_time=60,
        max_instances=1, coalesce=True,
        next_run_time=datetime.now(timezone.utc),
    )
    if settings.weekly_report_enabled:
        scheduler.add_job(
            weekly_analysis_job,
            CronTrigger(
                day_of_week="mon",
                hour=settings.weekly_report_hour,
                minute=settings.weekly_report_minute,
                timezone=settings.timezone,
            ),
            id="weekly_analysis", misfire_grace_time=3600,
            max_instances=1, coalesce=True,
        )
    if settings.monthly_report_enabled:
        scheduler.add_job(
            monthly_analysis_job,
            CronTrigger(
                day=1,
                hour=settings.monthly_report_hour,
                minute=settings.monthly_report_minute,
                timezone=settings.timezone,
            ),
            id="monthly_analysis", misfire_grace_time=3600,
            max_instances=1, coalesce=True,
        )
    scheduler.add_job(
        dispatcher_job,
        IntervalTrigger(
            seconds=max(1, settings.sync_dispatcher_interval_seconds),
            timezone=settings.timezone,
        ),
        id="sync_dispatcher", misfire_grace_time=60,
        max_instances=1, coalesce=True,
        next_run_time=datetime.now(timezone.utc),
    )
    scheduler.add_job(
        freshness_job,
        IntervalTrigger(minutes=30, timezone=settings.timezone),
        id="stream_freshness", misfire_grace_time=600,
        max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        reauth_job,
        IntervalTrigger(hours=1, timezone=settings.timezone),
        id="zepp_reauth", misfire_grace_time=600,
        max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        shadow_batch_job,
        CronTrigger(hour=SHADOW_BATCH_TIME[0], minute=SHADOW_BATCH_TIME[1], timezone=settings.timezone),
        id="shadow_batch", misfire_grace_time=3600,
        max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        worker_heartbeat_job,
        IntervalTrigger(seconds=30, timezone=settings.timezone),
        id="worker_heartbeat", misfire_grace_time=60,
        max_instances=1, coalesce=True,
        next_run_time=datetime.now(timezone.utc),
    )
    scheduler.start()
    log.info(
        "scheduler started: nightly %02d:%02d, dispatcher every %ss, timezone=%s",
        settings.sync_cron_hour, settings.sync_cron_minute,
        settings.sync_dispatcher_interval_seconds, settings.timezone,
    )
    return scheduler
