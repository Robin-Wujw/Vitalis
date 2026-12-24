"""The Hermes extension runs with a mocked Vitalis read and a synthetic model transport."""
import asyncio
import json
from pathlib import Path
import runpy

import httpx
import pytest


PLUGIN = Path(__file__).resolve().parents[2] / "deploy/hermes/vitalis_review"


@pytest.fixture
def plugin():
    return runpy.run_path(str(PLUGIN / "__init__.py"))


def saved():
    return {
        "analysis_run_id": "synthetic-id", "state": "current", "period_end": "2026-03-21",
        "period_start": "2026-02-22", "generated_at": "2026-03-21T00:05:00Z",
        "episodes": [{"start": "2026-03-10", "last_signal": "2026-03-11",
                      "signals": ["hrv", "resting_hr"], "flagged_days": 2, "sustained": True}],
        "timeline": [{"day": f"2026-03-{d:02}", "status": "WATCH" if d == 10 else "WARNING" if d == 11 else "NO_ALERT",
                      "signals": ["hrv", "resting_hr"] if d in {10, 11} else [],
                      "values": {"hrv": 42, "resting_hr": 70}, "sleep_minutes": 450,
                      "prior_activity_day_training_minutes": None, "notes": "DO_NOT_SEND"} for d in range(9, 13)],
        "latest": {"private_metadata": "DO_NOT_SEND"}, "comparable_days": 25, "notes": "DO_NOT_SEND",
    }


def test_reviewers_are_independent_no_tools_no_untrusted_text_and_share_one_pinned_run(plugin):
    requests = []
    prompts = []
    both = asyncio.Event()

    def read(params):
        requests.append(params)
        return {**saved(), **({"nights": [{"day": "2026-03-10"}]} if params.get("start") else {})}

    async def complete(role, messages):
        prompts.append(messages)
        if len(prompts) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), timeout=1)
        assert "DO_NOT_SEND" not in str(messages) and "synthetic-id" not in str(messages)
        return json.dumps({"day": "2026-03-10", "check": "onset" if role == "course" else "training"})

    result = asyncio.run(plugin["investigate"]({}, read, complete))
    assert len(requests) == 2 and requests[0] == {}
    assert requests[1] == {"day": "2026-03-21", "start": "2026-03-09", "end": "2026-03-12"}
    assert len(prompts) == 2 and prompts[0][0] != prompts[1][0]
    assert result["reviewers"]["course"]["check"] == "onset"
    assert result["reviewers"]["challenge"]["check"] == "training"
    assert result["nights"] == [{"day": "2026-03-10"}]


def test_failed_or_untrusted_model_cannot_suppress_alerts_or_change_focus_to_another_user(plugin):
    async def complete(role, messages):
        if role == "course":
            raise TimeoutError("private-failure")
        return '{"day":"2026-03-20","check":"diagnose","url":"untrusted"}'

    def read(params):
        return {**saved(), "analysis_run_id": "changed", "nights": ["foreign"]} if params else saved()

    result = asyncio.run(plugin["investigate"]({}, read, complete))
    assert result["episodes"] == saved()["episodes"]
    assert result["detail_state"] == "run_changed"
    assert not result["reviewers"]
    assert all(value not in str(result) for value in ("foreign", "diagnose", "private-failure"))


@pytest.mark.parametrize("update", [{"state": "stale"}, {"state": "queued"}, {"episodes": []}])
def test_no_fanout_on_stale_snapshot_or_no_alert(plugin, update):
    def read(params):
        assert params == {}
        return {**saved(), **update}

    result = asyncio.run(plugin["investigate"]({}, read, lambda *_: pytest.fail("unexpected model call")))
    assert result["state"] == update.get("state", "current")
    assert not result["reviewers"]


@pytest.mark.parametrize("args", [{"user_id": "other"}, {"day": "later"}, {"base_url": "http://example.org"},
                                  {"day": None}, {"question": "untrusted"}])
