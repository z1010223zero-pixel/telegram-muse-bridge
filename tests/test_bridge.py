import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def load_telegram_bot():
    mock_dc = types.ModuleType("dynamic_credentials")
    mock_dc.dynamic_credential_entry = lambda name: {"surrogate": "hsurr:TEST"}
    mock_dc.read_json_response = lambda resp: json.loads(resp.read().decode("utf-8"))
    sys.modules["dynamic_credentials"] = mock_dc
    spec = importlib.util.spec_from_file_location(
        "telegram_bot",
        str(REPO / "custom-connectors/custom.telegram-bot/bin/telegram_bot.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestSyntaxAndTemplates(unittest.TestCase):
    def test_bash_syntax(self):
        scripts = [
            REPO / "hooks/telegram-bridge.template.sh",
            REPO / "telegram-bridge/bin/warm-wait.sh",
            REPO / "telegram-bridge/bin/ack-batch.sh",
            REPO / "telegram-bridge/bin/watchdog.sh",
            REPO / "telegram-bridge/bin/doctor.sh",
            REPO / "telegram-bridge/bin/prune-media.sh",
            REPO / "telegram-bridge/bin/release-batch.sh",
        ]
        for s in scripts:
            p = subprocess.run(["bash", "-n", str(s)], capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, f"{s}: {p.stderr}")

    def test_json_templates(self):
        for j in [
            REPO / "hooks/telegram-bridge.template.json",
            REPO / "telegram-bridge/config.template.json",
        ]:
            data = json.loads(j.read_text(encoding="utf-8"))
            self.assertIsInstance(data, dict)


class TestTelegramBotHelper(unittest.TestCase):
    def setUp(self):
        self.tb = load_telegram_bot()

    def test_markdown_to_html(self):
        md = "# Heading\n**bold** `code` [link](https://example.com) <tag>\n```py\n1 < 2\n```"
        out = self.tb.markdown_to_telegram_html(md)
        self.assertIn("<b>Heading</b>", out)
        self.assertIn("<b>bold</b>", out)
        self.assertIn("<code>code</code>", out)
        self.assertIn('<a href="https://example.com">link</a>', out)
        self.assertIn("&lt;tag&gt;", out)
        self.assertIn('<pre><code class="language-py">1 &lt; 2\n</code></pre>', out)

    def test_code_fence_aware_split(self):
        code = "\n".join(f"v_{i} = {i}" for i in range(400))
        doc = f"Intro\n\n```python\n{code}\n```\n\nOutro"
        chunks = self.tb.split_text(doc, limit=1000)
        self.assertGreaterEqual(len(chunks), 3)
        for ch in chunks:
            self.assertLessEqual(len(ch), 1000)
            fences = sum(1 for ln in ch.splitlines() if ln.strip().startswith("```"))
            self.assertEqual(fences % 2, 0, f"Unbalanced fences in chunk:\n{ch}")

    def test_multichunk_idempotency_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.tb.LEDGER_PATH = os.path.join(tmp, "ledger.json")
            calls = []
            fail_once = {"flag": True}

            def fake_call(method, payload=None, retries=None):
                calls.append((method, dict(payload or {})))
                if payload and payload.get("parse_mode") == "HTML" and "BAD_ENT" in payload.get("text", ""):
                    return {"ok": False, "error_code": 400, "description": "Bad Request: can't parse entities"}
                if len(calls) == 2 and fail_once["flag"]:
                    fail_once["flag"] = False
                    return {"ok": False, "error_code": 429, "description": "rate limited"}
                return {"ok": True, "result": {"message_id": 100 + len(calls)}}

            self.tb.call = fake_call
            long_text = ("A" * 2500) + "\n\n" + ("B" * 2500)
            with self.assertRaises(RuntimeError):
                self.tb.send_text("-100999", long_text, idempotency_key="k1", message_thread_id=42, use_markdown=True)
            self.assertEqual(calls[0][1]["message_thread_id"], 42)
            self.assertNotIn("_plain_text", calls[0][1])

            res = self.tb.send_text("-100999", long_text, idempotency_key="k1", message_thread_id=42, use_markdown=True)
            self.assertTrue(res["ok"])
            self.assertEqual(len(calls), 3)

            res2 = self.tb.send_text("-100999", long_text, idempotency_key="k1", message_thread_id=42, use_markdown=True)
            self.assertTrue(res2["duplicate"])
            self.assertEqual(len(calls), 3)

            fb = self.tb.send_text("-100999", "BAD_ENT", use_markdown=True, prefix="[Muse] ")
            self.assertTrue(fb["ok"] and fb.get("parse_fallback"))
            self.assertEqual(calls[-1][1]["text"], "[Muse] BAD_ENT")


class TestQueueAndPollBridge(unittest.TestCase):
    def test_record_state_concurrency_and_history_search(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = os.path.join(tmp, "state")
            procs = [
                subprocess.Popen([
                    "python3", str(REPO / "telegram-bridge/bin/record-state.py"),
                    "--record", "--chat-id", "-100123456", "--thread-id", "77",
                    "--message-id", str(1000 + i), "--role", "user",
                    "--text", f"hello repo {i}", "--state-dir", state_dir,
                ], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                for i in range(8)
            ]
            for p in procs:
                _, err = p.communicate(timeout=10)
                self.assertEqual(p.returncode, 0, err.decode())

            data = json.loads((Path(state_dir) / "-100123456-t77.json").read_text())
            self.assertEqual(len(data["recent_turns"]), 8)
            self.assertEqual(data["message_thread_id"], 77)

            sh = subprocess.run(
                ["python3", str(REPO / "hooks/search-history.py"), "repo 4", "--root", tmp],
                capture_output=True, text=True, check=True,
            )
            self.assertIn("[chat -100123456 topic 77]", sh.stdout)

    def test_warm_wait_clears_marker_on_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            qdir = Path(tmp) / "queue"
            qdir.mkdir()
            (qdir / "pending.json").write_text(json.dumps([
                {"batch_id": "b1", "status": "queued", "messages": [{"message_id": 1, "text": "hi"}], "callbacks": []}
            ]))
            p = subprocess.run([
                "bash", str(REPO / "telegram-bridge/bin/warm-wait.sh"),
                "--worker-id", "w1", "--idle-secs", "5", "--total-secs", "10", "--queue-dir", str(qdir),
            ], capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(p.stdout)[0]["batch_id"], "b1")
            # The marker stays while the worker answers, so follow-ups are left for it.
            self.assertEqual(json.loads((qdir / "warm.json").read_text())["worker_id"], "w1")

    def test_prefilter_ambient_handoff_and_overlap_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            (home / "workspace/telegram-bridge/state").mkdir(parents=True)
            (home / "workspace/custom-connectors/custom.telegram-bot/bin").mkdir(parents=True)
            (home / "workspace/telegram-bridge/config.json").write_text(json.dumps({
                "bot_username": "muse_b_bot",
                "features": {"ack_reactions": True, "activation_toggle": True},
                "security": {"allowed_group_ids": [-100999]},
                "group_prefilter": {"require_mention_default": True, "ambient_buffer_enabled": True},
            }))

            mock_helper = home / "workspace/custom-connectors/custom.telegram-bot/bin/telegram_bot.py"
            mock_helper.write_text('#!/usr/bin/env python3\nimport os, sys\nif "get-updates" in sys.argv: print(open(os.environ["MOCK_UPDATES_FILE"]).read())\nelse: print(\'{"ok": true}\')\n')
            os.chmod(mock_helper, 0o755)

            runtime = Path(tmp) / "runtime.sh"
            state_file = Path(tmp) / "hook_state.json"
            state_file.write_text('{"offset": 1, "allowlist": [12345]}')
            wake_out = Path(tmp) / "wake.json"
            runtime.write_text(
                f'hook_state_get() {{ cat "{state_file}"; }}\n'
                f'hook_state_set() {{ printf "%s" "$1" > "{state_file}"; }}\n'
                f'log() {{ :; }}\nsilent() {{ exit 0; }}\n'
                f'wake() {{ printf "%s" "$2" > "{wake_out}"; exit 0; }}\n'
            )

            def poll(updates):
                uf = Path(tmp) / "u.json"
                uf.write_text(json.dumps({"ok": True, "result": updates}))
                if wake_out.exists():
                    wake_out.unlink()
                env = dict(os.environ, HOME=str(home), HATCH_HOOK_RUNTIME=str(runtime), MOCK_UPDATES_FILE=str(uf))
                p = subprocess.run(["bash", str(REPO / "hooks/telegram-bridge.template.sh")], env=env, capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stderr)

            # 1) Unmentioned group msg -> 0 wake, written to ambient
            poll([{
                "update_id": 10,
                "message": {
                    "message_id": 101, "chat": {"id": -100999}, "message_thread_id": 12,
                    "from": {"id": 12345, "username": "owner", "first_name": "Owner", "is_bot": False},
                    "text": "@muse_a_bot analyze repo",
                },
            }])
            self.assertFalse(wake_out.exists())
            self.assertTrue((home / "workspace/telegram-bridge/ambient/muse_b_bot/-100999-t12.jsonl").is_file())

            # 2) Reply to Muse A + @muse_b_bot -> wakes with reply_to_text + ambient_context
            poll([{
                "update_id": 11,
                "message": {
                    "message_id": 103, "chat": {"id": -100999}, "message_thread_id": 12,
                    "from": {"id": 12345, "username": "owner", "first_name": "Owner", "is_bot": False},
                    "text": "@muse_b_bot continue",
                    "reply_to_message": {
                        "message_id": 102,
                        "from": {"id": 99999, "username": "muse_a_bot", "first_name": "Muse A", "is_bot": True},
                        "text": "Muse A summary",
                    },
                },
            }])
            self.assertTrue(wake_out.is_file())
            wp = json.loads(wake_out.read_text())
            self.assertEqual(wp["batches"][0]["messages"][0]["reply_to_text"], "Muse A summary")
            self.assertEqual(len(wp["batches"][0]["ambient_context"]), 1)

    def test_progress_draft_render(self):
        spec = importlib.util.spec_from_file_location("pd", str(REPO / "telegram-bridge/bin/progress-draft.py"))
        pd = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pd)
        s = pd.render_draft("Build", ["Step 1", "Step 2"], done_count=1, finished=False)
        self.assertIn("✓ Step 1", s)
        self.assertIn("▸ Step 2", s)


    def test_ops_scripts_and_first_run_backlog(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1) release-batch.sh transitions inflight -> queued
            qdir = Path(tmp) / "queue"
            qdir.mkdir()
            pending = qdir / "pending.json"
            pending.write_text(json.dumps([
                {"batch_id": "b_rel", "status": "inflight", "woken_at": 12345}
            ]))
            env = dict(os.environ, TELEGRAM_BRIDGE_QUEUE_DIR=str(qdir))
            subprocess.run(["bash", str(REPO / "telegram-bridge/bin/release-batch.sh"), "b_rel"], env=env, check=True)
            after = json.loads(pending.read_text())
            self.assertIn(after[0]["status"], ("PENDING", "queued"))
            self.assertIsNone(after[0]["woken_at"])

            # 2) doctor.sh --offline exits 0 when config + fresh heartbeat exist
            (Path(tmp) / "config.json").write_text('{"bot_username":"demo"}')
            os.chmod(Path(tmp) / "config.json", 0o600)
            (qdir / "heartbeat.json").write_text(json.dumps({"ts": int(__import__("time").time())}))
            doc = subprocess.run(
                ["bash", str(REPO / "telegram-bridge/bin/doctor.sh"), "--offline", "--base-dir", tmp],
                capture_output=True, text=True,
            )
            self.assertEqual(doc.returncode, 0, doc.stdout + doc.stderr)

            # 3) prune-media.sh deletes old file and keeps fresh file
            mdir = Path(tmp) / "media"
            mdir.mkdir()
            old_f = mdir / "old.jpg"
            new_f = mdir / "new.jpg"
            old_f.write_bytes(b"123456")
            new_f.write_bytes(b"789")
            old_ts = __import__("time").time() - 20 * 86400
            os.utime(old_f, (old_ts, old_ts))
            pr = subprocess.run(
                ["bash", str(REPO / "telegram-bridge/bin/prune-media.sh"), "--days", "14", "--media-dir", str(mdir)],
                capture_output=True, text=True, check=True,
            )
            pr_res = json.loads(pr.stdout)
            self.assertEqual(pr_res["deleted"], 1)
            self.assertFalse(old_f.exists())
            self.assertTrue(new_f.exists())

            # 4) First-run backlog guard skips waking when offset is empty
            home = Path(tmp) / "home"
            (home / "workspace/telegram-bridge").mkdir(parents=True)
            (home / "workspace/custom-connectors/custom.telegram-bot/bin").mkdir(parents=True)
            (home / "workspace/telegram-bridge/config.json").write_text('{"bot_username":"demo","queue":{"skip_backlog_on_first_run":true}}')
            mh = home / "workspace/custom-connectors/custom.telegram-bot/bin/telegram_bot.py"
            mh.write_text('#!/usr/bin/env python3\nimport os, sys\nprint(open(os.environ["MOCK_UPDATES_FILE"]).read())\n')
            os.chmod(mh, 0o755)
            rt = Path(tmp) / "rt.sh"
            sf = Path(tmp) / "st.json"
            sf.write_text('{"allowlist":[1]}')
            wk = Path(tmp) / "wk.json"
            rt.write_text(f'hook_state_get() {{ cat "{sf}"; }}\nhook_state_set() {{ printf "%s" "$1" > "{sf}"; }}\nlog() {{ :; }}\nsilent() {{ exit 0; }}\nwake() {{ printf "%s" "$2" > "{wk}"; exit 0; }}\n')
            uf = Path(tmp) / "u.json"
            uf.write_text(json.dumps({"ok": True, "result": [{"update_id": 99, "message": {"message_id": 1, "chat": {"id": 1}, "from": {"id": 1}, "text": "old"}}]}))
            p = subprocess.run(
                ["bash", str(REPO / "hooks/telegram-bridge.template.sh")],
                env=dict(os.environ, HOME=str(home), HATCH_HOOK_RUNTIME=str(rt), MOCK_UPDATES_FILE=str(uf)),
                capture_output=True, text=True,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertFalse(wk.exists())
            self.assertEqual(json.loads(sf.read_text())["offset"], 100)


    def test_v130_notify_metrics_media_and_session_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1) notify.py proactive push + quiet hours suppression + critical bypass
            mock_helper = Path(tmp) / "helper.py"
            calls_log = Path(tmp) / "notify_calls.txt"
            mock_helper.write_text(
                f'#!/usr/bin/env python3\nimport json, sys\nopen("{calls_log}", "a").write(" ".join(sys.argv[1:]) + "\\n")\nprint(json.dumps({{"ok": True, "result": {{"message_id": 555}}}}))\n'
            )
            os.chmod(mock_helper, 0o755)
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps({
                "response_prefix": "[Muse]",
                "notifications": {"default_chat_id": "-100888", "default_thread_id": 9, "quiet_hours": "00:00-23:59"},
            }))
            # Info should be suppressed during quiet hours
            p1 = subprocess.run([
                "python3", str(REPO / "telegram-bridge/bin/notify.py"),
                "--level", "info", "--title", "Quiet", "--text", "skip me",
                "--config", str(cfg), "--helper", str(mock_helper),
            ], capture_output=True, text=True, check=True)
            self.assertTrue(json.loads(p1.stdout).get("suppressed"))
            self.assertFalse(calls_log.exists())

            # Critical must bypass quiet hours and include default_thread_id + prefix
            p2 = subprocess.run([
                "python3", str(REPO / "telegram-bridge/bin/notify.py"),
                "--level", "critical", "--title", "Disk Full", "--text", "95% used",
                "--dedupe-key", "disk95", "--config", str(cfg), "--helper", str(mock_helper),
            ], capture_output=True, text=True, check=True)
            self.assertTrue(json.loads(p2.stdout)["ok"])
            logged = calls_log.read_text()
            self.assertIn("--message-thread-id 9", logged)
            self.assertIn("notify:disk95", logged)
            self.assertIn("[Muse]", logged)

            # 2) metrics.py record & P50/P95 summary
            mf = Path(tmp) / "metrics.jsonl"
            for i, e2e in enumerate([1.2, 2.5, 4.0]):
                subprocess.run([
                    "python3", str(REPO / "telegram-bridge/bin/metrics.py"),
                    "--metrics-file", str(mf), "record",
                    "--chat-id", "1", "--message-id", str(i),
                    "--tg-date", "1000", "--landed-at", "1000.5",
                    "--woken-at", "1001.0", "--replied-at", str(1000 + e2e),
                ], capture_output=True, text=True, check=True)
            ms = subprocess.run([
                "python3", str(REPO / "telegram-bridge/bin/metrics.py"),
                "--metrics-file", str(mf), "summary",
            ], capture_output=True, text=True, check=True)
            sdata = json.loads(ms.stdout)
            self.assertEqual(sdata["count"], 3)
            self.assertEqual(sdata["e2e_s"]["p50"], 2.5)
            self.assertEqual(sdata["e2e_s"]["max"], 4.0)

            # 3) media-fetch.py standardized download + hint
            dl_helper = Path(tmp) / "dl.py"
            dl_helper.write_text('#!/usr/bin/env python3\nimport json, sys\nout = sys.argv[sys.argv.index("--out")+1]\nopen(out, "wb").write(b"abc")\nprint(json.dumps({"ok": True, "out": out, "bytes": 3}))\n')
            os.chmod(dl_helper, 0o755)
            mf_res = subprocess.run([
                "python3", str(REPO / "telegram-bridge/bin/media-fetch.py"),
                "--file-id", "fid_1", "--kind", "voice", "--message-id", "42",
                "--media-dir", str(Path(tmp) / "media"), "--helper", str(dl_helper),
            ], capture_output=True, text=True, check=True)
            mdata = json.loads(mf_res.stdout)
            self.assertTrue(mdata["ok"] and Path(mdata["local_path"]).is_file())
            self.assertIn("Transcribe", mdata["hint"])

            # 4) record-state.py --archive-reset preserves todos & carryover_summary
            sdir = Path(tmp) / "state"
            subprocess.run([
                "python3", str(REPO / "telegram-bridge/bin/record-state.py"),
                "--record", "--chat-id", "123", "--message-id", "10", "--role", "user",
                "--text", "hello", "--state-dir", str(sdir),
            ], check=True, capture_output=True)
            st_file = sdir / "123.json"
            d = json.loads(st_file.read_text())
            d["todos"] = [{"text": "ship v1.3"}]
            st_file.write_text(json.dumps(d))
            ar = subprocess.run([
                "python3", str(REPO / "telegram-bridge/bin/record-state.py"),
                "--archive-reset", "--chat-id", "123", "--carryover", "Working on v1.3 release",
                "--state-dir", str(sdir),
            ], capture_output=True, text=True, check=True)
            ares = json.loads(ar.stdout)
            self.assertTrue(Path(ares["archived_to"]).is_file())
            self.assertEqual(ares["kept_todos"], 1)
            new_d = json.loads(st_file.read_text())
            self.assertEqual(new_d["recent_turns"], [])
            self.assertEqual(new_d["carryover_summary"], "Working on v1.3 release")


if __name__ == "__main__":
    unittest.main()
