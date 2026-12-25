"""Synthetic browser handoff and recovery. No Zepp, SMS or PushPlus calls."""
from datetime import UTC, datetime, timedelta
from io import StringIO
import json
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from vitalis.adapters.persistence import HealthRepository, session_scope
from vitalis.config import settings
from vitalis.entrypoints.api.routes import connect


def pair(client, user, days=None):
    response = client.post("/api/connect/zepp/pair", headers={"X-User-Id": user},
                           params={"sync_days": days} if days is not None else {})
    assert response.status_code == 200
    return response.json()


def test_handoff_is_one_private_session_with_actual_window_and_no_host_derived_qr(client, monkeypatch):
    user = "private-handoff-user"
    monkeypatch.setattr(settings, "public_url", "https://vitalis.example.org")
    headers = {"host": "untrusted.example", "X-Forwarded-Proto": "https"}
    calls = []
    monkeypatch.setattr(connect, "_qr_png", lambda content: calls.append(content) or b"synthetic")
    pairing = pair(client, user, 7)
    url = pairing["login_url"]
    assert pairing["login_origin"] == "https://vitalis.example.org"
    for _ in range(2):
        page = client.get(url, headers=headers)
        assert page.status_code == 200
        assert "data:image/png;base64," in page.text
        assert 'method="post"' in page.text
        assert "7 天" in page.text and "180 天" not in page.text
        assert user not in page.text and "untrusted.example" not in page.text
        assert "ZeroTier" not in page.text
        assert "no-store" in page.headers["cache-control"]
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert calls == ["https://vitalis.example.org" + url] * 2
    from vitalis.adapters.persistence.models import ZeppPairingSession
    with session_scope() as db:
        assert db.query(ZeppPairingSession).filter_by(user_id=user).count() == 1


def test_localhost_login_never_invites_phone_to_its_own_loopback(client, monkeypatch):
    monkeypatch.setattr(settings, "public_url", "")
    pairing = pair(client, "localhost-handoff", 1)
    page = client.get(pairing["login_url"], headers={"host": "attacker.example"})
    assert "data:image/png;base64," not in page.text
    assert "attacker.example" not in page.text
    assert pairing["login_origin"] is None
    assert "ZeroTier" not in page.text


def test_expired_page_has_a_human_error_while_api_preserves_machine_contract(client):
    pairing = pair(client, "expired-handoff")
    with session_scope() as db:
        HealthRepository(db).pairing_session(pairing["pairing_code"]).expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
    for path, expected in (
        (pairing["login_url"], 410),
        ("/api/connect/zepp/login?code=missing", 404),
        ("/api/connect/zepp/login", 404),
        (pairing["login_url"] + "&code=another", 404),
    ):
        page = client.get(path, headers={"Accept": "text/html,application/xhtml+xml"})
        assert page.status_code == expected and page.headers["content-type"].startswith("text/html")
        assert "重新" in page.text and "password" not in page.text and pairing["pairing_code"] not in page.text
        assert "no-store" in page.headers["cache-control"]
        machine = client.get(path, headers={"Accept": "application/json"})
        assert machine.status_code == expected and machine.json()["state"] == "failed"


def test_pairing_status_only_exposes_this_attempt_and_stops_on_partial(client):
    user = "handoff-progress"
    pairing = pair(client, user, 3)
    code = pairing["pairing_code"]
    path = f"/api/connect/zepp/pair/{code}"
    result = client.post(path + "/credentials", json={
        "cookie": '{"userid":"handoff-vendor","apptoken":"synthetic-value"}',
    })
    assert result.status_code == 200
    attempt_id = result.json()["sync_attempt_id"]
    with session_scope() as db:
        repo = HealthRepository(db)
        row = repo.sync_attempt(attempt_id, user_id=user)
        chunks = repo.sync_chunks(attempt_id, user_id=user)
        count = len(chunks)
        assert count > 2
        row.status = "running"
        row.lease_token = "synthetic-lease"
        row.lease_expires_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=2)
        chunks[0].status = "succeeded"
        chunks[1].status = "unavailable"
        # Attempt totals are not refreshed until the worker settles the run.
        assert row.completed_count == 0
    running = client.get(path).json()
    assert running["sync"] == {"status": "running", "completed": 2, "total": count, "next_retry_at": None}
    with session_scope() as db:
        row = HealthRepository(db).sync_attempt(attempt_id, user_id=user)
        row.status = "partial"
        row.lease_token = row.lease_expires_at = None
        row.completed_count = 2
    response = client.get(path)
    assert "no-store" in response.headers["cache-control"]
    data = response.json()
    assert data["sync"] == {"status": "partial", "completed": 2, "total": count, "next_retry_at": None}
    assert not data["progress"] and user not in response.text and "synthetic-value" not in response.text
    page = client.get(pairing["login_url"])
    assert "部分数据" in page.text and "全部完成" not in page.text
    assert "data:image/png;base64," not in page.text
    assert 'id="login-form"' not in page.text
    assert 'type="password"' not in page.text
    assert "handoff-vendor" not in page.text and user not in page.text
    with session_scope() as db:
        HealthRepository(db).sync_attempt(attempt_id, user_id=user).status = "needs_reauth"
    assert client.get(path).json()["sync"]["status"] == "needs_reauth"


