"""Protocol DTOs based on @tencent-weixin/openclaw-weixin 2.4.10."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Mapping


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("boolean is not an identifier")
    if isinstance(value, (str, int)):
        text = str(value).strip()
        return text or None
    raise ValueError("identifier must be a string or integer")


def _optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("boolean is not an integer")
    return int(value)


@dataclass(frozen=True, slots=True)
class Credentials:
    token: str = field(repr=False)
    bot_id: str
    user_id: str
    baseurl: str
    saved_at: str = field(default_factory=utc_now_iso)

    def __post_init__(self) -> None:
        if not self.token.strip():
            raise ValueError("token is required")
        if not self.bot_id.strip() or not self.user_id.strip():
            raise ValueError("bot_id and user_id are required")

    def to_dict(self) -> dict[str, str]:
        return {
            "token": self.token,
            "bot_id": self.bot_id,
            "user_id": self.user_id,
            "baseurl": self.baseurl,
            "saved_at": self.saved_at,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Credentials":
        token = _text(value.get("token"))
        bot_id = _text(value.get("bot_id"))
        user_id = _text(value.get("user_id"))
        baseurl = _text(value.get("baseurl"))
        saved_at = _text(value.get("saved_at")) or utc_now_iso()
        if not token or not bot_id or not user_id or not baseurl:
            raise ValueError("incomplete credentials")
        return cls(token, bot_id, user_id, baseurl, saved_at)


@dataclass(frozen=True, slots=True)
class QRCode:
    qrcode: str = field(repr=False)
    qrcode_img_content: str = field(repr=False)


class QRStatusValue(StrEnum):
    WAIT = "wait"
    SCANED = "scaned"
    CONFIRMED = "confirmed"
    EXPIRED = "expired"
    NEED_VERIFYCODE = "need_verifycode"
    VERIFY_CODE_BLOCKED = "verify_code_blocked"
    SCANED_BUT_REDIRECT = "scaned_but_redirect"
    BINDED_REDIRECT = "binded_redirect"


@dataclass(frozen=True, slots=True)
class QRStatus:
    status: QRStatusValue
    credentials: Credentials | None = field(default=None, repr=False)
    redirect_baseurl: str | None = None
    already_bound: bool = False


@dataclass(frozen=True, slots=True)
class MessageItem:
    type: int
    msg_id: str | None = None
    create_time_ms: int | None = None
    update_time_ms: int | None = None
    text: str | None = None
    media_reference: dict[str, Any] | None = field(default=None, repr=False)
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "MessageItem":
        item_type = _optional_int(value.get("type"))
        if item_type is None:
            raise ValueError("message item type is required")
        text_item = value.get("text_item")
        text = text_item.get("text") if isinstance(text_item, Mapping) else None
        if text is not None and not isinstance(text, str):
            raise ValueError("text item must contain string text")
        media: dict[str, Any] | None = None
        for name in ("image_item", "voice_item", "file_item", "video_item"):
            candidate = value.get(name)
            if isinstance(candidate, Mapping):
                # Preserve protocol-owned CDN references for the future media phase.
                media = dict(candidate)
                break
        return cls(
            type=item_type,
            msg_id=_text(value.get("msg_id")),
            create_time_ms=_optional_int(value.get("create_time_ms")),
            update_time_ms=_optional_int(value.get("update_time_ms")),
            text=text,
            media_reference=media,
            raw=dict(value),
        )


@dataclass(frozen=True, slots=True)
class ILinkMessage:
    message_id: str | None = None
    seq: int | None = None
    from_user_id: str | None = None
    to_user_id: str | None = None
    client_id: str | None = None
    create_time_ms: int | None = None
    update_time_ms: int | None = None
    message_type: int | None = None
    message_state: int | None = None
    context_token: str | None = field(default=None, repr=False)
    run_id: str | None = None
    item_list: tuple[MessageItem, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ILinkMessage":
        items = value.get("item_list") or []
        if not isinstance(items, list):
            raise ValueError("item_list must be an array")
        return cls(
            message_id=_text(value.get("message_id")),
            seq=_optional_int(value.get("seq")),
            from_user_id=_text(value.get("from_user_id")),
            to_user_id=_text(value.get("to_user_id")),
            client_id=_text(value.get("client_id")),
            create_time_ms=_optional_int(value.get("create_time_ms")),
            update_time_ms=_optional_int(value.get("update_time_ms")),
            message_type=_optional_int(value.get("message_type")),
            message_state=_optional_int(value.get("message_state")),
            context_token=(
                value.get("context_token")
                if isinstance(value.get("context_token"), str) and value.get("context_token")
                else None
            ),
            run_id=_text(value.get("run_id")),
            item_list=tuple(MessageItem.from_dict(item) for item in items),
            raw=dict(value),
        )

    @property
    def text(self) -> str | None:
        for item in self.item_list:
            if item.type == 1 and item.text is not None:
                return item.text
        return None


@dataclass(frozen=True, slots=True)
class GetUpdatesResult:
    msgs: tuple[ILinkMessage, ...] = ()
    get_updates_buf: str = ""
    longpolling_timeout_ms: int = 35_000


class SendStatus(StrEnum):
    DELIVERED = "delivered"
    REJECTED = "rejected"
    UNCERTAIN = "uncertain"
    PENDING_REFRESH = "pending_refresh"
    SESSION_EXPIRED = "session_expired"


@dataclass(frozen=True, slots=True)
class SendResult:
    status: SendStatus
    client_id: str
    message_id: str | None = None
    ret: int | None = None
    errcode: int | None = None
    reason: str | None = None


class ILinkError(Exception):
    """Sanitized transport or protocol error.

    ``message`` must never include response bodies, query strings, credentials,
    PINs, or authorization headers.
    """

    def __init__(
        self,
        kind: str,
        message: str,
        *,
        ret: int | None = None,
        errcode: int | None = None,
        status_code: int | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.ret = ret
        self.errcode = errcode
        self.status_code = status_code
        self.retryable = retryable

    @property
    def code(self) -> int | None:
        return self.errcode if self.errcode is not None else self.ret
