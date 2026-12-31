"""Offline v3 contract and read-only workflow."""
import json
from datetime import date, timedelta

import httpx
import pytest

from vitalis.adapters.xunji import XunjiFiles, query_training
from vitalis.application.xunji import TrainingReview, XunjiError
from vitalis.config import settings

DAY = date(2026, 4, 1)
KEY = "synthetic-key-only"
MOVEMENT = {"name": "卧推", "sets": [{"weight": "35.5", "unit": "kg", "reps": "8", "done": True}]}
SESSION = {"datestr": DAY.isoformat(), "movements": [MOVEMENT], "note": "private", "localid": "private"}
WATCH = {"exercise_name": "卧推", "weight_value": 35.5, "weight_unit": "kg", "repetitions": 8,
         "source": "lap_62", "vendor_exercise_code": 6}
WORKOUT = {"source": "zepp", "workout_id": "w1", "started_at": "2026-04-01T02:00:00Z",
           "strength_details": {"strength_sets": [WATCH], "fetched_at": "2026-04-01T03:00:00Z"}}


def payload():
    return {"success": True, "res": {"datestr": DAY.isoformat(), "truncated": False,
                                   "include_full_data": True, "trains": [SESSION]}}


def test_query_is_single_full_read_without_credentials_in_url_or_body():
    def handle(request):
        assert request.method == "POST"
        assert str(request.url) == "https://trains.xunjiapp.cn/open/v3/train/query"
        assert request.headers["authorization"] == f"Bearer {KEY}"
        assert json.loads(request.content) == {"datestr": DAY.isoformat(), "include_full_data": True}
        return httpx.Response(200, json=payload())
    assert query_training(KEY, DAY, transport=httpx.MockTransport(handle))["trains"] == [SESSION]


@pytest.mark.parametrize("status,code", [(401, 403), (403, 403), (429, 429), (302, 502), (500, 502), (200, 502)])
def test_reject_errors_no_redirect_replay_or_message_leak(status, code):
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(status, headers={"Location": "https://example.invalid"},
                              json={"success": False, "message": KEY, "retry_after_ms": 36001})
    with pytest.raises(XunjiError) as info:
        query_training(KEY, DAY, transport=httpx.MockTransport(handle))
    assert len(calls) == 1 and info.value.status == code and KEY not in str(info.value)
    if code == 429:
        assert info.value.retry_after == 37


@pytest.mark.parametrize("change", [
    {"datestr": "2026-04-02"}, {"include_full_data": False}, {"trains": [None]},
    {"trains": [dict(SESSION, datestr="2026-04-02")]},
    {"trains": [dict(SESSION, movements=[{"sets": "broken"}])]},
])
def test_bad_full_response_is_not_an_empty_day(change):
    reply = payload()
    reply["res"].update(change)
    with pytest.raises(XunjiError):
        query_training(KEY, DAY, transport=httpx.MockTransport(lambda _: httpx.Response(200, json=reply)))


@pytest.fixture()
def review(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "zepp_mock", False)
    files = XunjiFiles(tmp_path / "connection")
    calls = []
    def query(key, day):
        assert key == KEY
        calls.append(day)
        return payload()["res"]
    current = [WORKOUT.copy()]
    def workouts(owner, **params):
        assert params["start"] == params["end"] == DAY
        assert owner == "a" and params["family"] == "strength" and params["source"] == "zepp"
        return {"workouts": current, "total": len(current), "coverage": {"truncated": False}}
    service = TrainingReview(files, lambda user: "account-" + user, workouts, query, "Asia/Shanghai",
                             movements=lambda _: {"movements": [{"name": "卧推"}], "custom_movements": []},
                             zepp={6: ("卧推", "bench_press")}, revision="test")
    return service, files, current, calls


def test_binding_is_encrypted_and_scoped_to_account(review):
    service, files, _, calls = review
    service.connect("a", KEY, DAY)
    assert calls == [DAY]
    assert KEY not in files.path.read_text()
    with pytest.raises(XunjiError):
        service.compare("b", DAY)
    service.account_for = lambda _: "replacement"
    with pytest.raises(XunjiError):
        service.compare("a", DAY)
    with pytest.raises(XunjiError):
        service.connect("a", KEY, DAY)
    assert calls == [DAY]


def test_bad_key_never_saved_and_mock_fails_closed(review, monkeypatch):
    service, files, _, calls = review
    with pytest.raises(XunjiError):
        service.connect("a", "bad\nkey", DAY)
    monkeypatch.setattr(settings, "zepp_mock", True)
    with pytest.raises(XunjiError):
        service.connect("a", KEY, DAY)
    assert calls == [] and not files.path.exists()


