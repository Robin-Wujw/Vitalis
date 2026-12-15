"""Render already-computed report projections without I/O or health algorithms."""
from __future__ import annotations

import html
import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
from html.parser import HTMLParser
from typing import Any, Literal
from urllib.parse import urlsplit

from .public_reports import EVENING_CUTOFF_NOTICE, PublicReportView, report_presentation, to_public_report_view
from .report_formatting import minutes_text, number, payload_of, timestamp_text
from .report_review import REVIEW_SECTIONS

RENDERER_VERSION = "9.0"
ReportTarget = Literal["markdown", "html"]
_MEDIA_TYPES = {"markdown": "text/markdown", "html": "text/html"}
_LABELS = {"morning": "晨报", "daily": "日报", "evening": "晚报", "weekly": "周报", "monthly": "月报"}
_SOURCE_MODE_LABELS = {"mock": "合成数据", "real": "真实数据", "replay": "回放数据"}
_UNITS = {
    "min": "分钟", "minutes": "分钟", "steps": "步", "steps/day": "步/日",
    "ms": "毫秒", "bpm": "次/分", "km": "公里", "m": "米", "kcal": "千卡",
    "sessions": "次", "days": "天", "sets": "组", "sessions/week": "次/周",
    "brpm": "次/分钟", "score": "分", "load": "负荷单位", "times": "次",
    "events/hour": "次/小时", "observations": "项", "ml/kg/min": "ml/kg/min",
}
_BASIS = {"per_hand": "每手", "total": "总重", "machine": "器械标示", "bodyweight": "自重"}


@dataclass(frozen=True)
class RenderedReport:
    title: str
    content: str
    media_type: str
    renderer_version: str = RENDERER_VERSION
    template: str = field(init=False)
    content_sha256: str = field(init=False)

    def __post_init__(self) -> None:
        target = next((key for key, value in _MEDIA_TYPES.items() if value == self.media_type), None)
        if target is None:
            raise ValueError("unsupported report media type")
        validate_report_content(self.content, target)
        object.__setattr__(self, "template", target)
        object.__setattr__(self, "content_sha256", sha256(self.content.encode("utf-8")).hexdigest())

    def as_dict(self) -> dict[str, str]:
        return {
            "title": self.title, "content": self.content, "media_type": self.media_type,
            "template": self.template, "renderer_version": self.renderer_version,
            "content_sha256": self.content_sha256,
        }


def _plain(value: Any) -> str:
    return " ".join(str(value if value is not None else "").split())


def _markdown(value: Any) -> str:
    # Only templates create Markdown structure. Field newlines, raw HTML,
    # links, and heading markers are displayed as text in both channels.
    text = html.escape(_plain(value), quote=False).replace("\\", "&#92;")
    text = re.sub(r"([`*_{}\[\]#|!])", r"\\\1", text)
    return re.sub(r"(?i)\b(https?|javascript|data):", lambda match: match.group(1) + "&#58;", text)


def _value(value: Any, unit: str, digits: int = 0) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        raise ValueError("report metric must contain a finite numeric value")
    if unit in {"min", "minutes", "分钟"}:
        return minutes_text(round(value)) or ""
    if unit in {"min/night", "分钟/晚"}:
        return (minutes_text(round(value)) or "") + "/晚"
    shown = number(value, digits)
    label = _UNITS.get(unit, unit)
    return f"{shown} {label}".strip()


def _comparison(metric: dict[str, Any], *, with_change: bool = True) -> str | None:
    comparison = metric.get("comparison")
    if not comparison:
        return None
    label = _plain(comparison.get("label"))
    parts = [label]
    start, end = comparison.get("reference_period_start"), comparison.get("reference_period_end")
    period_text = (str(start) if start == end else f"{start}—{end}") if start and end else ""
    if period_text and period_text not in label:
        parts.append(period_text)
    reference = comparison.get("reference_value")
    if reference is not None:
        parts.append(_value(reference, metric.get("unit", ""), metric.get("digits", 0)))
    change = comparison.get("change_percent")
    if change is not None:
        if not math.isfinite(change):
            raise ValueError("report comparison must be finite")
        if with_change:
            parts.append("持平" if change == 0 else f"变化 {change:+.1f}%")
    return " · ".join(part for part in parts if part) or None


# Which way is better for each key record; unknown metrics stay neutral.
_BETTER_WHEN = {"sleep": 1, "hrv": 1, "rhr": -1, "resting_hr": -1, "steps": 1, "distance": 1, "active": 1, "stress": -1}
_STEADY_PERCENT = 3.0


def _delta(metric: dict[str, Any]) -> dict[str, str] | None:
    """Signed change against the personal reference, with an arrow so tone never relies on color."""
    change = (metric.get("comparison") or {}).get("change_percent")
    if not isinstance(change, (int, float)) or isinstance(change, bool) or not math.isfinite(change):
        return None
    key = str(metric.get("key") or "")
    better = next((sign for prefix, sign in _BETTER_WHEN.items() if key == prefix or key.startswith(prefix + "_")), 0)
    if change == 0:
        return {"text": "持平", "tone": "steady"}
    arrow = "↑" if change > 0 else "↓"
    if abs(change) < _STEADY_PERCENT:
        tone = "steady"
    elif better == 0 or metric["comparison"].get("neutral_display"):
        tone = "neutral"
    else:
        tone = "good" if change * better > 0 else "watch"
    return {"text": f"{arrow} {abs(change):.1f}%", "tone": tone}


