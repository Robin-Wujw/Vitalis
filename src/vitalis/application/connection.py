"""Grouped source-connection use cases.

The service owns connection state transitions and transaction boundaries.  Vendor
providers perform parsing and network work; persistence adapters implement the
small repository operations exposed by ``application.ports``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import secrets
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .connection_progress import INITIAL_SYNC_DAYS, MAX_SYNC_DAYS, connection_progress, iso_utc, utc
from .zepp_devices import (
    DEVICE_LIFETIME, DEVICE_PREFIX, INVITE_PREFIX, connection_state, session_key, sync_summary,
)
from .ports import (
    BrowserLinkClaim,
    CredentialInput,
    CredentialProvider,
    PairingClaim,
    SourceAccountRepository,
    SourceClaim,
    SourceSyncCreator,
    UnitOfWorkPort,
)


class ConnectionOperationError(RuntimeError):
    """Safe application error with a stable vendor-independent classification."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "unknown",
        needs_reauth: bool = False,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = "auth" if needs_reauth else kind
        self.needs_reauth = self.kind == "auth"
        self.retry_after = retry_after

    @property
    def http_status(self) -> int:
        """One classification shared by OAuth, pairing, and token import."""
        if self.retry_after is not None or self.kind == "rate_limited":
            return 429
        return {
            "auth": 401, "revoked": 401, "identity_conflict": 409,
            "conflict": 409, "busy": 409, "not_found": 404, "expired": 410,
            "network": 503, "service": 503, "timeout": 504,
            "vendor_response": 502, "invalid_request": 400,
        }.get(self.kind, 500)


class PairingRateLimited(ConnectionOperationError):
    """The one-time pairing code has exhausted its bounded attempt window."""


class PairingBusy(ConnectionOperationError):
    """Another request currently owns the pairing processing lease."""


class SourceConnectionConflict(ConnectionOperationError):
    """A user, account, credential generation, or one-time claim changed."""


@dataclass(frozen=True)
class PairingStatus:
    user_id: str
    status: str
    message: str
    expires_at: datetime
    sync_attempt_id: str | None
    sync_status: str | None
    state: str = "waiting"
    sync_days: int = INITIAL_SYNC_DAYS
    progress: dict | None = None
    sync: dict | None = None
    server_time: datetime | None = None


@dataclass(frozen=True)
class ConnectionStatus:
    user_id: str
    authorized: bool
    source_account_status: str | None
    source_user_id: str | None = None
    region_host: str | None = None
    scope: str | None = None
    expires_at: datetime | None = None
    expired: bool = False
    connection_status: str = "disconnected"
    needs_login: bool = True
    connection_message: str = ""
    last_verified_at: datetime | None = None
    last_sync_at: datetime | None = None
    sync_attempt_id: str | None = None
    sync_status: str | None = None
    progress: dict | None = None

    def as_dict(self) -> dict:
        return {
            "user_id": self.user_id,
            "authorized": self.authorized,
            "connection_status": self.connection_status,
            "source_account_status": self.source_account_status,
            "needs_login": self.needs_login,
            "state": self.progress["state"] if self.progress else self.connection_status,
            "progress": self.progress,
            **({
                "source_user_id": self.source_user_id,
                "region_host": self.region_host,
                "scope": self.scope,
                "expires_at": self.expires_at.isoformat() if self.expires_at else None,
                "expired": self.expired,
                "connection_message": self.connection_message,
                "last_verified_at": iso_utc(self.last_verified_at),
                "last_sync_at": iso_utc(self.last_sync_at),
                "sync_attempt_id": self.sync_attempt_id,
                "sync_status": self.sync_status,
                "attempt_status": self.sync_status,
            } if self.authorized else {
                "detail": (
                    "Zepp 数据源账号已撤销，请重新配对"
                    if self.source_account_status == "revoked"
                    else "尚未连接 Zepp，请打开登录配对页"
                ),
            }),
        }


