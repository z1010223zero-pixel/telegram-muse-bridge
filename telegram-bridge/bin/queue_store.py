#!/usr/bin/env python3
"""Unified durable queue & state machine for telegram-muse-bridge (Phase 2).

State machine per batch:
  RECEIVED -> PENDING -> PROCESSING -> DONE
  Failure / stale timeout:
    PROCESSING -> RETRY (exponential backoff) -> PROCESSING
  Retries exhausted (> max_retries):
    RETRY -> DEAD_LETTER (persisted to dead_letter.jsonl for manual inspection)

Backward compatible with legacy pending.json statuses ("queued" -> "PENDING",
"inflight" -> "PROCESSING"). All mutations hold an exclusive fcntl.flock on
.queue.lock and use atomic temp-file write + os.fsync() + os.replace().
"""
import argparse
import fcntl
import hashlib
import json
import os
import sys
import time
import uuid
from contextlib import contextmanager

DEFAULT_QUEUE_DIR = os.path.expanduser("~/workspace/telegram-bridge/queue")
DONE_HISTORY_CAP = 200
# One value for every consumer. The poller and the warm worker used to disagree
# (600s vs 120s), so a warm worker re-queued long jobs that were still running.
DEFAULT_RECLAIM_SECS = 600
WARM_HEARTBEAT_SECS = 5.0
WARM_FULL_CHECK_SECS = 5.0


