"""Discover changed Zepp strength summaries without refreshing all streams on each tick."""

import hashlib
import json
from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime, timedelta

from vitalis.adapters.persistence import HealthRepository, session_scope
from vitalis.domain import User
from vitalis.time import local_day

from .fetcher import DataFetcher, FetchWindow
from .parser import ZeppParser


def _summary(row):
    return (
        row.get("started_at"), row.get("ended_at"), row.get("vendor_reported_sets"), row.get("elapsed_time_seconds"),
        [s.get("vendor_fields") for s in (row.get("vendor_sets") or [])],
    )


def _detail_is_stale(row):
    # Summary and detail chunks commit separately. A new summary can coexist
    # with yesterday's non-empty groups until the detail endpoint catches up.
    sets = row["strength_details"]["strength_sets"]
    expected = row.get("vendor_reported_sets")
    if not sets or (expected is not None and len(sets) != expected):
        return True
    groups = row.get("vendor_sets") or []
    if len(groups) != len(sets):
        return False
    for index, (group, detail) in enumerate(zip(groups, sets, strict=True)):
        if (detail.get("source") != "lap_62" or group.get("index") != index
                or detail.get("order") != index + 1):
            continue
        fields = group.get("vendor_fields") or {}
        for key, name in (("actionType", "vendor_exercise_code"), ("count", "repetitions")):
            if fields.get(key) and fields[key] != detail.get(name):
                return True
    return False


def _changes(review, user, day, incoming):
    local = review.workouts(user, start=day, end=day, timezone_name=review.zone, source="zepp",
                            family="strength", limit=20, include_strength_details=True)
    if local["coverage"]["truncated"] or local["total"] > len(local["workouts"]):
        return []
    saved = {w["workout_id"]: w for w in local["workouts"]}
    changes = []
    for wid, summary in sorted(incoming.items()):
        item = saved.get(wid)
        if not item or _summary(item) != summary or not item["detail_available"] or _detail_is_stale(item):
            changes.append((wid, summary))
    return changes


def poll_strength(review, connector, now: datetime) -> int:
    """Probe yesterday and today. Only the existing durable queue can publish observations."""
    if connector.mock:
        return 0
    user, account_id = review.poll_owner()
    today = local_day(now, review.zone)
    yesterday = today - timedelta(days=1)
    window = FetchWindow.local_dates(yesterday, today, review.zone)
    with session_scope() as db:
        repo = HealthRepository(db)
        claim = repo.claim_source_account(user, "zepp")
        if claim.status != "active" or claim.account_id != account_id or repo.source_mode(user) != "real":
            return 0
        client = connector._client_for(repo, User(id=user))

    # Do not retain a DB session or credential file lock during the network request.
    with closing(client):
        client.set_timeout(12)
        pages = DataFetcher(client, timezone_name=review.zone).fetch_workout_records(window)
    if pages.partial:
        return 0
    incoming = defaultdict(dict)
    parser = ZeppParser()
    for page in pages:
        for session in parser.parse_sport_history(page.raw.payload, sport_hint="run"):
            if session.training_family != "strength" or not session.workout_id or not session.started_at:
                continue
            day = local_day(session.started_at, review.zone)
            if yesterday <= day <= today:
                incoming[day][session.workout_id] = _summary(session.model_dump(mode="json"))

    queued = 0
    for day, rows in sorted(incoming.items(), reverse=True):
        changes = _changes(review, user, day, rows)
        if not changes:
            continue
        if review.poll_owner() != (user, account_id):
            return queued
        signature = json.dumps([account_id, claim.fence_epoch, changes], sort_keys=True).encode()
        ref = f"strength-poll:{day.isoformat()}:{hashlib.sha256(signature).hexdigest()}"
        with session_scope() as db:
            repo = HealthRepository(db)
            if not repo.source_claim_current(claim):
                return queued
            # A summary can arrive before its sets. Bound repeated empty-detail reads.
            attempts = repo.sync_attempts_for_trigger_prefix(user, "zepp", {"manual": ref})
            if len(attempts) >= 3 or any(
                a.status in {"queued", "running", "retry_wait"}
                or now.astimezone(UTC).replace(tzinfo=None) - a.created_at < timedelta(minutes=10)
                for a in attempts
            ):
                continue
            connector.create_attempt(
                user, days=1, window=FetchWindow.local_dates(day, day, review.zone),
                trigger="manual", trigger_ref=ref, workout_only=True, decode_dense_files=False,
                execution_context={"origin": "strength_poll", "notification_policy": "suppress"},
                repository=repo,
            )
            queued += 1
    return queued
