"""Durable WeChat text delivery and TurnDriver notifier."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
from typing import Any, Awaitable, Callable, Iterable, Mapping

from channel_models import DeliveryStatus
from muse_delivery import MediaAttachment, TaskStore, format_media_fallback_notice

from .context_store import ContextTokenStore
from .ilink_client import ILinkClient
from .media import MediaError, WeChatMediaManager, validate_upload_path
from .models import SendStatus

log = logging.getLogger(__name__)
MAX_TEXT_CHUNK_CHARS = 3500
OUTBOX_POLL_SECONDS = 2.0


def split_wechat_text(text: str, limit: int = MAX_TEXT_CHUNK_CHARS) -> list[str]:
    if not isinstance(text, str) or not text:
        return []
    if limit < 1:
        raise ValueError("chunk limit must be positive")
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        split_at = remaining.rfind("\n", 0, limit + 1)
        if split_at < limit // 2:
            split_at = limit
        chunk = remaining[:split_at]
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_at:]
        if remaining.startswith("\n"):
            remaining = remaining[1:]
    if remaining:
        chunks.append(remaining)
    return chunks


def _stable_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]


class OutboundDeliveryManager:
    def __init__(
        self,
        *,
        store: TaskStore,
        clients: Mapping[str, ILinkClient],
        context_tokens: ContextTokenStore,
        context_accounts: Mapping[str, str],
        media_managers: Mapping[str, WeChatMediaManager] | None = None,
        allowed_upload_roots: Mapping[str, Iterable[str | os.PathLike[str]]] | None = None,
        can_deliver: Callable[[str, str], bool] | None = None,
        on_delivered: Callable[[str, str, str, str, str], None] | None = None,
    ) -> None:
        self.store = store
        self.clients = dict(clients)
        self.context_tokens = context_tokens
        self.context_accounts = dict(context_accounts)
        self.media_managers = dict(media_managers or {})
        self.allowed_upload_roots = {
            key: tuple(roots) for key, roots in (allowed_upload_roots or {}).items()
        }
        self.on_delivered = on_delivered
        self.can_deliver = can_deliver
        self._locks = tuple(asyncio.Lock() for _ in range(64))
        self._closed = asyncio.Event()
        self._session_backoff_until: dict[str, float] = {}
        self._session_backoff_step: dict[str, int] = {}

    _SESSION_BACKOFF_LADDER: tuple[float, ...] = (10.0, 30.0, 60.0, 120.0, 300.0)

    def notify_session_recovered(self, account: str) -> None:
        """Clear -14 retry cooldown immediately when getUpdates or send succeeds."""
        self._session_backoff_until.pop(account, None)
        self._session_backoff_step.pop(account, None)

    async def publish(
        self,
        *,
        account: str,
        destination: str,
        text: str,
        turn_id: str | None,
        muse_msg_id: str | None,
        idempotency_key: str,
    ) -> bool:
        chunks = split_wechat_text(text)
        if not chunks:
            return True
        for index, chunk in enumerate(chunks):
            chunk_key = f"{idempotency_key}:{index}:{_stable_hash(chunk)}"
            self.store.record_outbound_delivery(
                channel="wechat",
                account=account,
                destination=destination,
                muse_msg_id=muse_msg_id,
                turn_id=turn_id,
                idempotency_key=chunk_key,
                chunk_index=index,
                payload_text=chunk,
            )
            row = self.store.get_outbound_delivery(
                "wechat", account, destination, chunk_key, index
            )
            if row is None or not await self.attempt(row):
                # If chunk stalled on recoverable pending_refresh, enqueue remaining chunks
                # as pending_refresh so they are delivered in order once the token refreshes.
                # For uncertain/rejected, stop immediately so later chunks never send out of order.
                latest = self.store.get_outbound_delivery(
                    "wechat", account, destination, chunk_key, index
                )
                if latest is not None and latest.get("status") == DeliveryStatus.PENDING_REFRESH.value:
                    for rem_idx in range(index + 1, len(chunks)):
                        rem_chunk = chunks[rem_idx]
                        rem_key = f"{idempotency_key}:{rem_idx}:{_stable_hash(rem_chunk)}"
                        self.store.record_outbound_delivery(
                            channel="wechat",
                            account=account,
                            destination=destination,
                            muse_msg_id=muse_msg_id,
                            turn_id=turn_id,
                            idempotency_key=rem_key,
                            chunk_index=rem_idx,
                            status=DeliveryStatus.PENDING_REFRESH,
                            last_error="waiting for earlier chunk refresh",
                            payload_text=rem_chunk,
                        )
                return False
        return True

    def _allowed_roots_for(self, account: str) -> tuple[str | os.PathLike[str], ...]:
        if account in self.allowed_upload_roots:
            return self.allowed_upload_roots[account]
        manager = self.media_managers.get(account)
        if manager is not None:
            return tuple(getattr(manager, "allowed_upload_roots", ()) or ())
        return ()

    async def _publish_media(
        self,
        *,
        kind: str,
        account: str,
        destination: str,
        path: str,
        text: str = "",
        turn_id: str | None,
        muse_msg_id: str | None,
        idempotency_key: str,
    ) -> bool:
        from pathlib import Path

        _, _, real_candidate = validate_upload_path(path, self._allowed_roots_for(account))
        media_path = str(real_candidate)
        self.store.record_outbound_delivery(
            channel="wechat",
            account=account,
            destination=destination,
            muse_msg_id=muse_msg_id,
            turn_id=turn_id,
            idempotency_key=idempotency_key,
            payload_text=text,
            payload_kind=kind,
            media_path=media_path,
            media_name=Path(media_path).name,
        )
        row = self.store.get_outbound_delivery(
            "wechat", account, destination, idempotency_key
        )
        if row is not None:
            return await self.attempt(row)
        return False

    async def publish_file(
        self,
        *,
        account: str,
        destination: str,
        path: str,
        text: str = "",
        turn_id: str | None,
        muse_msg_id: str | None,
        idempotency_key: str,
    ) -> bool:
        return await self._publish_media(
            kind="file",
            account=account,
            destination=destination,
            path=path,
            text=text,
            turn_id=turn_id,
            muse_msg_id=muse_msg_id,
            idempotency_key=idempotency_key,
        )

    async def publish_image(
        self,
        *,
        account: str,
        destination: str,
        path: str,
        text: str = "",
        turn_id: str | None,
        muse_msg_id: str | None,
        idempotency_key: str,
    ) -> bool:
        return await self._publish_media(
            kind="image",
            account=account,
            destination=destination,
            path=path,
            text=text,
            turn_id=turn_id,
            muse_msg_id=muse_msg_id,
            idempotency_key=idempotency_key,
        )

    async def publish_video(
        self,
        *,
        account: str,
        destination: str,
        path: str,
        text: str = "",
        turn_id: str | None,
        muse_msg_id: str | None,
        idempotency_key: str,
    ) -> bool:
        return await self._publish_media(
            kind="video",
            account=account,
            destination=destination,
            path=path,
            text=text,
            turn_id=turn_id,
            muse_msg_id=muse_msg_id,
            idempotency_key=idempotency_key,
        )

    def _lock_for(self, row: Mapping[str, object]) -> asyncio.Lock:
        key = (
            str(row["channel"]), str(row["account"]), str(row["destination"]),
            str(row["idempotency_key"]), int(row["chunk_index"]),
        )
        return self._locks[hash(key) % len(self._locks)]

    async def attempt(self, row: Mapping[str, object]) -> bool:
        status = str(row["status"])
        if status not in ("pending", "pending_refresh"):
            return status == "delivered"
        async with self._lock_for(row):
            current = self.store.get_outbound_delivery(
                str(row["channel"]), str(row["account"]), str(row["destination"]),
                str(row["idempotency_key"]), int(row["chunk_index"]),
            )
            if current is None or current["status"] not in ("pending", "pending_refresh"):
                return current is not None and current["status"] == "delivered"
            account = str(current["account"])
            destination = str(current["destination"])
            client = self.clients.get(account)
            context_account = self.context_accounts.get(account)
            if client is None or context_account is None:
                return False
            if self.can_deliver is not None and not self.can_deliver(account, destination):
                self.store.update_outbound_delivery(
                    "wechat", account, destination, str(current["idempotency_key"]),
                    int(current["chunk_index"]), status=DeliveryStatus.REJECTED,
                    last_error="recipient no longer authorized",
                )
                return False
            record = self.context_tokens.get(context_account, destination)
            if record is None or record.invalid:
                if (
                    current["status"] == "pending_refresh"
                    and current["last_error"] == "context token unavailable"
                ):
                    return False
                self.store.update_outbound_delivery(
                    "wechat", account, destination, str(current["idempotency_key"]),
                    int(current["chunk_index"]), status=DeliveryStatus.PENDING_REFRESH,
                    last_error="context token unavailable",
                )
                return False
            attempts = int(current["attempts"]) + 1
            client_id = "wm-" + hashlib.sha256(
                f"{account}\0{destination}\0{current['idempotency_key']}"
                f"\0{current['chunk_index']}".encode("utf-8")
            ).hexdigest()[:32]
            try:
                if current["payload_kind"] in ("file", "image", "video"):
                    manager = self.media_managers.get(account)
                    if manager is None:
                        self.store.update_outbound_delivery(
                            "wechat", account, destination, str(current["idempotency_key"]),
                            int(current["chunk_index"]), status=DeliveryStatus.UNCERTAIN,
                            attempts=attempts, last_error="media adapter unavailable",
                        )
                        return False
                    sender = (
                        manager.send_image
                        if current["payload_kind"] == "image"
                        else manager.send_video
                        if current["payload_kind"] == "video"
                        else manager.send_file
                    )
                    result = await sender(
                        destination,
                        str(current["media_path"]),
                        str(current["payload_text"]),
                        context_token=record.token,
                        client_id=client_id,
                        abort_signal=self._closed,
                    )
                else:
                    result = await client.send_text(
                        destination,
                        str(current["payload_text"]),
                        context_token=record.token,
                        client_id=client_id,
                        abort_signal=self._closed,
                    )
            except asyncio.CancelledError:
                raise
            except MediaError as exc:
                status = (
                    DeliveryStatus.REJECTED
                    if exc.kind == "security"
                    else DeliveryStatus.UNCERTAIN
                )
                self.store.update_outbound_delivery(
                    "wechat", account, destination, str(current["idempotency_key"]),
                    int(current["chunk_index"]), status=status,
                    attempts=attempts, last_error="media send failed",
                )
                return False
            except Exception:
                self.store.update_outbound_delivery(
                    "wechat", account, destination, str(current["idempotency_key"]),
                    int(current["chunk_index"]), status=DeliveryStatus.UNCERTAIN,
                    attempts=attempts, last_error="send failed",
                )
                return False

            self._apply_result(account, context_account, destination, current, result, attempts)
            return result.status == SendStatus.DELIVERED

    def _apply_result(
        self,
        account: str,
        context_account: str,
        destination: str,
        current: Mapping[str, object],
        result: Any,
        attempts: int,
    ) -> None:
        if result.status == SendStatus.DELIVERED:
            self.notify_session_recovered(account)
            self.store.update_outbound_delivery(
                "wechat", account, destination, str(current["idempotency_key"]),
                int(current["chunk_index"]), status=DeliveryStatus.DELIVERED,
                attempts=attempts, last_error="",
                receipt_id=result.message_id or result.client_id,
            )
            if self.on_delivered is not None and result.message_id:
                try:
                    self.on_delivered(
                        context_account,
                        destination,
                        str(result.message_id),
                        str(current.get("payload_text") or ""),
                        str(current.get("payload_kind") or "text"),
                    )
                except Exception:
                    log.debug("on_delivered callback failed", exc_info=True)
        elif result.status == SendStatus.PENDING_REFRESH:
            self.context_tokens.mark_invalid(context_account, destination)
            self.store.update_outbound_delivery(
                "wechat", account, destination, str(current["idempotency_key"]),
                int(current["chunk_index"]), status=DeliveryStatus.PENDING_REFRESH,
                attempts=attempts, last_error="context token refresh required",
            )
        elif result.status == SendStatus.SESSION_EXPIRED:
            # Preserve the reply across the -14 grace window / QR re-login instead of
            # permanently discarding it as REJECTED, and apply exponential retry cooldown
            # so outbox sweeps do not hammer iLink every 2s while expired.
            step = self._session_backoff_step.get(account, 0)
            delay = self._SESSION_BACKOFF_LADDER[
                min(step, len(self._SESSION_BACKOFF_LADDER) - 1)
            ]
            self._session_backoff_step[account] = step + 1
            self._session_backoff_until[account] = time.monotonic() + delay
            self.store.update_outbound_delivery(
                "wechat", account, destination, str(current["idempotency_key"]),
                int(current["chunk_index"]), status=DeliveryStatus.PENDING_REFRESH,
                attempts=attempts, last_error="session expired (-14); awaiting recovery",
            )
        elif result.status == SendStatus.REJECTED:
            self.store.update_outbound_delivery(
                "wechat", account, destination, str(current["idempotency_key"]),
                int(current["chunk_index"]), status=DeliveryStatus.REJECTED,
                attempts=attempts, last_error="rejected",
            )
        else:
            self.store.update_outbound_delivery(
                "wechat", account, destination, str(current["idempotency_key"]),
                int(current["chunk_index"]), status=DeliveryStatus.UNCERTAIN,
                attempts=attempts, last_error=result.reason or "uncertain",
            )

    async def run(self) -> None:
        while not self._closed.is_set():
            try:
                rows: list[dict[str, Any]] = []
                # Sweep per account so a single offline/expired account cannot
                # fill a global LIMIT 100 and starve other accounts.
                accounts = sorted(self.clients)
                now_mono = time.monotonic()
                if accounts:
                    for acct in accounts:
                        if now_mono < self._session_backoff_until.get(acct, 0.0):
                            continue
                        rows.extend(
                            self.store.pending_outbound_deliveries(
                                limit=50, channel="wechat", account=acct, statuses=("pending",)
                            )
                        )
                        rows.extend(
                            self.store.pending_outbound_deliveries(
                                limit=50,
                                channel="wechat",
                                account=acct,
                                statuses=("pending_refresh",),
                            )
                        )
                else:
                    rows = self.store.pending_outbound_deliveries(
                        limit=100, channel="wechat", statuses=("pending",)
                    )
                    rows.extend(
                        self.store.pending_outbound_deliveries(
                            limit=100, channel="wechat", statuses=("pending_refresh",)
                        )
                    )
                blocked: set[tuple[str, str, str]] = set()
                for row in rows:
                    sequence = (
                        str(row["account"]), str(row["destination"]),
                        str(row["idempotency_key"]).rsplit(":", 2)[0],
                    )
                    if sequence in blocked:
                        continue
                    if not await self.attempt(row):
                        blocked.add(sequence)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("WeChat outbound recovery pass failed")
            try:
                await asyncio.wait_for(self._closed.wait(), OUTBOX_POLL_SECONDS)
            except TimeoutError:
                pass

    def close(self) -> None:
        self._closed.set()


class WeChatNotifier:
    def __init__(
        self,
        manager: OutboundDeliveryManager,
        *,
        account: str,
        destination: str,
        turn_id: str,
        emit_status_messages: bool = False,
        cloud_media_handler: Callable[[MediaAttachment], Awaitable[bool]] | None = None,
        cloud_media_batch_handler: Callable[..., Awaitable[None]] | None = None,
    ) -> None:
        self.manager = manager
        self.account = account
        self.destination = destination
        self.turn_id = turn_id
        self.emit_status_messages = emit_status_messages
        self.cloud_media_handler = cloud_media_handler
        self.cloud_media_batch_handler = cloud_media_batch_handler
        self._status_visible = False

    @property
    def has_status(self) -> bool:
        return self._status_visible

    @property
    def status_id(self) -> None:
        return None

    async def ensure_status(self, text: str) -> None:
        if not self.emit_status_messages:
            return
        self._status_visible = True
        await self.manager.publish(
            account=self.account,
            destination=self.destination,
            text=f"⏳ {text}",
            turn_id=self.turn_id,
            muse_msg_id=None,
            idempotency_key=f"{self.turn_id}:status:start:{_stable_hash(text)}",
        )

    async def set_status(self, text: str) -> None:
        allowed_prefixes = ("✅", "⏹", "⚠️", "❌") if self.emit_status_messages else ("⏹", "⚠️", "❌")
        if not text.startswith(allowed_prefixes):
            return
        await self.manager.publish(
            account=self.account,
            destination=self.destination,
            text=text,
            turn_id=self.turn_id,
            muse_msg_id=None,
            idempotency_key=f"{self.turn_id}:status:final:{_stable_hash(text)}",
        )

    async def publish_file(
        self, path: str, text: str = "", *, message_id: str | None = None
    ) -> bool:
        key_id = message_id or ("file-" + _stable_hash(path + "\0" + text))
        return await self.manager.publish_file(
            account=self.account,
            destination=self.destination,
            path=path,
            text=text,
            turn_id=self.turn_id,
            muse_msg_id=message_id,
            idempotency_key=f"{self.turn_id}:{key_id}",
        )

    async def publish_image(
        self, path: str, text: str = "", *, message_id: str | None = None
    ) -> bool:
        key_id = message_id or ("image-" + _stable_hash(path + "\0" + text))
        return await self.manager.publish_image(
            account=self.account,
            destination=self.destination,
            path=path,
            text=text,
            turn_id=self.turn_id,
            muse_msg_id=message_id,
            idempotency_key=f"{self.turn_id}:{key_id}",
        )

    async def publish_video(
        self, path: str, text: str = "", *, message_id: str | None = None
    ) -> bool:
        key_id = message_id or ("video-" + _stable_hash(path + "\0" + text))
        return await self.manager.publish_video(
            account=self.account,
            destination=self.destination,
            path=path,
            text=text,
            turn_id=self.turn_id,
            muse_msg_id=message_id,
            idempotency_key=f"{self.turn_id}:{key_id}",
        )

    async def publish_cloud_media(self, attachment: MediaAttachment) -> bool:
        if self.cloud_media_handler is not None:
            return bool(await self.cloud_media_handler(attachment))
        return await self.publish(
            format_media_fallback_notice(attachment),
            first=False,
            message_id=f"media-fallback:{attachment.media_id}",
        )

    async def publish_cloud_media_batch(
        self,
        items: list[tuple[str, MediaAttachment]],
        *,
        on_delivered: Callable[[str, MediaAttachment], None],
        is_cancelled: Callable[[], bool] | None = None,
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

    async def publish(
        self, text: str, *, first: bool, message_id: str | None = None
    ) -> bool:
        key_id = message_id or ("notice-" + _stable_hash(text))
        return await self.manager.publish(
            account=self.account,
            destination=self.destination,
            text=text,
            turn_id=self.turn_id,
            muse_msg_id=message_id,
            idempotency_key=f"{self.turn_id}:{key_id}",
        )