def _subtitle(payload: dict[str, Any]) -> str:
    start, end = payload["period_start"], payload["period_end"]
    period = str(start) if start == end else f"{start}—{end}"
    context = payload.get("report_context") or {}
    cutoff = payload.get("as_of")
    if cutoff:
        shown = timestamp_text(cutoff, context.get("timezone") or "UTC")
        if re.search(r" [+-]\d{4}$", shown):
            shown = shown.rsplit(" ", 1)[0]
        if payload.get("kind") in {"daily", "evening"} and shown.startswith(period + " "):
            period = f"数据截至 {shown}"
        else:
            period += f" · 数据截至 {shown}"
    else:
        period += " · 数据截至时间未记录"
    period += f" · {_SOURCE_MODE_LABELS.get(payload['source_mode'], '来源模式未标记')}"
    if context.get("period_mode") == "rolling":
        period += " · 滚动窗口"
    # Delivery and queue states are explained once, in words, by the report's
    # opening notice; the header carries no system labels.
    return period


def _set_weight(row: dict[str, Any]) -> str:
    value = row.get("weight_value")
    basis = _BASIS.get(row.get("weight_basis"), "")
    if row.get("weight_basis") == "bodyweight":
        if value is None or value == 0:
            return "自重"
        unit = row.get("weight_unit")
        load = f"{number(value)} {unit}" if unit else f"{number(value)}（单位未记录）"
        return f"自重 + 负重 {load}"
    if value is None:
        return "负重未记录"
    unit = row.get("weight_unit")
    shown = number(value)
    if not unit:
        return f"负重 {shown}（单位未记录）"
    return f"{basis + ' ' if basis else ''}{shown} {unit}"


def _exercise_lines(exercise: dict[str, Any]) -> list[str]:
    rows = exercise.get("sets") or []
    count = exercise.get("set_count", len(rows))
    if not rows:
        return [f"{count} 组 · 次数和负重未记录"] if count else []
    weights = {(row.get("weight_value"), row.get("weight_unit"), row.get("weight_basis")) for row in rows}
    repetitions = [row.get("repetitions") for row in rows]
    compact = (
        len(weights) == 1 and len(rows) == count
        and all(value is not None for value in repetitions)
        and not any(row.get("duration_seconds") is not None or row.get("rest_seconds") is not None for row in rows)
    )
    if compact:
        # A changing distribution is never replaced by an average dose.
        reps = " / ".join(str(value) for value in repetitions)
        return [f"{_set_weight(rows[0])} · {count} 组 · {reps} 次"]
    lines = []
    for index, row in enumerate(rows, 1):
        repetitions = row.get("repetitions")
        parts = [
            f"第 {row.get('order', index)} 组",
            f"{repetitions} 次" if repetitions is not None else "次数未记录",
            _set_weight(row),
        ]
        if row.get("duration_seconds") is not None:
            parts.append(f"用时 {row['duration_seconds']} 秒")
        if row.get("rest_seconds") is not None:
            parts.append(f"休息 {row['rest_seconds']} 秒")
        lines.append(" · ".join(parts))
    return lines


# (kind, payload): most kinds carry text; "record" carries a key-record dict and
# "zones" an ordered list of (zone, percent, original text). Block markers carry
# the card variant for HTML and render nothing in Markdown.
Item = tuple[str, Any]
# Selection order when a channel budget applies: key records and changes first,
# then training and section facts in reading order, caveats last.
_UNIT_RANKS = {"record": 0, "finding": 0, "fact": 1, "limitation": 2}
_SECTION_OMISSION = "推送篇幅有限，本节另有 {count} 项未展开。"
_FULL_REPORT_NOTE = "完整报告可通过 Vitalis API 或 Hermes 查看。"
# Daily push reports have a stricter readable-content budget than the provider
# transport ceiling, so long histories cannot silently become giant messages.
REPORT_VISIBLE_LIMITS = {
    "morning": 8_000,
    "daily": 10_000,
    "evening": 10_000,
    "weekly": 12_000,
    "monthly": 14_000,
}
_FINDING_HEADINGS = {"morning": "昨夜与今天", "daily": "今天的变化", "evening": "今天的变化", "weekly": "本周变化", "monthly": "本月变化"}
_NEXT_HEADINGS = {"daily": "下一步", "evening": "明日重点", "weekly": "下周重点", "monthly": "下月重点"}
# Reading reports show the engine-curated sections for their own period. Audit
# listings (versions, sample counts, every saved fact) stay in the API payload.
_PERIOD_SECTIONS = {
    "morning": {"yesterday_activity", "observed_training"},
    "weekly": {"sleep_recovery", "training"},
    "monthly": {"sleep_recovery", "associations"},
}
_AUDIT_SECTIONS = {"daily_facts", "daily_quality", "daily_audit"}
_QUALITY_LABELS = {"SUFFICIENT": "数据完整", "PARTIAL": "部分可用", "INSUFFICIENT": "数据不足"}
_NON_CAUSAL = "个人数据观测关联，不表示因果"


def _section_line(section_key: str, text: str) -> str | None:
    # Running class counts are internal bookkeeping; associations are always
    # stated as observed, never causal.
    if section_key in {"training", "training_activity"} and "本次分析的课型" in text:
        return None
    if section_key == "associations" and "不表示因果" not in text:
        return f"{text}（{_NON_CAUSAL}）"
    return text


@dataclass(frozen=True)
class _Section:
    """A block split into framing that is always shown and atomic optional units."""

    head: list[Item]
    units: list[tuple[int, list[Item]]]
    tail: list[Item]


def _block(
    title: str, units: list[tuple[int, list[Item]]], tail: list[Item] | None = None, *, variant: str = "",
) -> _Section:
    return _Section([("block_start", variant), ("h2", title)], units, [*(tail or []), ("block_end", "")])


def _record_units(metrics: list[dict[str, Any]], *, facts_only: bool) -> list[tuple[int, list[Item]]]:
    units = []
    for metric in metrics:
        label = str(metric.get("label") or "已保存记录")
        value = None if metric.get("value") is None else _value(metric["value"], metric.get("unit", ""), metric.get("digits", 0))
        extras = [str(note) for note in (metric.get("detail"), metric.get("gap")) if note]
        comparison = None if facts_only else _comparison(metric)
        record = {
            "heading": label if value is None else f"{label}｜{value}", "label": label, "value": value,
            "notes": [*([comparison] if comparison else []), *extras], "extras": extras,
            "delta": None if facts_only else _delta(metric),
            "reference": None if facts_only else _comparison(metric, with_change=False),
        }
        units.append((_UNIT_RANKS["record"], [("record", record)]))
    return units


