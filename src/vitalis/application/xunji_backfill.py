"""Create an all-or-nothing local preview from one fully queried activity day."""

import json
from collections import defaultdict
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from .exercise_crosswalk import is_rest_interval


def watch_times(workout, day, zone):
    """Saved Zepp instants are UTC. Preserve elapsed time including rests."""
    def instant(field):
        value = workout.get(field)
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if not isinstance(value, datetime):
            raise TypeError
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)

    try:
        start, end = instant("started_at"), instant("ended_at")
        if start.astimezone(ZoneInfo(zone)).date() != day or end <= start:
            return None
        return {"start": round(start.timestamp() * 1000), "end": round(end.timestamp() * 1000)}
    except (TypeError, ValueError, OverflowError, OSError):
        return None

_PROBLEMS = {
    "invalid_order": "组序缺失、重复或不连续",
    "incomplete_sets": "缺少已完成的逐组记录",
    "unmapped_exercise": "手表动作编号、名称与已核实映射不一致或未映射",
    "unsupported_basis": "自重、辅助或其他特殊负重口径无法无损录入",
    "unknown_zero": "手表重量为 0，可能是自重，负重口径未确认",
    "invalid_weight": "重量缺失或无效",
    "invalid_unit": "重量单位缺失或未确认为 kg 或 lb",
    "invalid_reps": "次数缺失或超出手表有效正整数范围",
}
_REVIEW = {
    None: "负重口径未注明，保留手表数值和单位，请核对单手或总重",
    "per_hand": "按手表的单手重量预览，请核对训记口径",
    "machine": "按器械标称重量预览，请核对训记口径",
}


def _skip(reason, *issues):
    return {"state": "skipped", "reason": reason, "train": None, "issues": list(issues)}


def _target(item, crosswalk):
    code = item.get("vendor_exercise_code")
    if item.get("source") != "lap_62" or type(code) is not int:
        return None
    entry = crosswalk.get(code)
    if (not isinstance(entry, dict) or type(entry.get("code")) is not int
            or entry["code"] != code or not item.get("exercise_name")
            or entry.get("zepp_name") != item["exercise_name"]
            or entry.get("match") not in ("personal", "session", "exact", "alias")):
        return None
    name = entry.get("xunji_name")
    return name if isinstance(name, str) and name.strip() else None


def _self_weight(item, mapping):
    if not mapping.get("zero_is_bodyweight") or mapping.get("match") not in ("personal", "session"):
        return False
    weight = item.get("weight_value")
    if item.get("weight_basis") == "bodyweight" and weight is None:
        return True
    return (item.get("weight_basis") in (None, "bodyweight") and type(weight) in (int, float)
            and weight == 0 and item.get("vendor_weight_unit") not in (13, 14))


def _validate(item, position, name, bodyweight):
    if type(item.get("order")) is not int or item["order"] != position:
        yield "invalid_order"
    if item.get("done", True) is not True:
        yield "incomplete_sets"
    if not name:
        yield "unmapped_exercise"
    basis, weight = item.get("weight_basis"), item.get("weight_value")
    vendor_unit, unit = item.get("vendor_weight_unit"), item.get("weight_unit")
    flags = item.get("limitations") or []
    if type(item.get("repetitions")) is not int or not 1 <= item["repetitions"] <= 1000:
        yield "invalid_reps"
    if bodyweight:
        return
    if (basis not in (None, "total", "per_hand", "machine")
            or "bodyweight_vendor_reference" in flags or vendor_unit == 15):
        yield "unsupported_basis"
    else:
        # Preserve Zepp's already decoded number. Check the same lap_62 bounds
        # and unit evidence without converting or scaling the recorded mass.
        if type(weight) not in (int, float) or not 0 <= weight <= 2000 or "weight_unavailable" in flags:
            yield "invalid_weight"
        elif weight == 0 and basis is None:
            yield "unknown_zero"
        unit_mismatch = vendor_unit is not None and (
            type(vendor_unit) is not int or {0: "kg", 1: "lb", 11: "kg", 12: "lb"}.get(vendor_unit) != unit
        )
        if (unit not in ("kg", "lb") or unit_mismatch
                or "weight_unit_unverified" in flags or "non_mass_weight_encoding" in flags):
            yield "invalid_unit"


def _issues(grouped, descriptions):
    return [f"第{'、'.join(map(str, positions))}组{descriptions[key]}" for key, positions in grouped.items()]


