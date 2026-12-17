"""Approval binding, concurrency, fail-closed legacy default, and per-account ACL tests."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent if (_HERE.parent / "muse_delivery.py").is_file() else _HERE))
import muse_delivery as ledger
import tg_muse_ondemand_gateway as gw


class ApprovalSecurityTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = td.name
        self.now = 20_000.0
        patcher = patch.object(ledger.time, "time", side_effect=lambda: self.now)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.submits: list[tuple[str, int | None, str]] = []
        owner = self

        class FakeMuse:
            def __init__(self, **kwargs):
                self.store = kwargs["store"]
                self.turn = kwargs["turn_id"]
                self.account = kwargs["account"]

            async def submit(self, prompt, **kwargs):
                row = self.store.get(self.turn)
                owner.submits.append((self.account, row["user_tg_msg_id"], prompt))
                self.store.update(self.turn, status="submitted", submit_state="acked")
                return True, "acked"

            async def close_tracking(self):
                pass

            async def run(self):
                self.store.update(self.turn, status="finished")
                return "finished"

        td_patch = patch.object(gw, "TurnDriver", FakeMuse)
        td_patch.start()
        self.addCleanup(td_patch.stop)

    def make_gateway(
        self,
        *,
        allowed_users: set[int] | None = None,
        allowed_chats: set[int] | None = None,
        accounts: list[gw.AccountConfig] | None = None,
        allow_legacy_text_approvals: bool = False,
        db_name: str = "turns.sqlite3",
    ) -> tuple[gw.Gateway, dict[str, gw.AccountRuntime]]:
        acc_list = accounts or [
            gw.AccountConfig("bot-a", "tok-a", "sock-a", "unit-a"),
            gw.AccountConfig("bot-b", "tok-b", "sock-b", "unit-b"),
        ]
        cfg = gw.GatewayConfig(
            allowed_user_ids=set(allowed_users) if allowed_users is not None else {1},
            allowed_chat_ids=set(allowed_chats) if allowed_chats is not None else set(),
            accounts=acc_list,
            state_file=str(Path(self.tmp) / "state.json"),
            turn_db=str(Path(self.tmp) / db_name),
            allow_legacy_text_approvals=allow_legacy_text_approvals,
        )
        gateway = gw.Gateway(cfg)
        self.addCleanup(gateway.store.close)
        runtimes: dict[str, gw.AccountRuntime] = {}
        for idx, acc in enumerate(acc_list, start=1):
            tg = AsyncMock()
            sock = AsyncMock()
            sock.probe_ready.return_value = (True, "fake")
            rt = gw.AccountRuntime(acc, tg, sock, bot_id=1000 + idx)
            runtimes[acc.name] = rt
        gateway.runtimes = list(runtimes.values())
        return gateway, runtimes

    @staticmethod
    def tap(
        cq_id: str,
        approval_id: str,
        *,
        verdict: str = "approve",
        actor: int = 1,
        chat_id: int = 7,
        msg_id: int = 44,
        thread_id: int | None = 9,
    ) -> dict:
        message: dict = {"message_id": msg_id, "chat": {"id": chat_id}}
        if thread_id is not None:
            message["message_thread_id"] = thread_id
        return {
            "id": cq_id,
            "from": {"id": actor},
            "data": f"{verdict}:{approval_id}",
            "message": message,
        }

    # --- Schema v3 migration compatibility ----------------------------------
    def test_existing_v3_database_migrates_issued_approvals_without_data_loss(self):
        db_path = Path(self.tmp) / "existing_v3.sqlite3"
        # Create a genuine v3 database, then drop issued_approvals to simulate a pre-PR database.
        store = ledger.TaskStore(db_path)
        turn_id = store.create_turn(
            account="bot-a", session_id=None, session_key="7", chat_id=7,
            thread_id=None, user_tg_msg_id=101,
        )
        store.close()
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("DROP TABLE issued_approvals")
            tables_before = {
                row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            self.assertNotIn("issued_approvals", tables_before)
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], ledger.SCHEMA_VERSION)

        reopened = ledger.TaskStore(db_path)
        self.addCleanup(reopened.close)
        self.assertIsNotNone(reopened.get(turn_id))
        row = reopened.register_approval(
            approval_id="ap-v3", account="bot-a", chat_id=7, card_message_id=44,
        )
        self.assertEqual(row["status"], "pending")
        self.assertEqual(reopened.get_issued_approval("ap-v3")["account"], "bot-a")

    # --- Unknown, expired, revoked, cross-account, wrong-chat/message -------
    async def test_unknown_approval_rejected(self):
        g, rts = self.make_gateway(allow_legacy_text_approvals=True)
        await g._process_callback(rts["bot-a"], self.tap("cq-unknown", "ap-never-issued"))
        self.assertEqual(self.submits, [])
        self.assertEqual(g.store.pending_callbacks(), [])
        rts["bot-a"].tg.answer_callback_query.assert_awaited_once()
        self.assertTrue(rts["bot-a"].tg.answer_callback_query.await_args.kwargs.get("show_alert"))
        rts["bot-a"].tg.clear_inline_keyboard.assert_not_awaited()

    async def test_expired_approval_marked_expired_and_rejected(self):
        g, rts = self.make_gateway(allow_legacy_text_approvals=True)
        g.store.register_approval(
            approval_id="ap-exp", account="bot-a", chat_id=7, thread_id=9,
            card_message_id=44, bot_id=rts["bot-a"].bot_id, ttl_sec=60,
        )
        self.now += 61
        await g._process_callback(rts["bot-a"], self.tap("cq-exp", "ap-exp"))
        self.assertEqual(self.submits, [])
        self.assertEqual(g.store.pending_callbacks(), [])
        self.assertEqual(g.store.get_issued_approval("ap-exp")["status"], "expired")
        rts["bot-a"].tg.answer_callback_query.assert_awaited_once()
        self.assertTrue(rts["bot-a"].tg.answer_callback_query.await_args.kwargs.get("show_alert"))

    async def test_cross_account_wrong_chat_and_wrong_message_rejected(self):
        g, rts = self.make_gateway(allow_legacy_text_approvals=True)
        g.store.register_approval(
            approval_id="ap-bound", account="bot-a", chat_id=7, thread_id=9,
            card_message_id=44, bot_id=rts["bot-a"].bot_id, ttl_sec=300,
        )
        # Cross-account (bot-b tries to consume bot-a's approval)
        await g._process_callback(rts["bot-b"], self.tap("cq-cross", "ap-bound"))
        # Wrong chat_id on bot-a
        await g._process_callback(rts["bot-a"], self.tap("cq-chat", "ap-bound", chat_id=999))
        # Wrong card_message_id on bot-a
        await g._process_callback(rts["bot-a"], self.tap("cq-msg", "ap-bound", msg_id=888))
        # Wrong thread_id on bot-a
        await g._process_callback(rts["bot-a"], self.tap("cq-thread", "ap-bound", thread_id=123))

        self.assertEqual(self.submits, [])
        self.assertEqual(g.store.pending_callbacks(), [])
        # Binding mismatches must NOT prematurely consume the legitimate pending approval.
        self.assertEqual(g.store.get_issued_approval("ap-bound")["status"], "pending")

        # Legitimate callback on the exact bound context succeeds once.
        await g._process_callback(rts["bot-a"], self.tap("cq-valid", "ap-bound"))
        self.assertEqual(len(self.submits), 1)
        self.assertEqual(g.store.get_issued_approval("ap-bound")["status"], "approved")
        self.assertEqual(g.store.get_issued_approval("ap-bound")["consumed_callback_id"], "cq-valid")

    def test_revoked_and_payload_hash_mismatch_rejected(self):
        g, _ = self.make_gateway(allow_legacy_text_approvals=True)
        g.store.register_approval(
            approval_id="ap-hash", account="bot-a", chat_id=7,
            card_message_id=44, payload_hash="sha256:expected",
        )
        bad = g.store.consume_approval_callback(
            account="bot-a", callback_query_id="cq-1", approval_id="ap-hash",
            verdict="approve", chat_id=7, msg_id=44, payload_hash="sha256:wrong",
        )
        self.assertFalse(bad.first_claim)
        self.assertEqual(bad.reason, "payload_mismatch")

        self.assertTrue(g.store.revoke_approval("ap-hash", account="bot-a"))
        revoked = g.store.consume_approval_callback(
            account="bot-a", callback_query_id="cq-2", approval_id="ap-hash",
            verdict="approve", chat_id=7, msg_id=44, payload_hash="sha256:expected",
        )
        self.assertFalse(revoked.first_claim)
        self.assertEqual(revoked.reason, "revoked")

    # --- Concurrent consumption hardening -----------------------------------
    def test_concurrent_same_callback_id_two_sqlite_connections_single_winner(self):
        g, _ = self.make_gateway(allow_legacy_text_approvals=True)
        g.store.register_approval(
            approval_id="ap-race-same", account="bot-a", chat_id=7, card_message_id=44,
        )
        other = ledger.TaskStore(g.cfg.turn_db)
        self.addCleanup(other.close)
        barrier = threading.Barrier(2)

        def consume(store):
            barrier.wait()
            return store.consume_approval_callback(
                account="bot-a", callback_query_id="same-cq-id", approval_id="ap-race-same",
                verdict="approve", chat_id=7, msg_id=44, actor="1",
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(consume, [g.store, other]))
        self.assertEqual(sorted(r.first_claim for r in results), [False, True])
        self.assertEqual(sorted(r.accepted for r in results), [False, True])
        self.assertEqual(len(g.store.pending_callbacks()), 1)

    def test_concurrent_different_callback_ids_same_approval_single_winner(self):
        g, _ = self.make_gateway(allow_legacy_text_approvals=True)
        g.store.register_approval(
            approval_id="ap-race-diff", account="bot-a", chat_id=7, card_message_id=44,
        )
        other = ledger.TaskStore(g.cfg.turn_db)
        self.addCleanup(other.close)
        barrier = threading.Barrier(2)

        def consume(store, cq_id, verdict):
            barrier.wait()
            return store.consume_approval_callback(
                account="bot-a", callback_query_id=cq_id, approval_id="ap-race-diff",
                verdict=verdict, chat_id=7, msg_id=44, actor="1",
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda args: consume(*args), [
                (g.store, "cq-first", "approve"),
                (other, "cq-second", "deny"),
            ]))
        self.assertEqual(sorted(r.first_claim for r in results), [False, True])
        self.assertEqual(len(g.store.pending_callbacks()), 1)

    async def test_concurrent_coroutines_same_callback_id_submit_once(self):
        g, rts = self.make_gateway(allow_legacy_text_approvals=True)
        g.store.register_approval(
            approval_id="ap-coro", account="bot-a", chat_id=7, thread_id=9,
            card_message_id=44, bot_id=rts["bot-a"].bot_id,
        )
        cq = self.tap("cq-coro-same", "ap-coro")
        await asyncio.gather(
            g._process_callback(rts["bot-a"], cq),
            g._process_callback(rts["bot-a"], cq),
        )
        self.assertEqual(len(self.submits), 1)

    # --- Fail-closed default for legacy text approvals ----------------------
    async def test_legacy_text_approvals_disabled_by_default(self):
        # Template config must also keep legacy text approvals disabled by default.
        tpl_cfg = gw.load_config(_HERE.parent / "config.template.json", check_permissions=False)
        self.assertFalse(tpl_cfg.allow_legacy_text_approvals)

        g, rts = self.make_gateway()  # default allow_legacy_text_approvals=False
        self.assertFalse(g.cfg.allow_legacy_text_approvals)
        g.store.register_approval(
            approval_id="ap-default-off", account="bot-a", chat_id=7, thread_id=9,
            card_message_id=44, bot_id=rts["bot-a"].bot_id,
        )
        await g._process_callback(rts["bot-a"], self.tap("cq-off", "ap-default-off"))
        self.assertEqual(self.submits, [])
        self.assertEqual(g.store.pending_callbacks(), [])
        # Issued approval remains untouched and unconsumed.
        self.assertEqual(g.store.get_issued_approval("ap-default-off")["status"], "pending")
        rts["bot-a"].tg.answer_callback_query.assert_awaited_once()
        answer_text = rts["bot-a"].tg.answer_callback_query.await_args.args[1]
        self.assertIn("未启用原生审批", answer_text)
        self.assertTrue(rts["bot-a"].tg.answer_callback_query.await_args.kwargs.get("show_alert"))
        rts["bot-a"].tg.clear_inline_keyboard.assert_not_awaited()

        # Even if a stale outbox row exists in SQLite, sweep must not forward legacy text when disabled.
        g.store.note_callback("bot-a", "stale-cq", "ap-stale", "approve", chat_id=7, msg_id=44, actor="1")
        await g._sweep_pending_callbacks()
        if g._handler_tasks:
            await asyncio.gather(*list(g._handler_tasks))
        self.assertEqual(self.submits, [])

    # --- Telegram per-account ACL isolation & backward compatibility --------
    async def test_per_account_acl_isolates_messages_and_callbacks(self):
        acc_a = gw.AccountConfig("bot-a", "tok-a", "sock-a", "unit-a", allowed_users={101})
        acc_b = gw.AccountConfig("bot-b", "tok-b", "sock-b", "unit-b", allowed_users={202})
        g, rts = self.make_gateway(
            allowed_users={999},  # global user must not leak into accounts with explicit ACLs
            allowed_chats={-500},
            accounts=[acc_a, acc_b],
            allow_legacy_text_approvals=True,
        )
        # Message ACL: user 101 allowed on bot-a, denied on bot-b; global user 999 denied on both
        msg_101 = {"message_id": 1, "chat": {"id": 101, "type": "private"}, "from": {"id": 101}, "text": "hi"}
        msg_999 = {"message_id": 2, "chat": {"id": -500, "type": "group"}, "from": {"id": 999}, "text": "hi"}
        self.assertTrue(g._is_authorized(msg_101, rts["bot-a"]))
        self.assertFalse(g._is_authorized(msg_101, rts["bot-b"]))
        self.assertFalse(g._is_authorized(msg_999, rts["bot-a"]))
        self.assertFalse(g._is_authorized(msg_999, rts["bot-b"]))

        # Callback ACL: user 101 denied on bot-b even with a valid issued approval on bot-b
        g.store.register_approval(
            approval_id="ap-b", account="bot-b", chat_id=202, thread_id=None,
            card_message_id=50, bot_id=rts["bot-b"].bot_id,
        )
        await g._process_callback(
            rts["bot-b"],
            self.tap("cq-unauth", "ap-b", actor=101, chat_id=202, msg_id=50, thread_id=None),
        )
        self.assertEqual(self.submits, [])
        self.assertEqual(g.store.get_issued_approval("ap-b")["status"], "pending")
        rts["bot-b"].tg.answer_callback_query.assert_awaited_once_with("cq-unauth", "无权操作", show_alert=True)

        # Authorized user 202 on bot-b succeeds
        await g._process_callback(
            rts["bot-b"],
            self.tap("cq-auth", "ap-b", actor=202, chat_id=202, msg_id=50, thread_id=None),
        )
        self.assertEqual(len(self.submits), 1)
        self.assertEqual(self.submits[0][0], "bot-b")
        self.assertEqual(g.store.get_issued_approval("ap-b")["status"], "approved")

    def test_per_account_acl_backward_compat_and_load_config(self):
        cfg_path = Path(self.tmp) / "cfg.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "allowed_user_ids": [10],
                    "allowed_chat_ids": [-100],
                    "accounts": [
                        {
                            "name": "legacy-acc",
                            "bot_token": "tok-1",
                            "socket_path": "/run/m1/musegadget.sock",
                            "systemd_unit": "musegadget@m1.service",
                        },
                        {
                            "name": "scoped-acc",
                            "bot_token": "tok-2",
                            "socket_path": "/run/m2/musegadget.sock",
                            "systemd_unit": "musegadget@m2.service",
                            "allowed_users": [20],
                            "allowed_chats": [-200],
                        },
                        {
                            "name": "chat-only-acc",
                            "bot_token": "tok-3",
                            "socket_path": "/run/m3/musegadget.sock",
                            "systemd_unit": "musegadget@m3.service",
                            "allowed_chat_ids": [-300],
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        cfg_path.chmod(0o600)
        cfg = gw.load_config(cfg_path)
        cfg.turn_db = str(Path(self.tmp) / "acl.sqlite3")
        cfg.state_file = str(Path(self.tmp) / "acl-state.json")
        g = gw.Gateway(cfg)
        self.addCleanup(g.store.close)
        by_name = {a.name: a for a in cfg.accounts}

        # legacy-acc omits per-account ACL -> falls back to global {10}, {-100}
        self.assertIsNone(by_name["legacy-acc"].allowed_users)
        self.assertIsNone(by_name["legacy-acc"].allowed_chats)
        self.assertTrue(g._is_authorized({"from": {"id": 10}, "chat": {"id": 10}}, by_name["legacy-acc"]))
        self.assertTrue(g._is_authorized({"from": {"id": 99}, "chat": {"id": -100}}, by_name["legacy-acc"]))
        self.assertTrue(g._is_authorized_callback({"from": {"id": 10}}, by_name["legacy-acc"]))

        # scoped-acc enforces its own ACL strictly
        self.assertTrue(g._is_authorized({"from": {"id": 20}, "chat": {"id": 20}}, by_name["scoped-acc"]))
        self.assertTrue(g._is_authorized({"from": {"id": 99}, "chat": {"id": -200}}, by_name["scoped-acc"]))
        self.assertFalse(g._is_authorized({"from": {"id": 10}, "chat": {"id": -100}}, by_name["scoped-acc"]))
        self.assertTrue(g._is_authorized_callback({"from": {"id": 20}}, by_name["scoped-acc"]))
        self.assertFalse(g._is_authorized_callback({"from": {"id": 10}}, by_name["scoped-acc"]))

        # chat-only-acc allows messages in chat -300, rejects global user 10, rejects all callbacks
        self.assertTrue(g._is_authorized({"from": {"id": 99}, "chat": {"id": -300}}, by_name["chat-only-acc"]))
        self.assertFalse(g._is_authorized({"from": {"id": 10}, "chat": {"id": 10}}, by_name["chat-only-acc"]))
        self.assertFalse(g._is_authorized_callback({"from": {"id": 10}}, by_name["chat-only-acc"]))

        # Fail-closed when an account explicitly sets empty ACL
        bad_path = Path(self.tmp) / "bad_empty_acc.json"
        bad_path.write_text(
            json.dumps(
                {
                    "allowed_user_ids": [10],
                    "accounts": [
                        {
                            "name": "empty-acc",
                            "bot_token": "tok-1",
                            "socket_path": "/run/m1/musegadget.sock",
                            "systemd_unit": "musegadget@m1.service",
                            "allowed_users": [],
                            "allowed_chats": [],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            gw.load_config(bad_path)


if __name__ == "__main__":
    unittest.main()
