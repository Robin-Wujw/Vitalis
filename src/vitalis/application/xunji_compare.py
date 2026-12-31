"""Compare a selected pair of strength sessions without inferring exercise identity."""

from collections import Counter, defaultdict, deque
from itertools import groupby
from math import isfinite
from re import fullmatch


def _text(value):
    return (value.strip() or None) if isinstance(value, str) else None


def _number(value):
    # Xunji can serialize weights as plain decimal text. Never accept a
    # signed, nonfinite or exponential value, even if float() would parse it.
    if isinstance(value, str) and len(value) <= 32 and fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        value = float(value)
    if type(value) in (int, float) and 0 <= value <= 2**53 and isfinite(value):
        return value
    return None


def _positive_int(value):
    if isinstance(value, str) and len(value) <= 32 and fullmatch(r"[0-9]+", value):
        value = int(value)
    return value if type(value) is int and 0 < value <= 2**53 else None


def _watch_set(item, position):
    weight = _number(item.get("weight_value"))
    unit = _text(item.get("weight_unit"))
    if weight is None and (kg := _number(item.get("weight_kg"))) is not None:
        weight, unit = kg, "kg"
    basis = _text(item.get("weight_basis"))
    if "bodyweight_vendor_reference" in (item.get("limitations") or []):
        basis = "bodyweight"
    if basis == "bodyweight" and weight == 0:
        weight = unit = None
    return {
        "order": _positive_int(item.get("order")) or position,
        "name": _text(item.get("exercise_name")),
        "weight": weight,
        "unit": unit,
        "basis": basis,
        "reps": _positive_int(item.get("repetitions")),
        "done": None,
    }


def _xunji_sets(movements):
    result = []
    for movement in movements:
        if not isinstance(movement, dict) or not isinstance(movement.get("sets"), list):
            continue
        for item in movement["sets"]:
            if not isinstance(item, dict):
                continue
            result.append({
                "order": len(result) + 1,
                "name": _text(movement.get("name")),
                "type": _text(movement.get("type")),
                "weight": _number(item.get("weight")),
                "unit": _text(item.get("unit")),
                # The v3 training schema supplies no load basis.
                "basis": None,
                "reps": _positive_int(item.get("reps")),
                "done": item.get("done") if isinstance(item.get("done"), bool) else None,
            })
    return result


def _mass_unit(item):
    unit = (item["unit"] or "").lower()
    return "lb" if unit == "lbs" else unit


def _kg(item):
    unit = _mass_unit(item)
    if item["weight"] is None or unit not in ("kg", "lb"):
        return None
    # Round only conversion noise. The original number and unit remain visible.
    return round(item["weight"] * (0.45359237 if unit == "lb" else 1), 8)


def _signature(item):
    kg = _kg(item)
    if item["name"] and item["reps"] and kg and item["basis"] in (None, "total"):
        return item["name"], item["reps"], kg
    return None


def _align(watch, xunji):
    """Keep multiplicity and never shift a whole exercise after one missing set."""
    by_value = defaultdict(deque)
    completed = {j for j, item in enumerate(xunji) if item["done"] is True}
    for j, item in enumerate(xunji):
        if j in completed and (key := _signature(item)):
            by_value[key].append(j)
    repeated = {key for key, indexes in by_value.items() if len(indexes) > 1}
    repeated.update(key for key, n in Counter(map(_signature, watch)).items() if key and n > 1)

    pairs = {}
    remaining = defaultdict(list)
    for i, item in enumerate(watch):
        key = _signature(item)
        if key and by_value.get(key):
            pairs[i] = by_value[key].popleft()
        elif item["name"]:
            remaining[item["name"]].append(i)

    # A unique remaining candidate can expose a difference. With multiple
    # candidates, show each observation separately instead of guessing by order.
    candidates = defaultdict(list)
    for j in completed.difference(pairs.values()):
        if name := xunji[j]["name"]:
            candidates[name].append(j)
    ambiguous = set()
    for name in remaining.keys() & candidates.keys():
        left, right = remaining[name], candidates[name]
        if (len(left) == len(right) == 1 and _signature(watch[left[0]]) not in repeated
                and _signature(xunji[right[0]]) not in repeated):
            pairs[left[0]] = right[0]
        else:
            ambiguous.add(name)
    return pairs, repeated, ambiguous


