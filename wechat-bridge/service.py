"""Headless WeChat iLink channel service over the shared Muse ledger."""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import logging
import os
import signal
import socket
import sqlite3
import stat
import sys
import tempfile
import time
from collections import deque
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping
from urllib.parse import urlsplit, urlunsplit

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gadget-gateway"))
    import _direct  # noqa: F401
    __package__ = "wechat_bridge"

import httpx

from .recovery import WeChatRecovery

from channel_alerts import ChannelAlertStore, default_alert_db_path, sanitize_alert_detail
from channel_models import InboundEventStatus
from muse_artifacts import ArtifactStore
from muse_delivery import (
    MediaAttachment,
    STATE_APPROVAL_CONFIRMED,
    STATE_APPROVAL_DENIED,
    STATE_APPROVAL_EXPIRED,
    SubscriptionHub,
    TaskStore,
    TurnView,
    format_media_fallback_notice,
)
from muse_native_approvals import format_approval_notice
from muse_turn_driver import TurnDriver
from muse_web_bridge import (
    DEFAULT_WORKSPACE_FILE_MAX_BYTES,
    capture_browser_screenshot,
    fetch_workspace_file,
    fetch_workspace_files,
    list_native_approvals,
    submit_native_approval,
)
from runtime_lease import (
    DEFAULT_SESSION_LEASE_TTL_SEC,
    DEFAULT_TURN_SUBMIT_LEASE_TTL_SEC,
    LEASE_APPROVAL_PENDING,
    LEASE_BROWSER_SESSION,
    LEASE_SESSION,
    LEASE_TURN_SUBMIT,
    LeaseTimeoutError,
    RuntimeLeaseStore,
    SESSION_CONFLICTING_KINDS,
    TURN_SUBMIT_CONFLICTING_KINDS,
    default_lease_db_path,
    session_resource_key,
)
from tg_muse_ondemand_gateway import AccountConfig, AccountRuntime, MuseSocketClient

from .burst import BurstMerger
from .context_store import ContextTokenStore
from .ilink_client import DEFAULT_LONG_POLL_TIMEOUT_MS, ILinkClient, ILinkClientConfig
from .media import DEFAULT_CDN_BASE_URL, MediaError, WeChatMediaManager, sniff_image_mime
from .models import Credentials, ILinkError, ILinkMessage
from .notifier import OutboundDeliveryManager, WeChatNotifier
from .quote_cache import QuoteCache
from .security import (
    CredentialStore,
    RedactingFilter,
    Resolver,
    SecurityError,
    _fsync_directory,
    ensure_private_directory,
    read_private_json,
    resolve_public_addresses,
)
from .service_config import (
    DEFAULT_MAX_CLOUD_MEDIA_PER_TURN,
    WeChatAccountConfig,
    WeChatGatewayConfig,
    load_wechat_config,
    validate_alert_webhook_url,
)
from .sessions import SessionLimitError, WeChatSessionStore
from .sync_store import SyncStore

log = logging.getLogger(__name__)
MAX_INBOUND_TEXT_CHARS = 60_000
MAX_VISION_IMAGE_BYTES = 10 * 1024 * 1024
MAX_BATCH_TASKS = 64
PENDING_SWEEP_SECONDS = 0.5
INBOX_CLEANUP_SECONDS = 300.0
POLL_ERROR_BACKOFF_SECONDS = 5.0
TYPING_TICKET_TTL_SECONDS = 540.0
TYPING_REFRESH_SECONDS = 25.0
MAX_ALERT_WEBHOOK_TASKS = 32
_ALERT_EVENT_MAP: dict[str, str] = {
    "expired": "session_expired",
    "expired_repeat": "session_expired",
    "session_expired": "session_expired",
    "poll_failing": "poll_failed",
    "poll_failing_repeat": "poll_failed",
    "poll_failed": "poll_failed",
    "recovered": "recovered",
}


class SessionAlertTracker:
    """Closed-loop alert state machine for -14 token stale/expiry & poll outages."""

    def __init__(
        self,
        state_dir: str | Path,
        account: str,
        *,
        stale_grace_sec: int = 3600,
        expiry_repeat_sec: int = 3600,
        poll_fail_alert_sec: int = 600,
    ) -> None:
        self.base_dir = Path(state_dir) / "alerts"
        self.account = account
        self.stale_grace_sec = max(0, int(stale_grace_sec))
        self.expiry_repeat_sec = max(60, int(expiry_repeat_sec))
        self.poll_fail_alert_sec = max(30, int(poll_fail_alert_sec))
        self._state: dict[str, Any] = self._load()

    def _path(self) -> Path:
        return self.base_dir / f"{self.account}.json"

    def _load(self) -> dict[str, Any]:
        path = self._path()
        if not path.exists() or path.is_symlink():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return dict(data) if isinstance(data, dict) else {}
        except (OSError, ValueError, json.JSONDecodeError):
            return {}

    def _save(self) -> None:
        try:
            directory = ensure_private_directory(self.base_dir)
            target = self._path()
            if target.is_symlink():
                return
            fd, tmp = tempfile.mkstemp(prefix=".alert-", dir=directory)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    fd = -1
                    json.dump(self._state, handle, sort_keys=True)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, target)
                _fsync_directory(directory)
            finally:
                if fd >= 0:
                    os.close(fd)
                with suppress(FileNotFoundError):
                    os.unlink(tmp)
        except OSError:
            pass

    def note_poll_ok(self, *, now: float | None = None) -> str | None:
        had_alert = bool(
            self._state.get("expired_alerted") or self._state.get("poll_fail_alerted")
        )
        if not self._state:
            return None
        self._state.clear()
        self._save()
        return "recovered" if had_alert else None

    def note_session_expired(self, *, now: float | None = None) -> str:
        ts = float(now if now is not None else time.time())
        first_seen = self._state.get("stale_first_seen")
        if not isinstance(first_seen, (int, float)):
            first_seen = ts
            self._state["stale_first_seen"] = ts
            self._save()
        elapsed = ts - float(first_seen)
        if elapsed < self.stale_grace_sec:
            return "stale"
        last_alert = self._state.get("expired_last_alert")
        if not self._state.get("expired_alerted"):
            self._state["expired_alerted"] = True
            self._state["expired_last_alert"] = ts
            self._save()
            return "expired"
        if isinstance(last_alert, (int, float)) and (ts - float(last_alert)) >= self.expiry_repeat_sec:
            self._state["expired_last_alert"] = ts
            self._save()
            return "expired_repeat"
        return "expired_suppressed"

    def note_poll_error(self, *, now: float | None = None) -> str | None:
        ts = float(now if now is not None else time.time())
        first_err = self._state.get("poll_err_first_seen")
        if not isinstance(first_err, (int, float)):
            self._state["poll_err_first_seen"] = ts
            self._save()
            return None
        if (ts - float(first_err)) < self.poll_fail_alert_sec:
            return None
        last_alert = self._state.get("poll_fail_last_alert")
        if not self._state.get("poll_fail_alerted"):
            self._state["poll_fail_alerted"] = True
            self._state["poll_fail_last_alert"] = ts
            self._save()
            return "poll_failing"
        if isinstance(last_alert, (int, float)) and (ts - float(last_alert)) >= self.expiry_repeat_sec:
            self._state["poll_fail_last_alert"] = ts
            self._save()
            return "poll_failing_repeat"
        return None


def _short_approval_code(approval_id: str) -> str:
    aid = str(approval_id or "").strip()
    if not aid:
        return ""
    if "-" in aid:
        tail = aid.rsplit("-", 1)[-1]
        if len(tail) >= 8:
            return tail[:8]
    return aid[:8]


def _match_approval_rows(
    rows: list[dict[str, Any]], query: str
) -> list[dict[str, Any]]:
    q = str(query or "").strip().lower()
    if not q:
        return list(rows)
    matches: list[dict[str, Any]] = []
    for row in rows:
        aid = str(row.get("native_approval_id") or "").strip().lower()
        short = _short_approval_code(aid).lower()
        if aid == q or aid.startswith(q) or short == q or short.startswith(q) or aid.endswith(q):
            matches.append(row)
    return matches