_ZONE_LINE = re.compile(r"^(放松|正常|中等压力|高压力)区间 (\d+(?:\.\d+)?)%$")


def _fact_items(lines: list[str]) -> list[Item]:
    """Section facts as rows; the four stress-zone shares become one proportion bar."""
    zones = [(match.group(1), float(match.group(2)), line) for line in lines if (match := _ZONE_LINE.match(line))]
    if len(zones) < 3:
        return [("row", line) for line in lines]
    items: list[Item] = []
    for line in lines:
        if _ZONE_LINE.match(line):
            if line == zones[0][2]:
                items.append(("zones", zones))
            continue
        items.append(("row", line))
    return items


def _workout_units(workout: dict[str, Any], zone: str, *, facts_only: bool) -> list[tuple[int, list[Item]]]:
    info = [str(workout.get("date") or "")]
    if workout.get("started_at"):
        started = timestamp_text(workout["started_at"], zone)
        if info[0] and started.startswith(info[0] + " "):
            info = [started[:16]]
        else:
            info.append(timestamp_text(workout["started_at"], zone, short=True))
    facts = workout.get("facts") or []
    if workout.get("duration_minutes") is not None and not any(line.startswith("全程时间 ") for line in facts):
        info.append(_value(workout["duration_minutes"], "min"))
    summary = [("note", " · ".join(part for part in info if part))]
    summary.extend(("row", str(item)) for item in facts)
    if not facts_only:
        summary.extend(("row", line) for line in workout.get("recovery_facts") or [])
    units = [(_UNIT_RANKS["fact"], summary)]
    for exercise in workout.get("exercises") or []:
        items = [("strong", str(exercise.get("name") or "未识别动作"))]
        items.extend(("paragraph", line) for line in _exercise_lines(exercise))
        if exercise.get("comparison") and not facts_only:
            reference = f"对照 {exercise['reference_date']} · " if exercise.get("reference_date") else ""
            items.append(("note", reference + exercise["comparison"]))
        units.append((_UNIT_RANKS["fact"], items))
    return units


def _training_overview_units(workouts: list[dict], summary: dict | None, zone: str, *, facts_only: bool) -> list[tuple[int, list[Item]]]:
    """Lay out saved totals and original segments without recalculating facts."""
    lines = []
    if summary:
        duration = summary.get("duration") or {}
        total = f"已记录 {summary['session_count']} 段训练"
        if duration.get("value") is not None:
            total += f"，合计 {_value(duration['value'], 'min')}"
        else:
            total += "，总时长记录不完整"
        lines.append(total + "（各段时长相加，不含段间间隔）")
        for group in summary.get("groups") or []:
            parts = [f"{group['label']} {group['session_count']} 段"]
            for field, label in (("duration", "时长"), ("distance", "距离"), ("sets", "设备记录")):
                metric = group.get(field)
                if not metric:
                    continue
                if metric.get("value") is not None:
                    shown = _value(metric['value'], metric['unit'], 2 if field == "distance" else 0)
                    parts.append((label + " " if field == "sets" else "") + shown)
                else:
                    parts.append(f"{label}不完整（{metric['sample_count']}/{metric['total_count']} 段有记录）")
            lines.append(" · ".join(parts))
    units = [(_UNIT_RANKS["finding"], [("row", line) for line in lines])] if lines else []
    if all(workout.get("started_at") for workout in workouts):
        workouts = sorted(workouts, key=lambda workout: str(workout["started_at"]))
    for index, workout in enumerate(workouts, 1):
        details = _workout_units(workout, zone, facts_only=facts_only)
        rank, items = details[0]
        details[0] = (rank, [("strong", f"第 {index} 段 · {workout.get('title') or '训练'}"), *items])
        units.extend(details)
    return units


def _microchart_payload(chart, cutoff: str | None) -> dict:
    """Clip display geometry to the already-recorded report cutoff only."""
    from datetime import datetime
    result = chart.model_dump(mode="json")
    if chart.key == "stress" and cutoff:
        end = min(chart.period_end, datetime.fromisoformat(cutoff.replace("Z", "+00:00")))
        if end > chart.period_start:
            result["period_end"] = end.isoformat()
    return result


def _shown_section(section: dict[str, Any], kind: str) -> bool:
    key = section.get("key")
    return key not in _AUDIT_SECTIONS and bool(section.get("display") or key in _PERIOD_SECTIONS.get(kind, set()))


def _review_block(section: dict) -> _Section:
    # A measured value, its reference and its coverage caveat travel together
    # even when a transport budget forces an omission.
    items = [("paragraph", text) for text in section.get("interpretation") or []]
    for text in section.get("facts") or []:
        fields = text.split("｜")
        items.append(("comparison_row", fields) if len(fields) == 3 else ("row", text))
    items.extend(("note", text) for text in section.get("limitations") or [])
    if section["key"] == "display_daytime":
        items.insert(0, ("h2", section["title"]))
        return _Section([("block_start", "")], [(_UNIT_RANKS["finding"], items)], [("block_end", "")])
    return _block(section["title"], [(_UNIT_RANKS["finding"], items)])