def _fsync_dir(dir_path):
    try:
        fd = os.open(dir_path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _atomic_write_json(path, obj):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    _fsync_dir(directory)


def _append_jsonl_fsync(path, rows, cap=None):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    if cap is not None:
        existing = []
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                existing = [ln for ln in fh.read().splitlines() if ln.strip()]
        for r in rows:
            existing.append(json.dumps(r, ensure_ascii=False))
        existing = existing[-cap:]
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write("\n".join(existing) + ("\n" if existing else ""))
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        _fsync_dir(directory)
    else:
        with open(path, "a", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        _fsync_dir(directory)


@contextmanager
def queue_lock(queue_dir):
    os.makedirs(queue_dir, exist_ok=True)
    try:
        os.chmod(queue_dir, 0o700)
    except OSError:
        pass
    lock_path = os.path.join(queue_dir, ".queue.lock")
    with open(lock_path, "a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)


def _normalize_status(raw):
    m = {
        "queued": "PENDING",
        "inflight": "PROCESSING",
        "RECEIVED": "RECEIVED",
        "PENDING": "PENDING",
        "PROCESSING": "PROCESSING",
        "RETRY": "RETRY",
        "DONE": "DONE",
        "DEAD_LETTER": "DEAD_LETTER",
        "RESTORING": "RESTORING",
    }
    return m.get(raw, "PENDING")


def _load_pending(pending_path):
    if not os.path.isfile(pending_path) or os.path.getsize(pending_path) == 0:
        return []
    try:
        with open(pending_path, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, list):
            return []
        for b in data:
            if isinstance(b, dict):
                b["status"] = _normalize_status(b.get("status"))
                b.setdefault("retry_count", 0)
                b.setdefault("max_retries", 3)
        return data
    except (OSError, ValueError):
        return []


def _batch_event_ids(batch):
    ids = set()
    for m in batch.get("messages") or []:
        eid = m.get("event_id")
        if eid:
            ids.add(eid)
    for c in batch.get("callbacks") or []:
        eid = c.get("event_id")
        if eid:
            ids.add(eid)
    return ids


def cmd_enqueue(queue_dir, now, max_retries):
    raw = sys.stdin.read().strip()
    if not raw:
        print("[]")
        return 0
    incoming = json.loads(raw)
    if isinstance(incoming, dict):
        incoming = [incoming]

    pending_path = os.path.join(queue_dir, "pending.json")
    added = []
    with queue_lock(queue_dir):
        items = _load_pending(pending_path)
        existing_eids = set()
        for b in items:
            existing_eids |= _batch_event_ids(b)

        for b in incoming:
            if not isinstance(b, dict):
                continue
            b_eids = _batch_event_ids(b)
            if b_eids and b_eids.issubset(existing_eids):
                continue
            b["status"] = "PENDING"
            b.setdefault("received_at", now)
            b.setdefault("landed_at", now)
            b["woken_at"] = None
            b["retry_count"] = int(b.get("retry_count") or 0)
            b["max_retries"] = int(b.get("max_retries") or max_retries)
            b.setdefault("next_retry_at", None)
            items.append(b)
            existing_eids |= b_eids
            added.append(b)
        _atomic_write_json(pending_path, items)
    print(json.dumps(added, ensure_ascii=False))
    return 0


def _reply_failure(batch):
    operations = batch.get("reply_operations") or []
    permanent = next((op for op in operations if op.get("status") == "permanent"), None)
    retryable = [op for op in operations if op.get("status") == "retryable"]
    delays = [op.get("retry_after", 0) for op in retryable]
    retry_after = max([0] + [d for d in delays if type(d) is int and d > 0])
    return permanent, retry_after


def _mark_dead_letter(batch, now, reason=None):
    batch["status"] = "DEAD_LETTER"
    batch["dead_at"] = now
    batch["next_retry_at"] = None
    if reason:
        batch["last_error"] = reason


def _reclaim_and_promote_unlocked(items, now, reclaim_secs, dead_letter_path):
    kept = []
    dead = []
    for b in items:
        st = _normalize_status(b.get("status"))
        woken_at = b.get("woken_at")
        retries = int(b.get("retry_count") or 0)
        max_r = int(b.get("max_retries") or 3)

        if st == "PROCESSING" and woken_at is not None and (now - woken_at) >= reclaim_secs:
            retries += 1
            b["retry_count"] = retries
            permanent, retry_after = _reply_failure(b)
            b["last_error"] = f"processing_timeout_after_{reclaim_secs}s"
            b.pop("worker_id", None)
            b["woken_at"] = None
            if permanent or retries > max_r:
                _mark_dead_letter(b, now, permanent.get("error") if permanent else None)
                dead.append(b)
                continue
            backoff = max(min(30 * (2 ** (retries - 1)), 300), retry_after)
            b["status"] = "RETRY"
            b["next_retry_at"] = now + backoff
            st = "RETRY"

        if st == "RETRY":
            due = b.get("next_retry_at")
            if due is None or now >= due:
                b["status"] = "PENDING"
                b["next_retry_at"] = None

        kept.append(b)

    if dead:
        _append_jsonl_fsync(dead_letter_path, dead)
    return kept, dead


def cmd_reclaim_and_list(queue_dir, now, reclaim_secs):
    pending_path = os.path.join(queue_dir, "pending.json")
    dl_path = os.path.join(queue_dir, "dead_letter.jsonl")
    with queue_lock(queue_dir):
        items = _load_pending(pending_path)
        before = json.dumps(items, sort_keys=True)
        kept, _ = _reclaim_and_promote_unlocked(items, now, reclaim_secs, dl_path)
        if json.dumps(kept, sort_keys=True) != before:
            _atomic_write_json(pending_path, kept)
        ready = [b for b in kept if b.get("status") == "PENDING"]
    print(json.dumps(ready, ensure_ascii=False))
    return 0


def claim_pending(queue_dir, now, reclaim_secs, claimed_by=None):
    """Atomically move every ready batch to PROCESSING and return them.

    Writes (and fsyncs) only when something changed: this runs in an idle loop.
    """
    pending_path = os.path.join(queue_dir, "pending.json")
    dl_path = os.path.join(queue_dir, "dead_letter.jsonl")
    with queue_lock(queue_dir):
        items = _load_pending(pending_path)
        before = json.dumps(items, sort_keys=True)
        kept, _ = _reclaim_and_promote_unlocked(items, now, reclaim_secs, dl_path)
        claimed = []
        for b in kept:
            if b.get("status") == "PENDING":
                b["status"] = "PROCESSING"
                b["woken_at"] = now
                if claimed_by:
                    b["claimed_by"] = claimed_by
                claimed.append(b)
        if json.dumps(kept, sort_keys=True) != before:
            _atomic_write_json(pending_path, kept)
    return claimed


def cmd_claim_pending(queue_dir, now, reclaim_secs):
    claimed = claim_pending(queue_dir, now, reclaim_secs)
    print(json.dumps(claimed, ensure_ascii=False))
    return 0 if claimed else 1


def _read_marker(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_marker(path, worker_id, started_at, now):
    # No fsync: a lost heartbeat is harmless, and this repeats while idle.
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"worker_id": worker_id, "started_at": started_at, "last_heartbeat": now}, fh)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def marker_active(marker, now):
    heartbeat = marker.get("last_heartbeat")
    return isinstance(heartbeat, (int, float)) and now - heartbeat < 60


def _drop_marker_unlocked(marker_path, worker_id):
    marker = _read_marker(marker_path)
    if marker.get("worker_id") == worker_id:
        try:
            os.unlink(marker_path)
        except FileNotFoundError:
            pass


def release_worker(queue_dir, worker_id, only_if_finished=False):
    """Never clear another worker's lease; all marker mutation uses queue_lock."""
    with queue_lock(queue_dir):
        if only_if_finished:
            items = _load_pending(os.path.join(queue_dir, "pending.json"))
            if any(b.get("worker_id") == worker_id and b.get("status") == "PROCESSING" for b in items):
                return
        _drop_marker_unlocked(os.path.join(queue_dir, "warm.json"), worker_id)


class StaleBatch(RuntimeError):
    """A batch's owner changed since this worker received its payload."""


def owns_batch(batch, worker_id):
    if batch.get("status") == "RESTORING" or (batch.get("manual_resolutions") and not worker_id):
        return False
    owner = batch.get("worker_id")
    # Legacy batches lack an owner, but a caller presenting an owner must
    # never mutate a different or already-released batch.
    return owner == worker_id and (owner is None or batch.get("status") == "PROCESSING")


@contextmanager
def edit_batch(queue_dir, batch_id, worker_id=None):
    """Persist per-batch reply progress without rewriting concurrent queue changes."""
    path = os.path.join(queue_dir, "pending.json")
    with queue_lock(queue_dir):
        items = _load_pending(path)
        batch = next((b for b in items if b.get("batch_id") == batch_id), None)
        if batch is None or not owns_batch(batch, worker_id):
            raise StaleBatch(f"batch unavailable or ownership changed: {batch_id}")
        before = json.dumps(batch, sort_keys=True)
        yield batch
        if json.dumps(batch, sort_keys=True) != before:
            _atomic_write_json(path, items)


def _ready_unlocked(queue_dir, now, reclaim_secs):
    path = os.path.join(queue_dir, "pending.json")
    items = _load_pending(path)
    before = json.dumps(items, sort_keys=True)
    items, _ = _reclaim_and_promote_unlocked(
        items, now, reclaim_secs, os.path.join(queue_dir, "dead_letter.jsonl"))
    ready = [b for b in items if b.get("status") == "PENDING"]
    return path, items, before, ready


def _claim_ready_unlocked(ready, now, worker_id, source):
    for b in ready:
        b.update(status="PROCESSING", woken_at=now, worker_id=worker_id, claimed_by=source)


def _save_changed(path, items, before):
    if json.dumps(items, sort_keys=True) != before:
        _atomic_write_json(path, items)


def _direct_only(batches):
    return all(not b.get("callbacks") and all(
        m.get("media_kind") == "text" and not (m.get("text") or "").startswith("/")
        for m in b.get("messages") or []) for b in batches)


def poller_claim(queue_dir, now, reclaim_secs):
    """Check the lease, claim current ready work and establish ownership atomically."""
    marker_path = os.path.join(queue_dir, "warm.json")
    with queue_lock(queue_dir):
        path, items, before, ready = _ready_unlocked(queue_dir, now, reclaim_secs)
        if not ready:
            _save_changed(path, items, before)
            return {"status": "empty", "batches": []}
        if marker_active(_read_marker(marker_path), now):
            _save_changed(path, items, before)
            return {"status": "warm", "batches": []}
        worker_id = "w" + uuid.uuid4().hex
        _claim_ready_unlocked(ready, now, worker_id, "direct")
        _save_changed(path, items, before)
        if _direct_only(ready):
            _write_marker(marker_path, worker_id, now, now + 30)
        return {"status": "claimed", "worker_id": worker_id, "batches": ready}


def _signature(path):
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def wait_pending(queue_dir, worker_id, idle_secs, total_secs, reclaim_secs=DEFAULT_RECLAIM_SECS, poll_secs=0.2):
    """Wait with an owner-fenced lease and a fixed total lifetime."""
    os.makedirs(queue_dir, exist_ok=True)
    pending_path = os.path.join(queue_dir, "pending.json")
    marker_path = os.path.join(queue_dir, "warm.json")
    call_start = time.time()
    with queue_lock(queue_dir):
        previous = _read_marker(marker_path)
        if marker_active(previous, int(call_start)) and previous.get("worker_id") != worker_id:
            return [], "ownership_lost"
        started_at = int(call_start)
        if previous.get("worker_id") == worker_id and isinstance(previous.get("started_at"), int):
            started_at = previous["started_at"]
    last_sig, last_beat, last_check = object(), 0.0, 0.0
    try:
        while True:
            now = time.time()
            sig = _signature(pending_path)
            total = now - started_at >= total_secs
            idle = now - call_start >= idle_secs
            check = sig != last_sig or now - last_check >= WARM_FULL_CHECK_SECS or idle
            heartbeat = now - last_beat >= WARM_HEARTBEAT_SECS
            if total or check or heartbeat:
                with queue_lock(queue_dir):
                    marker = _read_marker(marker_path)
                    # An expired or released lease may have been taken over by a
                    # poller. Never overwrite a different worker's fresh lease.
                    if marker_active(marker, int(now)) and marker.get("worker_id") != worker_id:
                        return [], "ownership_lost"
                    if total:
                        _drop_marker_unlocked(marker_path, worker_id)
                        return [], "total"
                    if heartbeat:
                        _write_marker(marker_path, worker_id, started_at, int(now))
                        last_beat = now
                    if check:
                        last_sig, last_check = sig, now
                        path, items, before, ready = _ready_unlocked(queue_dir, int(now), reclaim_secs)
                        if ready:
                            _claim_ready_unlocked(ready, int(now), worker_id, "warm")
                            _save_changed(path, items, before)
                            _write_marker(marker_path, worker_id, started_at, int(now))
                            return ready, "claimed"
                        _save_changed(path, items, before)
                    if idle:
                        # Claim-or-release is one locked transaction. An enqueue
                        # after release is visible to the next poller.
                        _drop_marker_unlocked(marker_path, worker_id)
                        return [], "idle"
            time.sleep(poll_secs)
    except BaseException:
        release_worker(queue_dir, worker_id)
        raise


def public_batches(batches):
    return [dict({k: v for k, v in b.items() if k not in ("reply_operations", "manual_resolutions", "restore_decision")},
                 manually_reconciled=bool(b.get("manual_resolutions")),
                 pending_reply_message_ids=sorted({i for op in b.get("reply_operations") or []
                                                   for i in op.get("message_ids", [])}))
            for b in batches]


def with_context(batches, queue_dir):
    """Attach chat context when batch_context.py is installed; never fail on it."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import batch_context

        return batch_context.attach(batches, os.path.dirname(os.path.abspath(queue_dir)))
    except Exception:
        return public_batches(batches)


def cmd_wait_pending(queue_dir, worker_id, idle_secs, total_secs, reclaim_secs):
    claimed, reason = wait_pending(queue_dir, worker_id, idle_secs, total_secs, reclaim_secs)
    if claimed:
        print(json.dumps(with_context(claimed, queue_dir), ensure_ascii=False))
        return 0
    if reason == "total":
        return 3
    if reason == "ownership_lost":
        return 4
    return 2


def cmd_mark_processing(queue_dir, batch_ids, now):
    pending_path = os.path.join(queue_dir, "pending.json")
    id_set = set(batch_ids)
    with queue_lock(queue_dir):
        items = _load_pending(pending_path)
        for b in items:
            if b.get("batch_id") in id_set and b.get("status") == "PENDING":
                b["status"] = "PROCESSING"
                b["woken_at"] = now
        _atomic_write_json(pending_path, items)
    return 0


def _unconfirmed_manual_work(batch, message_ids, callback_ids):
    if not batch.get("manual_resolutions"):
        return False
    covered = set(batch.get("reply_done_ids") or []) | set(batch.get("reply_skipped_ids") or []) | set(message_ids)
    return (any(m["message_id"] not in covered for m in batch.get("messages", []))
            or any(c["callback_id"] not in callback_ids for c in batch.get("callbacks", [])))


def cmd_mark_done(queue_dir, batch_ids, now, worker_id=None, message_ids=(), callback_ids=()):
    if (message_ids or callback_ids) and len(batch_ids) != 1:
        print("explicit handled IDs require exactly one batch", file=sys.stderr)
        return 1
    pending_path = os.path.join(queue_dir, "pending.json")
    done_path = os.path.join(queue_dir, "done.jsonl")
    id_set = set(batch_ids)
    with queue_lock(queue_dir):
        items = _load_pending(pending_path)
        kept = []
        finished = []
        blocked = []
        for b in items:
            if b.get("batch_id") in id_set and (not owns_batch(b, worker_id) or b.get("reply_operations")
                                               or _unconfirmed_manual_work(b, message_ids, callback_ids)):
                kept.append(b)
                blocked.append(b.get("batch_id"))
            elif b.get("batch_id") in id_set:
                finished.append({
                    "batch_id": b.get("batch_id"),
                    "chat_id": b.get("chat_id"),
                    "message_thread_id": b.get("message_thread_id"),
                    "status": "DONE",
                    "done_at": now,
                    **({"manual_resolutions": b["manual_resolutions"]} if b.get("manual_resolutions") else {}),
                    "event_ids": sorted(_batch_event_ids(b)),
                })
            else:
                kept.append(b)
        _atomic_write_json(pending_path, kept)
        if finished:
            _append_jsonl_fsync(done_path, finished, cap=DONE_HISTORY_CAP)
    if blocked:
        print(f"ownership changed, unresolved reply, or unconfirmed messages/callbacks in batches: {blocked}", file=sys.stderr)
        return 1
    return 0


def cmd_mark_retry(queue_dir, batch_ids, now, reason, immediate, worker_id=None):
    pending_path = os.path.join(queue_dir, "pending.json")
    dl_path = os.path.join(queue_dir, "dead_letter.jsonl")
    id_set = set(batch_ids)
    with queue_lock(queue_dir):
        items = _load_pending(pending_path)
        kept = []
        dead = []
        blocked = []
        for b in items:
            if b.get("batch_id") in id_set and not owns_batch(b, worker_id):
                kept.append(b)
                blocked.append(b.get("batch_id"))
            elif b.get("batch_id") in id_set:
                b.pop("worker_id", None)
                b["woken_at"] = None
                if reason:
                    b["last_error"] = reason
                permanent, retry_after = _reply_failure(b)
                if permanent:
                    _mark_dead_letter(b, now, permanent.get("error") or "permanent reply rejection")
                    dead.append(b)
                elif immediate and not b.get("reply_operations"):
                    # Zero-delay release is for unattempted work only. Any
                    # journaled reply must consume the bounded retry budget.
                    b["status"] = "PENDING"
                    b["next_retry_at"] = None
                    kept.append(b)
                else:
                    retries = int(b.get("retry_count") or 0) + 1
                    max_r = int(b.get("max_retries") or 3)
                    b["retry_count"] = retries
                    if retries > max_r:
                        _mark_dead_letter(b, now)
                        dead.append(b)
                    else:
                        backoff = max(min(30 * (2 ** (retries - 1)), 300), retry_after)
                        b["status"] = "RETRY"
                        b["next_retry_at"] = now + backoff
                        kept.append(b)
            else:
                kept.append(b)
        _atomic_write_json(pending_path, kept)
        if dead:
            _append_jsonl_fsync(dl_path, dead)
        if worker_id and not any(b.get("worker_id") == worker_id and b.get("status") == "PROCESSING" for b in kept):
            _drop_marker_unlocked(os.path.join(queue_dir, "warm.json"), worker_id)
    if blocked:
        print(f"ownership changed for batches: {blocked}", file=sys.stderr)
        return 1
    return 0


def _read_resolution_queue(path):
    """Fail closed instead of treating a damaged queue as empty."""
    try:
        with open(path, encoding="utf-8") as fh:
            items = json.load(fh)
    except FileNotFoundError:
        return []
    if not isinstance(items, list) or not all(isinstance(b, dict) for b in items):
        raise ValueError("invalid pending queue")
    return items


def _resolution_candidate(queue_dir, batch_id, from_dead, items):
    if not from_dead:
        batch = next((b for b in items if b.get("batch_id") == batch_id), None)
        if not batch or batch.get("status") == "RESTORING":
            raise ValueError("no live batch; for dead letters use --from-dead-letter")
        return batch, None
    candidate = None
    with open(os.path.join(queue_dir, "dead_letter.jsonl"), encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                record = json.loads(line)
                if record.get("batch_id") == batch_id:
                    candidate = record
    if candidate is None:
        raise ValueError("batch not in dead letters")
    # Keep the source log immutable. Each distinct exhausted generation has
    # its own receipt, which must outlive the bounded DONE ledger.
    token = hashlib.sha256(json.dumps(candidate, sort_keys=True).encode()).hexdigest()
    return candidate, token


def _check_delivery_evidence(chat_id, keys):
    """Check even expired on-disk evidence. Never edit or forget an old attempt."""
    path = os.environ.get("TELEGRAM_SEND_LEDGER", os.path.expanduser("~/.cache/telegram-send-ledger.json"))
    if not os.path.isdir(os.path.dirname(os.path.abspath(path))):
        return
    with open(path + ".lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        try:
            with open(path, encoding="utf-8") as fh:
                entries = json.load(fh)["entries"]
        except FileNotFoundError:
            return
        if not isinstance(entries, list):
            raise ValueError("invalid send ledger")
        for entry in entries:
            if str(entry["chat_id"]) != str(chat_id):
                continue
            key = entry["key"]
            if any(key == k or key.startswith(k + ":part:") for k in keys):
                if entry.get("status", "SENT") not in ("FAILED", "UNKNOWN"):
                    raise ValueError("ledger records a delivery or invalid state; refusing whole-reply retry")


def cmd_resolve_reply(queue_dir, batch_id, op_key, outcome, now, from_dead=False, confirm_none=False):
    """Record a verified operator decision. This command never sends or ACKs."""
    pending_path = os.path.join(queue_dir, "pending.json")
    try:
        if outcome == "not-sent" and not confirm_none:
            raise ValueError("verify ALL chunks in Telegram, then pass --confirm-none-delivered")
        # Locate the lock without holding queue_lock while acquiring chat lock.
        with queue_lock(queue_dir):
            source, token = _resolution_candidate(queue_dir, batch_id, from_dead, _read_resolution_queue(pending_path))
            chat_id = str(int(source["chat_id"]))
            snapshot = json.dumps(source, sort_keys=True)
        lockdir = os.path.join(queue_dir, "keepers")
        os.makedirs(lockdir, exist_ok=True)
        with open(os.path.join(lockdir, f"reply_{chat_id}.lock"), "a+") as send_lock:
            fcntl.flock(send_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with queue_lock(queue_dir):
                items = _read_resolution_queue(pending_path)
                batch, current_token = _resolution_candidate(queue_dir, batch_id, from_dead, items)
                if token != current_token or json.dumps(batch, sort_keys=True) != snapshot:
                    raise ValueError("batch generation, state or owner changed; inspect again")
                live = next((b for b in items if b.get("batch_id") == batch_id), None)
                decision = {"source": token, "key": op_key, "outcome": outcome}
                receipt = os.path.join(queue_dir, "resolution-receipts", token + ".json") if token else None
                staged = bool(token and live and live.get("status") == "RESTORING"
                              and live.get("restore_decision") == decision)
                if token and not staged and (live or os.path.exists(receipt)):
                    raise ValueError("dead-letter generation already restored or another live batch exists")
                if staged:
                    batch = live
                else:
                    op = next((o for o in batch.get("reply_operations", []) if o.get("key") == op_key), None)
                    if not op or op.get("status") not in ("sending", "unknown"):
                        raise ValueError("operation not ambiguous or attempt key no longer current")
                    if not op.get("message_ids") or not isinstance(op.get("text"), str):
                        raise ValueError("incomplete frozen operation")
                    prior = batch.setdefault("manual_resolutions", [])
                    old_owner = batch.get("worker_id")
                    if outcome == "sent":
                        # Let reply.py record the original body, commit only the
                        # covered IDs, and ACK only if the full batch is done.
                        op.update(status="sent")
                    else:
                        _check_delivery_evidence(chat_id, [op_key]+[r["key"] for r in prior if r.get("outcome") == "not-sent"
                                                and set(r.get("message_ids", [])) & set(op["message_ids"])])
                        # New attempt namespace only after explicit confirmation.
                        # Preserve original text, prefix, ordering and grouping.
                        op.update(key="manual-reply:" + uuid.uuid4().hex, status="prepared")
                    prior.append(dict(decision, at=now, owner=old_owner, message_ids=op["message_ids"],
                                      prior_retry_count=batch.get("retry_count", 0), next_key=op["key"]))
                    batch.pop("worker_id", None)
                    batch.pop("dead_at", None)
                    batch.update(status="PENDING", woken_at=None, next_retry_at=None, retry_count=0,
                                 last_error="manual_confirmed_" + outcome, resolved_at=now)
                    if token:
                        # Publish a nonclaimable staged row BEFORE consuming the
                        # archive receipt. Repeating this command repairs either
                        # crash window without resurrecting already-finished work.
                        batch.update(status="RESTORING", restore_decision=decision)
                        items.append(batch)
                        _atomic_write_json(pending_path, items)
                    if old_owner and not any(b.get("worker_id") == old_owner and b.get("status") == "PROCESSING" for b in items):
                        _drop_marker_unlocked(os.path.join(queue_dir, "warm.json"), old_owner)
                if token:
                    _atomic_write_json(receipt, dict(decision, at=now))
                    batch.pop("restore_decision", None)
                    batch["status"] = "PENDING"
                _atomic_write_json(pending_path, items)
        print(json.dumps({"ok": True, "status": "PENDING", "outcome": outcome,
                          "batch_id": batch_id, "action": "worker will finish; do not manually ACK"}))
        return 0
    except BlockingIOError:
        print("reply is actively sending; wait and verify delivery again", file=sys.stderr)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print(f"cannot reconcile: {exc}", file=sys.stderr)
    return 1


def cmd_inspect(queue_dir):
    pending_path = os.path.join(queue_dir, "pending.json")
    dl_path = os.path.join(queue_dir, "dead_letter.jsonl")
    with queue_lock(queue_dir):
        items = _load_pending(pending_path)
        counts = {"PENDING": 0, "PROCESSING": 0, "RETRY": 0}
        for b in items:
            st = _normalize_status(b.get("status"))
            counts[st] = counts.get(st, 0) + 1
        dl_count = 0
        if os.path.isfile(dl_path):
            with open(dl_path, encoding="utf-8") as fh:
                dl_count = sum(1 for ln in fh if ln.strip())
        counts["DEAD_LETTER"] = dl_count
    print(json.dumps(counts, ensure_ascii=False))
    return 0


def main():
    ap = argparse.ArgumentParser(description="Durable queue state machine for telegram-muse-bridge")
    ap.add_argument("--queue-dir", default=os.environ.get("TELEGRAM_BRIDGE_QUEUE_DIR", DEFAULT_QUEUE_DIR))
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_enq = sub.add_parser("enqueue")
    p_enq.add_argument("--now", type=int, default=None)
    p_enq.add_argument("--max-retries", type=int, default=3)

    p_rec = sub.add_parser("reclaim-and-list")
    p_rec.add_argument("--now", type=int, default=None)
    p_rec.add_argument("--reclaim-secs", type=int, default=DEFAULT_RECLAIM_SECS)

    p_clm = sub.add_parser("claim-pending")
    p_clm.add_argument("--now", type=int, default=None)
    p_clm.add_argument("--reclaim-secs", type=int, default=DEFAULT_RECLAIM_SECS)

    p_poll = sub.add_parser("poller-claim")
    p_poll.add_argument("--now", type=int, default=None)
    p_poll.add_argument("--reclaim-secs", type=int, default=DEFAULT_RECLAIM_SECS)
    p_release = sub.add_parser("release-worker")
    p_release.add_argument("--worker-id", required=True)

    p_wait = sub.add_parser("wait-pending")
    p_wait.add_argument("--worker-id", required=True)
    p_wait.add_argument("--idle-secs", type=int, default=180)
    p_wait.add_argument("--total-secs", type=int, default=600)
    p_wait.add_argument("--reclaim-secs", type=int, default=DEFAULT_RECLAIM_SECS)

    p_proc = sub.add_parser("mark-processing")
    p_proc.add_argument("--now", type=int, default=None)
    p_proc.add_argument("batch_ids", nargs="+")

    p_done = sub.add_parser("mark-done")
    p_done.add_argument("--now", type=int, default=None)
    p_done.add_argument("--worker-id")
    p_done.add_argument("--handled-message-id", type=int, action="append", default=[])
    p_done.add_argument("--handled-callback-id", action="append", default=[])
    p_done.add_argument("batch_ids", nargs="+")

    p_ret = sub.add_parser("mark-retry")
    p_ret.add_argument("--now", type=int, default=None)
    p_ret.add_argument("--worker-id")
    p_ret.add_argument("--reason", default="")
    p_ret.add_argument("--immediate", action="store_true")
    p_ret.add_argument("batch_ids", nargs="+")

    p_res = sub.add_parser("resolve-reply")
    p_res.add_argument("--batch-id", required=True)
    p_res.add_argument("--key", required=True)
    p_res.add_argument("--from-dead-letter", action="store_true")
    p_res.add_argument("--confirm-none-delivered", action="store_true")
    p_res.add_argument("--outcome", choices=["sent", "not-sent"], required=True)
    p_res.add_argument("--now", type=int, default=None)

    sub.add_parser("inspect")

    args = ap.parse_args()
    now = getattr(args, "now", None)
    if now is None:
        now = int(time.time())

    if args.cmd == "enqueue":
        return cmd_enqueue(args.queue_dir, now, args.max_retries)
    if args.cmd == "reclaim-and-list":
        return cmd_reclaim_and_list(args.queue_dir, now, args.reclaim_secs)
    if args.cmd == "claim-pending":
        return cmd_claim_pending(args.queue_dir, now, args.reclaim_secs)
    if args.cmd == "poller-claim":
        result = poller_claim(args.queue_dir, now, args.reclaim_secs)
        result["batches"] = with_context(result["batches"], args.queue_dir)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.cmd == "release-worker":
        release_worker(args.queue_dir, args.worker_id)
        return 0
    if args.cmd == "wait-pending":
        return cmd_wait_pending(args.queue_dir, args.worker_id, args.idle_secs, args.total_secs, args.reclaim_secs)
    if args.cmd == "mark-processing":
        return cmd_mark_processing(args.queue_dir, args.batch_ids, now)
    if args.cmd == "mark-done":
        return cmd_mark_done(args.queue_dir, args.batch_ids, now, args.worker_id, args.handled_message_id, args.handled_callback_id)
    if args.cmd == "mark-retry":
        return cmd_mark_retry(args.queue_dir, args.batch_ids, now, args.reason, args.immediate, args.worker_id)
    if args.cmd == "resolve-reply":
        return cmd_resolve_reply(args.queue_dir, args.batch_id, args.key, args.outcome, now, args.from_dead_letter, args.confirm_none_delivered)
    if args.cmd == "inspect":
        return cmd_inspect(args.queue_dir)
    return 2


if __name__ == "__main__":
    sys.exit(main())
