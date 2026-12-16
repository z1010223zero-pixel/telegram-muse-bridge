"""Headless WeChat iLink channel service over the shared Muse ledger."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import signal
import stat
import sys
import time
from collections import deque
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gadget-gateway"))
    import _direct  # noqa: F401
    __package__ = "wechat_bridge"

import httpx

from channel_models import InboundEventStatus
from muse_delivery import SubscriptionHub, TaskStore, TurnView, submit_outcome
from muse_native_approvals import format_approval_notice
from muse_turn_driver import TurnDriver
from runtime_lease import (
    DEFAULT_SESSION_LEASE_TTL_SEC,
    DEFAULT_TURN_SUBMIT_LEASE_TTL_SEC,
    LEASE_SESSION,
    LEASE_TURN_SUBMIT,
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
from .media import DEFAULT_CDN_BASE_URL, MediaError, WeChatMediaManager
from .models import Credentials, ILinkError, ILinkMessage
from .notifier import OutboundDeliveryManager, WeChatNotifier
from .security import CredentialStore, RedactingFilter, ensure_private_directory
from .service_config import WeChatAccountConfig, WeChatGatewayConfig, load_wechat_config
from .sessions import SessionLimitError, WeChatSessionStore
from .sync_store import SyncStore

log = logging.getLogger(__name__)
MAX_INBOUND_TEXT_CHARS = 60_000
MAX_BATCH_TASKS = 64
PENDING_SWEEP_SECONDS = 0.5
INBOX_CLEANUP_SECONDS = 300.0
POLL_ERROR_BACKOFF_SECONDS = 5.0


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
    poll_task: asyncio.Task | None = None


class WeChatService:
    def __init__(
        self,
        cfg: WeChatGatewayConfig,
        *,
        transports: Mapping[str, httpx.AsyncBaseTransport] | None = None,
    ) -> None:
        self.cfg = cfg
        self.transports = dict(transports or {})
        self.stop_event = asyncio.Event()
        self.store: TaskStore | None = None
        self.lease_store: RuntimeLeaseStore | None = None
        self.sessions: WeChatSessionStore | None = None
        self.context_tokens: ContextTokenStore | None = None
        self.outbox: OutboundDeliveryManager | None = None
        self.runtimes: dict[str, WeChatRuntime] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task] = set()
        self._outbox_task: asyncio.Task | None = None
        self._inbox_task: asyncio.Task | None = None
        self._pending_task: asyncio.Task | None = None
        self._scheduled_events: set[tuple[str, str]] = set()
        self._recovery_queue: deque[tuple[WeChatRuntime, dict[str, Any]]] = deque()
        self._initialized = False
        self._closed = False

    def initialize(self) -> None:
        if self._initialized:
            return
        self.store = TaskStore(self.cfg.turn_db)
        self.lease_store = RuntimeLeaseStore(
            default_lease_db_path(self.cfg.turn_db), turn_db_path=self.cfg.turn_db
        )
        self.sessions = WeChatSessionStore(self.cfg.state_file)
        state_dir = Path(self.cfg.state_file).parent
        self.context_tokens = ContextTokenStore(state_dir)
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
            hub = SubscriptionHub(
                account=account.muse_account,
                socket_path=account.socket_path,
                store=self.store,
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
                    allowed_upload_roots=(Path(self.cfg.inbox_dir) / account.name,),
                    account_quota_bytes=self.cfg.inbox_account_quota_bytes,
                    global_quota_bytes=self.cfg.inbox_global_quota_bytes,
                    quota_root=Path(self.cfg.inbox_dir),
                    inbox_group=self.cfg.inbox_group,
                ),
                credential_store=credential_store,
                sync_store=SyncStore(state_dir / "sync" / account.name),
                rt=runtime,
                hub=hub,
                merger=BurstMerger(self.cfg.burst_window_sec),
            )
        self.outbox = OutboundDeliveryManager(
            store=self.store,
            clients={name: runtime.client for name, runtime in self.runtimes.items()},
            context_tokens=self.context_tokens,
            context_accounts={name: runtime.cfg.name for name, runtime in self.runtimes.items()},
            media_managers={name: runtime.media for name, runtime in self.runtimes.items()},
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
            self._drain_recovery()
            for runtime in self.runtimes.values():
                capacity = MAX_BATCH_TASKS - len(self._tasks)
                if capacity < 1:
                    break
                rows = self.store.pending_inbound_events(
                    limit=capacity, channel="wechat", account=runtime.cfg.muse_account
                )
                for row in rows:
                    try:
                        payload = json.loads(row["payload_json"])
                    except (TypeError, ValueError):
                        self.store.mark_inbound_failed(
                            "wechat", runtime.cfg.muse_account, row["external_event_id"]
                        )
                        continue
                    if isinstance(payload, dict) and payload.get("from_user_id"):
                        self._schedule_batch(runtime, payload)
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
                    if account_dir.is_symlink():
                        continue
                    directory = ensure_private_directory(account_dir)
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
            "has_media": any(item.type != 1 for item in message.item_list),
            "media_paths": list(media_paths),
            "too_long": len(text) > MAX_INBOUND_TEXT_CHARS,
            "command": text.startswith("/"),
        }
        assert self.store is not None
        authorized = self._authorized(runtime, user_id)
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
                for message in result.msgs:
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
                                if item.type == 1:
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
                    log.error("[%s] iLink session expired; QR login is required", runtime.cfg.name)
                else:
                    log.warning("[%s] iLink poll failed (%s)", runtime.cfg.name, exc.kind)
            except Exception:
                log.exception("[%s] iLink poll iteration failed", runtime.cfg.name)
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
        return "可用命令：/status、/new、/sessions、/use <n>、/rename <n> <名称>、/sleep、/main"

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
        texts = [str(item.get("text") or "").strip() for item in items]
        media_paths = [
            str(path)
            for item in items
            for path in item.get("media_paths", ())
            if isinstance(path, str) and path
        ]
        if media_paths:
            texts.extend(f"[用户上传的附件: {path}]" for path in media_paths)
        text = "\n".join(part for part in texts if part)
        if not text:
            if first.get("has_media"):
                await self._send_notice(
                    runtime,
                    user_id,
                    "附件下载失败或类型不支持；请重新发送。图片、视频和文件支持下载，语音暂不支持。",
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
                        self.outbox, account=account, destination=user_id, turn_id=turn_id
                    )
                    on_approval = None
                    if self.cfg.notify_native_approvals:
                        async def _notify_approval(
                            rec: dict[str, Any],
                            *,
                            _notifier: WeChatNotifier = notifier,
                            _account: str = account,
                        ) -> None:
                            await _notifier.publish(
                                format_approval_notice(rec, account=_account),
                                first=False,
                                message_id=f"approval:{rec.get('approval_id', '')}",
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
                    ok, detail = await driver.submit(text)
                if ok:
                    await driver.run()
                else:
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

    async def _recover(self) -> None:
        assert self.store is not None
        for runtime in self.runtimes.values():
            self.store.reset_inbound_processing(
                channel="wechat", account=runtime.cfg.muse_account
            )
        for row in self.store.open_turns(channel="wechat"):
            if row.get("channel") != "wechat":
                continue
            runtime = self.runtimes.get(row["account"])
            if runtime is None:
                continue
            outcome = submit_outcome(row.get("submit_state"), row.get("status"))
            if outcome == "acked":
                self._recovery_queue.append((runtime, row))
            elif outcome == "rejected":
                self.store.recover_turn_status(row, "failed")
            else:
                self.store.recover_turn_status(row, "unknown")
                destination = row.get("external_chat_id")
                if destination:
                    await self._send_notice(
                        runtime,
                        str(destination),
                        "⚠️ 服务重启时上一条消息尚未确认送达 Muse，可能已经丢失，请重新发送。",
                        key=f"unknown:{row['turn_id']}",
                        turn_id=row["turn_id"],
                    )
        self._drain_recovery()
        for runtime in self.runtimes.values():
            for row in self.store.pending_inbound_events(
                limit=1000, channel="wechat", account=runtime.cfg.muse_account
            ):
                try:
                    payload = json.loads(row["payload_json"])
                except (TypeError, ValueError):
                    self.store.mark_inbound_failed(
                        "wechat", runtime.cfg.muse_account, row["external_event_id"]
                    )
                    continue
                if isinstance(payload, dict) and payload.get("from_user_id"):
                    self._schedule_batch(runtime, payload)
        await self._redeliver_finished()

    async def _redeliver_finished(self) -> None:
        assert self.store is not None
        assert self.outbox is not None
        for row in self.store.undelivered_channel_replies("wechat"):
            runtime = self.runtimes.get(row["account"])
            destination = row.get("external_chat_id")
            if runtime is None or not destination:
                continue
            full = row.get("text") or ""
            prefix = row.get("sent_prefix") or ""
            text = full[len(prefix):].strip() if full.startswith(prefix) else full.strip()
            notifier = WeChatNotifier(
                self.outbox,
                account=row["account"],
                destination=str(destination),
                turn_id=row["turn_id"],
            )
            if not text:
                if row.get("done"):
                    self.store.note_delivered(
                        row["account"], row["muse_msg_id"], row["turn_id"], channel="wechat"
                    )
                continue
            delivered = await notifier.publish(text, first=True, message_id=row["muse_msg_id"])
            if delivered is False:
                continue
            if row.get("done"):
                self.store.note_delivered(
                    row["account"], row["muse_msg_id"], row["turn_id"], channel="wechat"
                )
            else:
                self.store.note_partial_sent(
                    row["account"], row["muse_msg_id"], full, channel="wechat"
                )

    async def run(self) -> None:
        self.initialize()
        assert self.outbox is not None
        self._outbox_task = asyncio.create_task(self.outbox.run())
        self._pending_task = asyncio.create_task(self._sweep_pending())
        self._inbox_task = asyncio.create_task(self._cleanup_inbox())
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
        for task in (self._pending_task, self._inbox_task):
            if task is not None:
                task.cancel()
        tasks = [task for task in self._tasks if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for runtime in self.runtimes.values():
            await runtime.hub.shutdown()
            await runtime.client.aclose()
        if poll_tasks:
            await asyncio.gather(*poll_tasks, return_exceptions=True)
        if self._outbox_task is not None:
            await asyncio.gather(self._outbox_task, return_exceptions=True)
        for task in (self._pending_task, self._inbox_task):
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
        if self.store is not None:
            self.store.close()
        if self.lease_store is not None:
            self.lease_store.close()


def _install_signal_handlers(stop_event: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(signum, stop_event.set)
        except (NotImplementedError, RuntimeError):
            continue


async def _run(args: argparse.Namespace) -> int:
    cfg = load_wechat_config(args.config)
    service = WeChatService(cfg)
    service.initialize()
    redactor = RedactingFilter(
        runtime.credentials.token for runtime in service.runtimes.values()
    )
    for handler in logging.getLogger().handlers:
        handler.addFilter(redactor)
    if args.check:
        healthy = True
        assert service.store is not None
        for name, runtime in service.runtimes.items():
            health = service.store.database_health(
                channel="wechat", account=runtime.cfg.muse_account
            )
            healthy = healthy and health["integrity"] == ["ok"]
            print(f"OK {runtime.cfg.name} -> {name} (owner-only by default)")
            print(f"LEDGER {runtime.cfg.name} {json.dumps(health, sort_keys=True)}")
        await service.shutdown()
        return 0 if healthy else 1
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
