#!/usr/bin/env python3
"""Offline unit tests for P0 CI workflow and Docker Compose healthcheck hardening.

Designed to run strictly on the Python standard library (no PyYAML required),
while also validating with ``yaml.safe_load`` when PyYAML is available.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
COMPOSE_FILE = REPO_ROOT / "docker-compose.yml"
DOCTOR_SCRIPT = REPO_ROOT / "gadget-gateway" / "muse_doctor.py"
HOOK_SCRIPT = REPO_ROOT / "hooks" / "telegram-bridge.template.sh"
DEPLOY_SCRIPT = REPO_ROOT / "scripts" / "deploy.sh"


# ---------------------------------------------------------------------------
# Minimal strict stdlib YAML loader (subset used by GitHub Actions & Compose)
# ---------------------------------------------------------------------------

def _strip_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def _split_flow_items(inner: str) -> list[str]:
    items: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    depth = 0
    for ch in inner:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_double:
            buf.append(ch)
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
        elif not in_single and not in_double and ch in "[{":
            depth += 1
            buf.append(ch)
        elif not in_single and not in_double and ch in "]}":
            depth -= 1
            buf.append(ch)
        elif not in_single and not in_double and depth == 0 and ch == ",":
            items.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _parse_scalar(raw: str) -> Any:
    s = raw.strip()
    if s == "":
        return ""
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in _split_flow_items(inner)]
    if s.startswith('"') and s.endswith('"'):
        return json.loads(s)
    if s.startswith("'") and s.endswith("'"):
        return s[1:-1].replace("''", "'")
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "~"):
        return None
    if re.fullmatch(r"-?[0-9]+", s):
        return int(s)
    return s


def _split_key_value(text: str) -> tuple[str, str] | None:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            if idx + 1 == len(text) or text[idx + 1].isspace():
                key = text[:idx].strip()
                if (key.startswith('"') and key.endswith('"')) or (
                    key.startswith("'") and key.endswith("'")
                ):
                    key = str(_parse_scalar(key))
                val = text[idx + 1 :].strip()
                return key, val
    return None


def _parse_yaml_stdlib(content: str) -> Any:
    if "\t" in content:
        raise ValueError("Tab character found in YAML indentation/content")

    raw_lines = content.splitlines()
    lines: list[tuple[int, str]] = []
    for raw in raw_lines:
        cleaned = _strip_comment(raw).rstrip()
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        lines.append((indent, cleaned[indent:]))

    def parse_block(idx: int, base_indent: int) -> tuple[Any, int]:
        if idx >= len(lines):
            return None, idx
        indent, text = lines[idx]
        if text.startswith("- ") or text == "-":
            return parse_seq(idx, indent)
        return parse_map(idx, indent)

    def parse_literal_block(idx: int, parent_indent: int) -> tuple[str, int]:
        # Consume lines from raw_lines? Easier: reconstruct from lines with indent > parent_indent
        buf: list[str] = []
        block_indent: int | None = None
        while idx < len(lines):
            ind, txt = lines[idx]
            if ind <= parent_indent:
                break
            if block_indent is None:
                block_indent = ind
            buf.append((" " * max(0, ind - block_indent)) + txt)
            idx += 1
        return "\n".join(buf) + ("\n" if buf else ""), idx

    def parse_seq(idx: int, seq_indent: int) -> tuple[list[Any], int]:
        out: list[Any] = []
        while idx < len(lines):
            ind, txt = lines[idx]
            if ind < seq_indent:
                break
            if ind != seq_indent or not (txt.startswith("- ") or txt == "-"):
                break
            rest = txt[2:].strip() if txt.startswith("- ") else ""
            idx += 1
            if not rest:
                if idx < len(lines) and lines[idx][0] > seq_indent:
                    val, idx = parse_block(idx, lines[idx][0])
                    out.append(val)
                else:
                    out.append(None)
                continue
            kv = _split_key_value(rest)
            if kv is not None:
                k, v = kv
                item_indent = seq_indent + 2
                item_map: dict[str, Any] = {}
                if v == "|":
                    item_map[k], idx = parse_literal_block(idx, seq_indent)
                elif v == "":
                    if idx < len(lines) and lines[idx][0] > seq_indent:
                        item_map[k], idx = parse_block(idx, lines[idx][0])
                    else:
                        item_map[k] = None
                else:
                    item_map[k] = _parse_scalar(v)
                while idx < len(lines) and lines[idx][0] >= item_indent:
                    if lines[idx][0] != item_indent:
                        raise ValueError(
                            f"Unexpected indentation inside sequence mapping: {lines[idx]}"
                        )
                    sub_kv = _split_key_value(lines[idx][1])
                    if sub_kv is None:
                        raise ValueError(f"Expected mapping entry at: {lines[idx]}")
                    sk, sv = sub_kv
                    idx += 1
                    if sv == "|":
                        item_map[sk], idx = parse_literal_block(idx, item_indent)
                    elif sv == "":
                        if idx < len(lines) and lines[idx][0] > item_indent:
                            item_map[sk], idx = parse_block(idx, lines[idx][0])
                        else:
                            item_map[sk] = None
                    else:
                        item_map[sk] = _parse_scalar(sv)
                out.append(item_map)
            else:
                out.append(_parse_scalar(rest))
        return out, idx

    def parse_map(idx: int, map_indent: int) -> tuple[dict[str, Any], int]:
        out: dict[str, Any] = {}
        while idx < len(lines):
            ind, txt = lines[idx]
            if ind < map_indent:
                break
            if ind != map_indent:
                raise ValueError(f"Unexpected indentation at: {lines[idx]}")
            kv = _split_key_value(txt)
            if kv is None:
                raise ValueError(f"Expected mapping key:value at: {lines[idx]}")
            k, v = kv
            idx += 1
            if v == "|":
                out[k], idx = parse_literal_block(idx, map_indent)
            elif v == "":
                if idx < len(lines) and lines[idx][0] > map_indent:
                    out[k], idx = parse_block(idx, lines[idx][0])
                else:
                    out[k] = None
            else:
                out[k] = _parse_scalar(v)
        return out, idx

    data, end_idx = parse_block(0, 0)
    if end_idx != len(lines):
        raise ValueError(f"Trailing unparsed YAML at line index {end_idx}: {lines[end_idx]}")
    return data


def _load_yaml_checked(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    data = _parse_yaml_stdlib(text)
    if not isinstance(data, dict):
        raise AssertionError(f"Top-level YAML in {path} must be a mapping")
    try:
        import yaml  # type: ignore[import-not-found]
    except ImportError:
        pass
    else:
        pyyaml_data = yaml.safe_load(text)
        if not isinstance(pyyaml_data, dict):
            raise AssertionError(f"PyYAML failed to parse {path} as a mapping")
    return data


def _compileall_targets(run_cmd: str) -> set[str]:
    for line in run_cmd.splitlines():
        line = line.strip()
        if "compileall" not in line:
            continue
        tokens = shlex.split(line)
        if "compileall" in tokens:
            idx = tokens.index("compileall")
            targets = [t.rstrip("/") for t in tokens[idx + 1 :] if not t.startswith("-")]
            return set(targets)
    return set()


def _repo_python_top_dirs() -> set[str]:
    dirs: set[str] = set()
    for py_file in REPO_ROOT.rglob("*.py"):
        rel = py_file.relative_to(REPO_ROOT)
        if any(part.startswith(".") or part == "__pycache__" for part in rel.parts):
            continue
        if len(rel.parts) >= 2:
            dirs.add(rel.parts[0])
    return dirs


class TestCIWorkflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ci = _load_yaml_checked(CI_WORKFLOW)
        cls.jobs = cls.ci["jobs"]

    def test_workflow_metadata_and_required_test_job_name_preserved(self) -> None:
        # CRITICAL: branch protection on main requires the check name "CI / test"
        self.assertEqual(self.ci.get("name"), "CI")
        triggers = self.ci.get("on")
        self.assertIsInstance(triggers, dict)
        self.assertIn("push", triggers)
        self.assertIn("pull_request", triggers)
        self.assertIn("main", triggers["push"]["branches"])
        self.assertIn("main", triggers["pull_request"]["branches"])

        self.assertIn("test", self.jobs)
        test_job = self.jobs["test"]
        # Ensure `name:` does not rename the required `test` job check
        self.assertNotIn("name", test_job)

    def test_main_test_job_compileall_includes_scripts_and_all_suites(self) -> None:
        steps = self.jobs["test"]["steps"]
        run_cmds = [s["run"] for s in steps if isinstance(s, dict) and "run" in s]
        all_runs = "\n".join(run_cmds)

        compile_cmds = [cmd for cmd in run_cmds if "compileall" in cmd]
        self.assertEqual(len(compile_cmds), 1)
        targets = _compileall_targets(compile_cmds[0])
        self.assertIn("scripts", targets)
        for required_dir in (
            "telegram-bridge",
            "gadget-gateway",
            "custom-connectors",
            "tests",
            "wechat-bridge",
            "scripts",
        ):
            self.assertIn(required_dir, targets)

        self.assertIn("wechat-bridge/requirements.txt", all_runs)
        self.assertIn("unittest discover -s gadget-gateway/tests", all_runs)
        self.assertIn("unittest discover -s tests", all_runs)
        self.assertIn("gadget-gateway/tests/test_turn_driver.py", all_runs)
        self.assertIn("gadget-gateway/tests/test_socket_io.py", all_runs)
        self.assertIn("unittest discover -s wechat-bridge/tests", all_runs)

    def test_stdlib_test_job_matrix_and_no_third_party_installs(self) -> None:
        self.assertIn("stdlib-test", self.jobs)
        job = self.jobs["stdlib-test"]
        matrix = job["strategy"]["matrix"]
        versions = [str(v) for v in matrix["python-version"]]
        self.assertIn("3.11", versions)
        self.assertIn("3.13", versions)

        steps = job["steps"]
        setup_steps = [
            s for s in steps if isinstance(s, dict) and str(s.get("uses", "")).startswith("actions/setup-python@")
        ]
        self.assertEqual(len(setup_steps), 1)
        self.assertEqual(
            setup_steps[0]["with"]["python-version"], "${{ matrix.python-version }}"
        )

        run_cmds = [s["run"] for s in steps if isinstance(s, dict) and "run" in s]
        all_runs = "\n".join(run_cmds)

        # Must NOT install httpx, cryptography, or any pip requirements
        for forbidden in ("pip install", "httpx", "cryptography", "requirements.txt"):
            self.assertNotIn(forbidden, all_runs)

        # Must run all four stdlib-compatible suites
        self.assertIn("unittest discover -s gadget-gateway/tests", all_runs)
        self.assertIn("unittest discover -s tests", all_runs)
        self.assertIn("gadget-gateway/tests/test_turn_driver.py", all_runs)
        self.assertIn("gadget-gateway/tests/test_socket_io.py", all_runs)

    def test_lint_job_shell_syntax_shellcheck_and_compileall(self) -> None:
        self.assertIn("lint", self.jobs)
        steps = self.jobs["lint"]["steps"]
        run_cmds = [s["run"] for s in steps if isinstance(s, dict) and "run" in s]
        lines = [ln.strip() for cmd in run_cmds for ln in cmd.splitlines() if ln.strip()]

        # bash -n only parses its first script argument; each script must get its own bash -n call
        bash_n_targets: set[str] = set()
        for ln in lines:
            tokens = shlex.split(ln)
            if len(tokens) >= 3 and tokens[0] == "bash" and tokens[1] == "-n":
                self.assertEqual(
                    len(tokens),
                    3,
                    f"bash -n only checks one script per invocation: {ln!r}",
                )
                bash_n_targets.add(tokens[2])
        self.assertIn("hooks/telegram-bridge.template.sh", bash_n_targets)
        self.assertIn("scripts/deploy.sh", bash_n_targets)

        # shellcheck must cover both shell scripts
        sc_targets: set[str] = set()
        for ln in lines:
            tokens = shlex.split(ln)
            if tokens and tokens[0] == "shellcheck":
                for tok in tokens[1:]:
                    if tok.endswith(".sh"):
                        sc_targets.add(tok)
        self.assertIn("hooks/telegram-bridge.template.sh", sc_targets)
        self.assertIn("scripts/deploy.sh", sc_targets)

        # compileall in lint must cover every top-level Python directory including scripts/
        compile_cmds = [cmd for cmd in run_cmds if "compileall" in cmd]
        self.assertEqual(len(compile_cmds), 1)
        targets = _compileall_targets(compile_cmds[0])
        self.assertIn("scripts", targets)
        expected_dirs = _repo_python_top_dirs()
        self.assertTrue(
            expected_dirs.issubset(targets),
            f"compileall missing Python dirs: {sorted(expected_dirs - targets)}",
        )

    def test_shell_scripts_pass_bash_syntax_check(self) -> None:
        for script in (HOOK_SCRIPT, DEPLOY_SCRIPT):
            res = subprocess.run(
                ["bash", "-n", str(script)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                res.returncode,
                0,
                f"bash -n failed on {script}: {res.stderr}",
            )


class TestDockerComposeHealthcheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.compose = _load_yaml_checked(COMPOSE_FILE)
        cls.services = cls.compose["services"]

    def _get_healthcheck_cmd(self, service_name: str) -> list[str]:
        svc = self.services[service_name]
        self.assertIn("healthcheck", svc)
        hc = svc["healthcheck"]
        for key in ("test", "interval", "timeout", "retries", "start_period"):
            self.assertIn(key, hc, f"{service_name}.healthcheck missing {key}")
        test_spec = hc["test"]
        self.assertIsInstance(test_spec, list)
        self.assertEqual(test_spec[0], "CMD")
        self.assertGreaterEqual(len(test_spec), 4)
        self.assertEqual(test_spec[1:3], ["python3", "-c"])
        self.assertIsInstance(test_spec[3], str)
        # Avoid '$' interpolation pitfalls across Docker Compose v1/v2
        self.assertNotIn("$", test_spec[3])
        return test_spec

    def test_both_services_define_offline_muse_doctor_healthcheck(self) -> None:
        expected_cfg_flags = {
            "tg-gateway": ("--tg-config", "/config/tg-gateway.json"),
            "wechat-bridge": ("--wechat-config", "/config/wechat.json"),
        }
        for svc_name, (flag, cfg_path) in expected_cfg_flags.items():
            test_spec = self._get_healthcheck_cmd(svc_name)
            code = test_spec[3]
            self.assertIn("/app/gadget-gateway/muse_doctor.py", code)
            self.assertIn("'health'", code)
            self.assertIn("'--offline'", code)
            self.assertIn(f"'{flag}'", code)
            self.assertIn(f"'{cfg_path}'", code)
            # Never call live Telegram API or external HTTP tools in container healthchecks
            for forbidden in ("api.telegram.org", "getMe", "curl", "wget", "urllib", "httpx"):
                self.assertNotIn(forbidden, code)

    def test_healthcheck_exit_code_mapping_semantics(self) -> None:
        """Verify 0 (OK) and 1 (WARN) -> healthy (0); 2 (CRIT) and other codes -> unhealthy (1)."""
        with tempfile.TemporaryDirectory() as td:
            fake_doctor = Path(td) / "fake_muse_doctor.py"
            for svc_name in ("tg-gateway", "wechat-bridge"):
                code = self._get_healthcheck_cmd(svc_name)[3]
                adapted = code.replace(
                    "/app/gadget-gateway/muse_doctor.py", str(fake_doctor)
                )
                cases = [
                    (0, 0),    # OK   -> healthy
                    (1, 0),    # WARN -> healthy
                    (2, 1),    # CRIT -> unhealthy
                    (3, 1),    # unexpected error -> unhealthy (never 2)
                    (127, 1),  # fatal error      -> unhealthy
                ]
                for doctor_rc, expected_hc_rc in cases:
                    fake_doctor.write_text(
                        f"import sys\nsys.exit({doctor_rc})\n",
                        encoding="utf-8",
                    )
                    res = subprocess.run(
                        [sys.executable, "-c", adapted],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(
                        res.returncode,
                        expected_hc_rc,
                        f"{svc_name}: doctor exit {doctor_rc} mapped to {res.returncode}, expected {expected_hc_rc}",
                    )

    def test_healthcheck_end_to_end_with_real_muse_doctor_offline(self) -> None:
        """Run the actual compose healthcheck code against muse_doctor.py offline."""
        tg_code = self._get_healthcheck_cmd("tg-gateway")[3]
        wx_code = self._get_healthcheck_cmd("wechat-bridge")[3]

        def run_with_doctor(raw_code: str, orig_cfg: str, real_cfg: Path) -> int:
            adapted = raw_code.replace(
                "/app/gadget-gateway/muse_doctor.py", str(DOCTOR_SCRIPT)
            ).replace(orig_cfg, str(real_cfg))
            res = subprocess.run(
                [sys.executable, "-c", adapted],
                capture_output=True,
                text=True,
                check=False,
            )
            return res.returncode

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "turns.sqlite3"
            tg_cfg = root / "tg-gateway.json"
            tg_cfg.write_text(
                json.dumps(
                    {
                        "turn_db": str(db_path),
                        "state_file": str(root / "state.json"),
                        "allowed_user_ids": [12345],
                        "accounts": [
                            {
                                "name": "bot-a",
                                "bot_token": "123456:DUMMY_OFFLINE_TOKEN",
                                "socket_path": str(root / "bot-a.sock"),
                                "systemd_unit": "musegadget@bot-a.service",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(tg_cfg, 0o600)

            # 1) Fresh setup (ledger DB not created yet -> doctor WARN=1 -> healthy=0)
            self.assertEqual(
                run_with_doctor(tg_code, "/config/tg-gateway.json", tg_cfg), 0
            )

            # 2) Valid WAL DB -> doctor OK=0 -> healthy=0
            conn = sqlite3.connect(db_path)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE IF NOT EXISTS _probe (id INTEGER PRIMARY KEY)")
            conn.commit()
            conn.close()
            self.assertEqual(
                run_with_doctor(tg_code, "/config/tg-gateway.json", tg_cfg), 0
            )

            # 3) Insecure config permissions (0644) -> doctor CRIT=2 -> unhealthy=1
            os.chmod(tg_cfg, 0o644)
            self.assertEqual(
                run_with_doctor(tg_code, "/config/tg-gateway.json", tg_cfg), 1
            )

            # 4) WeChat valid config (no saved creds yet -> doctor WARN=1 -> healthy=0)
            cred_dir = root / "creds"
            cred_dir.mkdir(mode=0o700)
            wx_cfg = root / "wechat.json"
            wx_cfg.write_text(
                json.dumps(
                    {
                        "turn_db": str(db_path),
                        "state_file": str(root / "wechat_state.json"),
                        "credential_dir": str(cred_dir),
                        "inbox_dir": str(root / "inbox"),
                        "accounts": [
                            {
                                "name": "wx-a",
                                "muse_account": "bot-a",
                                "socket_path": str(root / "bot-a.sock"),
                                "systemd_unit": "musegadget@bot-a.service",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(wx_cfg, 0o600)
            self.assertEqual(
                run_with_doctor(wx_code, "/config/wechat.json", wx_cfg), 0
            )

            # 5) WeChat expired session alert -> doctor CRIT=2 -> unhealthy=1
            alerts_dir = root / "alerts"
            alerts_dir.mkdir(mode=0o700)
            (alerts_dir / "wx-a.json").write_text(
                json.dumps({"expired_alerted": True}), encoding="utf-8"
            )
            self.assertEqual(
                run_with_doctor(wx_code, "/config/wechat.json", wx_cfg), 1
            )


if __name__ == "__main__":
    unittest.main()
