#!/usr/bin/env python3
"""Unified ops diagnostics CLI for Telegram & WeChat Muse Bridge.

Subcommands:
  preflight   Validate environment, configs, file permissions, and optional worker venvs.
  health      Inspect SQLite WAL ledger, leases, credentials, alert states, and live probes.
  stats       Pure local read-only snapshot (zero remote API calls).
  smoke-test  Run preflight + health + optional live smoke check (non-sending by default).

Exit codes (standard monitoring convention):
  0 = OK
  1 = WARN (degraded or optional/unlogged-in component)
  2 = CRIT (broken config, insecure secret permissions, DB corruption, failed probe)

This CLI never prints bot tokens, WeChat credentials, cookies, or raw approval payloads.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import sqlite3
import stat
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from muse_delivery import TaskStore
from muse_web_bridge import DEFAULT_WORKER_PYTHON
from runtime_lease import ACTIVE_TURN_STATUSES, default_lease_db_path
from tg_muse_ondemand_gateway import GatewayConfig, TelegramClient, load_config

DEFAULT_WECHAT_PYTHON = "/opt/wechat-muse-bridge/venv/bin/python"

EXIT_OK = 0
EXIT_WARN = 1
EXIT_CRIT = 2

_SEVERITY = {"ok": 0, "skip": 0, "warn": 1, "crit": 2}


@dataclass(frozen=True)
class CheckItem:
    name: str
    status: str  # ok | warn | crit | skip
    detail: str
    meta: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
        }
        if self.meta:
            out["meta"] = self.meta
        return out


def _overall_exit_code(items: Sequence[CheckItem]) -> int:
    worst = 0
    for item in items:
        worst = max(worst, _SEVERITY.get(item.status, 2))
    return worst


def _check_private_mode(path: Path, label: str) -> CheckItem:
    if not path.exists():
        return CheckItem(label, "crit", f"file missing: {path}")
    if path.is_symlink():
        return CheckItem(label, "crit", f"refusing symlink: {path}")
    if os.name == "posix":
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            return CheckItem(
                label,
                "crit",
                f"insecure permissions {oct(mode)} on {path} (expected 0600)",
            )
        return CheckItem(label, "ok", f"permissions {oct(mode)} ok")
    return CheckItem(label, "ok", "present")


def _load_wechat_config_module():
    wechat_dir = _REPO_ROOT / "wechat-bridge"
    if not wechat_dir.is_dir():
        return None
    if str(wechat_dir) not in sys.path:
        sys.path.insert(0, str(wechat_dir))
    import service_config  # type: ignore[import-not-found]

    return service_config


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.exists() or path.is_symlink():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def _dir_regular_stats(path: Path) -> tuple[int, int]:
    if not path.is_dir() or path.is_symlink():
        return 0, 0
    files = 0
    total_bytes = 0
    for root, dirs, names in os.walk(path, followlinks=False):
        dirs[:] = [d for d in dirs if not (Path(root) / d).is_symlink()]
        for name in names:
            fp = Path(root) / name
            try:
                st = fp.lstat()
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                files += 1
                total_bytes += st.st_size
    return files, total_bytes


def run_preflight(
    *,
    tg_config: str | Path | None = None,
    wechat_config: str | Path | None = None,
    worker_python: str = DEFAULT_WORKER_PYTHON,
    wechat_python: str | None = None,
) -> list[CheckItem]:
    items: list[CheckItem] = []

    py_ver = sys.version_info
    if py_ver >= (3, 10):
        items.append(
            CheckItem(
                "python",
                "ok",
                f"Python {py_ver.major}.{py_ver.minor}.{py_ver.micro}",
            )
        )
    else:
        items.append(
            CheckItem(
                "python",
                "crit",
                f"Python {py_ver.major}.{py_ver.minor} unsupported (requires 3.10+)",
            )
        )

    if tg_config is None and wechat_config is None:
        items.append(
            CheckItem(
                "config",
                "warn",
                "no --tg-config or --wechat-config provided; checked Python runtime only",
            )
        )
        return items

    if tg_config is not None:
        tg_path = Path(tg_config)
        perm_item = _check_private_mode(tg_path, "tg.config_permissions")
        items.append(perm_item)
        if tg_path.exists() and not tg_path.is_symlink():
            try:
                cfg: GatewayConfig = load_config(tg_path, check_permissions=False)
                items.append(
                    CheckItem(
                        "tg.config_schema",
                        "ok",
                        f"valid ({len(cfg.accounts)} account(s))",
                        {"accounts": [a.name for a in cfg.accounts]},
                    )
                )
                db_parent = Path(cfg.turn_db).parent
                if db_parent.exists() and os.access(db_parent, os.W_OK):
                    items.append(CheckItem("tg.turn_db_dir", "ok", f"writable: {db_parent}"))
                else:
                    items.append(
                        CheckItem("tg.turn_db_dir", "warn", f"not writable or missing: {db_parent}")
                    )
                needs_web_worker = bool(
                    cfg.enable_native_approvals
                    or cfg.enable_browser_screenshots
                    or cfg.enable_live_browser_preview
                    or any(
                        a.enable_native_approvals
                        or a.enable_browser_screenshots
                        or a.enable_live_browser_preview
                        for a in cfg.accounts
                    )
                )
                if needs_web_worker:
                    wp = Path(worker_python)
                    if wp.exists() and os.access(wp, os.X_OK):
                        items.append(
                            CheckItem("tg.web_control_venv", "ok", f"executable: {wp}")
                        )
                    else:
                        items.append(
                            CheckItem(
                                "tg.web_control_venv",
                                "crit",
                                f"native approvals or /screen enabled, but worker Python missing: {wp}",
                            )
                        )
                else:
                    items.append(
                        CheckItem(
                            "tg.web_control_venv",
                            "skip",
                            "native approvals and /screen disabled on all accounts",
                        )
                    )
            except Exception as exc:
                items.append(CheckItem("tg.config_schema", "crit", f"invalid config: {exc}"))

    if wechat_config is not None:
        wc_path = Path(wechat_config)
        items.append(_check_private_mode(wc_path, "wechat.config_permissions"))
        missing_deps = [
            dep for dep in ("httpx", "cryptography") if importlib.util.find_spec(dep) is None
        ]
        if missing_deps:
            alt_py = Path(wechat_python or DEFAULT_WECHAT_PYTHON)
            if alt_py.exists() and os.access(alt_py, os.X_OK):
                import subprocess

                probe = subprocess.run(
                    [str(alt_py), "-c", "import httpx, cryptography"],
                    capture_output=True,
                    timeout=10,
                )
                if probe.returncode == 0:
                    missing_deps = []
        if missing_deps:
            items.append(
                CheckItem(
                    "wechat.dependencies",
                    "crit",
                    f"missing Python packages: {', '.join(missing_deps)}",
                )
            )
        else:
            items.append(CheckItem("wechat.dependencies", "ok", "httpx & cryptography installed"))

        if wc_path.exists() and not wc_path.is_symlink():
            sc_mod = _load_wechat_config_module()
            if sc_mod is None:
                items.append(
                    CheckItem("wechat.config_schema", "crit", "wechat-bridge directory not found")
                )
            else:
                try:
                    wcfg = sc_mod.load_wechat_config(wc_path)
                    items.append(
                        CheckItem(
                            "wechat.config_schema",
                            "ok",
                            f"valid ({len(wcfg.accounts)} account(s))",
                            {"accounts": [a.name for a in wcfg.accounts]},
                        )
                    )
                    for acct in wcfg.accounts:
                        cred_file = Path(wcfg.credential_dir) / acct.name / "credentials.json"
                        if not cred_file.exists():
                            items.append(
                                CheckItem(
                                    f"wechat.credentials.{acct.name}",
                                    "warn",
                                    "not logged in yet (run wechat-bridge/login.py)",
                                )
                            )
                        else:
                            items.append(
                                _check_private_mode(
                                    cred_file, f"wechat.credentials.{acct.name}"
                                )
                            )
                except Exception as exc:
                    items.append(
                        CheckItem("wechat.config_schema", "crit", f"invalid config: {exc}")
                    )

    return items


def _inspect_ledger(db_path: Path) -> list[CheckItem]:
    items: list[CheckItem] = []
    if not db_path.exists():
        items.append(CheckItem("ledger.db", "warn", f"database not created yet: {db_path}"))
        return items
    conn: sqlite3.Connection | None = None
    lease_conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        integrity = [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()]
        journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        open_turns = 0
        if "turns" in tables:
            marks = ",".join("?" for _ in ACTIVE_TURN_STATUSES)
            open_turns = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM turns WHERE status IN ({marks})",
                    tuple(ACTIVE_TURN_STATUSES),
                ).fetchone()[0]
            )
        pending_outbound = 0
        failed_outbound = 0
        if "outbound_deliveries" in tables:
            pending_outbound = int(
                conn.execute(
                    "SELECT COUNT(*) FROM outbound_deliveries WHERE status IN ('pending', 'pending_refresh')"
                ).fetchone()[0]
            )
            failed_outbound = int(
                conn.execute(
                    "SELECT COUNT(*) FROM outbound_deliveries WHERE status IN ('uncertain', 'rejected', 'dead_letter')"
                ).fetchone()[0]
            )
        health = {
            "integrity": integrity,
            "journal_mode": journal_mode,
            "open_turns": open_turns,
            "pending_outbound": pending_outbound,
            "failed_outbound": failed_outbound,
        }
        if integrity == ["ok"]:
            mode_status = "ok" if journal_mode == "wal" else "warn"
            items.append(
                CheckItem(
                    "ledger.integrity",
                    mode_status,
                    f"SQLite {journal_mode.upper()} ok (open_turns={open_turns}, pending_outbound={pending_outbound})",
                    meta=health,
                )
            )
        else:
            items.append(
                CheckItem("ledger.integrity", "crit", f"integrity check failed: {integrity}")
            )
        if failed_outbound > 0:
            items.append(
                CheckItem(
                    "ledger.outbound_failures",
                    "warn",
                    f"{failed_outbound} failed/uncertain outbound delivery row(s)",
                )
            )
        lease_db = Path(default_lease_db_path(str(db_path)))
        if lease_db.exists():
            # Strictly read-only inspection: never mutate or chmod the live lease DB.
            lease_conn = sqlite3.connect(f"{lease_db.resolve().as_uri()}?mode=ro", uri=True)
            ltables = {
                r[0]
                for r in lease_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            active_count = 0
            if "runtime_leases" in ltables:
                active_count = int(
                    lease_conn.execute(
                        "SELECT COUNT(*) FROM runtime_leases WHERE expires_at > ?",
                        (time.time(),),
                    ).fetchone()[0]
                )
            items.append(
                CheckItem(
                    "ledger.leases",
                    "ok",
                    f"{active_count} active cross-process lease(s) (read-only)",
                    meta={"active_leases": active_count},
                )
            )
    except Exception as exc:
        items.append(CheckItem("ledger.db", "crit", f"failed to inspect ledger: {exc}"))
    finally:
        if conn is not None:
            conn.close()
        if lease_conn is not None:
            lease_conn.close()
    return items


async def run_health(
    *,
    tg_config: str | Path | None = None,
    wechat_config: str | Path | None = None,
    offline: bool = False,
    tg_probe_factory: Callable[[str], Any] = TelegramClient,
) -> list[CheckItem]:
    items: list[CheckItem] = []
    inspected_dbs: set[Path] = set()

    if tg_config is not None:
        tg_path = Path(tg_config)
        try:
            cfg = load_config(tg_path, check_permissions=True)
        except Exception as exc:
            items.append(CheckItem("tg.config", "crit", str(exc)))
        else:
            db_path = Path(cfg.turn_db).resolve()
            if db_path not in inspected_dbs:
                inspected_dbs.add(db_path)
                items.extend(_inspect_ledger(db_path))
            for acct in cfg.accounts:
                if offline:
                    items.append(
                        CheckItem(
                            f"tg.probe.{acct.name}",
                            "skip",
                            "offline mode (--offline)",
                        )
                    )
                    continue
                try:
                    if tg_probe_factory is TelegramClient:
                        tg = TelegramClient(
                            acct.bot_token,
                            api_base=cfg.telegram_api_base,
                            allowed_hosts=cfg.telegram_api_allowed_hosts,
                            allow_insecure_localhost=cfg.allow_insecure_localhost,
                        )
                    else:
                        tg = tg_probe_factory(acct.bot_token)
                    me = await tg.get_me()
                    username = str(me.get("username") or "")
                    items.append(
                        CheckItem(
                            f"tg.probe.{acct.name}",
                            "ok",
                            f"Telegram API ok (@{username})" if username else "Telegram API ok",
                        )
                    )
                except Exception as exc:
                    # Never include token in error output
                    items.append(
                        CheckItem(
                            f"tg.probe.{acct.name}",
                            "crit",
                            f"Telegram getMe failed ({type(exc).__name__})",
                        )
                    )

    if wechat_config is not None:
        wc_path = Path(wechat_config)
        sc_mod = _load_wechat_config_module()
        if sc_mod is None:
            items.append(CheckItem("wechat.config", "crit", "wechat-bridge directory not found"))
        else:
            try:
                wcfg = sc_mod.load_wechat_config(wc_path)
            except Exception as exc:
                items.append(CheckItem("wechat.config", "crit", str(exc)))
            else:
                db_path = Path(wcfg.turn_db).resolve()
                if db_path not in inspected_dbs:
                    inspected_dbs.add(db_path)
                    items.extend(_inspect_ledger(db_path))
                state_dir = Path(wcfg.state_file).parent
                for acct in wcfg.accounts:
                    cred_file = Path(wcfg.credential_dir) / acct.name / "credentials.json"
                    if not cred_file.exists():
                        items.append(
                            CheckItem(
                                f"wechat.session.{acct.name}",
                                "warn",
                                "no saved credentials (QR scan required)",
                            )
                        )
                    else:
                        cred_data = _read_json_safe(cred_file)
                        if not cred_data or not cred_data.get("token"):
                            items.append(
                                CheckItem(
                                    f"wechat.session.{acct.name}",
                                    "crit",
                                    "credentials file unreadable or incomplete",
                                )
                            )
                        else:
                            age_sec = max(0, int(time.time() - cred_file.stat().st_mtime))
                            items.append(
                                CheckItem(
                                    f"wechat.session.{acct.name}",
                                    "ok",
                                    f"credentials present (age {age_sec // 3600}h {(age_sec % 3600) // 60}m)",
                                    meta={"age_sec": age_sec, "bot_id": str(cred_data.get("bot_id") or "")},
                                )
                            )
                    alert_file = state_dir / "alerts" / f"{acct.name}.json"
                    if not alert_file.exists():
                        items.append(
                            CheckItem(f"wechat.alert.{acct.name}", "ok", "no active alerts")
                        )
                    else:
                        alert_data = _read_json_safe(alert_file)
                        if alert_data is None:
                            items.append(
                                CheckItem(
                                    f"wechat.alert.{acct.name}",
                                    "warn",
                                    "alert state file unreadable or corrupted",
                                )
                            )
                        elif alert_data.get("expired_alerted"):
                            items.append(
                                CheckItem(
                                    f"wechat.alert.{acct.name}",
                                    "crit",
                                    "WeChat session expired alert active (QR re-login required)",
                                )
                            )
                        elif alert_data.get("poll_fail_alerted"):
                            items.append(
                                CheckItem(
                                    f"wechat.alert.{acct.name}",
                                    "warn",
                                    "WeChat polling failure alert active",
                                )
                            )
                        elif alert_data.get("stale_first_seen"):
                            items.append(
                                CheckItem(
                                    f"wechat.alert.{acct.name}",
                                    "warn",
                                    "WeChat token in -14 stale grace window",
                                )
                            )
                        elif alert_data.get("poll_err_first_seen"):
                            items.append(
                                CheckItem(
                                    f"wechat.alert.{acct.name}",
                                    "warn",
                                    "WeChat polling experiencing transient errors",
                                )
                            )
                        else:
                            items.append(
                                CheckItem(f"wechat.alert.{acct.name}", "ok", "no active alerts")
                            )

    if not items:
        items.append(
            CheckItem("health", "warn", "no --tg-config or --wechat-config provided")
        )
    return items


def collect_stats(
    *,
    tg_config: str | Path | None = None,
    wechat_config: str | Path | None = None,
) -> dict[str, Any]:
    """Pure local read-only operational snapshot (no network calls)."""
    snapshot: dict[str, Any] = {"generated_at": int(time.time()), "ledger": {}, "wechat": {}}
    db_paths: list[Path] = []

    if tg_config is not None:
        cfg = load_config(tg_config, check_permissions=False)
        db_paths.append(Path(cfg.turn_db).resolve())
        snapshot["telegram"] = {
            "accounts": [
                {
                    "name": a.name,
                    "enable_native_approvals": a.enable_native_approvals,
                    "enable_browser_screenshots": a.enable_browser_screenshots,
                    "enable_live_browser_preview": a.enable_live_browser_preview,
                    "notify_native_approvals": a.notify_native_approvals,
                }
                for a in cfg.accounts
            ]
        }

    if wechat_config is not None:
        sc_mod = _load_wechat_config_module()
        if sc_mod is not None:
            wcfg = sc_mod.load_wechat_config(wechat_config)
            db_paths.append(Path(wcfg.turn_db).resolve())
            state_dir = Path(wcfg.state_file).parent
            inbox_files, inbox_bytes = _dir_regular_stats(Path(wcfg.inbox_dir))
            quote_counts: dict[str, int] = {}
            for acct in wcfg.accounts:
                count = 0
                qdir = state_dir / "quotes" / acct.name
                if qdir.is_dir() and not qdir.is_symlink():
                    for qf in qdir.glob("*.json"):
                        qdata = _read_json_safe(qf)
                        if isinstance(qdata, dict):
                            by_id = qdata.get("by_id")
                            if isinstance(by_id, dict):
                                count += len(by_id)
                legacy_q = _read_json_safe(state_dir / "quotes" / f"{acct.name}.json")
                if isinstance(legacy_q, dict):
                    by_id = legacy_q.get("by_id")
                    if isinstance(by_id, dict):
                        count += len(by_id)
                quote_counts[acct.name] = count
            snapshot["wechat"] = {
                "accounts": [a.name for a in wcfg.accounts],
                "inbox_files": inbox_files,
                "inbox_bytes": inbox_bytes,
                "quote_cache_entries": quote_counts,
            }

    seen: set[Path] = set()
    for dbp in db_paths:
        if dbp in seen or not dbp.exists():
            continue
        seen.add(dbp)
        conn = sqlite3.connect(f"{dbp.resolve().as_uri()}?mode=ro", uri=True)
        try:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            stats_for_db: dict[str, Any] = {}
            if "turns" in tables:
                stats_for_db["turns_by_status"] = dict(
                    conn.execute(
                        "SELECT status, COUNT(*) FROM turns GROUP BY status"
                    ).fetchall()
                )
            if "outbound_deliveries" in tables:
                stats_for_db["outbound_by_status"] = dict(
                    conn.execute(
                        "SELECT status, COUNT(*) FROM outbound_deliveries GROUP BY status"
                    ).fetchall()
                )
            if "approval_requests" in tables:
                stats_for_db["approvals_by_state"] = dict(
                    conn.execute(
                        "SELECT state, COUNT(*) FROM approval_requests GROUP BY state"
                    ).fetchall()
                )
            snapshot["ledger"][str(dbp)] = stats_for_db
        finally:
            conn.close()

    return snapshot


async def run_smoke_test(
    *,
    tg_config: str | Path | None = None,
    wechat_config: str | Path | None = None,
    no_send: bool = True,
    worker_python: str = DEFAULT_WORKER_PYTHON,
    tg_probe_factory: Callable[[str], Any] = TelegramClient,
) -> list[CheckItem]:
    items = run_preflight(
        tg_config=tg_config,
        wechat_config=wechat_config,
        worker_python=worker_python,
    )
    items.extend(
        await run_health(
            tg_config=tg_config,
            wechat_config=wechat_config,
            offline=no_send,
            tg_probe_factory=tg_probe_factory,
        )
    )
    return items


def _print_report(
    command: str, items: Sequence[CheckItem], *, as_json: bool = False
) -> int:
    code = _overall_exit_code(items)
    if as_json:
        print(
            json.dumps(
                {
                    "command": command,
                    "exit_code": code,
                    "status": {0: "OK", 1: "WARN", 2: "CRIT"}[code],
                    "checks": [i.to_dict() for i in items],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return code
    tag_map = {"ok": "OK  ", "warn": "WARN", "crit": "CRIT", "skip": "SKIP"}
    for item in items:
        print(f"[{tag_map.get(item.status, 'INFO')}] {item.name}: {item.detail}")
    summary = {0: "OK", 1: "WARN", 2: "CRIT"}[code]
    print(f"RESULT ({command}): {summary} (exit={code})")
    return code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Unified ops diagnostics CLI for Telegram & WeChat Muse Bridge"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--tg-config", default=None, help="Path to tg-muse-gateway config.json")
        p.add_argument("--wechat-config", default=None, help="Path to wechat-muse-bridge config.json")
        p.add_argument("--json", action="store_true", help="Emit machine-readable JSON")

    p_pre = sub.add_parser("preflight", help="Validate environment, configs, permissions, and venvs")
    _add_common(p_pre)
    p_pre.add_argument("--worker-python", default=DEFAULT_WORKER_PYTHON)

    p_health = sub.add_parser("health", help="Inspect ledger, leases, sessions, alerts, and live probes")
    _add_common(p_health)
    p_health.add_argument("--offline", action="store_true", help="Skip live remote API probes")

    p_stats = sub.add_parser("stats", help="Pure local read-only operational snapshot")
    _add_common(p_stats)

    p_smoke = sub.add_parser("smoke-test", help="End-to-end preflight + health smoke self-check")
    _add_common(p_smoke)
    p_smoke.add_argument("--no-send", action="store_true", help="Offline smoke check without live probes")
    p_smoke.add_argument("--worker-python", default=DEFAULT_WORKER_PYTHON)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "preflight":
        items = run_preflight(
            tg_config=args.tg_config,
            wechat_config=args.wechat_config,
            worker_python=args.worker_python,
        )
        return _print_report("preflight", items, as_json=args.json)
    if args.command == "health":
        items = asyncio.run(
            run_health(
                tg_config=args.tg_config,
                wechat_config=args.wechat_config,
                offline=args.offline,
            )
        )
        return _print_report("health", items, as_json=args.json)
    if args.command == "stats":
        try:
            snap = collect_stats(
                tg_config=args.tg_config,
                wechat_config=args.wechat_config,
            )
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return EXIT_CRIT
        print(json.dumps(snap, ensure_ascii=False, indent=2))
        return EXIT_OK
    if args.command == "smoke-test":
        items = asyncio.run(
            run_smoke_test(
                tg_config=args.tg_config,
                wechat_config=args.wechat_config,
                no_send=args.no_send,
                worker_python=args.worker_python,
            )
        )
        return _print_report("smoke-test", items, as_json=args.json)
    return EXIT_CRIT


if __name__ == "__main__":
    raise SystemExit(main())
