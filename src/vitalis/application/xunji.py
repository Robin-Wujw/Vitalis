"""Private, single-day, read-only comparison. No training is imported into health facts."""
import hashlib
import json
from collections import Counter
from datetime import UTC, date, datetime

from .exercise_crosswalk import build_crosswalk, is_rest_interval
from .exercise_suggestions import attach_suggestions
from .xunji_backfill import preview_day, watch_times
from .xunji_compare import compare_strength, order_candidates


class XunjiError(RuntimeError):
    def __init__(self, status: int, *, retry_after: int = 0):
        self.status = status
        self.retry_after = retry_after
        super().__init__({
            403: "请检查训记密钥、会员状态及开放权限",
            404: "此用户未连接训记或 Zepp 绑定已改变",
            409: "训记连接或动作映射冲突，未覆盖",
            422: "请检查日期、密钥或动作映射格式",
            429: "训记查询限频，请稍后再试",
            502: "训记查询失败或返回数据不完整",
            503: "请检查训记连接配置和加密环境",
        }[status])


def _snapshot(data, day, marker):
    """Keep only the short-lived subset used for comparison; omit notes, IDs and links."""
    trains = data["trains"]
    clipped = bool(data.get("truncated"))
    result = {"day": day.isoformat(), "marker": marker, "count": len(trains),
              "fetched_at": datetime.now(UTC).isoformat(), "movements": []}
    if len(trains) == 1:
        train = trains[0]
        result["started_at"] = train.get("started_at", train.get("start"))
        result["ended_at"] = train.get("ended_at", train.get("end"))
        clipped |= bool(train.get("truncated"))
        for movement in train["movements"]:
            clipped |= bool(movement.get("truncated"))
            result["movements"].append({
                "name": movement.get("name"), "type": movement.get("type"),
                "sets": [{k: item.get(k) for k in ("done", "reps", "weight", "unit")}
                         for item in movement["sets"]],
            })
    result["truncated"] = clipped
    return result


