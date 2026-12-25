"""One-time Vitalis web login and the separate browser-extension pairing."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field

from vitalis.entrypoints.api.deps import authenticated_user, require_scope
from vitalis.config import settings
from vitalis.bootstrap import get_connector, get_connection_service
from vitalis.application.connection import ConnectionOperationError
from vitalis.application.connection_progress import iso_utc
from vitalis.entrypoints.zepp_origin import phone_origin
from .connect import (
    PasswordLoginRequest,
    _login_adapter,
    _require_login_origin,
    connection_http_error,
)

router = APIRouter(prefix="/connect/zepp", tags=["connect"])


class PairingCredentials(BaseModel):
    cookie: str = Field(min_length=2, max_length=64 * 1024)


class DisconnectNotice(BaseModel):
    reason: str = Field(default="Zepp 网页登录已失效，请重新登录", max_length=512)


def _require_pairing_origin(request: Request) -> None:
    browser_origin = request.headers.get("Origin")
    if browser_origin is not None and browser_origin not in settings.pairing_allowed_origins:
        raise HTTPException(status_code=403, detail="不允许此浏览器来源提交凭据")


@router.post("/pair", summary="创建 Zepp 云端配对会话")
def create_zepp_pairing(
    sync_days: int | None = Query(
        None, ge=1, le=730, description="首次默认 180 天，重连默认从上次成功的完整同步窗口末日补取。",
    ),
    user_id: str = Depends(require_scope("manage")),
) -> dict:
    pairing = get_connection_service().create_pairing(user_id, sync_days)
    return {"user_id": user_id, "login_origin": phone_origin(settings.public_url), **pairing}


@router.get("/pair/{pairing_id}", summary="查询 Zepp 配对状态")
def zepp_pairing_status(
    pairing_id: str,
    authorization: str = Header(default="", alias="Authorization"),
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
) -> dict:
    # The short-lived random pairing code is a purpose-bound status credential.
    # A supplied API identity must still be authenticated and match its owner.
    user_id = (
        authenticated_user(authorization, x_user_id, "read")
        if authorization or x_user_id is not None else None
    )
    try:
        status = get_connection_service().pairing_status(pairing_id, user_id)
    except ConnectionOperationError as exc:
        raise HTTPException(status_code=exc.http_status, detail="配对状态不可用") from exc
    return {
        "status": status.status,
        "message": status.message,
        "expires_at": iso_utc(status.expires_at),
        "sync_attempt_id": status.sync_attempt_id,
        "sync_status": status.sync_status,
        "attempt_status": status.sync_status,
        "sync": status.sync,
        "connection_state": status.progress["state"] if status.progress else status.state,
        "sync_days": status.sync_days,
        "progress": status.progress,
    }


@router.post("/pair/{pairing_id}/login", summary="登录页提交 Zepp 手机号或邮箱密码")
def submit_zepp_password_login(
    pairing_id: str,
    body: PasswordLoginRequest,
    request: Request,
    login_adapter=Depends(_login_adapter),
) -> dict:
    """Process one password in memory, then discard it before returning."""
    _require_login_origin(request)
    if login_adapter is None:
        raise HTTPException(status_code=409, detail="合成环境不连接真实 Zepp 账号",
                            headers={"X-Login-Failure": "mock_only"})
    try:
        return get_connection_service(provider=get_connector("zepp")).submit_password_login(
            pairing_id,
            body.account,
            body.password.get_secret_value(),
            country_code=body.country_code,
            login_provider=login_adapter,
        )
    except ConnectionOperationError as exc:
        raise connection_http_error(exc) from exc


@router.post("/pair/{pairing_id}/credentials", summary="浏览器扩展提交 Zepp 登录凭据")
def submit_zepp_pairing_credentials(
    pairing_id: str,
    body: PairingCredentials,
    request: Request,
) -> dict:
    """Accept a cookie through a one-time bearer pairing code.

    This endpoint deliberately does not accept a user id from the extension;
    the random pairing code is already bound to the user by the cloud page.
    """
    _require_pairing_origin(request)
    try:
        return get_connection_service(provider=get_connector("zepp")).submit_pairing(pairing_id, body.cookie)
    except ConnectionOperationError as exc:
        raise connection_http_error(exc) from exc


@router.post("/pair/{pairing_id}/credentials/raw", summary="一键书签提交 Zepp 登录凭据", include_in_schema=False)
async def submit_zepp_pairing_credentials_raw(
    pairing_id: str,
    request: Request,
) -> dict:
    """Simple text body keeps the bookmarklet request free of CORS preflight."""
    _require_pairing_origin(request)
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 64 * 1024:
            raise HTTPException(status_code=413, detail="配对凭据过长")
    try:
        cookie = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=400, detail="Cookie 编码无效") from exc
    return submit_zepp_pairing_credentials(
        pairing_id,
        PairingCredentials(cookie=cookie),
        request,
    )


@router.post("/link/credentials", summary="更新 Zepp 浏览器登录凭据")
def update_linked_credentials(
    body: PairingCredentials,
    request: Request,
    authorization: str = Header(default="", alias="Authorization"),
) -> dict:
    """Verify a browser session update through a revocable bearer link."""
    _require_pairing_origin(request)
    try:
        return get_connection_service(provider=get_connector("zepp")).update_link(authorization, body.cookie)
    except ConnectionOperationError as exc:
        raise HTTPException(status_code=exc.http_status, detail="浏览器凭据更新失败") from exc


@router.post("/link/disconnected", summary="报告 Zepp 浏览器登录断开")
def report_link_disconnected(
    body: DisconnectNotice,
    authorization: str = Header(default="", alias="Authorization"),
) -> dict:
    try:
        return get_connection_service(provider=get_connector("zepp")).disconnect_link(authorization, body.reason)
    except ConnectionOperationError as exc:
        raise HTTPException(status_code=exc.http_status, detail="浏览器连接不可用") from exc


@router.post("/link/validate", summary="验证云端已保存的 Zepp 凭据")
def validate_linked_credentials(
    authorization: str = Header(default="", alias="Authorization"),
) -> dict:
    """Use Zepp's server response, not browser cookie visibility, as expiry evidence."""
    try:
        return get_connection_service(provider=get_connector("zepp")).validate_link(authorization)
    except ConnectionOperationError as exc:
        raise HTTPException(status_code=exc.http_status, detail="云端凭据验证失败") from exc
