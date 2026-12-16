"""Caller-owned getUpdates cursor persistence.

ILinkClient never writes this store.  The gateway must durably persist messages
first, then call :meth:`SyncStore.save` with the cursor returned by getUpdates.
"""

from __future__ import annotations

import os
from pathlib import Path

from .security import _fsync_directory, atomic_write_json, ensure_private_directory, read_private_json


class SyncStore:
    def __init__(self, state_dir: str | os.PathLike[str]) -> None:
        self.state_dir = ensure_private_directory(state_dir)
        self.path = self.state_dir / "sync_cursor.json"

    def load(self) -> str:
        value = read_private_json(self.path)
        if value is None:
            return ""
        if not isinstance(value, dict):
            raise ValueError("sync cursor file must contain an object")
        cursor = value.get("get_updates_buf")
        if cursor is None:
            return ""
        if not isinstance(cursor, str):
            raise ValueError("sync cursor must be a string")
        return cursor

    def save(self, get_updates_buf: str) -> None:
        if not isinstance(get_updates_buf, str):
            raise ValueError("sync cursor must be a string")
        atomic_write_json(self.path, {"get_updates_buf": get_updates_buf})

    def clear(self) -> None:
        try:
            self.path.unlink()
            _fsync_directory(self.state_dir)
        except FileNotFoundError:
            pass
