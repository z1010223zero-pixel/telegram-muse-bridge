"""Read-only native Muse approval observer and strict field-allowlist sanitizer.

This module parses ``approvals.snapshot`` events and ``needs_approval`` status
signals observed on the Gadget SDK ``/chat/subscribe`` stream.

Security boundaries (see ``docs/MUSE_APPROVAL_ARCHITECTURE.md`` and
``docs/archive/remote-control/MUSE_REMOTE_CONTROL_SECURITY_REVIEW.md`` P2-5):

- **Read-only**: Never submits approve/deny decisions and never synthesizes
  chat text as native approvals.
- **Strict allowlist**: Real ``approvals.snapshot`` payloads can contain
  sensitive payment methods, amounts, checkout URLs, cookies, tokens, and
  screenshot references. Raw ``display``, ``payload``, and ``payload_preview``
  blobs are never stored or logged.
- **Deterministic redaction**: Even allowlisted display/reason text is stripped
  of control characters, secret assignments, bearer tokens, query strings, and
  payment-card-like digit runs before leaving this module.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from dataclasses import dataclass, field
from typing import Any, Mapping
from urllib.parse import urlsplit

STATE_WAITING_APPROVAL = "WAITING_APPROVAL"
STATE_APPROVAL_SUBMITTING = "APPROVAL_SUBMITTING"
STATE_APPROVAL_CONFIRMED = "APPROVAL_CONFIRMED"
STATE_APPROVAL_DENIED = "APPROVAL_DENIED"
STATE_APPROVAL_EXPIRED = "APPROVAL_EXPIRED"
STATE_APPROVAL_UNKNOWN = "APPROVAL_UNKNOWN"

NATIVE_APPROVAL_STATES = frozenset(
    {
        STATE_WAITING_APPROVAL,
        STATE_APPROVAL_SUBMITTING,
        STATE_APPROVAL_CONFIRMED,
        STATE_APPROVAL_DENIED,
        STATE_APPROVAL_EXPIRED,
        STATE_APPROVAL_UNKNOWN,
    }
)
ALLOWED_NATIVE_DECISIONS = frozenset({"allow_once", "deny_once"})
NATIVE_CALLBACK_RE = re.compile(r"^ma:([A-Za-z0-9_-]{16,40}):([ad])$")

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")
_BEARER_RE = re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}")
_COOKIE_HEADER_RE = re.compile(
    r"(?i)(?:['\"])?\b(cookie|set-cookie)\b(?:['\"])?\s*[:=]\s*"
    r"(?:\"[^\"]*\"|'[^']*'|[^\r\n}\]]+)"
)
_SECRET_KV_RE = re.compile(
    r"(?i)(?:['\"])?\b(authorization|token|access_token|refresh_token|api_key|apikey|"
    r"secret|password|passwd|session_id|signature|sig|"
    r"cvv|cvc|card_number|pan|iban)\b(?:['\"])?\s*[:=]\s*"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,}\]<>]+)"
)
_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_CARD_DIGITS_RE = re.compile(r"\b(?:\d[ -]?){13,19}\b")
_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$", re.IGNORECASE)

_ALLOWED_STATUSES = frozenset(
    {
        "pending",
        "waiting",
        "approved",
        "allowed",
        "denied",
        "rejected",
        "expired",
        "cancelled",
        "canceled",
        "resolved",
    }
)
_PENDING_STATUSES = frozenset({"pending", "waiting"})

_ALLOWED_KINDS = frozenset(
    {
        "egress",
        "browser_task_confirmation",
        "purchase_preapproval",
        "connector",
        "device",
        "network",
        "permission",
        "tool",
        "unknown",
    }
)

_SENSITIVE_PAYMENT_SUBSTRINGS = (
    "payment",
    "checkout",
    "wallet",
    "purchase",
    "stripe",
    "paypal",
    "alipay",
    "wechat_pay",
    "wxpay",
    "apple_pay",
    "shopify",
    "billing",
    "invoice",
    "iban",
    "refund",
    "prepay",
    "wire_transfer",
    "bank_transfer",
    "money_transfer",
    "fund_transfer",
)

_SENSITIVE_PAYMENT_WORDS = (
    "card",
    "credit",
    "debit",
    "order",
    "charge",
    "amount",
    "price",
    "bank",
    "currency",
    "pay",
)

_CAMEL_BOUNDARY_1 = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_BOUNDARY_2 = re.compile(r"([A-Z]+)([A-Z][a-z])")


def _split_camel_lower(text: str) -> str:
    spaced = _CAMEL_BOUNDARY_2.sub(r"\1 \2", text)
    spaced = _CAMEL_BOUNDARY_1.sub(r"\1 \2", spaced)
    return spaced.lower()


def _strip_controls(value: str) -> str:
    return _CONTROL_CHARS.sub("", value)


def redact_approval_text(text: str, *, max_chars: int = 240) -> str:
    """Sanitize a short human-readable string for logs and channel notices."""
    cleaned = _strip_controls(str(text or "")).strip()
    if not cleaned:
        return ""
    cleaned = _BEARER_RE.sub("Bearer [REDACTED]", cleaned)
    cleaned = _COOKIE_HEADER_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", cleaned)
    cleaned = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", cleaned)

    def _safe_url(match: re.Match[str]) -> str:
        raw = match.group(0)
        try:
            parts = urlsplit(raw)
            host = (parts.hostname or "").strip().lower()
            if host:
                return f"{parts.scheme.lower()}://{host}/[REDACTED]"
        except ValueError:
            pass
        return "[REDACTED_URL]"

    cleaned = _URL_RE.sub(_safe_url, cleaned)
    cleaned = _CARD_DIGITS_RE.sub("[REDACTED_NUMBER]", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max(0, max_chars - 1)].rstrip() + "…"
    return cleaned


def _safe_str(value: Any, *, max_len: int = 160) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = _strip_controls(value).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned


def _safe_host(value: Any) -> str:
    raw = _safe_str(value, max_len=253).lower().rstrip(".")
    if not raw:
        return ""
    if "://" in raw:
        try:
            raw = (urlsplit(raw).hostname or "").lower().rstrip(".")
        except ValueError:
            return ""
    raw = raw.split("/", 1)[0].split("?", 1)[0].split(":", 1)[0]
    if not raw or not _HOST_RE.fullmatch(raw):
        return ""
    return raw


def _safe_int_ms(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and value >= 0:
        return int(value)
    return None


def _normalize_status(raw: Any) -> str:
    text = _safe_str(raw, max_len=32).lower()
    if text in ("pending", "waiting"):
        return "pending"
    if text in ("approved", "allowed"):
        return "approved"
    if text in ("denied", "rejected"):
        return "denied"
    if text == "expired":
        return "expired"
    if text in ("cancelled", "canceled"):
        return "cancelled"
    if text == "resolved":
        return "resolved"
    return "unknown"


def _normalize_kind(raw: Any) -> str:
    text = _safe_str(raw, max_len=64).lower()
    if text in _ALLOWED_KINDS:
        return text
    return "unknown"


def _iter_payment_tokens(obj: Any, *, depth: int = 0) -> list[str]:
    """Bounded recursive extraction of keys & string values for payment detection.

    Empty/zero/false schema placeholder fields (e.g. Muse sentinel's
    ``payment_revision: 0`` on non-payment approvals) are skipped so they do
    not trigger false-positive payment blocks.
    """
    if depth > 4:
        return []
    tokens: list[str] = []
    if isinstance(obj, Mapping):
        for k, v in list(obj.items())[:64]:
            if v is None or v is False or v == 0 or v == "" or v == [] or v == {}:
                continue
            tokens.append(_split_camel_lower(str(k)))
            tokens.extend(_iter_payment_tokens(v, depth=depth + 1))
    elif isinstance(obj, (list, tuple)):
        for elem in list(obj)[:32]:
            tokens.extend(_iter_payment_tokens(elem, depth=depth + 1))
    elif isinstance(obj, str):
        if obj:
            tokens.append(_split_camel_lower(obj[:256]))
    return tokens


def _detect_sensitive_payment(
    item: Mapping[str, Any], kind: str, *, raw_kind: str = ""
) -> bool:
    if kind in ("purchase_preapproval",):
        return True
    parts = [_split_camel_lower(kind), _split_camel_lower(raw_kind)]
    parts.extend(_iter_payment_tokens(item))
    haystack = " ".join(p for p in parts if p)
    for kw in _SENSITIVE_PAYMENT_SUBSTRINGS:
        if kw in haystack:
            return True
    for kw in _SENSITIVE_PAYMENT_WORDS:
        if re.search(rf"(?:^|[^a-z0-9]){re.escape(kw)}(?:$|[^a-z0-9])", haystack):
            return True
    return False


@dataclass(frozen=True)
class NativeApprovalRecord:
    """Allowlisted, sanitized projection of one Muse native approval item."""

    approval_id: str
    status: str = "unknown"
    kind: str = "unknown"
    display_name: str = ""
    host: str = ""
    reason: str = ""
    requested_at_ms: int | None = None
    expires_at_ms: int | None = None
    is_sensitive_payment: bool = False
    request_hash: str = ""

    @property
    def is_pending(self) -> bool:
        return self.status in _PENDING_STATUSES

    def as_safe_dict(self) -> dict[str, Any]:
        """Return a strictly allowlisted dict safe for SQLite events and logs."""
        return {
            "approval_id": self.approval_id,
            "status": self.status,
            "kind": self.kind,
            "display_name": self.display_name,
            "host": self.host,
            "reason": self.reason,
            "requested_at_ms": self.requested_at_ms,
            "expires_at_ms": self.expires_at_ms,
            "is_sensitive_payment": self.is_sensitive_payment,
            "request_hash": self.request_hash,
        }


@dataclass(frozen=True)
class ApprovalSnapshot:
    """Sanitized representation of an ``approvals.snapshot`` chat event."""

    schema_version: int | None
    pending: tuple[NativeApprovalRecord, ...] = ()
    recent: tuple[NativeApprovalRecord, ...] = ()
    malformed_count: int = 0

    def summary_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "pending_count": len(self.pending),
            "recent_count": len(self.recent),
            "pending_ids": [item.approval_id for item in self.pending],
            "malformed_count": self.malformed_count,
        }


def _parse_approval_item(raw: Any, *, default_status: str = "unknown") -> NativeApprovalRecord | None:
    if not isinstance(raw, Mapping):
        return None
    approval_id = _safe_str(raw.get("approval_id") or raw.get("id"), max_len=128)
    if not approval_id:
        return None

    status = _normalize_status(raw.get("status"))
    if status == "unknown" and default_status in _ALLOWED_STATUSES:
        status = _normalize_status(default_status)

    raw_kind_val = (
        raw.get("kind") or raw.get("approval_type") or raw.get("type") or raw.get("category")
    )
    raw_kind_str = _safe_str(raw_kind_val, max_len=64)
    kind = _normalize_kind(raw_kind_val)
    sensitive = _detect_sensitive_payment(raw, kind, raw_kind=raw_kind_str)

    # Extract host from allowlisted top-level or nested safe fields only.
    host = _safe_host(raw.get("host"))
    if not host and isinstance(raw.get("target"), Mapping):
        host = _safe_host(raw["target"].get("host"))

    # Never expose raw payment/checkout display text or payload metadata.
    if sensitive:
        display_name = ""
        reason = ""
    else:
        display_name = redact_approval_text(
            raw.get("display_name") or raw.get("title") or "", max_chars=120
        )
        reason_src = raw.get("reason")
        if not reason_src and isinstance(raw.get("display"), Mapping):
            # Only allow the short non-payment summary/reason field, never full display dict.
            reason_src = raw["display"].get("reason")
        reason = redact_approval_text(reason_src or "", max_chars=240)

    requested_at_ms = _safe_int_ms(raw.get("requested_at_ms"))
    expires_at_ms = _safe_int_ms(
        raw.get("request_expires_at_ms")
        if raw.get("request_expires_at_ms") is not None
        else raw.get("expires_at_ms")
    )

    canonical = json.dumps(
        {
            "approval_id": approval_id,
            "kind": kind,
            "host": host,
            "requested_at_ms": requested_at_ms,
            "expires_at_ms": expires_at_ms,
            "is_sensitive_payment": sensitive,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    request_hash = hashlib.sha256(canonical).hexdigest()[:32]

    return NativeApprovalRecord(
        approval_id=approval_id,
        status=status,
        kind=kind,
        display_name=display_name,
        host=host,
        reason=reason,
        requested_at_ms=requested_at_ms,
        expires_at_ms=expires_at_ms,
        is_sensitive_payment=sensitive,
        request_hash=request_hash,
    )


def parse_approval_item(raw: Any, *, default_status: str = "unknown") -> NativeApprovalRecord | None:
    """Parse one Muse approval dict into an allowlisted, sanitized record."""
    return _parse_approval_item(raw, default_status=default_status)


def parse_approvals_snapshot(payload: Mapping[str, Any]) -> ApprovalSnapshot:
    """Parse ``approvals.snapshot`` into strictly allowlisted records."""
    if not isinstance(payload, Mapping):
        return ApprovalSnapshot(schema_version=None, malformed_count=1)

    raw_ver = payload.get("schema_version")
    schema_version = raw_ver if isinstance(raw_ver, int) and not isinstance(raw_ver, bool) else None

    pending_out: list[NativeApprovalRecord] = []
    recent_out: list[NativeApprovalRecord] = []
    seen_pending: set[str] = set()
    seen_recent: set[str] = set()
    malformed = 0

    raw_pending = payload.get("pending_approvals")
    if isinstance(raw_pending, list):
        for item in raw_pending[:100]:
            rec = _parse_approval_item(item, default_status="pending")
            if rec is None:
                malformed += 1
                continue
            if rec.approval_id not in seen_pending:
                seen_pending.add(rec.approval_id)
                pending_out.append(rec)
    elif raw_pending is not None:
        malformed += 1

    raw_recent = payload.get("recent_approvals")
    if isinstance(raw_recent, list):
        for item in raw_recent[:100]:
            rec = _parse_approval_item(item, default_status="resolved")
            if rec is None:
                malformed += 1
                continue
            if rec.approval_id not in seen_recent:
                seen_recent.add(rec.approval_id)
                recent_out.append(rec)
    elif raw_recent is not None:
        malformed += 1

    # Fallback shape seen in older fixtures: flat ``approvals`` list.
    if raw_pending is None and raw_recent is None and isinstance(payload.get("approvals"), list):
        for item in payload["approvals"][:100]:
            rec = _parse_approval_item(item)
            if rec is None:
                malformed += 1
                continue
            if rec.is_pending:
                if rec.approval_id not in seen_pending:
                    seen_pending.add(rec.approval_id)
                    pending_out.append(rec)
            else:
                if rec.approval_id not in seen_recent:
                    seen_recent.add(rec.approval_id)
                    recent_out.append(rec)

    return ApprovalSnapshot(
        schema_version=schema_version,
        pending=tuple(pending_out),
        recent=tuple(recent_out),
        malformed_count=malformed,
    )


def format_approval_notice(
    record: NativeApprovalRecord | Mapping[str, Any],
    *,
    account: str,
) -> str:
    """Render a sanitized read-only approval reminder for Telegram or WeChat."""
    if isinstance(record, Mapping):
        kind = _normalize_kind(record.get("kind"))
        sensitive = bool(record.get("is_sensitive_payment"))
        display_name = redact_approval_text(str(record.get("display_name") or ""), max_chars=120)
        host = _safe_host(record.get("host"))
        reason = redact_approval_text(str(record.get("reason") or ""), max_chars=240)
    else:
        kind = record.kind
        sensitive = record.is_sensitive_payment
        display_name = record.display_name
        host = record.host
        reason = record.reason

    safe_account = redact_approval_text(account, max_chars=64) or "Muse"
    lines = [f"⏳ Muse「{safe_account}」正在等待原生审批"]
    if sensitive:
        lines.append("类别：涉及支付/结账或敏感授权（详情已脱敏，请在 Muse 官方端查看）")
    else:
        if kind != "unknown":
            lines.append(f"类别：{kind}")
        if display_name:
            lines.append(f"事项：{display_name}")
        if host:
            lines.append(f"目标主机：{host}")
        if reason:
            lines.append(f"说明：{reason}")
    lines.append("请打开 Muse App 或 https://muse.ai 网页端处理（网关当前为只读提醒，不会自动批准）。")
    return "\n".join(lines)


def generate_callback_token() -> tuple[str, str]:
    """Generate a short opaque Telegram callback token and its SHA-256 hex digest."""
    token = secrets.token_urlsafe(18)  # 24 URL-safe chars; fits well within TG 64-byte cap
    token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
    return token, token_hash


def hash_callback_token(token: str) -> str:
    return hashlib.sha256(str(token).encode("ascii", "ignore")).hexdigest()


def parse_native_callback_data(data: str) -> tuple[str, str] | None:
    """Parse ``ma:<opaque-token>:a|d`` into ``(token, 'allow_once'|'deny_once')``."""
    if not isinstance(data, str):
        return None
    m = NATIVE_CALLBACK_RE.fullmatch(data.strip())
    if not m:
        return None
    token, action = m.group(1), m.group(2)
    return token, ("allow_once" if action == "a" else "deny_once")


def format_native_approval_card(
    record: NativeApprovalRecord | Mapping[str, Any],
    *,
    account: str,
    callback_token: str,
) -> tuple[str, dict[str, Any]]:
    """Render an interactive sanitized Telegram native approval card.

    Payment/checkout approvals never expose an inline Allow button on Telegram
    (only Deny + reminder to review on Muse App/Web), preventing blind payment
    approvals without full official UI verification.
    """
    if isinstance(record, Mapping):
        kind = _normalize_kind(record.get("kind"))
        sensitive = bool(record.get("is_sensitive_payment"))
        display_name = redact_approval_text(str(record.get("display_name") or ""), max_chars=120)
        host = _safe_host(record.get("host"))
        reason = redact_approval_text(str(record.get("reason") or ""), max_chars=240)
    else:
        kind = record.kind
        sensitive = record.is_sensitive_payment
        display_name = record.display_name
        host = record.host
        reason = record.reason

    safe_account = redact_approval_text(account, max_chars=64) or "Muse"
    lines = [f"🔐 Muse「{safe_account}」原生审批请求"]
    if sensitive:
        lines.append("类别：涉及支付/结账或敏感授权（详情已脱敏）")
        lines.append("出于安全策略，支付类审批不在 Telegram 提供一键允许，请在 Muse App/Web 核对后处理，或点击下方拒绝。")
        buttons = [[{"text": "❌ 拒绝", "callback_data": f"ma:{callback_token}:d"}]]
    else:
        if kind != "unknown":
            lines.append(f"类别：{kind}")
        if display_name:
            lines.append(f"事项：{display_name}")
        if host:
            lines.append(f"目标主机：{host}")
        if reason:
            lines.append(f"说明：{reason}")
        lines.append("请选择处理方式（单次消费，仅对本次请求有效）：")
        buttons = [
            [
                {"text": "✅ 仅此次允许", "callback_data": f"ma:{callback_token}:a"},
                {"text": "❌ 拒绝", "callback_data": f"ma:{callback_token}:d"},
            ]
        ]
    return "\n".join(lines), {"inline_keyboard": buttons}


@dataclass
class ApprovalObserver:
    """Tracks pending native approvals for one turn/session with deduplication."""

    active_pending: dict[str, NativeApprovalRecord] = field(default_factory=dict)
    notified_ids: set[str] = field(default_factory=set)

    @property
    def has_pending(self) -> bool:
        return bool(self.active_pending)

    def apply_snapshot(
        self, snapshot: ApprovalSnapshot
    ) -> tuple[list[NativeApprovalRecord], list[str]]:
        """Update active pending set; return ``(newly_pending, resolved_ids)``."""
        current = {item.approval_id: item for item in snapshot.pending}
        newly_pending: list[NativeApprovalRecord] = []
        for approval_id, rec in current.items():
            if approval_id not in self.active_pending:
                newly_pending.append(rec)
        resolved_ids = [
            approval_id
            for approval_id in list(self.active_pending.keys())
            if approval_id not in current
        ]
        self.active_pending = current
        return newly_pending, resolved_ids

    def mark_notified(self, approval_id: str) -> bool:
        """Return True the first time ``approval_id`` is marked notified."""
        if not approval_id or approval_id in self.notified_ids:
            return False
        self.notified_ids.add(approval_id)
        return True
