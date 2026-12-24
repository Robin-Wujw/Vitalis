"""Hermes-only investigation. Neither reviewer gets tools or dialogue."""
from __future__ import annotations

import asyncio
from datetime import date, timedelta
import json
import os
from pathlib import Path
import runpy
from urllib.parse import urlsplit

import httpx


_NAME = "vitalis_investigate"
_ROLES = {
    "course": ("从多指标变化中选出最值得细看的触发日。留意周均值掩盖的突变、连续偏离和后续变化，"
               "分别使用 onset、persistence、follow_up。"),
    "challenge": ("独立寻找会改变解读的反证。优先核对覆盖缺口、前一活动日训练、睡眠、指标分歧。"
                  "分别使用 coverage、training、sleep、discordance。缺记录不能当作零。"),
}
_CHECKS = {"course": {"onset", "persistence", "follow_up"},
           "challenge": {"coverage", "training", "sleep", "discordance"}}
_COLUMNS = ("day", "stream", "status", "signals", "hrv_ms", "sleep_rhr_bpm", "skin_temp_delta_C",
            "sleep_minutes", "prior_activity_day_training_minutes", "limitations")
_MATCH = {"WATCH": "single_night_match", "WARNING": "two_night_match", "NO_ALERT": "no_match",
          "INSUFFICIENT_DATA": "insufficient_data"}
_SCHEMA = {
    "name": _NAME,
    "description": "近期整体身体状态、恢复波动、上周或上上周状态追问时，先查 28 晚逐日变化和反证。"
                   "只读。默认省略 day 使用今天的快照，单项读数或明确指定的报告走原查询。",
    "parameters": {"type": "object", "additionalProperties": False, "properties": {
        "day": {"type": "string", "description": "快照截止日期 YYYY-MM-DD，默认今天。"},
    }},
}


def _failure(code, retry=False, action="check_configuration"):
    return {"state": "failed", "failure_code": code, "retryable": retry, "next_action": action}


def _read(params):
    # Reuse the installed thin client: scoped origin, token rotation, no redirects.
    script = Path(os.environ["HERMES_HOME"]) / "skills/vitalis/scripts/vitalis_api.py"
    api = runpy.run_path(str(script))
    try:
        return api["request"]("GET", "intelligence/recovery-review", api["access_token"](), params=params)
    except api["ClientError"] as exc:
        if exc.http_status == 404:
            return _failure("snapshot_missing", action="check_report_state")
        if exc.http_status in (401, 403):
            return _failure("access_denied", action="check_access")
        return _failure("review_unavailable", True, "read_saved_reports")


async def complete_review(config, messages, *, transport=None):
    # No auxiliary provider fallback. The installed Hermes model must also
    # match the operator's pinned endpoint before any data may leave this host.
    base = os.getenv("VITALIS_REVIEW_BASE_URL", "").rstrip("/")
    url = urlsplit(base)
    key = os.getenv("OPENAI_API_KEY")
    if (not key or url.scheme != "https" or not url.hostname or url.username is not None
            or url.query or url.fragment or config.get("provider") != "custom"
            or config.get("api_mode") != "chat_completions" or not config.get("default")
            or (config.get("base_url") or "").rstrip("/") != base):
        return None
    async with httpx.AsyncClient(transport=transport, timeout=10, trust_env=False,
                                 follow_redirects=False) as client:
        response = await client.post(base + "/chat/completions",
            headers={"Authorization": "Bearer " + key},
            json={"model": config["default"], "messages": messages, "max_completion_tokens": 512})
        if response.status_code != 200:
            return None
        return response.json()["choices"][0]["message"]["content"]


async def _review(role, facts, allowed, complete):
    messages = [
        {"role": "system", "content": _ROLES[role] +
         '只选择资料中的 single_night_match 或 two_night_match 日期。仅返回 JSON {"day":"YYYY-MM-DD","check":"英文选项"}。'
         "不得诊断、编造读数或给出行动指令。"},
        {"role": "user", "content": facts},
    ]
    try:
        result = json.loads(await asyncio.wait_for(complete(role, messages), timeout=12))
        if (isinstance(result, dict) and set(result) == {"day", "check"}
                and result["day"] in allowed and result["check"] in _CHECKS[role]):
            return role, result
    except Exception:
        # Never expose provider bodies, secrets or arbitrary model text.
        pass
    return role, None


