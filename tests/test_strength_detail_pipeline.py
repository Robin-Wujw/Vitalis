from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from vitalis.adapters.zepp.fetcher import FetchedRecord, RawRecord
from vitalis.adapters.zepp.parser import (
    MAX_WORKOUT_DETAIL_SAMPLES,
    WorkoutDetailLimitError,
    ZeppParser,
)
from vitalis.adapters.zepp.sync_manager import SyncManager
from vitalis.domain import User, Workout
from vitalis.adapters.persistence import HealthRepository, session_scope
from vitalis.intelligence.contracts import (
    Availability,
    ConfidenceBand,
    DecisionAction,
    LoadState,
    RecoveryState,
    SleepState,
    StrengthAnalysis,
    StrengthExerciseInput,
    StrengthSessionAnalysis,
    TrainingFeatures,
    TrainingPreferences,
)
from vitalis.intelligence.decision import DecisionEngine
from vitalis.intelligence.profile import RawDailyProfile
from vitalis.intelligence.strength import StrengthAnalyzer, normalize_exercise


TARGET = date(2026, 8, 28)


def test_detail_parser_rejects_oversized_compressed_series_before_expansion():
    with pytest.raises(WorkoutDetailLimitError, match="样本超过安全上限"):
        ZeppParser.parse_workout_detail({
            "data": {
                "trackid": 1_700_000_000,
                "time": str(12 * 3600),
                "heart_rate": f"{12 * 3600},1",
                # Per-second heart rate for 12 h plus a long speed series.
                "speed": ";".join(["1,1"] * (MAX_WORKOUT_DETAIL_SAMPLES - 12 * 3600 + 1)),
            }
        })


def test_detail_parser_rejects_delimiter_bomb_before_split():
    with pytest.raises(WorkoutDetailLimitError, match="压缩字段超过安全上限"):
        ZeppParser.parse_workout_detail({
            "data": {
                "trackid": 1_700_000_000,
                "time": "0;" * (MAX_WORKOUT_DETAIL_SAMPLES + 1),
                "heart_rate": "0,0;" * 2,
            }
        })


def test_detail_parser_rejects_lap_row_bomb_before_split():
    with pytest.raises(WorkoutDetailLimitError, match="行数超过安全上限"):
        ZeppParser.parse_workout_detail({
            "data": {
                "trackid": 1_700_000_000,
                "lap": ";" * 2_000,
            }
        })


def test_detail_parser_rejects_actual_sample_count_after_preflight(monkeypatch):
    monkeypatch.setattr(ZeppParser, "_check_detail_sample_budget", lambda *args: None)
    monkeypatch.setattr(
        ZeppParser,
        "_workout_heart_rate_samples",
        lambda *args: [object()] * (MAX_WORKOUT_DETAIL_SAMPLES + 1),
    )
    with pytest.raises(WorkoutDetailLimitError, match="样本超过安全上限"):
        ZeppParser.parse_workout_detail({"data": {"trackid": 1_700_000_000}})


def test_oversized_detail_does_not_persist_or_mark_workout_synced():
    user = User(id="synthetic-detail-over-budget")
    started = datetime(2026, 8, 28, tzinfo=timezone.utc)
    workout_id = str(int(started.timestamp()))
    with session_scope() as db:
        repo = HealthRepository(db)
        repo.upsert_user(user.id)
        repo.bind_source_mode(user.id, "mock")
        repo.save_workout(Workout(
            user_id=user.id,
            workout_id=workout_id,
            started_at=started,
            ended_at=started + timedelta(seconds=MAX_WORKOUT_DETAIL_SAMPLES + 1),
            duration=334,
            training_family="strength",
            vendor_source="cloud",
        ))
        record = FetchedRecord(raw=RawRecord(
            stream="workout_detail",
            source_key=f"workout_detail:{workout_id}:cloud",
            start_utc=started,
            end_utc=started + timedelta(seconds=MAX_WORKOUT_DETAIL_SAMPLES + 1),
            payload={"data": {
                "trackid": int(started.timestamp()), "heart_rate": "1,100",
                "speed": ";".join(["1,1"] * (MAX_WORKOUT_DETAIL_SAMPLES - 12 * 3600 + 1)),
            }},
        ))
        report = SyncManager(SimpleNamespace())._persist_record(record, repo, user)
        assert report.status == "failed"
        assert report.error_kind == "resource_limit"
        assert report.records_written == 0
        assert report.parse_status == "failed"
        assert report.write_status == "not_run"
    with session_scope() as db:
        repo = HealthRepository(db)
        workout = repo.workout(user.id, workout_id)
        assert workout is not None and not workout.detail_synced and workout.detail is None
        assert repo.workout_metric_samples(user.id, workout_id) == []