def test_review_reuses_encrypted_day_read_but_recomputes_late_watch_sets(review):
    service, files, current, calls = review
    service.connect("a", KEY, DAY)
    value = service.compare("a", DAY)
    assert value["summary"]["same"] == 1 and value["state"] == "ready"
    assert value["range"]["day_semantics"] == "activity_day"
    assert value["xunji"]["fetched_at"] and value["watch"]["fetched_at"]
    assert all(x not in json.dumps(value) for x in (KEY, "private"))
    current[0] = dict(WORKOUT, strength_details={"strength_sets": [WATCH, WATCH]})
    assert service.compare("a", DAY)["summary"]["watch_sets"] == 2
    assert calls == [DAY]
    for path in files.path.parent.iterdir():
        assert KEY not in path.read_text() and "卧推" not in path.read_text()


@pytest.mark.parametrize("condition", ["missing", "multiple", "truncated", "nested", "no_detail", "empty", "many"])
def test_incomplete_or_ambiguous_does_not_claim_a_pair(review, condition):
    service, _, current, _ = review
    data = payload()["res"]
    if condition == "missing":
        current.clear()
    elif condition == "multiple":
        current *= 2
    elif condition == "truncated":
        data["truncated"] = True
    elif condition == "nested":
        data["trains"] = [dict(SESSION, movements=[dict(MOVEMENT, truncated=True)])]
    elif condition == "no_detail":
        current[0] = dict(WORKOUT, strength_details={"strength_sets": []})
    elif condition == "empty":
        data["trains"] = []
    else:
        data["trains"] *= 2
    service.query = lambda key, day: data
    service.connect("a", KEY, DAY)
    result = service.compare("a", DAY)
    assert "summary" not in result and result["state"] in ("partial", "no_data", "ambiguous")


def test_worker_prepares_once_for_new_watch_data(review):
    service, _, current, calls = review
    service.connect("a", KEY, DAY - timedelta(days=1))
    current.clear()
    assert not service.prepare(DAY)
    assert calls == [DAY - timedelta(days=1)]
    current.append(WORKOUT)
    assert service.prepare(DAY)
    assert not service.prepare(DAY)
    assert calls == [DAY - timedelta(days=1), DAY]
    assert service.compare("a", DAY)["state"] == "ready"


def test_order_suggestions_keep_extra_bodyweight_separate_and_zero_unresolved():
    from vitalis.application.xunji_compare import order_candidates
    extra = dict(WATCH, exercise_name="俯卧撑", weight_value=0, weight_basis="bodyweight")
    watch = [dict(WATCH, exercise_name="杠铃卧推")] * 2 + [extra] * 3 + [
        dict(WATCH, exercise_name="拉力器", weight_value=0)]
    recorded = [dict(MOVEMENT, sets=MOVEMENT["sets"] * 2), dict(MOVEMENT, name="拉力器下拉")]
    result = order_candidates(watch, recorded)
    assert result["compared"] == 3 and result["same_reps"] == 3
    assert result["same_weight"] == 2 and result["unresolved_zero"] == 1
    assert result["blocks"][1]["xunji_name"] is None
    assert result["blocks"][2]["sets"][0]["weight"] == "zero_unresolved"
    assert result["blocks"][2]["sets"][0]["watch"]["weight"] == 0


def test_never_shift_ambiguous_same_size_blocks():
    from vitalis.application.xunji_compare import order_candidates
    assert order_candidates([WATCH, dict(WATCH, exercise_name="平板卧推")], [MOVEMENT])["compared"] == 0


def test_xunji_route_is_user_scoped_no_store_and_never_echoes_api_key(client, monkeypatch):
    from vitalis.entrypoints.api.routes import xunji
    class Example:
        def compare(self, user, day):
            assert user == "user-x" and day == DAY
            raise XunjiError(429, retry_after=39)
    monkeypatch.setattr(xunji, "get_xunji_review", lambda: Example())
    path = "/api/xunji/comparison?day=2026-04-01"
    assert client.get(path).status_code == 401
    response = client.get(path, headers={"X-User-Id": "user-x"})
    assert response.status_code == 429 and response.headers["retry-after"] == "39"
    assert "no-store" in response.headers["cache-control"]
    assert response.json()["failure_code"] == "rate_limited"
    assert client.post(path, headers={"X-User-Id": "user-x"}).status_code == 405


def test_read_command_requires_explicit_day(monkeypatch):
    from vitalis import api_client
    monkeypatch.setenv("VITALIS_API_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(api_client, "access_token", lambda: "test")
    monkeypatch.setattr(api_client, "request", lambda method, path, token, params: (method, path, params))
    args = ["query", "xunji-comparison"]
    with pytest.raises(api_client.ClientError):
        api_client.run(api_client.parse_args(args))
    assert api_client.run(api_client.parse_args(args + ["--day", DAY.isoformat()])) == (
        "GET", "xunji/comparison", {"day": DAY.isoformat()})
