"""Synthetic, purpose-bound browser sessions for the fixed Zepp connection page."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import re
import shutil
import subprocess

import pytest

from vitalis.adapters.persistence import HealthRepository, session_scope
from vitalis.adapters.persistence.models import ZeppPairingSession
from vitalis.adapters.zepp.login import ZeppLoginResult
from vitalis.config import settings
from vitalis.entrypoints.api.app import app
from vitalis.entrypoints.api.routes import connect


BASE = "/api/connect/zepp/device"
ORIGIN = "https://private.example"
HEADERS = {"Host": "private.example", "Origin": ORIGIN, "X-Forwarded-Proto": "https"}
COOKIE = "vitalis_zepp_device"
FORM = {"account": "synthetic@example.test", "password": "synthetic-never-logged", "country_code": "CN"}


@pytest.fixture(autouse=True)
def configured_origin(monkeypatch):
    monkeypatch.setattr(settings, "public_url", ORIGIN)


@pytest.fixture()
def provider():
    calls = []

    def login(account, password, *, country_code):
        assert (account, password, country_code) == tuple(FORM.values())
        calls.append(True)
        return ZeppLoginResult(
            source_user_id=stub.vendor, region_host="api-mifitcn.zepp.com",
            app_token="synthetic-vendor-data", login_token="synthetic-renewal",
        )

    stub = SimpleNamespace(login=login, calls=calls, vendor="test-vendor")
    app.dependency_overrides[connect._login_adapter] = lambda: stub
    try:
        yield stub
    finally:
        app.dependency_overrides.pop(connect._login_adapter, None)


def invite(client, owner):
    response = client.post(BASE + "-invites", headers={"X-User-Id": owner})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["login_origin"] == ORIGIN
    assert set(data) == {"invite_url", "login_origin", "expires_at"}
    return re.fullmatch(r"/zepp#invite=([a-zA-Z0-9_-]{43})", data["invite_url"])[1]


def claim(client, key, headers=HEADERS):
    response = client.post(BASE + "/claim", headers=headers, json={"invite": key})
    assert response.status_code == 200, response.text
    cookie = response.cookies[COOKIE]
    assert key not in response.text and cookie not in response.text
    assert all(s in response.headers["set-cookie"] for s in
               ("HttpOnly", "SameSite=strict", "Path=" + BASE, "Max-Age=2592000"))
    return {**headers, "Cookie": COOKIE + "=" + cookie}


def status(client, headers):
    response = client.get(BASE + "/status", headers=headers)
    assert response.status_code == 200, response.text
    assert "no-store" in response.headers["cache-control"]
    return response.json()


def test_portal_opens_without_collecting_secrets_and_only_manage_can_mint(client, issue_token):
    page = client.get("/zepp", headers=HEADERS)
    assert page.status_code == 200
    assert "认领" in page.text and "history.replaceState" in page.text
    assert all(s not in page.text for s in ("extension.zip", "Zepp App", "localStorage", "sessionStorage"))
    assert "no-store" in page.headers["cache-control"]
    assert page.headers["referrer-policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert "set-cookie" not in page.headers
    assert client.get(BASE + "/status", headers=HEADERS).status_code == 401
    assert client.post(BASE + "-invites").status_code == 401
    read = {"Authorization": "Bearer " + issue_token("device-read-only", {"read", "coach", "feedback"})}
    for endpoint in ("-invites", "-revocations"):
        assert client.post(BASE + endpoint, headers=read).status_code == 403


def test_claim_is_explicit_one_time_and_scoped_to_a_single_device(client):
    owner = "device-claim"
    key = invite(client, owner)
    with session_scope() as db:
        row = db.query(ZeppPairingSession).filter_by(user_id=owner).one()
        assert key not in row.id
        stored = row.id
    assert client.get("/zepp#invite=" + key, headers=HEADERS).status_code == 200
    assert client.get(BASE + "/claim", headers=HEADERS).status_code == 405
    assert client.get("/api/connect/zepp/pair/" + stored).status_code == 404
    result = client.post(BASE + "/claim", headers=HEADERS, json={"invite": key})
    assert result.status_code == 200
    assert "Secure" in result.headers["set-cookie"] and "Domain=" not in result.headers["set-cookie"]
    secret = result.cookies[COOKIE]
    assert secret != key
    h = {**HEADERS, "Cookie": COOKIE + "=" + secret}
    assert client.post(BASE + "/claim", headers=HEADERS, json={"invite": key}).status_code in {404, 410}
    snapshot = status(client, h)
    assert snapshot["state"] == "not_connected"
    assert client.get("/api/data-status", headers=h).status_code == 401
    assert client.post("/api/connect/zepp/pair", headers=h).status_code == 401
    assert client.get("/api/data-status", headers={"Authorization": "Bearer " + secret}).status_code == 401
    with session_scope() as db:
        rows = db.query(ZeppPairingSession).filter_by(user_id=owner).all()
        assert all(key not in row.id and secret not in row.id for row in rows)
        assert not HealthRepository(db).sync_attempts(owner)
        device_keys = [row.id for row in rows]
        for row in rows:
            assert row.id != stored or row.status not in {"waiting", "failed"}
            assert row.id not in str(snapshot)
    for raw in (secret, key, stored, *device_keys):
        assert client.get("/api/connect/zepp/pair/" + raw).status_code == 404
        assert client.post("/api/connect/zepp/pair/" + raw + "/login",
                           json=FORM, headers=HEADERS).status_code != 200


@pytest.mark.parametrize("changes", [
    {"Origin": "https://different.example"}, {"Origin": None},
    {"Host": "untrusted.example"}, {"X-Forwarded-Proto": "http"},
    {"Sec-Fetch-Site": "cross-site"},
])
def test_origin_mismatch_never_consumes_invite(client, changes):
    key = invite(client, "origin-device-" + next(iter(changes)) + str(len(str(changes))))
    headers = {k:v for k,v in {**HEADERS, **changes}.items() if v is not None}
    blocked = client.post(BASE + "/claim", headers=headers, json={"invite": key})
    assert blocked.status_code in {403, 503}
    assert "set-cookie" not in blocked.headers and key not in blocked.text
    assert status(client, claim(client, key))["state"] == "not_connected"


def test_cookie_scope_is_private_network_or_tls_only(client, monkeypatch):
    from vitalis.bootstrap import get_connection_service
    from vitalis.entrypoints.api.routes import zepp_device
    key = invite(client, "device-transport")
    isolated = get_connection_service(provider=SimpleNamespace(source="zepp"))
    monkeypatch.setattr(zepp_device, "get_connection_service", lambda: isolated)
    monkeypatch.setattr(settings, "env", "production")
    for origin in ("http://public.example", "http://127.0.0.1", ""):
        monkeypatch.setattr(settings, "public_url", origin)
        response = client.post(BASE + "/claim", json={"invite": key},
                               headers={"Host": origin.removeprefix("http://"), "Origin": origin})
        assert response.status_code in {403, 503}
    monkeypatch.setattr(settings, "public_url", "http://10.2.3.4")
    h = claim(client, key, {"Origin": settings.public_url, "Host": "10.2.3.4"})
    assert status(client, h)["state"] == "not_connected"


def test_already_connected_needs_no_password_or_sync_and_never_exposes_personal_data(client, provider):
    owner = "existing-on-device"
    key = invite(client, owner)
    with session_scope() as db:
        from vitalis.domain.models import AuthToken
        HealthRepository(db).save_token(AuthToken(
            user_id=owner, source="zepp", source_user_id="existing-device-vendor",
            access_token="synthetic-existing-session",
        ))
    h = claim(client, key)
    data = status(client, h)
    assert data["state"] == "connected" and data["sync"] is None
    assert all(v not in str(data) for v in (owner, "existing-device-vendor", "synthetic-existing-session"))
    assert client.post(BASE + "/login", headers=h, json=FORM).status_code == 409
    assert not provider.calls
    with session_scope() as db:
        assert not HealthRepository(db).sync_attempts(owner)
    lost = client.post(BASE + "/forget", headers=h, json={})
    assert lost.status_code == 200 and "Max-Age=0" in lost.headers["set-cookie"]
    assert client.get(BASE + "/status", headers=h).status_code == 401
    assert client.post(BASE + "/login", headers=h, json=FORM).status_code == 401
    with session_scope() as db:
        assert HealthRepository(db).get_token(owner).access_token == "synthetic-existing-session"


def test_first_login_and_only_same_account_can_reconnect(client, provider):
    owner = "device-flow"
    provider.vendor = "device-flow-vendor"
    h = claim(client, invite(client, owner))
    login = client.post(BASE + "/login", headers=h, json=FORM)
    assert login.status_code == 200, login.text
    assert len(provider.calls) == 1
    data = status(client, h)
    assert data["state"] == "connected"
    assert data["sync"]["status"] == "queued"
    assert all(v not in str(data) + login.text for v in
               (owner, provider.vendor, FORM["password"], FORM["account"], "synthetic-vendor-data", "synthetic-renewal"))
    assert client.post(BASE + "/login", headers=h, json=FORM).status_code == 409
    with session_scope() as db:
        repo = HealthRepository(db)
        first, = repo.sync_attempts(owner)
        first_id = first.id
        assert first.window_end-first.window_start == timedelta(days=180)
        first.status = "partial"
    assert status(client, h)["state"] == "connected"
    assert client.post(BASE + "/login", headers=h, json=FORM).status_code == 409
    with session_scope() as db:
        repo = HealthRepository(db)
        repo.sync_attempt(first_id, user_id=owner).status = "needs_reauth"
    assert status(client, h)["state"] == "needs_reauth"
    provider.vendor = "other-device-vendor"
    failed = client.post(BASE + "/login", headers=h, json=FORM)
    assert failed.status_code == 409 and failed.headers["X-Login-Failure"] == "identity_conflict"
    assert status(client, h)["state"] == "needs_reauth"
    provider.vendor = "device-flow-vendor"
    assert client.post(BASE + "/login", headers=h, json=FORM).status_code == 200
    assert status(client, h)["state"] == "connected"
    with session_scope() as db:
        repo = HealthRepository(db)
        assert repo.get_token(owner).source_user_id == provider.vendor
        assert len(repo.sync_attempts(owner)) == 2
        assert repo.revoke_source_account(owner, "zepp")
    assert client.get(BASE + "/status", headers=h).status_code == 401
    assert client.post(BASE + "/login", headers=h, json=FORM).status_code == 401


def test_device_expiry_and_revocation_cannot_be_reversed_by_cookie(client):
    owner = "device-expire"
    key = invite(client, owner)
    with session_scope() as db:
        db.query(ZeppPairingSession).filter_by(user_id=owner).one().expires_at = datetime.now(UTC).replace(tzinfo=None)-timedelta(minutes=1)
    assert client.post(BASE + "/claim", headers=HEADERS, json={"invite": key}).status_code in (404, 410)
    h = claim(client, invite(client, owner))
    with session_scope() as db:
        for row in db.query(ZeppPairingSession).filter_by(user_id=owner).all():
            row.expires_at = datetime.now(UTC).replace(tzinfo=None)-timedelta(minutes=1)
    assert client.get(BASE + "/status", headers=h).status_code == 401
    h = claim(client, invite(client, owner))
    pending = invite(client, owner)
    assert client.post(BASE + "-revocations", headers={"X-User-Id": owner}).status_code == 200
    assert client.get(BASE + "/status", headers=h).status_code == 401
    assert client.post(BASE + "/claim", headers=HEADERS, json={"invite": pending}).status_code in (404, 410)


def test_device_cannot_change_owner_or_consume_the_other_users_invitation(client, provider):
    first = claim(client, invite(client, "device-account-first"))
    another = invite(client, "device-account-second")
    conflict = client.post(BASE + "/claim", headers=first, json={"invite": another})
    assert conflict.status_code == 409
    assert "set-cookie" not in conflict.headers
    second = claim(client, another)
    assert status(client, first)["state"] == "not_connected"
    assert status(client, second)["state"] == "not_connected"
    assert client.post(BASE + "-revocations", headers={"X-User-Id": "device-account-first"}).status_code == 200
    assert client.get(BASE + "/status", headers=first).status_code == 401
    assert status(client, second)["state"] == "not_connected"
    transient = client.post("/api/connect/zepp/pair", headers={"X-User-Id": "device-account-first"}).json()
    rejected = client.post(BASE + "/claim", headers=HEADERS, json={"invite": transient["pairing_code"]})
    assert rejected.status_code == 410
    assert client.get("/api/connect/zepp/pair/" + transient["pairing_code"]).json()["status"] == "waiting"
    rejected = client.post(BASE + "/login", headers=second, json={**FORM, "user_id": "device-account-first"})
    assert rejected.status_code == 422 and FORM["password"] not in rejected.text
    assert not provider.calls


def test_successful_renewal_supersedes_stale_auth_failure_and_status_never_decrypts(
    client, provider, monkeypatch
):
    from vitalis.domain.models import AuthToken
    owner = "device-user-renewed"
    provider.vendor = "device-vendor-renewed"
    h = claim(client, invite(client, owner))
    assert client.post(BASE + "/login", headers=h, json=FORM).status_code == 200
    with session_scope() as db:
        repo = HealthRepository(db)
        attempt, = repo.sync_attempts(owner)
        attempt.status = "needs_reauth"
    assert status(client, h)["state"] == "needs_reauth"
    with session_scope() as db:
        HealthRepository(db).save_token(AuthToken(
            user_id=owner, source="zepp", source_user_id=provider.vendor, access_token="synthetic-new-login",
        ))
    monkeypatch.setattr(HealthRepository, "get_token", lambda *_: pytest.fail("must not decrypt"))
    data = status(client, h)
    assert data["state"] == "connected" and data["sync"] is None
    assert client.post(BASE + "/login", headers=h, json=FORM).status_code == 409
    assert len(provider.calls) == 1


def test_portal_login_does_not_send_before_claim_or_after_rate_limit(client, provider, monkeypatch):
    from vitalis.adapters.zepp.login import ZeppLoginError
    monkeypatch.setattr(settings, "pairing_rate_limit_attempts", 1)
    def wrong(*args, **kwargs):
        provider.calls.append(True)
        raise ZeppLoginError("synthetic bad password", kind="auth", failure_code="invalid_credentials")

    provider.login = wrong
    assert client.post(BASE + "/login", headers=HEADERS, json=FORM).status_code == 401
    h = claim(client, invite(client, "device-wrong-password"))
    rejected = client.post(BASE + "/login", headers=h, json=FORM)
    assert rejected.status_code == 401 and rejected.headers["X-Login-Failure"] == "invalid_credentials"
    limited = client.post(BASE + "/login", headers=h, json=FORM)
    assert limited.status_code == 429 and int(limited.headers["Retry-After"]) > 0
    assert len(provider.calls) == 1
    assert FORM["password"] not in limited.text + rejected.text


def test_removing_phone_during_login_prevents_credential_publication(client, provider):
    owner = "device-race-forget"
    h = claim(client, invite(client, owner))
    before_login = provider.login

    def revoke_during_login(*args, **kwargs):
        from vitalis.bootstrap import get_connection_service
        get_connection_service().revoke_devices(owner)
        return before_login(*args, **kwargs)

    provider.login = revoke_during_login
    result = client.post(BASE + "/login", headers=h, json=FORM)
    assert result.status_code == 409
    with session_scope() as db:
        repo = HealthRepository(db)
        assert not repo.get_token(owner)
        assert not repo.sync_attempts(owner)
    assert client.get(BASE + "/status", headers=h).status_code == 401


def test_device_cli_builds_local_fragment_link_and_rejects_foreign_target(monkeypatch, capsys):
    import webbrowser
    from vitalis.entrypoints import cli
    monkeypatch.setenv("VITALIS_API_BASE_URL", ORIGIN)
    monkeypatch.setenv("VITALIS_ACCESS_TOKEN", "synthetic-admin")
    calls, opened = [], []
    invite_url = "/zepp#invite=" + "x"*43
    result = {"login_origin": ORIGIN, "invite_url": invite_url}
    monkeypatch.setattr("vitalis.api_client.request", lambda method,path,*a,**kw: calls.append((method,path)) or result)
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url) or True)
    assert cli.main(["connect-zepp", "--device"]) == 0
    assert calls == [("POST", "connect/zepp/device-invites")]
    assert opened == [ORIGIN + invite_url]
    result["invite_url"] = "//untrusted.example/zepp#invite=" + "x"*43
    assert cli.main(["connect-zepp", "--device"]) != 0
    assert len(opened) == 1
    output = capsys.readouterr()
    assert "x"*43 not in output.out + output.err


@pytest.mark.skipif(not shutil.which("node"), reason="needs the browser script runner")
def test_opening_an_invite_in_an_existing_tab_scrubs_fragment_without_claiming(client):
    page = client.get("/zepp", headers=HEADERS)
    script = re.search(r'<script nonce="[^"]+">(.*?)</script>', page.text, re.S)[1]
    harness = """