def preview_day(day: date, workouts: list[dict], existing: dict, crosswalk: dict[int, dict],
                *, zone="Asia/Shanghai") -> dict:
    """Preview a new train only. The caller scopes the day and excludes paginated watch reads.

    No remote request, write authorization, local ID or partial replacement is generated.
    """
    stamp = day.isoformat()
    if (not isinstance(existing, dict) or existing.get("truncated") is not False
            or not isinstance(existing.get("sessions"), list)
            or "count" in existing and existing["count"] != len(existing["sessions"])
            or any(existing.get(key, stamp) != stamp for key in ("day", "datestr"))):
        return _skip("incomplete_query", "训记当日记录读取不完整，无法排除重复")
    if existing["sessions"]:
        return _skip("existing_training", "训记当天已有训练，保留原记录")
    if not workouts:
        return _skip("no_workout", "手表当天无力量训练")
    if len(workouts) != 1:
        return _skip("multiple_workouts", "手表当天有多场训练，需要逐场核对")
    workout = workouts[0] if isinstance(workouts[0], dict) else {}
    detail = workout.get("strength_details")
    sets = detail.get("strength_sets") if isinstance(detail, dict) and not detail.get("truncated") else None
    if (workout.get("source") != "zepp" or workout.get("detail_available", True) is not True
            or workout.get("training_family", "strength") != "strength"
            or not isinstance(sets, list) or not sets or not all(isinstance(s, dict) for s in sets)
            or detail.get("source", "zepp") != "zepp" or detail.get("state", "available") != "available"):
        return _skip("missing_detail", "缺少可用的 Zepp 力量训练逐组明细")
    count = workout.get("vendor_reported_sets")
    if type(count) is not int or count <= 0:
        return _skip("incomplete_sets", "手表摘要缺少有效总组数，无法核实明细是否齐全")
    if count != len(sets):
        return _skip("incomplete_sets", f"手表摘要记录 {count} 组，实际明细有 {len(sets)} 组")
    if count > 15 * 20:
        return _skip("limit_exceeded", "组数超出训记单场容量")

    problems, review = defaultdict(list), defaultdict(list)
    movements = []
    rests = []
    for position, item in enumerate(sets, 1):
        if is_rest_interval(item, crosswalk):
            if type(item.get("order")) is not int or item["order"] != position:
                problems["invalid_order"].append(position)
            rests.append(position)
            continue
        name = _target(item, crosswalk)
        mapping = crosswalk[item["vendor_exercise_code"]] if name else {}
        bodyweight = _self_weight(item, mapping)
        invalid = list(_validate(item, position, name, bodyweight))
        if invalid:
            for problem in invalid:
                problems[problem].append(position)
            continue
        basis = item.get("weight_basis")
        if not bodyweight and basis in _REVIEW:
            review[basis].append(position)
        category = mapping.get("xunji_type")
        if not movements or movements[-1]["name"] != name or movements[-1].get("type") != category:
            movements.append({"name": name, "sets": [], **({"type": category} if category else {})})
        dose = {"reps": item["repetitions"], "done": True}
        if not bodyweight:
            dose.update(weight=item["weight_value"], unit=item["weight_unit"])
        movements[-1]["sets"].append(dose)
    if problems:
        return _skip(next(iter(problems)), *_issues(problems, _PROBLEMS))
    if not movements:
        return _skip("rest_only", "只有组间休息，没有可录入的力量组")
    if len(movements) > 15 or any(len(movement["sets"]) > 20 for movement in movements):
        return _skip("limit_exceeded", "训记单场最多 15 个动作，每个动作最多 20 组")
    times = watch_times(workout, day, zone)
    if not times:
        return _skip("invalid_time", "无法确认训练起止时刻或开始日不一致")
    train = {"datestr": stamp, "title": "力量训练", **times, "movements": movements}
    envelope = {"confirmed": False, "include_full_data": True, "trains": [train]}
    if len(json.dumps(envelope, ensure_ascii=False).encode("utf-8")) > 256 * 1024:
        return _skip("limit_exceeded", "训记单次请求超过 256 KiB")
    issues = _issues(review, _REVIEW)
    if rests:
        issues.append(f"第{'、'.join(map(str, rests))}条为组间休息，保留整场用时，不录为力量组")
    return {"state": "ready", "reason": "ready", "train": train, "issues": issues}
