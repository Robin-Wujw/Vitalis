"""The Xunji transport has one fixed destination and one read-only operation."""
import json
import os
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock

import httpx

from vitalis.adapters.credentials import decrypt_token, encrypt_token
from vitalis.application.xunji import XunjiError
from vitalis.config import settings


def _records(value):
    return isinstance(value, list) and all(isinstance(item, dict) for item in value)


def query_training(key: str, day: date, *, transport=None) -> dict:
    try:
        with httpx.Client(transport=transport, trust_env=False, follow_redirects=False, timeout=12) as client:
            response = client.post(
                "https://trains.xunjiapp.cn/open/v3/train/query",
                headers={"Authorization": f"Bearer {key}", "Accept-Encoding": "gzip"},
                json={"datestr": day.isoformat(), "include_full_data": True},
            )
        if response.status_code in (401, 403):
            raise XunjiError(403)
        if response.status_code == 429:
            retry = response.json()
            value = retry.get("retry_after_ms") if isinstance(retry, dict) else None
            seconds = (value + 999) // 1000 if type(value) is int and value > 0 else 30
            raise XunjiError(429, retry_after=seconds)
        if response.status_code != 200:
            raise XunjiError(502)
        reply = response.json()
    except (httpx.HTTPError, ValueError, RecursionError):
        raise XunjiError(502) from None
    if not isinstance(reply, dict) or reply.get("success") is not True:
        raise XunjiError(502)
    data = reply.get("res")
    if (not isinstance(data, dict) or data.get("datestr") != day.isoformat()
            or data.get("include_full_data") is not True or not _records(data.get("trains"))
            or not isinstance(data.get("truncated"), bool) or len(data["trains"]) > 6):
        raise XunjiError(502)
    for train in data["trains"]:
        if train.get("datestr") != day.isoformat() or not _records(train.get("movements")):
            raise XunjiError(502)
        for movement in train["movements"]:
            if not _records(movement.get("sets")):
                raise XunjiError(502)
    return data


_PROCESS_LOCK = Lock()


class XunjiFiles:
    """One operator-managed private connection. Keep the last two reads in encrypted slots."""
    def __init__(self, path):
        self.path = Path(path)

    @contextmanager
    def lock(self):
        if not self.path.is_absolute() or settings.zepp_mock or not settings.token_encryption_key:
            raise XunjiError(503)
        with _PROCESS_LOCK:
            try:
                with self.path.with_suffix(".lock").open("a+b") as lock:
                    if os.name == "posix":
                        import fcntl
                        fcntl.flock(lock, fcntl.LOCK_EX)
                    yield
            except XunjiError:
                raise
            except (OSError, ValueError, KeyError, RuntimeError):
                raise XunjiError(503) from None

    def _read(self, path):
        return json.loads(decrypt_token(path.read_text(encoding="ascii")))

    def binding(self):
        if not self.path.exists():
            raise XunjiError(404)
        return self._read(self.path)

    def create(self, binding):
        value = encrypt_token(json.dumps(binding)).encode("ascii")
        with os.fdopen(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
            stream.write(value)

    def _slot(self, day):
        return self.path.with_name(f"{self.path.name}.read-{day.toordinal() % 2}")

    def save_cache(self, binding, snapshot):
        target = self._slot(date.fromisoformat(snapshot["day"]))
        data = json.dumps({"account": binding["account"], "snapshot": snapshot})
        with NamedTemporaryFile(dir=target.parent, delete=False) as temp:
            temp.write(encrypt_token(data).encode("ascii"))
        try:
            os.replace(temp.name, target)
        finally:
            Path(temp.name).unlink(missing_ok=True)

    def cache(self, binding, day):
        slot = self._slot(day)
        if slot.exists():
            data = self._read(slot)
            if data["account"] == binding["account"] and data["snapshot"]["day"] == day.isoformat():
                return data["snapshot"]
        return None
