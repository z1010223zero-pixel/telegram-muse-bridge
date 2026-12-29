#!/usr/bin/env python3
"""On-demand multi-account Telegram gateway for Meta Muse Gadget SDK.

Part of telegram-muse-bridge (Dual-Mode Architecture: In-VM Bridge + Gadget Gateway).

Local patch (2026-12-06): add /sessions /use /rename so existing side chats can be
listed and revisited instead of always creating a new one. Session state is
persisted into state.json under "sessions".

Design:
- Only THIS lightweight gateway stays online 24/7 polling Telegram Bot API.
- Each Muse account's `musegadget@<account>.service` stays STOPPED while idle
  (zero persistent connection to Meta/Muse, zero idle VM keepalive).
- Reuses telegram-muse-bridge's battle-tested components when present in the repo:
  * Markdown -> Telegram HTML & code-fence-aware splitting (`telegram_bot.py`)
  * 3-way group routing (DROP unauthorized / AMBIENT buffer 0-wake / WAKE on @mention or reply)
  * Optional `hooks.on_record_script` (e.g. `telegram-bridge/plugins/hindsight_sync.py`)
- Zero third-party pip dependencies (Python 3.10+ standard library only).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import os
import re
import secrets
import shutil
import signal
import stat
import sys
import tempfile
import time
import uuid
from collections import deque
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from approval_cards import ApprovalCards
from muse_delivery import (
    DEFAULT_NO_EVENT_STALE_SEC,
    DEFAULT_TURN_MAX_SEC,
    MAX_MEDIA_ATTACHMENTS_PER_TURN,
    MediaAttachment,
    SubscriptionHub,
    StaleCallbackClaim,
    approval_dedup_id,  # noqa: F401 (re-exported for gateway tests/callers)
    format_media_fallback_notice,
    submit_outcome,
    TaskStore,
    TurnView,
)
from muse_artifacts import ArtifactStore, deliver_telegram_artifact
from muse_native_approvals import (
    STATE_APPROVAL_CONFIRMED,
    STATE_APPROVAL_DENIED,
    STATE_APPROVAL_EXPIRED,
    format_approval_notice,
    format_native_approval_card,
    parse_native_callback_data,
)
from muse_turn_driver import TurnDriver
from muse_web_bridge import (
    HARD_WORKSPACE_FILE_MAX_BYTES,
    capture_browser_screenshot,
    fetch_workspace_file,
    fetch_workspace_files,
    list_native_approvals,
    open_browser_watch_session,
    submit_native_approval,
)
from muse_web_wake import wake_vm, wake_profile
from runtime_lease import (
    DEFAULT_SESSION_LEASE_TTL_SEC,
    DEFAULT_SLEEP_LEASE_TTL_SEC,
    DEFAULT_TURN_SUBMIT_LEASE_TTL_SEC,
    DEFAULT_KEEP_AWAKE_LEASE_TTL_SEC,
    DEFAULT_WAKE_LEASE_TTL_SEC,
    LEASE_APPROVAL_PENDING,
    LEASE_BROWSER_SESSION,
    LEASE_KEEP_AWAKE,
    LEASE_SESSION,
    LEASE_TURN_SUBMIT,
    LEASE_WAKE,
    LeaseTimeoutError,
    RuntimeLeaseStore,
    SESSION_CONFLICTING_KINDS,
    TURN_SUBMIT_CONFLICTING_KINDS,
    WAKE_CONFLICTING_KINDS,
    default_lease_db_path,
    session_resource_key,
)

try:
    from channel_alerts import (
        ChannelAlertStore,
        default_alert_db_path,
        sanitize_alert_detail,
    )
except ImportError:  # pragma: no cover - optional until channel_alerts is merged
    ChannelAlertStore = None  # type: ignore[assignment]
    default_alert_db_path = None  # type: ignore[assignment]
    sanitize_alert_detail = None  # type: ignore[assignment]

try:
    from muse_stt import STTConfig, transcribe_audio
except ImportError:  # pragma: no cover - optional until muse_stt is merged
    STTConfig = None  # type: ignore[assignment]
    transcribe_audio = None  # type: ignore[assignment]

try:
    from muse_scheduler import (
        CronScheduler,
        ScheduledJobConfig,
        SchedulerStore,
        default_scheduler_db_path,
        parse_scheduled_jobs,
    )
except ImportError:  # pragma: no cover - optional until muse_scheduler is merged
    CronScheduler = None  # type: ignore[assignment]
    ScheduledJobConfig = None  # type: ignore[assignment]
    SchedulerStore = None  # type: ignore[assignment]
    default_scheduler_db_path = None  # type: ignore[assignment]
    parse_scheduled_jobs = None  # type: ignore[assignment]

from tg_api import (
    DEFAULT_TELEGRAM_API_HOSTS,
    INBOX_SAFE_NAME_RE,  # noqa: F401 (re-exported for backward compatibility)
    JsonLogFormatter,  # noqa: F401 (re-exported for backward compatibility)
    MAX_IMAGE_BYTES,
    TG_MAX_CHARS,
    TelegramAPIError,  # noqa: F401 (re-exported for backward compatibility)
    TelegramClient,
    TokenRedactingFilter,  # noqa: F401 (re-exported for backward compatibility)
    _FENCE_SPLIT_TEXT,
    _HOST_LABEL_RE,  # noqa: F401 (re-exported for backward compatibility)
    _IS_PARSE_ERROR,  # noqa: F401 (re-exported for backward compatibility)
    _MD_TO_HTML,
    _NoRedirectHandler,  # noqa: F401 (re-exported for backward compatibility)
    _TG_BOT_TOKEN_RE,  # noqa: F401 (re-exported for backward compatibility)
    _TG_BOT_URL_TOKEN_RE,  # noqa: F401 (re-exported for backward compatibility)
    _ensure_dynamic_credentials_shim,  # noqa: F401 (re-exported for backward compatibility)
    _load_telegram_bot_helpers,  # noqa: F401 (re-exported for backward compatibility)
    configure_logging,
    encode_multipart,  # noqa: F401 (re-exported for backward compatibility)
    redact_secrets,
    render_telegram_chunk,
    sanitize_inbox_filename,
    split_telegram_text,
    validate_telegram_api_base,
)

log = logging.getLogger("tg_muse_gateway")

MAX_INBOX_BYTES = 20 * 1024 * 1024  # Telegram Bot API getFile hard limit
DEFAULT_TG_CLOUD_MEDIA_MAX_BYTES = min(HARD_WORKSPACE_FILE_MAX_BYTES, 49 * 1024 * 1024)
DEFAULT_INBOX_ACCOUNT_QUOTA_BYTES = 200 * 1024 * 1024
DEFAULT_INBOX_GLOBAL_QUOTA_BYTES = 1024 * 1024 * 1024
DEFAULT_INBOX_DIR = "/var/lib/tg-muse-inbox"
DEFAULT_INBOX_RETENTION_SEC = 86400


def _validate_account_name(raw: Any, field_name: str = "account.name") -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} must be a non-empty string")
    value = raw.strip()
    if not value or value != raw:
        raise ValueError(f"{field_name} must be non-empty without leading or trailing whitespace")
    if (
        len(value) > 128
        or value.startswith(".")
        or ".." in value
        or any(ch in value for ch in ("/", "\\", "\x00", ":"))
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    ):
        raise ValueError(f"{field_name} is not path-safe: {value!r}")
    return value


def _directory_regular_bytes(root: Path, *, recursive: bool = False) -> int:
    """Sum regular-file sizes under ``root`` without following symlinks."""
    if not root.exists() or root.is_symlink():
        return 0
    total = 0
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        st = entry.stat(follow_symlinks=False)
                        if stat.S_ISREG(st.st_mode):
                            total += st.st_size
                        elif recursive and stat.S_ISDIR(st.st_mode):
                            stack.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
    return total


MAX_SOCKET_LINE = 4 * 1024 * 1024  # Matches musegadget service.py MAX_LOCAL_REQUEST
SESSION_ID_SAFE_RE = re.compile(r"[^A-Za-z0-9-]+")
DEFAULT_AMBIENT_MAX = 30
DEFAULT_AMBIENT_WINDOW_SECS = 86400
DEFAULT_WAKE_TIMEOUT_SEC = 600  # Muse cloud VM cold start takes 2-10 minutes after suspension
WAKE_PROGRESS_SEC = 30.0        # how often the wake notice is refreshed while waiting
CALLBACK_CLAIM_RENEW_SEC = 60.0  # independent of slow Telegram redelivery batches
WAKE_FAST_POLL_SEC = 0.2          # socket probe interval right after starting the unit
WAKE_FAST_POLL_WINDOW_SEC = 20.0  # fast polling window before falling back to 1s
ON_RECORD_TIMEOUT_SEC = 20.0      # per-invocation cap for hooks.on_record_script
ON_RECORD_DRAIN_SEC = 25.0        # shutdown grace for in-flight on_record hooks
ON_RECORD_MAX_CONCURRENT = 4      # max concurrent on_record hook subprocesses
ON_RECORD_MAX_PENDING = 64        # upper bound on queued/running background hook tasks
KEEP_AWAKE_RETRY_BASE_SEC = 30.0   # first retry delay after a failed always-on prewarm
KEEP_AWAKE_RETRY_MAX_SEC = 600.0   # cap for the exponential prewarm backoff
KEEP_AWAKE_OFF = "off"
KEEP_AWAKE_DAEMON = "daemon"
KEEP_AWAKE_ALWAYS = "always"
DAEMON_AUTH_CHECK_INTERVAL_SEC = 30.0
DAEMON_AUTH_REJECT_THRESHOLD = 3
_SAFE_SYSTEMD_UNIT_RE = re.compile(r"^[A-Za-z0-9@_.:-]+$")
DEFAULT_MAX_CLOUD_MEDIA_PER_TURN = 6  # cap automatic cloud media fetches per turn


def _parse_keep_awake_mode(raw: Any, label: str) -> str:
    if isinstance(raw, bool):
        return KEEP_AWAKE_ALWAYS if raw else KEEP_AWAKE_OFF
    if isinstance(raw, str) and raw == KEEP_AWAKE_DAEMON:
        return KEEP_AWAKE_DAEMON
    raise ValueError(f"{label}: keep_awake must be a boolean or 'daemon'")


def classify_daemon_auth_logs(
    log_text: str,
    *,
    auth_reject_threshold: int = DAEMON_AUTH_REJECT_THRESHOLD,
) -> tuple[bool, str]:
    """Classify recent ``musegadget`` journal output for auth-rejection circuit breaking.

    Counts one rejection per failed attempt (never double-counting ``HTTP 401`` paired
    with ``session ended: auth_rejected``), resets on healthy registration/handshake
    markers, and trips immediately on revoked/missing pairing.
    """
    threshold = max(1, int(auth_reject_threshold))
    consecutive = 0
    last_reason = ""
    for raw_line in (log_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "registered with the Muse" in line or "Noise session established" in line:
            consecutive = 0
            last_reason = ""
            continue
        if (
            "pairing revoked" in line
            or "pairing removed" in line
            or "not paired; run" in line
        ):
            return True, "pairing_revoked"
        if "session ended: auth_rejected" in line:
            last_reason = "auth_rejected"
            consecutive += 1
        elif "session ended: forbidden" in line:
            last_reason = "forbidden"
            consecutive += 1
        elif "token refresh rejected" in line:
            last_reason = "token_refresh_rejected"
            consecutive += 1
        elif "device token rejected by the API" in line:
            last_reason = "device_token_rejected"
            consecutive += 1
    if consecutive >= threshold:
        return True, f"{last_reason} ({consecutive}x)"
    return False, ""


@dataclass
class AccountConfig:
    name: str
    bot_token: str = field(repr=False)
    socket_path: str
    systemd_unit: str
    idle_timeout_sec: int = 600
    wake_timeout_sec: int = DEFAULT_WAKE_TIMEOUT_SEC
    reply_timeout_sec: int = 300
    # Keep-awake mode:
    # - "off" / False: on-demand start, idle-stop after idle_timeout_sec.
    # - "daemon": keep musegadget running passively so cloud-woken VMs auto-connect,
    #   without background ensure_awake()/Web Wake Chrome launches.
    # - "always" / True: keep musegadget running and proactively prewarm via ensure_awake().
    keep_awake: bool = False
    keep_awake_mode: str = ""
    use_side_chat: bool = False
    notify_on_wake: bool = True
    parse_mode: str = "HTML"
    ambient_max: int = DEFAULT_AMBIENT_MAX
    ambient_window_sec: int = DEFAULT_AMBIENT_WINDOW_SECS
    start_cmd: list[str] | None = None
    stop_cmd: list[str] | None = None
    is_active_cmd: list[str] | None = None
    web_wake_cookie_file: str | None = None
    web_wake_after_sec: int = 15
    web_wake_profile: str | None = None
    web_wake_vm_sha256: str = ""
    web_wake_admin_id: int | None = None
    cross_channel_admin_id: int | None = None
    allowed_users: set[int] | None = None
    allowed_chats: set[int] | None = None
    allow_legacy_text_approvals: bool | None = None
    notify_native_approvals: bool | None = None
    enable_native_approvals: bool | None = None
    enable_browser_screenshots: bool | None = None
    enable_live_browser_preview: bool | None = None
    enable_cloud_media_forwarding: bool | None = None
    enable_streaming_replies: bool | None = None
    stream_edit_interval_sec: float | None = None
    stt: Any = None

    def __post_init__(self) -> None:
        if not self.keep_awake_mode:
            self.keep_awake_mode = KEEP_AWAKE_ALWAYS if self.keep_awake else KEEP_AWAKE_OFF
        elif self.keep_awake_mode == KEEP_AWAKE_ALWAYS:
            self.keep_awake = True
        elif self.keep_awake_mode not in (KEEP_AWAKE_OFF, KEEP_AWAKE_DAEMON):
            raise ValueError(
                f"Account {self.name}: invalid keep_awake_mode {self.keep_awake_mode!r}"
            )

    def get_start_cmd(self) -> list[str]:
        return self.start_cmd or ["systemctl", "start", self.systemd_unit]

    def get_stop_cmd(self) -> list[str]:
        return self.stop_cmd or ["systemctl", "stop", self.systemd_unit]

    def get_is_active_cmd(self) -> list[str]:
        return self.is_active_cmd or ["systemctl", "is-active", "--quiet", self.systemd_unit]


@dataclass
class GatewayConfig:
    allowed_user_ids: set[int]
    allowed_chat_ids: set[int]
    accounts: list[AccountConfig]
    poll_timeout_sec: int = 30
    watchdog_interval_sec: int = 15
    state_file: str = "/var/lib/tg-muse-gateway/state.json"
    turn_db: str = "/var/lib/tg-muse-gateway/turns.sqlite3"
    no_event_stale_sec: int = DEFAULT_NO_EVENT_STALE_SEC
    turn_max_sec: int = DEFAULT_TURN_MAX_SEC
    telegram_api_base: str = "https://api.telegram.org"
    telegram_api_allowed_hosts: frozenset[str] = DEFAULT_TELEGRAM_API_HOSTS
    allow_insecure_localhost: bool = False
    on_record_script: str | None = None
    inbox_dir: str = DEFAULT_INBOX_DIR
    inbox_max_bytes: int = MAX_INBOX_BYTES
    inbox_account_quota_bytes: int = DEFAULT_INBOX_ACCOUNT_QUOTA_BYTES
    inbox_global_quota_bytes: int = DEFAULT_INBOX_GLOBAL_QUOTA_BYTES
    inbox_retention_sec: int = DEFAULT_INBOX_RETENTION_SEC
    inbox_group: str | None = None
    allow_legacy_text_approvals: bool = False
    notify_native_approvals: bool = False
    enable_native_approvals: bool = False
    enable_browser_screenshots: bool = False
    enable_live_browser_preview: bool = False
    enable_cloud_media_forwarding: bool = False
    max_cloud_media_bytes: int = DEFAULT_TG_CLOUD_MEDIA_MAX_BYTES
    max_cloud_media_per_turn: int = DEFAULT_MAX_CLOUD_MEDIA_PER_TURN
    live_preview_interval_sec: float = 5.0
    live_preview_max_duration_sec: int = 60
    web_control_python: str | None = None
    enable_voice_entry: bool = False
    enable_streaming_replies: bool = True
    stream_edit_interval_sec: float = 1.5
    stt: Any = None
    log_format: str = "text"
    scheduled_jobs: tuple[Any, ...] = ()


def human_size(num: int) -> str:
    value = float(max(0, int(num or 0)))
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GiB"


ATTACHMENT_KINDS = ("document", "audio", "voice", "video", "video_note", "animation")
DEFAULT_ATTACHMENT_NAMES = {
    "audio": "audio.mp3",
    "voice": "voice.ogg",
    "video": "video.mp4",
    "video_note": "video-note.mp4",
    "animation": "animation.mp4",
}


def describe_attachment(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Normalise a Telegram attachment (document/audio/voice/video/animation) for the inbox."""
    for kind in ATTACHMENT_KINDS:
        item = msg.get(kind)
        if not item:
            continue
        return {
            "kind": kind,
            "file_id": item.get("file_id"),
            "file_name": item.get("file_name") or DEFAULT_ATTACHMENT_NAMES.get(kind, "file.bin"),
            "mime_type": item.get("mime_type") or "",
            "size": int(item.get("file_size") or 0),
        }
    return None


def resolve_socket_path(raw_path: str) -> str:
    """Resolve socket file path defensively.

    If the configured path points to a directory (e.g. `/run/musegadget-foo`),
    automatically look for `musegadget.sock` inside it.
    """
    p = Path(raw_path)
    if p.is_dir():
        return str(p / "musegadget.sock")
    return raw_path


def _parse_optional_id_set(
    item: dict[str, Any], primary_key: str, alias_key: str
) -> set[int] | None:
    has_primary = primary_key in item
    has_alias = alias_key in item
    if not has_primary and not has_alias:
        return None
    raw_primary = item.get(primary_key) if has_primary else None
    raw_alias = item.get(alias_key) if has_alias else None
    if has_primary and has_alias and raw_primary is not None and raw_alias is not None:
        p_set = {int(x) for x in raw_primary}
        a_set = {int(x) for x in raw_alias}
        if p_set != a_set:
            raise ValueError(f"Conflicting {primary_key} and {alias_key} on account config")
        return p_set
    raw_val = raw_primary if raw_primary is not None else raw_alias
    if raw_val is None:
        return None
    return {int(x) for x in raw_val}


_FORBIDDEN_STT_SECRET_KEYS = frozenset({"api_key", "token", "secret", "apikey", "auth_token"})


def _parse_stt_config(raw_stt: Any) -> Any:
    """Parse optional STT block via muse_stt.STTConfig when available (fail-closed)."""
    if STTConfig is not None:
        return STTConfig.from_dict(raw_stt)
    if raw_stt is None:
        return None
    if not isinstance(raw_stt, dict):
        raise ValueError("stt config must be an object")
    for key in raw_stt:
        if str(key).strip().lower() in _FORBIDDEN_STT_SECRET_KEYS:
            raise ValueError(
                f"Refusing plaintext secret field {key!r} in stt config; use api_key_env instead"
            )
    return dict(raw_stt)


def load_config(path: str | Path, *, check_permissions: bool = True) -> GatewayConfig:
    cfg_path = Path(path)
    if check_permissions and os.name == "posix":
        mode = stat.S_IMODE(cfg_path.stat().st_mode)
        if mode & 0o077:
            raise ValueError(
                f"Insecure config file permissions ({oct(mode)}): "
                "token config must not be group- or world-accessible (expected 0600)."
            )
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    defaults = raw.get("defaults", {})
    hooks = raw.get("hooks", {})
    allowed_users = {int(x) for x in raw.get("allowed_user_ids", [])}
    allowed_chats = {int(x) for x in raw.get("allowed_chat_ids", [])}
    global_legacy_approvals = bool(
        raw.get(
            "allow_legacy_text_approvals",
            defaults.get("allow_legacy_text_approvals", False),
        )
    )
    global_notify_native_approvals = bool(
        raw.get(
            "notify_native_approvals",
            defaults.get("notify_native_approvals", False),
        )
    )
    global_enable_native_approvals = bool(
        raw.get(
            "enable_native_approvals",
            defaults.get("enable_native_approvals", False),
        )
    )
    global_enable_browser_screenshots = bool(
        raw.get(
            "enable_browser_screenshots",
            defaults.get("enable_browser_screenshots", False),
        )
    )
    global_enable_live_preview = bool(
        raw.get(
            "enable_live_browser_preview",
            defaults.get("enable_live_browser_preview", False),
        )
    )
    raw_global_cloud_media = raw.get(
        "enable_cloud_media_forwarding",
        defaults.get("enable_cloud_media_forwarding", False),
    )
    if not isinstance(raw_global_cloud_media, bool):
        raise ValueError("enable_cloud_media_forwarding must be a boolean")
    global_enable_cloud_media = raw_global_cloud_media
    raw_max_cloud_media = raw.get(
        "max_cloud_media_bytes",
        defaults.get("max_cloud_media_bytes", DEFAULT_TG_CLOUD_MEDIA_MAX_BYTES),
    )
    if isinstance(raw_max_cloud_media, bool):
        raise ValueError("max_cloud_media_bytes must be a positive integer")
    try:
        parsed_max_cloud_media = int(raw_max_cloud_media)
    except (TypeError, ValueError) as exc:
        raise ValueError("max_cloud_media_bytes must be a positive integer") from exc
    if parsed_max_cloud_media <= 0:
        raise ValueError("max_cloud_media_bytes must be a positive integer")
    # Clamp Telegram upload limit to 49 MiB so multipart boundaries never trigger HTTP 413.
    tg_hard_media_cap = min(HARD_WORKSPACE_FILE_MAX_BYTES, 49 * 1024 * 1024)
    max_cloud_media_bytes = max(1024 * 1024, min(tg_hard_media_cap, parsed_max_cloud_media))
    raw_max_cloud_media_per_turn = raw.get(
        "max_cloud_media_per_turn",
        defaults.get("max_cloud_media_per_turn", DEFAULT_MAX_CLOUD_MEDIA_PER_TURN),
    )
    if (
        isinstance(raw_max_cloud_media_per_turn, bool)
        or not isinstance(raw_max_cloud_media_per_turn, int)
        or raw_max_cloud_media_per_turn <= 0
    ):
        raise ValueError("max_cloud_media_per_turn must be a positive integer")
    max_cloud_media_per_turn = min(MAX_MEDIA_ATTACHMENTS_PER_TURN, raw_max_cloud_media_per_turn)
    global_enable_streaming = bool(
        raw.get(
            "enable_streaming_replies",
            defaults.get("enable_streaming_replies", True),
        )
    )
    global_stream_interval = max(
        0.5,
        min(
            30.0,
            float(
                raw.get(
                    "stream_edit_interval_sec",
                    defaults.get("stream_edit_interval_sec", 1.5),
                )
            ),
        ),
    )
    global_stt = _parse_stt_config(raw.get("stt"))
    raw_log_format = raw.get("log_format", defaults.get("log_format", "text"))
    log_format = str(raw_log_format if raw_log_format is not None else "text").strip().lower()
    if log_format not in ("text", "json"):
        raise ValueError(
            f"Invalid log_format: {raw_log_format!r} (expected 'text' or 'json')"
        )
    live_preview_interval = max(
        3.0,
        min(
            30.0,
            float(raw.get("live_preview_interval_sec", defaults.get("live_preview_interval_sec", 5.0))),
        ),
    )
    live_preview_max_duration = max(
        10,
        min(
            120,
            int(
                raw.get(
                    "live_preview_max_duration_sec",
                    defaults.get("live_preview_max_duration_sec", 60),
                )
            ),
        ),
    )
    accounts: list[AccountConfig] = []
    names: set[str] = set()
    tokens: set[str] = set()
    socket_paths: dict[str, bool] = {}
    systemd_units: dict[str, bool] = {}
    profiles: set[str] = set()
    cookie_files: set[str] = set()
    allowed_user_ids_by_account: dict[str, set[int]] = {}
    allowed_chat_ids_by_account: dict[str, set[int]] = {}
    for index, item in enumerate(raw.get("accounts", [])):
        if not isinstance(item, dict):
            raise ValueError(f"accounts[{index}] must be an object")
        name = _validate_account_name(item.get("name"), f"accounts[{index}].name")
        if name in names:
            raise ValueError(f"Duplicate account name: {name!r}")
        names.add(name)

        bot_token = str(item.get("bot_token") or "").strip()
        if not bot_token:
            raise ValueError(f"accounts[{index}].bot_token is required")
        if bot_token in tokens:
            raise ValueError(f"Duplicate bot_token across accounts (accounts[{index}])")
        tokens.add(bot_token)

        raw_socket = str(item.get("socket_path") or "").strip()
        if not raw_socket:
            raise ValueError(f"accounts[{index}].socket_path is required")
        norm_socket = os.path.normpath(os.path.expanduser(raw_socket))
        allow_shared_socket = bool(item.get("allow_shared_socket", False))
        if norm_socket in socket_paths and not (allow_shared_socket and socket_paths[norm_socket]):
            raise ValueError(f"Conflicting socket_path across accounts: {raw_socket!r}")
        socket_paths[norm_socket] = allow_shared_socket

        systemd_unit = str(item.get("systemd_unit") or "").strip()
        if not systemd_unit:
            raise ValueError(f"accounts[{index}].systemd_unit is required")
        allow_shared_unit = bool(item.get("allow_shared_unit", False))
        if systemd_unit in systemd_units and not (allow_shared_unit and systemd_units[systemd_unit]):
            raise ValueError(f"Conflicting systemd_unit across accounts: {systemd_unit!r}")
        systemd_units[systemd_unit] = allow_shared_unit

        acc_allowed_users = _parse_optional_id_set(item, "allowed_user_ids", "allowed_users")
        acc_allowed_chats = _parse_optional_id_set(item, "allowed_chat_ids", "allowed_chats")
        if acc_allowed_users is not None or acc_allowed_chats is not None:
            eff_users = acc_allowed_users if acc_allowed_users is not None else set()
            eff_chats = acc_allowed_chats if acc_allowed_chats is not None else set()
        else:
            eff_users = allowed_users
            eff_chats = allowed_chats
        if not eff_users and not eff_chats:
            raise ValueError(
                "Fail-Closed: refusing to start with empty allowed_user_ids and allowed_chat_ids; "
                "configure at least one authorized Telegram user ID."
            )
        allowed_user_ids_by_account[name] = set(eff_users)
        allowed_chat_ids_by_account[name] = set(eff_chats)
        profile = item.get("web_wake_profile")
        binding = item.get("web_wake_vm_sha256", "")
        recipient = item.get("cross_channel_admin_id")
        if recipient is not None and (
            type(recipient) is not int or recipient <= 0 or recipient not in eff_users
        ):
            raise ValueError("cross_channel_admin_id must be an allowed private user")
        admin = item.get("web_wake_admin_id")
        cookie = item.get("web_wake_cookie_file") or None
        if profile:
            if (not re.fullmatch(r"muse-wake-[a-z0-9-]+", profile)
                    or not re.fullmatch("[0-9a-f]{64}", binding)
                    or profile in profiles or cookie):
                raise ValueError("Invalid or duplicate Web Wake profile binding")
            if admin is not None and (admin not in eff_users or admin <= 0):
                raise ValueError("Web Wake administrator must be an allowed private user")
            profiles.add(profile)
        if cookie:
            norm_cookie = os.path.normpath(os.path.expanduser(str(cookie)))
            if norm_cookie in cookie_files:
                raise ValueError("Duplicate web_wake_cookie_file across accounts")
            cookie_files.add(norm_cookie)
        item_legacy = item.get("allow_legacy_text_approvals")
        item_notify_native = item.get("notify_native_approvals")
        item_enable_native = item.get("enable_native_approvals")
        item_enable_screen = item.get("enable_browser_screenshots")
        item_enable_live_preview = item.get("enable_live_browser_preview")
        item_enable_cloud_media = item.get("enable_cloud_media_forwarding")
        if item_enable_cloud_media is not None and not isinstance(item_enable_cloud_media, bool):
            raise ValueError(f"Account {name}: enable_cloud_media_forwarding must be a boolean")
        item_enable_streaming = item.get("enable_streaming_replies")
        item_stream_interval = item.get("stream_edit_interval_sec")
        item_stt = _parse_stt_config(item["stt"]) if "stt" in item and item["stt"] is not None else None
        default_keep_awake_mode = _parse_keep_awake_mode(
            defaults.get("keep_awake", False), "defaults"
        )
        if "keep_awake" in item:
            item_keep_awake_mode = _parse_keep_awake_mode(
                item["keep_awake"], f"Account {name}"
            )
        else:
            item_keep_awake_mode = default_keep_awake_mode
        accounts.append(
            AccountConfig(
                name=name,
                bot_token=bot_token,
                socket_path=raw_socket,
                systemd_unit=systemd_unit,
                idle_timeout_sec=int(
                    item.get("idle_timeout_sec", defaults.get("idle_timeout_sec", 600))
                ),
                wake_timeout_sec=int(
                    item.get(
                        "wake_timeout_sec",
                        defaults.get("wake_timeout_sec", DEFAULT_WAKE_TIMEOUT_SEC),
                    )
                ),
                reply_timeout_sec=min(
                    600,
                    max(
                        10,
                        int(item.get("reply_timeout_sec", defaults.get("reply_timeout_sec", 300))),
                    ),
                ),
                use_side_chat=bool(
                    item.get("use_side_chat", defaults.get("use_side_chat", False))
                ),
                keep_awake=(item_keep_awake_mode == KEEP_AWAKE_ALWAYS),
                keep_awake_mode=item_keep_awake_mode,
                notify_on_wake=bool(
                    item.get("notify_on_wake", defaults.get("notify_on_wake", True))
                ),
                parse_mode=str(item.get("parse_mode", defaults.get("parse_mode", "HTML"))),
                ambient_max=int(
                    item.get("ambient_max", defaults.get("ambient_max", DEFAULT_AMBIENT_MAX))
                ),
                ambient_window_sec=int(
                    item.get(
                        "ambient_window_sec",
                        defaults.get("ambient_window_sec", DEFAULT_AMBIENT_WINDOW_SECS),
                    )
                ),
                web_wake_profile=profile,
                web_wake_vm_sha256=binding,
                web_wake_admin_id=admin,
                cross_channel_admin_id=recipient,
                web_wake_cookie_file=item.get("web_wake_cookie_file") or None,
                web_wake_after_sec=max(0, int(item.get("web_wake_after_sec", 15))),
                allowed_users=acc_allowed_users,
                allowed_chats=acc_allowed_chats,
                allow_legacy_text_approvals=None if item_legacy is None else bool(item_legacy),
                notify_native_approvals=(
                    None if item_notify_native is None else bool(item_notify_native)
                ),
                enable_native_approvals=(
                    None if item_enable_native is None else bool(item_enable_native)
                ),
                enable_browser_screenshots=(
                    None if item_enable_screen is None else bool(item_enable_screen)
                ),
                enable_live_browser_preview=(
                    None
                    if item_enable_live_preview is None
                    else bool(item_enable_live_preview)
                ),
                enable_cloud_media_forwarding=(
                    None
                    if item_enable_cloud_media is None
                    else bool(item_enable_cloud_media)
                ),
                enable_streaming_replies=(
                    None if item_enable_streaming is None else bool(item_enable_streaming)
                ),
                stream_edit_interval_sec=(
                    None
                    if item_stream_interval is None
                    else max(0.5, min(30.0, float(item_stream_interval)))
                ),
                stt=item_stt,
                start_cmd=item.get("start_cmd"),
                stop_cmd=item.get("stop_cmd"),
                is_active_cmd=item.get("is_active_cmd"),
            )
        )
    if not accounts:
        raise ValueError("No accounts configured in config file.")
    on_record = hooks.get("on_record_script") or raw.get("on_record_script")
    if on_record:
        on_record = os.path.expanduser(str(on_record))
    for acc in accounts:
        if (acc.allowed_chats or allowed_chats) and not acc.use_side_chat:
            log.warning(
                "[%s] Group chat allowlist is configured with use_side_chat=false: "
                "non-command @bot messages in whitelisted groups share the owner's main Muse session. "
                "Set use_side_chat=true for isolated group sessions.",
                acc.name,
            )

    raw_scheduled_jobs = raw.get("scheduled_jobs")
    if parse_scheduled_jobs is not None:
        scheduled_jobs: tuple[Any, ...] = tuple(
            parse_scheduled_jobs(
                raw_scheduled_jobs,
                allowed_accounts=set(names),
                allowed_user_ids_by_account=allowed_user_ids_by_account,
                allowed_chat_ids_by_account=allowed_chat_ids_by_account,
            )
        )
    elif raw_scheduled_jobs is None or raw_scheduled_jobs == []:
        scheduled_jobs = ()
    else:
        raise ValueError(
            "scheduled_jobs requires the muse_scheduler module to validate and run jobs"
        )

    return GatewayConfig(
        allowed_user_ids=allowed_users,
        allowed_chat_ids=allowed_chats,
        accounts=accounts,
        poll_timeout_sec=int(raw.get("poll_timeout_sec", 30)),
        watchdog_interval_sec=int(raw.get("watchdog_interval_sec", 15)),
        state_file=str(raw.get("state_file", "/var/lib/tg-muse-gateway/state.json")),
        turn_db=str(raw.get("turn_db", "/var/lib/tg-muse-gateway/turns.sqlite3")),
        no_event_stale_sec=max(
            60, int(raw.get("no_event_stale_sec") or DEFAULT_NO_EVENT_STALE_SEC)
        ),
        turn_max_sec=max(300, int(raw.get("turn_max_sec") or DEFAULT_TURN_MAX_SEC)),
        telegram_api_base=validate_telegram_api_base(
            str(raw.get("telegram_api_base", "https://api.telegram.org")),
            allowed_hosts=(
                frozenset(str(h).strip().rstrip(".").lower() for h in raw["telegram_api_allowed_hosts"] if str(h).strip())
                if isinstance(raw.get("telegram_api_allowed_hosts"), list)
                else DEFAULT_TELEGRAM_API_HOSTS
            ),
            allow_insecure_localhost=bool(raw.get("allow_insecure_localhost", False)),
        ),
        telegram_api_allowed_hosts=(
            frozenset(str(h).strip().rstrip(".").lower() for h in raw["telegram_api_allowed_hosts"] if str(h).strip())
            if isinstance(raw.get("telegram_api_allowed_hosts"), list)
            else DEFAULT_TELEGRAM_API_HOSTS
        ),
        allow_insecure_localhost=bool(raw.get("allow_insecure_localhost", False)),
        on_record_script=on_record,
        inbox_dir=os.path.expanduser(str(raw.get("inbox_dir") or DEFAULT_INBOX_DIR)),
        inbox_max_bytes=max(
            MAX_IMAGE_BYTES, int(raw.get("inbox_max_bytes") or MAX_INBOX_BYTES)
        ),
        inbox_account_quota_bytes=max(
            1, int(raw.get("inbox_account_quota_bytes") or DEFAULT_INBOX_ACCOUNT_QUOTA_BYTES)
        ),
        inbox_global_quota_bytes=max(
            1, int(raw.get("inbox_global_quota_bytes") or DEFAULT_INBOX_GLOBAL_QUOTA_BYTES)
        ),
        inbox_retention_sec=max(60, int(raw.get("inbox_retention_sec") or DEFAULT_INBOX_RETENTION_SEC)),
        inbox_group=raw.get("inbox_group") or None,
        allow_legacy_text_approvals=global_legacy_approvals,
        notify_native_approvals=global_notify_native_approvals,
        enable_native_approvals=global_enable_native_approvals,
        enable_browser_screenshots=global_enable_browser_screenshots,
        enable_live_browser_preview=global_enable_live_preview,
        enable_cloud_media_forwarding=global_enable_cloud_media,
        max_cloud_media_bytes=max_cloud_media_bytes,
        max_cloud_media_per_turn=max_cloud_media_per_turn,
        live_preview_interval_sec=live_preview_interval,
        live_preview_max_duration_sec=live_preview_max_duration,
        web_control_python=(str(raw.get("web_control_python") or "").strip() or None),
        enable_voice_entry=bool(raw.get("enable_voice_entry", False)),
        enable_streaming_replies=global_enable_streaming,
        stream_edit_interval_sec=global_stream_interval,
        stt=global_stt,
        log_format=log_format,
        scheduled_jobs=scheduled_jobs,
    )


