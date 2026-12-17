from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any


class MainSessionUnsupported(RuntimeError):
    pass


class SessionLimitError(RuntimeError):
    pass


MAX_SESSIONS_PER_CHAT = 100
MAX_COMMAND_RESULTS_PER_CHAT = 256


class WeChatSessionStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._data: dict[str, Any] = {"version": 1, "chats": {}}
        self._load()

    @staticmethod
    def _key(account: str, external_chat_id: str) -> str:
        return f"{account}:{external_chat_id}"

    @staticmethod
    def _session_id(account: str, external_chat_id: str, epoch: int) -> str:
        return str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"wechat-muse-bridge:{account}:{external_chat_id}:{epoch}",
            )
        )

    def _load(self) -> None:
        if self.path.is_symlink():
            raise ValueError("refusing to read session state through a symlink")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.path, flags)
        except FileNotFoundError:
            return
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise ValueError("session state path must be a regular file")
            raw = json.load(handle)
        if not isinstance(raw, dict) or raw.get("version") != 1 or not isinstance(raw.get("chats"), dict):
            raise ValueError("Invalid WeChat session state")
        self._data = raw

    def _chat(self, account: str, external_chat_id: str) -> dict[str, Any]:
        chats = self._data["chats"]
        key = self._key(account, external_chat_id)
        chat = chats.get(key)
        if not isinstance(chat, dict):
            chat = {"mode": "side", "epoch": 0, "created": {}, "labels": {}}
            chats[key] = chat
        chat.setdefault("mode", "side")
        chat.setdefault("epoch", 0)
        chat.setdefault("created", {})
        chat.setdefault("labels", {})
        chat.setdefault("commands", {})
        return chat

    @staticmethod
    def _cache_command(
        chat: dict[str, Any], event_id: str | None, operation: str, result: Any
    ) -> None:
        if not event_id:
            return
        commands = chat["commands"]
        commands[event_id] = {"operation": operation, "result": result}
        while len(commands) > MAX_COMMAND_RESULTS_PER_CHAT:
            commands.pop(next(iter(commands)))

    @staticmethod
    def _cached_command(chat: dict[str, Any], event_id: str | None, operation: str) -> Any:
        if not event_id:
            return None
        cached = chat["commands"].get(event_id)
        if isinstance(cached, dict) and cached.get("operation") == operation:
            return cached.get("result")
        return None

    def _save_locked(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            self.path.parent.chmod(0o700)
        except OSError:
            pass
        payload = json.dumps(self._data, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise ValueError("refusing to write session state through a symlink")
        fd, tmp_name = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=str(self.path.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
            try:
                dir_fd = os.open(self.path.parent, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
        except Exception:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def resolve(self, account: str, external_chat_id: str) -> str:
        key = self._key(account, external_chat_id)
        with self._lock:
            chat = self._data["chats"].get(key)
            if isinstance(chat, dict) and chat.get("mode") == "main":
                raise MainSessionUnsupported("WeChat does not share the Telegram main session")
            epoch = int(chat.get("epoch", 0)) if isinstance(chat, dict) else 0
            return self._session_id(account, external_chat_id, epoch)

    def new_session(
        self, account: str, external_chat_id: str, *, event_id: str | None = None
    ) -> tuple[int, str]:
        with self._lock:
            chat = self._chat(account, external_chat_id)
            cached = self._cached_command(chat, event_id, "new")
            if cached is not None:
                return int(cached["epoch"]), str(cached["session_id"])
            high = max(int(chat.get("max_epoch", 0)), int(chat.get("epoch", 0)))
            epoch = high + 1
            if epoch > MAX_SESSIONS_PER_CHAT:
                raise SessionLimitError(f"at most {MAX_SESSIONS_PER_CHAT} sessions are retained")
            chat["epoch"] = epoch
            chat["max_epoch"] = epoch
            chat["mode"] = "side"
            chat["created"][str(epoch)] = time.time()
            session_id = self._session_id(account, external_chat_id, epoch)
            self._cache_command(
                chat, event_id, "new", {"epoch": epoch, "session_id": session_id}
            )
            self._save_locked()
            return epoch, session_id

    def select_session(
        self, account: str, external_chat_id: str, epoch: int, *, event_id: str | None = None
    ) -> str | None:
        with self._lock:
            chat = self._chat(account, external_chat_id)
            cached = self._cached_command(chat, event_id, "use")
            if cached is not None:
                return cached
            high = max(int(chat.get("max_epoch", 0)), int(chat.get("epoch", 0)))
            if epoch < 1 or epoch > high:
                return None
            chat["epoch"] = epoch
            chat["max_epoch"] = high
            chat["mode"] = "side"
            session_id = self._session_id(account, external_chat_id, epoch)
            self._cache_command(chat, event_id, "use", session_id)
            self._save_locked()
            return session_id

    def rename_session(
        self, account: str, external_chat_id: str, epoch: int, label: str,
        *, event_id: str | None = None,
    ) -> bool:
        with self._lock:
            chat = self._chat(account, external_chat_id)
            cached = self._cached_command(chat, event_id, "rename")
            if cached is not None:
                return bool(cached)
            high = max(int(chat.get("max_epoch", 0)), int(chat.get("epoch", 0)))
            if epoch < 1 or epoch > high:
                return False
            chat["max_epoch"] = high
            chat["labels"][str(epoch)] = label.strip()[:40]
            self._cache_command(chat, event_id, "rename", True)
            self._save_locked()
            return True

    def list_sessions(self, account: str, external_chat_id: str) -> list[dict[str, Any]]:
        with self._lock:
            chat = self._chat(account, external_chat_id)
            total = max(int(chat.get("max_epoch", 0)), int(chat.get("epoch", 0)))
            return [
                {
                    "epoch": epoch,
                    "id": self._session_id(account, external_chat_id, epoch),
                    "created": chat["created"].get(str(epoch)),
                    "label": chat["labels"].get(str(epoch)),
                }
                for epoch in range(1, total + 1)
            ]