def _compare_values(left, right, notes):
    """Compare recorded numbers only, never assert equivalent physical loads."""
    different = uncertain = False
    if left["order"] != right["order"]:
        notes.append("两侧记录组序不同")
    if None in (left["reps"], right["reps"]):
        notes.append("次数缺失")
        uncertain = True
    elif left["reps"] != right["reps"]:
        notes.append("次数不同")
        different = True

    watch_kg, xunji_kg = _kg(left), _kg(right)
    if left["basis"] is None and left["weight"] == 0:
        notes.append("手表记录为 0，可能是自重，负重口径待确认")
        uncertain = True
    elif left["basis"] not in (None, "total"):
        notes.append("训记未注明对应负重口径，重量不可直接比较")
        uncertain = True
    elif None in (watch_kg, xunji_kg):
        notes.append("缺少重量或无法确认单位")
        uncertain = True
    else:
        notes.append("仅核对记录值，负重口径未核实")
        if _mass_unit(left) != _mass_unit(right):
            notes.append("已将磅换算为千克对照")
        if watch_kg != xunji_kg:
            notes.append("重量记录值不同")
            different = True
    if different:
        return "different"
    return "uncertain" if uncertain else "same"


def _mapped_pairs(watch_sets, watch, xunji, crosswalk):
    """Pair by verified code and unique target first, then by set position within an exercise."""
    left, right = defaultdict(list), defaultdict(list)
    links = {}
    for i, (raw, item) in enumerate(zip(watch_sets, watch, strict=True)):
        code = raw.get("vendor_exercise_code")
        if raw.get("source") != "lap_62" or type(code) is not int:
            continue
        entry = crosswalk.get(code)
        if entry and entry["zepp_name"] == item["name"]:
            links[i] = entry
            if entry.get("zero_is_bodyweight") and item["weight"] == 0 and item["basis"] is None:
                item["basis"] = "bodyweight"
            if entry["xunji_name"]:
                left[(entry["xunji_name"], entry.get("xunji_type"))].append(i)
    categorized = {name for name, category in left if category}
    for j, item in enumerate(xunji):
        if item["done"] is True and item["name"]:
            name = item["name"]
            right[(name, item["type"] if name in categorized else None)].append(j)
    pairs = {}
    ambiguous = set()
    for key in left.keys() & right.keys():
        name, _ = key
        a, b = left[key], right[key]
        if len(a) == len(b):
            pairs.update(zip(a, b, strict=True))
            continue
        # With a missing or extra set, avoid shifting every subsequent comparison.
        selected, _, _ = _align([dict(watch[i], name=name) for i in a], [xunji[j] for j in b])
        pairs.update((a[i], b[j]) for i, j in selected.items())
        ambiguous.update([name, watch[a[0]]["name"]])
    return pairs, links, ambiguous