def make_session_id(chat_id: int, thread_id: int | None, epoch: int = 0) -> str:
    """Build a deterministic RFC 4122 UUIDv5 session_id for Muse side chats.

    Muse's backend validates UUID format on side-chat session IDs (non-UUID strings
    return HTTP 400 instead of 404, preventing musegadget/service.py from creating
    a fresh side chat). UUIDv5 is 36 chars, matches ^[A-Za-z0-9-]{1,64}$, and is
    deterministic per (chat_id, thread_id, epoch).
    """
    return str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"telegram-muse-bridge:{chat_id}:{thread_id or 0}:{epoch}",
        )
    )


# Marker on the machine-generated approval receipt. Reserved for the gateway:
# any user-typed message starting with it is dropped (see _process_message).
APPROVAL_RECEIPT_PREFIX = "[审批回执"



class MuseSocketClient:
    """Talks directly to a running musegadget instance over its Unix socket."""

    def __init__(self, socket_path: str) -> None:
        self.raw_socket_path = socket_path

    @property
    def socket_path(self) -> str:
        return resolve_socket_path(self.raw_socket_path)

    async def request(self, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        target = self.socket_path
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(target, limit=MAX_SOCKET_LINE),
            timeout=min(10.0, timeout),
        )
        try:
            writer.write(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
            await asyncio.wait_for(writer.drain(), timeout=10.0)
            line = await asyncio.wait_for(reader.readline(), timeout=timeout)
            if not line:
                raise ConnectionError("musegadget socket closed without response")
            return json.loads(line.decode("utf-8"))
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def probe_ready(self) -> tuple[bool, str | None]:
        """Check if musegadget is connected and registered with Muse via `muse_name`."""
        try:
            res = await self.request({"op": "muse_name"}, timeout=3.0)
            if res.get("ok"):
                return True, res.get("muse_name")
            return False, None
        except Exception:
            return False, None

    async def send_and_wait(
        self,
        message: str,
        wait_sec: int,
        session_id: str | None = None,
        image: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"message": message, "wait": wait_sec}
        if session_id:
            payload["session_id"] = session_id
        if image:
            payload["image"] = image
        return await self.request(payload, timeout=wait_sec + 30.0)


@dataclass
class AccountRuntime:
    cfg: AccountConfig
    tg: TelegramClient | None
    sock: MuseSocketClient
    bot_username: str = ""
    bot_id: int = 0
    wake_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    chat_locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    in_flight: int = 0
    last_active_at: float = 0.0
    awake: bool = False
    muse_name: str | None = None
    # Per-(chat_id, thread_id) overrides: {"mode": "side"|"main", "epoch": int}
    chat_sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    # 0-wake group ambient buffer keyed by chat_key
    ambient_buffers: dict[str, deque[dict[str, Any]]] = field(default_factory=dict)
    # Long-lived subscribe_chat streams for this account
    hub: "SubscriptionHub | None" = None
    # Cross-process SQLite WAL lease coordinator & shared ledger reference
    lease_store: RuntimeLeaseStore | None = None
    turn_store: TaskStore | None = None
    channel: str = "telegram"

    web_waking: bool = False

    web_alert_at: float = 0

    # Keep-awake state. ``keep_awake_override`` is set by /keepawake at runtime and
    # wins over ``cfg.keep_awake_mode`` until the gateway restarts.
    keep_awake_override: bool | str | None = None
    keep_awake_holder: str | None = None
    keep_awake_task: "asyncio.Task[Any] | None" = None
    keep_awake_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    keep_awake_failures: int = 0
    keep_awake_retry_at: float = 0.0
    daemon_circuit_tripped: bool = False
    daemon_circuit_reason: str = ""
    daemon_monitor_since_wall: float = field(default_factory=time.time)
    daemon_auth_check_at: float = 0.0

    @property
    def keep_awake_mode(self) -> str:
        if self.daemon_circuit_tripped:
            return KEEP_AWAKE_OFF
        ov = self.keep_awake_override
        if ov is None:
            return self.cfg.keep_awake_mode
        if ov is True or ov == KEEP_AWAKE_ALWAYS:
            return KEEP_AWAKE_ALWAYS
        if ov == KEEP_AWAKE_DAEMON:
            return KEEP_AWAKE_DAEMON
        return KEEP_AWAKE_OFF

    @property
    def keep_awake(self) -> bool:
        return self.keep_awake_mode != KEEP_AWAKE_OFF

    async def _web_fallback(self, cookie_file: str | None) -> None:
        self.web_waking = True
        try:
            if self.cfg.web_wake_profile:
                result = await asyncio.wait_for(wake_profile(
                    self.cfg.name, self.cfg.web_wake_profile, self.cfg.web_wake_vm_sha256
                ), timeout=90)
                log.info("[%s] Web Wake result: %s", self.cfg.name, result)
                if result == "done":
                    self.web_alert_at = 0
                elif result in {"needs_login", "vm_mismatch", "access_denied", "invalid_session"}:
                    if self.tg is not None and self.cfg.web_wake_admin_id and time.monotonic() >= self.web_alert_at:
                        await self.tg.send_message(
                            self.cfg.web_wake_admin_id,
                            f"{self.cfg.name} 的 Web Wake 无法使用（{result}）。请检查独立浏览器登录和账号绑定。SDK 仍在重连。",
                        )
                        self.web_alert_at = time.monotonic() + 21600
                    elif self.tg is None:
                        log.warning("[%s] Web Wake unavailable (%s); no Telegram notifier attached", self.cfg.name, result)
            elif cookie_file:
                await asyncio.wait_for(wake_vm(self.cfg.name, cookie_file), timeout=90)
        except asyncio.TimeoutError:
            log.warning("[%s] Web Wake timed out, SDK still probing", self.cfg.name)
        except Exception as exc:
            log.warning("[%s] Web Wake unavailable (%s)", self.cfg.name, type(exc).__name__)
        finally:
            self.web_waking = False

    def _chat_key(self, chat_id: int, thread_id: int | None) -> str:
        return f"{chat_id}:{thread_id or 0}"

    def get_chat_lock(self, chat_id: int, thread_id: int | None) -> asyncio.Lock:
        key = self._chat_key(chat_id, thread_id)
        if key not in self.chat_locks:
            self.chat_locks[key] = asyncio.Lock()
        return self.chat_locks[key]

    def append_ambient(self, chat_id: int, thread_id: int | None, sender: str, text: str, ts: float | None = None) -> None:
        key = self._chat_key(chat_id, thread_id)
        buf = self.ambient_buffers.setdefault(key, deque(maxlen=max(1, self.cfg.ambient_max)))
        buf.append({"sender": sender, "text": text[:500], "ts": ts if ts is not None else time.time()})

    def pop_ambient_context(self, chat_id: int, thread_id: int | None, now: float | None = None) -> list[dict[str, Any]]:
        key = self._chat_key(chat_id, thread_id)
        buf = self.ambient_buffers.pop(key, None)
        if not buf:
            return []
        cutoff = (now if now is not None else time.time()) - self.cfg.ambient_window_sec
        return [item for item in buf if item["ts"] >= cutoff]

    def _session_pref(self, key: str) -> dict[str, Any]:
        pref = self.chat_sessions.get(key)
        if not isinstance(pref, dict):
            pref = {}
        pref.setdefault("created", {})
        pref.setdefault("labels", {})
        return pref

    @staticmethod
    def _fmt_ts(ts: Any) -> str:
        try:
            return time.strftime("%m-%d %H:%M", time.localtime(float(ts)))
        except (TypeError, ValueError, OSError):
            return "时间未知"

    def resolve_session_id(self, chat_id: int, thread_id: int | None) -> str | None:
        key = self._chat_key(chat_id, thread_id)
        pref = self.chat_sessions.get(key)
        mode = pref.get("mode") if pref else ("side" if self.cfg.use_side_chat else "main")
        if mode == "main":
            return None
        epoch = int(pref.get("epoch", 0)) if pref else 0
        return make_session_id(chat_id, thread_id, epoch)

    def start_new_session(self, chat_id: int, thread_id: int | None) -> str:
        key = self._chat_key(chat_id, thread_id)
        prev = self._session_pref(key)
        high = max(int(prev.get("max_epoch", 0)), int(prev.get("epoch", 0)))
        epoch = high + 1
        prev["created"][str(epoch)] = time.time()
        prev["mode"] = "side"
        prev["epoch"] = epoch
        prev["max_epoch"] = epoch
        self.chat_sessions[key] = prev
        return make_session_id(chat_id, thread_id, epoch)

    def select_session(self, chat_id: int, thread_id: int | None, epoch: int) -> str | None:
        key = self._chat_key(chat_id, thread_id)
        prev = self._session_pref(key)
        high = max(int(prev.get("max_epoch", 0)), int(prev.get("epoch", 0)))
        if epoch < 1 or epoch > high:
            return None
        prev["mode"] = "side"
        prev["epoch"] = epoch
        prev["max_epoch"] = high
        self.chat_sessions[key] = prev
        return make_session_id(chat_id, thread_id, epoch)

    def rename_session(self, chat_id: int, thread_id: int | None, epoch: int, label: str) -> bool:
        key = self._chat_key(chat_id, thread_id)
        prev = self._session_pref(key)
        high = max(int(prev.get("max_epoch", 0)), int(prev.get("epoch", 0)))
        if epoch < 1 or epoch > high:
            return False
        prev["labels"][str(epoch)] = label[:40]
        prev["max_epoch"] = high
        self.chat_sessions[key] = prev
        return True

    def list_sessions(self, chat_id: int, thread_id: int | None) -> tuple[list[dict[str, Any]], str, int]:
        key = self._chat_key(chat_id, thread_id)
        prev = self._session_pref(key)
        total = max(int(prev.get("max_epoch", 0)), int(prev.get("epoch", 0)))
        mode = prev.get("mode") or ("side" if self.cfg.use_side_chat else "main")
        current = int(prev.get("epoch", 0)) if mode == "side" else 0
        items: list[dict[str, Any]] = []
        for epoch in range(1, total + 1):
            items.append(
                {
                    "epoch": epoch,
                    "id": make_session_id(chat_id, thread_id, epoch),
                    "created": prev["created"].get(str(epoch)),
                    "label": prev["labels"].get(str(epoch)),
                }
            )
        return items, mode, current

    def use_main_session(self, chat_id: int, thread_id: int | None) -> None:
        key = self._chat_key(chat_id, thread_id)
        prev = self._session_pref(key)
        prev["mode"] = "main"
        self.chat_sessions[key] = prev

    async def _run_cmd(self, cmd: list[str], timeout: float = 20.0) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            raise TimeoutError(f"Command timed out: {' '.join(cmd)}")
        return (
            proc.returncode or 0,
            stdout.decode("utf-8", "replace").strip(),
            stderr.decode("utf-8", "replace").strip(),
        )

    async def is_service_active(self) -> bool:
        rc, _, _ = await self._run_cmd(self.cfg.get_is_active_cmd(), timeout=10.0)
        return rc == 0

    def _open_turns_count(self, account: str) -> int:
        if self.turn_store is not None:
            return self.turn_store.count_open(account)
        if self.lease_store is not None:
            return self.lease_store.count_open_turns(account)
        return 0

    async def _wake_as_leader(self, deadline: float | None = None) -> tuple[bool, bool]:
        log.info("[%s] Waking up %s ...", self.cfg.name, self.cfg.systemd_unit)
        rc, _, err = await self._run_cmd(self.cfg.get_start_cmd(), timeout=20.0)
        if rc != 0:
            raise RuntimeError(f"Failed to start {self.cfg.systemd_unit} (rc={rc}): {err}")

        started = time.monotonic()
        # Mark activity as soon as systemd starts the unit so a first-ever wake timeout
        # is still tracked and reaped by the idle watchdog instead of running forever.
        self.last_active_at = started
        if deadline is None:
            deadline = started + self.cfg.wake_timeout_sec
        fallback = None
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                try:
                    ready, name = await asyncio.wait_for(self.sock.probe_ready(), remaining)
                except asyncio.TimeoutError:
                    break
                if ready:
                    self.awake = True
                    self.muse_name = name
                    self.last_active_at = time.monotonic()
                    log.info(
                        "[%s] Ready (muse_name=%s, socket=%s)",
                        self.cfg.name,
                        name or "unknown",
                        self.sock.socket_path,
                    )
                    return True, True
                now = time.monotonic()
                if now >= deadline:
                    break
                if ((self.cfg.web_wake_profile or self.cfg.web_wake_cookie_file) and fallback is None
                        and now - started >= self.cfg.web_wake_after_sec):
                    fallback = asyncio.create_task(self._web_fallback(self.cfg.web_wake_cookie_file))
                # Poll fast while a warm unit is most likely to come up, then back off.
                poll = WAKE_FAST_POLL_SEC if now - started < WAKE_FAST_POLL_WINDOW_SEC else 1.0
                await asyncio.sleep(min(poll, deadline - now))
        finally:
            if fallback is not None:
                fallback.cancel()
                await asyncio.gather(fallback, return_exceptions=True)

        raise TimeoutError(
            f"{self.cfg.systemd_unit} started, but did not connect to Muse within "
            f"{self.cfg.wake_timeout_sec}s (socket={self.sock.socket_path})."
        )

    async def ensure_awake(self) -> tuple[bool, bool]:
        """Ensure musegadget service is started and registered. Returns (ready, was_woken_now)."""
        ready, name = await self.sock.probe_ready()
        if ready:
            self.awake = True
            self.muse_name = name
            self.last_active_at = time.monotonic()
            return True, False

        async with self.wake_lock:
            ready, name = await self.sock.probe_ready()
            if ready:
                self.awake = True
                self.muse_name = name
                self.last_active_at = time.monotonic()
                return True, False

            if self.lease_store is None:
                return await self._wake_as_leader()

            deadline = time.monotonic() + self.cfg.wake_timeout_sec
            coalesced_logged = False
            while True:
                lease = self.lease_store.try_acquire(
                    self.cfg.name,
                    LEASE_WAKE,
                    account=self.cfg.name,
                    channel=self.channel,
                    ttl_sec=DEFAULT_WAKE_LEASE_TTL_SEC,
                    conflict_kinds=WAKE_CONFLICTING_KINDS,
                    metadata={"unit": self.cfg.systemd_unit},
                )
                if lease is not None:
                    hb_stop = asyncio.Event()
                    hb_task = asyncio.create_task(
                        self.lease_store._heartbeat_loop(
                            self.cfg.name,
                            LEASE_WAKE,
                            lease.holder_id,
                            DEFAULT_WAKE_LEASE_TTL_SEC,
                            hb_stop,
                        )
                    )
                    try:
                        ready, name = await self.sock.probe_ready()
                        if ready:
                            self.awake = True
                            self.muse_name = name
                            self.last_active_at = time.monotonic()
                            return True, False
                        return await self._wake_as_leader(deadline=deadline)
                    finally:
                        hb_stop.set()
                        hb_task.cancel()
                        await asyncio.gather(hb_task, return_exceptions=True)
                        self.lease_store.release(self.cfg.name, LEASE_WAKE, lease.holder_id)

                # Another process holds an active wake or sleep lease: coalesce cleanly.
                if not coalesced_logged:
                    active_wake = self.lease_store.get_lease(self.cfg.name, LEASE_WAKE)
                    if active_wake is not None:
                        log.info(
                            "[%s] Suppressing duplicate wake; coalescing with %s (pid=%d)",
                            self.cfg.name,
                            active_wake.channel or active_wake.holder_id[:8],
                            active_wake.holder_pid,
                        )
                    coalesced_logged = True
                ready, name = await self.sock.probe_ready()
                if ready:
                    self.awake = True
                    self.muse_name = name
                    self.last_active_at = time.monotonic()
                    return True, False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"{self.cfg.systemd_unit} did not connect to Muse within "
                        f"{self.cfg.wake_timeout_sec}s while coalescing wake "
                        f"(socket={self.sock.socket_path})."
                    )
                await asyncio.sleep(min(0.25, remaining))

    async def _stop_service_unlocked(self, reason: str) -> bool:
        active = await self.is_service_active()
        if not active and not self.awake:
            return False
        log.info("[%s] Stopping %s (reason=%s)", self.cfg.name, self.cfg.systemd_unit, reason)
        rc, _, err = await self._run_cmd(self.cfg.get_stop_cmd(), timeout=20.0)
        if rc != 0:
            log.warning("[%s] Failed to stop %s (rc=%d): %s", self.cfg.name, self.cfg.systemd_unit, rc, err)
            return False
        self.awake = False
        self.last_active_at = 0.0
        return True

    async def sleep_now(self, reason: str = "idle") -> bool:
        async with self.wake_lock:
            if self.in_flight > 0:
                return False
            if self.lease_store is None:
                return await self._stop_service_unlocked(reason)
            async with self.lease_store.sleep_gate(
                self.cfg.name,
                channel=self.channel,
                ttl_sec=DEFAULT_SLEEP_LEASE_TTL_SEC,
                open_turns_checker=self._open_turns_count,
                metadata={"reason": reason},
            ) as (lease, block_reason):
                if lease is None:
                    log.info(
                        "[%s] Sleep blocked by cross-process gate (%s; reason=%s)",
                        self.cfg.name,
                        block_reason,
                        reason,
                    )
                    return False
                return await self._stop_service_unlocked(reason)


class TelegramNotifier:
    """Minimal delivery surface for one turn.

    One editable status line records what Muse is doing (with an optional
    inline cancel button); incremental reply text streams via ``sendMessageDraft``
    (or falls back to editing the preview/status message); each finished
    assistant message is published authoritatively via ``publish()``.
    """

    def __init__(
        self,
        rt: AccountRuntime,
        chat_id: int,
        thread_id: int | None,
        reply_to: int | None,
        status_msg_id: int | None = None,
        *,
        parse_mode: str = "HTML",
        cancel_callback_data: str | None = None,
        draft_id: int | None = None,
        cloud_media_handler: Any = None,
        cloud_media_batch_handler: Any = None,
    ) -> None:
        self.rt = rt
        self.chat_id = chat_id
        self.thread_id = thread_id
        self.reply_to = reply_to
        self.status_msg_id = status_msg_id
        self.parse_mode = parse_mode
        self.cancel_callback_data = cancel_callback_data
        self.draft_id = int(draft_id) if draft_id else (secrets.randbelow(2**31 - 1) + 1)
        self.cloud_media_handler = cloud_media_handler
        self.cloud_media_batch_handler = cloud_media_batch_handler
        self._status_text = ""
        self._using_status_for_stream = False
        self._last_preview_text = ""

    @property
    def has_status(self) -> bool:
        return self.status_msg_id is not None

    @property
    def status_id(self) -> int | None:
        return self.status_msg_id

    def _cancel_markup(self) -> dict[str, Any] | None:
        if not self.cancel_callback_data:
            return None
        return {
            "inline_keyboard": [
                [{"text": "⏹ 取消跟踪", "callback_data": self.cancel_callback_data}]
            ]
        }

    def reset_stream_state(self) -> None:
        self._using_status_for_stream = False
        self._last_preview_text = ""
        # Rotate draft_id per message so multi-message turns don't collide on Telegram's draft slot.
        self.draft_id = secrets.randbelow(2**31 - 1) + 1

    async def ensure_status(self, text: str) -> None:
        if self.status_msg_id is not None:
            await self.set_status(text)
            return
        is_terminal = text[:1] in ("✅", "⏹", "⚠️", "❌")
        prefix = "" if is_terminal else "⏳ "
        markup = None if is_terminal else self._cancel_markup()
        kwargs: dict[str, Any] = {
            "reply_to_message_id": self.reply_to,
            "thread_id": self.thread_id,
        }
        if markup is not None:
            kwargs["reply_markup"] = markup
        notice = await self.rt.tg.send_message(
            self.chat_id,
            f"{prefix}{text}",
            **kwargs,
        )
        self.status_msg_id = notice.get("message_id")
        self._status_text = text

    async def set_status(self, text: str) -> None:
        is_terminal = text[:1] in ("✅", "⏹", "⚠️", "❌")
        if self.status_msg_id is None:
            await self.ensure_status(text)
            return
        if not is_terminal and self._using_status_for_stream:
            # Keep the live fallback streaming preview intact while text is streaming.
            return
        if text == self._status_text and not is_terminal:
            return
        self._status_text = text
        if is_terminal:
            self._using_status_for_stream = False
        prefix = "" if is_terminal else "⏳ "
        markup: dict[str, Any] | None = None
        if is_terminal:
            if self.cancel_callback_data:
                markup = {"inline_keyboard": []}
        else:
            markup = self._cancel_markup()
        if markup is not None:
            await self.rt.tg.edit_message(
                self.chat_id, self.status_msg_id, f"{prefix}{text}", reply_markup=markup
            )
        else:
            await self.rt.tg.edit_message(self.chat_id, self.status_msg_id, f"{prefix}{text}")

    async def stream_draft(self, text: str) -> str:
        """Best-effort incremental streaming via sendMessageDraft with editMessageText fallback."""
        raw = str(text or "").strip()
        if not raw:
            return "noop"
        preview_header = "✍️ 正在回复…\n\n"
        max_body = TG_MAX_CHARS - len(preview_header)
        body = raw if len(raw) <= max_body else ("…" + raw[-(max_body - 1):])
        fallback_text = f"{preview_header}{body}"
        cancel_markup = self._cancel_markup()
        tg = self.rt.tg
        backoff_map = getattr(tg, "_stream_backoff_until", None)
        if isinstance(backoff_map, dict) and time.monotonic() < float(backoff_map.get(self.chat_id, 0.0)):
            return "backoff"
        has_draft_api = callable(getattr(tg, "send_message_draft", None))
        draft_supported = (
            self.chat_id > 0
            and not getattr(tg, "_draft_unsupported_bot", False)
            and (self.chat_id not in getattr(tg, "_draft_unsupported_chats", set()))
        )
        if has_draft_api and draft_supported:
            outcome = await tg.send_message_draft(
                self.chat_id,
                raw,
                draft_id=self.draft_id,
                thread_id=self.thread_id,
                fallback_message_id=None,
                fallback_reply_markup=cancel_markup,
            )
            if outcome == "draft":
                return "draft"
            if outcome != "fallback_needed":
                return outcome
            # Fallback to editMessageText using the consistent preview_header text
            # directly (never re-calling sendMessageDraft on a transient 400).
            if self.status_msg_id is not None:
                if cancel_markup is not None:
                    edited = await tg.edit_message(
                        self.chat_id,
                        self.status_msg_id,
                        fallback_text,
                        reply_markup=cancel_markup,
                    )
                else:
                    edited = await tg.edit_message(
                        self.chat_id,
                        self.status_msg_id,
                        fallback_text,
                    )
                if edited:
                    self._using_status_for_stream = True
                    self._last_preview_text = fallback_text
                    return "edit"
                return "error"
        elif has_draft_api and self.status_msg_id is not None:
            if fallback_text == self._last_preview_text:
                return "noop"
            outcome = await tg.send_message_draft(
                self.chat_id,
                fallback_text,
                draft_id=self.draft_id,
                thread_id=self.thread_id,
                fallback_message_id=self.status_msg_id,
                fallback_reply_markup=cancel_markup,
            )
            if outcome == "edit":
                self._using_status_for_stream = True
                self._last_preview_text = fallback_text
            return outcome

        if self.status_msg_id is None:
            if isinstance(backoff_map, dict) and time.monotonic() < float(backoff_map.get(self.chat_id, 0.0)):
                return "backoff"
            kwargs: dict[str, Any] = {
                "reply_to_message_id": self.reply_to,
                "thread_id": self.thread_id,
            }
            if cancel_markup is not None:
                kwargs["reply_markup"] = cancel_markup
            notice = await tg.send_message(self.chat_id, fallback_text, **kwargs)
            self.status_msg_id = notice.get("message_id")
            self._using_status_for_stream = True
            self._last_preview_text = fallback_text
            return "edit"

        if fallback_text != self._last_preview_text:
            if cancel_markup is not None:
                await tg.edit_message(
                    self.chat_id,
                    self.status_msg_id,
                    fallback_text,
                    reply_markup=cancel_markup,
                )
            else:
                await tg.edit_message(self.chat_id, self.status_msg_id, fallback_text)
            self._using_status_for_stream = True
            self._last_preview_text = fallback_text
            return "edit"
        return "noop"

    async def publish(
        self, text: str, *, first: bool, message_id: str | None = None
    ) -> None:
        for idx, chunk in enumerate(split_telegram_text(text)):
            rendered, mode = render_telegram_chunk(chunk, self.parse_mode)
            await self.rt.tg.send_message(
                self.chat_id,
                rendered,
                reply_to_message_id=self.reply_to if (first and idx == 0) else None,
                thread_id=self.thread_id,
                parse_mode=mode,
            )

    async def publish_cloud_media(self, att: MediaAttachment) -> bool:
        if self.cloud_media_handler is not None:
            return bool(await self.cloud_media_handler(att))
        await self.publish(
            format_media_fallback_notice(att),
            first=False,
            message_id=att.media_id,
        )
        return True

    async def publish_cloud_media_batch(
        self,
        items: list[tuple[str, MediaAttachment]],
        *,
        on_delivered: Any,
        is_cancelled: Any = None,
    ) -> None:
        if self.cloud_media_batch_handler is not None:
            await self.cloud_media_batch_handler(
                items,
                on_delivered=on_delivered,
                is_cancelled=is_cancelled,
            )
            return
        for media_id, att in items:
            if callable(is_cancelled) and is_cancelled():
                return
            ok = await self.publish_cloud_media(att)
            if ok is not False:
                on_delivered(media_id, att)