def _report_sections(view: dict[str, Any], presentation: dict[str, Any]) -> tuple[list[Item], list[_Section]]:
    """Lay out the curated report content: key records, plan, changes, training, period sections."""
    kind = view["kind"]
    facts_only = bool(view.get("facts_only"))
    zone = (view.get("report_context") or {}).get("timezone") or "UTC"
    notices = [str(item) for item in [*(view.get("summary") or []), *(view.get("alerts") or [])]]
    footnotes = []
    if kind == "evening" and not facts_only and EVENING_CUTOFF_NOTICE in notices:
        notices.remove(EVENING_CUTOFF_NOTICE)
        footnotes.append(("note", EVENING_CUTOFF_NOTICE))
    quality = view.get("data_quality") or {}
    if kind == "daily" and quality.get("status"):
        label = quality.get("status_label") or _QUALITY_LABELS.get(quality["status"], "资格未确认")
        if quality["status"] == "SUFFICIENT":
            footnotes.append(("note", "数据质量：主要记录齐全。"))
        else:
            notices.append(f"数据质量：{label}")
    suggestions = [("paragraph", str(item)) for item in view.get("suggestions") or []]
    from .chart_contracts import Chart
    from .charts import select_report_charts
    chart_values = [Chart.model_validate(item) for item in presentation.get("charts") or []]
    compact_charts = {chart.key: chart for chart in select_report_charts(chart_values, kind)}
    inserted_charts = set()
    sections = []
    if notices:
        variant = "brief" if kind in {"morning", "evening"} and not facts_only else "alert" if view.get("summary") or view.get("alerts") else "status"
        heading = [("h2", "今天怎么安排" if kind == "morning" else "今晚重点")] if variant == "brief" else []
        sections.append(_Section([("block_start", variant), *heading],
                                 [(_UNIT_RANKS["finding"], [("paragraph", line)]) for line in notices],
                                 [("block_end", "")]))
    reviews = [section for section in presentation.get("sections") or []
               if section.get("key") in REVIEW_SECTIONS and section.get("display") and not facts_only]
    sections.extend(_review_block(section) for section in reviews if section["key"] != "display_daytime_context")
    records = _record_units(presentation.get("metrics") or [], facts_only=facts_only)
    if records:
        sections.append(_Section([("block_start", "bare"), ("h2", "关键记录"), ("tiles_start", "")], records,
                                 [("tiles_end", ""), ("block_end", "")]))
    sections.extend(_review_block(section) for section in reviews if section["key"] == "display_daytime_context")
    if kind == "morning" and suggestions:
        sections.append(_block("今天的重点", [], suggestions, variant="plan"))
    findings = [] if facts_only else list(dict.fromkeys(str(item) for item in presentation.get("findings") or []))
    if findings:
        sections.append(_block(_FINDING_HEADINGS[kind], [(_UNIT_RANKS["finding"], [("paragraph", item)]) for item in findings]))
    workouts = presentation.get("training") or []
    if kind in {"daily", "evening"} and len(workouts) > 1:
        sections.append(_block("今日训练总览", _training_overview_units(workouts, presentation.get("training_summary"), zone, facts_only=facts_only)))
    else:
        for workout in workouts:
            sections.append(_block(str(workout.get("title") or "训练记录"), _workout_units(workout, zone, facts_only=facts_only)))
    shown = set(findings)
    for section in presentation.get("sections") or []:
        if section.get("key") in REVIEW_SECTIONS or not _shown_section(section, kind):
            continue
        lines = {key: [] for key in ("facts", "interpretation", "limitations")}
        for key, values in lines.items():
            for item in section.get(key) or []:
                text = _section_line(str(section.get("key")), str(item))
                # Engines repeat a period's main change inside several sections.
                if text is not None and text not in shown:
                    shown.add(text)
                    values.append(text)
        if kind == "morning" and section.get("key") == "display_sleep_reader":
            units = [(_UNIT_RANKS["fact"], [("sleep_stats", lines["facts"])])]
        else:
            units = [(_UNIT_RANKS["fact"], [item]) for item in _fact_items(lines["facts"])]
        chart_key = "sleep" if kind == "morning" and section.get("key") == "display_sleep_reader" else "stress" if kind == "evening" and section.get("key") == "display_signals" else None
        if chart_key in compact_charts:
            units.insert(0, (_UNIT_RANKS["fact"], [("microchart", _microchart_payload(compact_charts[chart_key], view.get("as_of")))]))
            inserted_charts.add(chart_key)
        units += [(_UNIT_RANKS["finding"], [("paragraph", text)]) for text in lines["interpretation"]]
        units += [(_UNIT_RANKS["limitation"], [("note", text)]) for text in lines["limitations"]]
        if units:
            sections.append(_block(str(section.get("title") or "记录"), units))
    if kind != "morning" and suggestions:
        sections.append(_block(_NEXT_HEADINGS[kind], [], suggestions, variant="plan"))
    for key, chart in compact_charts.items():
        if key not in inserted_charts:
            sections.append(_block("昨夜睡眠" if key == "sleep" else "压力记录", [
                (_UNIT_RANKS["fact"], [("microchart", _microchart_payload(chart, view.get("as_of")))])]))
    if footnotes:
        sections.append(_Section(footnotes, [], []))
    return [], sections


def _assemble(preamble: list[Item], sections: list[_Section], selected: list[set[int]], closing: list[Item]) -> list[Item]:
    items = list(preamble)
    for section, chosen in zip(sections, selected):
        items.extend(section.head)
        for index, (_, unit) in enumerate(section.units):
            if index in chosen:
                items.extend(unit)
        if len(chosen) < len(section.units):
            items.append(("note", _SECTION_OMISSION.format(count=len(section.units) - len(chosen))))
        items.extend(section.tail)
    return items + closing


def _all_items(preamble: list[Item], sections: list[_Section]) -> list[Item]:
    return _assemble(preamble, sections, [set(range(len(section.units))) for section in sections], [])


def provider_text_length(text: str) -> int:
    """Count UTF-16 code units, the unit push providers use for content limits."""
    return len(text.encode("utf-16-le")) // 2


_MARKDOWN_ESCAPE = re.compile(r"\\([`*_{}\[\]#|!])")
_MARKDOWN_LINK = re.compile(r"\[([^\[\]\\`*_<>]+)\]\((https?://[^\s()<>]+)\)")