def compare_strength(watch_sets: list[dict], movements: list[dict], *, crosswalk=None) -> dict:
    """Compare observed set values for one selected workout on each side.

    Name equality suggests candidates only. Matching numbers do not confirm
    the exercise recognized by the watch or the physical load.
    """
    watch = [_watch_set(item, i) for i, item in enumerate(watch_sets, 1)]
    xunji = _xunji_sets(movements)
    links = {}
    if crosswalk is None:
        pairs, repeated, ambiguous = _align(watch, xunji)
    else:
        pairs, links, ambiguous = _mapped_pairs(watch_sets, watch, xunji, crosswalk)
        repeated = set()
    rows = []

    def add_row(left, right, mapping=None):
        notes = []
        item = left or right
        if left and left["name"]:
            notes.append("手表动作名为厂商参考")
        if mapping and mapping["match"] in ("personal", "session"):
            notes.append("按本人指定的动作对应关系核对")
        elif mapping and mapping["match"] == "alias":
            notes.append("按已核对的动作别名对应")
        if left and left["basis"] == "bodyweight":
            notes.append("按本人指定的自重规则核对" if mapping and mapping.get("zero_is_bodyweight")
                         else "手表标注自重，额外负重未知")
        if not item["name"]:
            notes.append("动作名缺失")
        if right and right["done"] is False:
            status = "unfinished"
            notes.append("训记标为未完成")
        elif right and right["done"] is None:
            status = "xunji_only"
            notes.append("训记完成状态未知")
        else:
            if _signature(item) in repeated:
                notes.append("同名同数值重复，按出现顺序列示")
            if left and right:
                status = _compare_values(left, right, notes)
            else:
                status = "watch_only" if left else "xunji_only"
                if mapping and mapping["match"] == "ambiguous":
                    notes.append("动作对应关系存在冲突")
                elif item["name"] in ambiguous:
                    notes.append("同名多组，无法唯一配对")
                elif crosswalk is not None:
                    notes.append("没有可配对的动作或已完成组")
                elif item["name"]:
                    notes.append("未找到可配对的同名组")
        rows.append({"watch": left, "xunji": right, "status": status, "notes": notes, "mapping": mapping})

    for i, left in enumerate(watch):
        add_row(left, xunji[pairs[i]] if i in pairs else None, links.get(i))
    used = set(pairs.values())
    for j, right in enumerate(xunji):
        if j not in used:
            add_row(None, right)

    counts = Counter(row["status"] for row in rows)
    completed = sum(item["done"] is True for item in xunji)
    summary = {
        "watch_sets": len(watch), "xunji_sets": len(xunji), "completed": completed,
        "paired": len(pairs),
        "direct_name_pairs": sum(watch[i]["name"] == xunji[j]["name"] for i, j in pairs.items()),
        "coverage": {
            "watch_paired": len(pairs) / len(watch) if watch else None,
            "xunji_completed_paired": len(pairs) / completed if completed else None,
        },
    }
    for status in ("same", "different", "uncertain", "watch_only", "xunji_only", "unfinished"):
        summary[status] = counts[status]
    return {"summary": summary, "rows": rows}


def _unique_order(left, right):
    """A visual aid only. Show positions when a complete ordering has just one alignment."""
    if len(left) < len(right):
        return {j: i for i, j in _unique_order(right, left).items()}

    def fit(reverse):
        indexes = iter(sorted(range(len(left)), reverse=reverse))
        matched = {}
        for j in sorted(range(len(right)), reverse=reverse):
            i = next((k for k in indexes if len(left[k]) == len(right[j])), None)
            if i is None:
                return {}
            matched[i] = j
        return matched

    earliest = fit(False)
    return earliest if earliest == fit(True) else {}


def order_candidates(watch_sets: list[dict], movements: list[dict]) -> dict:
    """Display equal-length consecutive blocks side by side, separate from name matching."""
    watch = [_watch_set(item, i) for i, item in enumerate(watch_sets, 1)]
    left = [list(group) for _, group in groupby(watch, key=lambda s: s["name"])]
    right = [[s for s in _xunji_sets([m]) if s["done"] is True] for m in movements]
    right = [items for items in right if items]
    matched = _unique_order(left, right) if all(item["name"] for item in watch) else {}
    blocks = []
    counts = Counter()
    for index, items in enumerate(left):
        other = right[matched[index]] if index in matched else []
        block = {"watch_name": items[0]["name"], "xunji_name": other[0]["name"] if other else None,
                 "watch_start": items[0]["order"], "sets": []}
        for pos, item in enumerate(items):
            record = other[pos] if other else None
            weight, reps = "unknown", "unknown"
            if item["basis"] == "bodyweight":
                weight = "bodyweight"
            elif item["weight"] == 0 and item["basis"] is None:
                weight = "zero_unresolved"
                counts["unresolved_zero"] += 1
            if record:
                counts["compared"] += 1
                if None not in (item["reps"], record["reps"]):
                    reps = "same" if item["reps"] == record["reps"] else "different"
                    counts["same_reps"] += reps == "same"
                if (weight == "unknown" and item["basis"] in (None, "total")
                        and _kg(item) and _kg(record)):
                    weight = "same" if _kg(item) == _kg(record) else "different"
                    counts["same_weight"] += weight == "same"
                counts["same_both"] += reps == weight == "same"
            block["sets"].append({"watch": item, "xunji": record, "weight": weight, "reps": reps})
        blocks.append(block)
    return {"basis": "order_and_set_count_only", "blocks": blocks,
            **{key: counts[key] for key in ("compared", "same_reps", "same_weight", "same_both", "unresolved_zero")}}
