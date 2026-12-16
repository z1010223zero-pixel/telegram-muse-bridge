"""Channel-neutral DTOs shared by transport adapters and the Muse ledger.

External identifiers are always strings.  The integer helpers exist only for
compatibility with Telegram's legacy SQLite projection columns; adapters must
use the full external identifiers for identity and deduplication.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping

SQLITE_INT_MIN = -(1 << 63)
SQLITE_INT_MAX = (1 << 63) - 1
_TELEGRAM_INTEGER = re.compile(r"[+-]?\d+\Z")


class DeliveryStatus(str, Enum):
    """Durable outbound delivery states."""

    PENDING = "pending"
    DELIVERED = "delivered"
    REJECTED = "rejected"
    UNCERTAIN = "uncertain"
    PENDING_REFRESH = "pending_refresh"
    DEAD_LETTER = "dead_letter"


class InboundEventStatus(str, Enum):
    """Durable inbound journal states."""

    PENDING = "pending"
    PROCESSING = "processing"
    PROCESSED = "processed"
    FAILED = "failed"


@dataclass(frozen=True)
class ChannelIdentity:
    channel: str
    account: str
    external_user_id: str | None = None
    external_chat_id: str = ""


@dataclass(frozen=True)
class Attachment:
    type: str
    mime_type: str | None = None
    size: int | None = None
    local_path: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class IncomingMessage:
    channel: str
    account: str
    external_event_id: str
    external_message_id: str
    sender: ChannelIdentity
    text: str = ""
    attachments: tuple[Attachment, ...] = ()
    reply_to_external_message_id: str | None = None
    external_thread_id: str | None = None
    cursor: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class OutgoingMessage:
    channel: str
    account: str
    destination: str
    idempotency_key: str
    text: str = ""
    attachments: tuple[Attachment, ...] = ()
    reply_to_external_message_id: str | None = None
    status_reference: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ConversationContext:
    channel: str
    account: str
    session_key: str
    muse_session_id: str | None = None
    authorization_policy: str = "allowlist"
    external_chat_id: str = ""


@dataclass(frozen=True)
class MessageReceipt:
    channel: str
    account: str
    external_message_id: str
    received_at: float
    error_code: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DeliveryResult:
    status: DeliveryStatus
    receipt: MessageReceipt | None = None
    error_code: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class ChannelCapabilities:
    supports_edit: bool = False
    supports_buttons: bool = False
    supports_markdown: bool = False
    supports_group_chat: bool = False
    supports_proactive_push: bool = False
    supports_media: bool = False
    supports_typing: bool = False
    supports_threads: bool = False


def external_id_to_legacy_int(external_id: str) -> int:
    """Project an arbitrary external ID into SQLite's positive 63-bit range.

    No injective mapping exists from unbounded strings to 63-bit integers, so
    collisions are mathematically possible.  BLAKE2b with a domain separator
    makes the projection stable and discourages accidental cross-namespace
    collisions, but the full external ID remains authoritative.  Never use
    equality of these projected integers as proof of external identity.
    """
    if not isinstance(external_id, str) or not external_id:
        raise ValueError("external_id must be a non-empty string")
    digest = hashlib.blake2b(
        external_id.encode("utf-8"), digest_size=8, person=b"muse-ext"
    ).digest()
    value = int.from_bytes(digest, "big") & SQLITE_INT_MAX
    return value or 1


def legacy_int_id(channel: str, external_id: str | int | None) -> int | None:
    """Return the legacy integer projection for a channel external ID.

    Telegram's real numeric IDs are preserved exactly.  Every other ID is
    projected in a channel-namespaced domain so equal text on two channels does
    not intentionally share a legacy key.  ``None`` remains SQL ``NULL``.
    """
    if external_id is None:
        return None
    channel_name = str(channel)
    text = str(external_id)
    if channel_name == "telegram" and _TELEGRAM_INTEGER.fullmatch(text):
        value = int(text)
        if SQLITE_INT_MIN <= value <= SQLITE_INT_MAX:
            return value
    return external_id_to_legacy_int(f"{channel_name}\0{text}")