def test_busy_lease_and_expired_lease_are_distinct_without_mutating_status(client):
    pairing = pair(client, "handoff-busy")
    code = pairing["pairing_code"]
    path = f"/api/connect/zepp/pair/{code}"
    with session_scope() as db:
        assert HealthRepository(db).claim_pairing_session(code)
    assert client.get(path).json()["status"] == "processing"
    from vitalis.entrypoints.api.app import app
    app.dependency_overrides[connect._login_adapter] = lambda: SimpleNamespace()
    try:
        response = client.post(path + "/login", json={"account": "simulated", "password": "synthetic-password"})
    finally:
        app.dependency_overrides.pop(connect._login_adapter)
    assert response.status_code == 409 and response.headers["x-login-failure"] == "busy"
    with session_scope() as db:
        row = HealthRepository(db).pairing_session(code)
        row.processing_started_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)
    assert client.get(path).json()["status"] == "waiting"
    with session_scope() as db:
        assert HealthRepository(db).pairing_session(code).status == "processing"


def test_pair_credentials_require_manage_and_cannot_be_cached(client, issue_token):
    path = "/api/connect/zepp/pair"
    token = issue_token("handoff-reader", {"read"})
    assert client.post(path, headers={"Authorization": f"Bearer {token}"}).status_code == 403
    created = client.post(path, headers={"X-User-Id": "handoff-manager"})
    assert "no-store" in created.headers["cache-control"]


def test_mock_server_never_contacts_vendor_for_password_login(client, monkeypatch):
    pairing = pair(client, "mock-no-contact")
    monkeypatch.setattr(connect, "get_zepp_login_adapter", lambda: pytest.fail("no real adapter in mock"))
    reply = client.post(pairing["login_path"], json={"account": "sample", "password": "synthetic"})
    assert reply.status_code == 409 and reply.headers["x-login-failure"] == "mock_only"
    assert client.get("/api/connect/zepp/pair/" + pairing["pairing_code"]).json()["status"] == "waiting"


def test_desktop_launch_passes_only_the_new_session_url_to_browser(monkeypatch, capsys):
    from vitalis.entrypoints import cli
    import webbrowser

    opened = []
    monkeypatch.setattr(cli, "_settings", lambda: pytest.fail("desktop pairing must not load server secrets"))
    code = "X" * 32
    calls = []

    def create(method, path, key, **kwargs):
        calls.append((method, path, kwargs))
        assert key == "synthetic-management"
        return dict(login_origin="https://personal.example", pairing_code=code, sync_days=7,
                    login_url="/api/connect/zepp/login?code=" + code)

    monkeypatch.setenv("VITALIS_API_BASE_URL", "https://personal.example")
    monkeypatch.setenv("VITALIS_ACCESS_TOKEN", "synthetic-management")
    monkeypatch.setattr("vitalis.api_client.request", create)
    monkeypatch.setattr(webbrowser, "open", lambda link: opened.append(link) or True)
    assert cli.main(["connect-zepp", "--sync-days", "7"]) == 0
    assert opened == ["https://personal.example/api/connect/zepp/login?code=" + code]
    assert len(calls) == 1 and calls[0][:2] == ("POST", "connect/zepp/pair")
    assert calls[0][2]["params"] == {"sync_days": 7}
    out = capsys.readouterr()
    assert code not in out.out + out.err and "synthetic-management" not in out.out + out.err


