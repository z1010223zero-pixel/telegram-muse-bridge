"""Exercise actual resolver/reply entry points with isolated queues and a fake transport."""
import json
import os
import subprocess
import sys
import time
from unittest.mock import patch

import test_fast_path as fixtures


class ManualResolution(fixtures.Base):
    def setUp(self):
        super().setUp()
        self.bin = fixtures.BIN
        self.ledger = self.base / "ledger.json"
        self.helper = self.base / "helper.py"
        self.helper.write_text(fixtures.FAKE_HELPER)
        self.env = dict(os.environ, TELEGRAM_SEND_LEDGER=str(self.ledger), SENT_LOG=str(self.base / "sent"))
        self.key = "reply:42:2"
        self.messages = [fixtures.message(i) for i in (1, 2, 3)]
        self.op = dict(key=self.key, message_ids=[1, 2], status="unknown", text="frozen", prefix="P:")
        self.b = fixtures.batch("b", *self.messages, worker_id="old", reply_operations=[self.op])

    def q(self, *args, ok=True):
        p = subprocess.run([sys.executable, str(self.bin / "queue_store.py"), "--queue-dir",
                            str(self.queue), *args], capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode == 0, ok, p.stdout+p.stderr)
        return json.loads(p.stdout) if p.stdout.strip() else None

    def resolve(self, outcome, *extra, ok=True):
        return self.q("resolve-reply", "--batch-id", "b", "--key", self.key,
                      "--outcome", outcome, *extra, ok=ok)

    def claim(self):
        r = self.q("poller-claim")
        self.assertEqual(r["status"], "claimed")
        return r["worker_id"]

    def reply(self, worker, *ids, text=""):
        args = [s for i in ids for s in ("--message-id", str(i))]
        p = subprocess.run([sys.executable, str(self.bin / "reply.py"), "--base-dir", str(self.base),
                            "--helper", str(self.helper), "--batch-id", "b", "--worker-id", worker, *args],
                           input=text, capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 0, p.stdout+p.stderr)
        return json.loads(p.stdout)

    def test_partial_sent_keeps_unrelated_message_and_callback(self):
        self.b["callbacks"] = [{"callback_id": "cb", "event_id": "cb:1"}]
        self.seed(self.b)
        self.resolve("sent")
        self.q("mark-done", "--worker-id", "old", "b", ok=False)
        claimed = self.q("poller-claim")
        w = claimed["worker_id"]
        for view in (claimed["batches"][0], fixtures.queue_store.public_batches(self.items())[0]):
            self.assertTrue(view["manually_reconciled"])
            self.assertNotIn("manual_resolutions", view)
        self.q("mark-done", "--worker-id", w, "b", ok=False)
        recovery = self.reply(w, 1)
        self.assertEqual((recovery["remaining_message_ids"], recovery["remaining_callback_ids"]), ([3], ["cb"]))
        self.assertFalse((self.base/"sent").exists())
        self.q("mark-done", "--worker-id", w, "b", ok=False)
        self.assertFalse(self.reply(w, 3, text="third")["acked"])
        self.q("mark-done", "--worker-id", w, "b", ok=False)
        self.q("mark-done", "--worker-id", w, "--handled-callback-id", "cb", "b")
        self.assertEqual(len(json.loads((self.queue/"done.jsonl").read_text())["event_ids"]), 4)

    def test_archive_recovery_is_single_use_and_frozen(self):
        self.b.update(status="DEAD_LETTER", retry_count=4, dead_at=9, messages=self.messages[:2])
        archive = self.queue/"dead_letter.jsonl"
        archive.write_text(json.dumps(self.b)+"\n")
        evidence = json.dumps({"entries":[dict(chat_id="42", key=self.key+":part:0", status="UNKNOWN")]})
        self.ledger.write_text(evidence)
        self.resolve("not-sent", "--from-dead-letter", ok=False)
        self.resolve("not-sent", "--from-dead-letter", "--confirm-none-delivered")
        b = self.items()[0]
        self.assertEqual(b["retry_count"], 0)
        self.assertNotEqual(b["reply_operations"][0]["key"], self.key)
        w = self.claim()
        self.assertTrue(self.reply(w, 2, text="ignored changed grouping")["acked"])
        sent = json.loads((self.base/"sent").read_text())
        self.assertEqual((sent["text"], sent["prefix"], sent["idempotency_key"]), ("frozen","P:",b["reply_operations"][0]["key"]))
        self.assertEqual(self.ledger.read_text(), evidence)
        self.resolve("not-sent", "--from-dead-letter", "--confirm-none-delivered", ok=False)
        self.assertEqual(json.loads(archive.read_text()), self.b)

    def test_known_sent_chunk_refuses_replay(self):
        self.seed(self.b)
        self.ledger.write_text(json.dumps({"entries":[dict(chat_id="42", key=self.key+":part:1", status="SENT", ts=0)]}))
        self.resolve("not-sent", "--confirm-none-delivered", ok=False)
        self.assertEqual(self.items()[0]["reply_operations"], [self.op])

    def test_no_resolution_during_real_reply_lock(self):
        self.b["reply_operations"] = []
        self.seed(self.b)
        self.helper.write_text("import os,time,pathlib\ndef send_text(*a,**kw):\n p=pathlib.Path(os.environ['BARRIER']); (p/'active').touch()\n while not (p/'release').exists(): time.sleep(.01)\n return {'ok': True,'result':{'message_id':100}}\n")
        cmd = [sys.executable, str(self.bin/"reply.py"), "--batch-id","b","--worker-id","old","--message-id","2",
               "--base-dir",str(self.base),"--helper",str(self.helper)]
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env=dict(self.env,BARRIER=str(self.base)))
        try:
            p.stdin.write(b"hello")
            p.stdin.close()
            p.stdin = None
            deadline = time.monotonic()+5
            while not (self.base/"active").exists() and time.monotonic()<deadline:
                time.sleep(.01)
            self.assertTrue((self.base/"active").exists())
            self.resolve("not-sent", "--confirm-none-delivered", ok=False)
            self.assertEqual(self.items()[0]["reply_operations"][0]["status"], "sending")
        finally:
            (self.base/"release").touch()
            out, err = p.communicate(timeout=5)
        self.assertEqual(p.returncode, 0, out+err)

    def test_interrupted_archive_restore_is_not_claimed_and_can_resume(self):
        qs = fixtures.queue_store
        self.b.update(status="DEAD_LETTER", dead_at=9)
        (self.queue/"dead_letter.jsonl").write_text(json.dumps(self.b)+"\n")
        write = qs._atomic_write_json
        for fail_at in (2, 3):  # receipt write, then final publication
            for f in (self.queue/"resolution-receipts").glob("*.json"):
                f.unlink()
            self.seed()
            count = 0
            def interrupted(path, data):
                nonlocal count
                count += 1
                if count == fail_at:
                    raise OSError("simulated power interruption")
                return write(path, data)
            with patch.object(qs, "_atomic_write_json", side_effect=interrupted):
                self.assertEqual(qs.cmd_resolve_reply(str(self.queue),"b",self.key,"sent",4,True),1)
            self.assertEqual(self.items()[0]["status"],"RESTORING")
            self.assertEqual(self.q("poller-claim")["status"],"empty")
            self.resolve("sent","--from-dead-letter")
            self.assertEqual(len(self.items()),1)
            self.assertEqual(self.items()[0]["status"],"PENDING")
