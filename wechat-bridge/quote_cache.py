"""Private, bounded local quote cache for resolving WeChat iLink ref_msg items."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Mapping

from .security import _fsync_directory, ensure_private_directory

DEFAULT_QUOTE_TTL_SECONDS = 30 * 86400
DEFAULT_QUOTE_MAX_ENTRIES = 10_000
MAX_CACHED_TEXT_CHARS = 4000


class QuoteCache:
    """Persist per-account message_id/svr_id -> excerpt mappings with 0600 permissions."""

    def __init__(
        self,
        state_dir: str | Path,
        *,
        ttl_sec: int = DEFAULT_QUOTE_TTL_SECONDS,
        max_entries: int = DEFAULT_QUOTE_MAX_ENTRIES,
    ) -> None:
        self.base_dir = Path(state_dir) / "quotes"
        self.ttl_sec = max(60, int(ttl_sec))
        self.max_entries = max(1, int(max_entries))

    def _path(self, account: str, user_id: str | None = None) -> Path:
        if (
            not account
            or account != account.strip()
            or account.startswith(".")
            or ".." in account
            or any(ch in account for ch in ("/", "\\", "\x00", ":"))
        ):
            raise ValueError("invalid account name for quote cache")
        if user_id:
            uid_hash = hashlib.sha256(str(user_id).strip().encode("utf-8")).hexdigest()[:24]
            return self.base_dir / account / f"{uid_hash}.json"
        return self.base_dir / f"{account}.json"

    def _load(self, account: str, user_id: str | None = None) -> dict[str, Any]:
        path = self._path(account, user_id)
        if not path.exists() or path.is_symlink():
            return {"by_id": {}, "svr_to_id": {}}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return {"by_id": {}, "svr_to_id": {}}
        if not isinstance(data, dict):
            return {"by_id": {}, "svr_to_id": {}}
        by_id = data.get("by_id")
        svr_to_id = data.get("svr_to_id")
        return {
            "by_id": dict(by_id) if isinstance(by_id, dict) else {},
            "svr_to_id": dict(svr_to_id) if isinstance(svr_to_id, dict) else {},
        }

    def _save(self, account: str, cache: dict[str, Any], user_id: str | None = None) -> None:
        target = self._path(account, user_id)
        directory = ensure_private_directory(target.parent)
        if target.is_symlink():
            return
        fd, tmp = tempfile.mkstemp(prefix=".quotes-", dir=directory)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                fd = -1
                json.dump(cache, handle, ensure_ascii=False, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
            _fsync_directory(directory)
        finally:
            if fd >= 0:
                os.close(fd)
            with suppress(FileNotFoundError):
                os.unlink(tmp)

    def _trim(self, cache: dict[str, Any], now: float) -> None:
        cutoff = now - self.ttl_sec
        by_id: dict[str, dict[str, Any]] = cache["by_id"]
        for mid in list(by_id):
            ent = by_id.get(mid)
            if not isinstance(ent, dict) or float(ent.get("at", 0)) < cutoff:
                by_id.pop(mid, None)
        if len(by_id) > self.max_entries:
            ordered = sorted(
                by_id.items(),
                key=lambda kv: float(kv[1].get("at", 0)),
                reverse=True,
            )[: self.max_entries]
            cache["by_id"] = dict(ordered)
            by_id = cache["by_id"]
        svr_to_id: dict[str, str] = cache["svr_to_id"]
        for svr_id in list(svr_to_id):
            if svr_to_id[svr_id] not in by_id:
                svr_to_id.pop(svr_id, None)

    def record(
        self,
        account: str,
        message_id: str | None,
        *,
        user_id: str | None = None,
        text: str = "",
        kind: str = "text",
        sender: str = "user",
        svr_id: str | None = None,
        media_path: str | None = None,
        now: float | None = None,
    ) -> None:
        mid = str(message_id or "").strip()
        if not mid:
            return
        excerpt = str(text or "").strip()[:MAX_CACHED_TEXT_CHARS]
        if not excerpt and not media_path:
            return
        ts = float(now if now is not None else time.time())
        cache = self._load(account, user_id)
        entry: dict[str, Any] = {
            "text": excerpt,
            "kind": str(kind or "text"),
            "from": str(sender or "user"),
            "at": int(ts),
        }
        if media_path:
            entry["media_path"] = str(media_path)
        cache["by_id"][mid] = entry
        if svr_id:
            cache["svr_to_id"][str(svr_id).strip()] = mid
        self._trim(cache, ts)
        self._save(account, cache, user_id)

    def learn_svr_mapping(
        self,
        account: str,
        svr_id: str | None,
        message_id: str | None,
        *,
        user_id: str | None = None,
    ) -> None:
        sid = str(svr_id or "").strip()
        mid = str(message_id or "").strip()
        if not sid or not mid:
            return
        cache = self._load(account, user_id)
        if mid in cache["by_id"] and cache["svr_to_id"].get(sid) != mid:
            cache["svr_to_id"][sid] = mid
            self._save(account, cache, user_id)

    def resolve(
        self,
        account: str,
        ref_msg: Mapping[str, Any] | None,
        *,
        user_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        if not isinstance(ref_msg, Mapping) or not ref_msg:
            return None
        cache = self._load(account, user_id)
        ts = float(now if now is not None else time.time())
        cutoff = ts - self.ttl_sec
        by_id = cache["by_id"]
        svr_to_id = cache["svr_to_id"]

        msg_id = str(ref_msg.get("msg_id") or "").strip()
        svr_id = str(ref_msg.get("svr_id") or "").strip()
        title = str(ref_msg.get("title") or "").strip()

        if msg_id and svr_id and msg_id in by_id and svr_to_id.get(svr_id) != msg_id:
            svr_to_id[svr_id] = msg_id
            self._save(account, cache, user_id)

        entry = by_id.get(msg_id) if msg_id else None
        if entry is None and svr_id:
            mapped_id = svr_to_id.get(svr_id)
            if mapped_id:
                entry = by_id.get(mapped_id)

        if isinstance(entry, dict) and float(entry.get("at", 0)) >= cutoff:
            result: dict[str, Any] = {
                "text": str(entry.get("text") or ""),
                "kind": str(entry.get("kind") or "text"),
                "from": str(entry.get("from") or "user"),
            }
            if entry.get("media_path"):
                result["media_path"] = str(entry["media_path"])
            if title:
                result["title"] = title
            return result

        if title:
            return {"text": title, "kind": "fragment", "from": "unknown", "title": title}
        return None
