"""Scoped browser access to a single Zepp connection, independent of API tokens."""
from __future__ import annotations

import base64
import hashlib
import re
from datetime import datetime, timedelta
from typing import Any

from .connection_progress import iso_utc, utc
from .ports import SourceAccountRepository

DEVICE_LIFETIME = timedelta(days=30)
INVITE_PREFIX = "invite:"
DEVICE_PREFIX = "device:"


def session_key(prefix: str, value: str) -> str | None:
    """Only store a typed digest. Public, single-use pairing IDs have no colon."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", value):
        return None
    digest = hashlib.sha256(value.encode("ascii")).digest()
    return prefix + base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def connection_state(repo: SourceAccountRepository, user_id: str, now: datetime) -> tuple[str, Any]:
    """No vendor requests, decrypted credentials, report reads or writes on page load."""
    account = repo.source_account_status(user_id, "zepp")
    if not account:
        return "not_connected", None
    if account["status"] != "active":
        return "revoked", None
    present, expiry = repo.credential_validity(account["id"])
    if not present:
        return "needs_reauth", None
    attempts = repo.sync_attempts(user_id, "zepp", limit=1)
    latest = attempts[0] if attempts else None
    if latest and (latest.source_account_id != account["id"]
                   or latest.source_account_epoch != account["fence_epoch"]):
        latest = None
    if (expiry and utc(expiry) <= utc(now) + timedelta(seconds=60)) or (
        latest and latest.status == "needs_reauth"
    ):
        return "needs_reauth", latest
    return "connected", latest


def sync_summary(repo: SourceAccountRepository, user_id: str, attempt: Any) -> dict | None:
    if attempt is None:
        return None
    counts = repo.sync_chunk_counts(attempt.id, user_id=user_id)
    return {
        "status": attempt.status, "total": sum(counts.values()) or None,
        "completed": counts.get("succeeded", 0) + counts.get("unavailable", 0),
        "next_retry_at": iso_utc(attempt.next_retry_at),
    }
