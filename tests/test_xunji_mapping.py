"""Synthetic catalog, binding and comparison regression examples."""
import json
from datetime import date

import httpx
import pytest

from vitalis.adapters.xunji import XunjiFiles, query_movements
from vitalis.application.xunji import TrainingReview, XunjiError
from vitalis.config import settings

DAY = date(2026, 3, 14)
RULE = {"code": 901, "zepp_name": "练习甲", "xunji_name": "器械练习乙"}
ALL = {"version": 3, "movements": [{"name": "器械练习乙"}, {"name": "练习丙"}], "custom_movements": []}


def test_only_request_catalog_and_reject_partial():
    def read(payload):
        def handle(req):
            assert str(req.url) == "https://trains.xunjiapp.cn/open/v3/train/movements"
            assert req.method == "POST" and json.loads(req.content) == {}
            assert req.headers["Authorization"] == "Bearer fake"
            return httpx.Response(200, json={"success": True, "res": payload})
        return query_movements("fake", transport=httpx.MockTransport(handle))
    assert read(ALL)["movements"] == ALL["movements"]
    for data in (dict(ALL, truncated=True), dict(ALL, movements=[]), dict(ALL, custom_movements=[{}]),
                 dict(ALL, movements=[None]), {"movements": []}):
        with pytest.raises(XunjiError):
            read(data)


def watch(code, name, reps=10, weight=0):
    return {"source": "lap_62", "exercise_name": name, "vendor_exercise_code": code,
                "weight_value": weight, "weight_unit": "kg", "repetitions": reps}


@pytest.fixture()
def mapping(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "zepp_mock", False)
    files = XunjiFiles(tmp_path / "active")
    sets = [watch(901, "练习甲"), watch(901, "练习甲", 9), watch(902, "练习丙", weight=5)]
    catalog_calls = []
    def catalog(key):
        catalog_calls.append(True)
        return ALL
    def workouts(*a, **kw):
        return {"workouts": [{"workout_id": "sample", "strength_details": {"strength_sets": sets}}],
                "coverage": {"truncated": False}, "total": 1}
    def query(*a):
        def item(reps, weight=5):
            return {"done": True, "reps": str(reps), "unit": "kg", "weight": str(weight)}
        return {"trains": [{"movements": [
            {"name": "练习丙", "sets": [item(10)]},
            {"name": "器械练习乙", "sets": [item(10), item(8)]},
        ]}]}
    service = TrainingReview(files, lambda user: "account-" + user, workouts, query, "Asia/Shanghai",
                             movements=catalog, zepp={901: ("练习甲", None), 902: ("练习丙", "press"),
                                                      903: ("器械练习乙", None)}, revision="synthetic")
    service.connect("a", "synthetic", DAY)
    return service, files, sets, catalog_calls


def test_binding_and_scoped_rules_repair_alignment_without_mutating_the_workout(mapping):
    service, files, sets, calls = mapping
    before = json.dumps(sets)
    assert service.compare("a", DAY)["summary"]["paired"] == 1
    service.assign("a", [RULE])
    result = service.compare("a", DAY)
    assert result["summary"]["paired"] == 3 and result["summary"]["same"] == 1
    assert result["summary"]["uncertain"] == 1 and result["summary"]["different"] == 1
    assert result["summary"]["direct_name_pairs"] == 1
    assert result["mapping"]["revision"] == "synthetic"
    first = result["rows"][0]
    assert first["watch"]["name"] == "练习甲" and first["xunji"]["name"] == "器械练习乙"
    assert first["mapping"]["match"] == "personal"
    assert first["watch"]["weight"] == 0 and any("自重" in note for note in first["notes"])
    assert json.dumps(sets) == before
    assert len(calls) == 1
    assert all("练习甲" not in path.read_text() for path in files.path.parent.iterdir())
    rows = service.mappings("a", DAY)["entries"]
    assert [r["match"] for r in rows] == ["personal", "exact", "exact"]
    sets[1] = watch(903, "器械练习乙", 9)
    both = service.compare("a", DAY)
    assert both["summary"]["paired"] == 3
    assert [row["mapping"]["code"] for row in both["rows"]] == [901, 903, 902]
    assert len({row["xunji"]["order"] for row in both["rows"]}) == 3
    assert len({r["vitalis_id"] for r in rows}) == 3
    assert service.mappings("a", DAY, keyword="器械练习乙")["entries"][0]["code"] == 901
    assert service.mappings("a", DAY, keyword="press")["entries"][0]["code"] == 902