class TrainingReview:
    def __init__(self, files, account_for, workouts, query, zone, *, movements, zepp, revision):
        self.files = files
        self.account_for = account_for
        self.workouts = workouts
        self.query = query
        self.zone = zone
        self.movements = movements
        self.zepp = zepp
        self.revision = revision

    def _check_owner(self, binding, user):
        if not user or user != binding["user"] or binding["account"] != self.account_for(user):
            raise XunjiError(404)

    def poll_owner(self) -> tuple[str, str]:
        with self.files.lock():
            binding = self.files.binding()
            self._check_owner(binding, binding["user"])
            return binding["user"], binding["account"]

    def _directory(self, binding, day, rules):
        catalog = self.files.mapping_data(binding, "catalog")
        if not catalog or (datetime.now(UTC) - datetime.fromisoformat(catalog["fetched_at"])).total_seconds() >= 30:
            catalog = {**self.movements(binding["key"]), "fetched_at": datetime.now(UTC).isoformat()}
            self.files.save_mapping_data(binding, "catalog", catalog)
        entries = build_crosswalk(self.zepp, catalog["movements"], catalog["custom_movements"], rules,
                                  day=day.isoformat())
        suggested = attach_suggestions(entries, catalog["movements"], catalog["custom_movements"])
        counts = Counter(entry["match"] for entry in entries)
        matched = sum(entry["xunji_name"] is not None for entry in entries)
        return {
            "revision": self.revision, "xunji_version": catalog.get("version"),
            "fetched_at": catalog["fetched_at"], "activity_day": day.isoformat(),
            "zepp_count": len(entries), "xunji_count": len(catalog["movements"]),
            "matched": matched, "suggested": suggested, "by_match": dict(counts),
            "coverage": matched / len(entries) if entries else None, "entries": entries,
        }

    def mappings(self, user: str, day: date, *, keyword: str = "") -> dict:
        with self.files.lock():
            binding = self.files.binding()
            self._check_owner(binding, user)
            result = self._directory(binding, day, self.files.mapping_data(binding, "rules") or [])
            self._check_owner(binding, user)
        term = keyword.strip().casefold()
        if term:
            result["entries"] = [
                row for row in result["entries"]
                if str(row["code"]) == term or any(term in (row[k] or "").casefold()
                    for k in ("zepp_name", "xunji_name", "vitalis_id", "canonical_id"))
                or any(term in name.casefold() for name in row.get("suggestions", ()))
            ]
        return result

    def assign(self, user: str, rules: list[dict]) -> int:
        """Explicit owner-approved assignments only. Never learn from a workout's set order."""
        if not isinstance(rules, list) or not rules or len(rules) > len(self.zepp):
            raise XunjiError(422)
        pending = {}
        for rule in rules:
            if not isinstance(rule, dict):
                raise XunjiError(422)
            if "rest_only" in rule:
                if (rule.keys() != {"code", "zepp_name", "rest_only"} or rule.get("rest_only") is not True
                        or type(rule["code"]) is not int or rule["code"] != 108
                        or rule["zepp_name"] != "组间行走" or rule["code"] in pending):
                    raise XunjiError(422)
                pending[rule["code"]] = rule
                continue
            required = {"code", "zepp_name", "xunji_name"}
            if (not required <= rule.keys() <= required | {"xunji_type", "zero_is_bodyweight"}
                    or "zero_is_bodyweight" in rule and type(rule["zero_is_bodyweight"]) is not bool
                    or type(rule["code"]) is not int or rule["code"] in pending
                    or any(not isinstance(rule[k], str) or not rule[k] or rule[k].strip() != rule[k]
                           for k in rule.keys() & {"zepp_name", "xunji_name", "xunji_type"})):
                raise XunjiError(422)
            pending[rule["code"]] = rule
        with self.files.lock():
            binding = self.files.binding()
            self._check_owner(binding, user)
            old = self.files.mapping_data(binding, "rules") or []
            merged = {r["code"]: r for r in old} | pending
            day = datetime.now(UTC).date()
            directory = self._directory(binding, day, list(merged.values()))
            accepted = {row["code"] for row in directory["entries"] if row["match"] in {"personal", "rest"}}
            if accepted != set(merged):
                raise XunjiError(409)
            self._check_owner(binding, user)
            self.files.save_mapping_data(binding, "rules", list(merged.values()))
            return len(merged)

    def connect(self, user, key, day):
        if not key or len(key) > 2048 or not key.isascii() or not key.isprintable() or " " in key:
            raise XunjiError(422)
        with self.files.lock():
            if self.files.path.exists():
                raise XunjiError(409)
            owner = self.account_for(user)
            if not owner:
                raise XunjiError(404)
            data = self.query(key, day)
            binding = {"user": user, "account": owner, "key": key}
            if owner != self.account_for(user):
                raise XunjiError(404)
            self.files.create(binding)
            self.files.save_cache(binding, _snapshot(data, day, None))

    def prepare(self, day: date) -> bool:
        """Only fetch after a new or corrected Zepp strength detail is available."""
        return self._review(None, day, background=True)

    def compare(self, user: str, day: date) -> dict:
        return self._review(user, day, background=False)

    def _review(self, user, day, *, background):
        with self.files.lock():
            binding = self.files.binding()
            if background:
                user = binding["user"]
            self._check_owner(binding, user)
            page = self.workouts(user, start=day, end=day, timezone_name=self.zone, family="strength",
                                 source="zepp", include_strength_details=True, limit=20)
            workouts = page["workouts"]
            result = {
                "range": {"from": day.isoformat(), "to": day.isoformat(),
                          "timezone": self.zone, "day_semantics": "activity_day"},
                "watch": {"source": "zepp", "count": page["total"], "coverage": page["coverage"]},
            }
            if page["coverage"]["truncated"] or page["total"] != 1 or len(workouts) != 1:
                if background:
                    return False
                state = "partial" if page["coverage"]["truncated"] else "ambiguous" if workouts else "no_data"
                return {**result, "state": state}
            workout = workouts[0]
            details = workout["strength_details"]
            sets = details["strength_sets"]
            result["watch"].update(started_at=workout.get("started_at"), ended_at=workout.get("ended_at"),
                                   fetched_at=details.get("fetched_at"),
                                   sets=len(sets))
            if not sets:
                return False if background else {**result, "state": "partial"}
            rules = self.files.mapping_data(binding, "rules") or []
            signature = [workout["workout_id"], workout.get("started_at"), workout.get("ended_at"),
                         workout.get("vendor_reported_sets"), sets, rules, self.revision]
            marker = hashlib.sha256(json.dumps(signature, sort_keys=True, default=str).encode()).hexdigest()
            cached = self.files.cache(binding, day)
            if background and cached and cached["marker"] == marker:
                return False
            if not cached or (datetime.now(UTC) - datetime.fromisoformat(cached["fetched_at"])).total_seconds() >= 30:
                data = self.query(binding["key"], day)
                cached = _snapshot(data, day, None)
            self._check_owner(binding, user)
            result["xunji"] = {"source": "xunji", **{k: cached.get(k) for k in (
                "count", "truncated", "started_at", "ended_at", "fetched_at")}}
            watch = watch_times(workout, day, self.zone)
            first, last = cached.get("started_at"), cached.get("ended_at")
            if (watch and type(first) is int and type(last) is int and 10**12 <= first < last < 10**13):
                result["time_comparison"] = {
                    "unit": "ms", "watch_elapsed": watch["end"] - watch["start"],
                    "xunji_elapsed": last - first, "xunji_minus_watch_start": first - watch["start"],
                    "xunji_minus_watch_end": last - watch["end"],
                }
            movements = cached["movements"]
            partial = cached["truncated"] or cached["count"] == 1 and not any(m["sets"] for m in movements)
            if partial or cached["count"] > 1:
                # Local rest designations do not depend on a successful vendor lookup.
                entries = build_crosswalk(self.zepp, [], [], rules, day=day.isoformat())
            else:
                directory = self._directory(binding, day, rules)
                self._check_owner(binding, user)
                entries = directory.pop("entries")
            crosswalk = {entry["code"]: entry for entry in entries}
            if not partial and not cached["count"]:
                cached["preview"] = preview_day(day, workouts, {**cached, "sessions": []}, crosswalk, zone=self.zone)
            if cached["marker"] != marker:
                cached["marker"] = marker
                self.files.save_cache(binding, cached)
            if background:
                return True
        rests = [s for s in sets if is_rest_interval(s, crosswalk)]
        if rests:
            result["watch"]["rest_intervals"] = [
                {"order": s.get("order"), "code": s["vendor_exercise_code"], "name": s["exercise_name"],
                 "duration_seconds": s.get("duration_seconds")} for s in rests
            ]
            sets = [s for s in sets if not is_rest_interval(s, crosswalk)]
            result["watch"]["sets"] = len(sets)
        if partial or cached["count"] > 1:
            return {**result, "state": "partial" if partial else "ambiguous"}
        unresolved = {}
        for item in sets:
            code = item.get("vendor_exercise_code")
            if item.get("source") == "lap_62" and type(code) is int:
                entry = crosswalk.get(code)
                if (entry and entry["match"] in {"unmatched", "ambiguous"}
                        and item.get("exercise_name") == entry["zepp_name"]):
                    unresolved[code] = entry
        result["needs_confirmation"] = list(unresolved.values())
        if not cached["count"]:
            return {**result, "state": "no_data", "mapping": directory, "preview": cached["preview"]}
        return {**result, "state": "ready", "mapping": directory,
                **compare_strength(sets, movements, crosswalk=crosswalk),
                "order_candidates": order_candidates(sets, movements)}
