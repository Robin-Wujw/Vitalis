from datetime import date, datetime, timezone
import json
from uuid import uuid4

from sqlalchemy import event, inspect, text

from vitalis.adapters.persistence import HealthRepository, session_scope
from vitalis.adapters.persistence.models import AnalysisSnapshot
from vitalis.bootstrap import get_intelligence_command, get_intelligence_query


DAY = date(2026, 11, 29)
CUTOFF = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)


def test_snapshot_storage_round_trips_and_preserves_sql_projection():
    owner = uuid4().hex
    performance = {
        "version": "running-performance-1",
        "cohorts": [{"cohort_id": "synthetic", "baseline_version": "v1", "reference_heart_rate_bpm": 140}],
    }
    payload = {
        "generated_at": CUTOFF.isoformat(), "features": {"training": {"running": {"performance": performance}}},
        "observations": [{"text": "合成内容", "observation": number} for number in range(10000)],
    }
    with session_scope() as db:
        repo = HealthRepository(db)
        saved = repo.save_analysis_snapshot("synthetic-run", owner, "daily", DAY, DAY, "test", "test", "test", "test", payload)
        snapshot_id = saved.id
        stored = db.execute(text("SELECT payload FROM analysis_snapshots WHERE id=:id"), {"id": snapshot_id}).scalar_one()
        assert len(stored) < len(json.dumps(payload)) // 4
    with session_scope() as db:
        assert db.get(AnalysisSnapshot, snapshot_id).payload == payload
        assert HealthRepository(db).running_performance_baselines(owner, DAY, CUTOFF)["synthetic"]["reference_heart_rate_bpm"] == 140
        db.execute(text("UPDATE analysis_snapshots SET payload=:payload WHERE id=:id"), {
            "id": snapshot_id, "payload": json.dumps(payload),
        })
    with session_scope() as db:
        assert db.get(AnalysisSnapshot, snapshot_id).payload == payload
        assert HealthRepository(db).running_performance_baselines(owner, DAY, CUTOFF)["synthetic"]["reference_heart_rate_bpm"] == 140


def test_snapshot_metadata_queries_do_not_load_bodies():
    owner = uuid4().hex
    result = get_intelligence_command(now_factory=lambda: CUTOFF, today_factory=lambda: DAY).analyze(owner, DAY)
    with session_scope() as db:
        repo = HealthRepository(db)
        row = repo.latest_analysis_snapshot(owner, "daily", DAY, metadata_only=True)
        assert row.analysis_run_id == result.run.id
        assert "payload" in inspect(row).unloaded
    with session_scope() as db:
        repo = HealthRepository(db)
        assert repo.latest_analysis_snapshot(owner, "daily", DAY).payload


def test_report_state_fetches_only_selected_snapshot_body():
    owner = uuid4().hex
    get_intelligence_command(now_factory=lambda: CUTOFF, today_factory=lambda: DAY).analyze(owner, DAY)
    with session_scope() as db:
        engine = db.get_bind()
    payload_selects = []

    def record(_connection, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().lower().startswith("select") and "analysis_snapshots.payload" in statement:
            payload_selects.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        state = get_intelligence_query().report_state(owner, "daily", DAY)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert state["state"] == "current"
    assert state["features"]
    assert len(payload_selects) == 1
