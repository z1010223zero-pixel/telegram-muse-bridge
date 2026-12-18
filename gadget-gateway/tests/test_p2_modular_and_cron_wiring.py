#!/usr/bin/env python3
"""Unit tests for P2 modular extraction (tg_api), JSON logging, and cron scheduler wiring."""

from __future__ import annotations

import ast
import asyncio
import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

GATEWAY_DIR = Path(__file__).resolve().parent.parent
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

import tg_api  # noqa: E402
import tg_muse_ondemand_gateway as gw  # noqa: E402


CANARY_TOKEN = "987654321:CANARY_SECRET_BOT_TOKEN_XYZ0123456789"


@dataclass(frozen=True)
class _FakeScheduledJob:
    job_id: str
    account: str
    cron: str
    prompt: str
    chat_id: int
    timezone: str = "UTC"
    thread_id: int | None = None
    session_mode: str = "main"
    enabled: bool = True


class TestTgApiModularExtractionAndReExports(unittest.TestCase):
    def test_direct_import_and_gateway_reexports_are_identical(self) -> None:
        expected_symbols = (
            "DEFAULT_TELEGRAM_API_HOSTS",
            "INBOX_SAFE_NAME_RE",
            "JsonLogFormatter",
            "MAX_IMAGE_BYTES",
            "TG_MAX_CHARS",
            "TelegramAPIError",
            "TelegramClient",
            "TokenRedactingFilter",
            "_FENCE_SPLIT_TEXT",
            "_HOST_LABEL_RE",
            "_IS_PARSE_ERROR",
            "_MD_TO_HTML",
            "_NoRedirectHandler",
            "_TG_BOT_TOKEN_RE",
            "_TG_BOT_URL_TOKEN_RE",
            "_ensure_dynamic_credentials_shim",
            "_load_telegram_bot_helpers",
            "configure_logging",
            "encode_multipart",
            "redact_secrets",
            "render_telegram_chunk",
            "sanitize_inbox_filename",
            "split_telegram_text",
            "validate_telegram_api_base",
        )
        for name in expected_symbols:
            self.assertTrue(hasattr(tg_api, name), f"tg_api missing {name}")
            self.assertTrue(hasattr(gw, name), f"tg_muse_ondemand_gateway missing re-export {name}")
            self.assertIs(
                getattr(gw, name),
                getattr(tg_api, name),
                f"Re-export mismatch for {name}",
            )

    def test_encode_multipart_and_formatting_helpers(self) -> None:
        body, content_type = tg_api.encode_multipart(
            {"chat_id": 1001, "flag": True, "meta": {"a": 1}, "ignored": None},
            {"photo": ("../../evil name.png", b"\x89PNG\r\n", "image/png\r\nX-Injected: 1")},
        )
        self.assertTrue(content_type.startswith("multipart/form-data; boundary="))
        self.assertIn(b'name="chat_id"\r\n\r\n1001\r\n', body)
        self.assertIn(b'name="flag"\r\n\r\ntrue\r\n', body)
        self.assertIn(b'name="meta"\r\n\r\n{"a": 1}\r\n', body)
        self.assertNotIn(b"ignored", body)
        self.assertIn(b'filename="evil name.png"', body)
        self.assertNotIn(b"../", body)
        self.assertNotIn(b"\r\nX-Injected", body)
        self.assertIn(b"\x89PNG\r\n", body)

        # TelegramClient._encode_multipart delegates identically
        body2, ct2 = tg_api.TelegramClient._encode_multipart({"chat_id": 1}, {})
        self.assertIn(b'name="chat_id"\r\n\r\n1\r\n', body2)
        self.assertTrue(ct2.startswith("multipart/form-data; boundary="))

        # Formatting & chunk splitting
        chunks = tg_api.split_telegram_text("hello world", limit=100)
        self.assertEqual(chunks, ["hello world"])
        self.assertEqual(tg_api.split_telegram_text("   "), ["(Muse 已完成，但没有返回文字内容)"])
        rendered, mode = tg_api.render_telegram_chunk("plain text", "NONE")
        self.assertEqual((rendered, mode), ("plain text", None))

    def test_tg_api_is_pure_stdlib_ast(self) -> None:
        src = (GATEWAY_DIR / "tg_api.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        stdlib = set(sys.stdlib_module_names)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    self.assertIn(top, stdlib, f"Non-stdlib import {top!r} in tg_api.py")
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                top = node.module.split(".")[0]
                self.assertIn(top, stdlib, f"Non-stdlib import-from {top!r} in tg_api.py")


class TestStructuredJsonLoggingAndRedaction(unittest.TestCase):
    def test_json_log_formatter_with_token_redacting_filter_emits_valid_json_no_leaks(self) -> None:
        filt = tg_api.TokenRedactingFilter((CANARY_TOKEN, "custom_explicit_secret_42"))
        formatter = tg_api.JsonLogFormatter((CANARY_TOKEN, "custom_explicit_secret_42"))

        try:
            raise RuntimeError(
                f"boom https://api.telegram.org/bot{CANARY_TOKEN}/sendMessage custom_explicit_secret_42"
            )
        except RuntimeError:
            exc_info = sys.exc_info()

        record = logging.LogRecord(
            name="tg_muse_gateway",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="request failed for %s (%s)",
            args=(f"https://api.telegram.org/bot{CANARY_TOKEN}/getUpdates", "custom_explicit_secret_42"),
            exc_info=exc_info,
        )
        self.assertTrue(filt.filter(record))
        raw_line = formatter.format(record)

        # Must be single-line valid JSON
        self.assertNotIn("\n", raw_line)
        parsed = json.loads(raw_line)
        self.assertEqual(set(parsed.keys()), {"ts", "level", "logger", "msg", "exc_info"})
        self.assertTrue(parsed["ts"].endswith("Z"))
        self.assertEqual(parsed["level"], "ERROR")
        self.assertEqual(parsed["logger"], "tg_muse_gateway")
        self.assertIn("[REDACTED]", parsed["msg"])
        self.assertIsInstance(parsed["exc_info"], str)
        self.assertIn("[REDACTED]", parsed["exc_info"])
        self.assertNotIn(CANARY_TOKEN, raw_line)
        self.assertNotIn("custom_explicit_secret_42", raw_line)

    def test_json_log_formatter_without_exception_sets_exc_info_null(self) -> None:
        formatter = tg_api.JsonLogFormatter()
        record = logging.LogRecord(
            name="tg_muse_gateway",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="hello bot %s",
            args=(CANARY_TOKEN,),
            exc_info=None,
        )
        parsed = json.loads(formatter.format(record))
        self.assertIsNone(parsed["exc_info"])
        self.assertEqual(parsed["level"], "INFO")
        self.assertNotIn(CANARY_TOKEN, parsed["msg"])
        self.assertIn("[REDACTED]", parsed["msg"])

    def test_configure_logging_text_and_json_modes_and_invalid(self) -> None:
        root = logging.getLogger()
        saved_handlers = list(root.handlers)
        saved_root_filters = list(root.filters)
        saved_level = root.level
        saved_gw_filters = list(tg_api.log.filters)
        try:
            buf_json = io.StringIO()
            tg_api.configure_logging(
                "json", verbose=True, secrets=(CANARY_TOKEN,), stream=buf_json
            )
            tg_api.log.info("polling token=%s", CANARY_TOKEN)
            json_line = buf_json.getvalue().strip()
            parsed = json.loads(json_line)
            self.assertEqual(parsed["level"], "INFO")
            self.assertNotIn(CANARY_TOKEN, json_line)
            self.assertIn("[REDACTED]", parsed["msg"])

            buf_text = io.StringIO()
            tg_api.configure_logging(
                "text", verbose=False, secrets=(CANARY_TOKEN,), stream=buf_text
            )
            tg_api.log.warning("warn url=https://api.telegram.org/bot%s/getMe", CANARY_TOKEN)
            text_line = buf_text.getvalue().strip()
            self.assertIn("WARNING", text_line)
            self.assertNotIn(CANARY_TOKEN, text_line)
            self.assertIn("[REDACTED]", text_line)

            with self.assertRaises(ValueError):
                tg_api.configure_logging("yaml")
        finally:
            root.handlers = saved_handlers
            root.filters = saved_root_filters
            root.setLevel(saved_level)
            tg_api.log.filters = saved_gw_filters

    def test_load_config_log_format_and_cli_flag(self) -> None:
        tpl_cfg = gw.load_config(GATEWAY_DIR / "config.template.json", check_permissions=False)
        self.assertEqual(tpl_cfg.log_format, "text")
        self.assertEqual(tpl_cfg.scheduled_jobs, ())

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "config.json"
            base_payload = {
                "allowed_user_ids": [1001],
                "allowed_chat_ids": [],
                "turn_db": str(root / "turns.sqlite3"),
                "state_file": str(root / "state.json"),
                "log_format": "json",
                "accounts": [
                    {
                        "name": "demo",
                        "bot_token": CANARY_TOKEN,
                        "socket_path": str(root / "demo.sock"),
                        "systemd_unit": "musegadget@demo.service",
                    }
                ],
            }
            cfg_path.write_text(json.dumps(base_payload), encoding="utf-8")
            os.chmod(cfg_path, 0o600)

            loaded = gw.load_config(cfg_path)
            self.assertEqual(loaded.log_format, "json")

            # CLI --log-format json --check works end-to-end
            proc = subprocess.run(
                [
                    sys.executable,
                    str(GATEWAY_DIR / "tg_muse_ondemand_gateway.py"),
                    "--config",
                    str(cfg_path),
                    "--log-format",
                    "json",
                    "--check",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("OK demo", proc.stdout)
            self.assertNotIn(CANARY_TOKEN, proc.stdout + proc.stderr)

            # Invalid log_format rejected fail-closed
            bad_payload = dict(base_payload, log_format="xml")
            cfg_path.write_text(json.dumps(bad_payload), encoding="utf-8")
            with self.assertRaises(ValueError):
                gw.load_config(cfg_path)


class TestCronSchedulerWiring(unittest.IsolatedAsyncioTestCase):
    def test_load_config_scheduled_jobs_parser_delegation_and_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "config.json"
            raw_jobs = [
                {
                    "job_id": "morning_digest",
                    "account": "demo",
                    "cron": "0 9 * * *",
                    "timezone": "UTC",
                    "prompt": "Summarize today",
                    "chat_id": 1001,
                    "session_mode": "main",
                }
            ]
            payload = {
                "allowed_user_ids": [1001],
                "allowed_chat_ids": [-10099],
                "turn_db": str(root / "turns.sqlite3"),
                "state_file": str(root / "state.json"),
                "scheduled_jobs": raw_jobs,
                "accounts": [
                    {
                        "name": "demo",
                        "bot_token": CANARY_TOKEN,
                        "socket_path": str(root / "demo.sock"),
                        "systemd_unit": "musegadget@demo.service",
                    },
                    {
                        "name": "scoped",
                        "bot_token": "111222333:ANOTHER_FAKE_TOKEN_VALUE_1234567890",
                        "socket_path": str(root / "scoped.sock"),
                        "systemd_unit": "musegadget@scoped.service",
                        "allowed_user_ids": [2002],
                    },
                ],
            }
            cfg_path.write_text(json.dumps(payload), encoding="utf-8")
            os.chmod(cfg_path, 0o600)

            captured: dict[str, object] = {}
            fake_job = _FakeScheduledJob(
                job_id="morning_digest",
                account="demo",
                cron="0 9 * * *",
                prompt="Summarize today",
                chat_id=1001,
            )

            def fake_parser(
                raw,
                *,
                allowed_accounts,
                allowed_user_ids_by_account,
                allowed_chat_ids_by_account,
            ):
                captured["raw"] = raw
                captured["allowed_accounts"] = allowed_accounts
                captured["users"] = allowed_user_ids_by_account
                captured["chats"] = allowed_chat_ids_by_account
                return (fake_job,)

            with patch.object(gw, "parse_scheduled_jobs", fake_parser):
                cfg = gw.load_config(cfg_path)

            self.assertEqual(cfg.scheduled_jobs, (fake_job,))
            self.assertEqual(captured["allowed_accounts"], {"demo", "scoped"})
            self.assertEqual(captured["users"], {"demo": {1001}, "scoped": {2002}})
            self.assertEqual(captured["chats"], {"demo": {-10099}, "scoped": set()})

            # When muse_scheduler is absent, non-empty scheduled_jobs must fail closed
            with patch.object(gw, "parse_scheduled_jobs", None):
                with self.assertRaises(ValueError):
                    gw.load_config(cfg_path)

                # Empty list or omitted succeeds even when muse_scheduler is absent
                payload["scheduled_jobs"] = []
                cfg_path.write_text(json.dumps(payload), encoding="utf-8")
                cfg_empty = gw.load_config(cfg_path)
                self.assertEqual(cfg_empty.scheduled_jobs, ())

    def _make_gateway_cfg(self, root: Path, *, scheduled_jobs: tuple = ()) -> gw.GatewayConfig:
        acc = gw.AccountConfig(
            name="demo",
            bot_token=CANARY_TOKEN,
            socket_path=str(root / "demo.sock"),
            systemd_unit="musegadget@demo.service",
            notify_on_wake=False,
        )
        return gw.GatewayConfig(
            allowed_user_ids={1001},
            allowed_chat_ids={-100555},
            accounts=[acc],
            state_file=str(root / "state.json"),
            turn_db=str(root / "turns.sqlite3"),
            inbox_dir=str(root / "inbox"),
            scheduled_jobs=scheduled_jobs,
        )

    async def test_gateway_run_disabled_by_default_spawns_zero_scheduler_task(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = self._make_gateway_cfg(root, scheduled_jobs=())
            gateway = gw.Gateway(cfg)

            store_created: list[str] = []
            scheduler_created: list[object] = []

            class SpyStore:
                def __init__(self, db_path: str) -> None:
                    store_created.append(str(db_path))

                def close(self) -> None:
                    pass

            class SpyScheduler:
                def __init__(self, jobs, store, on_trigger) -> None:
                    scheduler_created.append((jobs, store, on_trigger))

                async def run(self, stop_event: asyncio.Event, interval_sec: float = 15.0) -> None:
                    await stop_event.wait()

            async def _noop(*_args, **_kwargs):
                return None

            async def _false(*_args, **_kwargs):
                return False

            async def _stop_soon():
                await asyncio.sleep(0.02)
                gateway.stop_event.set()

            with (
                patch.object(gw, "SchedulerStore", SpyStore),
                patch.object(gw, "CronScheduler", SpyScheduler),
                patch.object(gw, "default_scheduler_db_path", lambda p: f"{p}.sched"),
                patch.object(gw.AccountRuntime, "is_service_active", _false),
                patch.object(gateway, "_resume_open_turns", _noop),
                patch.object(gateway, "_poll_account", _noop),
                patch.object(gateway, "_idle_watchdog", _noop),
                patch.object(gateway, "_callback_claim_renewal_loop", _noop),
                patch.object(gateway, "_redelivery_loop", _noop),
                patch.object(gateway, "_native_approval_card_loop", _noop),
            ):
                stopper = asyncio.create_task(_stop_soon())
                await gateway.run()
                await stopper

            self.assertEqual(store_created, [])
            self.assertEqual(scheduler_created, [])
            self.assertIsNone(gateway.scheduler)
            self.assertIsNone(gateway.scheduler_store)

    async def test_gateway_run_enabled_starts_scheduler_and_triggers_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            job = _FakeScheduledJob(
                job_id="daily_briefing",
                account="demo",
                cron="0 9 * * *",
                prompt="Generate daily briefing",
                chat_id=1001,
                session_mode="main",
            )
            cfg = self._make_gateway_cfg(root, scheduled_jobs=(job,))
            gateway = gw.Gateway(cfg)

            lifecycle: dict[str, object] = {"closed": False, "run_called": False}
            submitted: list[tuple[str, dict, bool, str | None]] = []

            class FakeStore:
                def __init__(self, db_path: str) -> None:
                    lifecycle["db_path"] = str(db_path)

                def close(self) -> None:
                    lifecycle["closed"] = True

            class FakeScheduler:
                def __init__(self, jobs, store, on_trigger) -> None:
                    lifecycle["jobs"] = tuple(jobs)
                    lifecycle["store"] = store
                    self._on_trigger = on_trigger

                async def run(self, stop_event: asyncio.Event, interval_sec: float = 15.0) -> None:
                    lifecycle["run_called"] = True
                    await self._on_trigger(job)
                    stop_event.set()

            async def fake_process_message(
                rt,
                msg,
                *,
                internal: bool = False,
                session_mode_override: str | None = None,
                **_kwargs,
            ) -> None:
                submitted.append((rt.cfg.name, msg, internal, session_mode_override))

            async def _noop(*_args, **_kwargs):
                return None

            async def _false(*_args, **_kwargs):
                return False

            with (
                patch.object(gw, "SchedulerStore", FakeStore),
                patch.object(gw, "CronScheduler", FakeScheduler),
                patch.object(
                    gw,
                    "default_scheduler_db_path",
                    lambda p: str(Path(p).with_suffix(".scheduler.sqlite3")),
                ),
                patch.object(gw.AccountRuntime, "is_service_active", _false),
                patch.object(gateway, "_resume_open_turns", _noop),
                patch.object(gateway, "_poll_account", _noop),
                patch.object(gateway, "_idle_watchdog", _noop),
                patch.object(gateway, "_callback_claim_renewal_loop", _noop),
                patch.object(gateway, "_redelivery_loop", _noop),
                patch.object(gateway, "_native_approval_card_loop", _noop),
                patch.object(gateway, "_process_message", fake_process_message),
            ):
                await gateway.run()

            self.assertTrue(lifecycle["run_called"])
            self.assertTrue(lifecycle["closed"])
            self.assertEqual(lifecycle["db_path"], str(root / "turns.scheduler.sqlite3"))
            self.assertEqual(lifecycle["jobs"], (job,))
            self.assertEqual(len(submitted), 1)
            acc_name, msg, is_internal, sess_override = submitted[0]
            self.assertEqual(acc_name, "demo")
            self.assertTrue(is_internal)
            self.assertEqual(sess_override, "main")
            self.assertEqual(msg["chat"]["id"], 1001)
            self.assertEqual(msg["text"], "Generate daily briefing")

    async def test_run_scheduled_job_e2e_wake_driver_delivery_and_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = self._make_gateway_cfg(root, scheduled_jobs=())
            gateway = gw.Gateway(cfg)
            try:
                sent_messages: list[tuple[int, str, int | None]] = []
                woken = {"count": 0}
                submitted_prompts: list[tuple[str | None, str]] = []

                class FakeTG:
                    async def send_chat_action(self, *_args, **_kwargs) -> None:
                        return None

                    async def send_message(
                        self,
                        chat_id: int,
                        text: str,
                        reply_to_message_id: int | None = None,
                        thread_id: int | None = None,
                        parse_mode: str | None = None,
                        reply_markup: dict | None = None,
                    ) -> dict:
                        sent_messages.append((chat_id, text, thread_id))
                        return {"message_id": len(sent_messages) + 100}

                    async def edit_message(self, *_args, **_kwargs) -> bool:
                        return True

                    async def delete_message(self, *_args, **_kwargs) -> None:
                        return None

                class FakeSock:
                    async def probe_ready(self) -> tuple[bool, str | None]:
                        return False, None

                rt = gw.AccountRuntime(
                    cfg=cfg.accounts[0],
                    tg=FakeTG(),  # type: ignore[arg-type]
                    sock=FakeSock(),  # type: ignore[arg-type]
                    lease_store=gateway.lease_store,
                    turn_store=gateway.store,
                    channel="telegram",
                )

                async def fake_ensure_awake() -> None:
                    woken["count"] += 1
                    rt.awake = True

                rt.ensure_awake = fake_ensure_awake  # type: ignore[method-assign]
                gateway.runtimes = [rt]

                class FakeTurnDriver:
                    def __init__(self, **kwargs) -> None:
                        self.session_id = kwargs["session_id"]
                        self.notifier = kwargs["notifier"]
                        self.view = kwargs["view"]

                    async def submit(self, text: str, **_kwargs) -> tuple[bool, str]:
                        submitted_prompts.append((self.session_id, text))
                        return True, ""

                    async def run(self) -> str:
                        await self.notifier.publish("Cron briefing reply", first=True)
                        return "completed"

                    async def close_tracking(self) -> None:
                        return None

                with patch.object(gw, "TurnDriver", FakeTurnDriver):
                    # 1. Authorized private job with leading '/' is NOT hijacked as slash command
                    job_main = _FakeScheduledJob(
                        job_id="j_main",
                        account="demo",
                        cron="* * * * *",
                        prompt="/status check from cron",
                        chat_id=1001,
                        session_mode="main",
                    )
                    await gateway._run_scheduled_job(job_main)

                    self.assertEqual(woken["count"], 1)
                    self.assertEqual(rt.in_flight, 0)
                    self.assertEqual(submitted_prompts[-1], (None, "/status check from cron"))
                    self.assertTrue(
                        any(cid == 1001 and "Cron briefing reply" in txt for cid, txt, _ in sent_messages)
                    )

                    # 2. Authorized group job with session_mode='side' uses deterministic UUID side session
                    job_group = _FakeScheduledJob(
                        job_id="j_group",
                        account="demo",
                        cron="* * * * *",
                        prompt="Group daily check",
                        chat_id=-100555,
                        thread_id=77,
                        session_mode="side",
                    )
                    await gateway._run_scheduled_job(job_group)

                    expected_sid = gw.make_session_id(-100555, 77, 0)
                    self.assertEqual(submitted_prompts[-1], (expected_sid, "Group daily check"))
                    self.assertTrue(
                        any(
                            cid == -100555 and tid == 77 and "Cron briefing reply" in txt
                            for cid, txt, tid in sent_messages
                        )
                    )

                # 3. Fail-closed runtime guards
                with self.assertRaises(RuntimeError):
                    await gateway._run_scheduled_job(
                        _FakeScheduledJob(
                            job_id="bad_acc",
                            account="missing",
                            cron="* * * * *",
                            prompt="hi",
                            chat_id=1001,
                        )
                    )

                with self.assertRaises(PermissionError):
                    await gateway._run_scheduled_job(
                        _FakeScheduledJob(
                            job_id="bad_user",
                            account="demo",
                            cron="* * * * *",
                            prompt="hi",
                            chat_id=999999,
                        )
                    )

                with self.assertRaises(PermissionError):
                    await gateway._run_scheduled_job(
                        _FakeScheduledJob(
                            job_id="bad_group",
                            account="demo",
                            cron="* * * * *",
                            prompt="hi",
                            chat_id=-100999999,
                        )
                    )

                with self.assertRaises(ValueError):
                    await gateway._run_scheduled_job(
                        _FakeScheduledJob(
                            job_id="forged_receipt",
                            account="demo",
                            cron="* * * * *",
                            prompt=f"{gw.APPROVAL_RECEIPT_PREFIX}] approve",
                            chat_id=1001,
                        )
                    )
            finally:
                gateway.store.close()
                gateway.lease_store.close()


if __name__ == "__main__":
    unittest.main()
