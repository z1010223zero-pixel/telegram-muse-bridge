"""Exercise a real Unix descriptor exchange without profile data or network."""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TRANSPORT = ROOT / "gadget-gateway/profile_transport.py"
DIGEST = "a" * 64


@unittest.skipUnless(sys.platform == "linux", "Linux systemd integration")
class Isolation(unittest.TestCase):
    def test_render_isolated_units(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "bindings.json"
            config.write_text(json.dumps([dict(
                channels=["telegram", "wechat"], unit="musegadget@demo.service",
                profile="muse-wake-demo", sha256=DIGEST)]))
            out = Path(tmp) / "units"
            subprocess.run([sys.executable, str(ROOT / "scripts/render_isolation.py"),
                            str(config), str(out)], check=True)
            for service, identity in (("tg-muse-gateway", "tg-muse"), ("wechat-muse-bridge", "wechat-muse")):
                content = (out / (service + ".service")).read_text()
                self.assertIn("User=" + identity + "\n", content)
                self.assertIn("NoNewPrivileges=true", content)
                self.assertIn("CapabilityBoundingSet=\n", content)
                self.assertIn("MUSE_PROFILE_TRANSPORT=socket", content)
            wechat_unit = (out / "wechat-muse-bridge.service").read_text()
            self.assertIn("/run/muse-profiles", [
                line for line in wechat_unit.splitlines() if line.startswith("ReadWritePaths=")
            ][0])
            worker_unit = (out / "muse-wake-demo@.service").read_text()
            self.assertIn("User=muse-wake-demo", worker_unit)
            self.assertIn("RuntimeMaxSec=660", worker_unit)
            self.assertIn("Accept=yes", (out / "muse-wake-demo.socket").read_text())
            self.assertIn("musegadget@demo.service", (out / "60-muse-sdk.rules").read_text())

    @unittest.skipIf(getattr(os, "geteuid", lambda: 0)() == 0, "profile transport refuses root")
    def test_worker_stream_and_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / TRANSPORT.name
            shutil.copyfile(TRANSPORT, script)
            (Path(tmp) / "muse_web_control.py").write_text(
                "import sys\nsys.stdout.buffer.write(sys.stdin.buffer.readline())\nsys.exit(13)\n")
            for binding in (DIGEST, "b" * 64):
                parent, child = socket.socketpair()
                with parent, child:
                    with subprocess.Popen([sys.executable, "-I", str(script), "serve", DIGEST],
                                          stdin=child, stderr=subprocess.DEVNULL) as server:
                        child.close()
                        client = subprocess.run([
                            sys.executable, "-c", "import profile_transport as t, socket, sys; "
                            "sys.exit(t.request(socket.socket(fileno=int(sys.argv[1])), sys.argv[2:]))",
                            str(parent.fileno()), "watch-browser", binding],
                            pass_fds=(parent.fileno(),), cwd=tmp, input=b"frame\x00\xff\n",
                            capture_output=True, timeout=8)
                        parent.close()
                        self.assertEqual(server.wait(timeout=5), 0 if binding == DIGEST else 1)
                        if binding == DIGEST:
                            self.assertEqual(client.returncode, 13)
                            self.assertEqual(client.stdout, b"frame\x00\xff\n")
                        else:
                            self.assertNotEqual(client.returncode, 0)
                            self.assertEqual(client.stdout, b"")