def test_strength_detail_accepts_json_or_list_and_only_uses_kg_weights():
    payload = {
        "data": {
            "trackid": 1_700_000_000,
            "strengthSets": [
                {"exerciseName": "卧推", "repetitions": "8", "weight": 60},
                {"exerciseName": "卧推", "reps": 8, "weight": "60", "weightUnit": "kg", "weightBasis": "per_hand"},
                {"exerciseName": "卧推", "reps": 8, "weightKg": "62.5", "weight_basis": "machine"},
            ],
        }
    }

    detail = ZeppParser.parse_workout_detail(payload)

    assert detail is not None
    assert [item.repetitions for item in detail.strength_sets] == [8, 8, 8]
    assert [item.weight_kg for item in detail.strength_sets] == [None, 60, 62.5]
    assert [item.weight_basis for item in detail.strength_sets] == [None, "per_hand", "machine"]


def test_vendor_strength_sets_merge_identical_doses_and_preserve_variations():
    detail = ZeppParser.parse_workout_detail({
        "data": {
            "trackid": 1_700_000_000,
            "strengthSets": [
                {"exerciseId": "bench_press", "exerciseName": "卧推", "reps": 8, "weightKg": 60},
                {"exerciseId": "bench_press", "exerciseName": "卧推", "reps": 8, "weightKg": 60},
                {"exerciseId": "bench_press", "exerciseName": "卧推", "reps": 10, "weightKg": 60},
                {"exerciseId": "bench_press", "exerciseName": "卧推", "reps": 8, "weightKg": 62.5},
            ],
        }
    })

    records = StrengthAnalyzer._vendor_exercises(
        "u", {"workout_id": "w", "detail": detail.model_dump()}
    )

    assert [(item.repetitions, item.weight_kg, item.sets) for item in records] == [
        (8, 60, 2),
        (10, 60, 1),
        (8, 62.5, 1),
    ]


def test_confirmed_exercises_are_the_only_source_when_present():
    confirmed = normalize_exercise(
        "u", "w", 1, StrengthExerciseInput(exercise_name="卧推", sets=4), "PUSH"
    )
    raw = RawDailyProfile(user_id="u", day=TARGET, as_of=datetime(2026, 8, 29, tzinfo=timezone.utc))
    workout = {
        "workout_id": "w",
        "source": "zepp",
        "local_day": TARGET,
        "confirmed_exercises": [confirmed],
        "detail": {"strength_sets": [{"exercise_name": "深蹲", "repetitions": 8}]},
        "samples": [],
        "data": {"duration": 45},
    }

    session = StrengthAnalyzer()._session(raw, workout, None)

    assert [item.exercise_name for item in session.explicit_exercises] == ["卧推"]
    assert session.total_sets == 4


def test_unresolved_split_reuses_recognizable_recent_actions():
    exercise = normalize_exercise(
        "u", "prior", 1, StrengthExerciseInput(
            exercise_name="卧推", sets=4, repetitions=8, weight_kg=60
        ), "PUSH"
    )
    recent = StrengthSessionAnalysis(
        workout_id="prior",
        date=TARGET,
        duration_minutes=45,
        focus="PUSH",
        focus_label="推类",
        confidence=ConfidenceBand.HIGH,
        confidence_label="较高",
        explicit_exercises=[exercise],
        movement_patterns=["horizontal_push"],
        movement_pattern_labels=["水平推"],
        muscle_groups=["chest", "shoulders", "triceps"],
        muscle_group_labels=["胸部", "肩部", "肱三头肌"],
        total_sets=4,
    )
    strength = StrengthAnalysis(
        status=Availability.AVAILABLE,
        status_label="数据可用",
        sessions_7d=1,
        sessions_28d=1,
        explicit_session_coverage=1,
        recent_sessions=[recent],
    )
    training = SimpleNamespace(strength=strength)

    planned = DecisionEngine()._strength(
        TrainingPreferences(user_id="u"), training, "PRIMARY", "moderate"
    )

    assert planned.title == "推类训练"
    assert planned.code == "strength_push"
    assert next(step for step in planned.steps if step.name == "卧推").sets == 4