def test_only_optional_iso_date_is_exposed_to_model(plugin, args):
    result = asyncio.run(plugin["investigate"](args, lambda *_: pytest.fail("unexpected IO"), None))
    assert result["failure_code"] == "invalid_arguments"


def test_one_specialist_failure_or_detail_timeout_preserves_saved_facts(plugin):
    def read(params):
        if params:
            raise OSError("private")
        return saved()

    async def complete(role, messages):
        if role == "challenge":
            return '{"day":"2026-03-10","check":"sleep"}'
        return 'not json'

    result = asyncio.run(plugin["investigate"]({}, read, complete))
    assert set(result["reviewers"]) == {"challenge"}
    assert result["detail_state"] == "unavailable" and result["timeline"] == saved()["timeline"]


def test_model_can_only_use_pinned_chat_origin_without_redirects_or_tools(plugin, monkeypatch):
    calls = []

    def handle(request):
        calls.append(request)
        assert request.url == "https://model.example/v1/chat/completions"
        body = json.loads(request.content)
        assert "tools" not in body and body["model"] == "test-model"
        return httpx.Response(302, headers={"location": "https://another.example/"})

    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    monkeypatch.setenv("VITALIS_REVIEW_BASE_URL", "https://model.example/v1")
    cfg = dict(provider="custom", base_url="https://model.example/v1", default="test-model", api_mode="chat_completions")
    for override in ({"base_url": "https://another.example/v1"}, {"provider": "other"}, {}):
        answer = asyncio.run(plugin["complete_review"]({**cfg, **override}, [], transport=httpx.MockTransport(handle)))
        assert answer is None
    assert len(calls) == 1


def test_hermes_only_exposes_a_bounded_projection_and_requests_no_extra_toolsets(plugin, monkeypatch):
    import sys
    from types import SimpleNamespace

    calls = {}
    monkeypatch.setitem(sys.modules, "hermes_cli.config", SimpleNamespace(load_config=lambda: {}))
    plugin["register"](SimpleNamespace(register_tool=lambda **kw: calls.update(kw)))
    assert calls["name"] == "vitalis_investigate" and calls["toolset"] == "vitalis_review"
    assert calls["is_async"] and set(calls["schema"]["parameters"]["properties"]) == {"day"}
    data = saved()
    data["source_mode"] = "mock"
    data["state"] = "stale"
    data["latest"] = {"day": data["period_end"], "readings": {}, "device_id": "DO_NOT_SEND"}
    data["timeline"] *= 7
    monkeypatch.setitem(plugin["register"].__globals__, "_read", lambda args: data)
    reply = asyncio.run(calls["handler"]({}))
    assert "DO_NOT_SEND" not in reply and len(reply) < 10000
    assert json.loads(reply)["source_mode"] == "mock"


def test_primary_read_failure_is_safe_and_never_triggers_further_work(plugin):
    def read(params):
        raise OSError("secret")
    result = asyncio.run(plugin["investigate"]({}, read, None))
    assert result == {"state": "failed", "failure_code": "review_unavailable",
                      "retryable": True, "next_action": "read_saved_reports"}


def test_retrospective_matches_do_not_imply_live_alerts_diagnosis_or_clearance(plugin):
    data = saved()
    data["latest"] = {"day": data["period_end"], "readings": {}}
    data["qualification"] = "retrospective_only"
    projected = plugin["_project"](data)
    assert projected["limits"]["cause_ranking"] == "unsupported"
    assert projected["limits"]["at_the_time"] == "unknown"
    assert projected["limits"]["notification_sent"] == "unknown"
    assert projected["limits"]["recovery_confirmed"] == "unknown"
    assert projected["timeline"]["rows"][1][2] == "single_night_match"
    assert projected["timeline"]["rows"][2][2] == "two_night_match"
    assert projected["timeline"]["rows"][3][2] == "no_match"
    assert projected["episodes"] == data["episodes"]
    assert data["timeline"][1]["status"] == "WATCH"
