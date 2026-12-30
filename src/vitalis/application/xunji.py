"""Private, single-day, read-only comparison. No training is imported into health facts."""
import hashlib
import json
from datetime import UTC, date, datetime

from .xunji_compare import compare_strength, order_candidates


class XunjiError(RuntimeError):
    def __init__(self, status: int, *, retry_after: int = 0):
        self.status = status
        self.retry_after = retry_after
        super().__init__({
            403: "请检查训记密钥、会员状态及开放权限",
            404: "此用户未连接训记或 Zepp 绑定已改变",
            409: "已有训记连接，未覆盖",
            422: "请检查日期与密钥格式",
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
        result["started_at"] = train.get("started_at")
        clipped |= bool(train.get("truncated"))
        for movement in train["movements"]:
            clipped |= bool(movement.get("truncated"))
            result["movements"].append({
                "name": movement.get("name"),
                "sets": [{k: item.get(k) for k in ("done", "reps", "weight", "unit")}
                         for item in movement["sets"]],
            })
    result["truncated"] = clipped
    return result


class TrainingReview:
    def __init__(self, files, account_for, workouts, query, zone):
        self.files = files
        self.account_for = account_for
        self.workouts = workouts
        self.query = query
        self.zone = zone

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
            if (not user or user != binding["user"] or binding["account"] != self.account_for(user)):
                raise XunjiError(404)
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
            result["watch"].update(started_at=workout.get("started_at"), fetched_at=details.get("fetched_at"),
                                   sets=len(sets))
            if not sets:
                return False if background else {**result, "state": "partial"}
            marker = hashlib.sha256(json.dumps([workout["workout_id"], sets], sort_keys=True).encode()).hexdigest()
            cached = self.files.cache(binding, day)
            if background and cached and cached["marker"] == marker:
                return False
            if cached and (datetime.now(UTC) - datetime.fromisoformat(cached["fetched_at"])).total_seconds() < 30:
                if background:
                    return False
            else:
                data = self.query(binding["key"], day)
                cached = _snapshot(data, day, marker)
                self.files.save_cache(binding, cached)
            if binding["account"] != self.account_for(user):
                raise XunjiError(404)
            if background:
                return True
        result["xunji"] = {"source": "xunji", **{k: cached.get(k) for k in (
            "count", "truncated", "started_at", "fetched_at")}}
        if cached["truncated"]:
            return {**result, "state": "partial"}
        if cached["count"] != 1:
            return {**result, "state": "ambiguous" if cached["count"] else "no_data"}
        movements = cached["movements"]
        if not movements or not any(m["sets"] for m in movements):
            return {**result, "state": "partial"}
        return {**result, "state": "ready", **compare_strength(sets, movements),
                "order_candidates": order_candidates(sets, movements)}
