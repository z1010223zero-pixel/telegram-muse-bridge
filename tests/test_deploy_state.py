"""Exercise real rsync against a disposable tree with offline preflight stubs."""
import os
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("rsync") and shutil.which("bash"), "needs bash and rsync")
class DeployState(unittest.TestCase):
    def test_local_files_and_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / "source"
            target = base / "target"
            src = source / "gadget-gateway"
            dst = target / "gadget-gateway"
            src.mkdir(parents=True)
            dst.mkdir(parents=True)
            for name in ("muse_doctor.py", "tg_muse_ondemand_gateway.py"):
                (src / name).write_text("pass\n")
            for name in ("voice_entry.py", "voice_live_worker.py"):
                (src / name).write_text("replacement")
                (dst / name).write_text("private")
            backup = dst / "gateway.py.bak-v3"
            backup.touch(mode=0o600)
            backup.chmod(0o666)
            config = base / "config.json"
            config.touch(mode=0o600)
            (dst / "link.py.bak").symlink_to(config)
            (target / "VERSION").write_text("stale")
            git = ["git", "-C", str(source)]
            subprocess.run(git + ["init", "-q"], check=True)
            subprocess.run(git + ["add", "."], check=True)
            subprocess.run(git + ["-c", "user.name=Test", "-c", "user.email=test@example.org",
                                  "commit", "-qm", "fixture"], check=True)
            rev = subprocess.check_output(git + ["rev-parse", "HEAD"], text=True).strip()
            cmd = ["bash", str(ROOT / "scripts/deploy.sh"), "--repo", str(source),
                   "--target", str(target), "--tg-config", str(config),
                   "--skip-wechat", "--no-chown", "--no-restart"]
            subprocess.run(cmd + ["--dry-run"], check=True)
            self.assertEqual((target / "VERSION").read_text(), "stale")
            self.assertEqual(backup.stat().st_mode & 0o777, 0o666)
            subprocess.run(cmd, check=True)
            # Generic deploy script must NOT mutate arbitrary host backup files
            self.assertEqual(backup.stat().st_mode & 0o777, 0o666)
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)
            manifest = json.loads((target / "DEPLOYMENT.json").read_text())
            self.assertEqual((target / "VERSION").read_text().strip(), rev)
            self.assertEqual(manifest["revision"], rev)
            for name in ("voice_entry.py", "voice_live_worker.py"):
                self.assertEqual((dst / name).read_text(), "private")
                self.assertEqual(manifest["module_sha256"]["gadget-gateway/" + name],
                                 hashlib.sha256(b"private").hexdigest())

            # Failure after sync must restore the previous revision and both
            # service states, including a newly added module disappearing.
            (src / "added.py").write_text("pass")
            (src / "muse_doctor.py").write_text(
                "import sys\nraise SystemExit(2 if 'health' in sys.argv else 0)\n")
            (source / "wechat-bridge").mkdir()
            (source / "wechat-bridge" / "service.py").write_text("pass")
            fake = base / "systemctl"
            fake.write_text('#!/bin/sh\necho "$@" >> "$CALLS"\n')
            fake.chmod(0o700)
            cmd.remove("--skip-wechat")
            cmd.remove("--no-restart")
            cmd += ["--wechat-config", str(config), "--wechat-python", "/usr/bin/python3"]
            calls = base / "calls"
            env = dict(os.environ, PATH=str(base) + ":" + os.environ["PATH"], CALLS=str(calls))
            result = subprocess.run(cmd, env=env, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Restored previous files", result.stderr)
            self.assertFalse((dst / "added.py").exists())
            self.assertFalse((target / "wechat-bridge").exists())
            self.assertEqual((dst / "muse_doctor.py").read_text(), "pass\n")
            self.assertEqual((target / "VERSION").read_text().strip(), rev)
            for unit in ("tg-muse-gateway.service", "wechat-muse-bridge.service"):
                self.assertIn("start " + unit, calls.read_text().splitlines())

            # Repeated successful deployments rotate .rollback.* snapshots to keep at most 3
            (src / "muse_doctor.py").write_text("pass\n")
            ok_cmd = ["bash", str(ROOT / "scripts/deploy.sh"), "--repo", str(source),
                      "--target", str(target), "--tg-config", str(config),
                      "--skip-wechat", "--no-chown", "--no-restart"]
            for _ in range(4):
                subprocess.run(ok_cmd, check=True)
            snapshots = [p for p in target.glob(".rollback.*") if p.is_dir()]
            self.assertEqual(len(snapshots), 3)

    def test_stale_gap_review_is_copy_only_and_atomic(self):
        import sqlite3
        import sys
        from contextlib import closing
        sys.path.insert(0, str(ROOT / "scripts"))
        self.addCleanup(sys.path.pop, 0)
        from reconcile_gaps import reconcile
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "input.db"
            output = Path(tmp) / "review.db"
            with closing(sqlite3.connect(source)) as store:
                store.execute("CREATE TABLE subscription_gaps(id INTEGER PRIMARY KEY, "
                              "started_at REAL, ended_at REAL, reason TEXT)")
                store.executemany("INSERT INTO subscription_gaps VALUES (?, ?, NULL, 'gap')",
                                  [(1, 100), (2, 300)])
                store.commit()
            with self.assertRaises(ValueError):
                reconcile(source, output, [1, 2], 200)
            self.assertFalse(output.exists())
            self.assertEqual(reconcile(source, output, [1], 200), {"closed": [1], "still_open": [2]})
            self.assertEqual(len(reconcile(source)), 2)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
