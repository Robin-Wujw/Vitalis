"""Compare activity and training with the prior evening's immutable delivery input."""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta
from math import isfinite
from typing import Any


_MEASURED_FIELDS = (
    "duration_minutes", "vendor_load", "distance_km", "calories_kcal",
    "heart_rate_avg_bpm", "heart_rate_max_bpm", "vendor_reported_sets", "detail_available",
)


def _late_recovery(item: dict, previous: dict, since: datetime, until: datetime) -> list[dict]:
    seen = {(group.get("physical_device_id") or group.get("device_id"), point["minute"])
            for group in previous.get("heart_rate_recovery") or []
            for point in group.get("points") or []}
    result = []
    for group in item.get("heart_rate_recovery") or []:
        points = []
        for point in group.get("points") or []:
            if (group.get("physical_device_id") or group.get("device_id"), point["minute"]) in seen:
                continue
            try:
                times = [group.get("end_fetched_at"), point.get("fetched_at")]
                if not previous and group.get("workout_fetched_at"):
                    times.append(group["workout_fetched_at"])
                if group.get("pause_fetched_at"):
                    times.append(group["pause_fetched_at"])
                fetched = max(datetime.fromisoformat(str(t)) for t in times)
                if since < fetched <= until:
                    points.append(deepcopy(point))
            except (ValueError, TypeError):
                continue
        if points:
            result.append({k: group.get(k) for k in (
                "source", "source_scope", "device_id", "device_label", "unit", "status", "end_bpm",
            )} | {"points": points})
    return result


def _evening_cutoff(previous: dict | None, user_id: str, yesterday: str, as_of: datetime) -> datetime | None:
    if (not previous or previous.get("user_id") != user_id
            or previous.get("date") != yesterday
            or not previous.get("analysis_run_id")):
        return None
    try:
        prior_as_of = datetime.fromisoformat(str(previous.get("as_of")).replace("Z", "+00:00"))
        return prior_as_of if prior_as_of.tzinfo and prior_as_of <= as_of else None
    except (ValueError, TypeError):
        return None


def compare_evening_steps(
    *, user_id: str, day: date, as_of: datetime, activity: dict | None, previous: dict | None,
) -> dict | None:
    """A changed activity-day total says nothing about when the steps occurred."""
    yesterday = (day - timedelta(days=1)).isoformat()
    prior = _evening_cutoff(previous, user_id, yesterday, as_of)
    if (not prior or prior >= as_of or not activity or activity.get("user_id") != user_id
            or activity.get("date") != yesterday):
        return None
    try:
        if datetime.fromisoformat(str(activity.get("as_of"))) != as_of:
            return None
    except ValueError:
        return None
    old = previous.get("steps") or {}
    new = (activity.get("activity") or {}).get("steps") or {}
    source = old.get("provenance") or {}
    if (source.get("source") != "zepp" or source.get("device_id")
            or source.get("source_scope") not in {"user_summary", "user_fused"}
            or source != new.get("provenance")):
        return None
    for point in (old, new):
        value = point.get("value")
        if (point.get("metric") != "steps" or point.get("unit") != "steps" or point.get("observed_at") != yesterday
                or not isinstance(value, (int, float)) or isinstance(value, bool)
                or not isfinite(value) or value < 0 or int(value) != value):
            return None
    if old["value"] == new["value"]:
        return None
    return {
        "date": yesterday, "calendar_semantics": "activity_day", "unit": "steps", "provenance": dict(source),
        "previous_analysis_run_id": previous["analysis_run_id"], "previous_as_of": prior.isoformat(),
        "as_of": as_of.isoformat(), "previous_value": old["value"], "value": new["value"],
        "coverage": "reported_totals_only", "sample_count": 2,
    }


def compare_evening_training(
    *, user_id: str, day: date, as_of: datetime,
    workouts: list[dict[str, Any]], previous: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Report only added/changed observations; missing records never imply rest."""
    yesterday = (day - timedelta(days=1)).isoformat()
    prior_as_of = _evening_cutoff(previous, user_id, yesterday, as_of)
    if not prior_as_of or not isinstance(previous.get("workouts"), list):
        return None

    def records(items):
        return {
            (item["source"], item["workout_id"]): item
            for item in items
            if isinstance(item, dict) and item.get("date") == yesterday
            and item.get("source") and item.get("workout_id")
        }

    before, current = records(previous["workouts"]), records(workouts)
    changes, recovery = [], []
    for key, item in sorted(current.items()):
        old = before.get(key)
        groups = _late_recovery(item, old or {}, prior_as_of, as_of)
        if groups:
            recovery.append({"source": key[0], "workout_id": key[1], "started_at": item.get("started_at"),
                             "sport_mode_label": item.get("sport_mode_label"), "heart_rate_recovery": groups})
        if old is not None and all(old.get(field) == item.get(field) for field in _MEASURED_FIELDS):
            continue
        changes.append({
            "change": "added" if old is None else "updated",
            "workout": deepcopy(item), "previous": deepcopy(old),
        })
    if not changes and not recovery:
        return None
    return {
        "date": yesterday, "calendar_semantics": "activity_day",
        "previous_analysis_run_id": previous["analysis_run_id"],
        "previous_as_of": prior_as_of.isoformat(), "as_of": as_of.isoformat(),
        "previous_sample_count": len(before), "sample_count": len(current),
        "coverage": "recorded_workouts_only", "items": changes, "late_recovery": recovery,
    }
