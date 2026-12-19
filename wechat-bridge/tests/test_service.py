from __future__ import annotations

import _bootstrap  # noqa: F401

import asyncio
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from muse_delivery import Reply, TaskStore, TurnView
from muse_turn_driver import TurnDriver as RealTurnDriver
from tg_muse_ondemand_gateway import AccountRuntime
from wechat_bridge.context_store import ContextTokenStore
from wechat_bridge.models import Credentials, ILinkMessage, MessageItem
from wechat_bridge.security import CredentialStore
from wechat_bridge.service import MAX_BATCH_TASKS, WeChatService
from wechat_bridge.service_config import WeChatAccountConfig, WeChatGatewayConfig


OWNER = "owner-1"
STRANGER = "stranger-1"
ACCOUNT = "wechat-account"
MUSE_ACCOUNT = "muse-shared"


class RecordingTurnDriver:
    instances: list["RecordingTurnDriver"] = []
    submit_result: tuple[bool, str] = (True, "accepted")

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.turn_id = kwargs["turn_id"]
        self.submitted: list[str] = []
        self.run_count = 0
        self.resume_count = 0
        self.instances.append(self)

    async def submit(self, text: str) -> tuple[bool, str]:
        self.submitted.append(text)
        return self.submit_result

    async def run(self) -> str:
        self.run_count += 1
        return "finished"

    async def resume(self) -> None:
        self.resume_count += 1


def text_message(
    message_id: str,
    text: str,
    *,
    user_id: str = OWNER,
    context_token: str | None = None,
) -> ILinkMessage:
    return ILinkMessage(
        message_id=message_id,
        seq=1,
        from_user_id=user_id,
        client_id=f"client-{message_id}",
        create_time_ms=1,
        context_token=context_token,
        item_list=(MessageItem(type=1, text=text),),
    )


def wire_text_message(
    message_id: str,
    text: str,
    *,
    user_id: str = OWNER,
    context_token: str | None = None,
) -> dict:
    return {
        "message_id": message_id,
        "seq": 1,
        "from_user_id": user_id,
        "client_id": f"client-{message_id}",
        "create_time_ms": 1,
        "context_token": context_token,
        "item_list": [{"type": 1, "text_item": {"text": text}}],
    }


def wire_media_message(message_id: str, *, item_type: int = 4) -> dict:
    name = {2: "image_item", 3: "voice_item", 4: "file_item", 5: "video_item"}[item_type]
    return {
        "message_id": message_id,
        "seq": 1,
        "from_user_id": OWNER,
        "client_id": f"client-{message_id}",
        "create_time_ms": 1,
        "item_list": [{"type": item_type, name: {"media_id": f"media-{message_id}"}}],
    }


class WeChatServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wechat-service-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.services: list[WeChatService] = []
        self.requests: list[dict] = []
        RecordingTurnDriver.instances = []
        RecordingTurnDriver.submit_result = (True, "accepted")

        dns = patch(
            "wechat_bridge.security.resolve_public_addresses",
            return_value=["93.184.216.34"],
        )
        dns.start()
        self.addCleanup(dns.stop)
        driver_patch = patch("wechat_bridge.service.TurnDriver", RecordingTurnDriver)
        driver_patch.start()
        self.addCleanup(driver_patch.stop)
        awake_patch = patch.object(
            AccountRuntime,
            "ensure_awake",
            new=AsyncMock(return_value=(True, False)),
        )
        self.ensure_awake = awake_patch.start()
        self.addCleanup(awake_patch.stop)

    async def asyncTearDown(self):
        for service in reversed(self.services):
            await service.shutdown()

    def default_transport_handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path.endswith("/getupdates"):
            return httpx.Response(
                200,
                json={"msgs": [], "get_updates_buf": body.get("get_updates_buf", "")},
            )
        if request.url.path.endswith("/sendmessage"):
            return httpx.Response(
                200,
                json={"ret": 0, "message_id": f"receipt-{len(self.requests)}"},
            )
        raise AssertionError(f"unexpected iLink request: {request.url.path}")

    def make_service(
        self,
        *,
        handler=None,
        burst_window_sec: float = 0.0,
        allowed_user_ids: frozenset[str] = frozenset(),
    ) -> WeChatService:
        credential_store = CredentialStore(self.root / "credentials" / ACCOUNT)
        credential_store.save(
            Credentials(
                token="bot-secret",
                bot_id="bot-1",
                user_id=OWNER,
                baseurl="https://ilinkai.weixin.qq.com",
            )
        )

        def transport_handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(json.loads(request.content))
            return (handler or self.default_transport_handler)(request)

        cfg = WeChatGatewayConfig(
            turn_db=str(self.root / "turns.sqlite3"),
            state_file=str(self.root / "state" / "sessions.json"),
            credential_dir=str(self.root / "credentials"),
            inbox_dir=str(self.root / "inbox"),
            burst_window_sec=burst_window_sec,
            accounts=(
                WeChatAccountConfig(
                    name=ACCOUNT,
                    muse_account=MUSE_ACCOUNT,
                    socket_path=str(self.root / "muse.sock"),
                    systemd_unit="shared-muse.service",
                    allowed_user_ids=allowed_user_ids,
                    notify_on_wake=False,
                ),
            ),
        )
        service = WeChatService(
            cfg,
            transports={ACCOUNT: httpx.MockTransport(transport_handler)},
        )
        service.initialize()
        self.services.append(service)
        return service

    @property
    def runtime(self):
        return next(iter(self.services[-1].runtimes.values()))

    async def test_unauthorized_sender_is_processed_without_muse_and_owner_is_default_allowed(self):
        service = self.make_service()
        runtime = self.runtime
        store = service.store

        unauthorized = service._journal_message(
            runtime, text_message("m-stranger", "private stranger text", user_id=STRANGER), "c1"
        )
        owner = service._journal_message(
            runtime, text_message("m-owner", "owner text"), "c1"
        )

        self.assertIsNone(unauthorized)
        self.assertIsNotNone(owner)
        stranger_event = store.get_inbound_event("wechat", MUSE_ACCOUNT, "message:m-stranger")
        self.assertEqual(stranger_event["status"], "processed")
        self.assertEqual(json.loads(stranger_event["payload_json"]), {"authorized": False})
        self.assertEqual(
            store.get_inbound_event("wechat", MUSE_ACCOUNT, "message:m-owner")["status"],
            "pending",
        )

        await service._coalesce_and_process(runtime, owner)

        self.assertEqual(len(RecordingTurnDriver.instances), 1)
        self.assertEqual(RecordingTurnDriver.instances[0].submitted, ["owner text"])
        self.assertEqual(len(store.open_turns()), 1)
        self.assertEqual(
            store.get_inbound_event("wechat", MUSE_ACCOUNT, "message:m-owner")["status"],
            "processed",
        )

    async def test_recovery_rejects_outbox_for_removed_recipient(self):
        service = self.make_service()
        service.store.record_outbound_delivery(channel="wechat", account=MUSE_ACCOUNT,
            destination=STRANGER, idempotency_key="removed", chunk_index=0, payload_text="old")
        def row():
            return service.store.get_outbound_delivery("wechat", MUSE_ACCOUNT, STRANGER, "removed", 0)
        self.assertFalse(await service.outbox.attempt(row()))
        self.assertEqual(row()["status"], "rejected")
        self.assertEqual(self.requests, [])

    async def test_reopen_shared_inbox_skips_revoked_and_mismatched_rows(self):
        service = self.make_service()
        writer = TaskStore(service.store.path)
        try:
            for event, sender, embedded in (("bad", OWNER, "wrong"), ("revoked", "removed", "revoked"),
                                             ("ok", OWNER, "ok")):
                writer.record_inbound_event(channel="wechat", account=MUSE_ACCOUNT,
                    external_event_id=event, payload={"event_id": embedded, "from_user_id": sender})
            writer.record_inbound_event(channel="telegram", account=MUSE_ACCOUNT,
                                        external_event_id="ok")
            writer.mark_inbound_processing("wechat", MUSE_ACCOUNT, "ok")
        finally:
            writer.close()
        with patch.object(service, "_coalesce_and_process", new=AsyncMock()) as process:
            await service._recover()
            await asyncio.gather(*list(service._tasks))
            process.assert_awaited_once()
            self.assertEqual(process.await_args.args[1]["event_id"], "ok")
        for event in ("bad", "revoked"):
            self.assertEqual(service.store.get_inbound_event("wechat", MUSE_ACCOUNT, event)["status"], "failed")
        self.assertEqual(service.store.get_inbound_event("telegram", MUSE_ACCOUNT, "ok")["status"], "pending")

    async def test_restart_recovery_respects_batch_bound_and_drains_backlog(self):
        service = self.make_service()
        for index in range(MAX_BATCH_TASKS + 5):
            turn_id = service.store.create_channel_turn(
                channel="wechat", account=MUSE_ACCOUNT, session_id=f"side-{index}",
                session_key=f"wechat:{index}", external_chat_id=OWNER,
                external_message_id=f"m-recover-{index}",
            )
            service.store.update(turn_id, submit_state="acked", status="submitted")

        await service._recover()

        self.assertEqual(len(service._tasks), MAX_BATCH_TASKS)
        self.assertEqual(len(service._recovery_queue), 5)
        await asyncio.gather(*list(service._tasks))
        service._drain_recovery()
        self.assertEqual(len(service._tasks), 5)
        await asyncio.gather(*list(service._tasks))
        self.assertFalse(service._recovery_queue)
        self.assertEqual(len(RecordingTurnDriver.instances), MAX_BATCH_TASKS + 5)

    async def test_transient_journal_failure_does_not_stop_polling(self):
        polls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal polls
            polls += 1
            message_id = f"m-poll-{polls}"
            return httpx.Response(200, json={
                "msgs": [wire_text_message(message_id, f"text-{polls}")],
                "get_updates_buf": f"cursor-{polls}",
            })

        service = self.make_service(handler=handler)
        runtime = self.runtime
        original_journal = service._journal_message
        journal_calls = 0

        def transient_journal(*args, **kwargs):
            nonlocal journal_calls
            journal_calls += 1
            if journal_calls == 1:
                raise sqlite3.OperationalError("database is locked")
            return original_journal(*args, **kwargs)

        original_save = runtime.sync_store.save

        def save_and_stop(cursor: str) -> None:
            original_save(cursor)
            service.stop_event.set()

        with patch.object(service, "_journal_message", side_effect=transient_journal), \
                patch.object(runtime.sync_store, "save", side_effect=save_and_stop), \
                patch("wechat_bridge.service.POLL_ERROR_BACKOFF_SECONDS", 0):
            await service._poll(runtime)

        self.assertEqual(polls, 2)
        self.assertEqual(runtime.sync_store.load(), "cursor-2")
        self.assertIsNotNone(service.store.get_inbound_event(
            "wechat", MUSE_ACCOUNT, "message:m-poll-2"
        ))

    async def test_unauthorized_sender_does_not_persist_context_token(self):
        service = self.make_service()
        payload = service._journal_message(
            self.runtime,
            text_message("m-stranger-token", "hello", user_id=STRANGER, context_token="secret"),
            "c1",
        )
        self.assertIsNone(payload)
        self.assertIsNone(service.context_tokens.get(ACCOUNT, STRANGER))

    async def test_media_download_is_authorized_deduplicated_and_passed_to_muse(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={
                "msgs": [wire_media_message("m-file"), wire_media_message("m-file")],
                "get_updates_buf": "cursor-file",
            })

        service = self.make_service(handler=handler)
        runtime = self.runtime
        downloaded = self.root / "inbox" / ACCOUNT / "upload.bin"
        downloaded.parent.mkdir(parents=True)
        downloaded.write_bytes(b"attachment")
        original_save = runtime.sync_store.save

        def save_and_stop(cursor: str) -> None:
            original_save(cursor)
            service.stop_event.set()

        with patch.object(
            runtime.media, "download_item", new=AsyncMock(return_value=downloaded)
        ) as download, patch.object(runtime.sync_store, "save", side_effect=save_and_stop):
            await service._poll(runtime)
            await asyncio.gather(*list(service._tasks))

        download.assert_awaited_once()
        self.assertEqual(RecordingTurnDriver.instances[0].submitted, [
            f"[用户上传的附件: {downloaded}]"
        ])

    async def test_unauthorized_media_is_not_downloaded(self):
        def handler(request: httpx.Request) -> httpx.Response:
            message = wire_media_message("m-media")
            message["from_user_id"] = STRANGER
            return httpx.Response(200, json={"msgs": [message], "get_updates_buf": "next"})

        service = self.make_service(handler=handler, allowed_user_ids=frozenset({OWNER}))
        runtime = self.runtime
        original_save = runtime.sync_store.save

        def save_and_stop(cursor: str) -> None:
            original_save(cursor)
            service.stop_event.set()

        with patch.object(
            runtime.media, "download_item", new=AsyncMock()
        ) as download, patch.object(runtime.sync_store, "save", side_effect=save_and_stop):
            await service._poll(runtime)

        download.assert_not_awaited()

    async def test_unsupported_media_notices_do_not_reach_muse(self):
        service = self.make_service()
        with patch.object(service, "_send_notice", new=AsyncMock()) as notice:
            await service._process_batch(self.runtime, [{
                "event_id": "voice-1", "from_user_id": OWNER, "text": "",
                "has_media": True, "media_paths": [],
            }])
        self.assertIn("语音暂不支持", notice.await_args.args[2])
        self.assertEqual(RecordingTurnDriver.instances, [])

    async def test_bounded_scheduler_keeps_unscheduled_events_pending(self):
        service = self.make_service()
        payload = {
            "event_id": "queued-1", "from_user_id": OWNER, "text": "queued",
            "command": False,
        }
        service.store.record_inbound_event(
            channel="wechat", account=MUSE_ACCOUNT, external_event_id="queued-1",
            payload=payload,
        )
        with patch("wechat_bridge.service.MAX_BATCH_TASKS", 0), patch.object(
            service, "_coalesce_and_process", new=AsyncMock()
        ) as process:
            self.assertFalse(service._schedule_batch(self.runtime, payload))
        process.assert_not_awaited()
        self.assertEqual(service.store.pending_inbound_events()[0]["external_event_id"], "queued-1")
        self.assertEqual(MAX_BATCH_TASKS, 64)

    async def test_inbox_cleanup_removes_only_expired_binary_files(self):
        service = self.make_service()
        account_dir = self.root / "inbox" / ACCOUNT
        account_dir.mkdir(parents=True)
        old = account_dir / "old.bin"
        recent = account_dir / "recent.bin"
        retained = account_dir / "retained.txt"
        old.write_bytes(b"old")
        recent.write_bytes(b"recent")
        retained.write_bytes(b"retained")
        expired = time.time() - service.cfg.inbox_retention_sec - 120
        os.utime(old, (expired, expired))

        async def wait_once(awaitable, timeout):
            service.stop_event.set()
            return await awaitable

        with patch("wechat_bridge.service.INBOX_CLEANUP_SECONDS", 1), patch(
            "wechat_bridge.service.asyncio.wait_for", side_effect=wait_once
        ):
            await service._cleanup_inbox()

        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(retained.exists())

    async def test_poll_journals_before_cursor_save_and_duplicate_event_is_idempotent(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "msgs": [
                        wire_text_message("m-duplicate", "only once"),
                        wire_text_message("m-duplicate", "only once"),
                    ],
                    "get_updates_buf": "cursor-next",
                },
            )

        service = self.make_service(handler=handler)
        runtime = self.runtime
        observed_at_save = []
        original_save = runtime.sync_store.save

        def checked_save(cursor: str) -> None:
            observed_at_save.append(
                service.store.get_inbound_event("wechat", MUSE_ACCOUNT, "message:m-duplicate")
            )
            original_save(cursor)
            service.stop_event.set()

        with patch.object(runtime.sync_store, "save", side_effect=checked_save), patch.object(
            service, "_process_batch", new=AsyncMock()
        ) as process_batch:
            await service._poll(runtime)
            await asyncio.gather(*list(service._tasks))

        self.assertEqual(len(observed_at_save), 1)
        self.assertIsNotNone(observed_at_save[0])
        self.assertEqual(observed_at_save[0]["cursor"], "cursor-next")
        self.assertEqual(runtime.sync_store.load(), "cursor-next")
        process_batch.assert_awaited_once()
        self.assertEqual(
            service.store.get_inbound_event("wechat", MUSE_ACCOUNT, "message:m-duplicate")[
                "status"
            ],
            "processed",
        )

    async def test_context_token_is_persisted_but_not_in_inbound_payload_or_logs(self):
        service = self.make_service()
        secret = "context-token-must-not-leak"

        with self.assertNoLogs("wechat_bridge.service", level="DEBUG"):
            payload = service._journal_message(
                self.runtime,
                text_message("m-token", "hello", context_token=secret),
                "cursor-token",
            )

        reopened = ContextTokenStore(self.root / "state")
        self.assertEqual(reopened.get(ACCOUNT, OWNER).token, secret)
        event = service.store.get_inbound_event("wechat", MUSE_ACCOUNT, "message:m-token")
        self.assertNotIn(secret, json.dumps(payload))
        self.assertNotIn(secret, event["payload_json"])
        self.assertNotIn(secret, repr(event))

    async def test_burst_messages_create_one_turn_and_process_every_event(self):
        service = self.make_service(burst_window_sec=0.01)
        runtime = self.runtime
        first = service._journal_message(runtime, text_message("m-1", "first"), "c1")
        second = service._journal_message(runtime, text_message("m-2", "second"), "c1")

        await asyncio.gather(
            service._coalesce_and_process(runtime, first),
            service._coalesce_and_process(runtime, second),
        )

        self.assertEqual(len(RecordingTurnDriver.instances), 1)
        self.assertEqual(RecordingTurnDriver.instances[0].submitted, ["first\nsecond"])
        self.assertEqual(len(service.store.open_turns()), 1)
        for event_id in ("message:m-1", "message:m-2"):
            self.assertEqual(
                service.store.get_inbound_event("wechat", MUSE_ACCOUNT, event_id)["status"],
                "processed",
            )

    async def test_existing_external_message_does_not_submit_duplicate_turn(self):
        service = self.make_service()
        runtime = self.runtime
        session_id = service.sessions.resolve(ACCOUNT, OWNER)
        existing = service.store.create_channel_turn(
            channel="wechat",
            account=MUSE_ACCOUNT,
            session_id=session_id,
            session_key=f"wechat:{ACCOUNT}:{OWNER}",
            external_chat_id=OWNER,
            external_message_id="m-existing",
        )
        payload = service._journal_message(
            runtime, text_message("m-existing", "do not submit twice"), "c1"
        )

        await service._coalesce_and_process(runtime, payload)

        self.assertEqual(RecordingTurnDriver.instances, [])
        self.assertEqual(len(service.store.open_turns()), 1)
        self.assertEqual(service.store.open_turns()[0]["turn_id"], existing)
        self.assertEqual(
            service.store.get_inbound_event("wechat", MUSE_ACCOUNT, "message:m-existing")[
                "status"
            ],
            "processed",
        )

    async def test_session_commands_and_sleep_do_not_stop_shared_muse(self):
        service = self.make_service()
        runtime = self.runtime
        command_counter = 0
        with patch.object(service, "_send_notice", new=AsyncMock()) as notice, patch.object(
            runtime.rt, "sleep_now", new=AsyncMock(return_value=True)
        ) as sleep_now:

            async def command(text: str) -> str:
                nonlocal command_counter
                command_counter += 1
                await service._process_batch(
                    runtime,
                    [
                        {
                            "event_id": f"command-{command_counter}",
                            "from_user_id": OWNER,
                            "text": text,
                            "command": True,
                        }
                    ],
                )
                return notice.await_args.args[2]

            self.assertIn("还没有", await command("/sessions"))
            self.assertIn("#1", await command("/new"))
            self.assertEqual(await command("/rename 1 Work"), "会话名称已更新。")
            self.assertIn("#1 · Work", await command("/sessions"))
            self.assertIn("#2", await command("/new"))
            self.assertEqual(await command("/use 1"), "已切换到微信会话 #1。")
            self.assertEqual(await command("/use 99"), "会话编号不存在。")
            self.assertIn("不支持", await command("/main"))
            sleep_response = await command("/sleep")

        self.assertIn("共享 Muse", sleep_response)
        self.assertIn("暂不执行停机", sleep_response)
        sleep_now.assert_not_awaited()
        self.assertEqual(RecordingTurnDriver.instances, [])
        selected = service.sessions.resolve(ACCOUNT, OWNER)
        self.assertEqual(selected, service.sessions.select_session(ACCOUNT, OWNER, 1))

    async def test_restart_recovery_resets_wechat_processing_and_leaves_telegram_untouched(self):
        service = self.make_service()
        store = service.store
        runtime = self.runtime

        def wechat_turn(name: str, status: str, submit_state: str) -> str:
            turn_id = store.create_channel_turn(
                channel="wechat",
                account=MUSE_ACCOUNT,
                session_id=f"session-{name}",
                session_key=f"wechat:{ACCOUNT}:{OWNER}",
                external_chat_id=OWNER,
                external_message_id=name,
            )
            store.update(turn_id, status=status, submit_state=submit_state)
            return turn_id

        acked = wechat_turn("acked", "submitted", "acked")
        rejected = wechat_turn("rejected", "submitting", "rejected")
        unknown = wechat_turn("unknown", "submitting", "pending")
        telegram = store.create_turn(
            account=MUSE_ACCOUNT,
            session_id="telegram-session",
            session_key="telegram-session",
            chat_id=7,
            thread_id=None,
            user_tg_msg_id=11,
        )
        store.update(telegram, status="running", submit_state="acked")
        store.record_inbound_event(
            channel="wechat",
            account=MUSE_ACCOUNT,
            external_event_id="wechat-pending",
            payload={"event_id": "wechat-pending", "from_user_id": OWNER},
        )
        store.mark_inbound_processing("wechat", MUSE_ACCOUNT, "wechat-pending")
        store.record_inbound_event(
            channel="telegram",
            account=MUSE_ACCOUNT,
            external_event_id="telegram-processing",
        )
        store.mark_inbound_processing("telegram", MUSE_ACCOUNT, "telegram-processing")

        with patch.object(service, "_resume_turn", new=AsyncMock()) as resume, patch.object(
            service, "_coalesce_and_process", new=AsyncMock()
        ) as coalesce, patch.object(service, "_send_notice", new=AsyncMock()) as notice:
            await service._recover()
            await asyncio.gather(*list(service._tasks))

        resume.assert_awaited_once()
        self.assertEqual(resume.await_args.args[1]["turn_id"], acked)
        coalesce.assert_awaited_once()
        self.assertEqual(coalesce.await_args.args[1]["event_id"], "wechat-pending")
        notice.assert_awaited_once()
        self.assertEqual(notice.await_args.kwargs["turn_id"], unknown)
        self.assertEqual(store.get(rejected)["status"], "failed")
        self.assertEqual(store.get(unknown)["status"], "unknown")
        self.assertEqual(store.get(telegram)["status"], "running")
        self.assertEqual(store.get(telegram)["submit_state"], "acked")
        self.assertEqual(
            store.get_inbound_event("wechat", MUSE_ACCOUNT, "wechat-pending")["status"],
            "pending",
        )
        self.assertEqual(
            store.get_inbound_event("telegram", MUSE_ACCOUNT, "telegram-processing")["status"],
            "processing",
        )

    async def test_same_muse_message_id_delivered_to_telegram_does_not_suppress_wechat(self):
        service = self.make_service()
        store = service.store
        store.note_delivered(MUSE_ACCOUNT, "shared-muse-message", "telegram-turn")
        view = TurnView("wechat-session", channel="wechat")
        view.acknowledged = True
        view.replies["shared-muse-message"] = Reply(
            "shared-muse-message", text="WeChat reply", done=True
        )
        notifier = SimpleNamespace(has_status=False, publish=AsyncMock())
        driver = RealTurnDriver(
            account=MUSE_ACCOUNT,
            turn_id="wechat-turn",
            session_id="wechat-session",
            socket_path=str(self.root / "muse.sock"),
            store=store,
            hub=SimpleNamespace(),
            view=view,
            notifier=notifier,
            channel="wechat",
        )

        await driver._deliver_ready(final=True)

        notifier.publish.assert_awaited_once_with(
            "WeChat reply", first=True, message_id="shared-muse-message"
        )
        self.assertTrue(
            store.was_delivered(MUSE_ACCOUNT, "shared-muse-message", channel="telegram")
        )
        self.assertTrue(
            store.was_delivered(MUSE_ACCOUNT, "shared-muse-message", channel="wechat")
        )

    async def test_unconfirmed_reply_is_not_marked_delivered_and_can_be_retried(self):
        service = self.make_service()
        store = service.store
        view = TurnView("wechat-session", channel="wechat")
        view.acknowledged = True
        view.replies["muse-retry"] = Reply("muse-retry", text="retry body", done=True)
        notifier = SimpleNamespace(
            has_status=False, status_id=None,
            publish=AsyncMock(side_effect=[False, True]),
        )
        driver = RealTurnDriver(
            account=MUSE_ACCOUNT, turn_id="wechat-turn", session_id="wechat-session",
            socket_path=str(self.root / "muse.sock"), store=store,
            hub=SimpleNamespace(), view=view, notifier=notifier, channel="wechat",
        )

        await driver._deliver_ready(final=True)
        self.assertFalse(store.was_delivered(MUSE_ACCOUNT, "muse-retry", channel="wechat"))
        await driver._deliver_ready(final=True)

        self.assertEqual(notifier.publish.await_count, 2)
        self.assertTrue(store.was_delivered(MUSE_ACCOUNT, "muse-retry", channel="wechat"))

    async def test_finished_reply_redelivery_sends_only_unsent_suffix_and_records_wechat_delivery(self):
        service = self.make_service()
        service.context_tokens.set(ACCOUNT, OWNER, "context-1")
        store = service.store
        turn_id = store.create_channel_turn(
            channel="wechat",
            account=MUSE_ACCOUNT,
            session_id="wechat-session",
            session_key=f"wechat:{ACCOUNT}:{OWNER}",
            external_chat_id=OWNER,
            external_message_id="m-finish",
        )
        store.update(turn_id, status="finished", submit_state="acked")
        store.save_reply(
            MUSE_ACCOUNT,
            turn_id,
            Reply("shared-muse-message", text="already sent\nremaining suffix", done=True),
            channel="wechat",
        )
        store.note_partial_sent(
            MUSE_ACCOUNT,
            "shared-muse-message",
            "already sent\n",
            channel="wechat",
        )
        store.note_delivered(MUSE_ACCOUNT, "shared-muse-message", "telegram-turn")

        await service._redeliver_finished()

        self.assertEqual(len(self.requests), 1)
        sent = self.requests[0]["msg"]["item_list"][0]["text_item"]["text"]
        self.assertEqual(sent, "remaining suffix")
        self.assertTrue(
            store.was_delivered(MUSE_ACCOUNT, "shared-muse-message", channel="wechat")
        )
        self.assertTrue(
            store.was_delivered(MUSE_ACCOUNT, "shared-muse-message", channel="telegram")
        )

    def test_readonly_check_has_zero_filesystem_or_sqlite_side_effects(self):
        import sqlite3
        from wechat_bridge.service import _run_readonly_check

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cred_root = root / "creds"
            acct_dir = cred_root / ACCOUNT
            acct_dir.mkdir(parents=True, mode=0o700)
            cred_file = acct_dir / "credentials.json"
            cred_file.write_text(
                json.dumps(
                    {
                        "token": "readonly-secret-token",
                        "bot_id": "bot-ro-1",
                        "user_id": OWNER,
                        "baseurl": "https://ilinkai.weixin.qq.com",
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(cred_file, 0o600)

            db_dir = root / "db"
            db_dir.mkdir(mode=0o700)
            db_path = db_dir / "turns.sqlite3"
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE dummy (id INTEGER PRIMARY KEY)")
            conn.commit()
            conn.close()

            state_dir = root / "state_not_created"
            inbox_dir = root / "inbox_not_created"
            cfg = WeChatGatewayConfig(
                turn_db=str(db_path),
                state_file=str(state_dir / "state.json"),
                credential_dir=str(cred_root),
                inbox_dir=str(inbox_dir),
                accounts=(
                    WeChatAccountConfig(
                        name=ACCOUNT,
                        muse_account=MUSE_ACCOUNT,
                        socket_path=str(root / "muse.sock"),
                        systemd_unit="musegadget-test.service",
                    ),
                ),
            )
            rc = _run_readonly_check(cfg)
            self.assertEqual(rc, 0)
            # Zero directories, WAL/SHM files, or _artifacts created
            self.assertFalse(state_dir.exists())
            self.assertFalse(inbox_dir.exists())
            self.assertFalse((db_dir / "turns.sqlite3-wal").exists())
            self.assertFalse((db_dir / "turns.sqlite3-shm").exists())
            self.assertFalse((db_dir / "leases.sqlite3").exists())


if __name__ == "__main__":
    unittest.main()
