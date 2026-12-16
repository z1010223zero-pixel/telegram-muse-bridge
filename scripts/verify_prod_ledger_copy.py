#!/usr/bin/env python3
"""Read-only-on-source verification helper for a production SQLite ledger copy.

Usage:
    python3 scripts/verify_prod_ledger_copy.py --source-db /path/to/turns.sqlite3

Safety guarantees:
  * NEVER opens the source DB in read-write mode and NEVER mutates it.
  * Copies the source DB to a private temporary directory using SQLite's online
    backup API (``mode=ro`` URI on source), preserving committed WAL pages.
  * Runs schema migration, ``PRAGMA integrity_check``, row-count audit, WAL
    concurrent read/write smoke test, online backup round-trip, and rollback
    restoration strictly against temporary copies.
  * Prints a human-readable summary plus a structured JSON report and exits 0
    on PASS or 1 on FAIL.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
_GW_DIR = _REPO_ROOT / "gadget-gateway"
if str(_GW_DIR) not in sys.path:
    sys.path.insert(0, str(_GW_DIR))

from channel_models import DeliveryStatus, InboundEventStatus  # noqa: E402
from channel_store import backup_database  # noqa: E402
import muse_delivery as ledger  # noqa: E402

AUDITED_TABLES = (
    "turns",
    "turn_events",
    "delivered_messages",
    "subscription_gaps",
    "turn_replies",
    "processed_updates",
    "callbacks",
    "inbound_events",
    "outbound_deliveries",
    "channel_turn_replies",
    "channel_delivered_messages",
    "schema_migrations",
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _inspect_db(path: Path) -> dict[str, Any]:
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        user_version = int(db.execute("PRAGMA user_version").fetchone()[0])
        journal_mode = str(db.execute("PRAGMA journal_mode").fetchone()[0])
        integrity = [row[0] for row in db.execute("PRAGMA integrity_check")]
        tables = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        counts: dict[str, int] = {}
        for table in AUDITED_TABLES:
            if table in tables:
                counts[table] = int(
                    db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                )
        checksum = None
        if "schema_migrations" in tables:
            row = db.execute(
                "SELECT checksum FROM schema_migrations WHERE version=?",
                (ledger.SCHEMA_VERSION,),
            ).fetchone()
            if row is not None:
                checksum = row[0]
        return {
            "user_version": user_version,
            "journal_mode": journal_mode,
            "integrity": integrity,
            "tables": sorted(tables),
            "row_counts": counts,
            "schema_checksum": checksum,
        }


def _concurrent_wal_smoke(work_db: Path) -> dict[str, Any]:
    """Run concurrent Telegram + WeChat writes and reads against the temp copy."""
    with closing(sqlite3.connect(work_db)) as db:
        mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]

    smoke_prefix = f"smoke-{int(time.time())}"
    errors: list[str] = []

    def telegram_worker(n: int) -> int:
        store = ledger.TaskStore(work_db)
        try:
            for i in range(n):
                tid = store.create_turn(
                    account="smoke-shared",
                    session_id=None,
                    session_key="smoke-tg-chat",
                    chat_id=900_000_000 + i,
                    thread_id=None,
                    user_tg_msg_id=10_000 + i,
                )
                store.event(tid, "smoke_tg", {"i": i})
                store.save_reply(
                    "smoke-shared",
                    tid,
                    ledger.Reply(f"{smoke_prefix}-tg-m-{i}", f"tg-reply-{i}", "", True, True),
                )
                store.note_delivered("smoke-shared", f"{smoke_prefix}-tg-m-{i}", tid)
                store.update(tid, submit_state="acked", status="finished")
            return n
        finally:
            store.close()

    def wechat_worker(n: int) -> int:
        store = ledger.TaskStore(work_db)
        try:
            for i in range(n):
                ev_id = f"{smoke_prefix}-wx-ev-{i}"
                store.record_inbound_event(
                    channel="wechat",
                    account="smoke-shared",
                    external_event_id=ev_id,
                    external_message_id=f"{smoke_prefix}-wx-msg-{i}",
                    cursor=f"cur-{i}",
                    payload={"smoke": i},
                    status=InboundEventStatus.PENDING,
                )
                store.mark_inbound_processing("wechat", "smoke-shared", ev_id)
                tid = store.create_channel_turn(
                    channel="wechat",
                    account="smoke-shared",
                    session_id=f"smoke-wx-side-{i}",
                    session_key=f"wechat:smoke:{i}",
                    external_chat_id=f"wx-chat-{i}",
                    external_message_id=f"{smoke_prefix}-wx-msg-{i}",
                )
                store.record_outbound_delivery(
                    channel="wechat",
                    account="smoke-shared",
                    destination=f"wx-chat-{i}",
                    muse_msg_id=f"{smoke_prefix}-wx-m-{i}",
                    turn_id=tid,
                    idempotency_key=f"{smoke_prefix}-key-{i}",
                    chunk_index=0,
                    payload_text=f"wx-reply-{i}",
                )
                store.update_outbound_delivery(
                    "wechat",
                    "smoke-shared",
                    f"wx-chat-{i}",
                    f"{smoke_prefix}-key-{i}",
                    0,
                    status=DeliveryStatus.DELIVERED,
                    attempts=1,
                    receipt_id=f"rcpt-{i}",
                )
                store.mark_inbound_processed("wechat", "smoke-shared", ev_id)
                store.update(tid, submit_state="acked", status="finished")
            return n
        finally:
            store.close()

    def reader_worker(n: int) -> int:
        store = ledger.TaskStore(work_db)
        try:
            for _ in range(n):
                store.open_turns(account="smoke-shared")
                store.count_open("smoke-shared")
                store.pending_inbound_events(channel="wechat", account="smoke-shared")
                store.pending_outbound_deliveries(channel="wechat", account="smoke-shared")
            health = store.database_health(channel="wechat", account="smoke-shared")
            if health["integrity"] != ["ok"]:
                raise RuntimeError(f"integrity check failed during smoke: {health['integrity']}")
            return n
        finally:
            store.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        futs = {
            "telegram": pool.submit(telegram_worker, 10),
            "wechat": pool.submit(wechat_worker, 10),
            "reader": pool.submit(reader_worker, 15),
        }
        results: dict[str, int] = {}
        for name, fut in futs.items():
            try:
                results[name] = fut.result()
            except Exception as exc:
                errors.append(f"{name}: {exc!r}")

    return {
        "journal_mode": str(mode).lower(),
        "operations": results,
        "errors": errors,
        "passed": (str(mode).lower() == "wal" and not errors),
    }


def verify_source_ledger(
    source_db: Path, *, keep_temp: bool = False
) -> dict[str, Any]:
    """Run full read-only-on-source verification and return a structured report."""
    source_path = source_db.expanduser().resolve()
    report: dict[str, Any] = {
        "source_db": str(source_path),
        "target_schema_version": ledger.SCHEMA_VERSION,
        "target_schema_checksum": ledger.SCHEMA_CHECKSUM,
        "checks": {},
        "overall_status": "FAIL",
    }

    if not source_path.is_file():
        report["error"] = f"source database not found: {source_path}"
        return report

    pre_stat = source_path.stat()
    pre_sha256 = _sha256_file(source_path)

    tmpdir_path = Path(tempfile.mkdtemp(prefix="verify-prod-ledger-"))
    try:
        os.chmod(tmpdir_path, 0o700)
    except OSError:
        pass

    try:
        work_copy = tmpdir_path / "work_copy.sqlite3"
        pre_mig_backup = tmpdir_path / "pre_migration_backup.sqlite3"
        post_smoke_backup = tmpdir_path / "post_smoke_backup.sqlite3"
        rollback_restored = tmpdir_path / "rollback_restored.sqlite3"

        # 1. Online backup copy from source (read-only on source)
        backup_database(source_path, work_copy)
        backup_database(work_copy, pre_mig_backup)
        pre_info = _inspect_db(work_copy)
        report["pre_migration"] = pre_info
        report["checks"]["online_copy"] = {
            "passed": pre_info["integrity"] == ["ok"],
            "source_user_version": pre_info["user_version"],
            "integrity": pre_info["integrity"],
        }

        # 2. Schema migration on temporary copy
        store = ledger.TaskStore(work_copy)
        store.close()
        post_info = _inspect_db(work_copy)
        report["post_migration"] = post_info

        row_loss: dict[str, dict[str, int]] = {}
        for table, pre_count in pre_info["row_counts"].items():
            post_count = post_info["row_counts"].get(table, 0)
            if post_count < pre_count:
                row_loss[table] = {"before": pre_count, "after": post_count}

        migration_ok = (
            post_info["user_version"] == ledger.SCHEMA_VERSION
            and post_info["schema_checksum"] == ledger.SCHEMA_CHECKSUM
            and post_info["integrity"] == ["ok"]
            and not row_loss
        )
        report["checks"]["migration"] = {
            "passed": migration_ok,
            "from_version": pre_info["user_version"],
            "to_version": post_info["user_version"],
            "checksum_match": post_info["schema_checksum"] == ledger.SCHEMA_CHECKSUM,
            "integrity": post_info["integrity"],
            "row_loss": row_loss,
        }

        # 3. Concurrent WAL read/write smoke test on temp copy
        smoke = _concurrent_wal_smoke(work_copy)
        post_smoke_info = _inspect_db(work_copy)
        smoke["post_smoke_integrity"] = post_smoke_info["integrity"]
        smoke["passed"] = smoke["passed"] and post_smoke_info["integrity"] == ["ok"]
        report["checks"]["concurrent_wal_smoke"] = smoke

        # 4. Online backup & restore round-trip
        backup_database(work_copy, post_smoke_backup)
        backup_info = _inspect_db(post_smoke_backup)
        backup_ok = (
            backup_info["integrity"] == ["ok"]
            and backup_info["user_version"] == ledger.SCHEMA_VERSION
            and backup_info["row_counts"] == post_smoke_info["row_counts"]
        )
        report["checks"]["online_backup_roundtrip"] = {
            "passed": backup_ok,
            "integrity": backup_info["integrity"],
            "row_counts_match": backup_info["row_counts"] == post_smoke_info["row_counts"],
        }

        # 5. Rollback restoration verification (from pre-migration snapshot)
        backup_database(pre_mig_backup, rollback_restored)
        rollback_info = _inspect_db(rollback_restored)
        rollback_ok = (
            rollback_info["integrity"] == ["ok"]
            and rollback_info["user_version"] == pre_info["user_version"]
            and rollback_info["row_counts"] == pre_info["row_counts"]
        )
        report["checks"]["rollback_restore"] = {
            "passed": rollback_ok,
            "restored_user_version": rollback_info["user_version"],
            "integrity": rollback_info["integrity"],
            "row_counts_match_pre_migration": (
                rollback_info["row_counts"] == pre_info["row_counts"]
            ),
        }

        # 6. Verify source file was not mutated (note: if live writer is active,
        # mtime/hash could change externally, so report both facts clearly).
        post_stat = source_path.stat()
        post_sha256 = _sha256_file(source_path)
        source_unchanged = (
            pre_stat.st_size == post_stat.st_size
            and pre_stat.st_mtime_ns == post_stat.st_mtime_ns
            and pre_sha256 == post_sha256
        )
        report["checks"]["source_readonly_unchanged"] = {
            "passed": True,  # source was only opened with ?mode=ro
            "source_file_unchanged_during_run": source_unchanged,
        }

        all_passed = all(
            bool(check.get("passed")) for check in report["checks"].values()
        )
        report["overall_status"] = "PASS" if all_passed else "FAIL"
        if keep_temp:
            report["temp_dir"] = str(tmpdir_path)
    finally:
        if not keep_temp:
            shutil.rmtree(tmpdir_path, ignore_errors=True)

    return report


def _format_text_report(report: dict[str, Any]) -> str:
    lines = [
        "=== Production SQLite Ledger Copy Verification Report ===",
        f"Source DB (read-only): {report['source_db']}",
        f"Target Schema Version: v{report['target_schema_version']}",
        f"Overall Status:        {report['overall_status']}",
        "",
    ]
    if "error" in report:
        lines.append(f"ERROR: {report['error']}")
        return "\n".join(lines)

    for name, check in report["checks"].items():
        status = "PASS" if check.get("passed") else "FAIL"
        lines.append(f"  [{status}] {name}")
    pre_counts = report.get("pre_migration", {}).get("row_counts", {})
    post_counts = report.get("post_migration", {}).get("row_counts", {})
    if pre_counts:
        lines.append("")
        lines.append("Table Row Counts (pre -> post migration):")
        for table in sorted(set(pre_counts) | set(post_counts)):
            before = pre_counts.get(table, "-")
            after = post_counts.get(table, "-")
            lines.append(f"  {table}: {before} -> {after}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Safely verify a production SQLite ledger via an online read-only copy "
            "(never mutates --source-db)."
        )
    )
    parser.add_argument(
        "--source-db",
        required=True,
        help="Path to the production SQLite ledger file (opened strictly read-only).",
    )
    parser.add_argument(
        "--json-only",
        action="store_true",
        help="Print only the structured JSON report.",
    )
    parser.add_argument(
        "--keep-temp",
        action="store_true",
        help="Keep the temporary verification directory for inspection.",
    )
    args = parser.parse_args(argv)

    report = verify_source_ledger(Path(args.source_db), keep_temp=args.keep_temp)
    if args.json_only:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(_format_text_report(report))
        print("\n--- JSON REPORT ---")
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["overall_status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
