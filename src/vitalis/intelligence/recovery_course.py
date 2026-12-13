"""Compare matched nights after a body signal alert. No diagnosis or training clearance."""

from dataclasses import replace
from datetime import timedelta

from .profile import RawDailyProfile
from .readiness import body_signal_inputs, body_signal_warning


COURSE_VERSION = "overnight-change-1"
_LABELS = {"resting_hr": "静息心率", "hrv": "HRV", "respiratory_rate": "呼吸频率",
           "skin_temperature_delta": "皮温偏差"}
_CHANGE_Z = .75
_RANGE_Z = 1.5
_STREAM_KEYS = ("source", "source_scope", "device_id", "unit")


def overnight_change(raw: RawDailyProfile, today: dict, *, unusual_hrv: bool, discomfort: bool) -> dict:
    """Re-evaluate prior nights as of this review, then compare against one fixed baseline."""
    days = [raw.day - timedelta(days=i) for i in (2, 1, 0)]
    result = {
        "version": COURSE_VERSION, "date_basis": "sleep_day", "as_of": raw.as_of.isoformat(),
        "days": [d.isoformat() for d in days], "window_days": 28,
        "state": "INSUFFICIENT_DATA", "evidence": {}, "summary": None,
    }
    history = [body_signal_warning(replace(raw, day=d)) for d in days[:2]] + [today]
    flags = [{item["fact"] for item in row["evidence"]} for row in history]
    relevant = set.union(*flags)
    inputs = body_signal_inputs(raw, nights=3)
    for name, item in inputs.items():
        if item["status"] != "AVAILABLE" or None in item["nightly_z"]:
            continue
        stream = {k: item["provenance"][k] for k in _STREAM_KEYS}
        # A longer window may select a different stream than the original alert.
        if any(
            any(row["nightly" if row["watch"] else "inputs"][name]["provenance"].get(k) != v
                for k, v in stream.items())
            for row, signalled in zip(history, flags) if name in signalled
        ):
            continue
        result["evidence"][name] = {**stream, **{k: v for k, v in item.items() if k != "provenance"}}
    evidence = result["evidence"]
    # A clearly adverse single reading may be absent from the three-night
    # comparison if yesterday is missing. Do not silently call it resolved.
    adverse_today = {
        name for name, item in today["nightly"].items()
        if item.get("direction") == item["adverse"]
        and (abs(item.get("robust_z") or 0) >= _RANGE_Z or abs(item.get("percent") or 0) >= 10)
    }
    if len(evidence) < 2 or not (relevant | adverse_today).issubset(evidence):
        if relevant:
            result["summary"] = "连续三晚可比记录不足，暂时无法判断变化。"
        return result
    if not relevant:
        return {**result, "state": "NO_RECENT_ALERT"}

    closer, farther, crossed, newly_adverse = [], [], [], []
    comparisons = []
    for name in _LABELS:
        if name not in evidence:
            continue
        item = evidence[name]
        _, previous, current = item["nightly_z"]
        delta = abs(current) - abs(previous)
        sign = 1 if item["adverse"] == "above" else -1
        if sign * previous < _RANGE_Z <= sign * current:
            newly_adverse.append(_LABELS[name] + ("偏高" if sign == 1 else "偏低"))
            # Crossing this threshold does not establish when a decline began.
            label = "HRV " if name == "hrv" else _LABELS[name]
            comparisons.append(label + ("比前一晚更高" if sign == 1 else "比前一晚更低"))
        elif name in relevant and sign * current <= -_RANGE_Z and sign * previous > 0:
            crossed.append(_LABELS[name])
        elif delta >= _CHANGE_Z and name in relevant:
            farther.append(_LABELS[name])
        elif delta <= -_CHANGE_Z and name in relevant:
            closer.append(_LABELS[name])
    result.update(closer=closer, farther=farther, crossed=crossed, newly_adverse=newly_adverse)

    def in_range(index):
        return all(abs(x["nightly_z"][index]) < _RANGE_Z for x in evidence.values())

    if flags[2] and not (flags[0] or flags[1]):
        state, message = "NEW_DEVIATION", "昨夜出现多项指标偏离，前两晚未触发同类提醒"
    elif not flags[2] and not unusual_hrv and in_range(2):
        if flags[0] and not flags[1] and in_range(1):
            state, message = "BACK_IN_RANGE", "可比的夜间指标已连续两晚回到个人范围"
        else:
            state, message = "RETURNING", "可比的夜间指标回到个人范围，目前只观察到一晚"
    elif unusual_hrv:
        state, message = "MIXED", "昨夜 HRV 明显升高，暂时无法确认此前的偏离是否缓解"
    elif crossed:
        state, message = "MIXED", "、".join(crossed) + "从一侧偏离转向另一侧，暂时无法判断变化"
    elif newly_adverse:
        state = "MIXED" if closer else "WORSENING"
        message = "、".join(closer) + "更接近平时。" if closer else ""
        message += "，".join(comparisons)
    elif closer and farther:
        state, message = "MIXED", "夜间指标变化不一致，" + "、".join(closer) + "更接近平时，" + "、".join(farther) + "偏离加大"
    elif farther:
        state, message = "WORSENING", "与前一晚相比，" + "、".join(farther) + "偏离加大"
    elif closer:
        state, message = "IMPROVING", "与前一晚相比，" + "、".join(closer) + "更接近平时"
        if not in_range(2):
            message += "，部分指标仍偏离"
    else:
        state, message = "PERSISTING", "夜间指标仍有偏离，与前一晚相比变化不明显"
    if discomfort:
        message += "，今天仍以你反馈的不适为准"
    return {**result, "state": state, "summary": message + "。"}