class ConnectionService:
    """Coordinate one vendor connection without importing concrete adapters."""

    def __init__(
        self,
        unit_of_work_factory: Callable[[], UnitOfWorkPort],
        provider: CredentialProvider,
        *,
        sync_creator: SourceSyncCreator | None = None,
        pairing_ttl_minutes: int = 10,
        pairing_processing_lease_seconds: int = 120,
        pairing_rate_limit_attempts: int = 12,
        pairing_rate_limit_window_seconds: int = 60,
        timezone_name: str = "UTC",
        now_factory: Callable[[], datetime] | None = None,
    ) -> None:
        self._unit_of_work_factory = unit_of_work_factory
        self.provider = provider
        self.sync_creator = sync_creator
        self.pairing_ttl_minutes = pairing_ttl_minutes
        self.pairing_processing_lease_seconds = pairing_processing_lease_seconds
        self.pairing_rate_limit_attempts = pairing_rate_limit_attempts
        self.pairing_rate_limit_window_seconds = pairing_rate_limit_window_seconds
        self._zone = ZoneInfo(timezone_name)
        self._now = now_factory or (lambda: datetime.now(timezone.utc))

    @property
    def source(self) -> str:
        return getattr(self.provider, "source", "zepp")

    def _claim_source(self, user_id: str) -> SourceClaim:
        with self._unit_of_work_factory() as unit_of_work:
            claim = unit_of_work.repository.claim_source_account(user_id, self.source)
            unit_of_work.commit()
        return claim

    def _ensure_vendor_identity_available(
        self, user_id: str, credentials: CredentialInput | Any
    ) -> None:
        vendor_user_id = getattr(credentials, "vendor_user_id", None)
        if vendor_user_id is None:
            vendor_user_id = getattr(credentials, "source_user_id", "")
        vendor_user_id = vendor_user_id or ""
        with self._unit_of_work_factory() as unit_of_work:
            if unit_of_work.repository.source_identity_owned_by_other(
                user_id, self.source, vendor_user_id
            ):
                raise SourceConnectionConflict(
                    "Zepp 账号已被其他用户绑定", kind="identity_conflict"
                )
            unit_of_work.commit()

    def _attempt(
        self,
        repository: SourceAccountRepository,
        user_id: str,
        *,
        days: int,
        trigger: str,
        trigger_ref: str | None = None,
    ) -> Any | None:
        if self.sync_creator is None:
            return None
        return self.sync_creator(
            user_id,
            days=days,
            trigger=trigger,
            trigger_ref=trigger_ref,
            repository=repository,
        )

    @staticmethod
    def _attempt_id(attempt: Any) -> str | None:
        if attempt is None:
            return None
        return attempt.get("id") if isinstance(attempt, dict) else getattr(attempt, "id", None)

    @staticmethod
    def _provider_error(error: Exception, *, fallback: str) -> ConnectionOperationError:
        kind = getattr(error, "kind", "unknown")
        if kind == "unknown" and error.__class__.__name__ == "SourceIdentityConflict":
            kind = "identity_conflict"
        needs_reauth = bool(getattr(error, "needs_reauth", False))
        converted = ConnectionOperationError(
            fallback,
            kind=kind,
            needs_reauth=needs_reauth,
            retry_after=getattr(error, "retry_after", None),
        )
        # Keep stable classifications available to a richer caller without
        # copying vendor messages or response bodies into the public error.
        converted.failure_code = getattr(error, "failure_code", None)
        converted.reset_url = getattr(error, "reset_url", None)
        return converted

    @staticmethod
    def _identity_conflict(error: Exception) -> SourceConnectionConflict | None:
        if (
            getattr(error, "kind", None) == "identity_conflict"
            or error.__class__.__name__ == "SourceIdentityConflict"
        ):
            return SourceConnectionConflict(
                "Zepp 账号已被其他用户绑定",
                kind="identity_conflict",
            )
        return None

    @staticmethod
    def _sync_days(days: int) -> int:
        if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 730:
            raise ConnectionOperationError("同步天数必须在 1..730 之间", kind="invalid_request")
        return days

    def authorize(self, user_id: str, sync_days: int = INITIAL_SYNC_DAYS) -> dict:
        days = self._sync_days(sync_days)
        try:
            url, state = self.provider.authorize_url()
        except Exception as exc:
            raise self._provider_error(exc, fallback="无法发起 Zepp 授权") from exc
        with self._unit_of_work_factory() as unit_of_work:
            unit_of_work.repository.save_oauth_state(state, user_id, self.source, sync_days=days)
            unit_of_work.commit()
        return {
            "status": "scan_required",
            "user_id": user_id,
            "authorize_url": url,
            "state": state,
            "sync_days": days,
            "progress_url": "/api/connect/zepp/progress",
            "hint": "用 Zepp App 扫描二维码授权；或在浏览器打开该地址登录授权",
        }

    def authorize_url_for(self, state: str) -> str:
        try:
            return self.provider.authorize_url_for(state)
        except Exception as exc:
            raise self._provider_error(exc, fallback="授权状态无效") from exc

    def oauth_state_exists(self, state: str) -> bool:
        with self._unit_of_work_factory() as unit_of_work:
            return bool(unit_of_work.repository.oauth_state_exists(state))

    def complete_oauth(self, code: str, state: str) -> tuple[str, Any, Any | None]:
        """Consume state, exchange outside SQL, then commit guarded credentials."""
        with self._unit_of_work_factory() as unit_of_work:
            request = unit_of_work.repository.consume_oauth_state(state)
            if request is None:
                raise ConnectionOperationError(
                    "state 无效或已被使用，请重新发起扫码", kind="invalid_request"
                )
            user_id, requested_days = request
            days = self._sync_days(requested_days)
            try:
                claim = unit_of_work.repository.claim_source_account(user_id, self.source)
            except Exception as exc:
                conflict = self._identity_conflict(exc)
                if conflict is None:
                    raise
                raise conflict from exc
            unit_of_work.commit()

        try:
            token = self.provider.exchange_code(user_id, code, state)
        except Exception as exc:
            raise self._provider_error(exc, fallback="Zepp 授权交换失败") from exc

        try:
            with self._unit_of_work_factory() as unit_of_work:
                repository = unit_of_work.repository
                if not repository.source_claim_current(claim):
                    raise SourceConnectionConflict("数据源账号在授权期间发生变化", kind="conflict")
                repository.save_token(
                    token,
                    allow_create_user=False,
                    allow_reactivate=False,
                    expected_account_id=claim.account_id,
                    expected_fence_epoch=claim.fence_epoch,
                )
                attempt = self._attempt(
                    repository, user_id, days=days, trigger="oauth_callback", trigger_ref=state
                )
                unit_of_work.commit()
        except SourceConnectionConflict:
            raise
        except Exception as exc:
            conflict = self._identity_conflict(exc)
            if conflict is not None:
                raise conflict from exc
            raise
        return user_id, token, attempt

    def _resume_days(self, repo: SourceAccountRepository, user_id: str, now: datetime, until: datetime) -> int:
        """Re-read the last covered local day and the gap. Never infer coverage from a probe."""
        account = repo.source_account_status(user_id, self.source)
        if not account or account["status"] != "active":
            return INITIAL_SYNC_DAYS
        today = utc(now).astimezone(self._zone).date()
        latest = None
        for row in repo.sync_attempts(user_id, self.source, statuses=("succeeded",), limit=100):
            if (row.source_account_id != account["id"] or row.timezone != str(self._zone)
                    or row.trigger not in {"pairing_initial", "token_import", "morning", "evening", "nightly", "manual"}
                    or not row.finished_at or utc(row.finished_at) > utc(now)):
                continue
            options = row.options or {}
            if any(options.get(key) for key in ("workout_only", "detail_only", "sleep_only", "streams", "raw_request")):
                continue
            end = (utc(row.window_end) - timedelta(microseconds=1)).astimezone(self._zone).date()
            if end <= today and (latest is None or end > latest):
                latest = end
        if latest is None:
            return INITIAL_SYNC_DAYS
        # A link can be opened after midnight. Keep the overlap even then.
        last = (utc(until) - timedelta(microseconds=1)).astimezone(self._zone).date()
        return min(MAX_SYNC_DAYS, max(2, (max(today, last) - latest).days + 1))

    def create_pairing(
        self, user_id: str, sync_days: int | None = None, *, ttl_minutes: int | None = None,
    ) -> dict:
        if sync_days is not None:
            sync_days = self._sync_days(sync_days)
        pairing_id = secrets.token_urlsafe(24)
        ttl = ttl_minutes if ttl_minutes is not None else self.pairing_ttl_minutes
        now = self._now()
        expires_at = now + timedelta(minutes=max(1, min(ttl, 1440)))
        with self._unit_of_work_factory() as unit_of_work:
            if sync_days is None:
                sync_days = self._resume_days(unit_of_work.repository, user_id, now, expires_at)
            unit_of_work.repository.create_pairing_session(
                pairing_id, user_id, expires_at, sync_days
            )
            unit_of_work.commit()
        return {
            "status": "waiting",
            "pairing_code": pairing_id,
            "expires_at": iso_utc(expires_at),
            "sync_days": sync_days,
            "connection_state": "waiting",
            "progress_url": "/api/connect/zepp/progress",
            "scan_url": f"/api/connect/zepp/scan?code={pairing_id}",
            "submit_path": f"/api/connect/zepp/pair/{pairing_id}/credentials",
            "login_url": f"/api/connect/zepp/login?code={pairing_id}",
            "login_path": f"/api/connect/zepp/pair/{pairing_id}/login",
        }

    def create_device_invite(self, user_id: str) -> dict:
        """Only an authenticated manager can designate a device for this user."""
        secret = secrets.token_urlsafe(32)
        expires = self._now() + timedelta(minutes=min(self.pairing_ttl_minutes, 10))
        with self._unit_of_work_factory() as work:
            repo = work.repository
            if repo.claim_source_account(user_id, self.source).status == "revoked":
                raise ConnectionOperationError("连接已撤销", kind="conflict")
            repo.create_pairing_session(session_key(INVITE_PREFIX, secret), user_id, expires, INITIAL_SYNC_DAYS)
            work.commit()
        return {"invite_url": f"/zepp#invite={secret}", "expires_at": iso_utc(expires)}

    @staticmethod
    def _device_row(repo: SourceAccountRepository, secret: str, now: datetime):
        key = session_key(DEVICE_PREFIX, secret)
        row = repo.pairing_session(key) if key else None
        if row is None or row.status == "revoked" or utc(row.expires_at) <= utc(now):
            return None
        return row

    def claim_device(self, invitation: str, current_device: str = "") -> str:
        key = session_key(INVITE_PREFIX, invitation)
        secret = secrets.token_urlsafe(32)
        now = self._now()
        with self._unit_of_work_factory() as work:
            repo = work.repository
            if self._device_row(repo, current_device, now) is not None:
                raise ConnectionOperationError("先移除此设备上的原有连接", kind="conflict")
            if not key or not repo.exchange_device_invite(
                key, session_key(DEVICE_PREFIX, secret), now=now, expires_at=now + DEVICE_LIFETIME,
            ):
                raise ConnectionOperationError("认领链接无效或已使用", kind="expired")
            work.commit()
        return secret

    def forget_device(self, secret: str) -> None:
        key = session_key(DEVICE_PREFIX, secret)
        if key:
            with self._unit_of_work_factory() as work:
                work.repository.revoke_device_sessions(device_id=key, now=self._now())
                work.commit()

    def revoke_devices(self, user_id: str) -> None:
        with self._unit_of_work_factory() as work:
            work.repository.revoke_device_sessions(user_id=user_id, now=self._now())
            work.commit()

    def device_status(self, secret: str) -> dict:
        now = self._now()
        with self._unit_of_work_factory() as work:
            repo = work.repository
            row = self._device_row(repo, secret, now)
            if row is None:
                raise ConnectionOperationError("请重新认领", kind="revoked")
            state, attempt = connection_state(repo, row.user_id, now)
            if state == "revoked":
                raise ConnectionOperationError("请重新认领", kind="revoked")
            if (row.status == "processing" and row.processing_started_at is not None
                    and utc(row.processing_started_at) + timedelta(seconds=self.pairing_processing_lease_seconds)
                    > utc(now)):
                state = "processing"
            sync = sync_summary(repo, row.user_id, attempt)
            if sync:
                sync["finished_at"] = iso_utc(attempt.finished_at)
            return {"state": state, "sync": sync, "expires_at": iso_utc(row.expires_at)}

    def pairing_status(self, pairing_id: str, user_id: str | None = None) -> PairingStatus:
        if ":" in pairing_id:
            raise ConnectionOperationError("配对会话不存在", kind="not_found")
        with self._unit_of_work_factory() as unit_of_work:
            row = unit_of_work.repository.pairing_session(pairing_id)
            if row is None or (user_id is not None and row.user_id != user_id):
                raise ConnectionOperationError("配对会话不存在", kind="not_found")
            now = utc(self._now()).replace(tzinfo=None)
            status = row.status
            message = row.message
            if user_id is None and row.expires_at <= now:
                raise ConnectionOperationError("配对码已过期", kind="expired")
            if status in {"waiting", "failed", "processing"} and row.expires_at <= now:
                status = "expired"
                message = "配对码已过期，请重新生成连接链接"
            if (status == "processing" and row.processing_started_at is not None
                    and utc(row.processing_started_at) + timedelta(seconds=self.pairing_processing_lease_seconds)
                    <= utc(now)):
                status, message = "waiting", "上一次验证已超时，可以重新登录"
            attempt_status = None
            sync = None
            if row.sync_attempt_id:
                attempt = unit_of_work.repository.sync_attempt(
                    row.sync_attempt_id, user_id=row.user_id
                )
                attempt_status = getattr(attempt, "status", None) if attempt else None
                sync = sync_summary(unit_of_work.repository, row.user_id, attempt)
            return PairingStatus(
                user_id=row.user_id,
                status=status,
                message=message,
                expires_at=row.expires_at,
                sync_attempt_id=row.sync_attempt_id,
                sync_status=attempt_status,
                state=("backfill_requested" if attempt_status == "queued" else "backfill_progress")
                if row.sync_attempt_id else status,
                sync_days=row.sync_days,
                sync=sync,
                server_time=utc(now),
                progress=self.progress(row.user_id) if user_id is not None and status == "connected" else None,
            )

    def claim_pairing(self, pairing_id: str) -> PairingClaim:
        if ":" in pairing_id:
            raise ConnectionOperationError("配对会话不存在", kind="not_found")
        return self._claim_login(pairing_id)

    def _claim_login(self, pairing_id: str, *, device: bool = False) -> PairingClaim:
        with self._unit_of_work_factory() as unit_of_work:
            repository = unit_of_work.repository
            row = repository.pairing_session(pairing_id)
            now = self._now()
            if device and (row is None or row.status == "revoked" or utc(row.expires_at) <= utc(now)):
                raise ConnectionOperationError("请重新认领", kind="revoked")
            if row is None:
                raise ConnectionOperationError("配对会话不存在", kind="not_found")
            if row.expires_at <= utc(now).replace(tzinfo=None):
                raise ConnectionOperationError("配对码已过期", kind="expired")
            options = {}
            if device:
                options["reconnect_days"] = self._resume_days(repository, row.user_id, now, now)
            token = repository.claim_pairing_session(
                pairing_id,
                self.pairing_processing_lease_seconds,
                rate_limit_attempts=self.pairing_rate_limit_attempts,
                rate_window_seconds=self.pairing_rate_limit_window_seconds,
                now=now, **options,
            )
            if token is None:
                retry_after = repository.pairing_retry_after(
                    pairing_id,
                    self.pairing_rate_limit_attempts,
                    self.pairing_rate_limit_window_seconds,
                    now=self._now(),
                )
                if retry_after is not None:
                    raise PairingRateLimited(
                        "配对尝试过于频繁，请稍后重试",
                        kind="rate_limited",
                        retry_after=retry_after,
                    )
                raise PairingBusy("配对正在处理中，请稍候", kind="busy")
            claim = repository.pairing_claim(pairing_id, token)
            if claim is None:
                raise PairingBusy("配对声明已失效，请重试", kind="busy")
            if device:
                # Re-check under the acquired lease. A successful renewal or a
                # parallel login means there is no reason to send a password.
                state, _ = connection_state(repository, claim.user_id, now)
                if state not in {"not_connected", "needs_reauth"}:
                    raise ConnectionOperationError("连接状态已变化", kind="conflict")
            unit_of_work.commit()
            return claim

    def _fail_pairing(self, claim: PairingClaim, message: str) -> None:
        with self._unit_of_work_factory() as unit_of_work:
            unit_of_work.repository.fail_pairing_session(
                claim.pairing_id, claim.processing_token, message, now=self._now()
            )
            unit_of_work.commit()

    def device_login(self, secret: str, account: str, password: str, *,
                     country_code: str, login_provider: Any) -> None:
        key = session_key(DEVICE_PREFIX, secret)
        if not key:
            raise ConnectionOperationError("请重新认领", kind="revoked")
        self._complete_password_login(
            self._claim_login(key, device=True), account, password,
            country_code=country_code, login_provider=login_provider,
        )

    def submit_password_login(
        self,
        pairing_id: str,
        account: str,
        password: str,
        *,
        country_code: str = "CN",
        login_provider: Any | None = None,
    ) -> dict:
        """Process one phone-page password through the one-time pairing lease.

        The login adapter performs vendor I/O before this transaction opens.  A
        successful result is converted to ``AuthToken`` only inside the guarded
        save, where the original source-account claim fences concurrent revoke,
        rebind, and worker activity.
        """
        return self._complete_password_login(
            self.claim_pairing(pairing_id), account, password,
            country_code=country_code, login_provider=login_provider,
        )

    def _complete_password_login(
        self, claim: PairingClaim, account: str, password: str, *,
        country_code: str, login_provider: Any,
    ) -> dict:
        provider = login_provider or self.provider
        try:
            login = getattr(provider, "login", None)
            if not callable(login):
                raise ConnectionOperationError(
                    "Zepp 手机登录适配器未配置",
                    kind="service",
                )
            result = login(account, password, country_code=country_code)
            to_auth_token = getattr(result, "to_auth_token", None)
            token = to_auth_token(claim.user_id) if callable(to_auth_token) else result
            if token is None or not getattr(token, "access_token", None):
                raise ConnectionOperationError(
                    "Zepp 登录响应未确认成功",
                    kind="vendor_response",
                )
            self._ensure_vendor_identity_available(claim.user_id, token)
        except ConnectionOperationError:
            self._fail_pairing(claim, "账号验证未完成，请查看登录页提示")
            raise
        except Exception as exc:
            error = self._provider_error(exc, fallback="账号验证未完成，请查看登录页提示")
            self._fail_pairing(claim, "暂时无法连接 Zepp，请稍后重试" if error.kind in {
                "timeout", "network", "service",
            } else "账号验证未完成，请查看登录页提示")
            raise error from None

        try:
            with self._unit_of_work_factory() as unit_of_work:
                repository = unit_of_work.repository
                if not repository.lock_pairing_claim(
                    claim.pairing_id,
                    claim.user_id,
                    claim.processing_token,
                    processing_epoch=claim.processing_epoch,
                    now=self._now(),
                ):
                    raise SourceConnectionConflict("配对声明已被接管、删除或过期", kind="conflict")
                repository.save_token(
                    token,
                    allow_create_user=False,
                    allow_reactivate=False,
                    expected_account_id=claim.source_claim.account_id,
                    expected_fence_epoch=claim.source_claim.fence_epoch,
                )
                attempt = self._attempt(
                    repository,
                    claim.user_id,
                    days=claim.sync_days,
                    trigger="pairing_initial",
                    trigger_ref=(f"device-{secrets.token_hex(16)}"
                                 if claim.pairing_id.startswith(DEVICE_PREFIX) else claim.pairing_id),
                )
                attempt_id = self._attempt_id(attempt)
                if not repository.finish_pairing_session(
                    claim.pairing_id,
                    claim.processing_token,
                    "Zepp 已连接，云端正在同步",
                    attempt_id,
                    now=self._now(),
                ):
                    raise SourceConnectionConflict("配对声明已被接管或过期", kind="conflict")
                unit_of_work.commit()
        except SourceConnectionConflict:
            self._fail_pairing(claim, "连接状态已变化，请重新确认")
            raise
        except Exception as exc:
            self._fail_pairing(claim, "未能保存连接，请重新确认")
            conflict = self._identity_conflict(exc)
            if conflict is not None:
                raise conflict from exc
            raise
        return {
            "status": "connected",
            "state": "connected",
            "connection_state": "backfill_requested" if attempt_id else "credential_verified",
            "message": "登录凭据已安全保存，云端同步已启动",
            "sync_attempt_id": attempt_id,
            "sync_days": claim.sync_days,
            "sync_status": "queued" if attempt_id else None,
            "progress_url": "/api/connect/zepp/progress",
        }

    def refresh_login(self, user_id: str, login_provider: Any) -> str | None:
        """Renew a saved phone-login credential and queue a sync with it."""
        claim = self._claim_source(user_id)
        with self._unit_of_work_factory() as unit_of_work:
            current = unit_of_work.repository.get_token(user_id, self.source)
        if current is None:
            raise ConnectionOperationError("没有已保存的 Zepp 凭据", kind="not_found")
        try:
            result = login_provider.refresh(current)
        except Exception as exc:
            raise self._provider_error(exc, fallback="Zepp 续期失败，请重新登录") from None
        token = result.to_auth_token(user_id)
        with self._unit_of_work_factory() as unit_of_work:
            repository = unit_of_work.repository
            repository.save_token(
                token,
                allow_create_user=False,
                allow_reactivate=True,
                expected_account_id=claim.account_id,
                expected_fence_epoch=claim.fence_epoch,
            )
            now = self._now()
            attempt = self._attempt(
                repository, user_id, days=self._resume_days(repository, user_id, now, now),
                trigger="manual", trigger_ref=f"token-refresh-{secrets.token_hex(8)}",
            )
            unit_of_work.commit()
        return self._attempt_id(attempt)

    def submit_pairing(self, pairing_id: str, raw_cookie: str) -> dict:
        claim = self.claim_pairing(pairing_id)
        credentials = self.provider.parse_cookie(raw_cookie)
        if credentials is None:
            self._fail_pairing(claim, "官方登录 Cookie 中没有可用的 userid/apptoken")
            raise ConnectionOperationError(
                "未读到有效 Zepp 登录，请在官方页面登录完成后重试",
                kind="invalid_request",
            )
        try:
            self._ensure_vendor_identity_available(claim.user_id, credentials)
            token = self.provider.verify_credentials(
                claim.user_id,
                credentials,
                saved_host=None,
            )
        except Exception as exc:
            error = self._provider_error(exc, fallback="Zepp 凭据验证失败，请重新登录后重试")
            self._fail_pairing(claim, "Zepp 账号已被其他用户绑定" if error.kind == "identity_conflict" else str(error))
            raise error from exc

        browser_link_token = secrets.token_urlsafe(32)
        link_digest = _token_digest(browser_link_token)
        try:
            with self._unit_of_work_factory() as unit_of_work:
                repository = unit_of_work.repository
                if not repository.lock_pairing_claim(
                    claim.pairing_id,
                    claim.user_id,
                    claim.processing_token,
                    processing_epoch=claim.processing_epoch,
                    now=self._now(),
                ):
                    raise SourceConnectionConflict("配对声明已被接管、删除或过期", kind="conflict")
                repository.save_token(
                    token,
                    allow_create_user=False,
                    allow_reactivate=False,
                    expected_account_id=claim.source_claim.account_id,
                    expected_fence_epoch=claim.source_claim.fence_epoch,
                )
                attempt = self._attempt(
                    repository,
                    claim.user_id,
                    days=claim.sync_days,
                    trigger="pairing_initial",
                    trigger_ref=f"{claim.pairing_id}|{link_digest}",
                )
                attempt_id = self._attempt_id(attempt)
                if not repository.finish_pairing_session(
                    claim.pairing_id,
                    claim.processing_token,
                    "Zepp 已连接，云端正在同步",
                    attempt_id,
                    now=self._now(),
                ):
                    raise SourceConnectionConflict("配对声明已被接管或过期", kind="conflict")
                repository.create_browser_link(link_digest, claim.user_id, attempt_id)
                unit_of_work.commit()
        except SourceConnectionConflict:
            self._fail_pairing(claim, "Zepp 凭据验证失败，请重新登录后重试")
            raise
        except Exception as exc:
            self._fail_pairing(claim, "Zepp 凭据验证失败，请重新登录后重试")
            conflict = self._identity_conflict(exc)
            if conflict is not None:
                raise conflict from exc
            raise
        return {
            "status": "connected",
            "connection_state": "backfill_requested" if attempt_id else "credential_verified",
            "message": "凭据已安全交给 Vitalis，云端同步已启动",
            "browser_link_token": browser_link_token,
            "sync_attempt_id": attempt_id,
            "sync_days": claim.sync_days,
            "sync_status": "queued" if attempt_id else None,
            "progress_url": "/api/connect/zepp/progress",
        }

    def import_token(
        self,
        user_id: str,
        *,
        cookie: str = "",
        vendor_user_id: str = "",
        app_token: str = "",
        region_hint: str | None = None,
        saved_host: str | None = None,
        sync_history: bool = True,
        sync_days: int = INITIAL_SYNC_DAYS,
    ) -> tuple[Any, Any | None]:
        sync_days = self._sync_days(sync_days)
        claim = self._claim_source(user_id)
        credentials = self.provider.parse_cookie(cookie) if cookie.strip() else None
        if credentials is None:
            credentials = CredentialInput(
                vendor_user_id=vendor_user_id.strip(),
                app_token=app_token.strip(),
                region_hint=region_hint,
            )
        if not credentials.vendor_user_id or not credentials.app_token:
            raise ConnectionOperationError(
                "缺少 user_id 和 app_token；请粘贴 cookie 值或分别填写",
                kind="invalid_request",
            )
        try:
            self._ensure_vendor_identity_available(user_id, credentials)
            token = self.provider.verify_credentials(
                user_id, credentials, saved_host=saved_host
            )
        except Exception as exc:
            raise self._provider_error(
                exc, fallback="Zepp token 验证失败，请确认凭据与区域正确"
            ) from exc
        try:
            with self._unit_of_work_factory() as unit_of_work:
                repository = unit_of_work.repository
                if not repository.source_claim_current(claim):
                    raise SourceConnectionConflict("数据源账号在验证期间发生变化", kind="conflict")
                repository.save_token(
                    token,
                    allow_create_user=False,
                    allow_reactivate=False,
                    expected_account_id=claim.account_id,
                    expected_fence_epoch=claim.fence_epoch,
                )
                attempt = (
                    self._attempt(repository, user_id, days=sync_days, trigger="token_import")
                    if sync_history else None
                )
                unit_of_work.commit()
        except SourceConnectionConflict:
            raise
        except Exception as exc:
            conflict = self._identity_conflict(exc)
            if conflict is not None:
                raise conflict from exc
            raise
        return token, attempt

    @staticmethod
    def _normalize_link_token(raw_token: str) -> str:
        scheme, separator, token = raw_token.partition(" ")
        if separator and scheme.lower() == "bearer":
            raw_token = token
        if len(raw_token) < 32 or raw_token.strip() != raw_token or " " in raw_token:
            raise ConnectionOperationError("浏览器链接令牌无效", kind="revoked")
        return raw_token

    def _claim_link(self, raw_token: str) -> tuple[str, BrowserLinkClaim]:
        raw_token = self._normalize_link_token(raw_token)
        digest = _token_digest(raw_token)
        with self._unit_of_work_factory() as unit_of_work:
            claim = unit_of_work.repository.claim_browser_link(digest)
            if claim is None:
                raise ConnectionOperationError("浏览器链接令牌无效或已撤销", kind="revoked")
            unit_of_work.commit()
        return digest, claim

    def update_link(self, raw_token: str, raw_cookie: str) -> dict:
        digest, claim = self._claim_link(raw_token)
        credentials = self.provider.parse_cookie(raw_cookie)
        if credentials is None:
            with self._unit_of_work_factory() as unit_of_work:
                if unit_of_work.repository.lock_browser_link(claim):
                    unit_of_work.repository.mark_browser_link_reauth(
                        digest, "未读到有效 Zepp 登录，请重新登录"
                    )
                    unit_of_work.commit()
            raise ConnectionOperationError(
                "未读到有效 Zepp 登录，请重新登录", kind="auth", needs_reauth=True
            )
        try:
            self._ensure_vendor_identity_available(claim.user_id, credentials)
            token = self.provider.verify_credentials(
                claim.user_id,
                credentials,
                saved_host=None,
            )
        except Exception as exc:
            error = self._provider_error(exc, fallback="Zepp 登录已失效，请重新登录")
            if error.needs_reauth:
                with self._unit_of_work_factory() as unit_of_work:
                    if unit_of_work.repository.lock_browser_link(claim):
                        unit_of_work.repository.mark_browser_link_reauth(
                            digest, "Zepp 登录已失效，请重新登录"
                        )
                        unit_of_work.commit()
            raise error from exc

        try:
            with self._unit_of_work_factory() as unit_of_work:
                repository = unit_of_work.repository
                if not repository.lock_browser_link(claim):
                    raise ConnectionOperationError("浏览器链接已撤销，请重新配对", kind="revoked")
                changed = repository.save_token(
                    token,
                    allow_create_user=False,
                    allow_reactivate=False,
                    expected_account_id=claim.source_claim.account_id,
                    expected_fence_epoch=claim.source_claim.fence_epoch,
                )
                attempt = (
                    self._attempt(repository, claim.user_id, days=7, trigger="link_refresh", trigger_ref=digest)
                    if changed else None
                )
                if attempt is not None:
                    repository.attach_browser_link_attempt(digest, self._attempt_id(attempt))
                repository.mark_browser_link_verified(
                    digest, "登录凭据已更新" if changed else "登录状态有效"
                )
                unit_of_work.commit()
        except ConnectionOperationError:
            raise
        except Exception as exc:
            conflict = self._identity_conflict(exc)
            if conflict is not None:
                raise conflict from exc
            raise
        return {
            "status": "connected",
            "credential_updated": changed,
            "message": "登录凭据已更新，正在同步数据" if changed else "登录状态有效",
            "sync_attempt_id": self._attempt_id(attempt),
            "sync_status": "queued" if attempt is not None else None,
        }

    def disconnect_link(self, raw_token: str, reason: str) -> dict:
        digest, claim = self._claim_link(raw_token)
        with self._unit_of_work_factory() as unit_of_work:
            repository = unit_of_work.repository
            if not repository.lock_browser_link(claim):
                raise ConnectionOperationError("浏览器链接令牌无效或已撤销", kind="revoked")
            repository.mark_browser_link_reauth(digest, reason)
            unit_of_work.commit()
        return {"status": "needs_login", "message": reason}

    def _verify_saved(self, token: Any) -> None:
        self.provider.verify_saved(token)

    def validate_link(self, raw_token: str) -> dict:
        digest, claim = self._claim_link(raw_token)
        with self._unit_of_work_factory() as unit_of_work:
            token = unit_of_work.repository.get_token(claim.user_id, self.source)
            unit_of_work.commit()
        if token is None:
            raise ConnectionOperationError("Zepp 凭据不存在", kind="auth", needs_reauth=True)
        try:
            self._verify_saved(token)
        except Exception as exc:
            error = self._provider_error(exc, fallback="Zepp 服务暂时不可用，已保留当前连接，请稍后重试")
            if error.needs_reauth:
                with self._unit_of_work_factory() as unit_of_work:
                    if unit_of_work.repository.lock_browser_link(claim):
                        unit_of_work.repository.mark_browser_link_reauth(
                            digest, "Zepp 云端凭据已失效，请重新登录"
                        )
                        unit_of_work.commit()
            raise error from exc
        with self._unit_of_work_factory() as unit_of_work:
            repository = unit_of_work.repository
            if not repository.lock_browser_link(claim):
                raise ConnectionOperationError("浏览器链接令牌无效或已撤销", kind="revoked")
            repository.mark_browser_link_verified(digest, "云端登录凭据仍然有效")
            unit_of_work.commit()
        return {"status": "connected", "message": "云端登录凭据仍然有效"}

    def token_status(self, user_id: str) -> ConnectionStatus:
        with self._unit_of_work_factory() as unit_of_work:
            repository = unit_of_work.repository
            token = repository.get_token(user_id, self.source)
            account = repository.source_account_status(user_id, self.source)
            link = repository.latest_browser_link(user_id)
            attempt = (
                repository.sync_attempt(link.sync_attempt_id, user_id=user_id)
                if link and link.sync_attempt_id else None
            )
            status = getattr(attempt, "status", None) if attempt else None
            expired = bool(token and getattr(token, "expired", False))
            needs_login = bool(link and link.status == "needs_login") or expired
            progress = connection_progress(
                repository, user_id, source=self.source, as_of=self._now(),
                authorized=token is not None, needs_login=needs_login,
                verified_at=link.last_verified_at if link else None,
            )
            if token is None:
                return ConnectionStatus(
                    user_id=user_id,
                    authorized=False,
                    source_account_status=account["status"] if account else None,
                    connection_status=account["status"] if account else "disconnected",
                    progress=progress,
                )
            connection_status = (
                link.status if link else ("expired" if expired else "connected")
            )
            return ConnectionStatus(
                user_id=user_id,
                authorized=True,
                source_account_status=account["status"] if account else "active",
                source_user_id=token.source_user_id,
                region_host=token.region_host,
                scope=token.scope,
                expires_at=token.expires_at,
                expired=expired,
                connection_status=connection_status,
                needs_login=bool(link and link.status == "needs_login") or expired,
                connection_message=link.message if link else "凭据已保存",
                last_verified_at=link.last_verified_at if link else None,
                last_sync_at=link.last_sync_at if link else None,
                sync_attempt_id=link.sync_attempt_id if link else None,
                sync_status=status,
                progress=progress,
            )

    def progress(self, user_id: str) -> dict:
        """Read durable onboarding evidence without creating any work."""
        return self.token_status(user_id).progress or {}


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()