def test_no_guessing_on_wrong_namespace_code_title_or_ambiguous_reverse_match(mapping):
    service, _files, sets, _calls = mapping
    service.assign("a", [RULE])
    for item in [dict(sets[0], source="other"), dict(sets[0], vendor_exercise_code=True),
                 watch(901, "练习丙"), watch(9999, "练习丙")]:
        sets[:] = [item]
        assert service.compare("a", DAY)["summary"]["paired"] == 0


def test_rules_fail_closed_and_never_replace_on_invalid_update(mapping):
    service, _files, _sets, calls = mapping
    with pytest.raises(XunjiError):
        service.assign("b", [RULE])
    assert not calls
    service.assign("a", [RULE])
    for changes in ([dict(RULE, code=True)], [dict(RULE, zepp_name="过时")], [dict(RULE, xunji_name="未知")],
                    [RULE, RULE], [{}], [], "secret"):
        with pytest.raises(XunjiError):
            service.assign("a", changes)
    assert service.compare("a", DAY)["summary"]["paired"] == 3
    service.account_for = lambda user: "new"
    with pytest.raises(XunjiError):
        service.mappings("a", DAY)


def test_mapping_route_requires_read_and_is_private(client, monkeypatch, mapping):
    from vitalis.entrypoints.api.routes import xunji
    service = mapping[0]
    monkeypatch.setattr(xunji, "get_xunji_review", lambda: service)
    path = "/api/xunji/mappings?day=2026-03-14"
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"X-User-Id": "b"}).status_code == 404
    response = client.get(path, headers={"X-User-Id": "a"})
    assert response.status_code == 200 and "no-store" in response.headers["Cache-Control"]
    assert response.json()["entries"][1]["canonical_id"] == "press"
    assert client.post(path, headers={"X-User-Id": "a"}).status_code == 405


def test_empty_xunji_day_returns_local_preview_only(mapping):
    service, files, _, _ = mapping
    binding = files.binding()
    cached = files.cache(binding, DAY)
    cached.update(count=0, movements=[])
    files.save_cache(binding, cached)
    assert service.compare("a", DAY)["preview"]["state"] == "skipped"


def test_skill_mapping_lookup(monkeypatch):
    from vitalis import api_client
    monkeypatch.setenv("VITALIS_API_BASE_URL", "http://127.0.0.1:8000")
    monkeypatch.setattr(api_client, "access_token", lambda: "test")
    monkeypatch.setattr(api_client, "request", lambda method, path, token, params: (method, path, params))
    args = ["query", "xunji-mappings", "--day", DAY.isoformat(), "--keyword", "练习丙"]
    assert api_client.run(api_client.parse_args(args)) == (
        "GET", "xunji/mappings", {"day": DAY.isoformat(), "keyword": "练习丙"})


def test_reviewed_aliases_have_real_zepp_sources():
    from vitalis.adapters.zepp.catalog import LAP_62_NAMESPACE, load_catalog
    from vitalis.application.exercise_crosswalk import REVIEWED_ALIASES
    labels = {entry.labels["zh-CN"] for (kind, _), entry in load_catalog().entries.items()
              if kind == LAP_62_NAMESPACE and entry.verification == "verified"}
    assert set(REVIEWED_ALIASES) <= labels
    assert all(target and target != source for source, target in REVIEWED_ALIASES.items())