def test_parser_to_analyzer_to_planner_preserves_four_variable_dose_sets():
    detail = ZeppParser.parse_workout_detail({
        "data": {
            "trackid": 1_700_000_000,
            "strengthSets": [
                {"exerciseId": "bench_press", "exerciseName": "卧推", "reps": 8, "weightKg": 60},
                {"exerciseId": "bench_press", "exerciseName": "卧推", "reps": 8, "weightKg": 60},
                {"exerciseId": "bench_press", "exerciseName": "卧推", "reps": 10, "weightKg": 60},
                {"exerciseId": "bench_press", "exerciseName": "卧推", "reps": 8, "weightKg": 62.5},
            ],
        }
    })
    raw = RawDailyProfile(user_id="u", day=TARGET, as_of=datetime(2026, 8, 29, tzinfo=timezone.utc))
    session = StrengthAnalyzer()._session(raw, {
        "workout_id": "w",
        "source": "zepp",
        "local_day": TARGET,
        "confirmed_exercises": [],
        "detail": detail.model_dump(),
        "samples": [],
        "data": {"duration": 45},
    }, None)
    strength = StrengthAnalysis(
        status=Availability.AVAILABLE,
        status_label="数据可用",
        sessions_7d=1,
        sessions_28d=1,
        explicit_session_coverage=1,
        next_focus="PUSH",
        next_focus_label="推类",
        recent_sessions=[session],
    )

    planned = DecisionEngine()._strength(
        TrainingPreferences(user_id="u"), SimpleNamespace(strength=strength),
        "PRIMARY", "moderate"
    )
    steps = [step for step in planned.steps if step.name == "卧推"]

    assert [(step.repetitions, step.load_kg, step.sets) for step in steps] == [
        ("8 次", 60, 2),
        ("10 次", 60, 1),
        ("8 次", 62.5, 1),
    ]


def test_lower_soreness_restricts_full_body_strength_dose_and_focus():
    exercise = normalize_exercise(
        "u", "prior", 1, StrengthExerciseInput(exercise_name="深蹲", sets=4), "FULL_BODY"
    )
    recent = StrengthSessionAnalysis(
        workout_id="prior",
        date=TARGET,
        duration_minutes=45,
        focus="FULL_BODY",
        focus_label="全身",
        confidence=ConfidenceBand.HIGH,
        confidence_label="较高",
        explicit_exercises=[exercise],
    )
    strength = StrengthAnalysis(
        status=Availability.AVAILABLE,
        status_label="数据可用",
        sessions_7d=1,
        sessions_28d=1,
        explicit_session_coverage=1,
        recent_sessions=[recent],
    )

    planned = DecisionEngine()._strength(
        TrainingPreferences(user_id="u"), SimpleNamespace(strength=strength),
        "PRIMARY", "moderate", ["已记录下肢明显酸痛，跑步与腿部力量都降低剂量。"]
    )

    assert planned.intensity == "low"
    assert {step.name for step in planned.steps} == {"动态热身", "水平推", "水平拉", "垂直推或拉"}
    assert [step.sets for step in planned.steps[1:]] == [2, 2, 1]


def test_primary_type_uses_valid_long_term_tie_breaker_after_short_term_tie():
    training = SimpleNamespace(
        running=SimpleNamespace(sessions_7d=3, sessions_28d=9),
        strength=SimpleNamespace(sessions_7d=3, sessions_28d=3),
        recent_workouts=[],
        history_coverage={"status": "COMPLETE", "prior_7d_verified": True},
    )
    preferences = TrainingPreferences(
        user_id="u", weekly_running_target=3, weekly_strength_target=3
    )
    balance = DecisionEngine._balance(training, preferences)

    assert balance.running_due is False
    assert balance.strength_due is False
    assert DecisionEngine._primary_type(training, balance, preferences) == "STRENGTH"


