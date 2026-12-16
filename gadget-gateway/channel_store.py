"""SQLite helpers for channel-neutral persistence."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path


def _private_file(path: Path) -> None:
    """Create an empty file privately before SQLite opens it, then enforce 0600."""
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    try:
        os.chmod(path, 0o600)
    except OSError:
        # Windows does not expose POSIX mode bits; SQLite still owns the file.
        pass


def backup_database(source: str | Path, destination: str | Path) -> None:
    """Create a consistent online SQLite backup using the sqlite3 backup API.

    Copying only a live ``-wal`` file is unsafe and can omit committed pages.
    The backup API reads a stable snapshot through SQLite, including committed
    WAL content.  The destination is private (0600 on POSIX) because ledgers may
    contain sensitive inbound payloads.
    """
    source_path = Path(source).expanduser().resolve()
    destination_path = Path(destination).expanduser().resolve()
    if source_path == destination_path:
        raise ValueError("backup source and destination must differ")
    if not source_path.is_file():
        raise FileNotFoundError(source_path)
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    _private_file(destination_path)

    source_db: sqlite3.Connection | None = None
    destination_db: sqlite3.Connection | None = None
    try:
        source_db = sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True)
        destination_db = sqlite3.connect(destination_path)
        source_db.backup(destination_db)
        destination_db.commit()
    finally:
        if destination_db is not None:
            destination_db.close()
        if source_db is not None:
            source_db.close()
        try:
            os.chmod(destination_path, 0o600)
        except OSError:
            pass