def test_rest_rule_keeps_provenance_but_never_counts_as_a_set(mapping):
    service, _, sets, _ = mapping
    service.zepp[108] = ("组间行走", None)
    sets.insert(0, dict(watch(108, "组间行走", None, None), order=1, duration_seconds=40))
    rule = {"code": 108, "zepp_name": "组间行走", "rest_only": True}
    assert service.assign("a", [rule]) == 1
    response = service.compare("a", DAY)
    assert response["summary"]["watch_sets"] == 3
    assert response["watch"]["sets"] == 3
    assert response["watch"]["rest_intervals"] == [
        {"order": 1, "name": "组间行走", "code": 108, "duration_seconds": 40}]
    assert len(response["order_candidates"]["blocks"]) == 2
    assert service.mappings("a", DAY, keyword="组间行走")["entries"][0]["match"] == "rest"
    binding = service.files.binding()
    cache = service.files.cache(binding, DAY)
    for status, change in [("ambiguous", {"count": 2}), ("partial", {"truncated": True})]:
        service.files.save_cache(binding, {**cache, **change})
        partial = service.compare("a", DAY)
        assert partial["state"] == status and partial["watch"] == response["watch"]
    service.files.save_cache(binding, cache)
    for invalid in (dict(rule, xunji_name="练习丙"), dict(rule, code=901, zepp_name="练习甲"),
                    dict(rule, rest_only=False)):
        with pytest.raises(XunjiError):
            service.assign("a", [invalid])
    sets[0]["source"] = "unverified"
    assert service.compare("a", DAY)["summary"]["watch_sets"] == 4


def test_background_prepares_an_encrypted_preview_without_sending(mapping):
    service, files, _, _ = mapping
    sample = dict(watch(902, "练习丙", weight=5), order=1)
    exercise = {"workout_id": "test", "source": "zepp", "vendor_reported_sets": 1,
                "started_at": "2026-03-14T07:00:00Z", "ended_at": "2026-03-14T08:00:00Z",
                "strength_details": {"strength_sets": [sample]}}
    service.workouts = lambda *a, **kw: {"total": 1, "workouts": [exercise], "coverage": {"truncated": False}}
    service.query = lambda key, day: {"trains": [], "truncated": False}
    assert service.poll_owner() == ("a", "account-a")
    binding = files.binding()
    cached = files.cache(binding, DAY)
    cached["fetched_at"] = "2025-01-01T08:00:00+00:00"
    files.save_cache(binding, cached)
    assert service.prepare(DAY)
    preview = files.cache(binding, DAY)["preview"]
    assert preview["state"] == "ready" and "confirmed" not in preview["train"]
    assert service.compare("a", DAY)["preview"] == preview
    assert not service.prepare(DAY)
    assert all("练习丙" not in p.read_text() for p in files.path.parent.iterdir())


def test_mapping_directory_annotates_unmatched_but_never_automatically_uses_candidates(mapping, monkeypatch):
    from vitalis.application.exercise_suggestions import REVIEWED_CHOICES
    service = mapping[0]
    monkeypatch.setitem(REVIEWED_CHOICES, "练习甲", ("练习丙",))
    result = service.mappings("a", DAY, keyword="练习甲")
    assert result["suggested"] == 1
    first, = result["entries"]
    assert first["suggestions"] == ["练习丙"] and first["xunji_name"] is None
    assert first in service.mappings("a", DAY, keyword="练习丙")["entries"]
    assert service.compare("a", DAY)["summary"]["paired"] == 1
    binding = service.files.binding()
    cached = service.files.cache(binding, DAY)
    service.files.save_cache(binding, {**cached, "count": 0, "movements": []})
    result = service.compare("a", DAY)
    assert result["needs_confirmation"] == [first]
    assert not result["preview"]["train"]
