"""First-party device access. A session never authenticates a general API request."""
from __future__ import annotations

import secrets
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from vitalis.application.connection import ConnectionOperationError
from vitalis.application.zepp_devices import DEVICE_LIFETIME
from vitalis.bootstrap import get_connection_service
from vitalis.config import settings
from vitalis.entrypoints.api.deps import require_scope
from vitalis.entrypoints.api.zepp_device_page import device_page
from vitalis.entrypoints.zepp_origin import phone_origin
from .connect import (
    ZEPP_ACCOUNT_URL, PasswordLoginRequest, _login_adapter, _login_response_headers,
    _require_login_origin, connection_http_error,
)

router = APIRouter(prefix="/connect/zepp", tags=["connect"])
web = APIRouter(include_in_schema=False)
_COOKIE = "vitalis_zepp_device"
_PATH = "/api/connect/zepp/device"


class ClaimRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    invite: SecretStr = Field(max_length=64)


def _origin() -> str:
    origin = phone_origin(settings.public_url)
    if not origin:
        raise HTTPException(503, "请配置受信任的 Vitalis 连接地址")
    return origin


def _browser(request: Request) -> str:
    expected = urlsplit(_origin())
    _require_login_origin(request, submission=request.method != "GET")
    scheme = request.headers.get("X-Forwarded-Proto", request.url.scheme).split(",", 1)[0].strip().lower()
    if (scheme != expected.scheme or request.headers.get("host", "").lower() != expected.netloc.lower()
            or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
            or (request.method != "GET" and not request.headers.get("origin"))):
        raise HTTPException(403, "请在自己的 Vitalis 页面继续")
    return request.cookies.get(_COOKIE, "")


@web.get("/zepp", response_class=HTMLResponse)
def zepp_device_page(request: Request) -> Response:
    """Public shell. An invitation stays in the URL fragment until JS removes it."""
    _require_login_origin(request, submission=False)
    nonce = secrets.token_urlsafe(18)
    return HTMLResponse(
        device_page(nonce, ZEPP_ACCOUNT_URL, mock=settings.zepp_mock),
        headers=_login_response_headers(nonce),
    )


@router.post("/device-invites", summary="创建仅用于认领设备的一次性邀请")
def invite_device(user_id: str = Depends(require_scope("manage"))) -> dict:
    origin = _origin()
    try:
        return {"login_origin": origin, **get_connection_service().create_device_invite(user_id)}
    except ConnectionOperationError as exc:
        raise connection_http_error(exc) from exc


@router.post("/device-revocations", summary="移除本人所有连接页设备与未用邀请，不撤销 Zepp 连接")
def revoke_devices(user_id: str = Depends(require_scope("manage"))) -> dict:
    get_connection_service().revoke_devices(user_id)
    return {"state": "revoked"}


@router.post("/device/claim", include_in_schema=False)
def claim_device(body: ClaimRequest, response: Response, device: str = Depends(_browser)) -> dict:
    try:
        secret = get_connection_service().claim_device(body.invite.get_secret_value(), device)
    except ConnectionOperationError as exc:
        raise connection_http_error(exc) from exc
    response.set_cookie(
        _COOKIE, secret, path=_PATH, max_age=int(DEVICE_LIFETIME.total_seconds()),
        httponly=True, secure=_origin().startswith("https://"), samesite="strict",
    )
    return {"state": "claimed"}


@router.get("/device/status", include_in_schema=False)
def device_status(device: str = Depends(_browser)) -> dict:
    try:
        return get_connection_service().device_status(device)
    except ConnectionOperationError as exc:
        raise connection_http_error(exc) from exc


@router.post("/device/forget", include_in_schema=False)
def forget_device(response: Response, device: str = Depends(_browser)) -> dict:
    get_connection_service().forget_device(device)
    response.delete_cookie(_COOKIE, path=_PATH, secure=_origin().startswith("https://"),
                           httponly=True, samesite="strict")
    return {"state": "forgotten"}


@router.post("/device/login", include_in_schema=False)
def device_login(body: PasswordLoginRequest, device: str = Depends(_browser),
                 login_adapter=Depends(_login_adapter)) -> dict:
    if login_adapter is None:
        raise HTTPException(409, "演示环境不登录", headers={"X-Login-Failure": "mock_only"})
    try:
        get_connection_service().device_login(
            device, body.account, body.password.get_secret_value(),
            country_code=body.country_code, login_provider=login_adapter,
        )
    except ConnectionOperationError as exc:
        raise connection_http_error(exc) from exc
    return {"state": "connected"}
