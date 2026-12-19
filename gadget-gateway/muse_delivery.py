#!/usr/bin/env python3
"""Event-driven delivery layer for the Telegram <-> Muse gateway.

Why this module exists
---------------------
The gateway used to call musegadget's ``send_and_wait`` (i.e. ``{"wait": N}``),
which is a *bounded* RPC: at the deadline the SDK cancels its reply subscription
and returns whatever text it had. Anything Muse produced afterwards was lost,
and no task could run longer than ``MAX_WAIT_S`` (600s) at all.

This module keeps the transport on the SDK's own contract but splits it in two:

  * send   -> ``{"message": ..., "session_id": ...}`` with **no** ``wait``
              (the service returns the acknowledgement immediately)
  * reply  -> a long-lived ``{"op": "subscribe_chat", "session_id": ...}``
              NDJSON stream, whose lifetime has nothing to do with the request

It deliberately does **not** import ``musegadget``: the gateway is stdlib-only
and runs on the system interpreter while the SDK lives in its own Python 3.14
venv. What is reused here is the SDK's *semantics*, mirrored 1:1 from
``musegadget/muse_turn.py`` and ``musegadget/service.py``:

  * record shapes of the local socket (``ready`` / ``chat_event`` / ``error``)
  * event names: ``agent.status``, ``task.status``,
    ``delta.message_start``, ``delta.text_append``, ``delta.message_done``,
    ``message.assistant``
  * text merge rules in ``_update_reply`` (deltas accumulate; a completed
    message's ``display_text`` replaces them)
  * completion rules in ``MuseTurn.complete()`` / ``MuseTurn.settled()``
  * acknowledgement shape (``result.message_id`` / ``result.reply_to_message_id``)

Persistence (the part the SDK has no opinion about)
---------------------------------------------------
``TaskStore`` is a SQLite ledger. It records, per turn: the request key, the
acknowledgement, the assistant message ids already delivered, the last activity,
and the terminal result. On restart the gateway re-subscribes and rehydrates
open turns from it, so a turn survives a gateway restart and a broken
subscription. The SDK's ``subscribe_chat`` has no resume cursor and
``ReplayScope`` is in-memory only, so a gap is recorded explicitly instead of
being silently papered over.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from channel_models import DeliveryStatus, InboundEventStatus, legacy_int_id
from channel_store import backup_database
from muse_native_approvals import (
    ALLOWED_NATIVE_DECISIONS,
    ApprovalObserver,
    STATE_APPROVAL_CONFIRMED,
    STATE_APPROVAL_DENIED,
    STATE_APPROVAL_EXPIRED,
    STATE_APPROVAL_SUBMITTING,
    STATE_APPROVAL_UNKNOWN,
    STATE_WAITING_APPROVAL,
    format_approval_notice,
    generate_callback_token,
    hash_callback_token,
    parse_approvals_snapshot,
)

log = logging.getLogger("tg_muse_gateway.delivery")

# --- constants mirrored from musegadget/muse_turn.py -------------------------
REPLY_QUIET_S = 3.0
EMPTY_REPLY_GRACE_S = 1.0
DETAIL_REPLY_QUIET_S = 30.0
ACTIVITY_CODES = frozenset(
    ("working", "responding", "idle", "online", "thinking", "researching",
     "planning", "listening", "speaking", "processing", "generating", "executing",
     "needs_approval")
)
TERMINAL_TASK_STATUSES = frozenset(("completed", "failed", "errored", "cancelled", "canceled"))
STATUS_EVENTS = ("agent.status", "task.status")
APPROVAL_EVENTS = ("approvals.snapshot",)
PRESENTATION_EVENTS = ("delta.presentation",)
RENDERABLE_PRESENTATION_KINDS = frozenset(("external_link", "file_link", "download_link", "link"))
MEDIA_PRESENTATION_KINDS = frozenset(("video", "image", "file"))
MAX_MEDIA_ATTACHMENTS_PER_TURN = 24
_MARKDOWN_FENCE_RE = re.compile(
    r"(?m)^[ \t]*(```|~~~)[^\n]*\n[\s\S]*?(?:^[ \t]*\1[ \t]*$|\Z)"
)
_MARKDOWN_INLINE_CODE_RE = re.compile(r"(`+)[^\n]*?\1")
_MEDIA_SUFFIX_KIND_MIME: dict[str, tuple[str, str]] = {
    ".mp4": ("video", "video/mp4"),
    ".mov": ("video", "video/quicktime"),
    ".webm": ("video", "video/webm"),
    ".m4v": ("video", "video/x-m4v"),
    ".mkv": ("video", "video/x-matroska"),
    ".jpg": ("image", "image/jpeg"),
    ".jpeg": ("image", "image/jpeg"),
    ".png": ("image", "image/png"),
    ".gif": ("image", "image/gif"),
    ".webp": ("image", "image/webp"),
}
_SENSITIVE_WORKSPACE_SEGMENTS = frozenset((
    ".ssh", ".aws", ".gnupg", ".config", ".git", ".kube", ".docker",
    ".npmrc", ".netrc", ".pypirc", "credentials.json", "cookies.json",
    "secrets.json", "token.json", "id_rsa", "id_ed25519", "id_ecdsa",
))
_SENSITIVE_WORKSPACE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".kdbx")
_BIDI_CONTROL_CHARS = frozenset(
    "\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)
MESSAGE_EVENTS = (
    "delta.message_start",
    "delta.text_append",
    "delta.message_done",
    "message.assistant",
)

# --- gateway policy (configurable) -------------------------------------------
DEFAULT_NO_EVENT_STALE_SEC = 900      # 15 min of silence -> surface, keep waiting
DEFAULT_TURN_MAX_SEC = 6 * 3600       # absolute ceiling per turn
DEFAULT_RECONNECT_MAX_SEC = 60.0
MAX_REPLY_BYTES = 64 * 1024           # same cap the SDK enforces
MAX_REPLIES_PER_TURN = 32
# The subscription stream must tolerate the same line size as the send side;
# asyncio's default 64 KiB readline limit would drop a large NDJSON event and
# tear down the subscription (recorded as an unrecoverable gap).
MAX_SOCKET_LINE = 4 * 1024 * 1024
# message.user / message.assistant / delta.presentation rows share the chat's
# row sequence space, separate from live status/delta events.
ROW_EVENTS = ("message.user", "message.assistant", "delta.presentation")

_CONTROL_CHARACTERS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")
# Meta Muse embeds internal web UI card placeholders like [[hatch_widget:widget-...]]
# in display_text; external chat channels (WeChat / Telegram) cannot render them.
_INTERNAL_WIDGET_RE = re.compile(r"[ \t]*\[\[hatch_widget:[^\]]+\]\][ \t]*")


def strip_controls(text: str) -> str:
    cleaned = _CONTROL_CHARACTERS.sub("", text)
    if "[[hatch_widget:" in cleaned:
        cleaned = _INTERNAL_WIDGET_RE.sub("", cleaned)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).rstrip()
    return cleaned


def _cap_utf8_bytes(text: str, max_bytes: int, suffix: str = "\n…[truncated]") -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    suffix_bytes = suffix.encode("utf-8")
    budget = max(0, max_bytes - len(suffix_bytes))
    return raw[:budget].decode("utf-8", errors="ignore") + suffix


# ---------------------------------------------------------------------------
# Turn state: the part that mirrors MuseTurn
# ---------------------------------------------------------------------------

def validate_workspace_sandbox_path(sandbox_path: str) -> tuple[str, str, str]:
    """Validate a Muse ``sandbox://workspace/...`` path and map it to ``/fs/raw/workspace/...``.

    Returns ``(normalized_sandbox_path, encoded_raw_http_path, safe_filename)``.
    Raises ``ValueError`` on traversal, control characters, or sensitive dotfiles/keys.
    """
    if not isinstance(sandbox_path, str):
        raise ValueError("sandbox path must be a string")
    raw = sandbox_path.strip().split("?", 1)[0].split("#", 1)[0]
    prefix = "sandbox://workspace/"
    if not raw.startswith(prefix) or len(raw) > 512:
        raise ValueError("path must be within sandbox://workspace/")
    rel = raw[len(prefix):]
    if (
        not rel
        or "\\" in rel
        or "\x00" in rel
        or any(ord(ch) < 32 or ord(ch) == 127 or ch in _BIDI_CONTROL_CHARS for ch in rel)
    ):
        raise ValueError("invalid characters in workspace path")
    segments = rel.split("/")
    if len(segments) > 16:
        raise ValueError("workspace path depth limit exceeded")
    for seg in segments:
        decoded_seg = urllib.parse.unquote(seg)
        for candidate in (seg, decoded_seg):
            if (
                not candidate
                or candidate in (".", "..")
                or "/" in candidate
                or "\\" in candidate
                or "\x00" in candidate
                or any(ord(ch) < 32 or ord(ch) == 127 or ch in _BIDI_CONTROL_CHARS for ch in candidate)
            ):
                raise ValueError("path traversal segment rejected")
            if candidate.startswith("."):
                raise ValueError("hidden workspace path segment rejected")
            if candidate.lower() in _SENSITIVE_WORKSPACE_SEGMENTS:
                raise ValueError("sensitive workspace path rejected")
    filename = segments[-1]
    if (
        filename.lower().endswith(_SENSITIVE_WORKSPACE_SUFFIXES)
        or urllib.parse.unquote(filename).lower().endswith(_SENSITIVE_WORKSPACE_SUFFIXES)
    ):
        raise ValueError("sensitive workspace file extension rejected")
    normalized = prefix + "/".join(segments)
    encoded_http = "/fs/raw/workspace/" + "/".join(
        urllib.parse.quote(seg, safe="._-~") for seg in segments
    )
    return normalized, encoded_http, filename


def _strip_markdown_code(text: str) -> str:
    """Remove fenced and inline Markdown code spans before extracting media embeds."""
    cleaned = _MARKDOWN_FENCE_RE.sub("", text)
    return _MARKDOWN_INLINE_CODE_RE.sub("", cleaned)


def _iter_markdown_sandbox_embeds(text: str) -> Iterable[tuple[str, str]]:
    """Linear-time parser for ``![label](sandbox://workspace/... ["title"])`` embeds.

    Supports balanced parentheses in filenames (e.g. ``screenshot (1).png``) and
    optional quoted Markdown titles while rejecting newlines and angle brackets.
    """
    n = len(text)
    pos = 0
    prefix = "sandbox://workspace/"
    while pos < n:
        idx = text.find("![", pos)
        if idx < 0:
            break
        rb = text.find("]", idx + 2)
        if rb < 0 or rb - (idx + 2) > 200 or "\n" in text[idx + 2:rb]:
            pos = idx + 2
            continue
        if rb + 1 >= n or text[rb + 1] != "(":
            pos = rb + 1
            continue
        label = text[idx + 2:rb].strip()
        j = rb + 2
        while j < n and text[j] in (" ", "\t"):
            j += 1
        if not text.startswith(prefix, j):
            pos = rb + 2
            continue
        # Scan URL until matching closing ')' or whitespace + quoted title
        url_start = j
        depth = 0
        url_end = -1
        close_pos = -1
        while j < n and (j - url_start) <= 480:
            ch = text[j]
            if ch in ("\r", "\n", "<", ">"):
                break
            if ch == "(":
                depth += 1
                j += 1
                continue
            if ch == ")":
                if depth == 0:
                    url_end = j
                    close_pos = j + 1
                    break
                depth -= 1
                j += 1
                continue
            if ch in ('"', "'") and j > url_start and text[j - 1] in (" ", "\t"):
                # Optional Markdown title: scan to matching quote then optional spaces + ')'
                quote = ch
                k = j + 1
                while k < n and text[k] not in (quote, "\r", "\n") and (k - j) <= 256:
                    k += 1
                if k < n and text[k] == quote:
                    m = k + 1
                    while m < n and text[m] in (" ", "\t"):
                        m += 1
                    if m < n and text[m] == ")":
                        url_end = j
                        close_pos = m + 1
                break
            j += 1
        if url_end > url_start and close_pos > url_end:
            raw_path = text[url_start:url_end].strip()
            if raw_path.startswith(prefix) and len(raw_path) > len(prefix):
                yield label, raw_path
            pos = close_pos
        else:
            pos = rb + 2


def _infer_visual_media_kind_and_mime(filename: str) -> tuple[str, str] | None:
    """Only allow visual media extensions for inline Markdown embeds (no arbitrary files)."""
    return _MEDIA_SUFFIX_KIND_MIME.get(Path(filename).suffix.lower())


def _format_human_bytes(num_bytes: int) -> str:
    if num_bytes <= 0:
        return ""
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


@dataclass(frozen=True)
class MediaAttachment:
    """One cloud workspace media attachment announced via ``delta.presentation``."""

    media_id: str
    kind: str  # "video" | "image" | "file"
    sandbox_path: str
    filename: str
    mime: str = ""
    byte_len: int = 0
    label: str = ""
    duration_ms: int = 0
    width: int = 0
    height: int = 0

    def as_safe_dict(self) -> dict[str, Any]:
        return {
            "media_id": self.media_id,
            "kind": self.kind,
            "sandbox_path": self.sandbox_path,
            "filename": self.filename,
            "mime": self.mime,
            "byte_len": self.byte_len,
            "label": self.label,
            "duration_ms": self.duration_ms,
            "width": self.width,
            "height": self.height,
        }


def format_media_fallback_notice(
    att: MediaAttachment, *, reason: str | None = None
) -> str:
    """Human-readable fallback text when a Muse cloud attachment cannot be forwarded directly."""
    kind_label = {"video": "视频", "image": "图片", "file": "文件"}.get(att.kind, "附件")
    size_str = _format_human_bytes(att.byte_len)
    display_name = att.filename or att.label or kind_label
    meta = f"（{size_str}）" if size_str else ""
    if reason:
        return (
            f"📎 Muse 附带了{kind_label} `{display_name}`{meta}，直传失败（{reason}），"
            "可回复让 Muse 生成临时下载链接。"
        )
    return (
        f"📎 Muse 附带了{kind_label} `{display_name}`{meta}，当前未开启云端附件直传，"
        "可回复让 Muse 生成临时下载链接。"
    )


@dataclass
class Reply:
    """One assistant message answering the request, as it stands now."""

    message_id: str
    text: str = ""
    streamed: str = ""
    done: bool = False
    bound: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "message_id": self.message_id,
            "text": self.text,
            "streamed": self.streamed,
            "done": self.done,
            "bound": self.bound,
        }


class TurnView:
    """Tracks one request's slice of a chat subscription.

    Feed it raw ``chat_event`` payloads; it returns semantic events the caller
    can act on. Events belonging to other requests on a shared chat are dropped
    by parent binding, exactly like ``MuseTurn._message`` does.
    """

    def __init__(
        self,
        session_id: str | None,
        *,
        channel: str = "telegram",
        allow_inline_markdown_media: bool = True,
    ) -> None:
        self.session_id = session_id
        self.channel = channel
        self.allow_inline_markdown_media = bool(allow_inline_markdown_media)
        self.user_ids: set[str] = set()
        self.acknowledged = False
        self.pending: list[dict[str, Any]] = []
        self.replies: dict[str, Reply] = {}
        self.media_attachments: dict[str, MediaAttachment] = {}
        self.task_finished = False
        self.task_result: str | None = None
        self.task_id: str | None = None
        self.busy = False
        self.activity_code: str | None = None
        self.activity_text: str | None = None
        self.last_activity = time.monotonic()
        self.running_tasks: set[str] = set()
        self.only_turn_on_session = True
        self.seen_message_ids: set[str] = set()
        self.changed = asyncio.Event()
        self.approval_observer = ApprovalObserver()
        self.needs_approval: bool = False
        # Opening a subscription first replays the chat's current state (the last
        # agent.status and a stale task.status). Anything at or below the seq we
        # saw when the turn started belongs to earlier turns, so it is dropped.
        self.seq_floor: int = 0
        self.floor_until: float = 0.0
        # Permanent (bounded) cut-off for messages that carry no parent id: a
        # late reply from the previous turn must never be claimed by this one.
        self.seq_start: int = 0
        self.seq_start_until: float = 0.0
        # Message rows live in a separate sequence space; keep their own floors
        # so a live-event baseline never drops a completed row (and vice versa).
        self.row_floor: int = 0
        self.row_start: int = 0

    # -- acknowledgement ----------------------------------------------------
    def acknowledge(self, response: dict) -> list[tuple]:
        """Bind the turn to the user message in the acknowledgement.

        Accepts the flat, ``result``-wrapped and ``response``-wrapped shapes with
        the same parser the ledger uses (``ack_ids``), so the view and the DB can
        never disagree about which message ids belong to this turn.
        """
        result = None
        user_ids: set[str] = set()
        # Same selection rule as ack_ids: the first wrapper that actually carries
        # message ids. Picking the first dict blindly would choose an id-less
        # ``response`` over an id-bearing ``result`` and detach a submitted turn.
        for candidate in (response.get("response"), response.get("result"), response):
            if not isinstance(candidate, dict):
                continue
            ids = {
                candidate[key]
                for key in ("message_id", "reply_to_message_id")
                if isinstance(candidate.get(key), str) and candidate[key]
            }
            if ids:
                result, user_ids = candidate, ids
                break
        if result is None:
            raise ValueError("Muse returned an invalid chat acknowledgement")
        if not user_ids:
            raise ValueError("Muse chat acknowledgement omitted the user message ID")
        self.user_ids = user_ids
        acked_session = result.get("session_id")
        if self.session_id is None and isinstance(acked_session, str):
            self.session_id = acked_session
        self.acknowledged = True
        self.last_activity = time.monotonic()
        out: list[tuple] = []
        pending, self.pending = self.pending, []
        for event in pending:
            out.extend(self.feed(event))
        return out

    # -- event intake -------------------------------------------------------
    def feed(self, event: dict) -> list[tuple]:
        if event.get("type") != "event":
            return []
        name = event.get("event")
        seq = event.get("seq")
        payload = event.get("payload")
        if not isinstance(payload, dict):
            return []
        parent = payload.get("reply_to_message_id") or payload.get("parent_message_id")
        bound_to_us = bool(parent and parent in self.user_ids)
        is_row = name in ROW_EVENTS
        is_approval = name in APPROVAL_EVENTS
        floor = self.row_floor if is_row else self.seq_floor
        start = self.row_start if is_row else self.seq_start
        # The floor drops events from earlier turns. A reply bound to our own
        # user message is provably ours and must survive even when the baseline
        # is unknown (0) after a restart, otherwise a reconnect snapshot would
        # be filtered fail-open and old bodies claimed as this turn's reply.
        # ``approvals.snapshot`` represents current live approval state (not a
        # historical message) and is idempotent by approval_id, so never drop it
        # due to seq_floor/seq_start.
        if (
            not is_approval
            and floor
            and isinstance(seq, int)
            and seq <= floor
            and time.monotonic() < self.floor_until
            and not bound_to_us
        ):
            return []
        # An unbound event (no parent id) that predates this turn belongs to an
        # earlier one. Without this, a late delta from turn N is attributed to
        # turn N+1 whenever the older turn is still in its tail window.
        if (
            not is_approval
            and start
            and isinstance(seq, int)
            and seq <= start
            and not parent
            and time.monotonic() < self.seq_start_until
        ):
            return []
        ev_session = payload.get("session_id") or event.get("session_id")
        if self.session_id and ev_session and ev_session != self.session_id:
            return []
        if not self.acknowledged:
            if len(self.pending) >= 64:
                raise ValueError("too many chat events before Muse acknowledged the turn")
            self.pending.append(event)
            return []
        if name in STATUS_EVENTS:
            return self._status(name, payload)
        if name in APPROVAL_EVENTS:
            return self._approval_snapshot(payload)
        if name in PRESENTATION_EVENTS:
            return self._presentation(event, payload)
        if name in MESSAGE_EVENTS:
            return self._message(name, event, payload)
        return []

    @property
    def has_pending_approval(self) -> bool:
        return self.needs_approval or self.approval_observer.has_pending

    def _approval_snapshot(self, payload: dict) -> list[tuple]:
        # Only attribute session-wide approval snapshots to the owning turn on
        # the session; never attach an ambiguous snapshot to a tailing turn.
        if not self.only_turn_on_session:
            return []
        snapshot = parse_approvals_snapshot(payload)
        newly_pending, resolved_ids = self.approval_observer.apply_snapshot(snapshot)
        if snapshot.pending:
            self.needs_approval = True
            self.busy = True
        elif resolved_ids and not self.approval_observer.has_pending:
            self.needs_approval = False
        out: list[tuple] = [("approval_snapshot", snapshot.summary_dict())]
        for rec in newly_pending:
            out.append(("approval_pending", rec.as_safe_dict()))
        for approval_id in resolved_ids:
            out.append(("approval_resolved", {"approval_id": approval_id}))
        if newly_pending or resolved_ids:
            self.last_activity = time.monotonic()
        self.changed.set()
        return out

    def _linked(self, parent: str | None) -> bool:
        if not parent:
            return self.only_turn_on_session
        return parent in self.user_ids or parent in self.replies

    def _status(self, name: str, payload: dict) -> list[tuple]:
        activity = payload.get("activity_code")
        status = payload.get("status")
        parent = payload.get("reply_to_message_id") or payload.get("parent_message_id")
        task_id = payload.get("task_id")
        if not isinstance(task_id, str):
            task_id = None
        # A status with no parent belongs to the session at large. Only the
        # newest (owner) view may consume it; otherwise a closing tail view and
        # the next turn would both flip busy/task_finished on the same event.
        if not parent and not self.only_turn_on_session:
            return []
        if parent and not self._linked(parent):
            return []
        bound_to_us = bool(parent and parent in self.user_ids)
        out: list[tuple] = []
        terminal = isinstance(status, str) and status in TERMINAL_TASK_STATUSES
        if name == "task.status":
            # Ignore task traffic for a task that is demonstrably not ours: once
            # we know our task id, a stale snapshot or a neighbouring turn must
            # neither pin us nor terminate us. Before any task is known, the
            # first terminal/running we see (above the seq floor) is ours.
            if (
                task_id is not None
                and self.task_id is not None
                and task_id != self.task_id
                and task_id not in self.running_tasks
                and not bound_to_us
            ):
                return []
            if terminal:
                self.task_result = status
                self.task_id = task_id or self.task_id
                self.running_tasks.discard(task_id)
                if not self.running_tasks:
                    self.task_finished = True
                out.append(("task", status, task_id))
            elif status == "running":
                if task_id:
                    self.running_tasks.add(task_id)
                    self.task_id = task_id
                    # Persist the running task id too, so a crash mid-task lets
                    # resume reject a stale snapshot terminal for another task.
                    out.append(("task", "running", task_id))
                self.task_finished = False
        if isinstance(activity, str):
            self.busy = activity not in ("", "online", "idle") and activity not in TERMINAL_TASK_STATUSES
            if name == "agent.status":
                self.activity_code = activity if activity in ACTIVITY_CODES else "other"
                if activity == "needs_approval":
                    self.needs_approval = True
                elif not self.approval_observer.has_pending:
                    self.needs_approval = False
                text = payload.get("activity_text")
                if isinstance(text, str) and text.strip():
                    self.activity_text = strip_controls(text)[:400]
                    out.append(("activity", self.activity_text))
        elif isinstance(status, str):
            self.busy = status not in ("", "idle") and not terminal
            if terminal and not self.approval_observer.has_pending:
                self.needs_approval = False
        self.last_activity = time.monotonic()
        self.changed.set()
        return out

    def _message(self, name: str, event: dict, payload: dict) -> list[tuple]:
        message_id = payload.get("message_id") or event.get("message_id") or payload.get("id")
        if not isinstance(message_id, str) or not message_id:
            return []
        if payload.get("role") == "user":
            return []
        parent = payload.get("reply_to_message_id") or payload.get("parent_message_id")
        reply = self.replies.get(message_id)
        if parent and not self._linked(parent):
            return []
        if reply is None:
            if parent is None and not self.only_turn_on_session:
                return []
            if len(self.replies) >= MAX_REPLIES_PER_TURN:
                log.warning(
                    "Muse returned >%d messages for one turn; ignoring overflow message %s",
                    MAX_REPLIES_PER_TURN,
                    message_id,
                )
                return []
            reply = Reply(message_id)
        bound = reply.bound or (parent in self.user_ids) if parent else True
        if parent and parent in self.replies:
            bound = True

        text, streamed, done = reply.text, reply.streamed, reply.done
        if name == "delta.text_append" and payload.get("text") and not done:
            if isinstance(payload["text"], str):
                delta = strip_controls(payload["text"])
                text += delta
                streamed += delta
        if name in ("delta.message_done", "message.assistant"):
            completed = payload.get("display_text")
            if not isinstance(completed, str):
                completed = payload.get("transcript")
                if not isinstance(completed, str):
                    completed = payload.get("content")
            if isinstance(completed, str):
                text = strip_controls(completed)
            if name == "delta.message_done" or payload.get("display_text_ready") is not False:
                done = True
        if len(text.encode("utf-8")) > MAX_REPLY_BYTES:
            text = _cap_utf8_bytes(text, MAX_REPLY_BYTES)
        if len(streamed.encode("utf-8")) > MAX_REPLY_BYTES:
            streamed = _cap_utf8_bytes(streamed, MAX_REPLY_BYTES)

        reply = Reply(message_id, text, streamed, done, bound)
        self.replies[message_id] = reply
        self.seen_message_ids.add(message_id)
        self.last_activity = time.monotonic()
        self.changed.set()
        out: list[tuple] = [("reply", reply)]
        if done and self.allow_inline_markdown_media and "sandbox://workspace/" in text:
            out.extend(self._extract_markdown_media(message_id, text))
        return out

    def _extract_markdown_media(self, message_id: str, text: str) -> list[tuple]:
        """Extract inline ``![label](sandbox://workspace/...)`` visual embeds from finalized text."""
        scrubbed = _strip_markdown_code(text)
        if "sandbox://workspace/" not in scrubbed:
            return []
        existing_paths = {att.sandbox_path for att in self.media_attachments.values()}
        out: list[tuple] = []
        for raw_label, raw_path in _iter_markdown_sandbox_embeds(scrubbed):
            try:
                norm_path, _http_path, filename = validate_workspace_sandbox_path(raw_path)
            except ValueError:
                log.info("Skipping unsafe inline Markdown workspace media path")
                continue
            if norm_path in existing_paths:
                continue
            inferred = _infer_visual_media_kind_and_mime(filename)
            if inferred is None:
                continue
            kind, mime = inferred
            path_hash = hashlib.sha256(norm_path.encode("utf-8")).hexdigest()[:12]
            media_id = f"media:{message_id}:md:{kind}:{path_hash}"
            if media_id in self.media_attachments:
                continue
            if len(self.media_attachments) >= MAX_MEDIA_ATTACHMENTS_PER_TURN:
                log.warning(
                    "Muse returned >%d media attachments for one turn; ignoring %s",
                    MAX_MEDIA_ATTACHMENTS_PER_TURN,
                    media_id,
                )
                break
            att = MediaAttachment(
                media_id=media_id,
                kind=kind,
                sandbox_path=norm_path,
                filename=strip_controls(filename)[:200],
                mime=mime[:120],
                byte_len=0,
                label=strip_controls(raw_label)[:200],
            )
            self.media_attachments[media_id] = att
            self.seen_message_ids.add(media_id)
            existing_paths.add(norm_path)
            out.append(("media", att.as_safe_dict()))
        return out

    def _presentation(self, event: dict, payload: dict) -> list[tuple]:
        """Convert Muse presentation cards (links + cloud video/image/file attachments)."""
        kind = str(payload.get("kind") or "").strip().lower()
        if kind in MEDIA_PRESENTATION_KINDS:
            return self._media_presentation(kind, event, payload)
        if kind not in RENDERABLE_PRESENTATION_KINDS:
            if kind and kind != "option":
                log.info(
                    "Ignoring unsupported delta.presentation kind=%r keys=%s",
                    kind,
                    sorted(str(k) for k in payload.keys())[:12],
                )
            return []
        message_id = payload.get("message_id") or event.get("message_id") or payload.get("id")
        if not isinstance(message_id, str) or not message_id:
            return []
        raw_id = payload.get("id")
        raw_pres_id = (
            str(raw_id).strip()
            if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool)
            else ""
        )
        if raw_pres_id and raw_pres_id != message_id:
            reply_key = f"pres:{message_id}:{raw_pres_id}"
        else:
            reply_key = f"pres:{message_id}"
        parent = payload.get("reply_to_message_id") or payload.get("parent_message_id")
        if parent and not self._linked(parent):
            return []
        if reply_key not in self.replies:
            if parent is None and not self.only_turn_on_session:
                return []
            if len(self.replies) >= MAX_REPLIES_PER_TURN:
                return []
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        url = str(data.get("url") or "").strip()
        if url and not (url.startswith("https://") or url.startswith("http://")):
            url = ""
        raw_text = str(
            payload.get("display_text")
            or payload.get("fallback_text")
            or data.get("fallback_text")
            or ""
        ).strip()
        raw_text = strip_controls(raw_text)
        label = ""
        if raw_text:
            m = re.fullmatch(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", raw_text)
            if m:
                label = m.group(1).strip()
                url = url or m.group(2).strip()
        if url:
            text = f"📎 {label}\n{url}" if label else f"🔗 {url}"
        elif raw_text:
            text = raw_text
        else:
            return []
        if len(text.encode("utf-8")) > MAX_REPLY_BYTES:
            text = _cap_utf8_bytes(text, MAX_REPLY_BYTES)
        bound = (parent in self.user_ids or parent in self.replies) if parent else True
        reply = Reply(reply_key, text, text, True, bound)
        self.replies[reply_key] = reply
        self.seen_message_ids.add(reply_key)
        self.last_activity = time.monotonic()
        self.changed.set()
        return [("reply", reply)]

    def _media_presentation(
        self, kind: str, event: dict, payload: dict
    ) -> list[tuple]:
        """Extract cloud workspace video/image/file attachments from ``delta.presentation``."""
        message_id = payload.get("message_id") or event.get("message_id") or payload.get("id")
        if not isinstance(message_id, str) or not message_id:
            return []
        parent = payload.get("reply_to_message_id") or payload.get("parent_message_id")
        if parent and not self._linked(parent):
            return []
        if not parent and not self.only_turn_on_session:
            return []

        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        raw_items: list[dict[str, Any]] = []
        if kind == "video":
            vids = data.get("videos")
            if isinstance(vids, list):
                raw_items = [x for x in vids if isinstance(x, dict)]
            elif isinstance(data.get("video"), dict):
                raw_items = [data["video"]]
        elif kind == "image":
            imgs = data.get("images")
            if isinstance(imgs, list):
                raw_items = [x for x in imgs if isinstance(x, dict)]
            elif isinstance(data.get("image"), dict):
                raw_items = [data["image"]]
        elif kind == "file":
            if isinstance(data.get("file"), dict):
                raw_items = [data["file"]]
            elif isinstance(data.get("files"), list):
                raw_items = [x for x in data["files"] if isinstance(x, dict)]

        if not raw_items:
            return []

        raw_id = payload.get("id")
        raw_pres_id = (
            str(raw_id).strip()
            if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool)
            else ""
        )
        base_key = (
            f"media:{message_id}:{raw_pres_id}"
            if raw_pres_id and raw_pres_id != message_id
            else f"media:{message_id}"
        )

        out: list[tuple] = []
        for idx, item in enumerate(raw_items):
            if item.get("missing") is True:
                continue
            raw_path = str(item.get("path") or "").strip()
            if not raw_path:
                continue
            try:
                norm_path, _http_path, filename = validate_workspace_sandbox_path(raw_path)
            except ValueError:
                log.info(
                    "Skipping non-workspace or unsafe media presentation path for kind=%s",
                    kind,
                )
                continue
            path_hash = hashlib.sha256(norm_path.encode("utf-8")).hexdigest()[:12]
            media_id = f"{base_key}:{kind}:{path_hash}"
            if media_id in self.media_attachments:
                continue
            if any(existing.sandbox_path == norm_path for existing in self.media_attachments.values()):
                continue
            if len(self.media_attachments) >= MAX_MEDIA_ATTACHMENTS_PER_TURN:
                log.warning(
                    "Muse returned >%d media attachments for one turn; ignoring %s",
                    MAX_MEDIA_ATTACHMENTS_PER_TURN,
                    media_id,
                )
                break
            def _safe_int(val: Any) -> int:
                if isinstance(val, bool) or val is None:
                    return 0
                try:
                    return max(0, int(val))
                except (TypeError, ValueError):
                    return 0

            att = MediaAttachment(
                media_id=media_id,
                kind=kind,
                sandbox_path=norm_path,
                filename=strip_controls(filename)[:200],
                mime=strip_controls(str(item.get("mime") or item.get("mime_type") or "")).strip()[:120],
                byte_len=_safe_int(item.get("byte_len") or item.get("size")),
                label=strip_controls(str(item.get("label") or payload.get("display_text") or "")).strip()[:200],
                duration_ms=_safe_int(item.get("duration_ms")),
                width=_safe_int(item.get("width")),
                height=_safe_int(item.get("height")),
            )
            self.media_attachments[media_id] = att
            self.seen_message_ids.add(media_id)
            out.append(("media", att.as_safe_dict()))

        if out:
            self.last_activity = time.monotonic()
            self.changed.set()
        return out

    # -- completion rules (MuseTurn.complete / settled) ----------------------
    def complete(self, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        has_output = bool(self.replies) or bool(self.media_attachments)
        return (
            self.acknowledged
            and not self.busy
            and not self.has_pending_approval
            and all(reply.done for reply in self.replies.values())
            and (
                self.task_finished
                or (has_output and now - self.last_activity >= REPLY_QUIET_S)
            )
        )

    def settled(self, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        has_output = bool(self.replies) or bool(self.media_attachments)
        return (
            self.acknowledged
            and self.task_finished
            and not self.busy
            and not self.has_pending_approval
            and all(reply.done for reply in self.replies.values())
            and now - self.last_activity
            >= (EMPTY_REPLY_GRACE_S if has_output else REPLY_QUIET_S)
        )

    def joined_text(self) -> str:
        parts = [r.text.strip() for r in self.replies.values() if r.text.strip()]
        return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Durable ledger
# ---------------------------------------------------------------------------

SCHEMA_VERSION = 4
SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS turns (
        turn_id             TEXT PRIMARY KEY,
        account             TEXT NOT NULL,
        channel             TEXT NOT NULL DEFAULT 'telegram',
        external_chat_id    TEXT,
        external_message_id TEXT,
        session_id          TEXT,
        session_key         TEXT NOT NULL,
        chat_id             INTEGER NOT NULL,
        thread_id           INTEGER,
        user_tg_msg_id      INTEGER,
        muse_user_msg_ids   TEXT NOT NULL DEFAULT '',
        submit_state        TEXT NOT NULL DEFAULT 'pending',
        status              TEXT NOT NULL DEFAULT 'submitting',
        task_id             TEXT,
        task_result         TEXT,
        activity_text       TEXT,
        reply_text          TEXT NOT NULL DEFAULT '',
        delivered_msgs      TEXT NOT NULL DEFAULT '',
        delivered_tg_ids    TEXT NOT NULL DEFAULT '',
        meta                TEXT NOT NULL DEFAULT '{}',
        created_at          REAL NOT NULL,
        updated_at          REAL NOT NULL,
        last_event_at       REAL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_turns_open ON turns(account, status)",
    """
    CREATE TABLE IF NOT EXISTS turn_events (
        id      INTEGER PRIMARY KEY AUTOINCREMENT,
        turn_id TEXT NOT NULL,
        ts      REAL NOT NULL,
        kind    TEXT NOT NULL,
        detail  TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_turn_events ON turn_events(turn_id, id)",
    """
    CREATE TABLE IF NOT EXISTS delivered_messages (
        account      TEXT NOT NULL,
        muse_msg_id  TEXT NOT NULL,
        turn_id      TEXT NOT NULL,
        ts           REAL NOT NULL,
        PRIMARY KEY (account, muse_msg_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS subscription_gaps (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        account    TEXT NOT NULL,
        session_id TEXT,
        started_at REAL NOT NULL,
        ended_at   REAL,
        reason     TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS turn_replies (
        account     TEXT NOT NULL,
        turn_id     TEXT NOT NULL,
        muse_msg_id TEXT NOT NULL,
        text        TEXT NOT NULL DEFAULT '',
        done        INTEGER NOT NULL DEFAULT 0,
        updated_at  REAL NOT NULL,
        PRIMARY KEY (account, muse_msg_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_turn_replies_turn ON turn_replies(turn_id)",
    """
    CREATE TABLE IF NOT EXISTS channel_turn_replies (
        channel     TEXT NOT NULL,
        account     TEXT NOT NULL,
        turn_id     TEXT NOT NULL,
        muse_msg_id TEXT NOT NULL,
        text        TEXT NOT NULL DEFAULT '',
        done        INTEGER NOT NULL DEFAULT 0,
        sent_chars  INTEGER NOT NULL DEFAULT 0,
        sent_prefix TEXT NOT NULL DEFAULT '',
        updated_at  REAL NOT NULL,
        PRIMARY KEY (channel, account, muse_msg_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_channel_turn_replies_turn"
    " ON channel_turn_replies(turn_id)",
    """
    CREATE TABLE IF NOT EXISTS channel_delivered_messages (
        channel     TEXT NOT NULL,
        account     TEXT NOT NULL,
        muse_msg_id TEXT NOT NULL,
        turn_id     TEXT NOT NULL,
        ts          REAL NOT NULL,
        PRIMARY KEY (channel, account, muse_msg_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS processed_updates (
        account TEXT NOT NULL,
        upd_id  INTEGER NOT NULL,
        ts      REAL NOT NULL,
        PRIMARY KEY (account, upd_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS callbacks (
        account           TEXT NOT NULL,
        callback_query_id TEXT NOT NULL,
        approval_id       TEXT NOT NULL DEFAULT '',
        verdict           TEXT NOT NULL DEFAULT '',
        ts                REAL NOT NULL,
        PRIMARY KEY (account, callback_query_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version    INTEGER PRIMARY KEY,
        applied_at REAL NOT NULL,
        checksum   TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS inbound_events (
        channel            TEXT NOT NULL,
        account            TEXT NOT NULL,
        external_event_id  TEXT NOT NULL,
        external_message_id TEXT,
        cursor             TEXT,
        payload_json       TEXT NOT NULL DEFAULT '{}',
        status             TEXT NOT NULL DEFAULT 'pending',
        created_at         REAL NOT NULL,
        updated_at         REAL NOT NULL,
        PRIMARY KEY (channel, account, external_event_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_inbound_pending"
    " ON inbound_events(status, created_at)",
    """
    CREATE TABLE IF NOT EXISTS outbound_deliveries (
        channel         TEXT NOT NULL,
        account         TEXT NOT NULL,
        destination     TEXT NOT NULL,
        muse_msg_id     TEXT,
        turn_id         TEXT,
        idempotency_key TEXT NOT NULL,
        chunk_index     INTEGER NOT NULL DEFAULT 0,
        status          TEXT NOT NULL DEFAULT 'pending',
        attempts        INTEGER NOT NULL DEFAULT 0,
        last_error      TEXT NOT NULL DEFAULT '',
        payload_text    TEXT NOT NULL DEFAULT '',
        payload_kind    TEXT NOT NULL DEFAULT 'text',
        media_path      TEXT,
        media_name      TEXT,
        receipt_id      TEXT,
        created_at      REAL NOT NULL,
        updated_at      REAL NOT NULL,
        PRIMARY KEY (channel, account, destination, idempotency_key, chunk_index)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_outbound_pending"
    " ON outbound_deliveries(status, created_at)",
)
SCHEMA_CHECKSUM = hashlib.sha256("\n".join(SCHEMA_STATEMENTS).encode("utf-8")).hexdigest()

DEFAULT_APPROVAL_TTL_SEC = 900
ISSUED_APPROVAL_STATUSES = frozenset(("pending", "approved", "denied", "expired", "revoked"))
ISSUED_APPROVALS_MIGRATION_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS issued_approvals (
        approval_id          TEXT PRIMARY KEY,
        account              TEXT NOT NULL,
        channel              TEXT NOT NULL DEFAULT 'telegram',
        bot_id               INTEGER,
        chat_id              INTEGER NOT NULL,
        thread_id            INTEGER,
        card_message_id      INTEGER,
        payload_hash         TEXT,
        status               TEXT NOT NULL DEFAULT 'pending',
        created_at           REAL NOT NULL,
        expires_at           REAL NOT NULL,
        consumed_callback_id TEXT,
        consumed_at          REAL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_issued_approvals_account_status"
    " ON issued_approvals(account, status, expires_at)",
)
NATIVE_APPROVAL_REQUESTS_MIGRATION_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS approval_requests (
        account             TEXT NOT NULL,
        channel             TEXT NOT NULL DEFAULT 'telegram',
        turn_id             TEXT,
        session_id          TEXT,
        native_approval_id  TEXT NOT NULL,
        request_hash        TEXT NOT NULL,
        sanitized_summary   TEXT NOT NULL DEFAULT '',
        is_sensitive_payment INTEGER NOT NULL DEFAULT 0,
        state               TEXT NOT NULL DEFAULT 'WAITING_APPROVAL',
        expires_at          REAL,
        card_chat_id        TEXT,
        card_thread_id      INTEGER,
        card_message_id     INTEGER,
        callback_token_hash TEXT NOT NULL,
        decision            TEXT,
        decided_by          TEXT,
        decided_at          REAL,
        dispatch_state      TEXT NOT NULL DEFAULT 'pending',
        attempts            INTEGER NOT NULL DEFAULT 0,
        last_error          TEXT NOT NULL DEFAULT '',
        created_at          REAL NOT NULL,
        updated_at          REAL NOT NULL,
        PRIMARY KEY (account, native_approval_id),
        UNIQUE (callback_token_hash)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_approval_requests_account_state"
    " ON approval_requests(account, state, expires_at)",
)


@dataclass(frozen=True)
class ApprovalConsumeResult:
    """Outcome of an atomic bound-approval callback consumption attempt."""

    accepted: bool
    first_claim: bool
    reason: str
    status: str
    approval: dict[str, Any] | None = None
OUTBOUND_STATUSES = frozenset(status.value for status in DeliveryStatus)
INBOUND_STATUSES = frozenset(status.value for status in InboundEventStatus)

OPEN_STATUSES = ("submitting", "submitted", "resumed", "unknown", "running")
ACTIVE_STATUSES = ("submitting", "submitted", "resumed", "running")

DEFAULT_RETENTION_DAYS = 30
DEFAULT_MAINTENANCE_INTERVAL_SEC = 3600.0
DEFAULT_PRUNE_BATCH_LIMIT = 5000

CALLBACK_MAX_ATTEMPTS = 4  # initial dispatch plus at most three retries
CALLBACK_RETRY_BASE = 300
CALLBACK_CLAIM_LEASE = 1800  # spans a normal cold wake; stale writers are fenced
CALLBACK_NOTICE_LEASE = 300
# A held turn is waiting for its seq floor. Bound both dimensions: one 4 MiB
# NDJSON event must not allow an unbounded snapshot/flood to exhaust the host.
MAX_HELD_EVENTS_PER_TURN = 2048
MAX_HELD_BYTES_PER_TURN = 16 * 1024 * 1024


def approval_dedup_id(callback_query_id: str, attempt: int) -> int:
    """Keep the v3.1.7 negative turn key; real Telegram message ids are positive."""
    h = uuid.uuid5(uuid.NAMESPACE_URL, f"approval:{callback_query_id}:{attempt}").int
    return -((h % 2_000_000_000) + 1)


class StaleCallbackClaim(Exception):
    """An expired dispatcher was superseded before it could create a turn."""


class LegacyIdCollision(Exception):
    """Two different external IDs produced the same legacy integer projection."""


def _harden_db_directory(parent: Path) -> None:
    """Create DB parent dir at 0700; on existing dirs strip world bits while preserving operator group access."""
    existed = parent.exists()
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        if not existed:
            parent.chmod(0o700)
        else:
            mode = stat.S_IMODE(parent.stat().st_mode)
            if mode & 0o007:
                parent.chmod(mode & ~0o007)
    except OSError:
        pass


def _ensure_private_database_file(path: str) -> None:
    existed = os.path.exists(path)
    parent = Path(path).parent
    default_mode = 0o600
    try:
        if not existed and (stat.S_IMODE(parent.stat().st_mode) & 0o020):
            # Parent dir explicitly grants group-write (shared cross-UID ledger): create 0660
            default_mode = 0o660
    except OSError:
        pass
    fd = os.open(path, os.O_CREAT | os.O_RDWR, default_mode)
    os.close(fd)
    try:
        if not existed:
            os.chmod(path, default_mode)
        else:
            mode = stat.S_IMODE(os.stat(path).st_mode)
            if mode & 0o007:
                os.chmod(path, mode & ~0o007)
    except OSError:
        # Windows does not expose POSIX mode bits.
        pass


def submit_outcome(state: str | None, status: str | None) -> str:
    """Require positive evidence for retry; contradictions never justify replay."""
    delivered = status in ("submitted", "running", "resumed", "finished", "empty")
    if state == "unknown" or status == "unknown" or (state == "rejected" and delivered):
        return "unknown"
    if state == "acked" or delivered:
        return "acked"
    if state == "rejected":
        return "rejected"
    return "unknown" if status == "failed" else "pending"


class TaskStore:
    """SQLite ledger for turns, the events seen for them, and subscription gaps."""

    def __init__(
        self,
        path: str | Path,
        *,
        retention_days: int | None = None,
        maintenance_interval_sec: float = DEFAULT_MAINTENANCE_INTERVAL_SEC,
    ) -> None:
        self.path = str(path)
        if retention_days is not None:
            self.retention_days = int(retention_days)
        else:
            raw_env = os.environ.get("MUSE_LEDGER_RETENTION_DAYS")
            if raw_env is not None and raw_env.strip() != "":
                try:
                    self.retention_days = int(raw_env.strip())
                except ValueError:
                    log.warning(
                        "Invalid MUSE_LEDGER_RETENTION_DAYS=%r; falling back to %d",
                        raw_env,
                        DEFAULT_RETENTION_DAYS,
                    )
                    self.retention_days = DEFAULT_RETENTION_DAYS
            else:
                self.retention_days = DEFAULT_RETENTION_DAYS
        self._maintenance_interval_sec = max(0.0, float(maintenance_interval_sec))
        self._last_maintenance_mono = time.monotonic()
        if self.path != ":memory:":
            _harden_db_directory(Path(self.path).parent)
        self._lock = threading.Lock()
        if self.path != ":memory:":
            _ensure_private_database_file(self.path)
        self._db = sqlite3.connect(self.path, timeout=15.0, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        try:
            with self._lock:
                self._db.execute("PRAGMA busy_timeout = 15000")
                if self.path != ":memory:":
                    for attempt in range(8):
                        try:
                            self._db.execute("PRAGMA journal_mode = WAL")
                            self._db.execute("PRAGMA synchronous = NORMAL")
                            break
                        except sqlite3.OperationalError as exc:
                            if attempt < 7 and ("locked" in str(exc).lower() or "busy" in str(exc).lower()):
                                time.sleep(0.05 * (attempt + 1))
                                continue
                            raise
                # DDL, column inspection, version stamping and migration metadata
                # commit atomically.  A failed upgrade leaves the old DB intact.
                self._db.execute("BEGIN IMMEDIATE")
                try:
                    self._migrate()
                    self._db.commit()
                except Exception:
                    self._db.rollback()
                    raise
        except Exception:
            self._db.close()
            raise

    def _migrate(self) -> None:
        """Upgrade an unversioned Telegram ledger to the channel-aware schema."""
        version = int(self._db.execute("PRAGMA user_version").fetchone()[0])
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"ledger schema version {version} is newer than supported {SCHEMA_VERSION}"
            )
        if version == SCHEMA_VERSION:
            self._verify_schema()
            self._ensure_issued_approvals_table()
            self._ensure_native_approval_requests_table()
            return

        for statement in SCHEMA_STATEMENTS:
            self._db.execute(statement)

        cols = {row[1] for row in self._db.execute("PRAGMA table_info(turns)")}
        for col, decl in (
            ("task_id", "TEXT"),
            ("channel", "TEXT NOT NULL DEFAULT 'telegram'"),
            ("external_chat_id", "TEXT"),
            ("external_message_id", "TEXT"),
        ):
            if col not in cols:
                self._db.execute(f"ALTER TABLE turns ADD COLUMN {col} {decl}")
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS idx_turns_dedup"
            " ON turns(account, chat_id, user_tg_msg_id)"
        )
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS idx_turns_external"
            " ON turns(channel, account, external_chat_id, external_message_id)"
        )
        ocols = {row[1] for row in self._db.execute("PRAGMA table_info(outbound_deliveries)")}
        if "payload_text" not in ocols:
            self._db.execute(
                "ALTER TABLE outbound_deliveries ADD COLUMN"
                " payload_text TEXT NOT NULL DEFAULT ''"
            )
        if "receipt_id" not in ocols:
            self._db.execute("ALTER TABLE outbound_deliveries ADD COLUMN receipt_id TEXT")
        for col, decl in (
            ("payload_kind", "TEXT NOT NULL DEFAULT 'text'"),
            ("media_path", "TEXT"),
            ("media_name", "TEXT"),
        ):
            if col not in ocols:
                self._db.execute(f"ALTER TABLE outbound_deliveries ADD COLUMN {col} {decl}")

        rcols = {row[1] for row in self._db.execute("PRAGMA table_info(turn_replies)")}
        if "sent_chars" not in rcols:
            self._db.execute(
                "ALTER TABLE turn_replies ADD COLUMN sent_chars INTEGER NOT NULL DEFAULT 0"
            )
        if "sent_prefix" not in rcols:
            self._db.execute(
                "ALTER TABLE turn_replies ADD COLUMN sent_prefix TEXT NOT NULL DEFAULT ''"
            )
        self._db.execute(
            "INSERT OR IGNORE INTO channel_turn_replies"
            " (channel, account, turn_id, muse_msg_id, text, done, sent_chars,"
            " sent_prefix, updated_at)"
            " SELECT t.channel, r.account, r.turn_id, r.muse_msg_id, r.text, r.done,"
            " r.sent_chars, r.sent_prefix, r.updated_at"
            " FROM turn_replies r JOIN turns t ON t.turn_id=r.turn_id"
            " WHERE t.channel <> 'telegram'"
        )
        self._db.execute(
            "INSERT OR IGNORE INTO channel_delivered_messages"
            " (channel, account, muse_msg_id, turn_id, ts)"
            " SELECT t.channel, d.account, d.muse_msg_id, d.turn_id, d.ts"
            " FROM delivered_messages d JOIN turns t ON t.turn_id=d.turn_id"
            " WHERE t.channel <> 'telegram'"
        )
        ccols = {row[1] for row in self._db.execute("PRAGMA table_info(callbacks)")}
        had_next_check = "next_check" in ccols
        for col, decl in (
            ("submitted", "INTEGER NOT NULL DEFAULT 0"),
            ("chat_id", "INTEGER"),
            ("thread_id", "INTEGER"),
            ("msg_id", "INTEGER"),
            ("actor", "TEXT NOT NULL DEFAULT ''"),
            ("attempt", "INTEGER NOT NULL DEFAULT 0"),
            ("next_check", "REAL NOT NULL DEFAULT 0"),
            ("claim", "TEXT"),
            ("notice_due", "REAL"),
            ("notice_attempt", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in ccols:
                self._db.execute(f"ALTER TABLE callbacks ADD COLUMN {col} {decl}")
        if not had_next_check:
            self._db.execute("UPDATE callbacks SET next_check = ts WHERE submitted = 0")
        self._db.execute("CREATE INDEX IF NOT EXISTS idx_callbacks_due"
                         " ON callbacks(submitted, next_check, ts)")
        self._db.execute("CREATE INDEX IF NOT EXISTS idx_callback_notices"
                         " ON callbacks(notice_due) WHERE notice_due IS NOT NULL")
        self._ensure_issued_approvals_table()
        self._ensure_native_approval_requests_table()

        recorded = self._db.execute(
            "SELECT checksum FROM schema_migrations WHERE version=?", (SCHEMA_VERSION,)
        ).fetchone()
        if recorded is not None and recorded["checksum"] != SCHEMA_CHECKSUM:
            raise RuntimeError("ledger schema checksum does not match this build")
        if recorded is None:
            self._db.execute(
                "INSERT INTO schema_migrations(version, applied_at, checksum)"
                " VALUES (?,?,?)",
                (SCHEMA_VERSION, time.time(), SCHEMA_CHECKSUM),
            )
        self._db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _ensure_issued_approvals_table(self) -> None:
        """Idempotently ensure the issued_approvals registry exists on v3+ ledgers."""
        for statement in ISSUED_APPROVALS_MIGRATION_STATEMENTS:
            self._db.execute(statement)

    def _ensure_native_approval_requests_table(self) -> None:
        """Idempotently ensure the native approval_requests table exists."""
        for statement in NATIVE_APPROVAL_REQUESTS_MIGRATION_STATEMENTS:
            self._db.execute(statement)

    # -- native Muse approval state machine (Phase 3) -----------------------
    def upsert_native_approval(
        self,
        *,
        account: str,
        native_approval_id: str,
        request_hash: str,
        sanitized_summary: str,
        channel: str = "telegram",
        turn_id: str | None = None,
        session_id: str | None = None,
        expires_at: float | None = None,
        is_sensitive_payment: bool = False,
        rotate_token: bool = False,
        now: float | None = None,
    ) -> tuple[dict[str, Any], bool, str | None]:
        """Insert a native approval request once; return ``(row, created, raw_token)``."""
        if not account or not native_approval_id or not request_hash:
            raise ValueError("account, native_approval_id, and request_hash are required")
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                existing = self._db.execute(
                    "SELECT * FROM approval_requests WHERE account=? AND native_approval_id=?",
                    (account, native_approval_id),
                ).fetchone()
                if existing is not None:
                    # Only rotate the opaque callback token when explicitly requested
                    # by the Telegram card dispatcher (rotate_token=True) and no card
                    # has been bound yet while still WAITING_APPROVAL. Passive sync
                    # callers (WeChat / idle snapshots) pass rotate_token=False so
                    # they can never overwrite an in-flight Telegram card token.
                    if (
                        rotate_token
                        and existing["state"] == STATE_WAITING_APPROVAL
                        and existing["card_message_id"] is None
                    ):
                        raw_token, token_hash = generate_callback_token()
                        self._db.execute(
                            "UPDATE approval_requests SET request_hash=?, sanitized_summary=?,"
                            " is_sensitive_payment=?, expires_at=?, callback_token_hash=?,"
                            " dispatch_state='card_pending', updated_at=?"
                            " WHERE account=? AND native_approval_id=?",
                            (
                                request_hash,
                                sanitized_summary[:1000],
                                1 if is_sensitive_payment else 0,
                                expires_at,
                                token_hash,
                                ts,
                                account,
                                native_approval_id,
                            ),
                        )
                        refreshed = self._db.execute(
                            "SELECT * FROM approval_requests WHERE account=? AND native_approval_id=?",
                            (account, native_approval_id),
                        ).fetchone()
                        self._db.commit()
                        return dict(refreshed), True, raw_token
                    self._db.commit()
                    return dict(existing), False, None
                raw_token, token_hash = generate_callback_token()
                self._db.execute(
                    "INSERT INTO approval_requests ("
                    "account, channel, turn_id, session_id, native_approval_id,"
                    " request_hash, sanitized_summary, is_sensitive_payment, state,"
                    " expires_at, callback_token_hash, dispatch_state, created_at, updated_at"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?,?,'card_pending',?,?)",
                    (
                        account,
                        channel,
                        turn_id,
                        session_id,
                        native_approval_id,
                        request_hash,
                        sanitized_summary[:1000],
                        1 if is_sensitive_payment else 0,
                        STATE_WAITING_APPROVAL,
                        expires_at,
                        token_hash,
                        ts,
                        ts,
                    ),
                )
                row = self._db.execute(
                    "SELECT * FROM approval_requests WHERE account=? AND native_approval_id=?",
                    (account, native_approval_id),
                ).fetchone()
                self._db.commit()
                return dict(row), True, raw_token
            except Exception:
                self._db.rollback()
                raise

    def bind_native_approval_card(
        self,
        account: str,
        native_approval_id: str,
        *,
        chat_id: int | str,
        thread_id: int | None,
        message_id: int,
        expected_callback_token_hash: str | None = None,
    ) -> bool:
        with self._lock, self._db:
            if expected_callback_token_hash is not None:
                cur = self._db.execute(
                    "UPDATE approval_requests SET card_chat_id=?, card_thread_id=?,"
                    " card_message_id=?, dispatch_state='card_sent', last_error='', updated_at=?"
                    " WHERE account=? AND native_approval_id=?"
                    " AND callback_token_hash=? AND card_message_id IS NULL",
                    (
                        str(chat_id),
                        thread_id,
                        int(message_id),
                        time.time(),
                        account,
                        native_approval_id,
                        expected_callback_token_hash,
                    ),
                )
            else:
                cur = self._db.execute(
                    "UPDATE approval_requests SET card_chat_id=?, card_thread_id=?,"
                    " card_message_id=?, dispatch_state='card_sent', last_error='', updated_at=?"
                    " WHERE account=? AND native_approval_id=?",
                    (str(chat_id), thread_id, int(message_id), time.time(), account, native_approval_id),
                )
            return cur.rowcount == 1

    def record_native_approval_card_failure(
        self,
        account: str,
        native_approval_id: str,
        error: str,
    ) -> bool:
        """Record a card-send error while keeping card_message_id NULL for retry."""
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE approval_requests SET dispatch_state='card_failed', last_error=?, updated_at=?"
                " WHERE account=? AND native_approval_id=? AND card_message_id IS NULL",
                (str(error or "")[:500], time.time(), account, native_approval_id),
            )
            return cur.rowcount == 1

    def get_native_approval(
        self, account: str, native_approval_id: str
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM approval_requests WHERE account=? AND native_approval_id=?",
                (account, native_approval_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_pending_native_approvals(
        self, account: str, *, now: float | None = None
    ) -> list[dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM approval_requests WHERE account=? AND state IN (?, ?)"
                " AND (expires_at IS NULL OR expires_at > ?)"
                " ORDER BY created_at ASC",
                (account, STATE_WAITING_APPROVAL, STATE_APPROVAL_SUBMITTING, ts),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_undispatched_native_approvals(
        self,
        account: str,
        *,
        exclude_channel: str | None = None,
        retry_cooldown_sec: float = 30.0,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """List WAITING_APPROVAL rows that have not yet been bound to a Telegram inline card."""
        ts = time.time() if now is None else float(now)
        retry_before = ts - max(0.0, float(retry_cooldown_sec))
        sql = (
            "SELECT * FROM approval_requests WHERE account=? AND state=?"
            " AND card_message_id IS NULL"
            " AND (dispatch_state = 'card_pending' OR (dispatch_state = 'card_failed' AND updated_at <= ?))"
            " AND (expires_at IS NULL OR expires_at > ?)"
        )
        args: list[Any] = [account, STATE_WAITING_APPROVAL, retry_before, ts]
        if exclude_channel is not None:
            sql += " AND channel != ?"
            args.append(exclude_channel)
        sql += " ORDER BY created_at ASC LIMIT 20"
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def list_stale_native_approval_cards(self, account: str) -> list[dict[str, Any]]:
        """List terminal native approvals whose Telegram inline card has not been updated/closed yet."""
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM approval_requests WHERE account=?"
                " AND card_chat_id IS NOT NULL AND card_message_id IS NOT NULL"
                " AND state IN (?, ?, ?)"
                " AND COALESCE(dispatch_state, '') != 'card_closed'"
                " ORDER BY updated_at ASC LIMIT 20",
                (
                    account,
                    STATE_APPROVAL_CONFIRMED,
                    STATE_APPROVAL_DENIED,
                    STATE_APPROVAL_EXPIRED,
                ),
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_native_approval_card_closed(
        self, account: str, native_approval_id: str
    ) -> bool:
        """Mark a resolved approval's Telegram card as edited/buttons cleared."""
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE approval_requests SET dispatch_state='card_closed', updated_at=?"
                " WHERE account=? AND native_approval_id=?",
                (time.time(), account, native_approval_id),
            )
            return cur.rowcount == 1

    def claim_native_approval_decision_by_id(
        self,
        *,
        account: str,
        native_approval_id: str,
        decision: str,
        actor_id: int | str,
        now: float | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """Atomically claim a pending approval by (account, native_approval_id) for non-card channels (e.g. WeChat)."""
        if decision not in ALLOWED_NATIVE_DECISIONS:
            return None, "invalid_decision"
        if not native_approval_id:
            return None, "not_found"
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT * FROM approval_requests WHERE account=? AND native_approval_id=?",
                    (account, native_approval_id),
                ).fetchone()
                if row is None:
                    self._db.commit()
                    return None, "not_found"
                rec = dict(row)
                if rec.get("is_sensitive_payment") and decision == "allow_once":
                    self._db.commit()
                    return rec, "payment_allow_blocked"
                state = rec.get("state")
                if state != STATE_WAITING_APPROVAL:
                    self._db.commit()
                    return rec, f"already_{str(state).lower()}"
                expires_at = rec.get("expires_at")
                if expires_at is not None and ts >= float(expires_at):
                    self._db.execute(
                        "UPDATE approval_requests SET state=?, updated_at=?"
                        " WHERE account=? AND native_approval_id=? AND state=?",
                        (
                            STATE_APPROVAL_EXPIRED,
                            ts,
                            account,
                            native_approval_id,
                            STATE_WAITING_APPROVAL,
                        ),
                    )
                    rec["state"] = STATE_APPROVAL_EXPIRED
                    self._db.commit()
                    return rec, "expired"
                cur = self._db.execute(
                    "UPDATE approval_requests SET state=?, decision=?, decided_by=?,"
                    " decided_at=?, dispatch_state='submitting', attempts=attempts+1, updated_at=?"
                    " WHERE account=? AND native_approval_id=? AND state=?",
                    (
                        STATE_APPROVAL_SUBMITTING,
                        decision,
                        str(actor_id),
                        ts,
                        ts,
                        account,
                        native_approval_id,
                        STATE_WAITING_APPROVAL,
                    ),
                )
                if cur.rowcount != 1:
                    self._db.commit()
                    return rec, "conflict"
                updated = self._db.execute(
                    "SELECT * FROM approval_requests WHERE account=? AND native_approval_id=?",
                    (account, native_approval_id),
                ).fetchone()
                self._db.commit()
                return dict(updated), "claimed"
            except Exception:
                self._db.rollback()
                raise

    def claim_native_approval_decision(
        self,
        *,
        account: str,
        callback_token: str,
        chat_id: int | str,
        thread_id: int | None,
        message_id: int | None,
        decision: str,
        actor_id: int | str,
        now: float | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """Atomically validate card/token/TTL and transition WAITING -> SUBMITTING.

        Never allows duplicate submission, cross-account/cross-card replay, or
        inline Allow on payment/checkout approvals.
        """
        if decision not in ALLOWED_NATIVE_DECISIONS:
            return None, "invalid_decision"
        if not callback_token:
            return None, "missing_token"
        token_hash = hash_callback_token(callback_token)
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT * FROM approval_requests WHERE account=? AND callback_token_hash=?",
                    (account, token_hash),
                ).fetchone()
                if row is None:
                    self._db.commit()
                    return None, "not_found"
                rec = dict(row)
                if rec.get("card_chat_id") is None or str(rec["card_chat_id"]) != str(chat_id):
                    self._db.commit()
                    return rec, "chat_mismatch"
                if rec.get("card_thread_id") != thread_id:
                    self._db.commit()
                    return rec, "thread_mismatch"
                if rec.get("card_message_id") is None or message_id != rec["card_message_id"]:
                    self._db.commit()
                    return rec, "message_mismatch"
                if rec.get("is_sensitive_payment") and decision == "allow_once":
                    self._db.commit()
                    return rec, "payment_allow_blocked"
                state = rec.get("state")
                if state != STATE_WAITING_APPROVAL:
                    self._db.commit()
                    return rec, f"already_{str(state).lower()}"
                expires_at = rec.get("expires_at")
                if expires_at is not None and ts >= float(expires_at):
                    self._db.execute(
                        "UPDATE approval_requests SET state=?, updated_at=?"
                        " WHERE account=? AND native_approval_id=? AND state=?",
                        (
                            STATE_APPROVAL_EXPIRED,
                            ts,
                            account,
                            rec["native_approval_id"],
                            STATE_WAITING_APPROVAL,
                        ),
                    )
                    rec["state"] = STATE_APPROVAL_EXPIRED
                    self._db.commit()
                    return rec, "expired"

                cur = self._db.execute(
                    "UPDATE approval_requests SET state=?, decision=?, decided_by=?,"
                    " decided_at=?, dispatch_state='submitting', attempts=attempts+1, updated_at=?"
                    " WHERE account=? AND native_approval_id=? AND state=?",
                    (
                        STATE_APPROVAL_SUBMITTING,
                        decision,
                        str(actor_id),
                        ts,
                        ts,
                        account,
                        rec["native_approval_id"],
                        STATE_WAITING_APPROVAL,
                    ),
                )
                if cur.rowcount != 1:
                    self._db.commit()
                    return rec, "race_lost"
                updated = self._db.execute(
                    "SELECT * FROM approval_requests WHERE account=? AND native_approval_id=?",
                    (account, rec["native_approval_id"]),
                ).fetchone()
                self._db.commit()
                return dict(updated), "claimed"
            except Exception:
                self._db.rollback()
                raise

    def finalize_native_approval_decision(
        self,
        account: str,
        native_approval_id: str,
        *,
        outcome: str,
        remote_status: str = "",
        error: str = "",
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Record server confirmation or ambiguous outcome after decision submit.

        ``outcome='unknown'`` transitions to ``APPROVAL_UNKNOWN`` and is never
        auto-retried.
        """
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT * FROM approval_requests WHERE account=? AND native_approval_id=?",
                    (account, native_approval_id),
                ).fetchone()
                if row is None:
                    self._db.commit()
                    return None
                rec = dict(row)
                decision = rec.get("decision") or ""
                norm_out = str(outcome or "").lower()
                norm_remote = str(remote_status or "").lower()
                if norm_out == "accepted":
                    if decision == "allow_once" and norm_remote in ("approved", "allowed"):
                        next_state = STATE_APPROVAL_CONFIRMED
                        dispatch_state = "confirmed"
                    elif decision == "deny_once" and norm_remote in ("denied", "rejected"):
                        next_state = STATE_APPROVAL_DENIED
                        dispatch_state = "confirmed"
                    elif norm_remote in ("expired", "cancelled", "canceled"):
                        next_state = STATE_APPROVAL_EXPIRED
                        dispatch_state = "expired"
                    else:
                        # Never assume confirmed without an explicit matching server terminal status.
                        next_state = STATE_APPROVAL_UNKNOWN
                        dispatch_state = "unconfirmed"
                elif norm_out == "expired" or norm_remote in ("expired", "cancelled", "canceled"):
                    next_state = STATE_APPROVAL_EXPIRED
                    dispatch_state = "expired"
                elif norm_out == "rejected":
                    if norm_remote in ("approved", "allowed"):
                        next_state = STATE_APPROVAL_CONFIRMED
                        dispatch_state = "already_confirmed"
                    elif norm_remote in ("denied", "rejected"):
                        next_state = STATE_APPROVAL_DENIED
                        dispatch_state = "rejected"
                    else:
                        next_state = STATE_APPROVAL_UNKNOWN
                        dispatch_state = "rejected"
                else:
                    next_state = STATE_APPROVAL_UNKNOWN
                    dispatch_state = "unknown"

                self._db.execute(
                    "UPDATE approval_requests SET state=?, dispatch_state=?, last_error=?, updated_at=?"
                    " WHERE account=? AND native_approval_id=?",
                    (next_state, dispatch_state, str(error or "")[:500], ts, account, native_approval_id),
                )
                updated = self._db.execute(
                    "SELECT * FROM approval_requests WHERE account=? AND native_approval_id=?",
                    (account, native_approval_id),
                ).fetchone()
                self._db.commit()
                return dict(updated) if updated is not None else None
            except Exception:
                self._db.rollback()
                raise

    def rollback_native_approval_submission(
        self,
        account: str,
        native_approval_id: str,
        *,
        error: str = "",
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Revert APPROVAL_SUBMITTING back to WAITING_APPROVAL on pre-network local failures.

        Never reverts terminal or non-submitting states.
        """
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT * FROM approval_requests WHERE account=? AND native_approval_id=?",
                    (account, native_approval_id),
                ).fetchone()
                if row is None or row["state"] != STATE_APPROVAL_SUBMITTING:
                    self._db.commit()
                    return dict(row) if row is not None else None
                restored_dispatch = (
                    "card_sent" if row["card_message_id"] is not None else "card_pending"
                )
                self._db.execute(
                    "UPDATE approval_requests"
                    " SET state=?, decision=NULL, decided_by=NULL, decided_at=NULL,"
                    " dispatch_state=?, last_error=?, updated_at=?"
                    " WHERE account=? AND native_approval_id=? AND state=?",
                    (
                        STATE_WAITING_APPROVAL,
                        restored_dispatch,
                        str(error or "")[:500],
                        ts,
                        account,
                        native_approval_id,
                        STATE_APPROVAL_SUBMITTING,
                    ),
                )
                updated = self._db.execute(
                    "SELECT * FROM approval_requests WHERE account=? AND native_approval_id=?",
                    (account, native_approval_id),
                ).fetchone()
                self._db.commit()
                return dict(updated) if updated is not None else None
            except Exception:
                self._db.rollback()
                raise

    def recover_stuck_native_approvals(
        self,
        account: str | None = None,
        *,
        stale_sec: float = 120.0,
        now: float | None = None,
    ) -> int:
        """Recover APPROVAL_SUBMITTING rows orphaned by a crash so /sleep cannot deadlock forever."""
        ts = time.time() if now is None else float(now)
        cutoff = ts - max(10.0, float(stale_sec))
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if account is not None:
                    cur = self._db.execute(
                        "UPDATE approval_requests SET state=?, dispatch_state='recovered_unknown',"
                        " last_error='submit_interrupted', updated_at=?"
                        " WHERE account=? AND state=? AND updated_at <= ?",
                        (STATE_APPROVAL_UNKNOWN, ts, account, STATE_APPROVAL_SUBMITTING, cutoff),
                    )
                else:
                    cur = self._db.execute(
                        "UPDATE approval_requests SET state=?, dispatch_state='recovered_unknown',"
                        " last_error='submit_interrupted', updated_at=?"
                        " WHERE state=? AND updated_at <= ?",
                        (STATE_APPROVAL_UNKNOWN, ts, STATE_APPROVAL_SUBMITTING, cutoff),
                    )
                self._db.commit()
                return int(cur.rowcount or 0)
            except Exception:
                self._db.rollback()
                raise

    def sync_native_approval_snapshot(
        self,
        account: str,
        pending_ids: Iterable[str],
        recent_statuses: dict[str, str] | None = None,
        *,
        now: float | None = None,
    ) -> list[str]:
        """Reconcile externally resolved approvals (e.g. decided in Muse App/Web)."""
        self.recover_stuck_native_approvals(account, now=now)
        active = set(pending_ids)
        recent = recent_statuses or {}
        ts = time.time() if now is None else float(now)
        resolved: list[str] = []
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                rows = self._db.execute(
                    "SELECT native_approval_id, state FROM approval_requests"
                    " WHERE account=? AND state IN (?, ?)",
                    (account, STATE_WAITING_APPROVAL, STATE_APPROVAL_UNKNOWN),
                ).fetchall()
                for row in rows:
                    aid = row["native_approval_id"]
                    if aid in active:
                        continue
                    rstat = str(recent.get(aid, "")).lower()
                    if rstat in ("approved", "allowed"):
                        target_state = STATE_APPROVAL_CONFIRMED
                    elif rstat in ("denied", "rejected"):
                        target_state = STATE_APPROVAL_DENIED
                    else:
                        target_state = STATE_APPROVAL_EXPIRED
                    self._db.execute(
                        "UPDATE approval_requests SET state=?, dispatch_state='external_sync', updated_at=?"
                        " WHERE account=? AND native_approval_id=?",
                        (target_state, ts, account, aid),
                    )
                    resolved.append(aid)
                self._db.commit()
                return resolved
            except Exception:
                self._db.rollback()
                raise

    def _verify_schema(self) -> None:
        recorded = self._db.execute(
            "SELECT checksum FROM schema_migrations WHERE version=?", (SCHEMA_VERSION,)
        ).fetchone()
        if recorded is None or recorded["checksum"] != SCHEMA_CHECKSUM:
            raise RuntimeError("ledger schema checksum does not match this build")
        required = {
            "turns": {"channel", "external_chat_id", "external_message_id"},
            "turn_replies": {"sent_chars", "sent_prefix"},
            "channel_turn_replies": {"channel", "sent_prefix"},
            "channel_delivered_messages": {"channel", "turn_id"},
            "callbacks": {"submitted", "claim", "notice_due"},
            "inbound_events": {"payload_json", "status"},
            "outbound_deliveries": {
                "idempotency_key", "chunk_index", "status", "payload_text", "receipt_id",
                "payload_kind", "media_path", "media_name",
            },
        }
        for table, columns in required.items():
            present = {
                row["name"] for row in self._db.execute(f"PRAGMA table_info({table})")
            }
            if not columns.issubset(present):
                raise RuntimeError(f"ledger table {table} is missing required columns")

    # -- writes -------------------------------------------------------------
    def create_turn(
        self,
        *,
        account: str,
        session_id: str | None,
        session_key: str,
        chat_id: int,
        thread_id: int | None,
        user_tg_msg_id: int | None,
        callback_claim: tuple[str, str] | None = None,
    ) -> str:
        turn_id = uuid.uuid4().hex
        now = time.time()
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            if callback_claim is not None:
                # Fence check and turn insertion must be one write transaction,
                # even when another process recovers an expired pre-turn lease.
                live = self._db.execute(
                    "SELECT 1 FROM callbacks WHERE account=? AND callback_query_id=?"
                    " AND submitted=0 AND claim=?", (account, *callback_claim),
                ).fetchone()
                if not live:
                    raise StaleCallbackClaim()
            collision = self._db.execute(
                "SELECT 1 FROM turns WHERE account=? AND chat_id=? AND user_tg_msg_id=?"
                " AND channel!='telegram' LIMIT 1",
                (account, chat_id, user_tg_msg_id),
            ).fetchone()
            if collision is not None:
                raise LegacyIdCollision(
                    "legacy integer projection collision; use full external IDs"
                )
            self._db.execute(
                "INSERT INTO turns (turn_id, account, session_id, session_key, chat_id,"
                " thread_id, user_tg_msg_id, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (turn_id, account, session_id, session_key, chat_id, thread_id,
                 user_tg_msg_id, now, now),
            )
        return turn_id

    def create_channel_turn(
        self,
        *,
        channel: str,
        account: str,
        session_id: str | None,
        session_key: str,
        external_chat_id: str,
        external_message_id: str,
        external_thread_id: str | None = None,
        callback_claim: tuple[str, str] | None = None,
    ) -> str:
        """Create a turn and its Telegram-compatible projection atomically.

        The full ``(channel, account, external_chat_id, external_message_id)``
        key is authoritative and idempotent.  Legacy integer columns are only a
        projection; a detected projection collision fails closed instead of
        allowing ``turn_by_user_msg`` to confuse two external messages.
        """
        for name, value in (
            ("channel", channel), ("account", account),
            ("external_chat_id", external_chat_id),
            ("external_message_id", external_message_id),
        ):
            if not isinstance(value, str) or not value:
                raise ValueError(f"{name} must be a non-empty string")
        chat_projection = legacy_int_id(channel, external_chat_id)
        message_projection = legacy_int_id(channel, external_message_id)
        thread_projection = legacy_int_id(channel, external_thread_id)
        assert chat_projection is not None and message_projection is not None
        now = time.time()
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            existing = self._db.execute(
                "SELECT turn_id FROM turns WHERE channel=? AND account=?"
                " AND external_chat_id=? AND external_message_id=?"
                " ORDER BY created_at DESC LIMIT 1",
                (channel, account, external_chat_id, external_message_id),
            ).fetchone()
            if existing:
                return existing["turn_id"]

            projected = self._db.execute(
                "SELECT channel, external_chat_id, external_message_id FROM turns"
                " WHERE account=? AND chat_id=? AND user_tg_msg_id=?",
                (account, chat_projection, message_projection),
            ).fetchall()
            if any(
                row["channel"] != channel
                or row["external_chat_id"] != external_chat_id
                or row["external_message_id"] != external_message_id
                for row in projected
            ):
                raise LegacyIdCollision(
                    "legacy integer projection collision; use full external IDs"
                )

            if callback_claim is not None:
                live = self._db.execute(
                    "SELECT 1 FROM callbacks WHERE account=? AND callback_query_id=?"
                    " AND submitted=0 AND claim=?", (account, *callback_claim),
                ).fetchone()
                if not live:
                    raise StaleCallbackClaim()
            turn_id = uuid.uuid4().hex
            self._db.execute(
                "INSERT INTO turns (turn_id, account, channel, external_chat_id,"
                " external_message_id, session_id, session_key, chat_id, thread_id,"
                " user_tg_msg_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (turn_id, account, channel, external_chat_id, external_message_id,
                 session_id, session_key, chat_projection, thread_projection,
                 message_projection, now, now),
            )
        return turn_id

    def update(self, turn_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{key} = ?" for key in fields)
        with self._lock, self._db:
            self._db.execute(
                f"UPDATE turns SET {cols} WHERE turn_id = ?", (*fields.values(), turn_id)
            )

    def event(self, turn_id: str, kind: str, detail: Any = "") -> None:
        if not isinstance(detail, str):
            detail = json.dumps(detail, ensure_ascii=False, default=str)[:2000]
        now = time.time()
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO turn_events (turn_id, ts, kind, detail) VALUES (?,?,?,?)",
                (turn_id, now, kind, detail[:2000]),
            )
            self._db.execute(
                "UPDATE turns SET last_event_at = ?, updated_at = ? WHERE turn_id = ?",
                (now, now, turn_id),
            )

    def was_delivered(
        self, account: str, muse_msg_id: str, *, channel: str = "telegram"
    ) -> bool:
        table = "delivered_messages" if channel == "telegram" else "channel_delivered_messages"
        channel_filter = "" if channel == "telegram" else " AND channel=?"
        args = (account, muse_msg_id) if channel == "telegram" else (account, muse_msg_id, channel)
        with self._lock:
            row = self._db.execute(
                f"SELECT 1 FROM {table} WHERE account=? AND muse_msg_id=?"
                f"{channel_filter}",
                args,
            ).fetchone()
        return row is not None

    def note_delivered(
        self, account: str, muse_msg_id: str, turn_id: str, *, channel: str = "telegram"
    ) -> bool:
        """Record a message as delivered, after the send actually returned."""
        with self._lock:
            try:
                with self._db:
                    if channel == "telegram":
                        self._db.execute(
                            "INSERT INTO delivered_messages (account, muse_msg_id, turn_id, ts)"
                            " VALUES (?,?,?,?)",
                            (account, muse_msg_id, turn_id, time.time()),
                        )
                    else:
                        self._db.execute(
                            "INSERT INTO channel_delivered_messages"
                            " (channel, account, muse_msg_id, turn_id, ts) VALUES (?,?,?,?,?)",
                            (channel, account, muse_msg_id, turn_id, time.time()),
                        )
                return True
            except sqlite3.IntegrityError:
                # The connection context rolls back duplicate-key and any other
                # failed write before a later BEGIN IMMEDIATE on this connection.
                return False

    def forget_delivery(
        self, account: str, muse_msg_id: str, *, channel: str = "telegram"
    ) -> None:
        table = "delivered_messages" if channel == "telegram" else "channel_delivered_messages"
        channel_filter = "" if channel == "telegram" else " AND channel=?"
        args = (account, muse_msg_id) if channel == "telegram" else (account, muse_msg_id, channel)
        with self._lock, self._db:
            self._db.execute(
                f"DELETE FROM {table} WHERE account=? AND muse_msg_id=?{channel_filter}",
                args,
            )

    def gap_open(self, account: str, session_id: str | None, reason: str) -> int:
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT INTO subscription_gaps (account, session_id, started_at, reason)"
                " VALUES (?,?,?,?)",
                (account, session_id, time.time(), reason[:400]),
            )
            return int(cur.lastrowid)

    def gap_close(self, gap_id: int) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE subscription_gaps SET ended_at = ? WHERE id = ?", (time.time(), gap_id)
            )

    # -- retention & WAL maintenance ----------------------------------------
    def prune_expired(
        self,
        *,
        retention_days: int | None = None,
        now: float | None = None,
        batch_limit: int = DEFAULT_PRUNE_BATCH_LIMIT,
    ) -> dict[str, int]:
        """Delete expired terminal rows across all ledger tables without touching live state."""
        zero_counts = {
            "turn_events": 0,
            "turn_replies": 0,
            "channel_turn_replies": 0,
            "delivered_messages": 0,
            "channel_delivered_messages": 0,
            "inbound_events": 0,
            "callbacks": 0,
            "subscription_gaps": 0,
            "processed_updates": 0,
            "issued_approvals": 0,
            "outbound_deliveries": 0,
            "approval_requests": 0,
            "turns": 0,
        }
        days = self.retention_days if retention_days is None else int(retention_days)
        limit = int(batch_limit)
        if days <= 0 or limit <= 0:
            return zero_counts
        cutoff = (time.time() if now is None else float(now)) - (days * 86400.0)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                c_events = self._db.execute(
                    "DELETE FROM turn_events WHERE rowid IN ("
                    " SELECT rowid FROM turn_events"
                    " WHERE ts < ?"
                    " AND NOT EXISTS ("
                    "  SELECT 1 FROM turns t"
                    "  WHERE t.turn_id = turn_events.turn_id"
                    "  AND t.status IN ('submitting', 'submitted', 'resumed', 'unknown', 'running')"
                    " )"
                    " LIMIT ?"
                    ")",
                    (cutoff, limit),
                ).rowcount
                c_turn_replies = self._db.execute(
                    "DELETE FROM turn_replies WHERE rowid IN ("
                    " SELECT rowid FROM turn_replies"
                    " WHERE updated_at < ?"
                    " AND NOT EXISTS ("
                    "  SELECT 1 FROM turns t"
                    "  WHERE t.turn_id = turn_replies.turn_id"
                    "  AND t.status IN ('submitting', 'submitted', 'resumed', 'unknown', 'running')"
                    " )"
                    " LIMIT ?"
                    ")",
                    (cutoff, limit),
                ).rowcount
                c_channel_turn_replies = self._db.execute(
                    "DELETE FROM channel_turn_replies WHERE rowid IN ("
                    " SELECT rowid FROM channel_turn_replies"
                    " WHERE updated_at < ?"
                    " AND NOT EXISTS ("
                    "  SELECT 1 FROM turns t"
                    "  WHERE t.turn_id = channel_turn_replies.turn_id"
                    "  AND t.status IN ('submitting', 'submitted', 'resumed', 'unknown', 'running')"
                    " )"
                    " LIMIT ?"
                    ")",
                    (cutoff, limit),
                ).rowcount
                c_delivered = self._db.execute(
                    "DELETE FROM delivered_messages WHERE rowid IN ("
                    " SELECT rowid FROM delivered_messages"
                    " WHERE ts < ?"
                    " AND NOT EXISTS ("
                    "  SELECT 1 FROM turns t"
                    "  WHERE t.turn_id = delivered_messages.turn_id"
                    "  AND t.status IN ('submitting', 'submitted', 'resumed', 'unknown', 'running')"
                    " )"
                    " LIMIT ?"
                    ")",
                    (cutoff, limit),
                ).rowcount
                c_channel_delivered = self._db.execute(
                    "DELETE FROM channel_delivered_messages WHERE rowid IN ("
                    " SELECT rowid FROM channel_delivered_messages"
                    " WHERE ts < ?"
                    " AND NOT EXISTS ("
                    "  SELECT 1 FROM turns t"
                    "  WHERE t.turn_id = channel_delivered_messages.turn_id"
                    "  AND t.status IN ('submitting', 'submitted', 'resumed', 'unknown', 'running')"
                    " )"
                    " LIMIT ?"
                    ")",
                    (cutoff, limit),
                ).rowcount
                c_inbound = self._db.execute(
                    "DELETE FROM inbound_events WHERE rowid IN ("
                    " SELECT rowid FROM inbound_events"
                    " WHERE updated_at < ?"
                    " AND status NOT IN ('pending', 'processing')"
                    " LIMIT ?"
                    ")",
                    (cutoff, limit),
                ).rowcount
                c_callbacks = self._db.execute(
                    "DELETE FROM callbacks WHERE rowid IN ("
                    " SELECT rowid FROM callbacks"
                    " WHERE ts < ?"
                    " AND submitted != 0"
                    " AND notice_due IS NULL"
                    " LIMIT ?"
                    ")",
                    (cutoff, limit),
                ).rowcount
                c_gaps = self._db.execute(
                    "DELETE FROM subscription_gaps WHERE rowid IN ("
                    " SELECT rowid FROM subscription_gaps"
                    " WHERE ended_at IS NOT NULL"
                    " AND ended_at < ?"
                    " LIMIT ?"
                    ")",
                    (cutoff, limit),
                ).rowcount
                c_updates = self._db.execute(
                    "DELETE FROM processed_updates WHERE rowid IN ("
                    " SELECT rowid FROM processed_updates"
                    " WHERE ts < ?"
                    " LIMIT ?"
                    ")",
                    (cutoff, limit),
                ).rowcount
                c_issued = self._db.execute(
                    "DELETE FROM issued_approvals WHERE rowid IN ("
                    " SELECT rowid FROM issued_approvals"
                    " WHERE expires_at < ?"
                    " LIMIT ?"
                    ")",
                    (cutoff, limit),
                ).rowcount
                c_outbound = self._db.execute(
                    "DELETE FROM outbound_deliveries WHERE rowid IN ("
                    " SELECT rowid FROM outbound_deliveries"
                    " WHERE updated_at < ?"
                    " AND status NOT IN ('pending', 'pending_refresh')"
                    " LIMIT ?"
                    ")",
                    (cutoff, limit),
                ).rowcount
                c_approvals = self._db.execute(
                    "DELETE FROM approval_requests WHERE rowid IN ("
                    " SELECT rowid FROM approval_requests"
                    " WHERE updated_at < ?"
                    " AND state NOT IN ('WAITING_APPROVAL', 'APPROVAL_SUBMITTING')"
                    " AND ("
                    "  card_chat_id IS NULL"
                    "  OR card_message_id IS NULL"
                    "  OR COALESCE(dispatch_state, '') = 'card_closed'"
                    " )"
                    " LIMIT ?"
                    ")",
                    (cutoff, limit),
                ).rowcount
                c_turns = self._db.execute(
                    "DELETE FROM turns WHERE rowid IN ("
                    " SELECT rowid FROM turns"
                    " WHERE updated_at < ?"
                    " AND status NOT IN ('submitting', 'submitted', 'resumed', 'unknown', 'running')"
                    " AND NOT EXISTS ("
                    "  SELECT 1 FROM outbound_deliveries od"
                    "  WHERE od.turn_id = turns.turn_id"
                    "  AND od.status IN ('pending', 'pending_refresh')"
                    " )"
                    " AND NOT EXISTS ("
                    "  SELECT 1 FROM approval_requests ar"
                    "  WHERE ar.turn_id = turns.turn_id"
                    "  AND ("
                    "   ar.state IN ('WAITING_APPROVAL', 'APPROVAL_SUBMITTING')"
                    "   OR ("
                    "    ar.card_chat_id IS NOT NULL"
                    "    AND ar.card_message_id IS NOT NULL"
                    "    AND COALESCE(ar.dispatch_state, '') != 'card_closed'"
                    "   )"
                    "  )"
                    " )"
                    " LIMIT ?"
                    ")",
                    (cutoff, limit),
                ).rowcount
                self._db.commit()
            except Exception:
                self._db.rollback()
                raise
        return {
            "turn_events": max(0, int(c_events or 0)),
            "turn_replies": max(0, int(c_turn_replies or 0)),
            "channel_turn_replies": max(0, int(c_channel_turn_replies or 0)),
            "delivered_messages": max(0, int(c_delivered or 0)),
            "channel_delivered_messages": max(0, int(c_channel_delivered or 0)),
            "inbound_events": max(0, int(c_inbound or 0)),
            "callbacks": max(0, int(c_callbacks or 0)),
            "subscription_gaps": max(0, int(c_gaps or 0)),
            "processed_updates": max(0, int(c_updates or 0)),
            "issued_approvals": max(0, int(c_issued or 0)),
            "outbound_deliveries": max(0, int(c_outbound or 0)),
            "approval_requests": max(0, int(c_approvals or 0)),
            "turns": max(0, int(c_turns or 0)),
        }

    def checkpoint_wal(self, mode: str = "TRUNCATE") -> dict[str, Any]:
        """Run an allowlisted SQLite WAL checkpoint safely without raising on lock contention."""
        norm = str(mode or "").upper()
        if norm not in ("TRUNCATE", "PASSIVE", "FULL", "RESTART"):
            raise ValueError(f"unsupported WAL checkpoint mode: {mode!r}")
        if self.path == ":memory:":
            return {
                "ok": True,
                "skipped": True,
                "reason": "memory_db",
                "busy": 0,
                "log": 0,
                "checkpointed": 0,
            }
        try:
            with self._lock:
                if norm == "TRUNCATE":
                    row = self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                elif norm == "PASSIVE":
                    row = self._db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                elif norm == "FULL":
                    row = self._db.execute("PRAGMA wal_checkpoint(FULL)").fetchone()
                else:
                    row = self._db.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()
            busy = int(row[0]) if row is not None else 0
            log_frames = int(row[1]) if row is not None else 0
            checkpointed = int(row[2]) if row is not None else 0
            return {
                "ok": True,
                "skipped": False,
                "busy": busy,
                "log": log_frames,
                "checkpointed": checkpointed,
            }
        except sqlite3.OperationalError as exc:
            log.debug("WAL checkpoint (%s) skipped due to SQLite busy/error: %s", norm, exc)
            return {
                "ok": False,
                "skipped": False,
                "busy": 1,
                "log": 0,
                "checkpointed": 0,
                "error": str(exc),
            }

    def run_maintenance(
        self,
        *,
        force: bool = False,
        now: float | None = None,
        retention_days: int | None = None,
        batch_limit: int = DEFAULT_PRUNE_BATCH_LIMIT,
    ) -> dict[str, Any] | None:
        """Run throttled TTL pruning and WAL checkpointing safely."""
        with self._lock:
            mono_now = time.monotonic()
            if (
                not force
                and (mono_now - self._last_maintenance_mono) < self._maintenance_interval_sec
            ):
                return None
            self._last_maintenance_mono = mono_now
        try:
            pruned = self.prune_expired(
                retention_days=retention_days,
                now=now,
                batch_limit=batch_limit,
            )
        except sqlite3.OperationalError as exc:
            log.warning("Ledger retention prune skipped due to SQLite error: %s", exc)
            pruned = {
                "turn_events": 0,
                "turns": 0,
                "outbound_deliveries": 0,
                "approval_requests": 0,
                "error": str(exc),
            }
        checkpoint = self.checkpoint_wal("TRUNCATE")
        return {"pruned": pruned, "checkpoint": checkpoint}

    def _maybe_run_maintenance(self) -> None:
        try:
            self.run_maintenance(force=False)
        except Exception as exc:
            log.warning("Periodic ledger maintenance failed: %s", exc)

    def close(self) -> None:
        with self._lock:
            try:
                self._db.commit()
                self._db.close()
            except Exception:
                pass

    # -- reads --------------------------------------------------------------
    def get(self, turn_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM turns WHERE turn_id = ?", (turn_id,)).fetchone()
        return dict(row) if row else None

    def recover_turn_status(self, snapshot: dict[str, Any], status: str) -> bool:
        """Never overwrite a newer ACK/terminal transition using a startup snapshot."""
        with self._lock, self._db:
            return bool(self._db.execute(
                "UPDATE turns SET status=?, updated_at=? WHERE turn_id=?"
                " AND status IS ? AND submit_state IS ? AND updated_at=?",
                (status, time.time(), snapshot["turn_id"], snapshot["status"],
                 snapshot["submit_state"], snapshot["updated_at"]),
            ).rowcount)

    def turn_by_user_msg(
        self, account: str, chat_id: int, user_tg_msg_id: int
    ) -> dict[str, Any] | None:
        """Find a turn already created for this exact Telegram message.

        Telegram redelivers an update whose offset was never confirmed, which
        happens when the gateway dies between create_turn() and the offset
        watermark write. Without this lookup the same user message would be
        submitted to Muse twice and the user would get two answers.

        The key is (account, chat_id, message_id): message ids are only unique
        within a chat, and there is no time window — a redelivery after a long
        outage must still be recognised.
        """
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM turns WHERE account = ? AND channel = 'telegram'"
                " AND chat_id = ? AND user_tg_msg_id = ?"
                " ORDER BY created_at DESC LIMIT 1",
                (account, chat_id, user_tg_msg_id),
            ).fetchone()
        return dict(row) if row else None

    def turn_by_external_message(
        self, channel: str, account: str, external_chat_id: str,
        external_message_id: str,
    ) -> dict[str, Any] | None:
        """Find a turn by its authoritative channel-neutral external key."""
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM turns WHERE channel=? AND account=?"
                " AND external_chat_id=? AND external_message_id=?"
                " ORDER BY created_at DESC LIMIT 1",
                (channel, account, external_chat_id, external_message_id),
            ).fetchone()
        return dict(row) if row else None

    # -- durable inbound dedup ----------------------------------------------
    def was_processed(self, account: str, upd_id: int) -> bool:
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM processed_updates WHERE account = ? AND upd_id = ?",
                (account, upd_id),
            ).fetchone()
        return row is not None

    def note_processed(self, account: str, upd_id: int) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR IGNORE INTO processed_updates (account, upd_id, ts)"
                " VALUES (?,?,?)",
                (account, upd_id, time.time()),
            )

    # -- channel-neutral inbound journal -----------------------------------
    def record_inbound_event(
        self, *, channel: str, account: str, external_event_id: str,
        external_message_id: str | None = None, cursor: str | None = None,
        payload: Any = None, status: str | InboundEventStatus = InboundEventStatus.PENDING,
    ) -> bool:
        """Persist an inbound event before any side effect; duplicates are ignored.

        ``payload`` is serialized only to SQLite and is deliberately never
        included in logs or exception messages by this ledger.
        """
        for name, value in (
            ("channel", channel), ("account", account),
            ("external_event_id", external_event_id),
        ):
            if not isinstance(value, str) or not value:
                raise ValueError(f"{name} must be a non-empty string")
        status_value = status.value if isinstance(status, InboundEventStatus) else str(status)
        if status_value not in INBOUND_STATUSES:
            raise ValueError(f"invalid inbound status: {status_value}")
        payload_json = json.dumps(
            {} if payload is None else payload, ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), default=str,
        )
        now = time.time()
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO inbound_events (channel, account, external_event_id,"
                " external_message_id, cursor, payload_json, status, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (channel, account, external_event_id, external_message_id,
                 None if cursor is None else str(cursor), payload_json, status_value, now, now),
            )
            return cur.rowcount == 1

    def get_inbound_event(
        self, channel: str, account: str, external_event_id: str,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM inbound_events WHERE channel=? AND account=?"
                " AND external_event_id=?",
                (channel, account, external_event_id),
            ).fetchone()
        return dict(row) if row else None

    def mark_inbound_processing(
        self, channel: str, account: str, external_event_id: str,
    ) -> bool:
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE inbound_events SET status='processing', updated_at=?"
                " WHERE channel=? AND account=? AND external_event_id=? AND status='pending'",
                (time.time(), channel, account, external_event_id),
            )
            return cur.rowcount == 1

    def reset_inbound_processing(
        self, *, channel: str, account: str,
    ) -> int:
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE inbound_events SET status='pending', updated_at=?"
                " WHERE channel=? AND account=? AND status='processing'",
                (time.time(), channel, account),
            )
            return cur.rowcount

    def release_inbound_event(
        self, channel: str, account: str, external_event_id: str,
    ) -> bool:
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE inbound_events SET status='pending', updated_at=?"
                " WHERE channel=? AND account=? AND external_event_id=? AND status='processing'",
                (time.time(), channel, account, external_event_id),
            )
            return cur.rowcount == 1

    def mark_inbound_processed(
        self, channel: str, account: str, external_event_id: str,
    ) -> bool:
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE inbound_events SET status='processed', updated_at=?"
                " WHERE channel=? AND account=? AND external_event_id=?",
                (time.time(), channel, account, external_event_id),
            )
            return cur.rowcount == 1

    def mark_inbound_failed(
        self, channel: str, account: str, external_event_id: str,
    ) -> bool:
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE inbound_events SET status='failed', updated_at=?"
                " WHERE channel=? AND account=? AND external_event_id=?",
                (time.time(), channel, account, external_event_id),
            )
            return cur.rowcount == 1

    def database_health(
        self, *, channel: str, account: str,
    ) -> dict[str, Any]:
        with self._lock:
            integrity = [row[0] for row in self._db.execute("PRAGMA integrity_check")]
            inbound = {
                row[0]: row[1]
                for row in self._db.execute(
                    "SELECT status, COUNT(*) FROM inbound_events"
                    " WHERE channel=? AND account=? GROUP BY status",
                    (channel, account),
                )
            }
            outbound = {
                row[0]: row[1]
                for row in self._db.execute(
                    "SELECT status, COUNT(*) FROM outbound_deliveries"
                    " WHERE channel=? AND account=? GROUP BY status",
                    (channel, account),
                )
            }
        return {
            "integrity": integrity,
            "inbound": inbound,
            "outbound": outbound,
        }

    def pending_inbound_events(
        self, limit: int = 100, *, channel: str | None = None,
        account: str | None = None,
    ) -> list[dict[str, Any]]:
        if limit < 1:
            return []
        where = ["status='pending'"]
        args: list[Any] = []
        if channel is not None:
            where.append("channel=?")
            args.append(channel)
        if account is not None:
            where.append("account=?")
            args.append(account)
        args.append(limit)
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM inbound_events WHERE " + " AND ".join(where)
                + " ORDER BY created_at, rowid LIMIT ?", args,
            ).fetchall()
        return [dict(row) for row in rows]

    # -- channel-neutral outbound delivery ledger ---------------------------
    def record_outbound_delivery(
        self, *, channel: str, account: str, destination: str,
        muse_msg_id: str | None = None, turn_id: str | None = None,
        idempotency_key: str, chunk_index: int = 0,
        status: str | DeliveryStatus = DeliveryStatus.PENDING,
        attempts: int = 0, last_error: str = "", payload_text: str = "",
        payload_kind: str = "text", media_path: str | None = None,
        media_name: str | None = None,
    ) -> bool:
        """Record a delivery intent once; duplicate keys never reset its state."""
        for name, value in (
            ("channel", channel), ("account", account),
            ("destination", destination), ("idempotency_key", idempotency_key),
        ):
            if not isinstance(value, str) or not value:
                raise ValueError(f"{name} must be a non-empty string")
        if payload_kind not in ("text", "file", "image", "video"):
            raise ValueError("invalid outbound payload kind")
        if payload_kind in ("file", "image", "video") and (not media_path or not media_name):
            raise ValueError(f"{payload_kind} deliveries require media_path and media_name")
        if not isinstance(chunk_index, int) or chunk_index < 0:
            raise ValueError("chunk_index must be a non-negative integer")
        if not isinstance(attempts, int) or attempts < 0:
            raise ValueError("attempts must be a non-negative integer")
        if not isinstance(payload_text, str):
            raise ValueError("payload_text must be a string")
        status_value = status.value if isinstance(status, DeliveryStatus) else str(status)
        if status_value not in OUTBOUND_STATUSES:
            raise ValueError(f"invalid outbound status: {status_value}")
        now = time.time()
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO outbound_deliveries (channel, account, destination,"
                " muse_msg_id, turn_id, idempotency_key, chunk_index, status, attempts,"
                " last_error, payload_text, payload_kind, media_path, media_name,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (channel, account, destination, muse_msg_id, turn_id, idempotency_key,
                 chunk_index, status_value, attempts, last_error, payload_text, payload_kind,
                 media_path, media_name, now, now),
            )
            inserted = cur.rowcount == 1
        return inserted

    def get_outbound_delivery(
        self, channel: str, account: str, destination: str,
        idempotency_key: str, chunk_index: int = 0,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM outbound_deliveries WHERE channel=? AND account=?"
                " AND destination=? AND idempotency_key=? AND chunk_index=?",
                (channel, account, destination, idempotency_key, chunk_index),
            ).fetchone()
        return dict(row) if row else None

    def update_outbound_delivery(
        self, channel: str, account: str, destination: str,
        idempotency_key: str, chunk_index: int = 0, *,
        status: str | DeliveryStatus | None = None, attempts: int | None = None,
        last_error: str | None = None, receipt_id: str | None = None,
    ) -> bool:
        fields: list[str] = []
        args: list[Any] = []
        if status is not None:
            status_value = status.value if isinstance(status, DeliveryStatus) else str(status)
            if status_value not in OUTBOUND_STATUSES:
                raise ValueError(f"invalid outbound status: {status_value}")
            fields.append("status=?")
            args.append(status_value)
        if attempts is not None:
            if not isinstance(attempts, int) or attempts < 0:
                raise ValueError("attempts must be a non-negative integer")
            fields.append("attempts=?")
            args.append(attempts)
        if last_error is not None:
            fields.append("last_error=?")
            args.append(last_error)
        if receipt_id is not None:
            if not isinstance(receipt_id, str):
                raise ValueError("receipt_id must be a string")
            fields.append("receipt_id=?")
            args.append(receipt_id)
        if not fields:
            return False
        args.extend((time.time(), channel, account, destination, idempotency_key, chunk_index))
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE outbound_deliveries SET " + ",".join(fields)
                + ", updated_at=? WHERE channel=? AND account=? AND destination=?"
                " AND idempotency_key=? AND chunk_index=?",
                args,
            )
            return cur.rowcount == 1

    def pending_outbound_deliveries(
        self, limit: int = 100, *, channel: str | None = None,
        account: str | None = None,
        statuses: tuple[str, ...] = ("pending",),
    ) -> list[dict[str, Any]]:
        if limit < 1 or not statuses:
            return []
        if any(status not in OUTBOUND_STATUSES for status in statuses):
            raise ValueError("invalid outbound status filter")
        placeholders = ",".join("?" for _ in statuses)
        where = [f"status IN ({placeholders})"]
        args: list[Any] = list(statuses)
        if channel is not None:
            where.append("channel=?")
            args.append(channel)
        if account is not None:
            where.append("account=?")
            args.append(account)
        args.append(limit)
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM outbound_deliveries WHERE " + " AND ".join(where)
                + " ORDER BY created_at, rowid LIMIT ?", args,
            ).fetchall()
        return [dict(row) for row in rows]

    def register_approval(
        self,
        *,
        approval_id: str,
        account: str,
        chat_id: int | str,
        channel: str = "telegram",
        bot_id: int | str | None = None,
        thread_id: int | None = None,
        card_message_id: int | None = None,
        payload_hash: str | None = None,
        ttl_sec: float | None = None,
        expires_at: float | None = None,
        created_at: float | None = None,
    ) -> dict[str, Any]:
        """Register an issued approval card bound to its account/chat/card context."""
        for name, value in (
            ("approval_id", approval_id),
            ("account", account),
            ("channel", channel),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        if chat_id is None:
            raise ValueError("chat_id is required")
        now = time.time() if created_at is None else float(created_at)
        if expires_at is None:
            ttl = DEFAULT_APPROVAL_TTL_SEC if ttl_sec is None else float(ttl_sec)
            exp = now + ttl
        else:
            exp = float(expires_at)
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            self._db.execute(
                "INSERT INTO issued_approvals ("
                " approval_id, account, channel, bot_id, chat_id, thread_id,"
                " card_message_id, payload_hash, status, created_at, expires_at,"
                " consumed_callback_id, consumed_at"
                ") VALUES (?,?,?,?,?,?,?,?,'pending',?,?,NULL,NULL)",
                (
                    approval_id,
                    account,
                    channel,
                    bot_id,
                    chat_id,
                    thread_id,
                    card_message_id,
                    payload_hash,
                    now,
                    exp,
                ),
            )
            row = self._db.execute(
                "SELECT * FROM issued_approvals WHERE approval_id=?",
                (approval_id,),
            ).fetchone()
            return dict(row)

    def get_issued_approval(self, approval_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM issued_approvals WHERE approval_id=?",
                (approval_id,),
            ).fetchone()
        return dict(row) if row else None

    def revoke_approval(self, approval_id: str, *, account: str | None = None) -> bool:
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            if account is None:
                cur = self._db.execute(
                    "UPDATE issued_approvals SET status='revoked'"
                    " WHERE approval_id=? AND status='pending'",
                    (approval_id,),
                )
            else:
                cur = self._db.execute(
                    "UPDATE issued_approvals SET status='revoked'"
                    " WHERE approval_id=? AND account=? AND status='pending'",
                    (approval_id, account),
                )
            return cur.rowcount == 1

    def consume_approval_callback(
        self,
        *,
        account: str,
        callback_query_id: str,
        approval_id: str,
        verdict: str,
        channel: str = "telegram",
        bot_id: int | str | None = None,
        chat_id: int | str | None = None,
        thread_id: int | None = None,
        msg_id: int | None = None,
        actor: str = "",
        payload_hash: str | None = None,
    ) -> ApprovalConsumeResult:
        """Atomically validate and consume a bound issued approval in one transaction.

        Guarantees via BEGIN IMMEDIATE + PRIMARY KEY / CAS predicates that at most
        one caller wins (first_claim=True) across concurrent SQLite connections for
        either the same callback_query_id or distinct callback_query_ids targeting
        the same approval_id.
        """
        if verdict not in ("approve", "deny"):
            return ApprovalConsumeResult(False, False, "invalid_verdict", "rejected", None)
        if (
            not isinstance(account, str) or not account
            or not isinstance(callback_query_id, str) or not callback_query_id
            or not isinstance(approval_id, str) or not approval_id
        ):
            return ApprovalConsumeResult(False, False, "invalid_input", "rejected", None)

        now = time.time()
        target_status = "approved" if verdict == "approve" else "denied"
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            issued = self._db.execute(
                "SELECT * FROM issued_approvals WHERE approval_id=?",
                (approval_id,),
            ).fetchone()
            if issued is None:
                return ApprovalConsumeResult(False, False, "unknown_approval", "unknown", None)

            issued_dict = dict(issued)
            if issued["account"] != account:
                return ApprovalConsumeResult(False, False, "cross_account", "rejected", issued_dict)
            if issued["channel"] != channel:
                return ApprovalConsumeResult(False, False, "wrong_channel", "rejected", issued_dict)
            if issued["bot_id"] is not None and (
                bot_id is None or str(issued["bot_id"]) != str(bot_id)
            ):
                return ApprovalConsumeResult(False, False, "wrong_bot", "rejected", issued_dict)
            if issued["chat_id"] is not None and (
                chat_id is None or str(issued["chat_id"]) != str(chat_id)
            ):
                return ApprovalConsumeResult(False, False, "wrong_chat", "rejected", issued_dict)
            if issued["thread_id"] is not None and issued["thread_id"] != thread_id:
                return ApprovalConsumeResult(False, False, "wrong_thread", "rejected", issued_dict)
            if issued["card_message_id"] is not None and (
                msg_id is None or int(issued["card_message_id"]) != int(msg_id)
            ):
                return ApprovalConsumeResult(False, False, "wrong_message", "rejected", issued_dict)
            if issued["payload_hash"] is not None and issued["payload_hash"] != payload_hash:
                return ApprovalConsumeResult(
                    False, False, "payload_mismatch", "rejected", issued_dict
                )

            if issued["status"] != "pending":
                reason = (
                    issued["status"]
                    if issued["status"] in ("expired", "revoked")
                    else "already_consumed"
                )
                return ApprovalConsumeResult(False, False, reason, issued["status"], issued_dict)

            if now > float(issued["expires_at"]):
                self._db.execute(
                    "UPDATE issued_approvals SET status='expired'"
                    " WHERE approval_id=? AND status='pending'",
                    (approval_id,),
                )
                expired_row = self._db.execute(
                    "SELECT * FROM issued_approvals WHERE approval_id=?",
                    (approval_id,),
                ).fetchone()
                return ApprovalConsumeResult(
                    False, False, "expired", "expired", dict(expired_row) if expired_row else issued_dict
                )

            existing_cb = self._db.execute(
                "SELECT 1 FROM callbacks WHERE account=? AND callback_query_id=?",
                (account, callback_query_id),
            ).fetchone()
            if existing_cb is not None:
                return ApprovalConsumeResult(
                    False, False, "duplicate_callback_id", issued["status"], issued_dict
                )

            existing_ap = self._db.execute(
                "SELECT 1 FROM callbacks WHERE account=? AND approval_id=? LIMIT 1",
                (account, approval_id),
            ).fetchone()
            if existing_ap is not None:
                return ApprovalConsumeResult(
                    False, False, "already_consumed", issued["status"], issued_dict
                )

            cur = self._db.execute(
                "UPDATE issued_approvals"
                " SET status=?, consumed_callback_id=?, consumed_at=?"
                " WHERE approval_id=? AND account=? AND status='pending' AND expires_at >= ?",
                (target_status, callback_query_id, now, approval_id, account, now),
            )
            if cur.rowcount != 1:
                latest = self._db.execute(
                    "SELECT * FROM issued_approvals WHERE approval_id=?",
                    (approval_id,),
                ).fetchone()
                latest_dict = dict(latest) if latest else issued_dict
                return ApprovalConsumeResult(
                    False, False, "already_consumed", latest_dict["status"], latest_dict
                )

            self._db.execute(
                "INSERT INTO callbacks (account, callback_query_id, approval_id,"
                " verdict, ts, chat_id, thread_id, msg_id, actor, next_check)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    account,
                    callback_query_id,
                    approval_id,
                    verdict,
                    now,
                    chat_id,
                    thread_id,
                    msg_id,
                    actor,
                    now,
                ),
            )
            updated = self._db.execute(
                "SELECT * FROM issued_approvals WHERE approval_id=?",
                (approval_id,),
            ).fetchone()
            return ApprovalConsumeResult(
                True, True, "ok", target_status, dict(updated) if updated else issued_dict
            )

    def note_callback(
        self, account: str, callback_query_id: str, approval_id: str, verdict: str,
        *, chat_id: int | None = None, thread_id: int | None = None,
        msg_id: int | None = None, actor: str = "",
    ) -> bool:
        """Record one terminal verdict per approval before any side effect."""
        now = time.time()
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(
                "SELECT approval_id, verdict, submitted FROM callbacks"
                " WHERE account=? AND callback_query_id=?", (account, callback_query_id),
            ).fetchone()
            if row is not None:
                return (
                    row["submitted"] == 0
                    and row["approval_id"] == approval_id
                    and row["verdict"] == verdict
                )
            duplicate = self._db.execute(
                "SELECT 1 FROM callbacks WHERE account=? AND approval_id=? LIMIT 1",
                (account, approval_id),
            ).fetchone()
            if duplicate is not None:
                return False
            self._db.execute(
                "INSERT INTO callbacks (account, callback_query_id, approval_id,"
                " verdict, ts, chat_id, thread_id, msg_id, actor, next_check)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (account, callback_query_id, approval_id, verdict, now,
                 chat_id, thread_id, msg_id, actor, now),
            )
            return True

    def mark_callback_submitted(self, account: str, callback_query_id: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE callbacks SET submitted=1, claim=NULL"
                " WHERE account=? AND callback_query_id=? AND submitted=0",
                (account, callback_query_id),
            )

    def mark_callback_unknown(self, account: str, callback_query_id: str) -> None:
        """Terminalize AND enqueue the chat notice in the same transaction."""
        with self._lock, self._db:
            self._db.execute(
                "UPDATE callbacks SET submitted=2, claim=NULL, notice_due=?"
                " WHERE account=? AND callback_query_id=? AND submitted=0",
                (time.time(), account, callback_query_id),
            )

    def _callback_queue(self, notices: bool, limit: int,
                        accounts: Iterable[str] | None) -> list[dict[str, Any]]:
        where = ("notice_due <= ?" if notices else "submitted=0 AND next_check <= ?")
        order = "notice_due" if notices else "next_check"
        args: list[Any] = [time.time()]
        if accounts is not None:
            names = tuple(accounts)
            if not names:
                return []
            where += " AND account IN (" + ",".join("?" for _ in names) + ")"
            args.extend(names)
        with self._lock:
            rows = self._db.execute(
                f"SELECT * FROM callbacks WHERE {where} ORDER BY {order}, ts, rowid LIMIT ?",
                (*args, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def pending_callbacks(self, limit: int = 100, *,
                          accounts: Iterable[str] | None = None) -> list[dict[str, Any]]:
        """Only due work: a rejected or in-flight old row cannot pin page one."""
        return self._callback_queue(False, limit, accounts)

    def pending_callback_notices(self, limit: int = 100, *,
                                 accounts: Iterable[str] | None = None) -> list[dict[str, Any]]:
        return self._callback_queue(True, limit, accounts)

    def advance_callback(self, account: str, cq: str, *,
                         finished_claim: str | None = None) -> dict[str, Any] | None:
        """Reconcile the durable turn before deciding whether a dispatch is safe.

        A non-None result owns one dispatch. A caller finishing its work may
        reconcile early but must never claim more work here. submitted codes:
        0 pending, 1 handed off, 2 ambiguous (never replay), 3 manual review.
        """
        now = time.time()
        ident = (account, cq)
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(
                "SELECT * FROM callbacks WHERE account=? AND callback_query_id=?", ident,
            ).fetchone()
            if not row or row["submitted"] != 0:
                return None
            if finished_claim is not None:
                if row["claim"] != finished_claim:
                    return None
            elif row["next_check"] > now:
                return None

            def update(fields: str, *args: Any) -> None:
                self._db.execute("UPDATE callbacks SET " + fields +
                                 " WHERE account=? AND callback_query_id=?", (*args, *ident))

            if row["chat_id"] is None:
                update("submitted=3, claim=NULL")
                log.warning("[%s] approval %s has no chat route; manual review required",
                            account, row["approval_id"])
                return None
            attempt = row["attempt"]
            key = approval_dedup_id(cq, attempt)

            def lookup(msg_id: int):
                return self._db.execute(
                    "SELECT turn_id, submit_state, status FROM turns WHERE account=?"
                    " AND channel='telegram' AND chat_id=? AND user_tg_msg_id=?"
                    " ORDER BY created_at DESC LIMIT 1",
                    (account, row["chat_id"], msg_id),
                ).fetchone()

            turn = lookup(key)
            if not turn and attempt == 0 and row["msg_id"]:
                turn = lookup(row["msg_id"])  # pre-v3.1.7 card key
            if turn:
                outcome = submit_outcome(turn["submit_state"], turn["status"])
                if outcome == "unknown":
                    terminal = 2
                elif outcome == "acked":
                    terminal = 1
                elif outcome == "rejected":
                    terminal = 0  # positive evidence Muse did NOT execute
                elif finished_claim is not None or row["claim"]:
                    # Handler exited, or its unrenewed lease expired with a
                    # recorded but unacknowledged turn. Never replay it.
                    terminal = 2
                    self._db.execute(
                        "UPDATE turns SET submit_state='unknown', status='unknown', updated_at=?"
                        " WHERE turn_id=?", (now, turn["turn_id"]),
                    )
                else:
                    update("next_check=?", now + CALLBACK_RETRY_BASE)
                    return None
                if terminal:
                    update("submitted=?, claim=NULL, notice_due=?",
                           terminal, now if terminal == 2 else None)
                    if terminal == 2:
                        self._db.execute(
                            "INSERT INTO turn_events (turn_id, ts, kind, detail) VALUES (?,?,?,?)",
                            (turn["turn_id"], now, "callback_unknown_terminal", row["approval_id"]),
                        )
                    return None

            if turn or row["claim"]:
                # Rejected turn, or an attempt that finished/expired before
                # creating a turn. Rotate its fence even if wake failed early.
                if attempt + 1 >= CALLBACK_MAX_ATTEMPTS:
                    update("submitted=3, claim=NULL, notice_due=?", now)
                    log.warning("[%s] approval %s exhausted its attempt budget; manual review required",
                                account, row["approval_id"])
                else:
                    update("attempt=attempt+1, claim=NULL, next_check=?",
                           now + CALLBACK_RETRY_BASE * (2 ** attempt))
                return None

            if attempt >= CALLBACK_MAX_ATTEMPTS:  # migrated unbounded v3.1.7 attempt
                update("submitted=3, notice_due=?", now)
                return None
            token = uuid.uuid4().hex
            update("claim=?, next_check=?", token, now + CALLBACK_CLAIM_LEASE)
            return dict(row, claim=token, dedup_id=key)

    def is_approval_turn(self, account: str, chat_id: int, msg_id: int | None) -> bool:
        if not msg_id:
            return False
        if msg_id < 0:
            return True
        with self._lock:
            return self._db.execute(
                "SELECT 1 FROM callbacks WHERE account=? AND chat_id=? AND msg_id=? LIMIT 1",
                (account, chat_id, msg_id),
            ).fetchone() is not None

    def renew_callback_claims(self, claims: dict[tuple[str, str], str]) -> None:
        """Do not charge a live dispatch a retry merely for waiting on a busy chat."""
        if claims:
            now = time.time()
            with self._lock, self._db:
                self._db.executemany(
                    "UPDATE callbacks SET next_check=? WHERE account=? AND callback_query_id=?"
                    " AND claim=? AND submitted=0",
                    [(now + CALLBACK_CLAIM_LEASE, *key, token) for key, token in claims.items()],
                )

    def claim_callback_notice(self, account: str, cq: str) -> dict[str, Any] | None:
        """Lease Telegram delivery only; this state never enables a Muse submit."""
        now = time.time()
        with self._lock, self._db:
            changed = self._db.execute(
                "UPDATE callbacks SET notice_due=?, notice_attempt=notice_attempt+1"
                " WHERE account=? AND callback_query_id=? AND submitted IN (2,3) AND notice_due<=?",
                (now + CALLBACK_NOTICE_LEASE, account, cq, now),
            ).rowcount
            if changed:
                return dict(self._db.execute(
                    "SELECT * FROM callbacks WHERE account=? AND callback_query_id=?",
                    (account, cq),
                ).fetchone())
            return None

    def finish_callback_notice(self, account: str, cq: str, number: int, sent: bool) -> None:
        # At-least-once: a crash after sendMessage but before COMMIT can repeat
        # a warning, never a verdict. Telegram offers no sendMessage idempotency key.
        due = None if sent else time.time() + min(3600, CALLBACK_RETRY_BASE * 2 ** min(number - 1, 4))
        with self._lock, self._db:
            self._db.execute(
                "UPDATE callbacks SET notice_due=? WHERE account=? AND callback_query_id=?"
                " AND notice_attempt=? AND notice_due IS NOT NULL",
                (due, account, cq, number),
            )

    # -- per-reply persistence ----------------------------------------------
    def save_reply(
        self, account: str, turn_id: str, reply: "Reply", *, channel: str = "telegram"
    ) -> None:
        """Persist one assistant message the moment it changes, so a crash
        between receipt and delivery cannot lose the body. ``sent_chars`` (how
        much of the body already reached the user) is preserved across updates."""
        with self._lock, self._db:
            if channel == "telegram":
                self._db.execute(
                    "INSERT INTO turn_replies (account, turn_id, muse_msg_id, text, done, updated_at)"
                    " VALUES (?,?,?,?,?,?)"
                    " ON CONFLICT(account, muse_msg_id) DO UPDATE SET"
                    " text=excluded.text, done=excluded.done, updated_at=excluded.updated_at,"
                    " turn_id=excluded.turn_id,"
                    " sent_prefix=CASE WHEN instr(excluded.text, turn_replies.sent_prefix)=1"
                    "   THEN turn_replies.sent_prefix ELSE '' END,"
                    " sent_chars=CASE WHEN instr(excluded.text, turn_replies.sent_prefix)=1"
                    "   THEN turn_replies.sent_chars ELSE 0 END",
                    (account, turn_id, reply.message_id, reply.text,
                     1 if reply.done else 0, time.time()),
                )
            else:
                self._db.execute(
                    "INSERT INTO channel_turn_replies"
                    " (channel, account, turn_id, muse_msg_id, text, done, updated_at)"
                    " VALUES (?,?,?,?,?,?,?)"
                    " ON CONFLICT(channel, account, muse_msg_id) DO UPDATE SET"
                    " text=excluded.text, done=excluded.done, updated_at=excluded.updated_at,"
                    " turn_id=excluded.turn_id,"
                    " sent_prefix=CASE WHEN instr(excluded.text, channel_turn_replies.sent_prefix)=1"
                    "   THEN channel_turn_replies.sent_prefix ELSE '' END,"
                    " sent_chars=CASE WHEN instr(excluded.text, channel_turn_replies.sent_prefix)=1"
                    "   THEN channel_turn_replies.sent_chars ELSE 0 END",
                    (channel, account, turn_id, reply.message_id, reply.text,
                     1 if reply.done else 0, time.time()),
                )

    def note_partial_sent(
        self, account: str, muse_msg_id: str, prefix: str, *, channel: str = "telegram"
    ) -> None:
        """Record the exact text already published for a body. Storing the prefix
        (not a char count) keeps the coordinate system consistent with the raw
        body: the suffix is only sliced when the body still starts with it."""
        table = "turn_replies" if channel == "telegram" else "channel_turn_replies"
        channel_filter = "" if channel == "telegram" else " AND channel=?"
        args = (prefix, len(prefix), account, muse_msg_id)
        if channel != "telegram":
            args = (prefix, len(prefix), account, muse_msg_id, channel)
        with self._lock, self._db:
            self._db.execute(
                f"UPDATE {table} SET sent_prefix = ?, sent_chars = ?"
                f" WHERE account = ? AND muse_msg_id = ?{channel_filter}",
                args,
            )

    def load_replies(self, turn_id: str, *, channel: str = "telegram") -> list[dict[str, Any]]:
        table = "turn_replies" if channel == "telegram" else "channel_turn_replies"
        channel_filter = "" if channel == "telegram" else " AND channel=?"
        args = (turn_id,) if channel == "telegram" else (turn_id, channel)
        with self._lock:
            rows = self._db.execute(
                f"SELECT * FROM {table} WHERE turn_id = ?{channel_filter} ORDER BY updated_at",
                args,
            ).fetchall()
        return [dict(row) for row in rows]

    def load_turn_media(self, turn_id: str) -> list[MediaAttachment]:
        """Reconstruct persisted cloud media attachments recorded for ``turn_id``."""
        with self._lock:
            rows = self._db.execute(
                "SELECT detail FROM turn_events WHERE turn_id = ? AND kind = 'media' ORDER BY id ASC",
                (turn_id,),
            ).fetchall()
        out: list[MediaAttachment] = []
        seen: set[str] = set()
        for row in rows:
            raw_detail = row["detail"]
            try:
                parsed = json.loads(raw_detail)
            except (TypeError, ValueError):
                continue
            item = parsed[0] if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict) else parsed
            if not isinstance(item, dict):
                continue
            media_id = str(item.get("media_id") or "").strip()
            kind = str(item.get("kind") or "").strip().lower()
            sandbox_path = str(item.get("sandbox_path") or "").strip()
            if not media_id or media_id in seen or kind not in MEDIA_PRESENTATION_KINDS:
                continue
            try:
                norm_path, _http_path, safe_filename = validate_workspace_sandbox_path(sandbox_path)
            except ValueError:
                continue
            seen.add(media_id)
            out.append(
                MediaAttachment(
                    media_id=media_id,
                    kind=kind,
                    sandbox_path=norm_path,
                    filename=str(item.get("filename") or safe_filename)[:200],
                    mime=str(item.get("mime") or "")[:120],
                    byte_len=max(0, int(item.get("byte_len") or 0)),
                    label=str(item.get("label") or "")[:200],
                    duration_ms=max(0, int(item.get("duration_ms") or 0)),
                    width=max(0, int(item.get("width") or 0)),
                    height=max(0, int(item.get("height") or 0)),
                )
            )
            if len(out) >= MAX_MEDIA_ATTACHMENTS_PER_TURN:
                break
        return out

    def has_replies(self, turn_id: str, *, channel: str = "telegram") -> bool:
        table = "turn_replies" if channel == "telegram" else "channel_turn_replies"
        channel_filter = "" if channel == "telegram" else " AND channel=?"
        args = (turn_id,) if channel == "telegram" else (turn_id, channel)
        with self._lock:
            row = self._db.execute(
                f"SELECT 1 FROM {table} WHERE turn_id = ?{channel_filter} LIMIT 1", args
            ).fetchone()
        return row is not None

    def undelivered_replies(self, limit: int = 200) -> list[dict[str, Any]]:
        """Per-message sweep: bodies with an unsent suffix, oldest first.

        Covers both a completed reply that never reached Telegram (sent_chars=0)
        and a partial whose leading chars were sent but whose remainder was not
        (sent_chars>0). Message granularity matters: a turn whose first reply
        landed but whose second failed must still redeliver the second one.
        """
        marks = ",".join("?" for _ in ("finished", "empty", "abandoned"))
        with self._lock:
            rows = self._db.execute(
                "SELECT r.account, r.turn_id, r.muse_msg_id, r.text, r.done,"
                " r.sent_chars, r.sent_prefix,"
                " t.chat_id, t.thread_id, t.meta, t.session_id"
                " FROM turn_replies r JOIN turns t ON t.turn_id = r.turn_id"
                f" WHERE t.channel = 'telegram' AND r.text <> '' AND t.status IN ({marks})"
                " AND (r.done = 1 OR r.text <> r.sent_prefix)"
                " AND NOT EXISTS (SELECT 1 FROM delivered_messages d"
                "  WHERE d.account = r.account AND d.muse_msg_id = r.muse_msg_id)"
                " ORDER BY r.updated_at ASC LIMIT ?",
                (*("finished", "empty", "abandoned"), limit),
            ).fetchall()
        # Keep only rows with a genuine unsent suffix, judged in the raw-text
        # coordinate system: a stale prefix that no longer matches resets to ''.
        out: list[dict[str, Any]] = []
        for row in rows:
            d = dict(row)
            full = d.get("text") or ""
            prefix = d.get("sent_prefix") or ""
            if prefix and not full.startswith(prefix):
                prefix = ""
            if full[len(prefix):].strip():
                d["sent_prefix"] = prefix
                out.append(d)
            elif d.get("done"):
                d["sent_prefix"] = prefix
                d["_empty_done"] = True
                out.append(d)
        return out

    def undelivered_channel_replies(
        self, channel: str, limit: int = 200
    ) -> list[dict[str, Any]]:
        marks = ",".join("?" for _ in ("finished", "empty", "abandoned"))
        with self._lock:
            rows = self._db.execute(
                "SELECT r.account, r.turn_id, r.muse_msg_id, r.text, r.done,"
                " r.sent_chars, r.sent_prefix, t.channel, t.external_chat_id, t.meta"
                " FROM channel_turn_replies r JOIN turns t ON t.turn_id = r.turn_id"
                f" WHERE t.channel=? AND t.status IN ({marks})"
                " AND (r.done = 1 OR r.text <> r.sent_prefix)"
                " AND NOT EXISTS (SELECT 1 FROM channel_delivered_messages d"
                "  WHERE d.channel=r.channel AND d.account=r.account"
                "  AND d.muse_msg_id=r.muse_msg_id)"
                " ORDER BY r.updated_at ASC LIMIT ?",
                (channel, *("finished", "empty", "abandoned"), limit),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            full = item.get("text") or ""
            prefix = item.get("sent_prefix") or ""
            if prefix and not full.startswith(prefix):
                prefix = ""
            if full[len(prefix):].strip() or item.get("done"):
                item["sent_prefix"] = prefix
                out.append(item)
        return out

    def open_turns(
        self, account: str | None = None, *, channel: str | None = None
    ) -> list[dict[str, Any]]:
        marks = ",".join("?" for _ in OPEN_STATUSES)
        sql = f"SELECT * FROM turns WHERE status IN ({marks})"
        args: list[Any] = list(OPEN_STATUSES)
        if account:
            sql += " AND account = ?"
            args.append(account)
        if channel is not None:
            sql += " AND channel = ?"
            args.append(channel)
        sql += " ORDER BY created_at"
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return [dict(row) for row in rows]

    def count_open(self, account: str) -> int:
        """Turns a driver is actually tracking, for the idle watchdog.

        ``unknown`` is deliberately excluded: a request whose acknowledgement
        was lost is history, not activity, and must not pin the VM awake.
        """
        marks = ",".join("?" for _ in ACTIVE_STATUSES)
        with self._lock:
            row = self._db.execute(
                f"SELECT COUNT(*) FROM turns WHERE account = ? AND status IN ({marks})",
                (account, *ACTIVE_STATUSES),
            ).fetchone()
        return int(row[0]) if row else 0

    def last_turn_activity(self, account: str) -> float:
        """Return wall-clock epoch of the latest turn update for ``account`` across all channels."""
        with self._lock:
            row = self._db.execute(
                "SELECT MAX(updated_at) FROM turns WHERE account = ?",
                (account,),
            ).fetchone()
        if row and row[0] is not None:
            try:
                return float(row[0])
            except (TypeError, ValueError):
                return 0.0
        return 0.0

    def timeline(self, turn_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT ts, kind, detail FROM turn_events WHERE turn_id = ? ORDER BY id",
                (turn_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def undelivered_finished(self, since_sec: float = 86400, limit: int = 20) -> list[dict]:
        """Finished turns whose text never reached Telegram.

        A crash between ``_finalize`` and the send leaves the reply in the
        ledger with no delivery record; without this sweep the text would stay
        there forever.
        """
        cutoff = time.time() - since_sec
        marks = ",".join("?" for _ in ("finished", "empty"))
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM turns WHERE channel='telegram'"
                " AND status IN ({m}) AND reply_text <> ''"
                " AND updated_at >= ? AND turn_id NOT IN"
                " (SELECT turn_id FROM delivered_messages) ORDER BY updated_at DESC LIMIT ?".format(m=marks),
                (*("finished", "empty"), cutoff, limit),
            ).fetchall()
        return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# Subscription: one long-lived subscribe_chat stream per (account, session)
# ---------------------------------------------------------------------------

class ChatSubscription:
    """A persistent NDJSON ``subscribe_chat`` connection to one muse chat.

    The stream outlives any single request: that is the whole point. When the
    upstream drops (Muse VM suspended, service restarted) it reconnects with
    exponential backoff and records the gap, because the SDK offers no cursor
    to replay it from.
    """

    def __init__(
        self,
        *,
        account: str,
        socket_path: str,
        session_id: str | None,
        store: TaskStore,
        on_event: Callable[[dict], None] | None = None,
        persist_idle_approvals: bool = False,
    ) -> None:
        self.account = account
        self.socket_path = socket_path
        self.session_id = session_id
        self.store = store
        self.on_event = on_event
        self.persist_idle_approvals = bool(persist_idle_approvals)
        self.views: dict[str, TurnView] = {}
        self.ready = asyncio.Event()
        self.connected = False
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._gap_id: int | None = None
        self._backoff = 2.0
        self.last_used_at = time.monotonic()
        self.last_seq = 0
        self.last_row_seq = 0
        self._held: dict[str, list[dict]] = {}
        self._held_bytes: dict[str, int] = {}
        self.held_overflow: set[str] = set()

    # -- lifecycle ----------------------------------------------------------
    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._run(), name=f"sub:{self.account}")

    async def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def notify_awake(self) -> None:
        """Interrupt any reconnect backoff immediately after the Muse VM wakes."""
        self._backoff = 2.0
        self._wake.set()

    def attach(self, turn_id: str, view: TurnView) -> None:
        self.views[turn_id] = view
        self.last_used_at = time.monotonic()
        self._assign_unbound_owner()

    def detach(self, turn_id: str) -> None:
        self.views.pop(turn_id, None)
        self._held.pop(turn_id, None)
        self._held_bytes.pop(turn_id, None)
        self.held_overflow.discard(turn_id)
        self.last_used_at = time.monotonic()
        self._assign_unbound_owner()

    def _assign_unbound_owner(self) -> None:
        """Only the newest view claims messages that carry no parent id.

        Two views can be attached at once (a closing turn keeping its tail
        window open while the next request starts); the newest one owns the
        unbound traffic, so nothing is silently dropped by both.
        """
        last = next(reversed(self.views), None) if self.views else None
        for key, view in self.views.items():
            view.only_turn_on_session = key == last

    # -- transport ----------------------------------------------------------
    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                await self._connect_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.connected = False
                self.ready.clear()
                log.warning(
                    "[%s] chat subscription (%s) dropped: %s",
                    self.account,
                    (self.session_id or "main")[:8],
                    exc,
                )
                if self._gap_id is None:
                    self._gap_id = self.store.gap_open(
                        self.account, self.session_id, f"subscription dropped: {exc}"
                    )
            finally:
                self.connected = False
                self.ready.clear()
            if self._stop.is_set():
                break
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._backoff)
                self._backoff = 2.0
            except asyncio.TimeoutError:
                self._backoff = min(self._backoff * 2, DEFAULT_RECONNECT_MAX_SEC)

    async def _connect_once(self) -> None:
        path = self.socket_path
        if os.path.isdir(path):
            path = os.path.join(path, "musegadget.sock")
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(path, limit=MAX_SOCKET_LINE), timeout=10.0
        )
        try:
            request: dict[str, Any] = {"op": "subscribe_chat"}
            if self.session_id:
                request["session_id"] = self.session_id
            writer.write(json.dumps(request).encode() + b"\n")
            await asyncio.wait_for(writer.drain(), timeout=10.0)
            while not self._stop.is_set():
                # No read deadline: an idle chat is not a dead socket, and a
                # spurious reconnect would open a gap we cannot backfill.
                line = await reader.readline()
                if not line:
                    raise ConnectionError("subscription stream closed")
                record = json.loads(line.decode("utf-8"))
                kind = record.get("type")
                if kind == "ready":
                    self.last_seq = 0
                    self.last_row_seq = 0
                    self.connected = True
                    self.ready.set()
                    self._backoff = 2.0
                    if self._gap_id is not None:
                        self.store.gap_close(self._gap_id)
                        self.store.event(
                            "gap", "subscription_recovered",
                            {"session": self.session_id, "gap_id": self._gap_id},
                        )
                        log.info(
                            "[%s] chat subscription (%s) recovered after gap #%d",
                            self.account, (self.session_id or "main")[:8], self._gap_id,
                        )
                        self._gap_id = None
                    else:
                        log.info(
                            "[%s] chat subscription (%s) ready",
                            self.account, (self.session_id or "main")[:8],
                        )
                elif kind == "chat_event":
                    event = record.get("event")
                    if isinstance(event, dict):
                        self._update_seq_watermarks(event)
                        self._dispatch(event)
                        if (
                            self.persist_idle_approvals
                            and not self.views
                            and event.get("event") in APPROVAL_EVENTS
                        ):
                            self._persist_idle_approval_snapshot(event)
                elif kind == "error":
                    raise ConnectionError(str(record.get("error") or "subscription error"))
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    def _update_seq_watermarks(self, event: dict) -> None:
        """Track server sequence numbers and handle upstream reconnect resets.

        When ``musegadget`` reconnects its upstream WebSocket transparently while
        keeping the local Unix socket open, the Muse VM may restart ``seq`` at a
        lower value (e.g. 2588 -> 2014). Failing to reset ``last_seq`` would arm
        future turns with a stale high-water floor and silently drop live replies.
        """
        seq = event.get("seq")
        if not isinstance(seq, int):
            return
        name = event.get("event")
        if name in ROW_EVENTS:
            if seq > self.last_row_seq:
                self.last_row_seq = seq
            elif seq + 5 < self.last_row_seq:
                log.info(
                    "[%s] chat subscription (%s) row_seq reset %d -> %d (upstream reconnect)",
                    self.account, (self.session_id or "main")[:8], self.last_row_seq, seq,
                )
                self.last_row_seq = seq
                for view in self.views.values():
                    if view.row_floor > seq:
                        view.row_floor = 0
                    if view.row_start > seq:
                        view.row_start = 0
        else:
            if seq > self.last_seq:
                self.last_seq = seq
            elif name == "model_lock.updated" or seq + 5 < self.last_seq:
                log.info(
                    "[%s] chat subscription (%s) seq reset %d -> %d (upstream reconnect)",
                    self.account, (self.session_id or "main")[:8], self.last_seq, seq,
                )
                self.last_seq = seq
                for view in self.views.values():
                    if view.seq_floor > seq:
                        view.seq_floor = 0
                    if view.seq_start > seq:
                        view.seq_start = 0

    def _persist_idle_approval_snapshot(self, event: dict) -> None:
        """Persist live approvals.snapshot events received while no turn is active.

        Ensures pre-existing pending approvals (e.g. on startup/reconnect or
        originated on Muse Web) enter ``approval_requests`` so cross-channel
        Telegram cards and WeChat ``/approvals`` see them immediately.
        """
        if not self.persist_idle_approvals or not hasattr(self.store, "upsert_native_approval"):
            return
        payload = event.get("payload")
        if not isinstance(payload, dict):
            return
        try:
            snapshot = parse_approvals_snapshot(payload)
            if snapshot.malformed_count == 0 and hasattr(self.store, "sync_native_approval_snapshot"):
                self.store.sync_native_approval_snapshot(
                    account=self.account,
                    pending_ids=[rec.approval_id for rec in snapshot.pending],
                )
            for rec in snapshot.pending:
                exp_sec = (
                    (float(rec.expires_at_ms) / 1000.0)
                    if isinstance(rec.expires_at_ms, (int, float)) and rec.expires_at_ms > 0
                    else None
                )
                self.store.upsert_native_approval(
                    account=self.account,
                    native_approval_id=rec.approval_id,
                    request_hash=rec.request_hash,
                    sanitized_summary=format_approval_notice(rec, account=self.account),
                    channel="muse_snapshot",
                    session_id=self.session_id,
                    expires_at=exp_sec,
                    is_sensitive_payment=rec.is_sensitive_payment,
                    rotate_token=False,
                )
        except Exception:
            log.warning(
                "[%s] failed to persist idle approvals.snapshot",
                self.account,
                exc_info=True,
            )

    def _dispatch(self, event: dict) -> None:
        for turn_id, view in list(self.views.items()):
            if turn_id in self.held_overflow:
                # The driver has not reached its next poll yet. Stop buffering
                # and avoid an unbounded log flood while fail-closed runs.
                continue
            if turn_id in self._held:
                # The turn is still arming its seq baseline; replay after that
                # so the opening state snapshot cannot be mistaken for news.
                held = self._held[turn_id]
                size = len(json.dumps(event, ensure_ascii=True).encode("ascii"))
                if (len(held) >= MAX_HELD_EVENTS_PER_TURN or
                        self._held_bytes.get(turn_id, 0) + size > MAX_HELD_BYTES_PER_TURN):
                    # Never silently drop a bound reply: mark overflow, discard
                    # the buffer to cap memory, and let the driver fail closed.
                    self.held_overflow.add(turn_id)
                    held.clear()
                    self._held_bytes[turn_id] = 0
                    log.error("[%s] held event buffer overflow for turn %s; "
                              "tracking will fail closed", self.account, turn_id)
                else:
                    held.append(event)
                    self._held_bytes[turn_id] = self._held_bytes.get(turn_id, 0) + size
                continue
            self._feed_view(turn_id, view, event)
        if self.on_event is not None:
            self.on_event(event)

    def _feed_view(self, turn_id: str, view: TurnView, event: dict) -> None:
        try:
            emitted = view.feed(event)
        except Exception as exc:
            log.warning("[%s] turn %s could not read an event: %s", self.account, turn_id, exc)
            return
        for item in emitted:
            kind, rest = item[0], item[1:]
            if kind == "reply" and rest and hasattr(rest[0], "as_dict"):
                # Persist the body the moment it changes: a crash before
                # delivery must not lose text that was already received.
                try:
                    self.store.save_reply(
                        self.account, turn_id, rest[0], channel=view.channel
                    )
                except Exception:
                    log.warning("[%s] could not persist reply for %s",
                                self.account, turn_id, exc_info=True)
                rest = (rest[0].as_dict(),)
            elif kind == "task" and len(rest) >= 2 and isinstance(rest[1], str):
                try:
                    self.store.update(turn_id, task_id=rest[1])
                except Exception:
                    pass
            # A ledger write failure must not tear down the whole subscription
            # (which would drop every other turn's live events too); log and go on.
            try:
                self.store.event(turn_id, kind, rest)
            except Exception:
                log.warning("[%s] could not record %s event for %s",
                            self.account, kind, turn_id, exc_info=True)
        view.changed.set()

    def hold(self, turn_id: str) -> None:
        """Buffer events for a turn until its seq baseline is armed."""
        if turn_id not in self._held:
            self._held[turn_id] = []
            self._held_bytes[turn_id] = 0
            self.held_overflow.discard(turn_id)

    def release(self, turn_id: str) -> None:
        events = self._held.pop(turn_id, [])
        self._held_bytes.pop(turn_id, None)
        view = self.views.get(turn_id)
        if view is None:
            return
        for event in events:
            self._feed_view(turn_id, view, event)

    async def wait_ready(self, timeout: float) -> bool:
        if self.connected:
            return True
        try:
            await asyncio.wait_for(self.ready.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False


class SubscriptionHub:
    """Owns every chat subscription of one account, keyed by session."""

    def __init__(
        self,
        *,
        account: str,
        socket_path: str,
        store: TaskStore,
        on_event: Callable[[dict], None] | None = None,
        persist_idle_approvals: bool = False,
    ) -> None:
        self.account = account
        self.socket_path = socket_path
        self.store = store
        self.on_event = on_event
        self.persist_idle_approvals = bool(persist_idle_approvals)
        self._subs: dict[str, ChatSubscription] = {}
        self._tail_tasks: set[asyncio.Task] = set()
        self._closed = False

    @staticmethod
    def key(session_id: str | None) -> str:
        return session_id or "__main__"

    def get_existing(self, session_id: str | None) -> ChatSubscription | None:
        """Return an existing subscription without creating or starting a new one."""
        return self._subs.get(self.key(session_id))

    def register_tail(self, task: asyncio.Task) -> None:
        """Track a TurnDriver._tail task so shutdown cancels and drains it before closing the store."""
        if self._closed:
            task.cancel()
            return
        self._tail_tasks.add(task)
        task.add_done_callback(self._tail_tasks.discard)

    def notify_awake(self) -> None:
        """Wake all subscriptions out of reconnect backoff after VM startup."""
        for sub in list(self._subs.values()):
            sub.notify_awake()

    async def prune_idle(self, idle_sec: float = 1800.0) -> int:
        """Stop and remove idle side-chat subscriptions (keeping __main__ resident)."""
        now = time.monotonic()
        reaped = 0
        for key, sub in list(self._subs.items()):
            if key == "__main__" or sub.views:
                continue
            if (now - sub.last_used_at) >= idle_sec:
                self._subs.pop(key, None)
                await sub.stop()
                reaped += 1
        return reaped

    def get(self, session_id: str | None) -> ChatSubscription:
        if self._closed:
            raise RuntimeError("SubscriptionHub is shut down")
        key = self.key(session_id)
        sub = self._subs.get(key)
        if sub is None:
            sub = ChatSubscription(
                account=self.account,
                socket_path=self.socket_path,
                session_id=session_id,
                store=self.store,
                on_event=self.on_event,
                persist_idle_approvals=self.persist_idle_approvals,
            )
            self._subs[key] = sub
        sub.last_used_at = time.monotonic()
        sub.start()
        return sub

    async def ensure_ready(self, session_id: str | None, timeout: float) -> ChatSubscription | None:
        sub = self.get(session_id)
        return sub if await sub.wait_ready(timeout) else None

    async def shutdown(self) -> None:
        self._closed = True
        tails = list(self._tail_tasks)
        for task in tails:
            if not task.done():
                task.cancel()
        if tails:
            await asyncio.gather(*tails, return_exceptions=True)
        self._tail_tasks.clear()
        for sub in list(self._subs.values()):
            await sub.stop()
        self._subs.clear()


# ---------------------------------------------------------------------------
# Sending without waiting
# ---------------------------------------------------------------------------

async def send_without_wait(
    socket_path: str,
    *,
    message: str,
    session_id: str | None,
    image: dict[str, str] | None = None,
    timeout: float = 120.0,
    max_line: int = 4 * 1024 * 1024,
) -> dict[str, Any]:
    """Post a user message and return the acknowledgement.

    No ``wait`` key is sent, so musegadget forwards and answers at once instead
    of holding the connection until a deadline it would then enforce.
    """
    path = socket_path
    if os.path.isdir(path):
        path = os.path.join(path, "musegadget.sock")
    reader, writer = await asyncio.wait_for(
        asyncio.open_unix_connection(path, limit=max_line), timeout=min(10.0, timeout)
    )
    try:
        payload: dict[str, Any] = {"message": message}
        if session_id:
            payload["session_id"] = session_id
        if image:
            payload["image"] = image
        writer.write(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
        await asyncio.wait_for(writer.drain(), timeout=10.0)
        line = await asyncio.wait_for(reader.readline(), timeout=timeout)
        if not line:
            raise ConnectionError("musegadget socket closed without a response")
        return json.loads(line.decode("utf-8"))
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


def ack_ids(ack: dict[str, Any]) -> set[str]:
    """Message ids Muse acknowledged, whether the reply is wrapped or not."""
    for candidate in (ack.get("response"), ack.get("result"), ack):
        result = candidate if isinstance(candidate, dict) else None
        if result is None:
            continue
        ids = {
            result[key]
            for key in ("message_id", "reply_to_message_id")
            if isinstance(result.get(key), str) and result[key]
        }
        if ids:
            return ids
    return set()