const assert = require("node:assert/strict");
const elements = {}, handlers = {}, requests = [];
const el = id => elements[id] ??= {
  hidden:true, getAttribute(){return "link";}, setAttribute(){}, replaceChildren(){}
};
global.window = {addEventListener(k,fn){handlers[k]=fn;}};
global.document = {getElementById:el,addEventListener(){}};
global.location = {hash:"",search:""};
global.history = {replaceState(a,b,url){assert.equal(url,"/zepp");location.hash="";}};
global.fetch = async (url, options) => {
  requests.push([url,options]);
  return {status: options.method==="POST"?410:401, ok:false};
};
"""
    scenario = """
setImmediate(async () => {
  assert.equal(requests.length,1);
  assert.equal(requests[0][1].method,"GET");
  const code = "z".repeat(43);
  location.hash = "#invite=" + code;
  handlers.hashchange();
  assert.equal(location.hash,"");
  assert.equal(el("claim").hidden,false);
  assert.equal(requests.length,1);
  el("claim").onclick();
  el("claim").onclick();
  await new Promise(r=>setImmediate(r));
  assert.equal(requests.length,2);
  const [path, options] = requests[1];
  assert.equal(path,"/api/connect/zepp/device/claim");
  assert.equal(JSON.parse(options.body).invite,code);
  assert.match(el("notice").textContent,/已使用或已过期/);
});
"""
    result = subprocess.run(["node", "-"], input=harness+script+scenario, capture_output=True,
                            encoding="utf-8", timeout=8)
    assert result.returncode == 0, result.stderr
