# Dual-channel isolation and recovery

## Stage a non-root deployment

The isolation renderer is opt-in. Existing installations and the original setup wizard keep their direct worker launch mode. Use the renderer for the standard Linux paths and a separate staging directory. Review custom interpreter paths, provider hooks, state paths and local extensions before installing anything. Rendering files does not install units, change accounts or activate services.

Create a private JSON array with one record per SDK unit. Replace the example digest with the matching account's VM SHA-256. Omit both profile fields for an SDK-only account. A Telegram-only account must list only Telegram.

```json
[
  {
    "unit": "musegadget@demo.service",
    "channels": ["telegram", "wechat"],
    "profile": "muse-wake-demo",
    "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  }
]
```

```bash
python3 scripts/render_isolation.py bindings.json ./review-units
systemd-analyze verify ./review-units/*.service ./review-units/*.socket
```

Before a separately authorized cutover, check these dependencies.

* Create distinct non-login users with matching groups for tg-muse and wechat-muse. Give each access only to its own private configuration, credentials and private state directories (0600 files, 0700 directories). Keep executable code and browser environments root-owned and read-only to those users.
* Reserve muse-bridge for the two channel services. Use a setgid 2770 shared ledger directory, 0660 SQLite files including WAL and SHM, and private paths for unrelated state. Both processes need access to the relevant SDK sockets and inbox paths. Check ACLs again after the SDK recreates its socket. Keep secrets out of the shared directory.
* Reserve muse-voice for the local voice client and Telegram service. The Telegram runtime directory uses this group so the private voice extension can create its socket without root. Keep the extension's peer UID check. Check the client connects after a cold start. Never give the voice client ledger access.
* Each existing muse-wake profile needs its own user, matching group and 0700 HOME under /var/lib. Review each generated socket and matching @.service together. A socket worker runs under only that profile, checks the pinned VM digest and accepts fixed Web operations. The service manager provides the connected Unix socket on stdin. Browser state stays in the profile HOME. Neither channel needs UID switching. The service expects the Web interpreter in /opt/muse-web-wake/venv and SDK packages under /opt/musegadget/venv.
* Review the generated polkit rule for exact SDK units and channel identities. Only SDK start and stop are covered. Verify forbidden units remain inaccessible. Back up existing units, permissions, rules and data before migration. Stage the profile sockets, worker templates and both channel units as a set. Existing setup.py output alone does not activate this mode.
* After cutover verify the actual UIDs, shared database writes, SDK sleep and wake, approval routing, browser streaming and voice access. Roll back identity changes together with their matching file ownership and prior unit files if verification fails.

## Review historical gaps

Run the inventory against a consistent database backup. The command lists only open IDs and timestamps. Establish a verified observation end from the relevant service stop history. A service restart does not establish that messages arrived.

```bash
python3 scripts/reconcile_gaps.py offline.sqlite3
python3 scripts/reconcile_gaps.py offline.sqlite3 --ids 1 2 --before 1700000000 --output reviewed.sqlite3
```

The second example uses illustrative IDs and Unix time. The tool refuses an existing output and rolls back the entire selection if a gap is missing, closed or too recent. It checks integrity and tags ended observations without claiming delivery. Treat the copy as sensitive. Never replace a running ledger with the review copy. For a future repair, stop all writers and repeat on a fresh backup to prevent losing newer events.

## Deployment rollback boundaries

Run deploy.sh from a separate trusted checkout. Keep all mutable data outside the synced code directories. Linux flock and GNU coreutils are required. A real sync takes an exclusive directory lock and creates a private .rollback.* snapshot inside the target. Allow disk space for a full copy. Dry runs skip snapshots.

An unsuccessful sync, preflight, service restart or fatal health check triggers file restoration. Strict mode also treats doctor warnings as failures. Previously active restarted services are started again. Exit code 3 reports incomplete restoration. Check the journal and the snapshot before retrying. Snapshots remain private for operator review and require periodic retention management. A hard kill or power failure requires manual recovery from the before directory. Restore only the recorded code directories and version files, then verify the earlier services. This mechanism does not revert SQLite transactions, external side effects, systemd unit changes or permission migrations.