def _timeline(report):
    rows = []
    for row in report["timeline"]:
        values = row["values"]
        rows.append([row["day"], row.get("stream"), _MATCH[row["status"]], row["signals"], values.get("hrv"),
                     values.get("resting_hr"), values.get("skin_temperature_delta"), row["sleep_minutes"],
                     row["prior_activity_day_training_minutes"], row.get("limitations", [])])
    return {"columns": _COLUMNS, "rows": rows}


def _project(report):
    """Keep IDs, source text and full trace metadata out of the model context."""
    if "timeline" not in report:
        return report
    result = {k: report[k] for k in (
        "analysis_run_id", "generated_at", "state", "source_mode", "period_start", "period_end",
        "timezone", "date_basis", "qualification", "comparable_days", "coverage_ratio", "observed_days",
        "episodes", "reviewers", "detail_state", "next_action", "failure_code",
    ) if k in report}
    result["timeline"] = _timeline(report)
    result["limits"] = {
        "cause_ranking": "unsupported", "at_the_time": "unknown", "notification_sent": "unknown",
        "recovery_confirmed": "unknown",
        "meaning": "事后回看符合观察规则的日期。不能证明当时已识别、提醒或送达，不能区分疾病和训练等原因。",
    }
    result["evidence"] = {}
    for n in [report["latest"], *report.get("nights", [])]:
        result["evidence"][n["day"]] = {
            name: {k: reading[k] for k in (
                "baseline", "unit", "reference_start", "reference_end", "reference_days", "coverage_ratio",
                "comparison_nights", "compared_values", "source_scope", "observed_at", "fetched_at",
            )}
            for name, reading in n["readings"].items()
        }
    return result


async def investigate(args, read, complete):
    if not isinstance(args, dict) or set(args) - {"day"}:
        return _failure("invalid_arguments", action="correct_request")
    try:
        if "day" in args and date.fromisoformat(args["day"]).isoformat() != args["day"]:
            return _failure("invalid_arguments", action="correct_request")
    except (TypeError, ValueError):
        return _failure("invalid_arguments", action="correct_request")
    try:
        report = await asyncio.to_thread(read, args)
    except Exception:
        return _failure("review_unavailable", True, "read_saved_reports")
    if report.get("state") == "failed" and "analysis_run_id" not in report:
        return report
    report.update(reviewers={}, detail_state="not_requested")
    if report["state"] != "current" or not report["episodes"]:
        return report

    # Both reviewers see the same small fact set, never the user's suggestion,
    # the other reviewer's framing, IDs, device strings, notes or tool handles.
    allowed = {r["day"] for r in report["timeline"] if r["status"] in {"WATCH", "WARNING"}}
    if not allowed:
        return report
    facts = json.dumps(_timeline(report), ensure_ascii=False, separators=(",", ":"))
    choices = await asyncio.gather(*(_review(role, facts, allowed, complete) for role in _ROLES))
    reviewers = report["reviewers"] = {k: v for k, v in choices if v}
    # One bounded detail read. A second, distant focus stays in the overview.
    anchor = reviewers.get("course") or reviewers.get("challenge")
    focus = anchor["day"] if anchor else report["episodes"][-1]["start"]
    event = next(e for e in report["episodes"] if e["start"] <= focus <= e["last_signal"])
    first, last = map(date.fromisoformat, (event["start"], event["last_signal"]))
    first = max(date.fromisoformat(report["period_start"]), first - timedelta(days=1),
                date.fromisoformat(focus) - timedelta(days=3))
    last = min(date.fromisoformat(report["period_end"]), last + timedelta(days=1), first + timedelta(days=6))
    try:
        details = await asyncio.to_thread(read, {
            "day": report["period_end"], "start": first.isoformat(), "end": last.isoformat(),
        })
        if details.get("state") == "current" and details["analysis_run_id"] == report["analysis_run_id"]:
            report.update(nights=details["nights"], detail_state="available")
        else:
            report["detail_state"] = "unavailable" if details.get("state") == "failed" else "run_changed"
    except Exception:
        report["detail_state"] = "unavailable"
    return report


def register(ctx):
    from hermes_cli.config import load_config

    async def handler(args, **kwargs):
        async def complete(role, messages):
            return await complete_review(load_config()["model"], messages)
        try:
            result = _project(await investigate(args, _read, complete))
            return json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            return json.dumps(_failure("review_unavailable", True, "read_saved_reports"))

    ctx.register_tool(name=_NAME, toolset="vitalis_review", schema=_SCHEMA, handler=handler,
                      is_async=True, description=_SCHEMA["description"])