def markdown_html_length(content: str) -> int:
    """Length of the HTML a provider stores after converting this renderer's Markdown.

    Report blocks are headings or bold/plain paragraphs. The delivery adapter
    may append one standalone link with a plain label and an HTTP(S) URL.
    """
    total = 0
    for block in content.strip().split("\n\n"):
        line, tags = block.strip(), len("<p></p>")
        link = _MARKDOWN_LINK.fullmatch(line)
        if link is not None:
            label = html.escape(html.unescape(link[1]), quote=False)
            destination = html.escape(html.unescape(link[2]), quote=True)
            total += provider_text_length(f'<a href="{destination}">{label}</a>') + tags + 1
            continue
        for prefix in ("### ", "## ", "# "):
            if line.startswith(prefix):
                line, tags = line[len(prefix):], len("<h2></h2>")
                break
        else:
            if len(line) >= 4 and line.startswith("**") and line.endswith("**"):
                line, tags = line[2:-2], len("<p><strong></strong></p>")
        text = html.unescape(_MARKDOWN_ESCAPE.sub(r"\1", line))
        total += provider_text_length(html.escape(text, quote=True)) + tags + 1
    return total


class _VisibleTextParser(HTMLParser):
    """Collect browser-visible text while ignoring tags and attributes."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def visible_text(content: str, template: ReportTarget) -> str:
    """Return the normalized text a reader sees for one report template."""
    if template == "markdown":
        from markdown import markdown as markdown_to_html

        content = markdown_to_html(content, output_format="html5")
    elif template != "html":
        raise ValueError("report template must be markdown or html")
    parser = _VisibleTextParser()
    parser.feed(content)
    parser.close()
    return re.sub(r"\s+", " ", "".join(parser.parts)).strip()


def visible_text_length(content: str, template: ReportTarget) -> int:
    """Count UTF-16 code units in rendered text, excluding markup and styles."""
    return provider_text_length(visible_text(content, template))


def _water_fill(room: int, needs: list[int]) -> list[int]:
    """Share room so small sections keep everything and large ones split the rest."""
    caps = [0] * len(needs)
    pending = [index for index, need in enumerate(needs) if need > 0]
    while pending and room > 0:
        share = room // len(pending)
        satisfied = [index for index in pending if needs[index] - caps[index] <= share]
        if not satisfied:
            for index in pending:
                caps[index] += share
            break
        for index in satisfied:
            room -= needs[index] - caps[index]
            caps[index] = needs[index]
        pending = [index for index in pending if index not in satisfied]
    return caps


def _budgeted_items(
    preamble: list[Item], sections: list[_Section], cost: Callable[[list[Item]], int], room: int,
) -> list[Item]:
    """Fit content into room without separating any record or exercise from its notes."""
    closing = [("note", _FULL_REPORT_NOTE)]
    framing = cost(preamble) + cost(closing) + sum(
        cost(section.head) + cost(section.tail)
        + cost([("note", _SECTION_OMISSION.format(count=len(section.units)))])
        for section in sections
    )
    unit_costs = [[cost(unit) for _, unit in section.units] for section in sections]
    orders = [sorted(range(len(section.units)), key=lambda index, units=section.units: (units[index][0], index))
              for section in sections]
    selected = [set() for _ in sections]
    spare = room - framing
    if spare > 0:
        caps = _water_fill(spare, [sum(costs) for costs in unit_costs])
        for costs, order, cap, chosen in zip(unit_costs, orders, caps, selected):
            used = 0
            for index in order:
                if used + costs[index] <= cap:
                    chosen.add(index)
                    used += costs[index]
            spare -= used
        for costs, order, chosen in zip(unit_costs, orders, selected):
            for index in order:
                if index not in chosen and costs[index] <= spare:
                    chosen.add(index)
                    spare -= costs[index]
    items = _assemble(preamble, sections, selected, closing)
    # Framing alone can only exceed the room for a pathological report; keep
    # the highest-priority sections and the closing pointer to the full report.
    while cost(items) > room and sections:
        sections, selected = sections[:-1], selected[:-1]
        items = _assemble(preamble, sections, selected, closing)
    while cost(items) > room and preamble:
        preamble = preamble[:-1]
        items = _assemble(preamble, sections, selected, closing)
    return items


_MARKERS = {"block_start", "block_end", "tiles_start", "tiles_end"}


def _markdown_line(kind: str, payload: Any) -> str | None:
    if kind in _MARKERS:
        return None
    if kind == "record":
        return "\n\n".join([f"**{_markdown(payload['heading'])}**", *(_markdown(note) for note in payload["notes"])])
    if kind == "comparison_row":
        label, value, reference = map(_markdown, payload)
        return f"{label}　{value}　{reference}"
    if kind == "zones":
        return "\n\n".join(_markdown(text) for _, _, text in payload)
    if kind == "sleep_stats":
        return "\n\n".join(_markdown(text) for text in payload)
    if kind == "microchart":
        return None  # The adjoining saved facts remain readable in Markdown.
    if kind == "chart":
        summary = payload.get("summary") or payload.get("notes") or []
        return "\n\n".join([f"**{_markdown(payload['title'])}**", *[_markdown(line) for line in summary[:2]],
                             "曲线保留缺测空白；完整图表可通过报告图表 API 查看。"])
    shown = _markdown(payload)
    if kind in {"h2", "h3"}:
        return f"{'##' if kind == 'h2' else '###'} {shown}"
    if kind == "strong":
        return f"**{shown}**"
    return shown


def _markdown_report(
    payload: dict[str, Any], label: str, headline: str, items: list[Item], status: tuple[str, str] | None = None,
) -> str:
    lines = [f"# {_markdown(label)} · {_markdown(headline)}", "", _markdown(_subtitle(payload))]
    for kind, text in items:
        line = _markdown_line(kind, text)
        if line is not None:
            lines.extend(["", line])
    return "\n".join(lines) + "\n"


def _html_text(value: Any) -> str:
    parts = re.split(r"([A-Za-z0-9_]{24,})", _plain(value))
    output = []
    for part in parts:
        if re.fullmatch(r"[A-Za-z0-9_]{24,}", part):
            output.append("<wbr>".join(html.escape(part[index:index + 16], quote=True) for index in range(0, len(part), 16)))
        else:
            output.append(html.escape(part, quote=True).replace("\\", "&#92;"))
    return "".join(output)


# The HTML page is read inside a phone push viewer that accepts no stylesheet, so
# every color is explicit: cards on a quiet plane, and every tone is paired with text.
_INK, _INK_SOFT, _SUB, _MUTED = "#14202b", "#2b3a45", "#55636f", "#7a8892"
_PLANE, _CARD, _RULE, _HAIR = "#eef3f3", "#ffffff", "#dde6e9", "#edf2f4"
_HERO, _HERO_SOFT, _HERO_FAINT = "#0f3d3a", "#c5e3dd", "#9fd3c9"
_TONES = {  # text color, background
    "good": ("#127a3e", "#e6f4ec"), "watch": ("#a8431f", "#fbede6"),
    "neutral": ("#4a5964", "#eef2f4"), "steady": ("#4a5964", "#eef2f4"),
}
_ACTION_TONES = {"TRAIN_HARD": "good", "TRAIN_NORMAL": "good", "TRAIN_LIGHT": "caution",
                 "RECOVERY": "caution", "REST": "rest", "INSUFFICIENT_DATA": "neutral"}
_CHIPS = {"good": ("#0b5a33", "#d8f0e4"), "caution": ("#7a4a00", "#fbe7c6"),
          "rest": ("#8a2f12", "#f8d6ca"), "neutral": ("#3b4852", "#e4e9ec")}
# Ordinal one-hue ramp, relaxed to high stress, light to dark; the lightest step clears 2:1 on white.
_ZONE_COLORS = {"放松": "#86b6ef", "正常": "#5598e7", "中等压力": "#256abf", "高压力": "#104281"}
_CARD_STYLES = {
    "": f"margin:12px 0 0;padding:14px 16px;background:{_CARD};border:1px solid {_RULE};border-radius:12px",
    "plan": "margin:12px 0 0;padding:14px 16px;background:#e2f1ee;border-radius:12px",
    "brief": "margin:12px 0 0;padding:13px 16px;background:#fff;border:1px solid #dde6e9;border-left:3px solid #77969c;border-radius:10px",
    "alert": "margin:12px 0 0;padding:10px 16px;background:#fff6e5;border:1px solid #f1dfb6;border-radius:12px",
    "status": f"margin:12px 0 0;padding:10px 16px;background:{_CARD};border:1px solid {_RULE};border-radius:12px",
    "bare": "margin:16px 0 0",
}
_ROW = re.compile(r"^(?P<label>[^，,：；:;。]{1,24}?)\s+(?P<value>(?:\d+\s*小时\s*\d+(?:\.\d+)?\s*分钟)|(?:[-+]?\d[\d,.:/]*\s?[%A-Za-z/一-鿿]{0,6}))。?$")


def _html_record(record: dict[str, Any]) -> str:
    escape = _html_text
    parts = [f'<p style="margin:0;font-size:12.5px;color:{_SUB}">{escape(record["label"])}</p>']
    if record.get("value") is not None:
        parts.append(f'<p style="margin:2px 0 0;font-size:20px;font-weight:600;line-height:1.35;color:{_INK};'
                     f'word-break:keep-all">{escape(record["value"])}</p>')
    comparison = []
    if record.get("delta"):
        color, background = _TONES[record["delta"]["tone"]]
        comparison.append(f'<span style="display:inline-block;padding:0 7px;border-radius:999px;background:{background};'
                          f'color:{color};font-weight:600">{escape(record["delta"]["text"])}</span>')
    if record.get("reference"):
        comparison.append(f'<span style="color:{_MUTED}">{escape(record["reference"])}</span>')
    if comparison:
        parts.append(f'<p style="margin:6px 0 0;font-size:12px;line-height:1.6">{" ".join(comparison)}</p>')
    parts.extend(f'<p style="margin:4px 0 0;font-size:12px;line-height:1.5;color:{_MUTED}">{escape(note)}</p>'
                 for note in record["extras"])
    return (f'<div style="flex:1 1 140px;box-sizing:border-box;padding:12px;background:{_CARD};'
            f'border:1px solid {_RULE};border-radius:12px">' + "".join(parts) + "</div>")


def _html_row(text: str) -> str:
    match = _ROW.match(_plain(text))
    if match is None:
        return (f'<p style="margin:0;padding:7px 0;border-bottom:1px solid {_HAIR};font-size:14px;line-height:1.6;'
                f'color:{_INK_SOFT}">{_html_text(text)}</p>')
    return (f'<p style="display:flex;justify-content:space-between;align-items:baseline;gap:12px;margin:0;padding:7px 0;'
            f'border-bottom:1px solid {_HAIR};font-size:14px;line-height:1.5">'
            f'<span style="color:{_SUB}">{_html_text(match["label"])}</span> '
            f'<span style="color:{_INK};font-weight:600;text-align:right;white-space:nowrap">'
            f'{_html_text(match["value"])}</span></p>')


def _html_sleep_stats(lines: list[str]) -> str:
    stages, rest = [], []
    for text in lines:
        match = _ROW.match(_plain(text))
        if match and match['label'] in {'深睡', '浅睡', 'REM', '清醒'}:
            stages.append(f'<div style="flex:1 1 110px;padding:8px 10px;box-sizing:border-box;background:#f4f6f8;border-radius:8px">'
                          f'<p style="margin:0;font-size:11px;color:{_SUB}">{_html_text(match["label"])}</p>'
                          f'<p style="margin:3px 0 0;font-size:14px;font-weight:600;color:{_INK};white-space:nowrap">{_html_text(match["value"])}</p></div>')
        else:
            rest.append(_html_row(text))
    return '<div style="display:flex;flex-wrap:wrap;gap:6px;margin:8px 0">' + ''.join(stages) + '</div>' + ''.join(rest)


def _html_zones(zones: list[tuple[str, float, str]]) -> str:
    total = sum(share for _, share, _ in zones) or 1.0
    present = [(name, share) for name, share, _ in zones if share > 0]
    segments = []
    for index, (name, share) in enumerate(present):
        first, last = index == 0, index == len(present) - 1
        radius = "4px" if first and last else "4px 0 0 4px" if first else "0 4px 4px 0" if last else "0"
        gap = "0" if last else f"2px solid {_CARD}"
        segments.append(f'<span style="display:inline-block;box-sizing:border-box;height:10px;width:{share / total * 100:.2f}%;'
                        f'background:{_ZONE_COLORS[name]};border-right:{gap};border-radius:{radius}"></span>')
    legend = " ".join(
        f'<span style="display:inline-block;margin:0 12px 2px 0;white-space:nowrap">'
        f'<span style="display:inline-block;width:8px;height:8px;margin-right:4px;border-radius:2px;'
        f'background:{_ZONE_COLORS[name]}"></span>{_html_text(name)} {share:g}%</span>'
        for name, share, _ in zones
    )
    return (f'<div style="margin:8px 0 6px"><p style="margin:0 0 6px;font-size:13px;color:{_SUB}">压力分区占比</p>'
            f'<div style="font-size:0;line-height:0;white-space:nowrap">{"".join(segments)}</div>'
            f'<p style="margin:8px 0 0;font-size:12.5px;line-height:1.6;color:{_SUB}">{legend}</p></div>')


def _html_line(kind: str, payload: Any) -> str:
    escape = _html_text
    if kind == "block_start":
        return f'<div style="{_CARD_STYLES.get(payload, _CARD_STYLES[""])}">'
    if kind in {"block_end", "tiles_end"}:
        return "</div>"
    if kind == "tiles_start":
        return '<div style="display:flex;flex-wrap:wrap;gap:8px">'
    if kind == "record":
        return _html_record(payload)
    if kind == "row":
        return _html_row(payload)
    if kind == "comparison_row":
        label, value, reference = map(escape, payload)
        return (
            f'<p style="display:flex;align-items:baseline;flex-wrap:wrap;gap:2px 6px;margin:0;padding:8px 0;'
            f'border-top:1px solid {_HAIR};font-size:13px;color:{_SUB};font-variant-numeric:tabular-nums">'
            f'<span style="flex:1 0 81px">{label}</span> '
            f'<strong style="flex:1 0 80px;font-size:15px;color:{_INK}">{value}</strong> '
            f'<span style="flex:1 0 112px;text-align:right">{reference}</span></p>'
        )
    if kind == "sleep_stats":
        return _html_sleep_stats(payload)
    if kind == "microchart":
        from .report_microcharts import render_report_microchart
        try:
            return render_report_microchart(payload)
        except ValueError:
            return f'<p style="margin:8px 0;font-size:12px;color:{_MUTED}">图暂未展开：来源或分期存在歧义，以下文字记录仍保留。</p>'
    if kind == "zones":
        return _html_zones(payload)
    if kind == "chart":
        from .chart_rendering import render_chart_html
        return render_chart_html(payload)
    if kind == "h2":
        return f'<h2 style="margin:0 0 8px;font-size:16px;line-height:1.4;color:{_INK}">{escape(payload)}</h2>'
    if kind == "h3":
        return f'<h3 style="margin:14px 0 4px;font-size:15px;line-height:1.5;color:{_INK}">{escape(payload)}</h3>'
    if kind == "strong":
        return f'<p style="margin:12px 0 2px;font-size:15px;font-weight:600;line-height:1.5;color:{_INK}">{escape(payload)}</p>'
    if kind == "note":
        return f'<p style="margin:2px 0 6px;font-size:12.5px;line-height:1.6;color:{_MUTED}">{escape(payload)}</p>'
    return f'<p style="margin:6px 0;font-size:14.5px;line-height:1.7;color:{_INK_SOFT}">{escape(payload)}</p>'


def _html_report(
    payload: dict[str, Any], label: str, headline: str, items: list[Item], status: tuple[str, str] | None = None,
) -> str:
    escape = _html_text
    hero = [
        f'<p style="margin:0;font-size:12px;letter-spacing:1px;color:{_HERO_FAINT}">VITALIS · {escape(label)}</p>',
        f'<h1 style="margin:6px 0;font-size:21px;line-height:1.35;color:#ffffff">{escape(headline)}</h1>',
        f'<p style="margin:0;font-size:12.5px;line-height:1.6;color:{_HERO_SOFT}">{escape(_subtitle(payload))}</p>',
    ]
    if status:
        color, background = _CHIPS[_ACTION_TONES.get(status[0], "neutral")]
        hero.append(f'<p style="margin:10px 0 0"><span style="display:inline-block;padding:2px 10px;border-radius:999px;'
                    f'background:{background};color:{color};font-size:13px;font-weight:600">{escape(status[1])}</span></p>')
    output = [
        (
            f'<div style="max-width:680px;margin:0 auto;padding:12px 12px 18px;box-sizing:border-box;background:{_PLANE};'
            f"color:{_INK};font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Hiragino Sans GB','Microsoft YaHei',"
            'sans-serif;font-size:15px;line-height:1.6;overflow-wrap:anywhere;word-break:break-word">'
        ),
        f'<div style="padding:16px 18px;border-radius:14px;background:{_HERO};color:#ffffff">' + "".join(hero) + "</div>",
    ]
    output.extend(_html_line(kind, item) for kind, item in items)
    output.append(f'<p style="margin:16px 0 0;font-size:12px;color:{_MUTED};text-align:center">由 Vitalis 根据已保存数据生成，无需回复</p>')
    output.append("</div>")
    return "\n".join(output)


def _fit_report(
    payload: dict[str, Any], label: str, headline: str, target: ReportTarget,
    content: tuple[list[Item], list[_Section]], limit: int, measure: Callable[[str], int],
    status: tuple[str, str] | None = None,
) -> str:
    """Render within a channel limit; output is block-joined, so item costs add up exactly."""
    if target == "markdown":
        def cost(items: list[Item]) -> int:
            return sum(measure("\n\n" + line) for kind, text in items
                       if (line := _markdown_line(kind, text)) is not None)
        render = _markdown_report
    else:
        def cost(items: list[Item]) -> int:
            return sum(measure("\n" + _html_line(kind, text)) for kind, text in items)
        render = _html_report
    room = limit - measure(render(payload, label, headline, [], status))
    # Markdown parsing and browser whitespace collapsing can differ slightly
    # from the additive unit estimate. Re-fit against the complete rendered
    # body until the measured result, not the estimate, satisfies the limit.
    body = render(payload, label, headline, _budgeted_items(*content, cost, room), status)
    for _ in range(64):
        actual = measure(body)
        if actual <= limit:
            return body
        room = max(0, room - (actual - limit) - 1)
        body = render(payload, label, headline, _budgeted_items(*content, cost, room), status)
    return body


class _HTMLContract(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag not in {"div", "p", "h1", "h2", "h3", "strong", "span", "br", "wbr", "ul", "li", "blockquote", "a"}:
            raise ValueError("HTML report contains an unsupported element")
        allowed_attrs = {"style", "lang", "href"} if tag == "a" else {"style", "lang"}
        if any(name not in allowed_attrs for name, _ in attrs):
            raise ValueError("HTML report contains an unsupported attribute")
        if tag == "a":
            hrefs = [value for name, value in attrs if name == "href"]
            if len(hrefs) != 1 or not hrefs[0] or re.search(r"[\x00-\x20\x7f]", hrefs[0]):
                raise ValueError("HTML report contains an unsafe link")
            try:
                url = urlsplit(hrefs[0])
                valid = (
                    url.scheme in {"http", "https"} and bool(url.hostname)
                    and url.username is None and url.password is None
                )
                url.port
            except ValueError as exc:
                raise ValueError("HTML report contains an unsafe link") from exc
            if not valid:
                raise ValueError("HTML report contains an unsafe link")
        for name, value in attrs:
            if name == "style" and value and re.search(r"url\s*\(|expression\s*\(|@import", value, re.IGNORECASE):
                raise ValueError("HTML report contains an unsafe style")
        self.tags.append(tag)


def validate_report_content(content: str, template: str) -> None:
    if template not in _MEDIA_TYPES:
        raise ValueError("report template must be markdown or html")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("report content is empty")
    text = content.strip()
    if re.match(r"^(?:```|~~~)", text) and re.search(r"(?:```|~~~)\s*$", text):
        raise ValueError("report content must not be wrapped in a code fence")
    if "\\n" in content or "\\r" in content:
        raise ValueError("report content contains literal escaped newlines")
    try:
        serialized = json.loads(text)
    except ValueError:
        serialized = None
    if isinstance(serialized, str):
        raise ValueError("report content is a second JSON serialization")  # noqa: TRY004 - stable validation contract
    if template == "html":
        if not text.startswith("<") or re.match(r"&lt;", text):
            raise ValueError("HTML template requires unescaped HTML content")
        parser = _HTMLContract()
        parser.feed(content)
        parser.close()
        if not parser.tags:
            raise ValueError("HTML template requires HTML elements")
    elif re.search(r"<(?:/?(?:div|p|h[1-6]|script|style|img|a))\b", content, re.IGNORECASE):
        raise ValueError("Markdown template cannot contain raw report HTML")


def render_report(
    report: Any, target: ReportTarget = "markdown", *,
    max_length: int | None = None, measure: Callable[[str], int] = provider_text_length,
) -> RenderedReport:
    """Render one saved report for reading; ``max_length`` fits a channel limit counted by ``measure``.

    The page shows the content the report engine curated (key records, plan,
    changes, training, and the report's own period sections). The public view
    supplies only the header: dates, cutoff, source mode, state, and the
    facts-only/retrospective qualification of what may be shown.
    """
    if target not in _MEDIA_TYPES:
        raise ValueError("report target must be markdown or html")
    if isinstance(report, PublicReportView) or "blocks" in payload_of(report):
        raise ValueError("render a saved report briefing or profile, not its public view")
    view = to_public_report_view(report)
    # Revalidate mutable nested fields before producing transport bytes.
    payload = PublicReportView.model_validate(view.model_dump(mode="json")).model_dump(mode="json")
    presentation = report_presentation(report, view.kind)
    content = _report_sections(payload, presentation)
    status = None
    if view.kind == "morning" and not view.facts_only and presentation.get("decision_action") and presentation.get("action_label"):
        status = (str(presentation["decision_action"]), str(presentation["action_label"]))
    label = _LABELS[view.kind]
    headline = _plain(view.title)
    render = _markdown_report if target == "markdown" else _html_report
    body = render(payload, label, headline, _all_items(*content), status)

    # Readability and transport are different contracts.  First fit the text a
    # person sees, then apply an optional provider-specific byte/character cap;
    # a large transport override must never bypass the normal report budget.
    visible_limit = REPORT_VISIBLE_LIMITS.get(view.kind)
    if visible_limit is not None and visible_text_length(body, target) > visible_limit:
        body = _fit_report(
            payload, label, headline, target, content, visible_limit,
            lambda value: visible_text_length(value, target), status,
        )
    if max_length is not None and measure(body) > max_length:
        body = _fit_report(payload, label, headline, target, content, max_length, measure, status)
        # The transport pass works from the complete unit list; reassert the
        # reader-facing contract after it so it cannot reintroduce omitted units.
        if visible_limit is not None and visible_text_length(body, target) > visible_limit:
            body = _fit_report(
                payload, label, headline, target, content, visible_limit,
                lambda value: visible_text_length(value, target), status,
            )
    return RenderedReport(
        title=f"Vitalis {label} · {headline}", content=body,
        media_type=_MEDIA_TYPES[target],
    )
