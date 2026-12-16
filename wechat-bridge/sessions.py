from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any


class MainSessionUnsupported(RuntimeError):
    pass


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
        if not self.path.exists():
            return
        raw = json.loads(self.path.read_text(encoding="utf-8"))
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
        return chat

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self._data, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=str(self.path.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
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

    def new_session(self, account: str, external_chat_id: str) -> tuple[int, str]:
        with self._lock:
            chat = self._chat(account, external_chat_id)
            epoch = int(chat.get("epoch", 0)) + 1
            chat["epoch"] = epoch
            chat["mode"] = "side"
            chat["created"][str(epoch)] = time.time()
            self._save_locked()
            return epoch, self._session_id(account, external_chat_id, epoch)

    def select_session(self, account: str, external_chat_id: str, epoch: int) -> str | None:
        with self._lock:
            chat = self._chat(account, external_chat_id)
            if epoch < 1 or epoch > int(chat.get("epoch", 0)):
                return None
            chat["epoch"] = epoch
            chat["mode"] = "side"
            self._save_locked()
            return self._session_id(account, external_chat_id, epoch)

    def rename_session(self, account: str, external_chat_id: str, epoch: int, label: str) -> bool:
        with self._lock:
            chat = self._chat(account, external_chat_id)
            if epoch < 1 or epoch > int(chat.get("epoch", 0)):
                return False
            chat["labels"][str(epoch)] = label.strip()[:40]
            self._save_locked()
            return True

    def list_sessions(self, account: str, external_chat_id: str) -> list[dict[str, Any]]:
        with self._lock:
            chat = self._chat(account, external_chat_id)
            current = int(chat.get("epoch", 0))
            return [
                {
                    "epoch": epoch,
                    "id": self._session_id(account, external_chat_id, epoch),
                    "created": chat["created"].get(str(epoch)),
                    "label": chat["labels"].get(str(epoch)),
                }
                for epoch in range(1, current + 1)
            ]