def test_explicitly_incomplete_training_history_blocks_prescription_only():
    training = TrainingFeatures.model_construct(
        status=Availability.AVAILABLE,
        status_label="数据可用",
        running=None,
        strength=None,
        limitations=[],
        load_state=LoadState.NORMAL,
        history_coverage={"status": "PARTIAL", "prior_7d_verified": False},
    )
    sleep = SimpleNamespace(limitations=[], duration_minutes=None, duration_deviation=None)
    hrv = SimpleNamespace(
        limitations=[], value_ms=None, deviation=None, fusion_direction="unknown",
        rhr_bpm=None, rhr_deviation=None, recent_7d_median_ms=None,
        previous_7d_median_ms=None, recent_7d_change_percent=None,
        recent_7d_direction="unknown",
    )
    recovery = SimpleNamespace(
        state=RecoveryState.NORMAL, readiness_confidence=ConfidenceBand.MODERATE,
        limitations=[], positive_signals=[], negative_signals=[]
    )

    decision = DecisionEngine().decide(
        "coverage-gate", TARGET, sleep, SleepState.NEAR_BASELINE,
        hrv, recovery, training, TrainingPreferences(user_id="u")
    )

    assert decision.action == DecisionAction.INSUFFICIENT_DATA
    assert decision.action_plan.primary_session is None
    assert decision.rule_ids == ["DECISION.TRAINING_HISTORY_COVERAGE_INSUFFICIENT"]
    assert decision.evidence.gates[0].expected_condition == "prior_7d_verified=True"
    assert decision.evidence.gates[0].label == "此前 7 天训练历史尚未核实，暂不生成训练安排"
    assert any("此前 7 天训练记录" in item for item in decision.limitations)


def test_low_intensity_history_reuse_does_not_suggest_progression():
    exercise = normalize_exercise(
        "u", "prior", 1,
        StrengthExerciseInput(exercise_name="卧推", sets=4, repetitions=8, rir=4),
        "PUSH",
    )
    prior = SimpleNamespace(focus_label="推类", explicit_exercises=[exercise])
    _, _, steps = DecisionEngine._strength_from_prior(prior, "low")
    assert steps[1].sets == 2
    assert not any("增加" in line for step in steps for line in step.instructions)


def test_known_next_focus_is_not_replaced_by_unrelated_history():
    exercise = normalize_exercise(
        "u", "prior", 1, StrengthExerciseInput(exercise_name="卧推", sets=4), "PUSH"
    )
    prior = StrengthSessionAnalysis(
        workout_id="prior", date=TARGET, duration_minutes=45,
        focus="PUSH", focus_label="推类", confidence=ConfidenceBand.HIGH,
        confidence_label="较高", explicit_exercises=[exercise],
    )
    strength = StrengthAnalysis(
        status=Availability.AVAILABLE, status_label="可用", sessions_7d=1,
        sessions_28d=1, explicit_session_coverage=1,
        next_focus="PULL", next_focus_label="拉类", recent_sessions=[prior],
    )
    planned = DecisionEngine()._strength(
        TrainingPreferences(user_id="u"), SimpleNamespace(strength=strength),
        "PRIMARY", "moderate",
    )
    assert planned.code == "strength_pull"
    assert not any(step.name == "卧推" for step in planned.steps)


def test_empty_cloud_sets_do_not_turn_assessment_ids_into_exercises():
    detail = ZeppParser.parse_workout_detail({"data": {
        "trackid": 1_700_000_000,
        "strengthSets": "[]",
        "strengthAssess": '[{"idx":0,"eq":[{"bcId":[1,2,3],"bcSce":[20,30,40]}]}]',
        "lap": "0,59,-1,0,0;1,45,-1,0,0",
    }})
    session = StrengthAnalyzer()._session(
        RawDailyProfile(user_id="u", day=TARGET, as_of=datetime(2026, 8, 29, tzinfo=timezone.utc)),
        {
            "workout_id": "cloud-empty", "local_day": TARGET,
            "detail_available": True, "detail": detail.model_dump(),
            "samples": [], "data": {"duration": 45},
        },
        None,
    )
    assert session.explicit_exercises == []
    assert session.total_sets is None
    assert session.focus == "UNKNOWN"
    assert any("App 中的修正内容" in value for value in session.limitations)
