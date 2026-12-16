"""Persistent context-token state, without assuming a server-side TTL."""

from __future__ import annotations

import hashlib
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .security import atomic_write_json, ensure_private_directory, read_private_json
from .models import utc_now_iso


@dataclass(frozen=True, slots=True)
class ContextTokenRecord:
    token: str = field(repr=False)
    refreshed_at: str
    invalid: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "refreshed_at": self.refreshed_at,
            "invalid": self.invalid,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ContextTokenRecord":
        token = value.get("token")
        refreshed_at = value.get("refreshed_at")
        if not isinstance(token, str) or not token.strip():
            raise ValueError("invalid context token")
        if not isinstance(refreshed_at, str) or not refreshed_at:
            raise ValueError("invalid refreshed_at")
        # Validate the timestamp without interpreting it as an expiry time.
        datetime.fromisoformat(refreshed_at.replace("Z", "+00:00"))
        invalid = value.get("invalid", False)
        if not isinstance(invalid, bool):
            raise ValueError("invalid context-token state")
        return cls(token, refreshed_at, invalid)


class ContextTokenStore:
    """Account-partitioned, fsync-backed token store.

    No TTL is claimed: ``refreshed_at`` is observability metadata only.  A token
    becomes invalid exclusively through ``mark_invalid`` or a server error.
    """

    def __init__(self, state_dir: str | os.PathLike[str]) -> None:
        self.root = ensure_private_directory(Path(state_dir) / "context-tokens")
        self._lock = threading.RLock()

    def _path(self, account: str) -> Path:
        if not isinstance(account, str) or not account.strip():
            raise ValueError("account is required")
        digest = hashlib.sha256(account.encode("utf-8")).hexdigest()
        return self.root / f"{digest}.json"

    @staticmethod
    def _validate_user(user: str) -> str:
        if not isinstance(user, str) or not user.strip():
            raise ValueError("user is required")
        return user

    def _read_account(self, account: str) -> dict[str, ContextTokenRecord]:
        value = read_private_json(self._path(account))
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError("context-token file must contain an object")
        records: dict[str, ContextTokenRecord] = {}
        for user, raw in value.items():
            if isinstance(user, str) and isinstance(raw, Mapping):
                try:
                    records[user] = ContextTokenRecord.from_dict(raw)
                except (TypeError, ValueError):
                    # A single corrupt record must not hide healthy records.
                    continue
        return records

    def _write_account(self, account: str, records: Mapping[str, ContextTokenRecord]) -> None:
        atomic_write_json(
            self._path(account),
            {user: record.to_dict() for user, record in sorted(records.items())},
        )

    def get(self, account: str, user: str) -> ContextTokenRecord | None:
        user = self._validate_user(user)
        with self._lock:
            return self._read_account(account).get(user)

    def set(self, account: str, user: str, token: str) -> ContextTokenRecord:
        user = self._validate_user(user)
        if not isinstance(token, str) or not token.strip():
            raise ValueError("token is required")
        with self._lock:
            records = self._read_account(account)
            record = ContextTokenRecord(token=token, refreshed_at=utc_now_iso())
            records[user] = record
            self._write_account(account, records)
            return record

    def delete(self, account: str, user: str) -> None:
        user = self._validate_user(user)
        with self._lock:
            records = self._read_account(account)
            if user not in records:
                return
            del records[user]
            if records:
                self._write_account(account, records)
            else:
                try:
                    self._path(account).unlink()
                except FileNotFoundError:
                    pass

    def mark_invalid(self, account: str, user: str) -> ContextTokenRecord | None:
        user = self._validate_user(user)
        with self._lock:
            records = self._read_account(account)
            record = records.get(user)
            if record is None:
                return None
            record = ContextTokenRecord(record.token, record.refreshed_at, True)
            records[user] = record
            self._write_account(account, records)
            return record