def test_terminal_qr_requires_interactive_output_and_never_prints_a_url(monkeypatch):
    import sys
    import qrcode
    from vitalis.entrypoints import cli

    code = "Z" * 32
    monkeypatch.setenv("VITALIS_API_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("VITALIS_ACCESS_TOKEN", "synthetic-management")
    created = []
    pairing = dict(login_origin="http://10.10.1.2", pairing_code=code, sync_days=3,
                   login_url="/api/connect/zepp/login?code=" + code)
    monkeypatch.setattr("vitalis.api_client.request", lambda *a, **kw: created.append(1) or pairing)
    out = StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    assert cli.main(["connect-zepp", "--qr"]) != 0 and not created
    out.isatty = lambda: True
    encoded = []
    monkeypatch.setattr(qrcode.QRCode, "add_data", lambda self, text: encoded.append(text))
    display_options = []
    monkeypatch.setattr(qrcode.QRCode, "print_ascii", lambda self, **kw: display_options.append(kw))
    assert cli.main(["connect-zepp", "--qr"]) == 0
    assert encoded == [pairing["login_origin"] + pairing["login_url"]]
    assert display_options == [{"tty": True}]
    assert code not in out.getvalue() and "synthetic-management" not in out.getvalue()


def test_renewal_network_failure_never_pushes_a_password_prompt(monkeypatch):
    from vitalis.application.connection import ConnectionOperationError
    from vitalis.scheduler import jobs

    class Repo:
        def __init__(self, db): pass
        def sync_attempts(self, *a, **kw): return [SimpleNamespace(status="needs_reauth")]
        def get_token(self, *a): return SimpleNamespace(refresh_token="synthetic")
        def delivery_alert(self, *a): return None

    def refresh(user, adapter):
        raise ConnectionOperationError("unavailable", kind="timeout")
    monkeypatch.setattr("vitalis.adapters.persistence.HealthRepository", Repo)
    monkeypatch.setattr(jobs, "_get_authorized_users", lambda: ["test"])
    monkeypatch.setattr(settings, "public_url", "https://private.example")
    monkeypatch.setattr("vitalis.bootstrap.get_zepp_login_adapter", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr("vitalis.bootstrap.get_connection_service", lambda: SimpleNamespace(
        refresh_login=refresh, create_pairing=lambda *a, **kw: pytest.fail("network issue is not a login refusal")))
    assert jobs.reauth_job() == 0


@pytest.mark.parametrize("origin", [
    "https://localhost:443", "http://127.0.0.1:8080", "http://0.0.0.0",
    "http://169.254.1.1", "http://public.example", "http://192.0.2.1",
    "https://example.org/another", "https://name:password@example.org",
    "https://wrong.example#@localhost", "https://example.org:88888", "file:///tmp/login",
    "https://[::1]", "https://[::ffff:127.0.0.1]", "https://sub.localhost", 42,
])
def test_handoff_never_targets_local_or_unsafe_origins(origin):
    from vitalis.entrypoints.zepp_origin import phone_origin
    assert phone_origin(origin) is None


def test_remote_cli_will_not_follow_another_hosts_login_link(monkeypatch, capsys):
    from vitalis.entrypoints import cli
    monkeypatch.setenv("VITALIS_ACCESS_TOKEN", "synthetic-management")
    monkeypatch.setenv("VITALIS_API_BASE_URL", "https://server.example")
    monkeypatch.setattr("vitalis.api_client.request", lambda *a, **kw: {
        "login_origin": "https://other.example", "pairing_code": "Y" * 32,
    })
    monkeypatch.setattr("webbrowser.open", lambda *args: pytest.fail("untrusted browser destination"))
    assert cli.main(["connect-zepp"]) == 1
    output = capsys.readouterr()
    assert "Y" * 32 not in output.out + output.err


def test_private_https_is_valid_and_cross_origin_submissions_are_still_rejected(monkeypatch):
    from fastapi import HTTPException
    from starlette.requests import Request
    monkeypatch.setattr(settings, "env", "production")
    monkeypatch.setattr(settings, "public_url", "https://10.1.2.3")
    for origin in (b"https://10.1.2.3", b"https://hostile.example"):
        request = Request({"type": "http", "scheme": "https", "path": "/",
                           "server": ("10.1.2.3", 443), "headers": [(b"origin", origin)]})
        if origin == b"https://10.1.2.3":
            connect._require_login_origin(request)
        else:
            with pytest.raises(HTTPException) as rejected:
                connect._require_login_origin(request)
            assert rejected.value.status_code == 403


def test_renewal_window_follows_local_midnight_and_skips_restricted_reads():
    from vitalis.application.connection import ConnectionService
    now = datetime(2026, 10, 17, 15, 58, tzinfo=UTC)
    service = ConnectionService(None, SimpleNamespace(source="zepp"), timezone_name="Asia/Shanghai")
    rows = []
    repo = SimpleNamespace(source_account_status=lambda *a: {"status": "active", "id": "bound"},
                           sync_attempts=lambda *a, **kw: rows)

    def sync(days, **kw):
        defaults = dict(source_account_id="bound", timezone="Asia/Shanghai", trigger="manual",
                        options={}, finished_at=now - timedelta(days=days),
                        window_end=now.replace(hour=16, minute=0) - timedelta(days=days))
        return SimpleNamespace(**{**defaults, **kw})

    rows.extend((sync(0, options={"streams": ["sleep"]}), sync(0, options={"workout_only": True}),
                 sync(0, options={"detail_only": True}), sync(1, timezone="UTC"),
                 sync(0, source_account_id="other"), sync(0, trigger="readiness_probe")))
    assert service._resume_days(repo, "owner", now, now) == 180
    rows.append(sync(4))
    assert service._resume_days(repo, "owner", now, now) == 5
    assert service._resume_days(repo, "owner", now, now + timedelta(hours=1)) == 6
    rows[:] = [sync(0)]
    assert service._resume_days(repo, "owner", now, now) == 2
    rows[:] = [sync(800)]
    assert service._resume_days(repo, "owner", now, now) == 730


def test_pairing_never_recommends_resetting_password_on_provider_timeout(client):
    from vitalis.entrypoints.api.app import app
    from vitalis.adapters.zepp.login import ZeppLoginError

    pairing = pair(client, "phone-network-timeout")

    def timeout(*args, **kwargs):
        raise ZeppLoginError("unavailable", kind="timeout", failure_code="timeout")

    app.dependency_overrides[connect._login_adapter] = lambda: SimpleNamespace(login=timeout)
    try:
        r = client.post(pairing["login_path"], json={"account": "example", "password": "synthetic"})
    finally:
        app.dependency_overrides.pop(connect._login_adapter)
    assert r.status_code == 504 and r.headers["x-login-failure"] == "timeout"
    response = client.get("/api/connect/zepp/pair/" + pairing["pairing_code"])
    assert response.json()["status"] == "failed"
    assert "重置密码" not in response.json()["message"]


def test_scan_entry_opens_first_party_login_without_plugin_instructions(client):
    pairing = pair(client, "existing-scan-entry")
    page = client.get(pairing["scan_url"])
    assert page.status_code == 200 and 'id="login-form"' in page.text
    assert "extension.zip" not in page.text and "扩展" not in page.text
    assert "Zepp App" not in page.text
    assert page.headers["cache-control"].startswith("no-store")


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js for the inline browser client")
def test_page_recovers_lost_post_without_replaying_credentials(client):
    pairing = pair(client, "handoff-browser-state", 3)
    page = client.get(pairing["login_url"]).text
    script = re.search(r'<script nonce="[^"]+">(.*?)</script>', page, re.S).group(1)
    harness = """
const assert = require('node:assert/strict');
const elements = {};
const element = id => elements[id] ??= {
  value: '', hidden: false, disabled: false, open: false, textContent: '',
  addEventListener(name, fn) { this[name] = fn; }, setAttribute() {}, reset() {}
};
global.location = {href:'https://example.test/?code=synthetic'};
global.document = {getElementById:element, querySelectorAll:()=>[], addEventListener() {}};
global.window = {addEventListener() {}};
global.setInterval = () => 0;
let timer;
global.setTimeout = fn => {timer=fn; return 1};
global.clearTimeout = () => {timer=null};
let posts=0;
let state='running';
global.fetch = async (url, options) => {
  if (options.method==='POST') { posts++; throw Error('lost response') }
  return {ok:true,status:200,json:async()=>({status:'connected',sync:{status:state,completed:2,total:6}})};
};
"""
    scenario = """
(async () => {
  element('password').value='sample';
  await element('login-form').submit({preventDefault(){}});
  assert.equal(element('password').value,'');
  assert.equal(element('fields').disabled,true);
  await timer();
  assert.equal(element('login-form').hidden,true);
  assert.equal(element('bar').value,2);
  assert.equal(element('bar').max,6);
  state='partial';
  await timer();
  assert.match(element('message').textContent,/部分数据/);
  assert.equal(timer,null);
  assert.equal(posts,1);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    proc = subprocess.run(["node", "-"], input=harness+script+scenario, encoding="utf-8",
                          capture_output=True, timeout=8)
    assert proc.returncode == 0, proc.stderr