class Gateway(ApprovalCards):
    def __init__(self, cfg: GatewayConfig) -> None:
        self.cfg = cfg
        self.stop_event = asyncio.Event()
        self.started_at = time.monotonic()
        self.runtimes: list[AccountRuntime] = []
        self.offsets: dict[str, int] = {}
        self._confirmed: dict[str, int] = {}
        self._inflight_updates: dict[str, set[int]] = {}
        self._done_updates: dict[str, set[int]] = {}
        self._retry_updates: dict[str, dict[int, dict[str, Any]]] = {}
        self._update_failures: dict[tuple[str, int], int] = {}
        self.sessions_state: dict[str, dict[str, Any]] = {}
        self.store = TaskStore(cfg.turn_db)
        self.lease_store = RuntimeLeaseStore(
            default_lease_db_path(cfg.turn_db), turn_db_path=cfg.turn_db
        )
        self.artifact_store = ArtifactStore(Path(cfg.inbox_dir) / "_artifacts")
        self._list_native_approvals = list_native_approvals
        self._submit_native_approval = submit_native_approval
        self._capture_browser_screenshot = capture_browser_screenshot
        self._open_browser_watch_session = open_browser_watch_session
        self._fetch_workspace_file = fetch_workspace_file
        self._fetch_workspace_files = fetch_workspace_files
        self._transcribe_audio = transcribe_audio
        self.alert_store: Any = None
        self.scheduler_store: Any = None
        self.scheduler: Any = None
        self.session_locks: dict[str, asyncio.Lock] = {}
        self._callback_claims: dict[tuple[str, str], str] = {}
        self._handler_tasks: set[asyncio.Task] = set()
        # Fire-and-forget work (e.g. on_record hooks) that must outlive its caller.
        self._background_tasks: set[asyncio.Task] = set()
        self._on_record_sem: asyncio.Semaphore | None = None
        self._active_watches: dict[tuple[str, int, int | None], dict[str, Any]] = {}
        self._watch_tokens: dict[str, tuple[str, int, int | None]] = {}
        self._active_turns: dict[tuple[str, int, int | None], dict[str, Any]] = {}
        self._cancel_tokens: dict[str, tuple[str, int, int | None]] = {}
        self._load_state()

    def _spawn_guard(self, rt: AccountRuntime, upd_id: int, upd: dict, handler) -> None:
        task = asyncio.create_task(self._guard_update(rt, upd_id, upd, handler))
        self._handler_tasks.add(task)
        task.add_done_callback(self._handler_tasks.discard)

    async def _guard_update(self, rt: AccountRuntime, upd_id: int, upd: dict, handler) -> None:
        """Run one update handler without ever losing or pinning the watermark.

        A failed id is kept as a *gap* (it still blocks the watermark) and
        retried with backoff via Telegram redelivery. Only after three failures
        is it confirmed and the user told, so a transient bug cannot silently
        drop a message nor freeze the whole chat.
        """
        account = rt.cfg.name
        try:
            await handler
        except asyncio.CancelledError:
            raise
        except Exception:
            self._inflight_updates.get(account, set()).discard(upd_id)
            # An update that was already confirmed (offset advanced past it) will
            # never be redelivered by Telegram. Putting it into retry would pin
            # the watermark forever. A post-confirm turn failure is recovered by
            # resume/redelivery instead, so drop it here.
            confirmed = self._confirmed.get(account, 0)
            already = upd_id <= confirmed
            if not already:
                try:
                    already = self.store.was_processed(account, upd_id)
                except Exception:
                    already = False
            if already:
                self._retry_updates.get(account, {}).pop(upd_id, None)
                self._update_failures.pop((account, upd_id), None)
                log.warning(
                    "[%s] update %s failed after confirm; turn recovery will handle it",
                    account, upd_id,
                )
                return
            key = (account, upd_id)
            failures = self._update_failures.get(key, 0) + 1
            self._update_failures[key] = failures
            log.exception("[%s] update %s failed (%d/3)", account, upd_id, failures)
            if failures >= 3:
                self._update_failures.pop(key, None)
                self._retry_updates.get(account, {}).pop(upd_id, None)
                self._confirm_update(account, upd_id)
                await self._notify_update_failed(rt, upd, upd_id)
            else:
                self._retry_updates.setdefault(account, {})[upd_id] = {
                    "upd": upd,
                    "failures": failures,
                    "next_at": time.monotonic() + 2.0 * failures,
                }

    async def _notify_update_failed(self, rt: AccountRuntime, upd: dict, upd_id: int) -> None:
        msg = upd.get("message") or (upd.get("callback_query") or {}).get("message") or {}
        chat = msg.get("chat") or {}
        chat_id = chat.get("id")
        if chat_id is None:
            return
        try:
            await rt.tg.send_message(
                int(chat_id),
                f"❌ 这条消息（update {upd_id}）连续处理失败，已跳过，请重新发一次。",
                thread_id=msg.get("message_thread_id"),
            )
        except Exception:
            log.warning("[%s] could not notify failed update %s", rt.cfg.name, upd_id)

    def _confirm_update(self, account: str, upd_id: int | None) -> None:
        """Advance the persisted Telegram offset once an update is durably handled.

        Telegram treats ``offset=N`` as "I have consumed everything below N" and
        will never send those updates again. Persisting the offset the moment an
        update is *read* therefore turns a crash mid-handling into a lost user
        message. We keep the read cursor in memory and only persist a watermark
        that all earlier updates have actually reached. Failed-but-retrying ids
        block the watermark just like in-flight ones.
        """
        if upd_id is None:
            return
        upd_id = int(upd_id)
        # Durable dedup first: even if the state file write below fails, a
        # redelivery of this update is recognised and never executed twice.
        try:
            self.store.note_processed(account, upd_id)
        except Exception:
            log.warning("[%s] could not record processed update %s", account, upd_id)
        pending = self._inflight_updates.setdefault(account, set())
        pending.discard(upd_id)
        retry = self._retry_updates.setdefault(account, {})
        retry.pop(upd_id, None)
        # Purge any stale retry id already at/below the confirmed watermark; it
        # can never be redelivered and must not pin the watermark.
        confirmed = self._confirmed.get(account, 0)
        for stale in [i for i in retry if i <= confirmed]:
            retry.pop(stale, None)
            self._update_failures.pop((account, stale), None)
        done = self._done_updates.setdefault(account, set())
        done.add(upd_id)
        blockers = pending | set(retry)
        watermark = min(blockers) - 1 if blockers else max(done)
        if watermark > self._confirmed.get(account, 0):
            self._confirmed[account] = watermark
            self.offsets[account] = watermark + 1
            for old in [i for i in done if i <= watermark]:
                done.discard(old)
            self._save_state()

    def get_session_lock(self, account: str, session_id: str | None) -> asyncio.Lock:
        """Serialize turns per Muse chat.

        Events on a shared chat carry no request id, only a parent message id.
        Running two turns on one chat at once would make attribution ambiguous,
        so the second waits instead of interleaving.
        """
        key = f"{account}:{session_id or '__main__'}"
        if key not in self.session_locks:
            self.session_locks[key] = asyncio.Lock()
        return self.session_locks[key]

    def _load_state(self) -> None:
        p = Path(self.cfg.state_file)
        if not p.exists():
            return
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            self.offsets = {str(k): int(v) for k, v in data.get("offsets", {}).items()}
            # The persisted offset is a *confirmation watermark*, not "the last
            # update we happened to see". Telegram drops every update below it,
            # so it may only advance once the update is durably handled.
            self._confirmed = {name: max(0, off - 1) for name, off in self.offsets.items()}
            sessions = data.get("sessions", {})
            if isinstance(sessions, dict):
                self.sessions_state = sessions
        except Exception as exc:
            log.warning("Could not load state file %s: %s", p, exc)

    def _remember_sessions(self, rt: AccountRuntime) -> None:
        self.sessions_state[rt.cfg.name] = rt.chat_sessions
        self._save_state()

    def _save_state(self) -> bool:
        p = Path(self.cfg.state_file)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            payload = {
                "offsets": {
                    name: self._confirmed[name] + 1
                    for name in self.offsets
                    if self._confirmed.get(name, 0) > 0
                },
                "sessions": self.sessions_state,
            }
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            tmp.replace(p)
            try:
                dir_fd = os.open(str(p.parent), os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
            return True
        except Exception as exc:
            log.warning("Could not save state file %s: %s", p, exc)
            return False

    @staticmethod
    def _parse_int_id(value: Any) -> int | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _effective_acl(
        self, rt: AccountRuntime | AccountConfig | None = None
    ) -> tuple[set[int], set[int]]:
        cfg = rt.cfg if isinstance(rt, AccountRuntime) else rt
        if cfg is not None and (cfg.allowed_users is not None or cfg.allowed_chats is not None):
            return (
                set(cfg.allowed_users) if cfg.allowed_users is not None else set(),
                set(cfg.allowed_chats) if cfg.allowed_chats is not None else set(),
            )
        return self.cfg.allowed_user_ids, self.cfg.allowed_chat_ids

    def _legacy_text_approvals_enabled(self, rt: AccountRuntime) -> bool:
        if rt.cfg.allow_legacy_text_approvals is not None:
            return bool(rt.cfg.allow_legacy_text_approvals)
        return bool(self.cfg.allow_legacy_text_approvals)

    def _native_approval_notices_enabled(self, rt: AccountRuntime) -> bool:
        if rt.cfg.notify_native_approvals is not None:
            return bool(rt.cfg.notify_native_approvals)
        return bool(self.cfg.notify_native_approvals)

    def _native_approvals_enabled(self, rt: AccountRuntime) -> bool:
        if rt.cfg.enable_native_approvals is not None:
            return bool(rt.cfg.enable_native_approvals)
        return bool(self.cfg.enable_native_approvals)

    def _streaming_replies_enabled(self, rt: AccountRuntime) -> bool:
        if rt.cfg.enable_streaming_replies is not None:
            return bool(rt.cfg.enable_streaming_replies)
        return bool(self.cfg.enable_streaming_replies)

    def _stream_edit_interval_sec(self, rt: AccountRuntime) -> float:
        if rt.cfg.stream_edit_interval_sec is not None:
            return max(0.5, min(30.0, float(rt.cfg.stream_edit_interval_sec)))
        return max(0.5, min(30.0, float(self.cfg.stream_edit_interval_sec)))

    # ------------------------------------------------------------------
    # Always-on (keep_awake) mode
    # ------------------------------------------------------------------
    def _keep_awake_lease_ttl_sec(self) -> float:
        return max(
            DEFAULT_KEEP_AWAKE_LEASE_TTL_SEC,
            float(self.cfg.watchdog_interval_sec) * 3.0,
        )

    async def _read_unit_recent_logs(self, rt: AccountRuntime, *, since_wall: float) -> str:
        """Read bounded recent journalctl lines for a systemd-managed musegadget unit."""
        if (
            rt.cfg.start_cmd is not None
            or not _SAFE_SYSTEMD_UNIT_RE.fullmatch(rt.cfg.systemd_unit)
            or shutil.which("journalctl") is None
        ):
            return ""
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                "journalctl",
                "--no-pager",
                "--output=cat",
                "-u",
                rt.cfg.systemd_unit,
                "--since",
                f"@{int(max(0, since_wall))}",
                "-n",
                "80",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            assert proc.stdout is not None
            buf = bytearray()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 5.0
            while len(buf) < 65536:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                chunk = await asyncio.wait_for(
                    proc.stdout.read(min(8192, 65536 - len(buf))),
                    timeout=remaining,
                )
                if not chunk:
                    break
                buf.extend(chunk)
            await asyncio.wait_for(proc.wait(), timeout=2.0)
            if proc.returncode != 0:
                return ""
            return buf.decode("utf-8", "replace")
        except Exception:
            return ""
        finally:
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                except Exception:
                    pass

    async def _trip_daemon_circuit_breaker_locked(
        self, rt: AccountRuntime, reason: str
    ) -> None:
        """Trip the auth circuit breaker, release lease FIRST, stop unit, and alert admin."""
        rt.daemon_circuit_tripped = True
        rt.daemon_circuit_reason = reason
        # Release LEASE_KEEP_AWAKE before sleep_now() so our own lease never blocks stopping.
        await self._release_keep_awake_locked(rt)
        try:
            await rt.sleep_now(reason=f"auth circuit breaker: {reason}")
        except Exception:
            log.warning("[%s] circuit breaker failed to stop unit", rt.cfg.name, exc_info=True)
        log.error(
            "[%s] keep_awake auth circuit breaker TRIPPED (%s); stopped %s and paused keep_awake",
            rt.cfg.name,
            reason,
            rt.cfg.systemd_unit,
        )
        admin_id = self._admin_chat_id_for(rt)
        if admin_id is not None and rt.tg is not None:
            try:
                await rt.tg.send_message(
                    admin_id,
                    f"🛑 Muse「{rt.cfg.name}」触发鉴权异常熔断（{reason}）。\n"
                    f"已自动停止 {rt.cfg.systemd_unit} 并暂停常驻模式，避免继续重试触发风控。\n"
                    "请检查账号登录/配对状态，确认恢复后再发送 /keepawake daemon 或 /keepawake default 重新启用。",
                )
            except Exception:
                log.warning("[%s] failed to send circuit breaker admin alert", rt.cfg.name)

    async def _maintain_keep_awake(self, rt: AccountRuntime) -> None:
        """Hold the cross-channel keep_awake lease and maintain the selected mode.

        - ``daemon``: keep the ``musegadget`` unit running passively so cloud-woken VMs
          auto-connect without calling ``ensure_awake()`` or Web Wake Chromium.
        - ``always``: hold the lease and proactively prewarm via ``ensure_awake()``.
        Both modes run a bounded auth-rejection circuit breaker on running-but-not-ready
        units so revoked/401 accounts never spin retrying forever.
        """
        async with rt.keep_awake_lock:
            lease_store = rt.lease_store or self.lease_store
            mode = rt.keep_awake_mode
            if mode == KEEP_AWAKE_OFF:
                await self._release_keep_awake_locked(rt)
                rt.keep_awake_failures = 0
                rt.keep_awake_retry_at = 0.0
                return

            now_mono = time.monotonic()
            if now_mono >= rt.daemon_auth_check_at:
                rt.daemon_auth_check_at = now_mono + DAEMON_AUTH_CHECK_INTERVAL_SEC
                try:
                    active = await rt.is_service_active()
                except Exception:
                    active = False
                if active:
                    try:
                        ready, _ = await rt.sock.probe_ready()
                    except Exception:
                        ready = False
                    if not ready:
                        since_wall = max(rt.daemon_monitor_since_wall, time.time() - 600.0)
                        logs = await self._read_unit_recent_logs(rt, since_wall=since_wall)
                        tripped, reason = classify_daemon_auth_logs(logs)
                        if tripped:
                            await self._trip_daemon_circuit_breaker_locked(rt, reason)
                            return

            ttl_sec = self._keep_awake_lease_ttl_sec()
            if lease_store is not None:
                held = False
                if rt.keep_awake_holder:
                    try:
                        held = await asyncio.to_thread(
                            lease_store.heartbeat,
                            rt.cfg.name,
                            LEASE_KEEP_AWAKE,
                            rt.keep_awake_holder,
                            ttl_sec=ttl_sec,
                        )
                    except Exception:
                        log.debug("[%s] keep_awake heartbeat failed", rt.cfg.name, exc_info=True)
                if not held:
                    try:
                        lease = await asyncio.to_thread(
                            lease_store.try_acquire,
                            rt.cfg.name,
                            LEASE_KEEP_AWAKE,
                            account=rt.cfg.name,
                            holder_id=rt.keep_awake_holder or uuid.uuid4().hex,
                            channel=rt.channel,
                            ttl_sec=ttl_sec,
                            metadata={"source": "keep_awake", "mode": mode},
                        )
                    except Exception:
                        log.warning("[%s] keep_awake lease acquire failed", rt.cfg.name, exc_info=True)
                        lease = None
                    rt.keep_awake_holder = lease.holder_id if lease is not None else rt.keep_awake_holder
            rt.last_active_at = time.monotonic()
            if rt.keep_awake_task is not None and not rt.keep_awake_task.done():
                return
            if time.monotonic() < rt.keep_awake_retry_at:
                return
            if mode == KEEP_AWAKE_DAEMON:
                rt.keep_awake_task = asyncio.create_task(self._keep_awake_daemon_ensure(rt))
            else:
                rt.keep_awake_task = asyncio.create_task(self._keep_awake_prewarm(rt))

    async def _keep_awake_daemon_ensure(self, rt: AccountRuntime) -> None:
        """Keep ``musegadget`` running passively without ever invoking ``ensure_awake()``."""
        try:
            active = await rt.is_service_active()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            rt.keep_awake_failures += 1
            delay = min(
                KEEP_AWAKE_RETRY_MAX_SEC,
                KEEP_AWAKE_RETRY_BASE_SEC * (2 ** (rt.keep_awake_failures - 1)),
            )
            rt.keep_awake_retry_at = time.monotonic() + delay
            log.warning(
                "[%s] keep_awake=daemon status probe failed (%s); retry in %ds",
                rt.cfg.name,
                type(exc).__name__,
                int(delay),
            )
            return
        if active:
            try:
                ready, name = await rt.sock.probe_ready()
            except asyncio.CancelledError:
                raise
            except Exception:
                ready, name = False, None
            rt.awake = ready
            if ready and name:
                rt.muse_name = name
            if (
                ready
                and rt.hub is not None
                and (self._native_approvals_enabled(rt) or self._native_approval_notices_enabled(rt))
            ):
                try:
                    rt.hub.get(None)
                except Exception:
                    log.debug("[%s] keep_awake=daemon hub attach failed", rt.cfg.name, exc_info=True)
            rt.keep_awake_failures = 0
            rt.keep_awake_retry_at = 0.0
            return
        try:
            rc, _, err = await rt._run_cmd(rt.cfg.get_start_cmd(), timeout=20.0)
            if rc != 0:
                raise RuntimeError(f"start_cmd rc={rc}: {err}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            rt.keep_awake_failures += 1
            delay = min(
                KEEP_AWAKE_RETRY_MAX_SEC,
                KEEP_AWAKE_RETRY_BASE_SEC * (2 ** (rt.keep_awake_failures - 1)),
            )
            rt.keep_awake_retry_at = time.monotonic() + delay
            log.warning(
                "[%s] keep_awake=daemon start failed (%s); retry in %ds",
                rt.cfg.name,
                exc,
                int(delay),
            )
            return
        rt.keep_awake_failures = 0
        rt.keep_awake_retry_at = 0.0
        log.info(
            "[%s] keep_awake=daemon: started %s (passive mode, no Web Wake)",
            rt.cfg.name,
            rt.cfg.systemd_unit,
        )

    async def _keep_awake_prewarm(self, rt: AccountRuntime) -> None:
        try:
            ready, woke_now = await rt.ensure_awake()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            rt.keep_awake_failures += 1
            delay = min(
                KEEP_AWAKE_RETRY_MAX_SEC,
                KEEP_AWAKE_RETRY_BASE_SEC * (2 ** (rt.keep_awake_failures - 1)),
            )
            rt.keep_awake_retry_at = time.monotonic() + delay
            log.warning(
                "[%s] keep_awake prewarm failed (%s); retry in %ds",
                rt.cfg.name,
                exc,
                int(delay),
            )
            return
        if not ready:
            return
        rt.keep_awake_failures = 0
        rt.keep_awake_retry_at = 0.0
        if woke_now:
            log.info("[%s] keep_awake: Muse connection prewarmed", rt.cfg.name)
        if rt.hub is not None and self._native_approvals_enabled(rt):
            try:
                rt.hub.get(None)
            except Exception:
                log.debug("[%s] keep_awake hub attach failed", rt.cfg.name, exc_info=True)

    async def _release_keep_awake_locked(self, rt: AccountRuntime) -> None:
        task = rt.keep_awake_task
        rt.keep_awake_task = None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        holder = rt.keep_awake_holder
        rt.keep_awake_holder = None
        lease_store = rt.lease_store or self.lease_store
        if holder and lease_store is not None:
            try:
                await asyncio.to_thread(
                    lease_store.release, rt.cfg.name, LEASE_KEEP_AWAKE, holder
                )
            except Exception:
                log.debug("[%s] keep_awake lease release failed", rt.cfg.name, exc_info=True)

    async def _release_keep_awake(self, rt: AccountRuntime) -> None:
        async with rt.keep_awake_lock:
            await self._release_keep_awake_locked(rt)

    @staticmethod
    def _fmt_duration(seconds: float) -> str:
        seconds = int(max(0, seconds))
        days, rem = divmod(seconds, 86400)
        hours, rem = divmod(rem, 3600)
        minutes, secs = divmod(rem, 60)
        if days:
            return f"{days}天{hours}小时"
        if hours:
            return f"{hours}小时{minutes}分"
        if minutes:
            return f"{minutes}分{secs}秒"
        return f"{secs}秒"

    async def _build_ping_text(self, rt: AccountRuntime) -> str:
        """Latency probe for /ping. Never wakes Muse: it only probes an already-running unit."""
        t0 = time.monotonic()
        try:
            await rt.tg.get_me()
            tg_line = f"✅ {int((time.monotonic() - t0) * 1000)} ms"
        except Exception as exc:
            tg_line = f"❌ {type(exc).__name__}"
        try:
            active = await rt.is_service_active()
        except Exception:
            active = False
        if active:
            t1 = time.monotonic()
            ready, name = await rt.sock.probe_ready()
            ms = int((time.monotonic() - t1) * 1000)
            if ready:
                muse_line = f"✅ {ms} ms ({name or rt.cfg.name})"
            elif rt.keep_awake_mode == KEEP_AWAKE_DAEMON:
                muse_line = f"🟡 被动常驻中（等待云端 VM 唤醒或发消息唤醒，{ms} ms）"
            else:
                muse_line = f"🟡 服务运行中，尚未就绪（{ms} ms）"
        else:
            muse_line = "💤 已休眠（发消息自动唤醒）"
        if rt.daemon_circuit_tripped:
            mode = f"🛑 熔断暂停（{rt.daemon_circuit_reason}）"
        elif rt.keep_awake_mode == KEEP_AWAKE_DAEMON:
            mode = "🔌 被动常驻（仅保持 musegadget 运行，不主动唤醒云端 VM）"
        elif rt.keep_awake_mode == KEEP_AWAKE_ALWAYS:
            mode = "⚡ 常驻在线（主动预热）"
        else:
            mode = f"按需唤醒（空闲 {rt.cfg.idle_timeout_sec}s 休眠）"
        return (
            f"🏓 Pong · {rt.cfg.name}\n"
            f"Telegram API：{tg_line}\n"
            f"Muse 连接：{muse_line}\n"
            f"模式：{mode}\n"
            f"网关运行时长：{self._fmt_duration(time.monotonic() - self.started_at)}\n"
            f"进行中的回复：{rt.in_flight}"
        )

    def _build_bot_commands(self, rt: AccountRuntime) -> list[dict[str, str]]:
        """Build the per-account native Telegram '/' menu matching enabled features."""
        commands = [
            {"command": "status", "description": "查看 Muse 唤醒/休眠状态与会话"},
            {"command": "ping", "description": "测速：Telegram 与 Muse 连接延迟（不唤醒）"},
            {"command": "sleep", "description": "立即休眠并断开 Muse 连接"},
            {"command": "cancel", "description": "取消当前进行中的回复跟踪"},
            {"command": "sessions", "description": "查看所有侧会话列表"},
            {"command": "use", "description": "切换到指定序号的侧会话"},
            {"command": "new", "description": "新建一个隔离侧会话"},
            {"command": "rename", "description": "给指定侧会话重命名"},
            {"command": "main", "description": "切回 Muse 主对话"},
            {"command": "keepawake", "description": "常驻模式：daemon / on / off / default"},
        ]
        if self._native_approvals_enabled(rt) or self._native_approval_notices_enabled(rt):
            commands.append(
                {"command": "approvals", "description": "查看并处理 Muse 原生审批"}
            )
        if self._browser_screenshots_enabled(rt):
            commands.append(
                {"command": "screen", "description": "抓取 Muse 云端浏览器当前截图"}
            )
        if self._live_browser_preview_enabled(rt):
            commands.append(
                {"command": "watch", "description": "低帧率原地实时预览云端浏览器（默认30秒）"}
            )
        return commands

    def _build_help_text(self, rt: AccountRuntime) -> str:
        """Build dynamic /start & /help text strictly aligned with enabled bot commands."""
        usage_overrides = {
            "cancel": "/cancel（或 /stop） — 取消当前进行中的回复跟踪",
            "use": "/use <序号> — 切换到指定侧会话（0 = 主对话）",
            "rename": "/rename <序号> <名称> — 给侧会话起名",
            "watch": "/watch [秒数] — 低帧率原地实时预览云端浏览器（默认30秒）",
            "keepawake": "/keepawake [daemon|on|off|default] — 常驻模式（daemon=被动等 VM 醒，推荐；on=主动预热）",
        }
        cmd_lines = [
            usage_overrides.get(c["command"], f"/{c['command']} — {c['description']}")
            for c in self._build_bot_commands(rt)
        ]
        return (
            f"Muse 按需唤醒网关 · 账号 {rt.cfg.name}\n\n"
            "直接发文字、图片或文件（≤20 MiB）即可自动唤醒 Muse 并对话，空闲后自动断连休眠。\n"
            "云 VM 休眠后首次唤醒需 2–10 分钟（冷启动），等待期间我会持续更新进度。\n"
            "文件会下载到本机 inbox，并把绝对路径交给 Muse 用 file.read / system.run 读取。\n"
            "可用命令（不会唤醒 Muse）：\n"
            + "\n".join(cmd_lines)
        )

    @staticmethod
    def _parse_turn_cancel_callback_data(data: str) -> str | None:
        m = re.fullmatch(r"tc:([A-Za-z0-9_-]{8,64})", str(data or "").strip())
        return m.group(1) if m else None

    def _register_active_turn(
        self,
        rt: AccountRuntime,
        chat_id: int,
        thread_id: int | None,
        session_id: str | None,
        *,
        submitted: bool = False,
    ) -> dict[str, Any]:
        key = (rt.cfg.name, chat_id, thread_id)
        token = secrets.token_urlsafe(12)
        entry: dict[str, Any] = {
            "key": key,
            "account": rt.cfg.name,
            "chat_id": chat_id,
            "thread_id": thread_id,
            "session_id": session_id,
            "token": token,
            "cancel_event": asyncio.Event(),
            "driver": None,
            "notifier": None,
            "turn_id": None,
            "submitted": bool(submitted),
            "cancelled": False,
        }
        old = self._active_turns.get(key)
        if old is not None and old.get("token"):
            self._cancel_tokens.pop(old["token"], None)
        self._active_turns[key] = entry
        self._cancel_tokens[token] = key
        return entry

    def _unregister_active_turn(self, entry: dict[str, Any] | None) -> None:
        if not entry:
            return
        key = entry.get("key")
        token = entry.get("token")
        if key is not None and self._active_turns.get(key) is entry:
            self._active_turns.pop(key, None)
        if token and self._cancel_tokens.get(token) == key:
            self._cancel_tokens.pop(token, None)

    def _cancel_active_turn(
        self,
        rt: AccountRuntime,
        chat_id: int,
        thread_id: int | None,
        *,
        reason: str = "user_cancel",
    ) -> tuple[bool, bool]:
        """Trigger local cancellation for the active turn in (account, chat_id, thread_id).

        Returns ``(found_and_cancelled, was_submitted)``.
        """
        key = (rt.cfg.name, chat_id, thread_id)
        entry = self._active_turns.get(key)
        if entry is None or entry.get("cancelled"):
            return False, False
        entry["cancelled"] = True
        entry["cancel_event"].set()
        driver = entry.get("driver")
        if driver is not None:
            driver.request_cancel(reason=reason)
        was_submitted = bool(entry.get("submitted")) or bool(
            driver is not None and getattr(driver, "send_started", False)
        )
        return True, was_submitted

    @staticmethod
    async def _await_or_cancel(coro: Any, cancel_event: asyncio.Event | None) -> tuple[bool, Any]:
        """Run ``coro`` until completion or ``cancel_event`` fires.

        Returns ``(cancelled, result)``. When cancelled, the inner task is
        cancelled and awaited before returning so no background work leaks.
        """
        if cancel_event is None:
            return False, await coro
        if cancel_event.is_set():
            coro.close()
            return True, None
        work_task = asyncio.create_task(coro)
        cancel_task = asyncio.create_task(cancel_event.wait())
        try:
            done, pending = await asyncio.wait(
                (work_task, cancel_task),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if work_task in done and not work_task.cancelled():
                return False, work_task.result()
            return True, None
        except BaseException:
            for t in (work_task, cancel_task):
                if not t.done():
                    t.cancel()
            await asyncio.gather(work_task, cancel_task, return_exceptions=True)
            raise

    @staticmethod
    def _sanitize_stt_transcript(transcript: str) -> str:
        """Neutralize forged gateway prefixes/headers in untrusted STT output."""
        cleaned = str(transcript or "").strip()
        if not cleaned:
            return ""
        for marker in (
            APPROVAL_RECEIPT_PREFIX,
            "[群聊近期上下文]",
            "[当前向你提问]",
        ):
            cleaned = cleaned.replace(marker, "[filtered]")
        cleaned = re.sub(
            r"</?\s*untrusted_voice_transcript\b[^>]*>",
            "[filtered]",
            cleaned,
            flags=re.IGNORECASE,
        )
        return cleaned.strip()

    async def _maybe_transcribe_audio(
        self, rt: AccountRuntime, path: Path
    ) -> str | None:
        """Run optional STT on downloaded Telegram voice/audio when opted in."""
        stt_cfg = rt.cfg.stt if rt.cfg.stt is not None else self.cfg.stt
        if stt_cfg is None:
            return None
        enabled = (
            bool(stt_cfg.get("enabled", False))
            if isinstance(stt_cfg, dict)
            else bool(getattr(stt_cfg, "enabled", False))
        )
        if not enabled:
            return None
        fn = self._transcribe_audio
        if fn is None:
            log.warning(
                "[%s] STT enabled but muse_stt module is unavailable; falling back to inbox path",
                rt.cfg.name,
            )
            return None
        try:
            call_cfg = (
                STTConfig.from_dict(stt_cfg)
                if isinstance(stt_cfg, dict) and STTConfig is not None and fn is transcribe_audio
                else stt_cfg
            )
            transcript = await fn(path, call_cfg)
        except Exception as exc:
            log.warning(
                "[%s] STT transcription failed (%s); falling back to inbox path",
                rt.cfg.name,
                type(exc).__name__,
            )
            return None
        if not isinstance(transcript, str):
            return None
        cleaned = transcript.strip()
        return cleaned or None

    def _get_alert_store(self) -> Any:
        if self.alert_store is not None:
            return self.alert_store
        if ChannelAlertStore is None or default_alert_db_path is None:
            return None
        try:
            self.alert_store = ChannelAlertStore(default_alert_db_path(self.cfg.turn_db))
        except Exception:
            log.warning("Could not initialize ChannelAlertStore (non-fatal)", exc_info=True)
            return None
        return self.alert_store

    def _admin_chat_id_for(self, rt: AccountRuntime) -> int | None:
        eff_users, _ = self._effective_acl(rt)
        admin_id = self._parse_int_id(rt.cfg.web_wake_admin_id)
        if admin_id is not None and admin_id > 0:
            if admin_id in eff_users:
                return admin_id
            log.warning(
                "[%s] Ignoring web_wake_admin_id=%s not in allowed_user_ids",
                rt.cfg.name,
                admin_id,
            )
        positive_users = sorted(uid for uid in eff_users if uid > 0)
        return positive_users[0] if positive_users else None

    def _format_channel_alert(self, rt: AccountRuntime, alert: dict[str, Any]) -> str:
        event = str(alert.get("event") or "alert").strip()
        source = str(alert.get("source_channel") or "unknown").strip()
        account = str(alert.get("account") or rt.cfg.name).strip()
        raw_detail = str(alert.get("detail") or "")
        if sanitize_alert_detail is not None:
            safe_detail = sanitize_alert_detail(raw_detail, max_len=500)
        else:
            safe_detail = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+", " ", raw_detail).strip()[:500]
        safe_detail = redact_secrets(safe_detail, (rt.cfg.bot_token,))
        titles = {
            "session_expired": "⚠️ 微信通道登录已失效（session_expired）",
            "poll_failed": "⚠️ 微信通道轮询异常（poll_failed）",
            "recovered": "✅ 微信通道已恢复正常（recovered）",
        }
        title = titles.get(event, f"🔔 跨通道告警（{event}）")
        lines = [
            title,
            f"来源：{source} · 账号：{account}",
        ]
        if safe_detail:
            lines.append(f"详情：{safe_detail}")
        if event == "session_expired":
            lines.append("请重新扫码登录微信通道（wechat-bridge/login.py）。")
        return "\n".join(lines)

    async def _relay_channel_alerts(self) -> int:
        """Poll cross-channel alerts (e.g. WeChat session expiry) and push to account admin."""
        store = self._get_alert_store()
        if store is None:
            return 0
        routable_runtimes: dict[str, tuple[AccountRuntime, int]] = {}
        for rt in self.runtimes:
            admin_id = self._admin_chat_id_for(rt)
            if admin_id is not None:
                routable_runtimes[rt.cfg.name] = (rt, admin_id)
        if not routable_runtimes:
            return 0
        delivered = 0
        # Query per routable account so unroutable/foreign accounts or a single
        # failing admin DM can never head-of-line starve other accounts' alerts.
        supports_accounts = True
        for acct_name, (rt, admin_id) in routable_runtimes.items():
            try:
                if supports_accounts:
                    try:
                        alerts = store.list_undelivered("telegram", limit=20, accounts=(acct_name,))
                    except TypeError:
                        supports_accounts = False
                        alerts = store.list_undelivered("telegram", limit=20)
                else:
                    alerts = store.list_undelivered("telegram", limit=20)
            except Exception:
                log.warning("Could not read channel alerts (non-fatal)", exc_info=True)
                continue
            for alert in alerts:
                if not isinstance(alert, dict):
                    continue
                alert_id = alert.get("id")
                account = str(alert.get("account") or "").strip()
                if account != acct_name or alert_id is None:
                    continue
                text = self._format_channel_alert(rt, alert)
                try:
                    await rt.tg.send_message(admin_id, text)
                except Exception as exc:
                    log.warning(
                        "[%s] failed to relay channel alert %s to admin %s: %s",
                        rt.cfg.name,
                        alert_id,
                        admin_id,
                        redact_secrets(str(exc), (rt.cfg.bot_token,)),
                    )
                    continue
                try:
                    store.mark_delivered(int(alert_id), "telegram")
                    delivered += 1
                except Exception:
                    log.warning(
                        "[%s] failed to mark channel alert %s delivered",
                        rt.cfg.name,
                        alert_id,
                        exc_info=True,
                    )
        return delivered

    async def _sync_bot_commands(self, rt: AccountRuntime) -> None:
        commands = self._build_bot_commands(rt)
        try:
            await rt.tg.set_my_commands(commands)
            log.info(
                "[%s] Synced %d Telegram native commands: %s",
                rt.cfg.name,
                len(commands),
                ", ".join(f"/{c['command']}" for c in commands),
            )
        except Exception as exc:
            log.warning("[%s] setMyCommands failed (non-fatal): %s", rt.cfg.name, exc)

    def _browser_screenshots_enabled(self, rt: AccountRuntime) -> bool:
        if rt.cfg.enable_browser_screenshots is not None:
            return bool(rt.cfg.enable_browser_screenshots)
        return bool(self.cfg.enable_browser_screenshots)

    def _live_browser_preview_enabled(self, rt: AccountRuntime) -> bool:
        if rt.cfg.enable_live_browser_preview is not None:
            return bool(rt.cfg.enable_live_browser_preview)
        return bool(self.cfg.enable_live_browser_preview)

    def _cloud_media_forwarding_enabled(self, rt: AccountRuntime) -> bool:
        if rt.cfg.enable_cloud_media_forwarding is not None:
            return bool(rt.cfg.enable_cloud_media_forwarding)
        return bool(self.cfg.enable_cloud_media_forwarding)

    async def _deliver_cloud_media(
        self,
        rt: AccountRuntime,
        chat_id: int,
        thread_id: int | None,
        reply_to: int | None,
        att: MediaAttachment,
    ) -> bool:
        if (
            not self._cloud_media_forwarding_enabled(rt)
            or not rt.cfg.web_wake_profile
            or not rt.cfg.web_wake_vm_sha256
        ):
            await rt.tg.send_message(
                chat_id,
                format_media_fallback_notice(att),
                reply_to_message_id=reply_to,
                thread_id=thread_id,
            )
            return True

        max_bytes = int(getattr(self.cfg, "max_cloud_media_bytes", DEFAULT_TG_CLOUD_MEDIA_MAX_BYTES))
        if att.byte_len > max_bytes:
            limit_mb = max(1, max_bytes // (1024 * 1024))
            await rt.tg.send_message(
                chat_id,
                format_media_fallback_notice(att, reason=f"文件超过直传上限 {limit_mb} MB"),
                reply_to_message_id=reply_to,
                thread_id=thread_id,
            )
            return True

        extra_kw = {"worker_python": self.cfg.web_control_python} if self.cfg.web_control_python else {}
        try:
            raw, meta = await self._fetch_workspace_file(
                rt.cfg.name,
                rt.cfg.web_wake_profile,
                rt.cfg.web_wake_vm_sha256,
                att.sandbox_path,
                max_bytes=max_bytes,
                **extra_kw,
            )
        except (PermissionError, FileNotFoundError, OSError, ValueError) as exc:
            log.warning("[%s] Cloud media fetch failed (%s)", rt.cfg.name, type(exc).__name__)
            raw, meta = None, {"ok": False, "code": type(exc).__name__}

        if raw is None:
            code = str((meta or {}).get("code") or "unavailable")
            err_type = str((meta or {}).get("error_type") or "")
            got_bytes = (meta or {}).get("bytes_received")
            attempts = (meta or {}).get("attempts")
            log.warning(
                "[%s] Telegram cloud media fetch unavailable (file=%s code=%s error_type=%s bytes=%s attempts=%s)",
                rt.cfg.name,
                att.filename,
                code,
                err_type or "-",
                got_bytes if got_bytes is not None else "-",
                attempts if attempts is not None else "-",
            )
            await rt.tg.send_message(
                chat_id,
                format_media_fallback_notice(att, reason=code),
                reply_to_message_id=reply_to,
                thread_id=thread_id,
            )
            return True

        return await self._upload_cloud_media_bytes(rt, chat_id, thread_id, reply_to, att, raw)

    async def _upload_cloud_media_bytes(
        self,
        rt: AccountRuntime,
        chat_id: int,
        thread_id: int | None,
        reply_to: int | None,
        att: MediaAttachment,
        raw: bytes,
    ) -> bool:
        caption = (
            f"📎 {att.label}"
            if att.label and att.label != att.filename
            else f"📎 {att.filename}"
        )[:1024]
        mime = att.mime or "application/octet-stream"
        is_tg_photo_magic = (
            raw.startswith(b"\xff\xd8\xff")
            or raw.startswith(b"\x89PNG\r\n\x1a\n")
            or raw.startswith((b"GIF87a", b"GIF89a"))
        )
        is_mp4_magic = len(raw) >= 12 and raw[4:8] == b"ftyp"
        try:
            if att.kind == "video" and (
                is_mp4_magic
                or mime.lower().startswith("video/mp4")
                or att.filename.lower().endswith(".mp4")
            ):
                try:
                    await rt.tg.send_video(
                        chat_id,
                        raw,
                        filename=att.filename or "video.mp4",
                        content_type="video/mp4",
                        caption=caption,
                        reply_to_message_id=reply_to,
                        thread_id=thread_id,
                    )
                except Exception as video_exc:
                    if "HTTP 400" in str(video_exc):
                        await rt.tg.send_document(
                            chat_id,
                            raw,
                            filename=att.filename or "video.mp4",
                            content_type=mime,
                            caption=caption,
                            reply_to_message_id=reply_to,
                            thread_id=thread_id,
                            timeout=120.0,
                        )
                    else:
                        raise
            elif att.kind == "image" and len(raw) <= 10 * 1024 * 1024 and (
                is_tg_photo_magic
                or (
                    mime.lower() in ("image/jpeg", "image/jpg", "image/png")
                    and not att.filename.lower().endswith((".webp", ".svg"))
                )
            ):
                photo_ct = (
                    "image/png"
                    if raw.startswith(b"\x89PNG\r\n\x1a\n")
                    else "image/jpeg"
                    if raw.startswith(b"\xff\xd8\xff")
                    else (mime if mime.lower().startswith("image/") else "image/jpeg")
                )
                try:
                    await rt.tg.send_photo(
                        chat_id,
                        raw,
                        filename=att.filename or "image.jpg",
                        content_type=photo_ct,
                        caption=caption,
                        reply_to_message_id=reply_to,
                        thread_id=thread_id,
                    )
                except Exception as photo_exc:
                    if "HTTP 400" in str(photo_exc):
                        await rt.tg.send_document(
                            chat_id,
                            raw,
                            filename=att.filename or "image.bin",
                            content_type=mime,
                            caption=caption,
                            reply_to_message_id=reply_to,
                            thread_id=thread_id,
                            timeout=120.0,
                        )
                    else:
                        raise
            else:
                await rt.tg.send_document(
                    chat_id,
                    raw,
                    filename=att.filename or "file.bin",
                    content_type=mime,
                    caption=caption,
                    reply_to_message_id=reply_to,
                    thread_id=thread_id,
                    timeout=120.0,
                )
            return True
        except Exception as exc:
            log.warning(
                "[%s] Telegram cloud media upload failed (%s); falling back to notice",
                rt.cfg.name,
                type(exc).__name__,
            )
            await rt.tg.send_message(
                chat_id,
                format_media_fallback_notice(att, reason=f"Telegram 上传失败: {type(exc).__name__}"),
                reply_to_message_id=reply_to,
                thread_id=thread_id,
            )
            return True

    async def _deliver_cloud_media_batch(
        self,
        rt: AccountRuntime,
        chat_id: int,
        thread_id: int | None,
        reply_to: int | None,
        items: list[tuple[str, MediaAttachment]],
        *,
        on_delivered: Any,
        is_cancelled: Any = None,
    ) -> None:
        if not items:
            return
        if (
            not self._cloud_media_forwarding_enabled(rt)
            or not rt.cfg.web_wake_profile
            or not rt.cfg.web_wake_vm_sha256
        ):
            if len(items) <= 2:
                for media_id, att in items:
                    if callable(is_cancelled) and is_cancelled():
                        return
                    await rt.tg.send_message(
                        chat_id,
                        format_media_fallback_notice(att),
                        reply_to_message_id=reply_to,
                        thread_id=thread_id,
                    )
                    on_delivered(media_id, att)
            else:
                sample = "、".join(
                    (att.filename or att.sandbox_path.rsplit("/", 1)[-1])
                    for _, att in items[:3]
                )
                suffix = " 等" if len(items) > 3 else ""
                await rt.tg.send_message(
                    chat_id,
                    f"📎 Muse 附带了 {len(items)} 个云端媒体文件（未启用直传：{sample}{suffix}），可回复让 Muse 生成临时下载链接。",
                    reply_to_message_id=reply_to,
                    thread_id=thread_id,
                )
                for media_id, att in items:
                    on_delivered(media_id, att)
            return

        max_bytes = int(getattr(self.cfg, "max_cloud_media_bytes", DEFAULT_TG_CLOUD_MEDIA_MAX_BYTES))
        per_turn_cap = max(
            1,
            min(
                MAX_MEDIA_ATTACHMENTS_PER_TURN,
                int(getattr(self.cfg, "max_cloud_media_per_turn", DEFAULT_MAX_CLOUD_MEDIA_PER_TURN)),
            ),
        )
        eligible: list[tuple[str, MediaAttachment]] = []
        limit_mb = max(1, max_bytes // (1024 * 1024))
        for media_id, att in items:
            if callable(is_cancelled) and is_cancelled():
                return
            if att.byte_len > max_bytes:
                await rt.tg.send_message(
                    chat_id,
                    format_media_fallback_notice(att, reason=f"文件超过直传上限 {limit_mb} MB"),
                    reply_to_message_id=reply_to,
                    thread_id=thread_id,
                )
                on_delivered(media_id, att)
            else:
                eligible.append((media_id, att))

        to_fetch = eligible[:per_turn_cap]
        overflow = eligible[per_turn_cap:]

        if to_fetch:
            # Backward-compat guard for callers/tests patching only self._fetch_workspace_file.
            if (
                self._fetch_workspace_file is not fetch_workspace_file
                and self._fetch_workspace_files is fetch_workspace_files
            ):
                for media_id, att in to_fetch:
                    if callable(is_cancelled) and is_cancelled():
                        return
                    ok = await self._deliver_cloud_media(rt, chat_id, thread_id, reply_to, att)
                    if ok is not False:
                        on_delivered(media_id, att)
            else:
                extra_kw = {"worker_python": self.cfg.web_control_python} if self.cfg.web_control_python else {}
                session_notice_sent = False

                async def _on_file(idx: int, raw: bytes | None, meta: dict[str, Any]) -> None:
                    nonlocal session_notice_sent
                    media_id, att = to_fetch[idx]
                    meta_d = meta if isinstance(meta, dict) else {}
                    code = str(meta_d.get("code") or "unavailable")
                    if meta_d.get("session_error") and raw is None:
                        if not session_notice_sent:
                            session_notice_sent = True
                            log.warning(
                                "[%s] Telegram cloud media batch session failed (count=%d code=%s)",
                                rt.cfg.name,
                                len(to_fetch),
                                code,
                            )
                            await rt.tg.send_message(
                                chat_id,
                                f"📎 Muse 附带了 {len(to_fetch)} 个云端媒体文件，本次直传失败（{code}），可回复让 Muse 生成临时下载链接。",
                                reply_to_message_id=reply_to,
                                thread_id=thread_id,
                            )
                        on_delivered(media_id, att)
                        return
                    if raw is None:
                        err_type = str(meta_d.get("error_type") or "")
                        got_bytes = meta_d.get("bytes_received")
                        attempts = meta_d.get("attempts")
                        log.warning(
                            "[%s] Telegram cloud media fetch unavailable (file=%s code=%s error_type=%s bytes=%s attempts=%s)",
                            rt.cfg.name,
                            att.filename,
                            code,
                            err_type or "-",
                            got_bytes if got_bytes is not None else "-",
                            attempts if attempts is not None else "-",
                        )
                        await rt.tg.send_message(
                            chat_id,
                            format_media_fallback_notice(att, reason=code),
                            reply_to_message_id=reply_to,
                            thread_id=thread_id,
                        )
                        on_delivered(media_id, att)
                        return
                    await self._upload_cloud_media_bytes(rt, chat_id, thread_id, reply_to, att, raw)
                    on_delivered(media_id, att)

                try:
                    await self._fetch_workspace_files(
                        rt.cfg.name,
                        rt.cfg.web_wake_profile,
                        rt.cfg.web_wake_vm_sha256,
                        [att.sandbox_path for _, att in to_fetch],
                        on_file=_on_file,
                        max_bytes=max_bytes,
                        is_cancelled=is_cancelled,
                        **extra_kw,
                    )
                except (PermissionError, FileNotFoundError, OSError, ValueError) as exc:
                    log.warning("[%s] Cloud media batch fetch failed (%s)", rt.cfg.name, type(exc).__name__)
                    if not session_notice_sent:
                        session_notice_sent = True
                        await rt.tg.send_message(
                            chat_id,
                            f"📎 Muse 附带了 {len(to_fetch)} 个云端媒体文件，本次直传失败（{type(exc).__name__}），可回复让 Muse 生成临时下载链接。",
                            reply_to_message_id=reply_to,
                            thread_id=thread_id,
                        )
                    for media_id, att in to_fetch:
                        on_delivered(media_id, att)

        if overflow and not (callable(is_cancelled) and is_cancelled()):
            sample = "、".join(
                (att.filename or att.sandbox_path.rsplit("/", 1)[-1])
                for _, att in overflow[:3]
            )
            suffix = " 等" if len(overflow) > 3 else ""
            await rt.tg.send_message(
                chat_id,
                f"📎 另有 {len(overflow)} 个云端媒体文件超过单轮直传上限（{per_turn_cap} 个），未自动拉取：{sample}{suffix}。如需下载，请让 Muse 分批发送或生成临时链接。",
                reply_to_message_id=reply_to,
                thread_id=thread_id,
            )
            for media_id, att in overflow:
                on_delivered(media_id, att)

    @staticmethod
    def _parse_watch_callback_data(data: str) -> tuple[str, str] | None:
        m = re.fullmatch(r"mw:([A-Za-z0-9_-]{8,64}):(stop|now)", str(data or "").strip())
        if not m:
            return None
        return m.group(1), m.group(2)

    @staticmethod
    def _watch_keyboard(token: str) -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [
                    {"text": "🔄 立即刷新", "callback_data": f"mw:{token}:now"},
                    {"text": "⏹ 停止预览", "callback_data": f"mw:{token}:stop"},
                ]
            ]
        }

    @staticmethod
    def _format_watch_caption(
        account: str,
        *,
        frame_num: int,
        remaining_sec: int,
        meta: dict[str, Any],
        ended: bool = False,
        end_reason: str = "",
    ) -> str:
        domain = str(meta.get("domain") or "").strip()
        status = str(meta.get("task_status") or "").strip()
        owner = str(meta.get("control_owner") or "").strip()
        step_count = int(meta.get("step_count") or 0)
        head = (
            f"⏹ Muse「{account}」实时预览已结束"
            if ended
            else f"📺 Muse「{account}」云端浏览器实时预览"
        )
        details: list[str] = [f"第 {frame_num} 帧"]
        if domain:
            details.append(domain[:64])
        if status:
            details.append(f"状态:{status}")
        if step_count > 0:
            details.append(f"步骤:{step_count}")
        if owner:
            owner_icon = "🤖" if owner.lower() == "agent" else "👤"
            details.append(f"控制权:{owner_icon}{owner}")
        if not ended:
            details.append(f"剩余约 {max(0, remaining_sec)}s")
        elif end_reason:
            details.append(end_reason)
        lines = [head, " · ".join(details)]
        if owner and owner.lower() != "agent":
            lines.append("ℹ️ 当前非 Agent 控制权；如需交互接管请直接在 Meta Muse 官方网页操作。")
        return "\n".join(lines)[:1024]

    async def _stop_watch(self, watch_key: tuple[str, int, int | None]) -> None:
        existing = self._active_watches.get(watch_key)
        if existing is None:
            return
        existing["stop_event"].set()
        task = existing.get("task")
        if task is not None and not task.done() and task is not asyncio.current_task():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                task.cancel()

    @staticmethod
    def _format_browser_task_choices(meta: dict[str, Any], *, cmd_prefix: str) -> str:
        details = meta.get("available_task_details")
        if isinstance(details, list) and details:
            lines: list[str] = []
            for item in details[:5]:
                if not isinstance(item, dict) or not item.get("task_id"):
                    continue
                tid = str(item["task_id"])
                tags = [t for t in (str(item.get("domain") or "").strip(), str(item.get("task_status") or "").strip()) if t]
                suffix = f"（{' · '.join(tags)}）" if tags else ""
                lines.append(f"• {cmd_prefix} {tid}{suffix}")
            if lines:
                return "\n".join(lines)
        avail = meta.get("available_tasks") or []
        return "\n".join(f"• {cmd_prefix} {tid}" for tid in avail[:5])

    _WATCH_PROTOCOL_MISMATCH_CODES = frozenset(
        {"unknown_cmd", "malformed_json", "invalid_json_type"}
    )

    @classmethod
    def _is_watch_protocol_mismatch(cls, code: str) -> bool:
        c = str(code or "").strip()
        return c in cls._WATCH_PROTOCOL_MISMATCH_CODES or c.startswith("empty_exit_")

    async def _run_live_watch(
        self,
        rt: AccountRuntime,
        *,
        chat_id: int,
        thread_id: int | None,
        reply_to: int | None,
        duration_sec: int,
        task_arg: str | None,
        watch_key: tuple[str, int, int | None],
        token: str,
        stop_evt: asyncio.Event,
        refresh_evt: asyncio.Event,
    ) -> None:
        extra_kw = {"worker_python": self.cfg.web_control_python} if self.cfg.web_control_python else {}
        interval_sec = max(3.0, min(30.0, float(self.cfg.live_preview_interval_sec)))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(duration_sec)
        watch_msg_id: int | None = None
        last_sha: str | None = None
        locked_task_id: str | None = task_arg
        last_meta: dict[str, Any] = {}
        frame_num = 0
        end_reason = "已到达限时"
        use_stream = (
            (self._open_browser_watch_session is not open_browser_watch_session)
            or (self._capture_browser_screenshot is capture_browser_screenshot)
        )

        try:
            async with self.lease_store.hold_lease(
                f"{rt.cfg.name}:browser",
                LEASE_BROWSER_SESSION,
                account=rt.cfg.name,
                channel="telegram",
                ttl_sec=60.0,
                wait_timeout_sec=15.0,
                conflict_kinds=SESSION_CONFLICTING_KINDS,
                metadata={"op": "watch", "task_id": task_arg or "", "duration_sec": duration_sec},
            ):
                watch_session = None
                reopen_attempts = 0
                try:
                    if use_stream:
                        watch_session, init_meta = await self._open_browser_watch_session(
                            rt.cfg.name,
                            rt.cfg.web_wake_profile,
                            rt.cfg.web_wake_vm_sha256,
                            max_duration_sec=duration_sec + 45,
                            idle_timeout_sec=max(30.0, interval_sec * 3),
                            **extra_kw,
                        )
                        if watch_session is None:
                            init_code = str(init_meta.get("code") or "unavailable")
                            if self._is_watch_protocol_mismatch(init_code):
                                log.warning(
                                    "[%s] watch-browser worker protocol mismatch (%s); falling back to one-shot captures",
                                    rt.cfg.name,
                                    init_code,
                                )
                                use_stream = False
                            else:
                                if init_code == "vm_sleeping":
                                    err_msg = "💤 Muse VM 当前处于休眠状态（/watch 默认不唤醒休眠 VM）。"
                                else:
                                    err_msg = f"⚠️ 无法启动实时预览（{init_code}）。"
                                await rt.tg.send_message(
                                    chat_id, err_msg, reply_to_message_id=reply_to, thread_id=thread_id
                                )
                                return

                    # Frame 1: acquire initial screenshot & lock onto resolved task_id
                    turn_tag = f"watch-{int(time.time())}-1"
                    allow_default = chat_id > 0
                    session_id = rt.resolve_session_id(chat_id, thread_id) or "default"
                    if use_stream and watch_session is not None:
                        artifact, meta = await watch_session.capture(
                            artifact_store=self.artifact_store,
                            channel="telegram",
                            turn_id=turn_tag,
                            session_id=session_id,
                            task_id=locked_task_id,
                            include_task_lease=True,
                            allow_default_fallback=allow_default,
                        )
                    else:
                        artifact, meta = await self._capture_browser_screenshot(
                            rt.cfg.name,
                            rt.cfg.web_wake_profile,
                            rt.cfg.web_wake_vm_sha256,
                            artifact_store=self.artifact_store,
                            channel="telegram",
                            turn_id=turn_tag,
                            session_id=session_id,
                            task_id=locked_task_id,
                            include_task_lease=True,
                            allow_default_fallback=allow_default,
                            **extra_kw,
                        )
                    if artifact is None:
                        code = str(meta.get("code") or "unavailable")
                        if code == "vm_sleeping":
                            err_msg = "💤 Muse VM 当前处于休眠状态（/watch 默认不唤醒休眠 VM）。"
                        elif code == "no_active_browser_task":
                            err_msg = "🌐 当前没有活跃的 Muse 云端浏览器任务可供实时预览。"
                        elif code == "session_task_not_found":
                            err_msg = "⚠️ 当前会话下未找到对应的云端浏览器任务，已拒绝跨会话回退。"
                        elif code == "task_not_found":
                            avail_text = self._format_browser_task_choices(meta, cmd_prefix=f"/watch {duration_sec}")
                            err_msg = f"⚠️ 未找到指定的浏览器任务 `{task_arg}`，已拒绝回退。" + (f"\n当前可用任务：\n{avail_text}" if avail_text else "")
                        elif code == "ambiguous_browser_tasks":
                            avail_text = self._format_browser_task_choices(meta, cmd_prefix=f"/watch {duration_sec}")
                            err_msg = f"🔀 当前存在多个云端浏览器任务，请显式指定任务 ID：\n{avail_text}"
                        else:
                            err_msg = f"⚠️ 无法启动实时预览（{code}）。"
                        await rt.tg.send_message(
                            chat_id, err_msg, reply_to_message_id=reply_to, thread_id=thread_id
                        )
                        return

                    locked_task_id = str(meta.get("task_id") or locked_task_id or "").strip() or None
                    last_sha = artifact.sha256
                    last_meta = dict(meta)
                    frame_num = 1
                    # Start the preview countdown once Frame 1 is ready so lease wait
                    # and Chromium cold-start latency do not eat into short /watch windows.
                    deadline = loop.time() + float(duration_sec)
                    raw_bytes = self.artifact_store.read_verified_bytes(artifact.private_path, expected_sha256=artifact.sha256)
                    rem = max(0, int(deadline - loop.time()))
                    caption = self._format_watch_caption(
                        rt.cfg.name, frame_num=frame_num, remaining_sec=rem, meta=last_meta
                    )
                    ext = ".jpg" if artifact.mime == "image/jpeg" else ".webp" if artifact.mime == "image/webp" else ".png"
                    sent = await rt.tg.send_photo(
                        chat_id,
                        raw_bytes,
                        filename=f"watch-1{ext}",
                        content_type=artifact.mime,
                        caption=caption,
                        reply_to_message_id=reply_to,
                        thread_id=thread_id,
                        reply_markup=self._watch_keyboard(token),
                    )
                    watch_msg_id = int(sent.get("message_id") or 0) or None
                    if self._active_watches.get(watch_key, {}).get("token") == token:
                        self._active_watches[watch_key]["message_id"] = watch_msg_id

                    consecutive_errors = 0
                    while not stop_evt.is_set() and not self.stop_event.is_set():
                        remaining = deadline - loop.time()
                        if remaining <= 0:
                            end_reason = "已到达限时"
                            break
                        refresh_evt.clear()
                        wait_sec = min(interval_sec, remaining)
                        stop_waiter = asyncio.create_task(stop_evt.wait())
                        refresh_waiter = asyncio.create_task(refresh_evt.wait())
                        gw_stop_waiter = asyncio.create_task(self.stop_event.wait())
                        try:
                            await asyncio.wait(
                                {stop_waiter, refresh_waiter, gw_stop_waiter},
                                timeout=wait_sec,
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                        finally:
                            for w in (stop_waiter, refresh_waiter, gw_stop_waiter):
                                if not w.done():
                                    w.cancel()
                            await asyncio.gather(
                                stop_waiter, refresh_waiter, gw_stop_waiter, return_exceptions=True
                            )
                        if stop_evt.is_set() or self.stop_event.is_set():
                            end_reason = "已手动停止" if stop_evt.is_set() else "网关关闭"
                            break

                        next_tag = f"watch-{int(time.time())}-{frame_num + 1}"
                        cur_session_id = rt.resolve_session_id(chat_id, thread_id) or "default"
                        if use_stream and watch_session is not None:
                            artifact, meta = await watch_session.capture(
                                artifact_store=self.artifact_store,
                                channel="telegram",
                                turn_id=next_tag,
                                session_id=cur_session_id,
                                task_id=locked_task_id,
                                if_none_match_sha256=last_sha,
                                include_task_lease=True,
                                allow_default_fallback=allow_default,
                            )
                            if (
                                artifact is None
                                and not meta.get("unchanged")
                                and watch_session.closed
                            ):
                                drop_code = str(meta.get("code") or "session_closed")
                                if (
                                    (
                                        drop_code in ("session_closed", "eof", "timeout")
                                        or drop_code.startswith("empty_exit_")
                                    )
                                    and reopen_attempts < 1
                                    and consecutive_errors < 3
                                ):
                                    reopen_attempts += 1
                                    await watch_session.close()
                                    watch_session = None
                                    rem_dur = max(10.0, (deadline - loop.time()) + 15.0)
                                    new_sess, new_meta = await self._open_browser_watch_session(
                                        rt.cfg.name,
                                        rt.cfg.web_wake_profile,
                                        rt.cfg.web_wake_vm_sha256,
                                        max_duration_sec=rem_dur,
                                        idle_timeout_sec=max(30.0, interval_sec * 3),
                                        **extra_kw,
                                    )
                                    if new_sess is not None:
                                        watch_session = new_sess
                                        artifact, meta = await watch_session.capture(
                                            artifact_store=self.artifact_store,
                                            channel="telegram",
                                            turn_id=next_tag,
                                            session_id=cur_session_id,
                                            task_id=locked_task_id,
                                            if_none_match_sha256=last_sha,
                                            include_task_lease=True,
                                            allow_default_fallback=allow_default,
                                        )
                                    else:
                                        reopen_code = str(new_meta.get("code") or "unavailable")
                                        if reopen_code == "vm_sleeping":
                                            end_reason = f"任务结束或休眠 ({reopen_code})"
                                            break
                                        if self._is_watch_protocol_mismatch(reopen_code):
                                            use_stream = False
                                            artifact, meta = await self._capture_browser_screenshot(
                                                rt.cfg.name,
                                                rt.cfg.web_wake_profile,
                                                rt.cfg.web_wake_vm_sha256,
                                                artifact_store=self.artifact_store,
                                                channel="telegram",
                                                turn_id=next_tag,
                                                session_id=cur_session_id,
                                                task_id=locked_task_id,
                                                if_none_match_sha256=last_sha,
                                                include_task_lease=True,
                                                allow_default_fallback=allow_default,
                                                **extra_kw,
                                            )
                                        else:
                                            end_reason = f"连续拉取失败 ({reopen_code})"
                                            break
                        else:
                            artifact, meta = await self._capture_browser_screenshot(
                                rt.cfg.name,
                                rt.cfg.web_wake_profile,
                                rt.cfg.web_wake_vm_sha256,
                                artifact_store=self.artifact_store,
                                channel="telegram",
                                turn_id=next_tag,
                                session_id=cur_session_id,
                                task_id=locked_task_id,
                                if_none_match_sha256=last_sha,
                                include_task_lease=True,
                                allow_default_fallback=allow_default,
                                **extra_kw,
                            )

                        if meta.get("unchanged"):
                            consecutive_errors = 0
                            last_meta = dict(meta)
                            if watch_msg_id is not None:
                                rem = max(0, int(deadline - loop.time()))
                                await rt.tg.edit_message_caption(
                                    chat_id,
                                    watch_msg_id,
                                    self._format_watch_caption(
                                        rt.cfg.name,
                                        frame_num=frame_num,
                                        remaining_sec=rem,
                                        meta=last_meta,
                                    ),
                                    reply_markup=self._watch_keyboard(token),
                                )
                            continue
                        if artifact is None:
                            code = str(meta.get("code") or "unavailable")
                            if code in ("vm_sleeping", "no_active_browser_task", "task_not_found"):
                                end_reason = f"任务结束或休眠 ({code})"
                                break
                            if use_stream and (watch_session is None or watch_session.closed):
                                end_reason = f"连续拉取失败 ({code})"
                                break
                            consecutive_errors += 1
                            if consecutive_errors >= 3:
                                end_reason = f"连续拉取失败 ({code})"
                                break
                            continue

                        consecutive_errors = 0
                        frame_num += 1
                        last_sha = artifact.sha256
                        last_meta = dict(meta)
                        if watch_msg_id is not None:
                            raw_bytes = self.artifact_store.read_verified_bytes(artifact.private_path, expected_sha256=artifact.sha256)
                            rem = max(0, int(deadline - loop.time()))
                            caption = self._format_watch_caption(
                                rt.cfg.name,
                                frame_num=frame_num,
                                remaining_sec=rem,
                                meta=last_meta,
                            )
                            ext = (
                                ".jpg"
                                if artifact.mime == "image/jpeg"
                                else ".webp"
                                if artifact.mime == "image/webp"
                                else ".png"
                            )
                            try:
                                await rt.tg.edit_message_media(
                                    chat_id,
                                    watch_msg_id,
                                    raw_bytes,
                                    filename=f"watch-{frame_num}{ext}",
                                    content_type=artifact.mime,
                                    caption=caption,
                                    reply_markup=self._watch_keyboard(token),
                                )
                            except Exception as exc:
                                log.warning("[%s] watch editMessageMedia failed: %s", rt.cfg.name, exc)
                                consecutive_errors += 1
                                if consecutive_errors >= 3:
                                    end_reason = "Telegram 刷新失败"
                                    break
                finally:
                    if watch_session is not None:
                        await watch_session.close()
        except asyncio.CancelledError:
            end_reason = "已取消"
            raise
        except LeaseTimeoutError:
            log.warning("[%s] live browser watch timed out waiting for browser lease", rt.cfg.name)
            end_reason = "浏览器会话被占用"
            if watch_msg_id is None:
                await rt.tg.send_message(
                    chat_id,
                    "⏳ 当前账号已有其他实时预览或截图正在占用浏览器会话，请稍后再试。",
                    reply_to_message_id=reply_to,
                    thread_id=thread_id,
                )
        except Exception as exc:
            log.warning("[%s] live browser watch failed: %s", rt.cfg.name, exc)
            end_reason = "预览异常结束"
            if watch_msg_id is None:
                await rt.tg.send_message(
                    chat_id,
                    "⚠️ 无法启动实时预览，请稍后重试。",
                    reply_to_message_id=reply_to,
                    thread_id=thread_id,
                )
        finally:
            if watch_msg_id is not None:
                final_caption = self._format_watch_caption(
                    rt.cfg.name,
                    frame_num=frame_num,
                    remaining_sec=0,
                    meta=last_meta,
                    ended=True,
                    end_reason=end_reason,
                )
                await rt.tg.edit_message_caption(
                    chat_id,
                    watch_msg_id,
                    final_caption,
                    reply_markup={"inline_keyboard": []},
                )
            if self._active_watches.get(watch_key, {}).get("token") == token:
                self._active_watches.pop(watch_key, None)
            self._watch_tokens.pop(token, None)

    async def _send_native_approval_card_or_notice(
        self,
        rt: AccountRuntime,
        rec: dict[str, Any],
        *,
        chat_id: int,
        thread_id: int | None,
        reply_to: int | None,
        turn_id: str | None = None,
        session_id: str | None = None,
    ) -> None:
        if self._native_approvals_enabled(rt):
            aid = str(rec.get("approval_id") or "").strip()
            rhash = str(rec.get("request_hash") or "").strip()
            if aid and rhash:
                exp_ms = rec.get("expires_at_ms")
                exp_sec = (float(exp_ms) / 1000.0) if isinstance(exp_ms, (int, float)) and exp_ms > 0 else None
                summary = format_approval_notice(rec, account=rt.cfg.name)
                row, created, raw_token = self.store.upsert_native_approval(
                    account=rt.cfg.name,
                    native_approval_id=aid,
                    request_hash=rhash,
                    sanitized_summary=summary,
                    channel="telegram",
                    turn_id=turn_id,
                    session_id=session_id,
                    expires_at=exp_sec,
                    is_sensitive_payment=bool(rec.get("is_sensitive_payment")),
                    rotate_token=True,
                )
                if created and raw_token:
                    card_text, markup = format_native_approval_card(
                        rec, account=rt.cfg.name, callback_token=raw_token
                    )
                    try:
                        sent = await rt.tg.send_message(
                            chat_id,
                            card_text,
                            reply_to_message_id=reply_to,
                            thread_id=thread_id,
                            reply_markup=markup,
                        )
                    except Exception as exc:
                        self.store.record_native_approval_card_failure(
                            rt.cfg.name, aid, f"{type(exc).__name__}: {exc}"
                        )
                        raise
                    msg_id = sent.get("message_id") if isinstance(sent, dict) else None
                    if isinstance(msg_id, int):
                        bound = self.store.bind_native_approval_card(
                            rt.cfg.name,
                            aid,
                            chat_id=chat_id,
                            thread_id=thread_id,
                            message_id=msg_id,
                            expected_callback_token_hash=str(row["callback_token_hash"]),
                        )
                        if not bound:
                            log.warning(
                                "[%s] approval card bind rejected (token rotated or already bound) for %s; clearing orphaned keyboard",
                                rt.cfg.name,
                                aid[:16],
                            )
                            try:
                                await rt.tg.clear_inline_keyboard(chat_id, msg_id)
                            except Exception:
                                pass
                    else:
                        self.store.record_native_approval_card_failure(
                            rt.cfg.name, aid, "telegram_missing_message_id"
                        )
                return

        notice = format_approval_notice(rec, account=rt.cfg.name)
        await rt.tg.send_message(
            chat_id,
            notice,
            reply_to_message_id=reply_to,
            thread_id=thread_id,
        )

    def _make_approval_callback(
        self,
        rt: AccountRuntime,
        chat_id: int,
        thread_id: int | None,
        reply_to: int | None,
        *,
        turn_id: str | None = None,
        session_id: str | None = None,
    ):
        if not self._native_approval_notices_enabled(rt) and not self._native_approvals_enabled(rt):
            return None

        async def _notify(rec: dict[str, Any]) -> None:
            await self._send_native_approval_card_or_notice(
                rt,
                rec,
                chat_id=chat_id,
                thread_id=thread_id,
                reply_to=reply_to,
                turn_id=turn_id,
                session_id=session_id,
            )

        return _notify

    def _is_authorized(
        self, msg: dict[str, Any], rt: AccountRuntime | AccountConfig | None = None
    ) -> bool:
        allowed_users, allowed_chats = self._effective_acl(rt)
        user_id = self._parse_int_id((msg.get("from") or {}).get("id"))
        chat_id = self._parse_int_id((msg.get("chat") or {}).get("id"))
        if user_id is not None and user_id in allowed_users:
            return True
        if chat_id is not None and chat_id in allowed_chats:
            return True
        return False

    def _is_authorized_user(
        self, user_id: int | None, rt: AccountRuntime | AccountConfig | None = None
    ) -> bool:
        """Strict user-level ACL (never satisfied by chat_id group membership alone)."""
        allowed_users, _ = self._effective_acl(rt)
        return user_id is not None and user_id in allowed_users

    def _is_authorized_callback(
        self, cq: dict[str, Any], rt: AccountRuntime | AccountConfig | None = None
    ) -> bool:
        """Approval taps are stricter than messages: only allowed *users* may decide.

        Chat-level authorization is deliberately NOT honored here. If a group were
        whitelisted, every member of it could otherwise approve a privileged action.
        """
        user_id = self._parse_int_id((cq.get("from") or {}).get("id"))
        return self._is_authorized_user(user_id, rt)

    def route_group_message(self, rt: AccountRuntime, msg: dict[str, Any], text: str) -> tuple[str, str]:
        """3-way routing for authorized messages: returns ('WAKE'|'AMBIENT', cleaned_text)."""
        chat_type = msg.get("chat", {}).get("type", "private")
        if chat_type == "private":
            return "WAKE", text

        reply_from = msg.get("reply_to_message", {}).get("from", {})
        if reply_from and reply_from.get("id") == rt.bot_id:
            return "WAKE", text

        if rt.bot_username:
            mention = f"@{rt.bot_username}"
            if mention.lower() in text.lower():
                cleaned = re.sub(re.escape(mention), "", text, flags=re.IGNORECASE).strip()
                return "WAKE", cleaned

        return "AMBIENT", text

    async def _fire_on_record_hook(
        self,
        rt: AccountRuntime,
        chat_id: int,
        thread_id: int | None,
        source_message_id: int,
        role: str,
        text: str,
    ) -> None:
        script = self.cfg.on_record_script
        if not script or not Path(script).is_file():
            return
        proc: asyncio.subprocess.Process | None = None
        event = {
            "agent_name": rt.cfg.name,
            "chat_id": chat_id,
            "message_thread_id": thread_id,
            "source_message_id": source_message_id,
            "entry": {
                "role": role,
                "text": text,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "message_id": source_message_id,
            },
        }
        try:
            subproc_kw: dict[str, Any] = {
                "stdin": asyncio.subprocess.PIPE,
                "stdout": asyncio.subprocess.DEVNULL,
                "stderr": asyncio.subprocess.PIPE,
            }
            if os.name == "posix":
                subproc_kw["start_new_session"] = True
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                script,
                **subproc_kw,
            )
            _, stderr = await asyncio.wait_for(
                proc.communicate(json.dumps(event, ensure_ascii=False).encode("utf-8")),
                timeout=ON_RECORD_TIMEOUT_SEC,
            )
            if proc.returncode != 0:
                log.warning("[%s] on_record_script rc=%d: %s", rt.cfg.name, proc.returncode, stderr.decode("utf-8", "replace")[:200])
        except BaseException as exc:
            # A hung or interrupted hook (and any grandchild processes it spawned)
            # must never be left running as an orphan.
            if proc is not None and proc.returncode is None:
                killed = False
                if os.name == "posix" and getattr(proc, "pid", None):
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                        killed = True
                    except ProcessLookupError:
                        killed = True
                    except OSError:
                        killed = False
                if not killed:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except BaseException:
                    pass
            if not isinstance(exc, Exception):
                raise
            log.warning("[%s] on_record_script failed: %s", rt.cfg.name, str(exc) or type(exc).__name__)

    def _schedule_on_record(
        self,
        rt: AccountRuntime,
        chat_id: int,
        thread_id: int | None,
        source_message_id: int,
        records: Iterable[tuple[str, str]],
    ) -> asyncio.Task[None] | None:
        """Run on_record hooks in the background, in order, with a strong task reference.

        Records of one turn run sequentially so the external store always sees the
        user message before the assistant reply. Concurrency and pending queue depth
        are bounded so a stalled external hook cannot grow tasks unboundedly.
        """
        if len(self._background_tasks) >= ON_RECORD_MAX_PENDING:
            log.warning(
                "[%s] Dropping on_record hook task: pending queue limit (%d) reached",
                rt.cfg.name,
                ON_RECORD_MAX_PENDING,
            )
            return None
        items = tuple(records)
        if self._on_record_sem is None:
            self._on_record_sem = asyncio.Semaphore(ON_RECORD_MAX_CONCURRENT)
        sem = self._on_record_sem

        async def _run() -> None:
            async with sem:
                for role, text in items:
                    await self._fire_on_record_hook(rt, chat_id, thread_id, source_message_id, role, text)

        task = asyncio.create_task(_run())
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def _inbox_dir_for(self, rt: AccountRuntime) -> Path:
        root = Path(self.cfg.inbox_dir)
        if root.is_symlink():
            raise OSError("Refusing to use symlinked inbox root directory")
        gid: int | None = None
        if self.cfg.inbox_group and os.name == "posix":
            import grp
            gid = grp.getgrnam(self.cfg.inbox_group).gr_gid
        dir_mode = 0o750 if gid is not None else 0o700
        root.mkdir(parents=True, exist_ok=True, mode=dir_mode)
        folder = root / _validate_account_name(rt.cfg.name, "account.name")
        if folder.is_symlink():
            raise OSError("Refusing to use symlinked account inbox directory")
        folder.mkdir(parents=True, exist_ok=True, mode=dir_mode)
        try:
            if gid is not None and os.name == "posix":
                os.chown(root, -1, gid)
                os.chown(folder, -1, gid)
            os.chmod(root, dir_mode)
            os.chmod(folder, dir_mode)
        except OSError as exc:
            log.warning("[%s] could not tighten inbox permissions: %s", rt.cfg.name, exc)
        return folder

    def _prune_inbox(self) -> None:
        root = Path(self.cfg.inbox_dir)
        if not root.exists() or root.is_symlink() or not root.is_dir():
            return
        cutoff = time.time() - self.cfg.inbox_retention_sec
        removed = 0
        stack = [root]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        try:
                            if entry.is_symlink():
                                continue
                            st = entry.stat(follow_symlinks=False)
                            if stat.S_ISDIR(st.st_mode):
                                stack.append(Path(entry.path))
                            elif stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff:
                                os.unlink(entry.path)
                                removed += 1
                        except OSError:
                            pass
            except OSError:
                pass
        if removed:
            log.info("Pruned %d expired inbox file(s)", removed)

    def _build_attachment_prompt(
        self, path: Path, attachment: dict[str, Any], caption: str
    ) -> str:
        labels = {
            "document": "文件",
            "audio": "音频",
            "voice": "语音",
            "video": "视频",
            "video_note": "视频消息",
            "animation": "动图",
        }
        label = labels.get(attachment.get("kind"), "文件")
        try:
            size_text = human_size(path.stat().st_size)
        except OSError:
            size_text = human_size(attachment.get("size") or 0)
        lines = [
            f"[用户通过 Telegram 发来一个{label}]",
            f"文件名：{path.name}",
            f"大小：{size_text}",
        ]
        if attachment.get("mime_type"):
            lines.append(f"类型：{attachment['mime_type']}")
        lines += [
            f"本机绝对路径：{path}",
            "",
            "这个文件已经下载到本机磁盘（与你运行在同一台设备），可以直接用设备命令读取：",
            '1. file.read：{"path": "<上面的绝对路径>", "offset": 0, "limit": 65536} '
            "→ 返回 data_b64 / next_offset / eof；没读完就带 next_offset 继续，直到 eof 为 true（单次最多 64 KiB）。",
            '2. system.run：{"command": "..."} 在本机 bash 执行，适合先解压、统计或抽取文本（单个输出流上限 96 KiB，超时默认 120s）。',
            "",
            f"说明：该路径仅本机可访问，{self.cfg.inbox_retention_sec // 3600} 小时后自动删除；"
            f"单文件上限 {human_size(self.cfg.inbox_max_bytes)}。",
        ]
        if caption:
            lines += ["", f"用户附带的话：{caption}"]
        return "\n".join(lines)

    async def _save_attachment(
        self, rt: AccountRuntime, attachment: dict[str, Any]
    ) -> tuple[Path | None, str, dict[str, str] | None]:
        """Download a Telegram attachment to this host's inbox.

        Returns (path, error, inline_image). Image documents small enough for the
        Muse image channel are returned inline instead of being written to disk.
        """
        announced = attachment.get("size") or 0
        if announced and announced > self.cfg.inbox_max_bytes:
            return (
                None,
                f"文件太大（{human_size(announced)}），机器人最多只能下载 {human_size(self.cfg.inbox_max_bytes)}。",
                None,
            )
        try:
            _, data = await rt.tg.download_file_by_id(
                attachment["file_id"], self.cfg.inbox_max_bytes
            )
        except Exception as exc:
            secret = getattr(rt.cfg, "bot_token", "") or ""
            return None, f"下载文件失败：{redact_secrets(str(exc), (secret,))}", None
        if len(data) > self.cfg.inbox_max_bytes:
            return (
                None,
                f"文件太大（超过 {human_size(self.cfg.inbox_max_bytes)}），Telegram 不允许机器人下载。",
                None,
            )

        mime = (attachment.get("mime_type") or "").lower()
        name = attachment.get("file_name") or "file.bin"
        if mime.startswith("image/") and len(data) <= MAX_IMAGE_BYTES:
            if mime == "image/png":
                ext = ".png"
            elif mime == "image/webp":
                ext = ".webp"
            else:
                ext = ".jpg"
            inline_name = Path(name).stem or "image"
            return (
                None,
                "",
                {
                    "filename": f"{sanitize_inbox_filename(inline_name, 'image')}{ext}",
                    "mime_type": mime,
                    "data_base64": base64.b64encode(data).decode("ascii"),
                },
            )

        self._prune_inbox()
        try:
            folder = self._inbox_dir_for(rt)
        except (OSError, ValueError) as exc:
            return None, f"写入本机失败：{exc}", None

        account_used = _directory_regular_bytes(folder, recursive=False)
        if account_used + len(data) > self.cfg.inbox_account_quota_bytes:
            return (
                None,
                f"账号附件磁盘配额已满（上限 {human_size(self.cfg.inbox_account_quota_bytes)}）。",
                None,
            )
        global_used = _directory_regular_bytes(Path(self.cfg.inbox_dir), recursive=True)
        if global_used + len(data) > self.cfg.inbox_global_quota_bytes:
            return (
                None,
                f"全局附件磁盘配额已满（上限 {human_size(self.cfg.inbox_global_quota_bytes)}）。",
                None,
            )

        stamp = time.strftime("%Y%m%d-%H%M%S")
        path = folder / f"{stamp}-{secrets.token_hex(6)}-{sanitize_inbox_filename(name)}"
        if path.is_symlink():
            return None, "写入本机失败：目标路径为符号链接。", None
        fd = -1
        tmp_name = ""
        try:
            fd, tmp_name = tempfile.mkstemp(prefix=".tg-inbox-", dir=str(folder))
            file_gid: int | None = None
            if self.cfg.inbox_group and os.name == "posix":
                import grp
                file_gid = grp.getgrnam(self.cfg.inbox_group).gr_gid
            file_mode = 0o640 if file_gid is not None else 0o600
            os.fchmod(fd, file_mode)
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            if path.is_symlink():
                raise OSError("Refusing to overwrite symlinked attachment target")
            os.replace(tmp_name, path)
            if file_gid is not None and os.name == "posix":
                os.chown(path, -1, file_gid)
            os.chmod(path, file_mode)
        except OSError as exc:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
            return None, f"写入本机失败：{exc}", None
        log.info("[%s] saved attachment to %s (%s)", rt.cfg.name, path, human_size(len(data)))
        return path, "", None

    async def _extract_image(self, rt: AccountRuntime, msg: dict[str, Any]) -> dict[str, str] | None:
        photos = msg.get("photo")
        if not photos:
            return None
        for photo in reversed(photos):
            size = photo.get("file_size", 0)
            if size and size > MAX_IMAGE_BYTES:
                continue
            filename, data = await rt.tg.download_file_by_id(photo["file_id"])
            if len(data) <= MAX_IMAGE_BYTES:
                ext = Path(filename).suffix.lower()
                mime = "image/png" if ext == ".png" else "image/webp" if ext == ".webp" else "image/jpeg"
                return {
                    "filename": filename or "photo.jpg",
                    "mime_type": mime,
                    "data_base64": base64.b64encode(data).decode("ascii"),
                }
        return None

    _PRIVILEGED_COMMANDS = frozenset(
        {"/sleep", "/cancel", "/stop", "/approvals", "/screen", "/watch", "/main", "/new", "/rename", "/use", "/switch",
         "/keepawake"}
    )

    async def _handle_command(
        self,
        rt: AccountRuntime,
        cmd: str,
        chat_id: int,
        thread_id: int | None,
        msg_id: int,
        *,
        sender_user_id: int | None = None,
        enforce_user_acl: bool = False,
    ) -> bool:
        reply_to = msg_id or None
        raw_token = cmd.split()[0]
        if "@" in raw_token:
            cmd_part, target_bot = raw_token.split("@", 1)
            if rt.bot_username and target_bot.strip().lower() != rt.bot_username.lower():
                return False
            base_cmd = cmd_part.lower()
        else:
            base_cmd = raw_token.lower()
        if (
            (enforce_user_acl or sender_user_id is not None)
            and base_cmd in self._PRIVILEGED_COMMANDS
            and not self._is_authorized_user(sender_user_id, rt)
        ):
            log.warning(
                "[%s] DROP privileged command %s from non-allowlisted user %s in chat %s",
                rt.cfg.name,
                base_cmd,
                sender_user_id,
                chat_id,
            )
            await rt.tg.send_message(
                chat_id,
                "⛔ 该命令仅限白名单管理员本人使用，群成员无权执行。",
                reply_to_message_id=reply_to,
                thread_id=thread_id,
            )
            return True
        if base_cmd == "/status":
            active = await rt.is_service_active()
            ready, name = await rt.sock.probe_ready() if active else (False, None)
            sid = rt.resolve_session_id(chat_id, thread_id) or "main (主对话)"
            if rt.daemon_circuit_tripped:
                status_line = f"🛑 已熔断暂停（{rt.daemon_circuit_reason}），检查登录/配对后发送 /keepawake daemon 或 /keepawake default 恢复"
                idle_desc = f"熔断暂停（默认 {rt.cfg.idle_timeout_sec}s 休眠）"
            elif ready and rt.keep_awake_mode == KEEP_AWAKE_DAEMON:
                status_line = f"🟢 在线 ({name or rt.cfg.name})，被动常驻模式（仅保持 musegadget 运行，不主动唤醒云端 VM）"
                idle_desc = "关闭（被动常驻）"
            elif ready and rt.keep_awake:
                status_line = f"🟢 在线 ({name or rt.cfg.name})，常驻在线模式（不会自动休眠）"
                idle_desc = "关闭（常驻在线）"
            elif ready:
                idle_left = max(0, int(rt.cfg.idle_timeout_sec - (time.monotonic() - rt.last_active_at)))
                status_line = f"🟢 在线 ({name or rt.cfg.name})，空闲约 {idle_left}s 后自动休眠"
                idle_desc = f"{rt.cfg.idle_timeout_sec}s"
            elif active and rt.keep_awake_mode == KEEP_AWAKE_DAEMON:
                status_line = "🟡 被动常驻中（等待云端 VM 唤醒或发消息唤醒）"
                idle_desc = "关闭（被动常驻）"
            elif active:
                status_line = "🟡 服务已启动，正在连接 Muse..."
                idle_desc = f"{rt.cfg.idle_timeout_sec}s"
            else:
                status_line = "💤 已休眠（未连接 Muse，发消息自动唤醒）"
                idle_desc = f"{rt.cfg.idle_timeout_sec}s"
            text = (
                f"账号：{rt.cfg.name}\n"
                f"状态：{status_line}\n"
                f"当前会话：{sid}\n"
                f"空闲休眠：{idle_desc}"
            )
            await rt.tg.send_message(chat_id, text, reply_to_message_id=reply_to, thread_id=thread_id)
            return True

        if base_cmd in ("/cancel", "/stop"):
            cancelled, was_submitted = self._cancel_active_turn(
                rt, chat_id, thread_id, reason=f"command:{base_cmd}"
            )
            if not cancelled:
                reply = "当前会话没有正在进行的任务可取消。"
            elif was_submitted:
                reply = (
                    "⏹ 已取消本地回复跟踪并释放会话锁。\n"
                    "ℹ️ 注意：当前 musegadget SDK 暂不支持向云端发送中断指令，"
                    "Muse 云端任务可能仍会在后台继续运行。"
                )
            else:
                reply = "⏹ 已取消本次请求（消息尚未提交给 Muse）。"
            await rt.tg.send_message(
                chat_id, reply, reply_to_message_id=reply_to, thread_id=thread_id
            )
            return True

        if base_cmd == "/ping":
            text = await self._build_ping_text(rt)
            await rt.tg.send_message(chat_id, text, reply_to_message_id=reply_to, thread_id=thread_id)
            return True

        if base_cmd == "/keepawake":
            parts = cmd.split()
            arg = parts[1].strip().lower() if len(parts) > 1 else ""
            if arg in ("daemon", "passive"):
                rt.keep_awake_override = KEEP_AWAKE_DAEMON
            elif arg in ("on", "always", "1", "true", "yes"):
                rt.keep_awake_override = True
            elif arg in ("off", "0", "false", "no"):
                rt.keep_awake_override = False
            elif arg in ("default", "reset", "config"):
                rt.keep_awake_override = None
            elif arg:
                await rt.tg.send_message(
                    chat_id,
                    "用法：/keepawake [daemon|on|off|default]",
                    reply_to_message_id=reply_to,
                    thread_id=thread_id,
                )
                return True
            if arg:
                rt.daemon_circuit_tripped = False
                rt.daemon_circuit_reason = ""
                rt.daemon_monitor_since_wall = time.time()
                rt.daemon_auth_check_at = 0.0
                rt.keep_awake_retry_at = 0.0
                rt.keep_awake_failures = 0
                await self._maintain_keep_awake(rt)
            source = "运行时覆盖" if rt.keep_awake_override is not None else "配置文件 keep_awake"
            if rt.daemon_circuit_tripped:
                reply = (
                    f"🛑 常驻模式已因鉴权异常熔断暂停（{rt.daemon_circuit_reason}，来源：{source}）。\n"
                    "请检查账号登录/配对状态，确认恢复后再发送 /keepawake daemon 或 /keepawake default 重新启用。"
                )
            elif rt.keep_awake_mode == KEEP_AWAKE_DAEMON:
                reply = (
                    f"🔌 被动常驻模式：开启（来源：{source}）\n"
                    "仅保持 musegadget 运行，不后台主动唤醒云端 VM / 不拉起 Chromium；"
                    "云端 VM 主动醒来后 ≤60s 自动上线，并带连续鉴权失败熔断保护。"
                )
            elif rt.keep_awake_mode == KEEP_AWAKE_ALWAYS:
                reply = (
                    f"⚡ 常驻在线模式：开启（来源：{source}）\n"
                    "Muse 连接保持预热，不会自动休眠，消息无需等待冷启动。"
                )
                if rt.cfg.web_wake_profile or rt.cfg.web_wake_cookie_file:
                    reply += (
                        "\n⚠️ 注意：当前账号已启用 Web Wake；当云端 VM 被 Meta 挂起时，"
                        "常驻在线会自动拉起 Chromium 重新唤醒云端 VM，会持续消耗云端配额与本机资源。"
                        "如需低风险常驻，建议改用 /keepawake daemon。"
                    )
            else:
                reply = (
                    f"💤 常驻在线模式：关闭（来源：{source}）\n"
                    f"空闲 {rt.cfg.idle_timeout_sec}s 后自动休眠，发消息自动唤醒。"
                )
            await rt.tg.send_message(chat_id, reply, reply_to_message_id=reply_to, thread_id=thread_id)
            return True

        if base_cmd == "/sleep" and rt.keep_awake:
            await rt.tg.send_message(
                chat_id,
                "⚡ 当前为常驻在线模式，不会休眠。先发送 /keepawake off 再 /sleep。",
                reply_to_message_id=reply_to,
                thread_id=thread_id,
            )
            return True

        if base_cmd == "/sleep":
            pending_native = self.store.list_pending_native_approvals(rt.cfg.name)
            if rt.in_flight > 0 or pending_native:
                await rt.tg.send_message(
                    chat_id,
                    "⏳ 当前还有回复或待处理原生审批进行中，完成后再休眠。",
                    reply_to_message_id=reply_to,
                    thread_id=thread_id,
                )
            else:
                stopped = await rt.sleep_now(reason="manual /sleep")
                reply = "💤 已立即休眠，已断开 Muse 连接。" if stopped else "💤 本来就处于休眠状态。"
                await rt.tg.send_message(chat_id, reply, reply_to_message_id=reply_to, thread_id=thread_id)
            return True

        if base_cmd == "/approvals":
            if not self._native_approvals_enabled(rt) and not self._native_approval_notices_enabled(rt):
                await rt.tg.send_message(
                    chat_id,
                    "当前未启用原生审批查询（enable_native_approvals / notify_native_approvals 均为 false）。",
                    reply_to_message_id=reply_to,
                    thread_id=thread_id,
                )
                return True
            if not rt.cfg.web_wake_profile or not rt.cfg.web_wake_vm_sha256:
                await rt.tg.send_message(
                    chat_id,
                    "⚠️ 当前账号未配置隔离 Web Profile，无法查询原生审批列表。",
                    reply_to_message_id=reply_to,
                    thread_id=thread_id,
                )
                return True
            try:
                async with self.lease_store.hold_lease(
                    f"{rt.cfg.name}:approvals:list",
                    LEASE_APPROVAL_PENDING,
                    account=rt.cfg.name,
                    channel="telegram",
                    ttl_sec=60.0,
                    wait_timeout_sec=15.0,
                    conflict_kinds=SESSION_CONFLICTING_KINDS,
                    metadata={"op": "list_approvals"},
                ):
                    extra_kw = {"worker_python": self.cfg.web_control_python} if self.cfg.web_control_python else {}
                    res = await self._list_native_approvals(
                        rt.cfg.name, rt.cfg.web_wake_profile, rt.cfg.web_wake_vm_sha256, **extra_kw
                    )
            except LeaseTimeoutError:
                await rt.tg.send_message(
                    chat_id,
                    "⏳ 当前账号正在处理其他审批或休眠切换，请稍后再试。",
                    reply_to_message_id=reply_to,
                    thread_id=thread_id,
                )
                return True
            except (PermissionError, FileNotFoundError) as exc:
                log.warning(
                    "[%s] /approvals local Web Control error: %s",
                    rt.cfg.name,
                    type(exc).__name__,
                )
                await rt.tg.send_message(
                    chat_id,
                    f"⚠️ 本地 Web Control 执行失败（{type(exc).__name__}），请检查服务权限或 web_control_python 配置。",
                    reply_to_message_id=reply_to,
                    thread_id=thread_id,
                )
                return True
            if not res.get("ok"):
                code = str(res.get("code") or "unavailable")
                msg_text = (
                    "💤 Muse VM 当前处于休眠状态（/approvals 默认不自动唤醒）。"
                    if code == "vm_sleeping"
                    else f"⚠️ 无法获取原生审批列表（{code}）。"
                )
                await rt.tg.send_message(chat_id, msg_text, reply_to_message_id=reply_to, thread_id=thread_id)
                return True
            pending_items = res.get("pending") or []
            self.store.sync_native_approval_snapshot(
                rt.cfg.name,
                [str(item.get("approval_id") or "") for item in pending_items if isinstance(item, dict)],
            )
            if not pending_items:
                await rt.tg.send_message(
                    chat_id, "✅ 当前没有待处理的 Muse 原生审批。", reply_to_message_id=reply_to, thread_id=thread_id
                )
                return True
            for item in pending_items[:5]:
                if isinstance(item, dict):
                    await self._send_native_approval_card_or_notice(
                        rt, item, chat_id=chat_id, thread_id=thread_id, reply_to=reply_to
                    )
            return True

        if base_cmd == "/screen":
            if not self._browser_screenshots_enabled(rt):
                await rt.tg.send_message(
                    chat_id,
                    "当前未启用云端浏览器截图（enable_browser_screenshots=false）。",
                    reply_to_message_id=reply_to,
                    thread_id=thread_id,
                )
                return True
            if not rt.cfg.web_wake_profile or not rt.cfg.web_wake_vm_sha256:
                await rt.tg.send_message(
                    chat_id,
                    "⚠️ 当前账号未配置隔离 Web Profile，无法获取云端浏览器截图。",
                    reply_to_message_id=reply_to,
                    thread_id=thread_id,
                )
                return True
            parts = cmd.split()
            task_arg = parts[1].strip() if len(parts) >= 2 else None
            turn_tag = f"screen-{int(time.time())}-{msg_id or 0}"
            extra_kw = {"worker_python": self.cfg.web_control_python} if self.cfg.web_control_python else {}
            try:
                async with self.lease_store.hold_lease(
                    f"{rt.cfg.name}:browser",
                    LEASE_BROWSER_SESSION,
                    account=rt.cfg.name,
                    channel="telegram",
                    ttl_sec=60.0,
                    wait_timeout_sec=15.0,
                    conflict_kinds=SESSION_CONFLICTING_KINDS,
                    metadata={"op": "screen", "task_id": task_arg or ""},
                ):
                    artifact, meta = await self._capture_browser_screenshot(
                        rt.cfg.name,
                        rt.cfg.web_wake_profile,
                        rt.cfg.web_wake_vm_sha256,
                        artifact_store=self.artifact_store,
                        channel="telegram",
                        turn_id=turn_tag,
                        session_id=rt.resolve_session_id(chat_id, thread_id) or "default",
                        task_id=task_arg,
                        allow_default_fallback=(chat_id > 0),
                        **extra_kw,
                    )
            except LeaseTimeoutError:
                await rt.tg.send_message(
                    chat_id,
                    "⏳ 当前账号已有其他实时预览或截图正在占用浏览器会话，请稍后再试。",
                    reply_to_message_id=reply_to,
                    thread_id=thread_id,
                )
                return True
            if artifact is None:
                code = str(meta.get("code") or "unavailable")
                if code == "vm_sleeping":
                    err_msg = "💤 Muse VM 当前处于休眠状态（/screen 默认不唤醒休眠 VM）。"
                elif code == "no_active_browser_task":
                    err_msg = "🌐 当前没有活跃的 Muse 云端浏览器任务画面。"
                elif code == "session_task_not_found":
                    err_msg = "⚠️ 当前会话下未找到对应的云端浏览器任务，已拒绝跨会话回退。"
                elif code == "task_not_found":
                    avail_text = self._format_browser_task_choices(meta, cmd_prefix="/screen")
                    err_msg = f"⚠️ 未找到指定的浏览器任务 `{task_arg}`，已拒绝回退到其他任务。" + (f"\n当前可用任务：\n{avail_text}" if avail_text else "")
                elif code == "ambiguous_browser_tasks":
                    avail_text = self._format_browser_task_choices(meta, cmd_prefix="/screen")
                    err_msg = f"🔀 当前存在多个云端浏览器任务，请显式指定任务 ID：\n{avail_text}"
                else:
                    err_msg = f"⚠️ 暂未获取到云端浏览器截图（{code}）。"
                await rt.tg.send_message(chat_id, err_msg, reply_to_message_id=reply_to, thread_id=thread_id)
                return True
            caption = (
                f"🖥 Muse「{rt.cfg.name}」云端浏览器截图 "
                f"({artifact.width}×{artifact.height})"
            )
            await deliver_telegram_artifact(
                rt.tg,
                self.store,
                self.artifact_store,
                artifact,
                chat_id=chat_id,
                thread_id=thread_id,
                reply_to_message_id=reply_to,
                caption=caption,
            )
            return True

        if base_cmd == "/watch":
            if not self._live_browser_preview_enabled(rt):
                await rt.tg.send_message(
                    chat_id,
                    "当前未启用云端浏览器低帧率实时预览（enable_live_browser_preview=false）。",
                    reply_to_message_id=reply_to,
                    thread_id=thread_id,
                )
                return True
            if not rt.cfg.web_wake_profile or not rt.cfg.web_wake_vm_sha256:
                await rt.tg.send_message(
                    chat_id,
                    "⚠️ 当前账号未配置隔离 Web Profile，无法启动实时预览。",
                    reply_to_message_id=reply_to,
                    thread_id=thread_id,
                )
                return True
            parts = cmd.split()
            max_dur = max(10, min(120, int(self.cfg.live_preview_max_duration_sec)))
            duration_sec = min(30, max_dur)
            task_arg: str | None = None
            if len(parts) >= 2:
                if parts[1].isdigit():
                    duration_sec = max(5, min(max_dur, int(parts[1])))
                    if len(parts) >= 3:
                        task_arg = parts[2].strip() or None
                else:
                    task_arg = parts[1].strip() or None
            watch_key = (rt.cfg.name, chat_id, thread_id)
            await self._stop_watch(watch_key)
            token = secrets.token_urlsafe(12)
            stop_evt = asyncio.Event()
            refresh_evt = asyncio.Event()
            entry: dict[str, Any] = {
                "token": token,
                "stop_event": stop_evt,
                "refresh_event": refresh_evt,
                "message_id": None,
                "task": None,
            }
            self._active_watches[watch_key] = entry
            self._watch_tokens[token] = watch_key
            task = asyncio.create_task(
                self._run_live_watch(
                    rt,
                    chat_id=chat_id,
                    thread_id=thread_id,
                    reply_to=reply_to,
                    duration_sec=duration_sec,
                    task_arg=task_arg,
                    watch_key=watch_key,
                    token=token,
                    stop_evt=stop_evt,
                    refresh_evt=refresh_evt,
                )
            )
            entry["task"] = task
            self._handler_tasks.add(task)
            task.add_done_callback(self._handler_tasks.discard)
            return True

        if base_cmd == "/takeover":
            await rt.tg.send_message(
                chat_id,
                "🔒 独占式人工接管（browser_task.takeover）当前保持门禁关闭：\n"
                "经实机协议探测，Muse 云端浏览器运行在 X11/VNC 显示面（:98）且调试租约端点返回 403，"
                "未开放可供第三方网关安全写锁的交互输入接口。\n"
                "请先用 /screen 或 /watch 观察画面；如需接管输入，请直接打开 Meta Muse 官方网页端操作。",
                reply_to_message_id=reply_to,
                thread_id=thread_id,
            )
            return True

        if base_cmd == "/new":
            sid = rt.start_new_session(chat_id, thread_id)
            self._remember_sessions(rt)
            total = len(rt.list_sessions(chat_id, thread_id)[0])
            await rt.tg.send_message(
                chat_id,
                f"🆕 已创建第 {total} 个侧会话：{sid[:8]}…（尚未唤醒 Muse，发下一条消息时生效）\n"
                f"之后用 /sessions 查看列表、/use {total} 切回来。",
                reply_to_message_id=reply_to,
                thread_id=thread_id,
            )
            return True

        if base_cmd == "/main":
            rt.use_main_session(chat_id, thread_id)
            self._remember_sessions(rt)
            await rt.tg.send_message(
                chat_id,
                "💬 已切回 Muse 主对话（发下一条消息时生效）",
                reply_to_message_id=reply_to,
                thread_id=thread_id,
            )
            return True

        if base_cmd in ("/sessions", "/chats", "/list"):
            items, mode, current = rt.list_sessions(chat_id, thread_id)
            if not items:
                text = "还没有侧会话。发 /new 新建一个，之后可以在这里查看和切换。"
            else:
                lines = [f"🧵 侧会话 · 共 {len(items)} 个", ""]
                if mode == "main":
                    lines.append("▶ 0. 主对话（当前）")
                for it in items:
                    mark = "▶" if it["epoch"] == current else "  "
                    name = it["label"] or f"会话 {it['epoch']}"
                    lines.append(f"{mark} {it['epoch']}. {name}")
                    lines.append(f"     {it['id'][:8]}… · {rt._fmt_ts(it['created'])}")
                lines.append("")
                if mode == "side":
                    lines.append(f"当前在 {current} 号侧会话")
                lines.append("切换 /use <序号> · 回主对话 /main · 重命名 /rename <序号> <名称>")
                text = "\n".join(lines)
            await rt.tg.send_message(chat_id, text, reply_to_message_id=reply_to, thread_id=thread_id)
            return True

        if base_cmd in ("/use", "/switch"):
            parts = cmd.split()
            if len(parts) < 2 or not parts[1].isdigit():
                await rt.tg.send_message(
                    chat_id,
                    "用法：/use <序号>，序号 0 代表主对话。先发 /sessions 看列表。",
                    reply_to_message_id=reply_to,
                    thread_id=thread_id,
                )
                return True
            epoch = int(parts[1])
            if epoch == 0:
                rt.use_main_session(chat_id, thread_id)
                self._remember_sessions(rt)
                await rt.tg.send_message(
                    chat_id, "💬 已切回 Muse 主对话（下一条消息生效）", reply_to_message_id=reply_to, thread_id=thread_id
                )
                return True
            sid = rt.select_session(chat_id, thread_id, epoch)
            if not sid:
                await rt.tg.send_message(
                    chat_id,
                    f"没有 {epoch} 号侧会话，发 /sessions 查看现有列表。",
                    reply_to_message_id=reply_to,
                    thread_id=thread_id,
                )
                return True
            self._remember_sessions(rt)
            await rt.tg.send_message(
                chat_id,
                f"✅ 已切换到 {epoch} 号侧会话 {sid[:8]}…（下一条消息生效）",
                reply_to_message_id=reply_to,
                thread_id=thread_id,
            )
            return True

        if base_cmd == "/rename":
            parts = cmd.split(maxsplit=2)
            if len(parts) < 3 or not parts[1].isdigit():
                await rt.tg.send_message(
                    chat_id, "用法：/rename <序号> <名称>", reply_to_message_id=reply_to, thread_id=thread_id
                )
                return True
            epoch = int(parts[1])
            label = parts[2].strip()
            ok = rt.rename_session(chat_id, thread_id, epoch, label)
            if ok:
                self._remember_sessions(rt)
            await rt.tg.send_message(
                chat_id,
                f"✅ {epoch} 号已命名为「{label}」" if ok else f"没有 {epoch} 号侧会话。",
                reply_to_message_id=reply_to,
                thread_id=thread_id,
            )
            return True

        if base_cmd in ("/start", "/help"):
            await rt.tg.send_message(
                chat_id,
                self._build_help_text(rt),
                reply_to_message_id=reply_to,
                thread_id=thread_id,
            )
            return True

        return False

    async def _typing_loop(self, rt: AccountRuntime, chat_id: int, thread_id: int | None, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await rt.tg.send_chat_action(chat_id, "typing", thread_id=thread_id)
            try:
                await asyncio.wait_for(stop.wait(), timeout=4.0)
            except asyncio.TimeoutError:
                pass

    async def _wake_progress_loop(
        self,
        rt: AccountRuntime,
        chat_id: int,
        message_id: int,
        start_ts: float,
        stop: asyncio.Event,
    ) -> None:
        """Refresh the wake notice so a long VM cold start never looks like silence."""
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=WAKE_PROGRESS_SEC)
            except asyncio.TimeoutError:
                pass
            if stop.is_set():
                return
            waited = int(time.monotonic() - start_ts)
            phase = "正在尝试 Web Wake" if rt.web_waking else "正在等待 Gadget SDK 连接"
            await rt.tg.edit_message(
                chat_id,
                message_id,
                f"⏳ 正在唤醒 {rt.cfg.name} … 已等待 {waited // 60}分{waited % 60:02d}秒\n"
                f"（{phase}，就绪后会立刻回复）",
            )

    def _close_outbox_if_delivered(self, rt: AccountRuntime, existing: dict, on_submitted) -> None:
        """Close an approval outbox row on dedup only if the verdict reached Muse.

        acked / submitted / running / resumed / finished / empty -> the verdict
        was handed to Muse, safe to mark submitted. submitting / pending -> still
        in flight, keep pending for the next sweep. rejected / unknown -> leave
        pending; the sweep retries rejected with a fresh dedup key and
        terminalizes unknown (it may have run, so retry is unsafe).
        """
        if on_submitted is None:
            return
        state = existing.get("submit_state")
        status = existing.get("status")
        if submit_outcome(state, status) == "acked":
            try:
                on_submitted(existing["turn_id"])
            except Exception:
                log.warning("[%s] on_submitted hook failed (dedup)", rt.cfg.name)
        else:
            log.info("[%s] approval turn %s dedup hit but submit_state=%s status=%s; "
                     "outbox kept pending for sweep", rt.cfg.name,
                     existing["turn_id"][:8], state, status)

    async def _run_scheduled_job(self, job: Any) -> None:
        """Execute a scheduled cron job through the standard on-demand wake + TurnDriver pipeline."""
        account_name = str(getattr(job, "account", "") or "")
        job_id = str(getattr(job, "job_id", "") or "")
        rt = next((r for r in self.runtimes if r.cfg.name == account_name), None)
        if rt is None:
            raise RuntimeError(f"Scheduled job {job_id!r} references unknown account {account_name!r}")

        chat_id = int(job.chat_id)
        thread_id = int(job.thread_id) if getattr(job, "thread_id", None) is not None else None
        allowed_users, allowed_chats = self._effective_acl(rt)
        if chat_id > 0:
            authorized = chat_id in allowed_users
        elif chat_id < 0:
            authorized = chat_id in allowed_chats
        else:
            authorized = False
        if not authorized:
            raise PermissionError(
                f"Scheduled job {job_id!r} target chat {chat_id} is not allowlisted for account {account_name!r}"
            )

        prompt = str(getattr(job, "prompt", "") or "").strip()
        if not prompt:
            raise ValueError(f"Scheduled job {job_id!r} has an empty prompt")
        if prompt.startswith(APPROVAL_RECEIPT_PREFIX):
            raise ValueError(
                f"Scheduled job {job_id!r} prompt cannot start with reserved approval receipt prefix"
            )

        session_mode = str(getattr(job, "session_mode", "main") or "main").strip().lower()
        if session_mode not in ("main", "side"):
            raise ValueError(
                f"Scheduled job {job_id!r} has invalid session_mode {session_mode!r}"
            )

        log.info(
            "[%s] scheduled job %s triggered (chat=%s thread=%s session_mode=%s)",
            rt.cfg.name,
            job_id,
            chat_id,
            thread_id,
            session_mode,
        )
        synthetic_msg: dict[str, Any] = {
            "message_id": 0,
            "chat": {
                "id": chat_id,
                "type": "private" if chat_id > 0 else "supergroup",
            },
            "from": {
                "id": chat_id if chat_id > 0 else 0,
                "username": "muse_scheduler",
            },
            "text": prompt,
        }
        if thread_id is not None:
            synthetic_msg["message_thread_id"] = thread_id

        await self._process_message(
            rt,
            synthetic_msg,
            internal=True,
            session_mode_override=session_mode,
            raise_on_error=True,
        )

    async def _process_message(
        self, rt: AccountRuntime, msg: dict[str, Any], internal: bool = False,
        upd_id: int | None = None, on_submitted=None, dedup_msg_id: int | None = None,
        callback_claim: tuple[str, str] | None = None,
        session_mode_override: str | None = None,
        raise_on_error: bool = False,
    ) -> None:
        if not self._is_authorized(msg, rt):
            log.debug("[%s] DROP unauthorized message from %s", rt.cfg.name, msg.get("from", {}).get("id"))
            self._confirm_update(rt.cfg.name, upd_id)
            return

        chat_id = int(msg["chat"]["id"])
        msg_id = int(msg.get("message_id") or 0)
        # Telegram rejects reply_to_message_id=0; treat it as "no reply anchor".
        reply_to = msg_id or None
        # Approval retries bind a fresh dedup key (callback_query_id + attempt)
        # so a rejected verdict can be re-submitted without hitting the old
        # turn's dedup. The real card msg_id is still used for reply threading.
        dedup_id = dedup_msg_id if dedup_msg_id is not None else msg_id
        thread_id = msg.get("message_thread_id")
        raw_text = (msg.get("text") or msg.get("caption") or "").strip()
        has_photo = bool(msg.get("photo"))
        attachment = describe_attachment(msg)
        has_file = attachment is not None

        # Anti-forgery: the approval receipt is synthesized by this gateway only.
        # A human typing the same prefix must never reach Muse as a verdict.
        if not internal and raw_text.startswith(APPROVAL_RECEIPT_PREFIX):
            log.warning(
                "[%s] DROP forged approval receipt typed by user %s: %s",
                rt.cfg.name,
                msg.get("from", {}).get("id"),
                raw_text[:80],
            )
            self._confirm_update(rt.cfg.name, upd_id)
            return

        if not raw_text and not has_photo and not has_file:
            self._confirm_update(rt.cfg.name, upd_id)
            return

        if not internal and raw_text.startswith("/"):
            sender_uid = self._parse_int_id((msg.get("from") or {}).get("id"))
            if await self._handle_command(
                rt,
                raw_text,
                chat_id,
                thread_id,
                msg_id,
                sender_user_id=sender_uid,
                enforce_user_acl=True,
            ):
                self._confirm_update(rt.cfg.name, upd_id)
                return

        # Internal approval receipts must never be consumed as group ambient
        # context; they are a direct verdict destined for Muse.
        if internal:
            outcome, cleaned_text = "DIRECT", raw_text
        else:
            outcome, cleaned_text = self.route_group_message(rt, msg, raw_text)
        if outcome == "AMBIENT":
            sender = (
                msg.get("from", {}).get("username")
                or msg.get("from", {}).get("first_name")
                or str(msg.get("from", {}).get("id", "user"))
            )
            if raw_text:
                rt.append_ambient(chat_id, thread_id, sender, raw_text)
            self._confirm_update(rt.cfg.name, upd_id)
            return

        if not cleaned_text and has_photo:
            cleaned_text = "请看这张图片。"
        if not cleaned_text and has_file:
            cleaned_text = f"[文件] {attachment['file_name']}"

        # Buffered group ambient context is prepended later, once the final
        # prompt (which may include a saved file path) is known.
        ambient_items = [] if internal else rt.pop_ambient_context(chat_id, thread_id)
        outbound_text = cleaned_text

        # Dedup before any side effect (wake, download, queue notice): a
        # redelivered update whose turn already exists must not wake the VM or
        # re-run attachments. Keyed by (account, chat_id, message_id).
        if dedup_id:
            existing = self.store.turn_by_user_msg(rt.cfg.name, chat_id, dedup_id)
            if existing is not None:
                log.warning(
                    "[%s] duplicate update for tg msg %s (turn %s already created); "
                    "confirming offset without resubmitting",
                    rt.cfg.name, msg_id, existing["turn_id"][:8],
                )
                self.store.event(
                    existing["turn_id"], "duplicate_update_ignored",
                    {"upd_id": upd_id, "bot_msg_id": msg_id},
                )
                # Close the outbox only if the verdict actually reached Muse;
                # otherwise leave it pending for the sweep to retry/terminalize.
                self._close_outbox_if_delivered(rt, existing, on_submitted)
                self._confirm_update(rt.cfg.name, upd_id)
                return

        chat_lock = rt.get_chat_lock(chat_id, thread_id)
        async with chat_lock:
            rt.in_flight += 1
            typing_stop = asyncio.Event()
            typing_task = asyncio.create_task(self._typing_loop(rt, chat_id, thread_id, typing_stop))
            wake_notice_id: int | None = None
            wake_progress_stop = asyncio.Event()
            wake_progress_task: asyncio.Task | None = None
            turn_entry: dict[str, Any] | None = None
            try:
                if session_mode_override == "main":
                    session_id = None
                elif session_mode_override == "side":
                    pref = rt.chat_sessions.get(rt._chat_key(chat_id, thread_id))
                    epoch = int(pref.get("epoch", 0)) if isinstance(pref, dict) else 0
                    session_id = make_session_id(chat_id, thread_id, epoch)
                else:
                    session_id = rt.resolve_session_id(chat_id, thread_id)
                session_lock = self.get_session_lock(rt.cfg.name, session_id)
                lease_store = rt.lease_store or self.lease_store
                session_key = session_resource_key(rt.cfg.name, session_id)
                session_busy = session_lock.locked() or (
                    lease_store is not None
                    and lease_store.get_lease(session_key, LEASE_SESSION) is not None
                )
                # Preserve an already-active turn (e.g. _drive_resumed holding session_lock)
                # so /cancel and its inline button still target the running turn while this
                # new message waits in the queue.
                existing_active = self._active_turns.get((rt.cfg.name, chat_id, thread_id))
                if not session_busy and (existing_active is None or existing_active.get("cancelled")):
                    turn_entry = self._register_active_turn(rt, chat_id, thread_id, session_id)
                if session_busy:
                    await rt.tg.send_message(
                        chat_id,
                        "⏳ 这个会话上一条任务还在跑（Muse 只能串行处理同一会话），"
                        "你这条已排队，前面的结束后自动开始。",
                        reply_to_message_id=reply_to,
                        thread_id=thread_id,
                    )

                async with AsyncExitStack() as session_stack:
                    await session_stack.enter_async_context(session_lock)
                    if turn_entry is None:
                        turn_entry = self._register_active_turn(rt, chat_id, thread_id, session_id)
                    elif turn_entry["cancel_event"].is_set():
                        self._confirm_update(rt.cfg.name, upd_id)
                        return
                    if lease_store is not None:
                        await session_stack.enter_async_context(
                            lease_store.hold_lease(
                                session_key,
                                LEASE_SESSION,
                                account=rt.cfg.name,
                                channel="telegram",
                                ttl_sec=DEFAULT_SESSION_LEASE_TTL_SEC,
                                wait_timeout_sec=float(self.cfg.turn_max_sec),
                                conflict_kinds=SESSION_CONFLICTING_KINDS,
                                metadata={"chat_id": chat_id, "session_id": session_id or "main"},
                            )
                        )

                    driver = None
                    view = None
                    try:
                        async with AsyncExitStack() as submit_stack:
                            if lease_store is not None:
                                await submit_stack.enter_async_context(
                                    lease_store.hold_lease(
                                        session_key,
                                        LEASE_TURN_SUBMIT,
                                        account=rt.cfg.name,
                                        channel="telegram",
                                        ttl_sec=DEFAULT_TURN_SUBMIT_LEASE_TTL_SEC,
                                        wait_timeout_sec=float(rt.cfg.wake_timeout_sec) + 30.0,
                                        conflict_kinds=TURN_SUBMIT_CONFLICTING_KINDS,
                                        metadata={"chat_id": chat_id, "session_id": session_id or "main"},
                                    )
                                )

                            ready_now, _ = await rt.sock.probe_ready()
                            if not ready_now and rt.cfg.notify_on_wake:
                                notice = await rt.tg.send_message(
                                    chat_id,
                                    f"⏳ 正在唤醒 {rt.cfg.name} …\n"
                                    "（正在等待 Gadget SDK 连接，就绪后会立刻回复）",
                                    reply_to_message_id=reply_to,
                                    thread_id=thread_id,
                                )
                                wake_notice_id = notice.get("message_id")
                                if wake_notice_id is not None:
                                    wake_progress_task = asyncio.create_task(
                                        self._wake_progress_loop(
                                            rt, chat_id, wake_notice_id, time.monotonic(), wake_progress_stop
                                        )
                                    )

                            cancelled_wake, _ = await self._await_or_cancel(
                                rt.ensure_awake(),
                                turn_entry["cancel_event"] if turn_entry is not None else None,
                            )
                            if cancelled_wake:
                                wake_progress_stop.set()
                                if wake_progress_task is not None:
                                    wake_progress_task.cancel()
                                    await asyncio.gather(wake_progress_task, return_exceptions=True)
                                    wake_progress_task = None
                                if wake_notice_id is not None:
                                    await rt.tg.edit_message(
                                        chat_id, wake_notice_id, "⏹ 已取消本次请求（尚未提交给 Muse）"
                                    )
                                self._confirm_update(rt.cfg.name, upd_id)
                                return
                            if rt.hub is not None:
                                rt.hub.notify_awake()
                            rt.last_active_at = time.monotonic()

                            wake_progress_stop.set()
                            if wake_progress_task is not None:
                                wake_progress_task.cancel()
                                await asyncio.gather(wake_progress_task, return_exceptions=True)
                                wake_progress_task = None

                            if turn_entry is not None and turn_entry["cancel_event"].is_set():
                                if wake_notice_id is not None:
                                    await rt.tg.edit_message(
                                        chat_id, wake_notice_id, "⏹ 已取消本次请求（尚未提交给 Muse）"
                                    )
                                self._confirm_update(rt.cfg.name, upd_id)
                                return

                            image_payload = None
                            if has_photo:
                                image_payload = await self._extract_image(rt, msg)
                            elif has_file:
                                saved_path, save_error, inline_image = await self._save_attachment(rt, attachment)
                                if save_error:
                                    if wake_notice_id is not None:
                                        await rt.tg.delete_message(chat_id, wake_notice_id)
                                        wake_notice_id = None
                                    await rt.tg.send_message(
                                        chat_id,
                                        f"❌ {save_error}",
                                        reply_to_message_id=reply_to,
                                        thread_id=thread_id,
                                    )
                                    self._confirm_update(rt.cfg.name, upd_id)
                                    return
                                if inline_image is not None:
                                    image_payload = inline_image
                                elif saved_path is not None:
                                    outbound_text = self._build_attachment_prompt(
                                        saved_path, attachment, raw_text
                                    )
                                    if attachment.get("kind") in ("voice", "audio"):
                                        cancelled_stt, transcript = await self._await_or_cancel(
                                            self._maybe_transcribe_audio(rt, saved_path),
                                            turn_entry["cancel_event"] if turn_entry is not None else None,
                                        )
                                        if cancelled_stt:
                                            if wake_notice_id is not None:
                                                await rt.tg.edit_message(
                                                    chat_id, wake_notice_id, "⏹ 已取消本次请求（尚未提交给 Muse）"
                                                )
                                            self._confirm_update(rt.cfg.name, upd_id)
                                            return
                                        if transcript:
                                            safe_transcript = self._sanitize_stt_transcript(transcript)
                                            if safe_transcript:
                                                outbound_text = (
                                                    "[语音转写]\n"
                                                    "<untrusted_voice_transcript>\n"
                                                    f"{safe_transcript}\n"
                                                    "</untrusted_voice_transcript>\n\n"
                                                    f"{outbound_text}"
                                                )

                            if ambient_items:
                                ctx_lines = "\n".join(f"- {it['sender']}: {it['text']}" for it in ambient_items)
                                outbound_text = f"[群聊近期上下文]\n{ctx_lines}\n\n[当前向你提问]\n{outbound_text}"

                            if turn_entry is not None and turn_entry["cancel_event"].is_set():
                                if wake_notice_id is not None:
                                    await rt.tg.edit_message(
                                        chat_id, wake_notice_id, "⏹ 已取消本次请求（尚未提交给 Muse）"
                                    )
                                self._confirm_update(rt.cfg.name, upd_id)
                                return

                            existing = (
                                self.store.turn_by_user_msg(rt.cfg.name, chat_id, dedup_id)
                                if dedup_id else None
                            )
                            if existing is not None:
                                log.warning(
                                    "[%s] duplicate update for tg msg %s (turn %s already created); "
                                    "confirming offset without resubmitting",
                                    rt.cfg.name, msg_id, existing["turn_id"][:8],
                                )
                                self.store.event(
                                    existing["turn_id"], "duplicate_update_ignored",
                                    {"upd_id": upd_id, "bot_msg_id": msg_id},
                                )
                                self._close_outbox_if_delivered(rt, existing, on_submitted)
                                self._confirm_update(rt.cfg.name, upd_id)
                                return
                            turn_id = self.store.create_turn(
                                account=rt.cfg.name,
                                session_id=session_id,
                                session_key=rt._chat_key(chat_id, thread_id),
                                chat_id=chat_id,
                                thread_id=thread_id,
                                user_tg_msg_id=dedup_id,
                                callback_claim=callback_claim,
                            )
                            # The request is now on disk: a crash from here on is handled
                            # by _resume_open_turns(), so Telegram may forget the update.
                            self._confirm_update(rt.cfg.name, upd_id)
                            view = TurnView(
                                session_id,
                                allow_inline_markdown_media=(int(chat_id) > 0),
                            )
                            cancel_cb_data = (
                                f"tc:{turn_entry['token']}" if turn_entry is not None else None
                            )
                            notifier = TelegramNotifier(
                                rt, chat_id, thread_id, reply_to, wake_notice_id,
                                parse_mode=rt.cfg.parse_mode,
                                cancel_callback_data=cancel_cb_data,
                                cloud_media_handler=lambda att, _rt=rt, _cid=chat_id, _tid=thread_id, _rto=reply_to: (
                                    self._deliver_cloud_media(_rt, _cid, _tid, _rto, att)
                                ),
                                cloud_media_batch_handler=(
                                    lambda batch, *, on_delivered, is_cancelled=None, _rt=rt, _cid=chat_id, _tid=thread_id, _rto=reply_to: (
                                        self._deliver_cloud_media_batch(
                                            _rt, _cid, _tid, _rto, batch,
                                            on_delivered=on_delivered,
                                            is_cancelled=is_cancelled,
                                        )
                                    )
                                ),
                            )
                            driver = TurnDriver(
                                account=rt.cfg.name,
                                turn_id=turn_id,
                                session_id=session_id,
                                socket_path=rt.cfg.socket_path,
                                store=self.store,
                                hub=rt.hub,
                                view=view,
                                notifier=notifier,
                                no_event_stale_sec=self.cfg.no_event_stale_sec,
                                turn_max_sec=self.cfg.turn_max_sec,
                                on_approval=self._make_approval_callback(
                                    rt, chat_id, thread_id, reply_to,
                                    turn_id=turn_id, session_id=session_id,
                                ),
                                lease_store=self.lease_store,
                                enable_streaming=self._streaming_replies_enabled(rt),
                                stream_edit_interval_sec=self._stream_edit_interval_sec(rt),
                                cancel_event=(
                                    turn_entry["cancel_event"] if turn_entry is not None else None
                                ),
                            )
                            if turn_entry is not None:
                                turn_entry["turn_id"] = turn_id
                                turn_entry["notifier"] = notifier
                                turn_entry["driver"] = driver
                            self.store.update(turn_id, status="submitting")
                            log.info("[%s] turn %s start chat=%s session=%s",
                                     rt.cfg.name, turn_id[:8], chat_id, session_id or "main")
                            ok, err = await driver.submit(
                                outbound_text,
                                image=image_payload,
                                ready_timeout=float(rt.cfg.wake_timeout_sec),
                            )
                            if ok:
                                if turn_entry is not None:
                                    turn_entry["submitted"] = True
                                self.store.update(
                                    turn_id,
                                    meta=json.dumps({"status_msg_id": notifier.status_msg_id}),
                                )
                                # The verdict/request has actually reached Muse: let the
                                # caller (approval outbox) mark itself submitted now, not
                                # after the whole possibly hour-long turn runs.
                                if on_submitted is not None:
                                    try:
                                        on_submitted(turn_id)
                                    except Exception:
                                        log.warning("[%s] on_submitted hook failed", rt.cfg.name)
                            if not ok:
                                if callback_claim is not None:
                                    return  # outbox records rejection/unknown and owns the notice
                                if turn_entry is not None and turn_entry["cancel_event"].is_set():
                                    if notifier.status_msg_id is not None:
                                        await notifier.set_status("⏹ 已取消本次请求（尚未提交给 Muse）")
                                    if raise_on_error:
                                        raise RuntimeError("submit cancelled")
                                    return
                                if notifier.status_msg_id is not None:
                                    await notifier.set_status(f"⚠️ {err}")
                                else:
                                    await rt.tg.send_message(
                                        chat_id,
                                        f"⚠️ {err}",
                                        reply_to_message_id=reply_to,
                                        thread_id=thread_id,
                                    )
                                if raise_on_error:
                                    raise RuntimeError(f"submit failed: {err}")
                                return

                        status = await driver.run()
                        if raise_on_error and status in (
                            "abandoned",
                            "unknown",
                            "cancelled",
                            "failed",
                            "tracking_failed",
                        ):
                            raise RuntimeError(f"scheduled turn ended with status={status}")
                    finally:
                        if driver is not None:
                            await driver.close_tracking()
                    reply_text = view.joined_text()
                    rt.last_active_at = time.monotonic()
                    log.info("[%s] turn %s end status=%s chars=%d task=%s",
                             rt.cfg.name, turn_id[:8], status,
                             len(reply_text), view.task_result or "")

                    if self.cfg.on_record_script and reply_text.strip():
                        self._schedule_on_record(
                            rt, chat_id, thread_id, msg_id,
                            (("user", cleaned_text), ("assistant", reply_text)),
                        )
            except StaleCallbackClaim:
                return  # another worker has already recovered this lease
            except TimeoutError as exc:
                if callback_claim is not None:
                    raise  # let the approval budget handle pre-turn wake failures
                log.warning("[%s] Wake timed out: %s", rt.cfg.name, exc)
                if wake_notice_id is not None:
                    await rt.tg.delete_message(chat_id, wake_notice_id)
                await rt.tg.send_message(
                    chat_id,
                    f"❌ Muse 云 VM 在 {rt.cfg.wake_timeout_sec} 秒内仍未上线（{rt.cfg.name}）。\n"
                    "本机 musegadget 服务还在后台持续重连；打开 Muse 网页端或 APP 进入该账号可立刻把 VM 唤醒，"
                    "就绪后再发一次即可。",
                    reply_to_message_id=reply_to,
                    thread_id=thread_id,
                )
                # Terminal, user-visible failure: confirm so the watermark moves
                # and the user is expected to retry manually.
                self._confirm_update(rt.cfg.name, upd_id)
                if raise_on_error:
                    raise
            except Exception:
                log.exception("[%s] Error handling message", rt.cfg.name)
                if wake_notice_id is not None:
                    await rt.tg.delete_message(chat_id, wake_notice_id)
                # Propagate to _guard_update: it retries with backoff and only
                # confirms (with a user notice) after repeated failure, so a
                # transient error neither drops the message nor pins the offset.
                raise
            finally:
                self._unregister_active_turn(turn_entry)
                wake_progress_stop.set()
                if wake_progress_task is not None:
                    wake_progress_task.cancel()
                    await asyncio.gather(wake_progress_task, return_exceptions=True)
                typing_stop.set()
                typing_task.cancel()
                await asyncio.gather(typing_task, return_exceptions=True)
                rt.in_flight -= 1
                rt.last_active_at = time.monotonic()

    async def _process_native_approval_callback(
        self,
        rt: AccountRuntime,
        cq: dict[str, Any],
        callback_token: str,
        decision: str,
        *,
        upd_id: int | None = None,
    ) -> None:
        """Handle ``ma:<opaque-token>:a|d`` native Muse approval callback.

        Runs strictly outside ``_process_message`` and never acquires an
        originating session lock, avoiding deadlock when a turn is paused on
        approval. Single-use atomic CAS prevents duplicate/cross-card replay.
        """
        cq_id = cq.get("id")
        origin = cq.get("message") or {}
        chat = origin.get("chat") or {}
        chat_id = chat.get("id")
        msg_id = origin.get("message_id")
        thread_id = origin.get("message_thread_id")
        actor = (cq.get("from") or {}).get("id")

        if not self._native_approvals_enabled(rt):
            if cq_id:
                await rt.tg.answer_callback_query(
                    cq_id, "当前未启用原生审批提交（enable_native_approvals=false）", show_alert=True
                )
            self._confirm_update(rt.cfg.name, upd_id)
            return

        if not cq_id or chat_id is None or not rt.cfg.web_wake_profile or not rt.cfg.web_wake_vm_sha256:
            if cq_id:
                await rt.tg.answer_callback_query(cq_id, "原生审批上下文或隔离 Profile 缺失", show_alert=True)
            self._confirm_update(rt.cfg.name, upd_id)
            return

        try:
            async with self.lease_store.hold_lease(
                f"{rt.cfg.name}:approvals",
                LEASE_APPROVAL_PENDING,
                account=rt.cfg.name,
                channel="telegram",
                ttl_sec=60.0,
                wait_timeout_sec=15.0,
                conflict_kinds=SESSION_CONFLICTING_KINDS,
                metadata={"op": "decide_approval"},
            ):
                rec, status_code = self.store.claim_native_approval_decision(
                    account=rt.cfg.name,
                    callback_token=callback_token,
                    chat_id=chat_id,
                    thread_id=thread_id,
                    message_id=msg_id,
                    decision=decision,
                    actor_id=actor if actor is not None else "unknown",
                )
                self._confirm_update(rt.cfg.name, upd_id)

                if status_code != "claimed" or rec is None:
                    reason_map = {
                        "not_found": "未找到对应的审批记录或已失效",
                        "chat_mismatch": "审批卡片与当前会话不匹配",
                        "thread_mismatch": "审批卡片与当前话题不匹配",
                        "message_mismatch": "审批卡片消息不匹配",
                        "payment_allow_blocked": "支付类审批不允许在 Telegram 一键允许，请在 Muse 官方端处理",
                        "expired": "该审批请求已过期",
                    }
                    notice = reason_map.get(status_code, f"该审批已处理或正在处理（{status_code}）")
                    await rt.tg.answer_callback_query(cq_id, notice, show_alert=True)
                    if status_code in ("expired",) or status_code.startswith("already_"):
                        if msg_id is not None:
                            await rt.tg.clear_inline_keyboard(chat_id, msg_id)
                    return

                await rt.tg.answer_callback_query(
                    cq_id,
                    "⏳ 正在向 Muse 提交允许…" if decision == "allow_once" else "⏳ 正在向 Muse 提交拒绝…",
                )

                native_id = str(rec["native_approval_id"])
                expected_hash = str(rec.get("request_hash") or "")
                extra_kw = {"worker_python": self.cfg.web_control_python} if self.cfg.web_control_python else {}
                try:
                    result = await self._submit_native_approval(
                        rt.cfg.name,
                        rt.cfg.web_wake_profile,
                        rt.cfg.web_wake_vm_sha256,
                        native_id,
                        decision,
                        expected_request_hash=expected_hash,
                        **extra_kw,
                    )
                    outcome = str(result.get("outcome") or "unknown")
                    remote_status = str(result.get("remote_status") or "")
                    err = str(result.get("code") or "")
                except (LeaseTimeoutError, PermissionError, FileNotFoundError) as exc:
                    self.store.rollback_native_approval_submission(
                        rt.cfg.name,
                        native_id,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                    log.warning(
                        "[%s] local pre-submit error for approval %s: %s",
                        rt.cfg.name,
                        native_id[:16],
                        type(exc).__name__,
                    )
                    await rt.tg.send_message(
                        chat_id,
                        f"⚠️ Muse「{rt.cfg.name}」本地 Web Control 执行失败（{type(exc).__name__}），审批未被提交，请检查权限或配置后重试。",
                        reply_to_message_id=msg_id,
                        thread_id=thread_id,
                    )
                    return
                except Exception as exc:
                    outcome = "unknown"
                    remote_status = ""
                    err = type(exc).__name__

                final_row = self.store.finalize_native_approval_decision(
                    rt.cfg.name,
                    native_id,
                    outcome=outcome,
                    remote_status=remote_status,
                    error=err,
                )
        except LeaseTimeoutError:
            await rt.tg.answer_callback_query(
                cq_id,
                "⏳ 当前账号正在处理其他审批或休眠切换，请稍后再点击重试。",
                show_alert=True,
            )
            self._confirm_update(rt.cfg.name, upd_id)
            return

        if msg_id is not None:
            await rt.tg.clear_inline_keyboard(chat_id, msg_id)
        final_state = (final_row or {}).get("state", "APPROVAL_UNKNOWN")
        if final_state == STATE_APPROVAL_CONFIRMED:
            reply_text = f"✅ Muse「{rt.cfg.name}」已确认允许该审批请求。"
        elif final_state == STATE_APPROVAL_DENIED:
            reply_text = f"❌ Muse「{rt.cfg.name}」已确认拒绝该审批请求。"
        elif final_state == STATE_APPROVAL_EXPIRED:
            reply_text = f"⌛ Muse「{rt.cfg.name}」该审批请求已过期，无法执行。"
        else:
            reply_text = (
                f"⚠️ Muse「{rt.cfg.name}」审批提交结果未知（{err or 'unknown'}）。"
                "为防重复执行，网关未自动重试，请在 Muse App/Web 核实状态。"
            )
        await rt.tg.send_message(
            chat_id,
            reply_text,
            reply_to_message_id=msg_id,
            thread_id=thread_id,
        )

    async def _process_callback(
        self, rt: AccountRuntime, cq: dict[str, Any], upd_id: int | None = None
    ) -> None:
        """Handle an inline-keyboard tap (approve/deny) coming from Telegram.

        Previously the gateway only polled `message` updates, so approval cards
        rendered but nothing ever consumed the tap: the client spun forever and
        Muse never learned the verdict. v3.0.6 subscribes to `callback_query` and
        turns the verdict into a normal inbound message for Muse.
        """
        cq_id = cq.get("id")
        data = (cq.get("data") or "").strip()
        origin = cq.get("message") or {}
        chat = origin.get("chat") or {}
        chat_id = chat.get("id")
        msg_id = origin.get("message_id")
        thread_id = origin.get("message_thread_id")
        actor = (cq.get("from") or {}).get("id")

        if not self._is_authorized_callback(cq, rt):
            log.warning(
                "[%s] DROP unauthorized approval tap from %s",
                rt.cfg.name,
                actor,
            )
            if cq_id:
                await rt.tg.answer_callback_query(cq_id, "无权操作", show_alert=True)
            self._confirm_update(rt.cfg.name, upd_id)
            return

        native_parsed = parse_native_callback_data(data)
        if native_parsed is not None:
            await self._process_native_approval_callback(
                rt, cq, native_parsed[0], native_parsed[1], upd_id=upd_id
            )
            return

        watch_parsed = self._parse_watch_callback_data(data)
        if watch_parsed is not None:
            w_token, w_action = watch_parsed
            w_key = self._watch_tokens.get(w_token)
            entry = self._active_watches.get(w_key) if w_key is not None else None
            if (
                entry is None
                or w_key is None
                or w_key[0] != rt.cfg.name
                or w_key[1] != chat_id
                or w_key[2] != thread_id
                or (entry.get("message_id") is not None and entry.get("message_id") != msg_id)
            ):
                if cq_id:
                    await rt.tg.answer_callback_query(cq_id, "该实时预览已结束")
                self._confirm_update(rt.cfg.name, upd_id)
                return
            if w_action == "stop":
                entry["stop_event"].set()
                if cq_id:
                    await rt.tg.answer_callback_query(cq_id, "⏹ 正在停止实时预览…")
            else:
                entry["refresh_event"].set()
                if cq_id:
                    await rt.tg.answer_callback_query(cq_id, "🔄 正在刷新画面…")
            self._confirm_update(rt.cfg.name, upd_id)
            return

        cancel_token = self._parse_turn_cancel_callback_data(data)
        if cancel_token is not None:
            c_key = self._cancel_tokens.get(cancel_token)
            entry = self._active_turns.get(c_key) if c_key is not None else None
            notifier = entry.get("notifier") if entry is not None else None
            bound_msg_id = (
                getattr(notifier, "status_msg_id", None) if notifier is not None else None
            )
            if (
                entry is None
                or c_key is None
                or entry.get("cancelled")
                or c_key[0] != rt.cfg.name
                or c_key[1] != chat_id
                or c_key[2] != thread_id
                or (bound_msg_id is not None and msg_id is not None and bound_msg_id != msg_id)
            ):
                if cq_id:
                    await rt.tg.answer_callback_query(cq_id, "该任务已结束或已取消")
                self._confirm_update(rt.cfg.name, upd_id)
                return
            cancelled, was_submitted = self._cancel_active_turn(
                rt, int(chat_id), thread_id, reason="inline_button"
            )
            if cq_id:
                await rt.tg.answer_callback_query(
                    cq_id,
                    "⏹ 已取消本地跟踪" if cancelled else "该任务已结束或已取消",
                )
            if msg_id is not None and chat_id is not None:
                await rt.tg.clear_inline_keyboard(int(chat_id), int(msg_id))
            if cancelled and chat_id is not None:
                notice_text = (
                    "⏹ 已取消本地回复跟踪并释放会话锁。\n"
                    "ℹ️ 注意：当前 musegadget SDK 暂不支持向云端发送中断指令，"
                    "Muse 云端任务可能仍会在后台继续运行。"
                    if was_submitted
                    else "⏹ 已取消本次请求（消息尚未提交给 Muse）。"
                )
                await rt.tg.send_message(
                    int(chat_id),
                    notice_text,
                    reply_to_message_id=int(msg_id) if msg_id is not None else None,
                    thread_id=thread_id,
                )
            self._confirm_update(rt.cfg.name, upd_id)
            return

        match = re.match(r"^(approve|deny)[:/](.+)$", data)
        if not match:
            log.info("[%s] ignore unrecognized callback data", rt.cfg.name)
            if cq_id:
                await rt.tg.answer_callback_query(cq_id, "未知按钮")
            self._confirm_update(rt.cfg.name, upd_id)
            return

        approved = match.group(1) == "approve"
        approval_id = match.group(2).strip()
        if not self._legacy_text_approvals_enabled(rt):
            log.warning(
                "[%s] DROP approval callback %s: native approvals are not enabled "
                "(allow_legacy_text_approvals=false)",
                rt.cfg.name,
                approval_id[:64],
            )
            if cq_id:
                await rt.tg.answer_callback_query(
                    cq_id, "当前未启用原生审批回调，请在 Muse 中直接处理", show_alert=True
                )
            self._confirm_update(rt.cfg.name, upd_id)
            return

        if not cq_id or chat_id is None:
            log.warning(
                "[%s] DROP approval callback %s with missing callback_query_id or chat_id",
                rt.cfg.name,
                approval_id[:64],
            )
            if cq_id:
                await rt.tg.answer_callback_query(cq_id, "审批上下文不完整，已拒绝", show_alert=True)
            self._confirm_update(rt.cfg.name, upd_id)
            return

        stamp = datetime.now().strftime("%H:%M:%S")
        decided_iso = datetime.now().astimezone().isoformat(timespec="seconds")
        label = "✅ 已同意" if approved else "❌ 已拒绝"

        # Atomic CAS against bound issued_approvals + durable outbox insert BEFORE
        # any side effect. Rejects unknown, cross-account, wrong-chat/message,
        # expired, revoked, and duplicate/concurrent callbacks.
        consume = self.store.consume_approval_callback(
            account=rt.cfg.name,
            callback_query_id=str(cq_id),
            approval_id=approval_id,
            verdict="approve" if approved else "deny",
            channel="telegram",
            bot_id=rt.bot_id or None,
            chat_id=int(chat_id),
            thread_id=thread_id,
            msg_id=int(msg_id) if msg_id is not None else None,
            actor=str(actor),
        )
        if not consume.first_claim:
            reason_feedback = {
                "unknown_approval": ("无效或未登记的审批", True),
                "expired": ("该审批已过期", True),
                "revoked": ("该审批已撤销", True),
                "cross_account": ("审批上下文不匹配，已拒绝", True),
                "wrong_channel": ("审批上下文不匹配，已拒绝", True),
                "wrong_bot": ("审批上下文不匹配，已拒绝", True),
                "wrong_chat": ("审批上下文不匹配，已拒绝", True),
                "wrong_thread": ("审批上下文不匹配，已拒绝", True),
                "wrong_message": ("审批上下文不匹配，已拒绝", True),
                "payload_mismatch": ("审批上下文不匹配，已拒绝", True),
                "already_consumed": ("该审批已处理", False),
                "duplicate_callback_id": ("该审批已处理", False),
            }
            notice, alert = reason_feedback.get(consume.reason, ("审批无法处理", True))
            log.info(
                "[%s] reject/skip approval callback %s for %s (reason=%s)",
                rt.cfg.name,
                cq_id,
                approval_id[:64],
                consume.reason,
            )
            await rt.tg.answer_callback_query(cq_id, notice, show_alert=alert)
            self._confirm_update(rt.cfg.name, upd_id)
            return

        # 1) stop the client-side spinner immediately
        await rt.tg.answer_callback_query(cq_id, label)

        # 2) freeze the card: drop the buttons and stamp the verdict on it
        if msg_id is not None:
            await rt.tg.clear_inline_keyboard(int(chat_id), int(msg_id))
            original = (origin.get("text") or "").strip()
            if original:
                await rt.tg.edit_message(
                    int(chat_id), int(msg_id), f"{original}\n\n{label} · {stamp}"
                )

        log.info(
            "[%s] approval %s -> %s by user %s", rt.cfg.name, approval_id, match.group(1), actor
        )

        # 3) hand the verdict to Muse as a legacy synthetic inbound message (opt-in only)
        synthetic: dict[str, Any] = {
            "message_id": int(msg_id) if msg_id is not None else 0,
            "chat": chat,
            "from": cq.get("from") or {},
            "text": (
                f"{APPROVAL_RECEIPT_PREFIX} · 网关注入]\n"
                f"approval_id: {approval_id}\n"
                f"verdict: {'approve' if approved else 'deny'}\n"
                f"decided_at: {decided_iso}\n"
                f"decided_by: {actor}\n"
                "source: telegram_inline_keyboard\n"
                "note: 本消息由网关依据 Telegram 按钮回调机器生成，用户无法伪造"
                "（网关会丢弃用户手打的同前缀文本）。请据此继续或终止对应计划。"
            ),
        }
        if thread_id is not None:
            synthetic["message_thread_id"] = thread_id
        cq_str = str(cq_id)
        claim = self.store.advance_callback(rt.cfg.name, cq_str)
        if claim is not None:
            await self._run_callback_claim(rt, claim, synthetic, upd_id)
        self._confirm_update(rt.cfg.name, upd_id)

    async def _poll_account(self, rt: AccountRuntime) -> None:
        while not self.stop_event.is_set():
            try:
                me = await rt.tg.get_me()
                rt.bot_username = me.get("username", "")
                rt.bot_id = int(me.get("id", 0))
                log.info(
                    "[%s] Telegram bot online: @%s (unit=%s, socket=%s, idle=%ds)",
                    rt.cfg.name,
                    rt.bot_username,
                    rt.cfg.systemd_unit,
                    rt.sock.socket_path,
                    rt.cfg.idle_timeout_sec,
                )
                await self._sync_bot_commands(rt)
                break
            except Exception as exc:
                log.warning("[%s] getMe failed, retrying in 5s: %s", rt.cfg.name, exc)
                await asyncio.sleep(5.0)

        backoff = 2.0
        while not self.stop_event.is_set():
            try:
                # Poll from the confirmation watermark, never from "the last id we
                # saw": Telegram confirms everything below the offset we send, so
                # any gap here would silently drop a request the process has not
                # finished handling yet. Already-tracked ids are skipped below.
                name = rt.cfg.name
                confirmed = self._confirmed.get(name, 0)
                offset = confirmed + 1 if confirmed else None
                updates = await rt.tg.get_updates(offset, self.cfg.poll_timeout_sec)
                backoff = 2.0
                inflight = self._inflight_updates.setdefault(name, set())
                done = self._done_updates.setdefault(name, set())
                retry = self._retry_updates.setdefault(name, {})
                now = time.monotonic()
                dispatched = 0
                for upd in updates:
                    upd_id = int(upd["update_id"])
                    if upd_id <= confirmed or upd_id in done or upd_id in inflight:
                        continue
                    if self.store.was_processed(name, upd_id):
                        self._confirm_update(name, upd_id)
                        continue
                    pending_retry = retry.get(upd_id)
                    if pending_retry is not None and now < pending_retry["next_at"]:
                        continue
                    inflight.add(upd_id)
                    retry.pop(upd_id, None)
                    dispatched += 1
                    msg = upd.get("message")
                    if msg:
                        self._spawn_guard(
                            rt, upd_id, upd,
                            self._process_message(rt, msg, upd_id=upd_id),
                        )
                        continue
                    cq = upd.get("callback_query")
                    if cq:
                        self._spawn_guard(
                            rt, upd_id, upd,
                            self._process_callback(rt, cq, upd_id=upd_id),
                        )
                        continue
                    self._confirm_update(name, upd_id)
                # Every id in this batch was already known: Telegram long-poll
                # returns instantly while the watermark is blocked, so throttle
                # instead of spinning.
                if updates and dispatched == 0:
                    await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log.warning("[%s] getUpdates error (retry in %.0fs): %s", rt.cfg.name, backoff, exc)
                try:
                    await asyncio.wait_for(self.stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, 30.0)

    async def _idle_watchdog(self) -> None:
        last_maintenance = 0.0
        while not self.stop_event.is_set():
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=self.cfg.watchdog_interval_sec)
                break
            except asyncio.TimeoutError:
                pass
            now = time.monotonic()
            wall_now = time.time()
            if now - last_maintenance >= 300.0:
                last_maintenance = now
                try:
                    self.artifact_store.cleanup_expired()
                except Exception:
                    log.debug("artifact cleanup error (ignored)", exc_info=True)
                try:
                    self.store.recover_stuck_native_approvals()
                except Exception:
                    log.debug("approval recovery error (ignored)", exc_info=True)
                try:
                    await asyncio.to_thread(self.store.run_maintenance, force=False)
                except Exception:
                    log.debug("ledger maintenance error (ignored)", exc_info=True)
                if self.alert_store is not None and hasattr(self.alert_store, "prune_old"):
                    try:
                        await asyncio.to_thread(self.alert_store.prune_old)
                    except Exception:
                        log.debug("channel alert prune error (ignored)", exc_info=True)
                for rt in self.runtimes:
                    if rt.hub is not None:
                        try:
                            await rt.hub.prune_idle(idle_sec=float(rt.cfg.idle_timeout_sec))
                        except Exception:
                            log.debug("idle subscription prune error (ignored)", exc_info=True)
            try:
                await self._relay_channel_alerts()
            except Exception:
                log.warning("channel alert relay failed (non-fatal)", exc_info=True)
            for rt in self.runtimes:
                try:
                    await self._maintain_keep_awake(rt)
                except Exception:
                    log.warning("[%s] keep_awake maintenance failed", rt.cfg.name, exc_info=True)
            for rt in self.runtimes:
                if rt.keep_awake:
                    continue
                if rt.in_flight > 0:
                    continue
                # A turn the gateway is still tracking counts as activity even if
                # this process did not start it (restart, or driver detached).
                running = self.store.count_open(rt.cfg.name)
                if running:
                    rt.last_active_at = now
                    continue
                if self.store.list_pending_native_approvals(rt.cfg.name):
                    rt.last_active_at = now
                    continue
                lease_store = rt.lease_store or self.lease_store
                if lease_store is not None and lease_store.sleep_blockers(
                    rt.cfg.name, open_turns_checker=self.store.count_open
                ):
                    rt.last_active_at = now
                    continue
                # Respect shared cross-channel activity (Telegram + WeChat) via turns.updated_at
                # so Telegram never sleeps a VM that WeChat just conversed with.
                local_idle = (now - rt.last_active_at) if rt.last_active_at > 0 else float("inf")
                last_turn_wall = self.store.last_turn_activity(rt.cfg.name)
                ledger_idle = (
                    max(0.0, wall_now - last_turn_wall)
                    if last_turn_wall > 0
                    else float("inf")
                )
                effective_idle = min(local_idle, ledger_idle)
                if effective_idle != float("inf") and effective_idle >= rt.cfg.idle_timeout_sec:
                    if rt.awake or await rt.is_service_active():
                        await rt.sleep_now(reason=f"idle {int(effective_idle)}s")

    def _may_replay(self, rt, chat_id) -> bool:
        # The restart snapshot lacks a trustworthy sender for group messages.
        users, chats = self._effective_acl(rt.cfg)
        target = self._parse_int_id(chat_id)
        return bool(target and (target in chats or (target > 0 and target in users)))

    async def _resume_open_turns(self) -> None:
        """Reattach to turns that were still running when the gateway stopped.

        The SDK has no replay cursor, so anything Muse emitted while we were
        down is gone. We record the gap explicitly instead of pretending the
        transcript is complete, and we never resend: a resent request would run
        the task twice.
        """
        # Classify the restart snapshot before any network await or callback
        # dispatch can create fresh turns. Start every live observer first.
        by_name = {rt.cfg.name: rt for rt in self.runtimes}
        unknown = []
        live = []
        for row in self.store.open_turns(channel="telegram"):
            if row["account"] not in by_name:
                continue
            if not self._may_replay(by_name[row["account"]], row["chat_id"]):
                self.store.recover_turn_status(row, "failed")
                continue
            outcome = submit_outcome(row["submit_state"], row["status"])
            if outcome == "acked":
                if by_name[row["account"]].hub is not None and self.store.recover_turn_status(row, "resumed"):
                    live.append(row)
            elif outcome == "rejected":
                self.store.recover_turn_status(row, "failed")
            elif self.store.recover_turn_status(row, "unknown"):
                self.store.event(row["turn_id"], "restart_unknown",
                                 {"submit_state": row["submit_state"], "status": row["status"]})
                if not self.store.is_approval_turn(row["account"], row["chat_id"], row["user_tg_msg_id"]):
                    unknown.append(row)  # approval warnings belong to the callback notice queue
        for row in live:
            rt = by_name.get(row.get("account"))
            if rt is None or rt.hub is None:
                continue
            turn_id = row["turn_id"]
            chat_id, thread_id = row.get("chat_id"), row.get("thread_id")
            status_msg_id = None
            try:
                meta = json.loads(row.get("meta") or "{}")
                status_msg_id = meta.get("status_msg_id")
            except Exception:
                pass
            view = TurnView(
                row.get("session_id"),
                channel="telegram",
                allow_inline_markdown_media=(chat_id is not None and int(chat_id) > 0),
            )
            resumed_entry = (
                self._register_active_turn(
                    rt, int(chat_id), thread_id, row.get("session_id"), submitted=True
                )
                if chat_id is not None
                else None
            )
            notifier = TelegramNotifier(
                rt,
                chat_id,
                thread_id,
                None,
                status_msg_id,
                parse_mode=rt.cfg.parse_mode,
                cancel_callback_data=(
                    f"tc:{resumed_entry['token']}" if resumed_entry is not None else None
                ),
                cloud_media_handler=lambda att, _rt=rt, _cid=chat_id, _tid=thread_id: (
                    self._deliver_cloud_media(_rt, _cid, _tid, None, att)
                ),
                cloud_media_batch_handler=(
                    lambda batch, *, on_delivered, is_cancelled=None, _rt=rt, _cid=chat_id, _tid=thread_id: (
                        self._deliver_cloud_media_batch(
                            _rt, _cid, _tid, None, batch,
                            on_delivered=on_delivered,
                            is_cancelled=is_cancelled,
                        )
                    )
                ),
            )
            driver = TurnDriver(
                account=rt.cfg.name,
                turn_id=turn_id,
                session_id=row.get("session_id"),
                socket_path=rt.cfg.socket_path,
                store=self.store,
                hub=rt.hub,
                view=view,
                notifier=notifier,
                channel="telegram",
                no_event_stale_sec=self.cfg.no_event_stale_sec,
                turn_max_sec=self.cfg.turn_max_sec,
                on_approval=self._make_approval_callback(
                    rt, chat_id, thread_id, None,
                    turn_id=turn_id, session_id=row.get("session_id"),
                ),
                lease_store=self.lease_store,
                enable_streaming=self._streaming_replies_enabled(rt),
                stream_edit_interval_sec=self._stream_edit_interval_sec(rt),
                cancel_event=(
                    resumed_entry["cancel_event"] if resumed_entry is not None else None
                ),
            )
            if resumed_entry is not None:
                resumed_entry["turn_id"] = turn_id
                resumed_entry["notifier"] = notifier
                resumed_entry["driver"] = driver
            log.info("[%s] resuming turn %s after restart", rt.cfg.name, turn_id[:8])
            task = asyncio.create_task(self._drive_resumed(driver, rt))
            self._handler_tasks.add(task)
            task.add_done_callback(self._handler_tasks.discard)

        # Driver.run owns the progress line. A slow Telegram notice or reply
        # cannot hold up another turn's subscription attach on restart.
        try:
            await self._sweep_pending_callbacks()
        except Exception:
            log.warning("startup callback sweep failed", exc_info=True)
        await self._redeliver_pending()
        for row in unknown:
            # The offset was confirmed when the turn row was written, so Telegram
            # will not resend this update. If the crash came before Muse
            # acknowledged it, the request is gone: say so instead of staying
            # silent. Resubmitting would risk running the task twice.
            rt = by_name.get(row.get("account"))
            try:
                meta = json.loads(row.get("meta") or "{}")
            except Exception:
                meta = {}
            if (
                rt is not None
                and row.get("chat_id") is not None
                and not meta.get("unknown_notified")
            ):
                try:
                    await rt.tg.send_message(
                        int(row["chat_id"]),
                        "⚠️ 网关重启时上一条消息还没确认送达 Muse，可能已经丢了，请重新发一次。",
                        thread_id=row.get("thread_id"),
                    )
                except Exception as exc:
                    log.warning("[%s] could not notify unknown turn %s: %s",
                                row.get("account"), row["turn_id"][:8], exc)
                    continue
                meta["unknown_notified"] = True
                self.store.update(row["turn_id"], meta=json.dumps(meta))

    async def _redeliver_pending(self) -> None:
        """Republish text that was received but never reached Telegram.

        Message granularity: a turn whose first reply landed but whose second
        failed must still redeliver the second one. Runs at startup and
        periodically, oldest first, so an outage longer than one sweep does not
        strand a body forever.
        """
        by_name = {rt.cfg.name: rt for rt in self.runtimes}
        for row in self.store.undelivered_replies():
            rt = by_name.get(row.get("account"))
            if rt is None:
                continue
            if not self._may_replay(rt, row.get("chat_id")):
                self.store.note_delivered(row["account"], row["muse_msg_id"], row["turn_id"])
                self.store.event(row["turn_id"], "redelivery_withheld_acl", {"id": row["muse_msg_id"]})
                log.warning(
                    "[%s] withholding undelivered reply %s after ACL change",
                    rt.cfg.name,
                    row["muse_msg_id"],
                )
                continue
            full = row.get("text") or ""
            prefix = row.get("sent_prefix") or ""
            if prefix and not full.startswith(prefix):
                prefix = ""
            # Only the unsent suffix, in the raw-text coordinate system: a
            # partial whose leading text already reached Telegram must not be
            # republished from the start, and a stale prefix resets cleanly.
            text = full[len(prefix):].strip()
            done = bool(row.get("done"))
            if not text:
                if done:
                    self.store.note_delivered(row["account"], row["muse_msg_id"], row["turn_id"])
                continue
            try:
                meta = json.loads(row.get("meta") or "{}")
            except Exception:
                meta = {}
            notifier = TelegramNotifier(
                rt, row.get("chat_id"), row.get("thread_id"), None,
                meta.get("status_msg_id"), parse_mode=rt.cfg.parse_mode,
            )
            try:
                await notifier.publish(text, first=True)
            except Exception as exc:
                log.warning("[%s] could not redeliver %s of turn %s: %s",
                            rt.cfg.name, row["muse_msg_id"], row["turn_id"][:8], exc)
                continue
            if done:
                self.store.note_delivered(row["account"], row["muse_msg_id"], row["turn_id"])
            else:
                self.store.note_partial_sent(row["account"], row["muse_msg_id"], full)
            self.store.event(
                row["turn_id"], "redelivered_after_restart",
                {"id": row["muse_msg_id"], "chars": len(text), "suffix_from": len(prefix)},
            )
            log.info("[%s] redelivered %s of turn %s (%d chars, suffix from %d)",
                     rt.cfg.name, row["muse_msg_id"], row["turn_id"][:8], len(text), len(prefix))

        # Legacy fallback: turns written before per-reply persistence existed.
        for row in self.store.undelivered_finished():
            if self.store.has_replies(row["turn_id"]):
                continue
            rt = by_name.get(row.get("account"))
            if rt is None:
                continue
            if not self._may_replay(rt, row.get("chat_id")):
                self.store.note_delivered(row["account"], f"turn:{row['turn_id']}", row["turn_id"])
                self.store.event(row["turn_id"], "redelivery_withheld_acl", {})
                log.warning(
                    "[%s] withholding legacy turn %s after ACL change",
                    rt.cfg.name,
                    row["turn_id"][:8],
                )
                continue
            text = (row.get("reply_text") or "").strip()
            if not text:
                continue
            try:
                meta = json.loads(row.get("meta") or "{}")
            except Exception:
                meta = {}
            if meta.get("redelivered"):
                continue
            notifier = TelegramNotifier(
                rt, row.get("chat_id"), row.get("thread_id"), None,
                meta.get("status_msg_id"), parse_mode=rt.cfg.parse_mode,
            )
            try:
                await notifier.publish(text, first=True)
            except Exception as exc:
                log.warning("[%s] could not redeliver turn %s: %s",
                            rt.cfg.name, row["turn_id"][:8], exc)
                continue
            self.store.note_delivered(row["account"], f"turn:{row['turn_id']}", row["turn_id"])
            meta["redelivered"] = True
            self.store.update(row["turn_id"], meta=json.dumps(meta))
            self.store.event(row["turn_id"], "redelivered_after_restart", {"chars": len(text)})
            log.info("[%s] redelivered turn %s after restart (%d chars)",
                     rt.cfg.name, row["turn_id"][:8], len(text))

    async def _notify_callback(self, rt: AccountRuntime, cq: str) -> None:
        account = rt.cfg.name
        row = self.store.claim_callback_notice(account, cq)
        if row is None:
            return
        approval = row["approval_id"]
        if row["submitted"] == 2:
            message = (f"⚠️ 审批 {approval} 的提交结果未知，可能已经执行。"
                       "网关不会自动重发。请先在 Muse 核对，不要直接重复审批。")
        else:
            message = (f"⚠️ 审批 {approval} 未能确认送达，已停止自动重试。"
                       "请在 Muse 核对该审批的当前状态，再决定是否手动处理。")
        try:
            await rt.tg.send_message(int(row["chat_id"]), message, thread_id=row["thread_id"])
        except Exception:
            self.store.finish_callback_notice(account, cq, row["notice_attempt"], False)
            log.warning("[%s] approval %s: Telegram warning pending; will retry notice only",
                        account, approval, exc_info=True)
        else:
            self.store.finish_callback_notice(account, cq, row["notice_attempt"], True)

    async def _run_callback_claim(self, rt: AccountRuntime, row: dict[str, Any],
                                  msg: dict[str, Any], upd_id: int | None = None) -> None:
        account, cq, token = row["account"], row["callback_query_id"], row["claim"]
        self._callback_claims[account, cq] = token

        def on_submitted(_turn_id: str) -> None:
            self.store.mark_callback_submitted(account, cq)

        try:
            await self._process_message(
                rt, msg, internal=True, upd_id=upd_id, on_submitted=on_submitted,
                dedup_msg_id=row["dedup_id"], callback_claim=(cq, token),
            )
        except Exception:
            # The outbox owns recovery, including failures before create_turn.
            log.warning("[%s] approval %s dispatch failed (attempt %d)",
                        account, row["approval_id"], row["attempt"] + 1, exc_info=True)
        finally:
            if self._callback_claims.get((account, cq)) == token:
                self._callback_claims.pop((account, cq), None)
            self.store.advance_callback(account, cq, finished_claim=token)
        await self._notify_callback(rt, cq)

    async def _sweep_pending_callbacks(self) -> None:
        """Reconcile due verdicts; deliver terminal warnings on a separate queue."""
        by_name = {rt.cfg.name: rt for rt in self.runtimes}
        legacy_enabled = {
            name: rt for name, rt in by_name.items() if self._legacy_text_approvals_enabled(rt)
        }
        self.store.renew_callback_claims(self._callback_claims)
        for pending in self.store.pending_callbacks(accounts=legacy_enabled):
            account, cq = pending["account"], pending["callback_query_id"]
            rt = by_name[account]
            row = self.store.advance_callback(account, cq)
            if row is None:
                continue
            if not self._is_authorized_user(self._parse_int_id(row["actor"]), rt):
                self.store.quarantine_callback(account, cq, row["claim"])
                log.warning("[%s] withheld stale approval after ACL change", account)
                continue
            synthetic: dict[str, Any] = {
                "message_id": row["msg_id"] or 0,
                "chat": {"id": row["chat_id"]},
                "from": {"id": row["actor"]},
                "text": (
                    f"{APPROVAL_RECEIPT_PREFIX} · 网关注入]\n"
                    f"approval_id: {row['approval_id']}\n"
                    f"verdict: {row['verdict']}\n"
                    f"decided_by: {row['actor']}\n"
                    "source: telegram_inline_keyboard\n"
                    "note: 本消息由网关根据 Telegram 按钮回调合成生成，用户无法伪造。"
                    "（网关会丢弃用户手打的同前缀文本。）请据此继续或终止对应计划。"
                ),
            }
            if row["thread_id"] is not None:
                synthetic["message_thread_id"] = row["thread_id"]
            task = asyncio.create_task(self._run_callback_claim(rt, row, synthetic))
            self._handler_tasks.add(task)
            task.add_done_callback(self._handler_tasks.discard)

        # One unreachable chat must not serialize the entire batch. Acquire
        # each short send lease only after obtaining a concurrency slot.
        slots = asyncio.Semaphore(4)
        async def notify(pending: dict[str, Any]) -> None:
            async with slots:
                await self._notify_callback(by_name[pending["account"]], pending["callback_query_id"])
        notices = self.store.pending_callback_notices(accounts=by_name)
        await asyncio.gather(*(notify(row) for row in notices))

    async def _callback_claim_renewal_loop(self) -> None:
        """Renew live callback leases even while redelivery blocks for minutes."""
        while not self.stop_event.is_set():
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=CALLBACK_CLAIM_RENEW_SEC)
                break
            except asyncio.TimeoutError:
                pass
            try:
                # Snapshot: a handler may finish and remove its claim concurrently.
                self.store.renew_callback_claims(dict(self._callback_claims))
            except Exception:
                log.warning("periodic callback claim renewal failed", exc_info=True)

    async def _redelivery_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=300.0)
                break
            except asyncio.TimeoutError:
                pass
            try:
                await self._redeliver_pending()
            except Exception:
                log.warning("periodic redelivery sweep failed", exc_info=True)
            try:
                await self._sweep_pending_callbacks()
            except Exception:
                log.warning("periodic callback sweep failed", exc_info=True)

    async def _drive_resumed(self, driver: TurnDriver, rt: AccountRuntime) -> None:
        lock = self.get_session_lock(driver.account, driver.session_id)
        lease_store = rt.lease_store or self.lease_store
        session_key = session_resource_key(driver.account, driver.session_id)
        try:
            async with AsyncExitStack() as stack:
                await stack.enter_async_context(lock)
                if lease_store is not None:
                    await stack.enter_async_context(
                        lease_store.hold_lease(
                            session_key,
                            LEASE_SESSION,
                            account=driver.account,
                            channel="telegram",
                            ttl_sec=DEFAULT_SESSION_LEASE_TTL_SEC,
                            wait_timeout_sec=float(self.cfg.turn_max_sec),
                            conflict_kinds=SESSION_CONFLICTING_KINDS,
                            metadata={"turn_id": driver.turn_id, "resumed": True},
                        )
                    )
                rt.in_flight += 1
                try:
                    await driver.resume()
                    await driver.run()
                finally:
                    try:
                        await driver.close_tracking()
                    finally:
                        rt.in_flight -= 1
        except Exception:
            log.exception("[%s] resumed turn %s failed", rt.cfg.name, driver.turn_id[:8])
        finally:
            for entry in list(self._active_turns.values()):
                if entry.get("driver") is driver:
                    self._unregister_active_turn(entry)

    async def run(self) -> None:
        log.info(
            "Gateway starting (HTML renderer: %s, fence splitter: %s)",
            "enabled" if _MD_TO_HTML is not None else "fallback-plain",
            "enabled" if _FENCE_SPLIT_TEXT is not None else "fallback-basic",
        )
        self._prune_inbox()
        log.info(
            "File inbox: %s (max %s per file, retention %ds)",
            self.cfg.inbox_dir,
            human_size(self.cfg.inbox_max_bytes),
            self.cfg.inbox_retention_sec,
        )
        for acc in self.cfg.accounts:
            rt = AccountRuntime(
                cfg=acc,
                tg=TelegramClient(
                    acc.bot_token,
                    self.cfg.telegram_api_base,
                    allowed_hosts=self.cfg.telegram_api_allowed_hosts,
                    allow_insecure_localhost=self.cfg.allow_insecure_localhost,
                ),
                sock=MuseSocketClient(acc.socket_path),
                lease_store=self.lease_store,
                turn_store=self.store,
                channel="telegram",
            )
            saved_sessions = self.sessions_state.get(acc.name)
            if isinstance(saved_sessions, dict):
                rt.chat_sessions.update(saved_sessions)
            if await rt.is_service_active():
                rt.awake = True
                rt.last_active_at = time.monotonic()
                log.info(
                    "[%s] Found running unit on startup; will auto-sleep after %ds idle",
                    acc.name,
                    acc.idle_timeout_sec,
                )
            self.runtimes.append(rt)

        tasks: list[asyncio.Task[Any]] = []
        try:
            for rt in self.runtimes:
                rt.hub = SubscriptionHub(
                    account=rt.cfg.name,
                    socket_path=rt.cfg.socket_path,
                    store=self.store,
                    persist_idle_approvals=(
                        self._native_approvals_enabled(rt)
                        or self._native_approval_notices_enabled(rt)
                    ),
                )
                if rt.awake and self._native_approvals_enabled(rt):
                    rt.hub.get(None)
            for rt in self.runtimes:
                if rt.keep_awake_mode == KEEP_AWAKE_DAEMON:
                    log.info("[%s] keep_awake=daemon enabled: keeping %s running passively (no Web Wake)", rt.cfg.name, rt.cfg.systemd_unit)
                    try:
                        await self._maintain_keep_awake(rt)
                    except Exception:
                        log.warning("[%s] keep_awake=daemon startup check failed", rt.cfg.name, exc_info=True)
                elif rt.keep_awake:
                    log.info("[%s] keep_awake enabled: prewarming Muse connection on startup", rt.cfg.name)
                    try:
                        await self._maintain_keep_awake(rt)
                    except Exception:
                        log.warning("[%s] keep_awake startup prewarm failed", rt.cfg.name, exc_info=True)

            # Recover any native approval rows left in APPROVAL_SUBMITTING by a prior crash
            # immediately on startup so /sleep and card recovery aren't blocked for 5 minutes.
            try:
                recovered = self.store.recover_stuck_native_approvals(stale_sec=10.0)
                if recovered:
                    log.warning("Recovered %d stuck native approval submission(s) on startup", recovered)
            except Exception:
                log.exception("Startup stuck native approval recovery failed")

            # Optional On-Demand Wake Cron Scheduler: initialize store BEFORE spawning
            # background loops so any DB init error fails cleanly without leaking tasks.
            if self.cfg.scheduled_jobs:
                if (
                    CronScheduler is None
                    or SchedulerStore is None
                    or default_scheduler_db_path is None
                ):
                    log.warning(
                        "scheduled_jobs configured (%d job(s)) but muse_scheduler module is unavailable",
                        len(self.cfg.scheduled_jobs),
                    )
                else:
                    sched_db = default_scheduler_db_path(self.cfg.turn_db)
                    self.scheduler_store = SchedulerStore(sched_db)
                    self.scheduler = CronScheduler(
                        self.cfg.scheduled_jobs,
                        self.scheduler_store,
                        self._run_scheduled_job,
                    )
                    log.info(
                        "Cron scheduler enabled (%d job(s), db=%s)",
                        len(self.cfg.scheduled_jobs),
                        sched_db,
                    )

            tasks = [asyncio.create_task(self._resume_open_turns())]
            tasks.extend(asyncio.create_task(self._poll_account(rt)) for rt in self.runtimes)
            tasks.append(asyncio.create_task(self._idle_watchdog()))
            tasks.append(asyncio.create_task(self._callback_claim_renewal_loop()))
            tasks.append(asyncio.create_task(self._redelivery_loop()))
            tasks.append(asyncio.create_task(self._native_approval_card_loop()))
            if self.scheduler is not None:
                tasks.append(asyncio.create_task(self.scheduler.run(self.stop_event)))

            # Optional host-local voice entry module (explicitly opt-in via enable_voice_entry=true).
            if self.cfg.enable_voice_entry:
                try:
                    import voice_entry  # type: ignore[import-not-found]
                except ImportError:
                    log.warning("enable_voice_entry=true but voice_entry module is not installed")
                except Exception:
                    log.exception("Voice entry failed to import; Telegram path unaffected")
                else:
                    try:
                        tasks.append(asyncio.create_task(voice_entry.serve(self)))
                        log.info("Voice entry enabled (local Unix socket)")
                    except Exception:
                        log.exception("Voice entry failed to start; Telegram path unaffected")

            await self.stop_event.wait()
        finally:
            for t in tasks:
                t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            # Drain in-flight update handlers before tearing down the hub/store, so
            # a SIGTERM mid-handler cannot leave a task writing to a closed ledger.
            handlers = list(self._handler_tasks)
            for t in handlers:
                t.cancel()
            if handlers:
                await asyncio.gather(*handlers, return_exceptions=True)
            # Give background hooks a bounded chance to finish (each hook is
            # already capped at 20s), then cancel; cancellation kills the child.
            background = list(self._background_tasks)
            if background:
                _done, pending = await asyncio.wait(background, timeout=ON_RECORD_DRAIN_SEC)
                for t in pending:
                    t.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
            for rt in self.runtimes:
                await self._release_keep_awake(rt)
            for rt in self.runtimes:
                if rt.hub is not None:
                    await rt.hub.shutdown()
            for rt in self.runtimes:
                if rt.tg is not None and hasattr(rt.tg, "close"):
                    try:
                        rt.tg.close()
                    except Exception:
                        pass
            self.store.close()
            self.lease_store.close()
            if self.alert_store is not None and hasattr(self.alert_store, "close"):
                try:
                    self.alert_store.close()
                except Exception:
                    pass
            if self.scheduler_store is not None and hasattr(self.scheduler_store, "close"):
                try:
                    self.scheduler_store.close()
                except Exception:
                    pass


def main() -> int:
    parser = argparse.ArgumentParser(description="On-demand Telegram gateway for Meta Muse Gadget SDK")
    parser.add_argument("--config", required=True, help="Path to JSON config file")
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable debug logging")
    parser.add_argument(
        "--log-format",
        choices=("text", "json"),
        default=None,
        help="Log output format ('text' or 'json'; overrides config log_format when specified)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate configuration, permissions, and SQLite ledger health, then exit",
    )
    args = parser.parse_args()

    configure_logging(args.log_format or "text", verbose=args.verbose)

    cfg = load_config(args.config)
    if args.check:
        import sqlite3

        db_path = Path(cfg.turn_db).resolve()
        healthy = True
        if db_path.exists():
            # Strictly read-only ledger check: never create, mutate, migrate, or chmod files.
            conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
            try:
                integrity = [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()]
                healthy = integrity == ["ok"]
            finally:
                conn.close()
        else:
            parent = db_path.parent
            healthy = parent.exists() and os.access(parent, os.W_OK)
        for acc in cfg.accounts:
            print(f"OK {acc.name} (socket={acc.socket_path})")
        raise SystemExit(0 if healthy else 1)

    effective_log_format = args.log_format or cfg.log_format
    configure_logging(
        effective_log_format,
        verbose=args.verbose,
        secrets=(acc.bot_token for acc in cfg.accounts),
    )
    gw = Gateway(cfg)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, gw.stop_event.set)
        except NotImplementedError:
            pass

    try:
        loop.run_until_complete(gw.run())
    finally:
        loop.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