def _extract_image_payload(paths: list[str]) -> dict[str, str] | None:
    """Load the first valid downloaded image (<=10 MiB) as a multimodal Muse image payload."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    for raw_path in paths:
        if not raw_path:
            continue
        fd = -1
        try:
            fd = os.open(raw_path, flags)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > MAX_VISION_IMAGE_BYTES:
                continue
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                data = handle.read(MAX_VISION_IMAGE_BYTES + 1)
            if len(data) > MAX_VISION_IMAGE_BYTES:
                continue
            detected = sniff_image_mime(data)
            if detected is None:
                continue
            mime, ext = detected
            stem = Path(raw_path).stem or "wechat-image"
            return {
                "filename": f"{stem}{ext}",
                "mime_type": mime,
                "data_base64": base64.b64encode(data).decode("ascii"),
            }
        except OSError:
            continue
        finally:
            if fd >= 0:
                with suppress(OSError):
                    os.close(fd)
    return None


@dataclass
class WeChatRuntime:
    cfg: WeChatAccountConfig
    credentials: Credentials
    client: ILinkClient
    media: WeChatMediaManager
    credential_store: CredentialStore
    sync_store: SyncStore
    rt: AccountRuntime
    hub: SubscriptionHub
    merger: BurstMerger
    alert_tracker: SessionAlertTracker
    poll_task: asyncio.Task | None = None
    typing_tickets: dict[str, tuple[str, float]] = field(default_factory=dict)


class WeChatService(WeChatRecovery):
    def __init__(
        self,
        cfg: WeChatGatewayConfig,
        *,
        transports: Mapping[str, httpx.AsyncBaseTransport] | None = None,
        on_alert: Callable[[str, str, str], Awaitable[None] | None] | None = None,
        webhook_transport: httpx.AsyncBaseTransport | None = None,
        webhook_resolver: Resolver | None = None,
    ) -> None:
        self.cfg = cfg
        self.transports = dict(transports or {})
        self._user_on_alert = on_alert
        self.on_alert: Callable[[str, str, str], Awaitable[None] | None] | None = (
            self._default_on_alert
        )
        self._webhook_transport = webhook_transport
        self._webhook_resolver = webhook_resolver
        self.stop_event = asyncio.Event()
        self.store: TaskStore | None = None
        self.lease_store: RuntimeLeaseStore | None = None
        self.alert_store: ChannelAlertStore | None = None
        self.sessions: WeChatSessionStore | None = None
        self.context_tokens: ContextTokenStore | None = None
        self.quote_cache: QuoteCache | None = None
        self.outbox: OutboundDeliveryManager | None = None
        self.runtimes: dict[str, WeChatRuntime] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task] = set()
        self._alert_tasks: set[asyncio.Task] = set()
        self._outbox_task: asyncio.Task | None = None
        self._inbox_task: asyncio.Task | None = None
        self._pending_task: asyncio.Task | None = None
        self._idle_task: asyncio.Task | None = None
        self._scheduled_events: set[tuple[str, str]] = set()
        self._recovery_queue: deque[tuple[WeChatRuntime, dict[str, Any]]] = deque()
        self._initialized = False
        self._closed = False
        self._fetch_workspace_file = fetch_workspace_file
        self._fetch_workspace_files = fetch_workspace_files

    def initialize(self) -> None:
        if self._initialized:
            return
        self.store = TaskStore(self.cfg.turn_db)
        self.lease_store = RuntimeLeaseStore(
            default_lease_db_path(self.cfg.turn_db), turn_db_path=self.cfg.turn_db
        )
        self.alert_store = ChannelAlertStore(default_alert_db_path(self.cfg.turn_db))
        self.sessions = WeChatSessionStore(self.cfg.state_file)
        state_dir = Path(self.cfg.state_file).parent
        self.context_tokens = ContextTokenStore(state_dir)
        self.quote_cache = QuoteCache(state_dir)
        self.artifact_store = ArtifactStore(Path(self.cfg.inbox_dir) / "_artifacts")
        ensure_private_directory(self.artifact_store.root)
        seen_tokens: set[str] = set()
        seen_bot_ids: set[str] = set()
        for account in self.cfg.accounts:
            credential_store = CredentialStore(Path(self.cfg.credential_dir) / account.name)
            credentials = credential_store.load()
            if credentials is None:
                raise FileNotFoundError(
                    f"WeChat account {account.name} has no credentials; run the login CLI first"
                )
            if credentials.token in seen_tokens:
                raise ValueError(
                    f"WeChat account {account.name} has duplicate WeChat credentials (token)"
                )
            if credentials.bot_id in seen_bot_ids:
                raise ValueError(
                    f"WeChat account {account.name} has duplicate WeChat credentials (bot_id)"
                )
            seen_tokens.add(credentials.token)
            seen_bot_ids.add(credentials.bot_id)
            client = ILinkClient(
                ILinkClientConfig(
                    base_url=self.cfg.ilink_api_base,
                    allow_fake_ip_dns=self.cfg.allow_fake_ip_dns,
                    long_poll_timeout_ms=min(
                        DEFAULT_LONG_POLL_TIMEOUT_MS, self.cfg.long_poll_timeout_sec * 1000
                    ),
                    bot_agent="telegram-muse-bridge/3.3.0",
                ),
                transport=self.transports.get(account.name),
                credential_store=credential_store,
                redacting_secrets=(credentials.token,),
            )
            runtime = AccountRuntime(
                cfg=AccountConfig(
                    name=account.muse_account,
                    bot_token="",
                    socket_path=account.socket_path,
                    systemd_unit=account.systemd_unit,
                    idle_timeout_sec=account.idle_timeout_sec,
                    wake_timeout_sec=account.wake_timeout_sec,
                    use_side_chat=True,
                    notify_on_wake=account.notify_on_wake,
                    start_cmd=account.start_cmd,
                    stop_cmd=account.stop_cmd,
                    is_active_cmd=account.is_active_cmd,
                    web_wake_cookie_file=account.web_wake_cookie_file,
                    web_wake_after_sec=account.web_wake_after_sec,
                    web_wake_profile=account.web_wake_profile,
                    web_wake_vm_sha256=account.web_wake_vm_sha256,
                ),
                tg=None,
                sock=MuseSocketClient(account.socket_path),
                lease_store=self.lease_store,
                turn_store=self.store,
                channel="wechat",
            )
            enable_native = (
                bool(account.enable_native_approvals)
                if account.enable_native_approvals is not None
                else bool(self.cfg.enable_native_approvals)
            )
            notify_native = (
                bool(account.notify_native_approvals)
                if account.notify_native_approvals is not None
                else bool(self.cfg.notify_native_approvals)
            )
            hub = SubscriptionHub(
                account=account.muse_account,
                socket_path=account.socket_path,
                store=self.store,
                persist_idle_approvals=(enable_native or notify_native),
            )
            runtime.hub = hub
            self.runtimes[account.muse_account] = WeChatRuntime(
                cfg=account,
                credentials=credentials,
                client=client,
                media=WeChatMediaManager(
                    client,
                    DEFAULT_CDN_BASE_URL,
                    max_bytes=self.cfg.inbox_max_bytes,
                    allowed_upload_roots=(
                        Path(self.cfg.inbox_dir) / account.name,
                        self.artifact_store.root,
                    ),
                    account_quota_bytes=self.cfg.inbox_account_quota_bytes,
                    global_quota_bytes=self.cfg.inbox_global_quota_bytes,
                    quota_root=Path(self.cfg.inbox_dir),
                    inbox_group=self.cfg.inbox_group,
                ),
                credential_store=credential_store,
                sync_store=SyncStore(state_dir / "sync" / account.name),
                rt=runtime,
                hub=hub,
                merger=BurstMerger(
                    self.cfg.burst_window_sec,
                    idle_reset=self.cfg.burst_idle_reset,
                ),
                alert_tracker=SessionAlertTracker(
                    state_dir,
                    account.name,
                    stale_grace_sec=self.cfg.token_stale_grace_sec,
                    expiry_repeat_sec=self.cfg.expiry_alert_repeat_sec,
                    poll_fail_alert_sec=self.cfg.poll_fail_alert_sec,
                ),
            )

        def _record_outbound_quote(
            context_account: str, destination: str, message_id: str, text: str, kind: str
        ) -> None:
            if self.quote_cache is not None and message_id and text:
                self.quote_cache.record(
                    context_account,
                    message_id,
                    user_id=destination,
                    text=text,
                    kind=kind,
                    sender="bot",
                )

        self.outbox = OutboundDeliveryManager(
            store=self.store,
            clients={name: runtime.client for name, runtime in self.runtimes.items()},
            context_tokens=self.context_tokens,
            context_accounts={name: runtime.cfg.name for name, runtime in self.runtimes.items()},
            media_managers={name: runtime.media for name, runtime in self.runtimes.items()},
            can_deliver=lambda account, dest: self._authorized(self.runtimes[account], dest),
            on_delivered=_record_outbound_quote,
        )
        self._initialized = True

    def _spawn(self, coro: Any) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _schedule_batch(
        self, runtime: WeChatRuntime, payload: dict[str, Any]
    ) -> bool:
        key = (runtime.cfg.muse_account, str(payload["event_id"]))
        if key in self._scheduled_events or len(self._tasks) >= MAX_BATCH_TASKS:
            return False
        self._scheduled_events.add(key)
        task = self._spawn(self._coalesce_and_process(runtime, payload))
        task.add_done_callback(lambda _task: self._scheduled_events.discard(key))
        return True

    def _drain_recovery(self) -> None:
        while self._recovery_queue and len(self._tasks) < MAX_BATCH_TASKS:
            runtime, row = self._recovery_queue.popleft()
            self._spawn(self._resume_turn(runtime, row))

    async def _sweep_pending(self) -> None:
        assert self.store is not None
        while not self.stop_event.is_set():
            try:
                self._drain_recovery()
                for runtime in self.runtimes.values():
                    capacity = MAX_BATCH_TASKS - len(self._tasks)
                    if capacity < 1:
                        break
                    self._schedule_pending(runtime, capacity)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("WeChat pending sweep iteration failed (retrying)", exc_info=True)
            try:
                await asyncio.wait_for(self.stop_event.wait(), PENDING_SWEEP_SECONDS)
            except TimeoutError:
                pass

    async def _cleanup_inbox(self) -> None:
        while not self.stop_event.is_set():
            cutoff = time.time() - self.cfg.inbox_retention_sec
            for runtime in self.runtimes.values():
                try:
                    account_dir = Path(self.cfg.inbox_dir) / runtime.cfg.name
                    if account_dir.is_symlink() or not account_dir.is_dir():
                        continue
                    # Never call ensure_private_directory() when inbox_group is configured:
                    # it would clobber 0750 group-read back to 0700 and lock out muse user.
                    if self.cfg.inbox_group is None:
                        directory = ensure_private_directory(account_dir)
                    else:
                        directory = account_dir
                    if directory.is_symlink():
                        continue
                    for path in directory.iterdir():
                        if path.suffix != ".bin":
                            continue
                        info = path.lstat()
                        if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                            path.unlink()
                except OSError:
                    log.warning("[%s] inbox cleanup failed", runtime.cfg.name)
            try:
                if getattr(self, "artifact_store", None) is not None:
                    protected: set[str] = set()
                    if self.store is not None:
                        try:
                            for row in self.store.pending_outbound_deliveries(
                                limit=1000,
                                channel="wechat",
                                statuses=("pending", "pending_refresh"),
                            ):
                                mp = str(row.get("media_path") or "").strip()
                                if mp:
                                    protected.add(mp)
                        except Exception:
                            log.debug("failed to query protected artifact paths", exc_info=True)
                    self.artifact_store.cleanup_expired(protected_paths=protected)
            except Exception:
                log.warning("artifact cleanup failed", exc_info=True)
            try:
                await asyncio.wait_for(self.stop_event.wait(), INBOX_CLEANUP_SECONDS)
            except TimeoutError:
                pass

    def _session_lock(self, account: str, session_id: str) -> asyncio.Lock:
        key = f"{account}:{session_id}"
        if key not in self._session_locks and len(self._session_locks) >= 1024:
            for candidate in list(self._session_locks):
                if not self._session_locks[candidate].locked():
                    self._session_locks.pop(candidate, None)
                    break
        return self._session_locks.setdefault(key, asyncio.Lock())

    def _authorized(self, runtime: WeChatRuntime, user_id: str) -> bool:
        return user_id == runtime.credentials.user_id or user_id in runtime.cfg.allowed_user_ids

    @staticmethod
    def _event_id(
        message: ILinkMessage,
        payload: Mapping[str, Any] | None = None,
        *,
        account: str = "",
    ) -> str:
        if message.message_id:
            return f"message:{message.message_id}"
        if message.client_id:
            return f"client:{message.client_id}"
        if message.seq is not None:
            return f"seq:{message.seq}"
        fingerprint = message.fallback_fingerprint(account=account)
        if payload:
            for key, value in payload.items():
                if key not in fingerprint:
                    fingerprint[key] = value
        encoded = json.dumps(fingerprint, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        return "hash:" + hashlib.sha256(encoded).hexdigest()

    def _resolve_muse_account(self, account_name: str) -> str:
        for runtime in self.runtimes.values():
            if runtime.cfg.name == account_name or runtime.cfg.muse_account == account_name:
                return runtime.cfg.muse_account
        return account_name

    @staticmethod
    def _normalize_alert_event(event: str) -> str:
        return _ALERT_EVENT_MAP.get(str(event), str(event))

    def _record_channel_alert(
        self,
        account_name: str,
        event: str,
        detail: str,
        *,
        dedup_key: str | None = None,
    ) -> tuple[str, str, str, float, bool]:
        muse_account = self._resolve_muse_account(account_name)
        norm_event = self._normalize_alert_event(event)
        safe_detail = sanitize_alert_detail(detail)
        if account_name != muse_account and not safe_detail.startswith(f"[{account_name}]"):
            stored_detail = sanitize_alert_detail(f"[{account_name}] {safe_detail}")
        else:
            stored_detail = safe_detail
        ts = time.time()
        is_new = True
        if self.alert_store is not None:
            try:
                inserted_id = self.alert_store.record_alert(
                    source_channel="wechat",
                    account=muse_account,
                    event=norm_event,
                    detail=stored_detail,
                    dedup_key=dedup_key,
                    now=ts,
                )
                if dedup_key is not None and inserted_id is None:
                    is_new = False
            except Exception as exc:
                log.warning(
                    "[%s] failed to persist channel alert (%s)",
                    account_name,
                    type(exc).__name__,
                )
        return muse_account, norm_event, stored_detail, ts, is_new

    def _prepare_webhook_request(self, raw_url: str) -> tuple[str, dict[str, str], dict[str, Any]]:
        """Re-validate webhook URL and pin DNS IP to prevent SSRF / DNS rebinding."""
        captured: list[list[tuple[Any, ...]]] = []

        def _capturing_resolver(host: str, port: int) -> list[tuple[Any, ...]]:
            if self._webhook_resolver is not None:
                answers = list(self._webhook_resolver(host, port))
            else:
                answers = list(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
            captured.append(answers)
            return answers

        validated = validate_alert_webhook_url(
            raw_url,
            allow_fake_ip_dns=self.cfg.allow_fake_ip_dns,
            resolver=_capturing_resolver,
        )
        if not validated:
            raise SecurityError("alert_webhook_url is empty")
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "telegram-muse-bridge-alerts/1.0",
        }
        if self._webhook_transport is not None:
            return validated, headers, {}

        parsed = urlsplit(validated)
        host = parsed.hostname
        if not host:
            raise SecurityError("alert_webhook_url has no host")
        pinned_resolver: Resolver | None = (
            (lambda _h, _p: captured[-1]) if captured else self._webhook_resolver
        )
        address = resolve_public_addresses(
            host,
            parsed.port or 443,
            resolver=pinned_resolver,
            allow_fake_ip_dns=self.cfg.allow_fake_ip_dns,
        )[0]
        pinned_host = f"[{address}]" if ":" in address else address
        pinned_url = urlunsplit((parsed.scheme, pinned_host, parsed.path, parsed.query, ""))
        headers["Host"] = host
        return pinned_url, headers, {"sni_hostname": host}

    async def _post_alert_webhook(
        self,
        *,
        account_name: str,
        account: str,
        event: str,
        detail: str,
        ts: float,
    ) -> None:
        raw_url = self.cfg.alert_webhook_url
        if not raw_url:
            return
        timeout_sec = float(self.cfg.alert_webhook_timeout_sec)
        payload = {
            "channel": "wechat",
            "account": account,
            "event": event,
            "detail": detail,
            "ts": round(ts, 3),
        }
        try:
            target_url, headers, extensions = await asyncio.wait_for(
                asyncio.to_thread(self._prepare_webhook_request, raw_url),
                timeout=timeout_sec,
            )
            async with httpx.AsyncClient(
                transport=self._webhook_transport,
                verify=True,
                follow_redirects=False,
                trust_env=False,
                timeout=httpx.Timeout(timeout_sec),
            ) as client:
                req = client.build_request(
                    "POST",
                    target_url,
                    json=payload,
                    headers=headers,
                    extensions=extensions or None,
                )
                resp = await asyncio.wait_for(
                    client.send(req),
                    timeout=timeout_sec + 1.0,
                )
            if 300 <= resp.status_code < 400:
                log.warning(
                    "[%s] alert webhook rejected redirect (status=%d)",
                    account_name,
                    resp.status_code,
                )
            elif resp.status_code >= 400:
                log.warning(
                    "[%s] alert webhook returned HTTP %d",
                    account_name,
                    resp.status_code,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Never log str(exc) or exc_info here: httpx errors may embed the webhook URL.
            log.warning(
                "[%s] alert webhook delivery failed (%s)",
                account_name,
                type(exc).__name__,
            )

    def _schedule_alert_webhook(
        self,
        *,
        account_name: str,
        account: str,
        event: str,
        detail: str,
        ts: float,
    ) -> None:
        if not self.cfg.alert_webhook_url:
            return
        if len(self._alert_tasks) >= MAX_ALERT_WEBHOOK_TASKS:
            log.warning(
                "[%s] alert webhook queue full (%d); dropping webhook dispatch",
                account_name,
                MAX_ALERT_WEBHOOK_TASKS,
            )
            return
        task = asyncio.create_task(
            self._post_alert_webhook(
                account_name=account_name,
                account=account,
                event=event,
                detail=detail,
                ts=ts,
            )
        )
        self._alert_tasks.add(task)
        task.add_done_callback(self._alert_tasks.discard)

    async def wait_pending_alerts(self) -> None:
        """Await any in-flight asynchronous alert webhook dispatches."""
        if self._alert_tasks:
            await asyncio.gather(*list(self._alert_tasks), return_exceptions=True)

    async def _default_on_alert(
        self,
        account_name: str,
        event: str,
        detail: str,
        *,
        dedup_key: str | None = None,
    ) -> None:
        muse_account, norm_event, stored_detail, ts, is_new = self._record_channel_alert(
            account_name,
            event,
            detail,
            dedup_key=dedup_key,
        )
        if is_new:
            self._schedule_alert_webhook(
                account_name=account_name,
                account=muse_account,
                event=norm_event,
                detail=stored_detail,
                ts=ts,
            )
        if self._user_on_alert is not None:
            try:
                res = self._user_on_alert(account_name, event, detail)
                if asyncio.iscoroutine(res):
                    await res
            except Exception as exc:
                log.warning(
                    "[%s] alert callback failed (%s)",
                    account_name,
                    type(exc).__name__,
                )

    async def _emit_alert(
        self,
        account_name: str,
        event: str,
        detail: str,
        *,
        dedup_key: str | None = None,
    ) -> None:
        safe_detail = sanitize_alert_detail(detail)
        if event in (
            "expired",
            "expired_repeat",
            "session_expired",
            "poll_failing",
            "poll_failing_repeat",
            "poll_failed",
        ):
            log.error("[ALERT][%s] %s: %s", account_name, event, safe_detail)
        elif event == "recovered":
            log.info("[ALERT][%s] %s: %s", account_name, event, safe_detail)
        if self.on_alert is not None:
            try:
                if self.on_alert == self._default_on_alert:
                    await self._default_on_alert(
                        account_name,
                        event,
                        detail,
                        dedup_key=dedup_key,
                    )
                else:
                    res = self.on_alert(account_name, event, detail)
                    if asyncio.iscoroutine(res):
                        await res
            except Exception as exc:
                log.warning(
                    "[%s] alert callback failed (%s)",
                    account_name,
                    type(exc).__name__,
                )

    @asynccontextmanager
    async def _typing_scope(self, runtime: WeChatRuntime, user_id: str):
        if not self.cfg.enable_typing_indicator or self.context_tokens is None:
            yield
            return
        record = self.context_tokens.get(runtime.cfg.name, user_id)
        if record is None or record.invalid or not record.token:
            yield
            return
        ticket: str | None = None
        now = time.monotonic()
        cached = runtime.typing_tickets.get(user_id)
        if cached is not None and (now - cached[1]) < TYPING_TICKET_TTL_SECONDS:
            ticket = cached[0]
        else:
            try:
                ticket = await runtime.client.get_typing_ticket(
                    user_id, record.token, abort_signal=self.stop_event
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                ticket = None
            if ticket:
                runtime.typing_tickets[user_id] = (ticket, now)
        if not ticket:
            yield
            return
        try:
            await runtime.client.start_typing(
                user_id, ticket, abort_signal=self.stop_event
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            yield
            return

        async def _refresher() -> None:
            while not self.stop_event.is_set():
                try:
                    await asyncio.wait_for(
                        self.stop_event.wait(), TYPING_REFRESH_SECONDS
                    )
                    return
                except TimeoutError:
                    pass
                with suppress(Exception):
                    await runtime.client.start_typing(
                        user_id, ticket, abort_signal=self.stop_event
                    )

        refresh_task = asyncio.create_task(_refresher())
        try:
            yield
        finally:
            refresh_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await refresh_task
            with suppress(Exception):
                await runtime.client.stop_typing(user_id, ticket)

    def _journal_message(
        self,
        runtime: WeChatRuntime,
        message: ILinkMessage,
        cursor: str,
        *,
        media_paths: tuple[str, ...] = (),
    ) -> dict[str, Any] | None:
        if not message.from_user_id:
            log.warning("[%s] dropped iLink message without sender", runtime.cfg.name)
            return None
        user_id = message.from_user_id
        text = message.text or ""
        voice_text = message.voice_text or ""
        has_voice = any(item.type == 3 for item in message.item_list)
        has_non_voice_media = any(item.type not in (1, 3) for item in message.item_list)
        authorized = self._authorized(runtime, user_id)

        quoted_contexts: list[dict[str, Any]] = []
        if authorized and self.quote_cache is not None:
            for ref in message.ref_msgs:
                resolved = self.quote_cache.resolve(runtime.cfg.name, ref, user_id=user_id)
                if resolved:
                    quoted_contexts.append(resolved)
            cache_text = "\n".join(part for part in (text.strip(), voice_text.strip()) if part)
            if message.message_id and (cache_text or media_paths):
                kind = "voice" if (has_voice and not text.strip()) else "text"
                if media_paths and not cache_text:
                    kind = "media"
                self.quote_cache.record(
                    runtime.cfg.name,
                    message.message_id,
                    user_id=user_id,
                    text=cache_text or "[媒体消息]",
                    kind=kind,
                    sender="user",
                    media_path=media_paths[0] if media_paths else None,
                )

        combined_len = len(text) + len(voice_text)
        payload: dict[str, Any] = {
            "event_id": self._event_id(
                message,
                account=runtime.cfg.name,
            ),
            "message_id": message.message_id,
            "seq": message.seq,
            "from_user_id": user_id,
            "client_id": message.client_id,
            "run_id": message.run_id,
            "text": text,
            "voice_text": voice_text,
            "has_voice": has_voice,
            "has_media": has_non_voice_media or (has_voice and not voice_text),
            "media_paths": list(media_paths),
            "quoted_contexts": quoted_contexts,
            "too_long": combined_len > MAX_INBOUND_TEXT_CHARS,
            "command": text.startswith("/"),
        }
        assert self.store is not None
        if authorized and message.context_token:
            assert self.context_tokens is not None
            self.context_tokens.set(runtime.cfg.name, user_id, message.context_token)
        self.store.record_inbound_event(
            channel="wechat",
            account=runtime.cfg.muse_account,
            external_event_id=payload["event_id"],
            external_message_id=message.message_id or payload["event_id"],
            cursor=cursor,
            payload=payload if authorized else {"authorized": False},
            status=(
                InboundEventStatus.PENDING if authorized else InboundEventStatus.PROCESSED
            ),
        )
        return payload if authorized else None

    async def _poll(self, runtime: WeChatRuntime) -> None:
        cursor = runtime.sync_store.load()
        while not self.stop_event.is_set():
            try:
                result = await runtime.client.get_updates(
                    cursor, abort_signal=self.stop_event, retries=2, backoff_seconds=1.0
                )
                # Only clear stale/error alert state on a real HTTP 200 response — never
                # when a read timeout was converted into an empty long-poll result.
                if not result.timed_out:
                    if self.outbox is not None:
                        self.outbox.notify_session_recovered(runtime.cfg.muse_account)
                    recovered = runtime.alert_tracker.note_poll_ok()
                    if recovered == "recovered":
                        await self._emit_alert(
                            runtime.cfg.name,
                            "recovered",
                            "iLink polling recovered and session is healthy again",
                        )
                for message in result.msgs:
                    if message.message_type == 2:
                        peer_uid = message.to_user_id or message.from_user_id
                        if self.quote_cache is not None and message.message_id and peer_uid:
                            echo_text = (message.text or "").strip()
                            if echo_text:
                                self.quote_cache.record(
                                    runtime.cfg.name,
                                    message.message_id,
                                    user_id=peer_uid,
                                    text=echo_text,
                                    kind="text",
                                    sender="bot",
                                )
                        continue
                    media_paths: list[str] = []
                    if message.from_user_id and self._authorized(runtime, message.from_user_id):
                        event_id = self._event_id(
                            message,
                            account=runtime.cfg.name,
                        )
                        assert self.store is not None
                        existing = self.store.get_inbound_event(
                            "wechat", runtime.cfg.muse_account, event_id
                        )
                        if existing is None:
                            for item in message.item_list:
                                if item.type in (1, 3):
                                    continue
                                try:
                                    path = await runtime.media.download_item(
                                        item,
                                        Path(self.cfg.inbox_dir) / runtime.cfg.name,
                                        abort_signal=self.stop_event,
                                    )
                                except asyncio.CancelledError:
                                    raise
                                except MediaError as exc:
                                    log.warning(
                                        "[%s] inbound media rejected (%s)",
                                        runtime.cfg.name,
                                        exc.kind,
                                    )
                                    continue
                                media_paths.append(str(path))
                    payload = self._journal_message(
                        runtime, message, result.get_updates_buf, media_paths=tuple(media_paths)
                    )
                    if payload is not None:
                        self._schedule_batch(runtime, payload)
                runtime.sync_store.save(result.get_updates_buf)
                cursor = result.get_updates_buf
            except asyncio.CancelledError:
                raise
            except ILinkError as exc:
                if exc.kind == "session_expired":
                    state = runtime.alert_tracker.note_session_expired()
                    if state == "stale":
                        log.warning(
                            "[%s] iLink returned -14 (TOKEN_STALE within grace window; retrying)",
                            runtime.cfg.name,
                        )
                    elif state in ("expired", "expired_repeat"):
                        ts_mark = runtime.alert_tracker._state.get("expired_last_alert")
                        dkey = (
                            f"wechat:{runtime.cfg.muse_account}:session_expired:{float(ts_mark):.3f}"
                            if isinstance(ts_mark, (int, float))
                            else None
                        )
                        await self._emit_alert(
                            runtime.cfg.name,
                            state,
                            "iLink session expired; QR re-login is required",
                            dedup_key=dkey,
                        )
                else:
                    log.warning("[%s] iLink poll failed (%s)", runtime.cfg.name, exc.kind)
                    alert_ev = runtime.alert_tracker.note_poll_error()
                    if alert_ev is not None:
                        ts_mark = runtime.alert_tracker._state.get("poll_fail_last_alert")
                        dkey = (
                            f"wechat:{runtime.cfg.muse_account}:poll_failed:{float(ts_mark):.3f}"
                            if isinstance(ts_mark, (int, float))
                            else None
                        )
                        await self._emit_alert(
                            runtime.cfg.name,
                            alert_ev,
                            f"iLink poll failing continuously ({exc.kind})",
                            dedup_key=dkey,
                        )
            except Exception:
                log.exception("[%s] iLink poll iteration failed", runtime.cfg.name)
                alert_ev = runtime.alert_tracker.note_poll_error()
                if alert_ev is not None:
                    ts_mark = runtime.alert_tracker._state.get("poll_fail_last_alert")
                    dkey = (
                        f"wechat:{runtime.cfg.muse_account}:poll_failed:{float(ts_mark):.3f}"
                        if isinstance(ts_mark, (int, float))
                        else None
                    )
                    await self._emit_alert(
                        runtime.cfg.name,
                        alert_ev,
                        "iLink poll failing continuously (unexpected error)",
                        dedup_key=dkey,
                    )
            else:
                continue
            try:
                await asyncio.wait_for(self.stop_event.wait(), POLL_ERROR_BACKOFF_SECONDS)
            except TimeoutError:
                pass

    async def _coalesce_and_process(
        self, runtime: WeChatRuntime, payload: dict[str, Any]
    ) -> None:
        assert self.store is not None
        account = runtime.cfg.muse_account
        event_id = str(payload["event_id"])
        if not self.store.mark_inbound_processing("wechat", account, event_id):
            return
        items = [payload]
        if not payload.get("command"):
            items = await runtime.merger.add(payload["from_user_id"], payload)
            if not items:
                return
        for attempt in range(3):
            try:
                await self._process_batch(runtime, items)
                for item in items:
                    self.store.mark_inbound_processed(
                        "wechat", account, str(item["event_id"])
                    )
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception(
                    "[%s] inbound batch failed (attempt %d/3)", runtime.cfg.name, attempt + 1
                )
                if attempt < 2:
                    await asyncio.sleep(2**attempt)
        for item in items:
            self.store.mark_inbound_failed("wechat", account, str(item["event_id"]))
        await self._send_notice(
            runtime,
            payload["from_user_id"],
            "❌ 这条消息连续处理失败，已记录到失败队列，请重新发送。",
            key=f"inbound-failed:{event_id}",
        )

    async def _send_notice(
        self,
        runtime: WeChatRuntime,
        destination: str,
        text: str,
        *,
        key: str,
        turn_id: str | None = None,
    ) -> None:
        if self.outbox is None:
            return
        await self.outbox.publish(
            account=runtime.cfg.muse_account,
            destination=destination,
            text=text,
            turn_id=turn_id,
            muse_msg_id=None,
            idempotency_key=key,
        )

    async def _handle_command(
        self, runtime: WeChatRuntime, payload: dict[str, Any]
    ) -> str:
        assert self.sessions is not None
        assert self.store is not None
        user_id = str(payload["from_user_id"])
        account_name = runtime.cfg.name
        text = str(payload["text"]).strip()
        command, _, args = text.partition(" ")
        command = command.lower()
        if command == "/status":
            pending = self.store.pending_outbound_deliveries(
                limit=100,
                channel="wechat",
                account=runtime.cfg.muse_account,
                statuses=("pending", "pending_refresh"),
            )
            failed = self.store.pending_outbound_deliveries(
                limit=100,
                channel="wechat",
                account=runtime.cfg.muse_account,
                statuses=("uncertain", "rejected", "dead_letter"),
            )
            return (
                f"微信账号：{account_name}\n"
                f"Muse：{'在线' if runtime.rt.awake else '按需唤醒'}\n"
                f"进行中：{runtime.rt.in_flight}\n"
                f"待投递/待刷新：{len(pending)}\n"
                f"失败/待人工：{len(failed)}"
            )
        if command == "/sleep":
            return "共享 Muse 账号的休眠仍由 Telegram 网关统一管理；微信侧暂不执行停机，避免影响 Telegram。"
        if command == "/new":
            try:
                epoch, _ = self.sessions.new_session(
                    account_name, user_id, event_id=str(payload["event_id"])
                )
            except SessionLimitError:
                return "微信会话数量已达上限；请复用现有会话。"
            return f"已新建微信独立会话 #{epoch}。"
        if command == "/main":
            return "微信侧不支持共享 Telegram 主会话；默认使用渠道隔离的独立会话。"
        if command == "/sessions":
            rows = self.sessions.list_sessions(account_name, user_id)
            if not rows:
                return "还没有已创建的微信会话；发送 /new 新建。"
            lines = []
            for row in rows:
                label = f" · {row['label']}" if row.get("label") else ""
                lines.append(f"#{row['epoch']}{label}")
            return "微信会话：\n" + "\n".join(lines)
        if command == "/use":
            try:
                epoch = int(args.strip())
            except ValueError:
                return "用法：/use <会话编号>"
            selected = self.sessions.select_session(
                account_name, user_id, epoch, event_id=str(payload["event_id"])
            )
            return f"已切换到微信会话 #{epoch}。" if selected else "会话编号不存在。"
        if command == "/rename":
            parts = args.strip().split(maxsplit=1)
            if len(parts) != 2:
                return "用法：/rename <会话编号> <名称>"
            try:
                epoch = int(parts[0])
            except ValueError:
                return "用法：/rename <会话编号> <名称>"
            renamed = self.sessions.rename_session(
                account_name, user_id, epoch, parts[1], event_id=str(payload["event_id"])
            )
            return "会话名称已更新。" if renamed else "会话编号不存在。"
        if command == "/approvals":
            return await self._cmd_approvals(runtime)
        if command in ("/approve", "/deny"):
            decision = "allow_once" if command == "/approve" else "deny_once"
            return await self._cmd_decide_approval(
                runtime, user_id=user_id, decision=decision, query=args.strip()
            )
        if command == "/screen":
            task_arg = args.strip().split()[0] if args.strip() else None
            return await self._cmd_screen(
                runtime,
                user_id=user_id,
                event_id=str(payload["event_id"]),
                task_arg=task_arg,
            )
        return (
            "可用命令：/status、/new、/sessions、/use <n>、/rename <n> <名称>、"
            "/screen [task_id]、/approvals、/approve [短码]、/deny [短码]、/sleep、/main"
        )

    def _browser_screenshots_enabled(self, runtime: WeChatRuntime) -> bool:
        if runtime.cfg.enable_browser_screenshots is not None:
            return bool(runtime.cfg.enable_browser_screenshots)
        return bool(self.cfg.enable_browser_screenshots)

    def _cloud_media_forwarding_enabled(self, runtime: WeChatRuntime) -> bool:
        if runtime.cfg.enable_cloud_media_forwarding is not None:
            return bool(runtime.cfg.enable_cloud_media_forwarding)
        return bool(self.cfg.enable_cloud_media_forwarding)

    def _dir_regular_bytes(self, root: Path, *, recursive: bool = True) -> int:
        if not root.exists() or root.is_symlink() or not root.is_dir():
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
                            if stat.S_ISDIR(st.st_mode):
                                if recursive:
                                    stack.append(Path(entry.path))
                            elif stat.S_ISREG(st.st_mode):
                                total += int(st.st_size)
                        except OSError:
                            continue
            except OSError:
                continue
        return total

    def _stage_cloud_media_file(self, account: str, filename: str, data: bytes) -> Path:
        root = self.artifact_store.root
        if root.is_symlink():
            raise SecurityError("artifact root must not be a symlink")
        safe_account = hashlib.sha256(account.encode("utf-8")).hexdigest()[:16]
        raw_name = Path(filename or "attachment.bin").name
        safe_chars = "".join(
            ch if (ch.isalnum() or ch in "._-") else "_"
            for ch in raw_name
        ).strip("._-")
        if not safe_chars:
            safe_chars = "attachment.bin"
        if len(safe_chars) > 96:
            stem = Path(safe_chars).stem[:64] or "attachment"
            suffix = Path(safe_chars).suffix[:24]
            safe_chars = f"{stem}{suffix}"
        acct_candidate = root / f"cloud-{safe_account}"
        if acct_candidate.is_symlink():
            raise SecurityError("artifact account directory must not be a symlink")
        acct_dir = ensure_private_directory(acct_candidate)
        if acct_dir.is_symlink():
            raise SecurityError("artifact account directory must not be a symlink")

        # Enforce account & global quotas so outbound cloud staging cannot exhaust
        # disk or starve inbound WeChat media quotas under inbox_dir.
        acct_used = self._dir_regular_bytes(acct_dir, recursive=False)
        if acct_used + len(data) > int(self.cfg.inbox_account_quota_bytes):
            raise OSError("cloud media account quota exceeded")
        global_used = self._dir_regular_bytes(Path(self.cfg.inbox_dir), recursive=True)
        if global_used + len(data) > int(self.cfg.inbox_global_quota_bytes):
            raise OSError("cloud media global quota exceeded")

        nonce = hashlib.sha256(
            f"{time.time_ns()}:{len(data)}:{safe_chars}".encode("utf-8")
        ).hexdigest()[:12]
        target = acct_dir / f"{int(time.time())}-{nonce}-{safe_chars}"
        if target.is_symlink():
            raise SecurityError("staged media target must not be a symlink")

        fd, tmp_name = tempfile.mkstemp(prefix=".cloud-media-", dir=str(acct_dir))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
            tmp_name = ""
        finally:
            if fd >= 0:
                os.close(fd)
            if tmp_name:
                with suppress(OSError):
                    os.unlink(tmp_name)
        _fsync_directory(acct_dir)
        return target

    def _is_outbound_queued(
        self,
        runtime: WeChatRuntime,
        notifier: WeChatNotifier,
        msg_id: str,
    ) -> bool:
        if self.store is None:
            return False
        prefix = f"{notifier.turn_id}:{msg_id}:"
        try:
            pending = self.store.pending_outbound_deliveries(
                limit=200,
                channel="wechat",
                account=runtime.cfg.muse_account,
                statuses=("pending", "pending_refresh"),
            )
            return any(
                str(r.get("idempotency_key") or "").startswith(prefix)
                and str(r.get("destination") or "") == notifier.destination
                for r in pending
            )
        except Exception:
            return False

    async def _publish_cloud_media_fallback(
        self,
        runtime: WeChatRuntime,
        notifier: WeChatNotifier,
        attachment: MediaAttachment,
        reason: str | None = None,
        *,
        text_override: str | None = None,
        msg_id_override: str | None = None,
    ) -> bool:
        fb_msg_id = msg_id_override or f"media-fallback:{attachment.media_id}"
        text = text_override or format_media_fallback_notice(attachment, reason=reason)
        ok_fb = await notifier.publish(
            text,
            first=False,
            message_id=fb_msg_id,
        )
        if ok_fb:
            return True
        return self._is_outbound_queued(runtime, notifier, fb_msg_id)

    async def _publish_cloud_media_bytes(
        self,
        runtime: WeChatRuntime,
        notifier: WeChatNotifier,
        attachment: MediaAttachment,
        raw: bytes | bytearray,
        meta: dict[str, Any] | None = None,
    ) -> bool:
        data = bytes(raw)
        filename = str((meta or {}).get("filename") or attachment.filename or "attachment.bin")
        mime = (attachment.mime or "").lower()
        is_mp4_magic = len(data) >= 12 and data[4:8] == b"ftyp"
        sniffed_image = sniff_image_mime(data)
        is_wx_image_magic = (
            sniffed_image is not None
            and sniffed_image[0] in ("image/jpeg", "image/png", "image/gif")
        )
        try:
            staged_path = await asyncio.to_thread(
                self._stage_cloud_media_file,
                runtime.cfg.muse_account,
                filename,
                data,
            )
        except Exception as exc:
            log.warning(
                "[%s] WeChat cloud media stage failed (%s): %s",
                runtime.cfg.muse_account,
                filename,
                type(exc).__name__,
            )
            return await self._publish_cloud_media_fallback(
                runtime, notifier, attachment, f"暂存失败：{type(exc).__name__}"
            )
        finally:
            del data
        msg_id = f"media:{attachment.media_id}"
        try:
            if (attachment.kind == "video" or mime.startswith("video/")) and is_mp4_magic:
                ok = await notifier.publish_video(str(staged_path), message_id=msg_id)
            elif (
                (attachment.kind == "image" or mime.startswith("image/"))
                and is_wx_image_magic
            ):
                ok = await notifier.publish_image(str(staged_path), message_id=msg_id)
            else:
                ok = await notifier.publish_file(str(staged_path), message_id=msg_id)
        except Exception as exc:
            with suppress(OSError):
                staged_path.unlink()
            log.warning(
                "[%s] WeChat cloud media publish failed (%s): %s",
                runtime.cfg.muse_account,
                filename,
                type(exc).__name__,
            )
            return await self._publish_cloud_media_fallback(
                runtime, notifier, attachment, f"微信发送失败：{type(exc).__name__}"
            )
        if ok:
            with suppress(OSError):
                staged_path.unlink()
            return True
        row = (
            self.store.get_outbound_delivery(
                "wechat",
                runtime.cfg.muse_account,
                notifier.destination,
                f"{notifier.turn_id}:{msg_id}",
            )
            if self.store is not None
            else None
        )
        if row is not None and row.get("status") in ("pending", "pending_refresh"):
            # Keep staged_path on disk for the outbox retry loop; protected from TTL cleanup.
            return True
        with suppress(OSError):
            staged_path.unlink()
        return await self._publish_cloud_media_fallback(
            runtime, notifier, attachment, "微信暂未能完成发送，请检查状态或到 Muse Web 下载"
        )

    async def _deliver_cloud_media(
        self,
        runtime: WeChatRuntime,
        notifier: WeChatNotifier,
        attachment: MediaAttachment,
    ) -> bool:
        async def _fallback(reason: str | None = None) -> bool:
            return await self._publish_cloud_media_fallback(runtime, notifier, attachment, reason)

        if not self._cloud_media_forwarding_enabled(runtime):
            return await _fallback()
        if not runtime.cfg.web_wake_profile or not runtime.cfg.web_wake_vm_sha256:
            return await _fallback("未配置隔离 Web Profile")
        max_bytes = min(int(self.cfg.inbox_max_bytes), DEFAULT_WORKSPACE_FILE_MAX_BYTES)
        if attachment.byte_len and attachment.byte_len > max_bytes:
            return await _fallback(
                f"文件大小 {attachment.byte_len / (1024 * 1024):.1f} MB 超过直传上限 {max_bytes / (1024 * 1024):.0f} MB"
            )
        extra_kw: dict[str, Any] = {}
        if self.cfg.web_control_python:
            extra_kw["worker_python"] = self.cfg.web_control_python
        try:
            raw, meta = await self._fetch_workspace_file(
                runtime.cfg.muse_account,
                runtime.cfg.web_wake_profile,
                runtime.cfg.web_wake_vm_sha256,
                attachment.sandbox_path,
                max_bytes=max_bytes,
                **extra_kw,
            )
        except Exception as exc:
            log.warning(
                "[%s] WeChat cloud media fetch failed (%s): %s",
                runtime.cfg.muse_account,
                attachment.filename,
                type(exc).__name__,
            )
            return await _fallback(f"拉取失败：{type(exc).__name__}")
        if raw is None or not isinstance(raw, (bytes, bytearray)):
            code = str((meta or {}).get("code") or "unavailable")
            log.warning(
                "[%s] WeChat cloud media fetch unavailable (file=%s code=%s error_type=%s bytes=%s attempts=%s)",
                runtime.cfg.muse_account,
                attachment.filename,
                code,
                str((meta or {}).get("error_type") or "-"),
                (meta or {}).get("bytes_received", "-"),
                (meta or {}).get("attempts", "-"),
            )
            reason_map = {
                "vm_sleeping": "Muse VM 当前休眠",
                "file_too_large": "文件超过直传大小上限",
                "too_large": "文件超过直传大小上限",
                "file_not_found": "云端文件已不存在",
                "http_404": "云端文件已不存在",
                "timeout": "拉取云端文件超时",
                "profile_busy": "浏览器会话正忙",
            }
            return await _fallback(reason_map.get(code, f"拉取失败：{code}"))
        ok = await self._publish_cloud_media_bytes(runtime, notifier, attachment, raw, meta)
        del raw
        return ok

    async def _deliver_cloud_media_batch(
        self,
        runtime: WeChatRuntime,
        notifier: WeChatNotifier,
        items: list[tuple[str, MediaAttachment]],
        *,
        on_delivered: Any,
        is_cancelled: Any = None,
    ) -> None:
        if not items:
            return
        reason_map = {
            "vm_sleeping": "Muse VM 当前休眠",
            "file_too_large": "文件超过直传大小上限",
            "too_large": "文件超过直传大小上限",
            "file_not_found": "云端文件已不存在",
            "http_404": "云端文件已不存在",
            "timeout": "拉取云端文件超时",
            "profile_busy": "浏览器会话正忙",
        }
        if (
            not self._cloud_media_forwarding_enabled(runtime)
            or not runtime.cfg.web_wake_profile
            or not runtime.cfg.web_wake_vm_sha256
        ):
            reason = (
                None
                if not self._cloud_media_forwarding_enabled(runtime)
                else "未配置隔离 Web Profile"
            )
            if len(items) <= 2:
                for media_id, att in items:
                    if callable(is_cancelled) and is_cancelled():
                        return
                    if await self._publish_cloud_media_fallback(runtime, notifier, att, reason):
                        on_delivered(media_id, att)
            else:
                sample = "、".join(
                    (att.filename or att.sandbox_path.rsplit("/", 1)[-1])
                    for _, att in items[:3]
                )
                suffix = " 等" if len(items) > 3 else ""
                note = reason or "未启用直传"
                summary = f"📎 Muse 附带了 {len(items)} 个云端媒体文件（{note}：{sample}{suffix}），可回复让 Muse 生成临时下载链接。"
                if await self._publish_cloud_media_fallback(
                    runtime,
                    notifier,
                    items[0][1],
                    text_override=summary,
                    msg_id_override=f"media-batch-fallback:{items[0][0]}",
                ):
                    for media_id, att in items:
                        on_delivered(media_id, att)
            return

        max_bytes = min(int(self.cfg.inbox_max_bytes), DEFAULT_WORKSPACE_FILE_MAX_BYTES)
        per_turn_cap = max(
            1,
            min(
                24,
                int(getattr(self.cfg, "max_cloud_media_per_turn", DEFAULT_MAX_CLOUD_MEDIA_PER_TURN)),
            ),
        )
        eligible: list[tuple[str, MediaAttachment]] = []
        for media_id, att in items:
            if callable(is_cancelled) and is_cancelled():
                return
            if att.byte_len and att.byte_len > max_bytes:
                if await self._publish_cloud_media_fallback(
                    runtime,
                    notifier,
                    att,
                    f"文件大小 {att.byte_len / (1024 * 1024):.1f} MB 超过直传上限 {max_bytes / (1024 * 1024):.0f} MB",
                ):
                    on_delivered(media_id, att)
            else:
                eligible.append((media_id, att))

        to_fetch = eligible[:per_turn_cap]
        overflow = eligible[per_turn_cap:]

        if to_fetch:
            if (
                self._fetch_workspace_file is not fetch_workspace_file
                and self._fetch_workspace_files is fetch_workspace_files
            ):
                for media_id, att in to_fetch:
                    if callable(is_cancelled) and is_cancelled():
                        return
                    if await self._deliver_cloud_media(runtime, notifier, att):
                        on_delivered(media_id, att)
            else:
                extra_kw: dict[str, Any] = {}
                if self.cfg.web_control_python:
                    extra_kw["worker_python"] = self.cfg.web_control_python
                session_notice_sent = False
                session_notice_ok = False

                async def _on_file(idx: int, raw: bytes | None, meta: dict[str, Any]) -> None:
                    nonlocal session_notice_sent, session_notice_ok
                    media_id, att = to_fetch[idx]
                    meta_d = meta if isinstance(meta, dict) else {}
                    code = str(meta_d.get("code") or "unavailable")
                    if meta_d.get("session_error") and raw is None:
                        if not session_notice_sent:
                            session_notice_sent = True
                            log.warning(
                                "[%s] WeChat cloud media batch session failed (count=%d code=%s)",
                                runtime.cfg.muse_account,
                                len(to_fetch),
                                code,
                            )
                            reason_txt = reason_map.get(code, code)
                            session_notice_ok = await self._publish_cloud_media_fallback(
                                runtime,
                                notifier,
                                att,
                                text_override=f"📎 Muse 附带了 {len(to_fetch)} 个云端媒体文件，本次直传失败（{reason_txt}），可回复让 Muse 生成临时下载链接。",
                                msg_id_override=f"media-batch-fallback:{to_fetch[0][0]}",
                            )
                        if session_notice_ok:
                            on_delivered(media_id, att)
                        return
                    if raw is None or not isinstance(raw, (bytes, bytearray)):
                        log.warning(
                            "[%s] WeChat cloud media fetch unavailable (file=%s code=%s error_type=%s bytes=%s attempts=%s)",
                            runtime.cfg.muse_account,
                            att.filename,
                            code,
                            str(meta_d.get("error_type") or "-"),
                            meta_d.get("bytes_received", "-"),
                            meta_d.get("attempts", "-"),
                        )
                        if await self._publish_cloud_media_fallback(
                            runtime,
                            notifier,
                            att,
                            reason_map.get(code, f"拉取失败：{code}"),
                        ):
                            on_delivered(media_id, att)
                        return
                    ok = await self._publish_cloud_media_bytes(runtime, notifier, att, raw, meta_d)
                    del raw
                    if ok:
                        on_delivered(media_id, att)

                try:
                    await self._fetch_workspace_files(
                        runtime.cfg.muse_account,
                        runtime.cfg.web_wake_profile,
                        runtime.cfg.web_wake_vm_sha256,
                        [att.sandbox_path for _, att in to_fetch],
                        on_file=_on_file,
                        max_bytes=max_bytes,
                        is_cancelled=is_cancelled,
                        **extra_kw,
                    )
                except Exception as exc:
                    log.warning(
                        "[%s] WeChat cloud media batch fetch failed: %s",
                        runtime.cfg.muse_account,
                        type(exc).__name__,
                    )
                    if not session_notice_sent:
                        session_notice_sent = True
                        session_notice_ok = await self._publish_cloud_media_fallback(
                            runtime,
                            notifier,
                            to_fetch[0][1],
                            text_override=f"📎 Muse 附带了 {len(to_fetch)} 个云端媒体文件，本次直传失败（{type(exc).__name__}），可回复让 Muse 生成临时下载链接。",
                            msg_id_override=f"media-batch-fallback:{to_fetch[0][0]}",
                        )
                    if session_notice_ok:
                        for media_id, att in to_fetch:
                            on_delivered(media_id, att)

        if overflow and not (callable(is_cancelled) and is_cancelled()):
            sample = "、".join(
                (att.filename or att.sandbox_path.rsplit("/", 1)[-1])
                for _, att in overflow[:3]
            )
            suffix = " 等" if len(overflow) > 3 else ""
            summary = f"📎 另有 {len(overflow)} 个云端媒体文件超过单轮直传上限（{per_turn_cap} 个），未自动拉取：{sample}{suffix}。如需下载，请让 Muse 分批发送或生成临时链接。"
            if await self._publish_cloud_media_fallback(
                runtime,
                notifier,
                overflow[0][1],
                text_override=summary,
                msg_id_override=f"media-overflow:{overflow[0][0]}",
            ):
                for media_id, att in overflow:
                    on_delivered(media_id, att)

    def _notify_approvals_enabled(self, runtime: WeChatRuntime) -> bool:
        if runtime.cfg.notify_native_approvals is not None:
            return bool(runtime.cfg.notify_native_approvals)
        return bool(self.cfg.notify_native_approvals)

    def _native_approvals_enabled(self, runtime: WeChatRuntime) -> bool:
        if runtime.cfg.enable_native_approvals is not None:
            return bool(runtime.cfg.enable_native_approvals)
        return bool(self.cfg.enable_native_approvals)

    def _format_wechat_approval_prompt(
        self, runtime: WeChatRuntime, rec: Mapping[str, Any]
    ) -> str:
        account = runtime.cfg.muse_account
        aid = str(rec.get("approval_id") or rec.get("native_approval_id") or "").strip()
        short = _short_approval_code(aid)
        sensitive = bool(rec.get("is_sensitive_payment"))
        base = (
            str(rec.get("sanitized_summary") or "").strip()
            if "sanitized_summary" in rec
            else format_approval_notice(rec, account=account)
        )
        lines = [base]
        if self._native_approvals_enabled(runtime) and short:
            if sensitive:
                lines.append(
                    f"支付/敏感类审批禁止远程一键允许；可发送 /deny {short} 拒绝，或前往 Muse App/Web 核对确认。"
                )
            else:
                lines.append(
                    f"回复 /approve {short} 允许（仅此次），或 /deny {short} 拒绝（单条待批也可直接发 /approve 或 /deny）。"
                )
        return "\n".join(lines)

    async def _fetch_and_sync_native_approvals(
        self, runtime: WeChatRuntime
    ) -> tuple[list[dict[str, Any]] | None, str]:
        assert self.store is not None
        if not runtime.cfg.web_wake_profile or not runtime.cfg.web_wake_vm_sha256:
            return None, "当前账号未配置隔离 Web Profile（web_wake_profile / web_wake_vm_sha256）。"
        account = runtime.cfg.muse_account
        extra_kw = (
            {"worker_python": self.cfg.web_control_python}
            if self.cfg.web_control_python
            else {}
        )
        lease_store = runtime.rt.lease_store or self.lease_store
        try:
            async with AsyncExitStack() as stack:
                if lease_store is not None:
                    await stack.enter_async_context(
                        lease_store.hold_lease(
                            f"{account}:approvals",
                            LEASE_APPROVAL_PENDING,
                            account=account,
                            channel="wechat",
                            ttl_sec=60.0,
                            wait_timeout_sec=15.0,
                            conflict_kinds=SESSION_CONFLICTING_KINDS,
                            metadata={"op": "list_approvals"},
                        )
                    )
                res = await list_native_approvals(
                    account,
                    runtime.cfg.web_wake_profile,
                    runtime.cfg.web_wake_vm_sha256,
                    **extra_kw,
                )
        except LeaseTimeoutError:
            return None, "⏳ 当前账号正在处理其他审批或会话切换，请稍后再试。"
        except (PermissionError, FileNotFoundError) as exc:
            log.warning(
                "[%s] WeChat list_native_approvals local execution failed: %s",
                account,
                type(exc).__name__,
            )
            return (
                None,
                f"⚠️ 本地 Web Control 执行失败（{type(exc).__name__}），请检查服务权限或 web_control_python 配置。",
            )
        if not res.get("ok"):
            code = str(res.get("code") or "unavailable")
            if code == "vm_sleeping":
                return None, "💤 Muse VM 当前处于休眠状态，无待处理审批。"
            return None, f"⚠️ 无法查询 Muse 原生审批（{code}）。"
        pending = res.get("pending") if isinstance(res.get("pending"), list) else []
        pending_ids = {
            str(item.get("approval_id") or "")
            for item in pending
            if isinstance(item, dict) and item.get("approval_id")
        }
        self.store.sync_native_approval_snapshot(account=account, pending_ids=pending_ids)
        stored_rows: list[dict[str, Any]] = []
        for item in pending:
            if not isinstance(item, dict):
                continue
            aid = str(item.get("approval_id") or "").strip()
            rhash = str(item.get("request_hash") or "").strip()
            if not aid or not rhash:
                continue
            exp_ms = item.get("expires_at_ms")
            exp_sec = (
                (float(exp_ms) / 1000.0)
                if isinstance(exp_ms, (int, float)) and exp_ms > 0
                else None
            )
            summary = format_approval_notice(item, account=account)
            row, _created, _tok = self.store.upsert_native_approval(
                account=account,
                native_approval_id=aid,
                request_hash=rhash,
                sanitized_summary=summary,
                channel="wechat",
                session_id=str(item.get("session_id") or "") or None,
                expires_at=exp_sec,
                is_sensitive_payment=bool(item.get("is_sensitive_payment")),
                rotate_token=False,
            )
            stored_rows.append(row)
        return stored_rows, ""

    async def _cmd_approvals(self, runtime: WeChatRuntime) -> str:
        if not self._native_approvals_enabled(runtime):
            return "当前未启用微信原生审批（enable_native_approvals=false）。"
        rows, err = await self._fetch_and_sync_native_approvals(runtime)
        if rows is None:
            return err
        if not rows:
            return "✅ 当前没有待处理的 Muse 原生审批。"
        blocks = [self._format_wechat_approval_prompt(runtime, row) for row in rows[:5]]
        return "\n\n".join(blocks)

    async def _cmd_decide_approval(
        self,
        runtime: WeChatRuntime,
        *,
        user_id: str,
        decision: str,
        query: str,
    ) -> str:
        assert self.store is not None
        if not self._native_approvals_enabled(runtime):
            return "当前未启用微信原生审批（enable_native_approvals=false）。"
        if not runtime.cfg.web_wake_profile or not runtime.cfg.web_wake_vm_sha256:
            return "当前账号未配置隔离 Web Profile，无法提交原生审批。"
        account = runtime.cfg.muse_account
        pending = self.store.list_pending_native_approvals(account)
        if not pending:
            refreshed, err = await self._fetch_and_sync_native_approvals(runtime)
            if refreshed is None:
                return err
            pending = refreshed
        if not pending:
            return "✅ 当前没有待处理的 Muse 原生审批。"
        if not query:
            if len(pending) > 1:
                codes = "、".join(_short_approval_code(str(r["native_approval_id"])) for r in pending[:5])
                return f"当前有 {len(pending)} 条待处理审批，请指定短码（如 /approve <短码>）：{codes}"
            target = pending[0]
        else:
            matches = _match_approval_rows(pending, query)
            if not matches:
                return f"⚠️ 未找到匹配短码 `{query}` 的待处理审批，请先发 /approvals 查看。"
            if len(matches) > 1:
                codes = "、".join(_short_approval_code(str(r["native_approval_id"])) for r in matches[:5])
                return f"⚠️ 短码 `{query}` 匹配到多条审批，请提供更长前缀：{codes}"
            target = matches[0]

        aid = str(target["native_approval_id"])
        extra_kw = (
            {"worker_python": self.cfg.web_control_python}
            if self.cfg.web_control_python
            else {}
        )
        lease_store = runtime.rt.lease_store or self.lease_store
        try:
            async with AsyncExitStack() as stack:
                if lease_store is not None:
                    await stack.enter_async_context(
                        lease_store.hold_lease(
                            f"{account}:approvals",
                            LEASE_APPROVAL_PENDING,
                            account=account,
                            channel="wechat",
                            ttl_sec=60.0,
                            wait_timeout_sec=15.0,
                            conflict_kinds=SESSION_CONFLICTING_KINDS,
                            metadata={"op": "decide_approval", "approval_id": aid},
                        )
                    )
                claimed, claim_status = self.store.claim_native_approval_decision_by_id(
                    account=account,
                    native_approval_id=aid,
                    decision=decision,
                    actor_id=f"wechat:{user_id}",
                )
                if claim_status == "payment_allow_blocked":
                    return "🚫 支付/敏感类审批禁止远程一键允许，请前往 Muse App/Web 核对，或发送 /deny 拒绝。"
                if claim_status == "expired":
                    return "⌛ 该审批已过期。"
                if claim_status != "claimed" or claimed is None:
                    return f"ℹ️ 该审批状态已变更（{claim_status}），未重复提交。"

                try:
                    res = await submit_native_approval(
                        account,
                        runtime.cfg.web_wake_profile,
                        runtime.cfg.web_wake_vm_sha256,
                        aid,
                        decision,
                        expected_request_hash=str(claimed.get("request_hash") or "") or None,
                        **extra_kw,
                    )
                except (PermissionError, FileNotFoundError) as exc:
                    self.store.rollback_native_approval_submission(
                        account,
                        aid,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                    log.warning(
                        "[%s] WeChat submit_native_approval local execution failed for %s: %s",
                        account,
                        aid[:16],
                        type(exc).__name__,
                    )
                    return (
                        f"⚠️ 本地 Web Control 执行失败（{type(exc).__name__}），审批未被提交，"
                        "请检查服务权限或 web_control_python 配置后重试。"
                    )
                except Exception as exc:
                    self.store.finalize_native_approval_decision(
                        account=account,
                        native_approval_id=aid,
                        outcome="unknown",
                        remote_status="",
                        error=f"{type(exc).__name__}: {exc}",
                    )
                    return f"⚠️ 提交审批结果未知（{type(exc).__name__}），请到 Muse App/Web 核对。"

                outcome = str(res.get("outcome") or "unknown")
                remote_status = str(res.get("remote_status") or "")
                code = str(res.get("code") or "")
                final_row = self.store.finalize_native_approval_decision(
                    account=account,
                    native_approval_id=aid,
                    outcome=outcome,
                    remote_status=remote_status,
                    error=code if outcome != "accepted" else "",
                )
        except LeaseTimeoutError:
            return "⏳ 当前账号正在处理其他审批或会话切换，请稍后重试。"

        final_state = (final_row or {}).get("state", "APPROVAL_UNKNOWN")
        if final_state == STATE_APPROVAL_CONFIRMED:
            return "✅ 已确认允许（仅此次），Muse 将继续执行。"
        if final_state == STATE_APPROVAL_DENIED:
            return "🚫 已确认拒绝。"
        if final_state == STATE_APPROVAL_EXPIRED:
            return "⌛ 该审批已在 Muse 端过期。"
        if outcome == "already_resolved":
            return "ℹ️ 该审批已在其他端处理完毕。"
        if outcome == "rejected":
            return f"⚠️ Muse 端拒绝了该审批提交（{code or 'rejected'}），请先发 /approvals 刷新。"
        return f"⚠️ 提交审批结果未知（{code or outcome}），请到 Muse App/Web 核对。"

    async def _cmd_screen(
        self,
        runtime: WeChatRuntime,
        *,
        user_id: str,
        event_id: str,
        task_arg: str | None = None,
    ) -> str:
        assert self.store is not None
        assert self.sessions is not None
        assert self.outbox is not None
        if not self._browser_screenshots_enabled(runtime):
            return "当前未启用云端浏览器截图（enable_browser_screenshots=false）。"
        if not runtime.cfg.web_wake_profile or not runtime.cfg.web_wake_vm_sha256:
            return "⚠️ 当前账号未配置隔离 Web Profile，无法获取云端浏览器截图。"
        account = runtime.cfg.muse_account
        session_id = self.sessions.resolve(runtime.cfg.name, user_id)
        turn_tag = f"screen-{int(time.time())}-{event_id[:12]}"
        extra_kw = (
            {"worker_python": self.cfg.web_control_python}
            if self.cfg.web_control_python
            else {}
        )
        lease_store = runtime.rt.lease_store or self.lease_store
        try:
            async with AsyncExitStack() as stack:
                if lease_store is not None:
                    await stack.enter_async_context(
                        lease_store.hold_lease(
                            f"{account}:browser",
                            LEASE_BROWSER_SESSION,
                            account=account,
                            channel="wechat",
                            ttl_sec=60.0,
                            wait_timeout_sec=15.0,
                            conflict_kinds=SESSION_CONFLICTING_KINDS,
                            metadata={"op": "screen", "task_id": task_arg or ""},
                        )
                    )
                artifact, meta = await capture_browser_screenshot(
                    account,
                    runtime.cfg.web_wake_profile,
                    runtime.cfg.web_wake_vm_sha256,
                    artifact_store=self.artifact_store,
                    channel="wechat",
                    turn_id=turn_tag,
                    session_id=session_id,
                    task_id=task_arg,
                    allow_default_fallback=True,
                    **extra_kw,
                )
        except LeaseTimeoutError:
            return "⏳ 当前账号已有其他实时预览或截图正在占用浏览器会话，请稍后再试。"
        except (PermissionError, FileNotFoundError) as exc:
            log.warning(
                "[%s] WeChat capture_browser_screenshot local execution failed: %s",
                account,
                type(exc).__name__,
            )
            return (
                f"⚠️ 本地 Web Control 执行失败（{type(exc).__name__}），请检查服务权限或 web_control_python 配置。"
            )
        if artifact is None:
            code = str(meta.get("code") or "unavailable")
            details = meta.get("available_task_details")
            task_lines: list[str] = []
            if isinstance(details, list) and details:
                for item in details[:5]:
                    if not isinstance(item, dict) or not item.get("task_id"):
                        continue
                    tid = str(item["task_id"])
                    tags = [t for t in (str(item.get("domain") or "").strip(), str(item.get("task_status") or "").strip()) if t]
                    suffix = f"（{' · '.join(tags)}）" if tags else ""
                    task_lines.append(f"• /screen {tid}{suffix}")
            if not task_lines:
                avail = meta.get("available_tasks") or []
                task_lines = [f"• /screen {tid}" for tid in avail[:5]]
            avail_block = "\n".join(task_lines)
            if code == "vm_sleeping":
                return "💤 Muse VM 当前处于休眠状态（/screen 默认不唤醒休眠 VM）。"
            if code == "no_active_browser_task":
                return "🌐 当前没有活跃的 Muse 云端浏览器任务画面。"
            if code == "session_task_not_found":
                return "⚠️ 当前微信会话下未找到对应的云端浏览器任务，已拒绝跨会话回退。"
            if code == "task_not_found":
                return f"⚠️ 未找到指定的浏览器任务 `{task_arg}`，已拒绝回退到其他任务。" + (f"\n当前可用任务：\n{avail_block}" if avail_block else "")
            if code == "ambiguous_browser_tasks":
                return f"🔀 当前存在多个云端浏览器任务，请显式指定任务 ID：\n{avail_block}"
            return f"⚠️ 暂未获取到云端浏览器截图（{code}）。"

        sent = await self.outbox.publish_image(
            account=account,
            destination=user_id,
            path=str(artifact.private_path),
            text="",
            turn_id=None,
            muse_msg_id=None,
            idempotency_key=f"screen:{event_id}",
        )
        if not sent:
            return "⚠️ 云端浏览器截图已抓取，但上传微信失败，请稍后重试。"
        lines = [f"🖥 Muse「{account}」云端浏览器截图（{artifact.width}×{artifact.height}）"]
        title = str(meta.get("page_title") or "").strip()
        domain = str(meta.get("domain") or "").strip()
        if title:
            lines.append(f"页面：{title[:120]}")
        if domain:
            lines.append(f"域名：{domain[:120]}")
        return "\n".join(lines)

    async def _process_batch(
        self, runtime: WeChatRuntime, items: list[dict[str, Any]]
    ) -> None:
        assert self.store is not None
        assert self.sessions is not None
        first = items[0]
        user_id = str(first["from_user_id"])
        account = runtime.cfg.muse_account
        if first.get("command"):
            response = await self._handle_command(runtime, first)
            await self._send_notice(
                runtime, user_id, response, key=f"command:{first['event_id']}"
            )
            return
        if any(item.get("too_long") for item in items):
            await self._send_notice(
                runtime,
                user_id,
                f"❌ 单条消息超过 {MAX_INBOUND_TEXT_CHARS} 字，请拆分后发送。",
                key=f"too-long:{first['event_id']}",
            )
            return
        parts: list[str] = []
        quoted_media_paths: list[str] = []
        has_user_text = False
        for item in items:
            for quoted in item.get("quoted_contexts") or ():
                if not isinstance(quoted, Mapping):
                    continue
                q_text = str(quoted.get("text") or "").strip()
                q_media = str(quoted.get("media_path") or "").strip()
                if q_media:
                    quoted_media_paths.append(q_media)
                if q_text and q_media:
                    parts.append(f"[引用消息: {q_text} (附件: {q_media})]")
                elif q_text:
                    parts.append(f"[引用消息: {q_text}]")
                elif q_media:
                    parts.append(f"[引用附件: {q_media}]")
            item_text = str(item.get("text") or "").strip()
            if item_text:
                has_user_text = True
                parts.append(item_text)
            item_voice = str(item.get("voice_text") or "").strip()
            if item_voice:
                has_user_text = True
                parts.append(f"[语音转写] {item_voice}")
        media_paths = [
            str(path)
            for item in items
            for path in item.get("media_paths", ())
            if isinstance(path, str) and path
        ]
        image_payload = _extract_image_payload(media_paths) or _extract_image_payload(
            quoted_media_paths
        )
        if media_paths:
            if image_payload is not None and not has_user_text:
                parts.append("用户发送了一张图片，请直接结合图片内容回复。")
            parts.extend(f"[用户上传的附件: {path}]" for path in media_paths)
        text = "\n".join(part for part in parts if part)
        if not text:
            if any(item.get("has_voice") for item in items) and not any(
                item.get("media_paths") for item in items
            ):
                await self._send_notice(
                    runtime,
                    user_id,
                    "收到语音消息，但微信未附带语音转写文本；请改发文字或稍后重试。",
                    key=f"voice-empty:{first['event_id']}",
                )
            elif first.get("has_media"):
                await self._send_notice(
                    runtime,
                    user_id,
                    "附件下载失败或类型不支持；请重新发送。图片、视频和文件支持下载，无转写的语音暂不支持。",
                    key=f"media:{first['event_id']}",
                )
            return
        if first.get("has_media") and not media_paths:
            await self._send_notice(
                runtime,
                user_id,
                "检测到附件下载失败或类型不支持；本次只处理文字部分。",
                key=f"media-notice:{first['event_id']}",
            )
        session_id = self.sessions.resolve(runtime.cfg.name, user_id)
        lease_store = runtime.rt.lease_store or self.lease_store
        session_key = session_resource_key(account, session_id)
        async with AsyncExitStack() as session_stack:
            await session_stack.enter_async_context(self._session_lock(account, session_id))
            await session_stack.enter_async_context(self._typing_scope(runtime, user_id))
            if lease_store is not None:
                await session_stack.enter_async_context(
                    lease_store.hold_lease(
                        session_key,
                        LEASE_SESSION,
                        account=account,
                        channel="wechat",
                        ttl_sec=DEFAULT_SESSION_LEASE_TTL_SEC,
                        wait_timeout_sec=float(runtime.cfg.wake_timeout_sec) + 300.0,
                        conflict_kinds=SESSION_CONFLICTING_KINDS,
                        metadata={"user_id": user_id, "session_id": session_id},
                    )
                )
            runtime.rt.in_flight += 1
            try:
                async with AsyncExitStack() as submit_stack:
                    if lease_store is not None:
                        await submit_stack.enter_async_context(
                            lease_store.hold_lease(
                                session_key,
                                LEASE_TURN_SUBMIT,
                                account=account,
                                channel="wechat",
                                ttl_sec=DEFAULT_TURN_SUBMIT_LEASE_TTL_SEC,
                                wait_timeout_sec=float(runtime.cfg.wake_timeout_sec) + 30.0,
                                conflict_kinds=TURN_SUBMIT_CONFLICTING_KINDS,
                                metadata={"user_id": user_id, "session_id": session_id},
                            )
                        )
                    if runtime.cfg.notify_on_wake and not runtime.rt.awake:
                        await self._send_notice(
                            runtime,
                            user_id,
                            "⏳ 正在唤醒 Muse，请稍候。",
                            key=f"wake:{first['event_id']}",
                        )
                    try:
                        await runtime.rt.ensure_awake()
                        runtime.hub.notify_awake()
                    except TimeoutError:
                        await self._send_notice(
                            runtime,
                            user_id,
                            "❌ Muse 唤醒超时；SDK 仍在重连，请稍后重新发送。",
                            key=f"wake-timeout:{first['event_id']}",
                        )
                        return
                    message_id = str(first.get("message_id") or first["event_id"])
                    existing = self.store.turn_by_external_message(
                        "wechat", account, user_id, message_id
                    )
                    if existing is not None:
                        for item in items:
                            self.store.mark_inbound_processed(
                                "wechat", account, str(item["event_id"])
                            )
                        return
                    turn_id = self.store.create_channel_turn(
                        channel="wechat",
                        account=account,
                        session_id=session_id,
                        session_key=f"wechat:{runtime.cfg.name}:{user_id}",
                        external_chat_id=user_id,
                        external_message_id=message_id,
                    )
                    for item in items:
                        self.store.mark_inbound_processed(
                            "wechat", account, str(item["event_id"])
                        )
                    assert self.outbox is not None
                    view = TurnView(session_id, channel="wechat")
                    notifier = WeChatNotifier(
                        self.outbox,
                        account=account,
                        destination=user_id,
                        turn_id=turn_id,
                        emit_status_messages=self.cfg.emit_status_messages,
                    )
                    notifier.cloud_media_handler = (
                        lambda att, _rt=runtime, _n=notifier: self._deliver_cloud_media(_rt, _n, att)
                    )
                    notifier.cloud_media_batch_handler = (
                        lambda batch, *, on_delivered, is_cancelled=None, _rt=runtime, _n=notifier: (
                            self._deliver_cloud_media_batch(
                                _rt, _n, batch, on_delivered=on_delivered, is_cancelled=is_cancelled
                            )
                        )
                    )
                    on_approval = None
                    if self._notify_approvals_enabled(runtime) or self._native_approvals_enabled(runtime):
                        async def _notify_approval(
                            rec: dict[str, Any],
                            *,
                            _notifier: WeChatNotifier = notifier,
                            _runtime: WeChatRuntime = runtime,
                            _account: str = account,
                            _turn_id: str = turn_id,
                            _session_id: str = session_id,
                        ) -> None:
                            assert self.store is not None
                            aid = str(rec.get("approval_id") or "").strip()
                            rhash = str(rec.get("request_hash") or "").strip()
                            summary = format_approval_notice(rec, account=_account)
                            if aid and rhash:
                                exp_ms = rec.get("expires_at_ms")
                                exp_sec = (
                                    (float(exp_ms) / 1000.0)
                                    if isinstance(exp_ms, (int, float)) and exp_ms > 0
                                    else None
                                )
                                try:
                                    # Persist to shared SQLite ledger so Telegram can auto-push
                                    # a cross-channel inline card AND WeChat /approve can CAS-claim it.
                                    self.store.upsert_native_approval(
                                        account=_account,
                                        native_approval_id=aid,
                                        request_hash=rhash,
                                        sanitized_summary=summary,
                                        channel="wechat",
                                        turn_id=_turn_id,
                                        session_id=_session_id,
                                        expires_at=exp_sec,
                                        is_sensitive_payment=bool(rec.get("is_sensitive_payment")),
                                        rotate_token=False,
                                    )
                                except Exception:
                                    log.warning("[%s] could not persist WeChat native approval %s", _account, aid[:16], exc_info=True)
                            notice_text = self._format_wechat_approval_prompt(_runtime, rec)
                            await _notifier.publish(
                                notice_text,
                                first=False,
                                message_id=f"approval:{aid}",
                            )
                        on_approval = _notify_approval
                    driver = TurnDriver(
                        account=account,
                        turn_id=turn_id,
                        session_id=session_id,
                        socket_path=runtime.cfg.socket_path,
                        store=self.store,
                        hub=runtime.hub,
                        view=view,
                        notifier=notifier,
                        channel="wechat",
                        on_approval=on_approval,
                        lease_store=lease_store,
                    )
                    try:
                        if image_payload is not None:
                            try:
                                ok, detail = await driver.submit(text, image=image_payload)
                            except TypeError:
                                ok, detail = await driver.submit(text)
                        else:
                            ok, detail = await driver.submit(text)
                    except BaseException:
                        if hasattr(driver, "close_tracking"):
                            await driver.close_tracking()
                        raise
                if ok:
                    try:
                        await driver.run()
                    finally:
                        if hasattr(driver, "close_tracking"):
                            await driver.close_tracking()
                else:
                    if hasattr(driver, "close_tracking"):
                        await driver.close_tracking()
                    await notifier.publish(
                        f"❌ 消息未能提交到 Muse：{detail}", first=True
                    )
            finally:
                runtime.rt.in_flight -= 1
                runtime.rt.last_active_at = time.monotonic()

    async def _resume_turn(
        self,
        runtime: WeChatRuntime,
        row: dict[str, Any],
        driver: TurnDriver | None = None,
    ) -> None:
        assert self.store is not None
        assert self.outbox is not None
        account = runtime.cfg.muse_account
        session_id = row.get("session_id")
        lease_store = runtime.rt.lease_store or self.lease_store
        session_key = session_resource_key(account, session_id)
        async with AsyncExitStack() as stack:
            if session_id:
                await stack.enter_async_context(self._session_lock(account, str(session_id)))
            if lease_store is not None:
                await stack.enter_async_context(
                    lease_store.hold_lease(
                        session_key,
                        LEASE_SESSION,
                        account=account,
                        channel="wechat",
                        ttl_sec=DEFAULT_SESSION_LEASE_TTL_SEC,
                        wait_timeout_sec=float(runtime.cfg.wake_timeout_sec) + 300.0,
                        conflict_kinds=SESSION_CONFLICTING_KINDS,
                        metadata={"turn_id": row["turn_id"], "resumed": True},
                    )
                )
            runtime.rt.in_flight += 1
            try:
                if not self.store.recover_turn_status(row, "resumed"):
                    return
                if driver is None:
                    destination = str(row.get("external_chat_id") or "")
                    if not destination:
                        return
                    resumed_notifier = WeChatNotifier(
                        self.outbox,
                        account=account,
                        destination=destination,
                        turn_id=row["turn_id"],
                        emit_status_messages=self.cfg.emit_status_messages,
                    )
                    resumed_notifier.cloud_media_handler = (
                        lambda att, _rt=runtime, _n=resumed_notifier: self._deliver_cloud_media(_rt, _n, att)
                    )
                    resumed_notifier.cloud_media_batch_handler = (
                        lambda batch, *, on_delivered, is_cancelled=None, _rt=runtime, _n=resumed_notifier: (
                            self._deliver_cloud_media_batch(
                                _rt, _n, batch, on_delivered=on_delivered, is_cancelled=is_cancelled
                            )
                        )
                    )
                    resumed_on_approval = None
                    if self.cfg.notify_native_approvals:
                        async def _notify_resumed_approval(
                            rec: dict[str, Any],
                            *,
                            _notifier: WeChatNotifier = resumed_notifier,
                            _account: str = account,
                        ) -> None:
                            await _notifier.publish(
                                format_approval_notice(rec, account=_account),
                                first=False,
                                message_id=f"approval:{rec.get('approval_id', '')}",
                            )
                        resumed_on_approval = _notify_resumed_approval
                    driver = TurnDriver(
                        account=account,
                        turn_id=row["turn_id"],
                        session_id=session_id,
                        socket_path=runtime.cfg.socket_path,
                        store=self.store,
                        hub=runtime.hub,
                        view=TurnView(session_id, channel="wechat"),
                        notifier=resumed_notifier,
                        channel="wechat",
                        on_approval=resumed_on_approval,
                        lease_store=lease_store,
                    )
                await driver.resume()
                await driver.run()
            finally:
                runtime.rt.in_flight -= 1
                runtime.rt.last_active_at = time.monotonic()

    async def _idle_watchdog(self) -> None:
        """Auto-sleep WeChat-woken Muse units after idle_timeout_sec via shared lease gate."""
        last_maintenance = 0.0
        while not self.stop_event.is_set():
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=60.0)
                return
            except TimeoutError:
                pass
            now = time.monotonic()
            wall_now = time.time()
            assert self.store is not None
            if now - last_maintenance >= 300.0:
                last_maintenance = now
                try:
                    await asyncio.to_thread(self.store.run_maintenance, force=False)
                except Exception:
                    log.debug("WeChat ledger maintenance error (ignored)", exc_info=True)
                if self.alert_store is not None:
                    try:
                        await asyncio.to_thread(self.alert_store.prune_old)
                    except Exception:
                        log.debug("WeChat alert store prune error (ignored)", exc_info=True)
            for runtime in self.runtimes.values():
                try:
                    rt = runtime.rt
                    try:
                        await runtime.hub.prune_idle(idle_sec=float(rt.cfg.idle_timeout_sec))
                    except Exception:
                        log.debug("[%s] idle subscription prune failed", runtime.cfg.name, exc_info=True)
                    if rt.in_flight > 0:
                        continue
                    if self.store.count_open(rt.cfg.name) > 0:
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
                    # Compute shared idle across both channels (Telegram + WeChat)
                    # using MAX(updated_at) from the shared SQLite turns table so
                    # WeChat never sleeps a VM that Telegram is actively conversing with.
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
                            await rt.sleep_now(
                                reason=f"wechat idle {int(effective_idle)}s >= {rt.cfg.idle_timeout_sec}s"
                            )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("[%s] WeChat idle watchdog iteration failed", runtime.cfg.name)

    async def run(self) -> None:
        self.initialize()
        assert self.outbox is not None
        for runtime in self.runtimes.values():
            try:
                if await runtime.rt.is_service_active():
                    runtime.rt.awake = True
                    runtime.rt.last_active_at = time.monotonic()
            except Exception:
                pass
        self._outbox_task = asyncio.create_task(self.outbox.run())
        self._pending_task = asyncio.create_task(self._sweep_pending())
        self._inbox_task = asyncio.create_task(self._cleanup_inbox())
        self._idle_task = asyncio.create_task(self._idle_watchdog())
        await self._recover()
        for runtime in self.runtimes.values():
            runtime.poll_task = asyncio.create_task(self._poll(runtime))
        try:
            await self.stop_event.wait()
        finally:
            await self.shutdown()

    async def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.stop_event.set()
        poll_tasks = [runtime.poll_task for runtime in self.runtimes.values() if runtime.poll_task]
        for task in poll_tasks:
            task.cancel()
        for runtime in self.runtimes.values():
            await runtime.merger.close()
        if self.outbox is not None:
            self.outbox.close()
        if self._outbox_task is not None:
            self._outbox_task.cancel()
        for task in (self._pending_task, self._inbox_task, self._idle_task):
            if task is not None:
                task.cancel()
        tasks = [task for task in self._tasks if not task.done()]
        alert_tasks = [task for task in self._alert_tasks if not task.done()]
        for task in (*tasks, *alert_tasks):
            task.cancel()
        if tasks or alert_tasks:
            await asyncio.gather(*tasks, *alert_tasks, return_exceptions=True)
        for runtime in self.runtimes.values():
            await runtime.hub.shutdown()
            await runtime.client.aclose()
        if poll_tasks:
            await asyncio.gather(*poll_tasks, return_exceptions=True)
        if self._outbox_task is not None:
            await asyncio.gather(self._outbox_task, return_exceptions=True)
        for task in (self._pending_task, self._inbox_task, self._idle_task):
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
        if self.store is not None:
            self.store.close()
        if self.lease_store is not None:
            self.lease_store.close()
        if self.alert_store is not None:
            self.alert_store.close()


def _install_signal_handlers(stop_event: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(signum, stop_event.set)
        except (NotImplementedError, RuntimeError):
            continue


def _run_readonly_check(cfg: WeChatGatewayConfig) -> int:
    """Strictly read-only ``--check``: validate config, credentials, and ledger without writes."""
    cred_root = Path(cfg.credential_dir)
    if cred_root.is_symlink():
        raise SecurityError("refusing symlink for WeChat credential_dir")

    seen_tokens: set[str] = set()
    seen_bot_ids: set[str] = set()
    tokens: list[str] = []
    for account in cfg.accounts:
        acct_dir = cred_root / account.name
        if acct_dir.is_symlink():
            raise SecurityError(f"refusing symlink for WeChat account credential dir: {account.name}")
        raw = read_private_json(acct_dir / "credentials.json")
        if raw is None:
            raise FileNotFoundError(
                f"WeChat account {account.name} has no credentials; run the login CLI first"
            )
        if not isinstance(raw, Mapping):
            raise ValueError(f"WeChat account {account.name} credential file must contain an object")
        credentials = Credentials.from_dict(raw)
        if credentials.token in seen_tokens:
            raise ValueError(
                f"WeChat account {account.name} has duplicate WeChat credentials (token)"
            )
        if credentials.bot_id in seen_bot_ids:
            raise ValueError(
                f"WeChat account {account.name} has duplicate WeChat credentials (bot_id)"
            )
        seen_tokens.add(credentials.token)
        seen_bot_ids.add(credentials.bot_id)
        tokens.append(credentials.token)

    if cfg.alert_webhook_url:
        tokens.append(cfg.alert_webhook_url)
    redactor = RedactingFilter(tokens)
    for handler in logging.getLogger().handlers:
        handler.addFilter(redactor)

    db_path = Path(cfg.turn_db).resolve()
    healthy = True
    integrity: list[str] = []
    inbound_counts: dict[str, dict[str, int]] = {}
    outbound_counts: dict[str, dict[str, int]] = {}
    if db_path.exists():
        # Strictly read-only SQLite URI: never create, mutate, migrate, chmod, or touch WAL/SHM.
        conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
        try:
            integrity = [str(r[0]) for r in conn.execute("PRAGMA integrity_check").fetchall()]
            healthy = integrity == ["ok"]
            tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            for account in cfg.accounts:
                inb: dict[str, int] = {}
                if "inbound_events" in tables:
                    for status, cnt in conn.execute(
                        "SELECT status, COUNT(*) FROM inbound_events"
                        " WHERE channel=? AND account=? GROUP BY status",
                        ("wechat", account.muse_account),
                    ).fetchall():
                        inb[str(status)] = int(cnt)
                outb: dict[str, int] = {}
                if "outbound_deliveries" in tables:
                    for status, cnt in conn.execute(
                        "SELECT status, COUNT(*) FROM outbound_deliveries"
                        " WHERE channel=? AND account=? GROUP BY status",
                        ("wechat", account.muse_account),
                    ).fetchall():
                        outb[str(status)] = int(cnt)
                inbound_counts[account.name] = inb
                outbound_counts[account.name] = outb
        finally:
            conn.close()
    else:
        parent = db_path.parent
        healthy = parent.exists() and os.access(parent, os.W_OK)
        integrity = ["not_created"] if healthy else ["unwritable_parent"]

    for account in cfg.accounts:
        health = {
            "inbound": inbound_counts.get(account.name, {}),
            "integrity": integrity,
            "outbound": outbound_counts.get(account.name, {}),
        }
        print(f"OK {account.name} -> {account.muse_account} (owner-only by default)")
        print(f"LEDGER {account.name} {json.dumps(health, sort_keys=True)}")
    return 0 if healthy else 1


async def _run(args: argparse.Namespace) -> int:
    cfg = load_wechat_config(args.config)
    if args.check:
        return _run_readonly_check(cfg)
    service = WeChatService(cfg)
    service.initialize()
    secrets = [runtime.credentials.token for runtime in service.runtimes.values()]
    if cfg.alert_webhook_url:
        secrets.append(cfg.alert_webhook_url)
    redactor = RedactingFilter(secrets)
    for handler in logging.getLogger().handlers:
        handler.addFilter(redactor)
    _install_signal_handlers(service.stop_event)
    await service.run()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="WeChat iLink Muse Bridge")
    parser.add_argument("--config", required=True)
    parser.add_argument("--check", action="store_true", help="validate config, credentials, and ledger")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        logging.getLogger(__name__).error("service startup failed: %s", type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
