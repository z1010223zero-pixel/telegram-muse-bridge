"""Inventory subscription gaps and prepare an offline repaired copy. Never edit the input."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import time
from contextlib import closing


def reconcile(source, output=None, ids=(), before=None):
    source = Path(source).resolve(strict=True)
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
        query = ("SELECT id,started_at FROM subscription_gaps "
                 "WHERE ended_at IS NULL ORDER BY id")
        if output is None:
            return [{"id": n, "started_at": ts} for n, ts in src.execute(query)]
        ids = set(ids)
        if not ids or before is None or not 0 < before <= time.time():
            raise ValueError("provide reviewed IDs and a past shutdown timestamp")
        output = Path(output)
        if any(Path(str(output) + ext).exists() for ext in ("-wal", "-shm", "-journal")):
            raise ValueError("output sidecars already exist")
        os.close(os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        try:
            with closing(sqlite3.connect(output)) as dst:
                src.backup(dst)
                dst.execute("PRAGMA journal_mode=DELETE")
                with dst:
                    for n in ids:
                        updated = dst.execute(
                            "UPDATE subscription_gaps SET ended_at=?, reason='[observation stopped] ' || reason "
                            "WHERE id=? AND ended_at IS NULL AND started_at < ?",
                            (before, n, before))
                        if updated.rowcount != 1:
                            raise ValueError("missing, closed or too recent gap")
                if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("integrity check failed")
                return {"closed": sorted(ids), "still_open": [r[0] for r in dst.execute(query)]}
        except BaseException:
            output.unlink(missing_ok=True)
            raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source")
    parser.add_argument("--output")
    parser.add_argument("--ids", nargs="+", type=int)
    parser.add_argument("--before", type=float, help="verified observation end, Unix seconds")
    print(json.dumps(reconcile(**vars(parser.parse_args()))))
