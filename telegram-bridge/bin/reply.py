#!/usr/bin/env python3
"""Answer Telegram messages in one step: check, send, record, ack, time, wait.

A direct reply used to take the worker about nine tool calls, each followed by
another model round trip. This does the bookkeeping in one process.

  reply.py --batch-id <id> [--worker-id <owner>] --message-id <mid> [--message-id <mid2>] \\
           [--skip <mid>] [--then-wait <worker_id>] <<'REPLY'
  reply text (Markdown)
  REPLY

- The chat, topic, sender and user text come from the queued batch, so a reply
  can only go to the chat the message came from.
- Several --message-id values mean one reply answers all of them.
- The batch is acked once each of its messages is answered or skipped. A batch
  with callbacks is never acked here; it belongs to the main session.
- --then-wait blocks for the next batches after a full ack, like warm-wait.sh.

Prints one JSON object. Exit 0: replied (or already replied). Exit 1: not
delivered, nothing recorded or acked. Exit 2: bad arguments.
"""
import argparse
import importlib.util
import json
import os
import sys
import time

BIN_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_BASE = os.path.expanduser("~/workspace/telegram-bridge")
DEFAULT_HELPER = os.path.expanduser("~/workspace/custom-connectors/custom.telegram-bot/bin/telegram_bot.py")


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


queue_store = _load_module("queue_store", os.path.join(BIN_DIR, "queue_store.py"))
record_state = _load_module("record_state", os.path.join(BIN_DIR, "record-state.py"))
metrics = _load_module("metrics", os.path.join(BIN_DIR, "metrics.py"))


def find_batch(queue_dir, batch_id):
    with queue_store.queue_lock(queue_dir):
        items = queue_store._load_pending(os.path.join(queue_dir, "pending.json"))
    return next((b for b in items if b.get("batch_id") == batch_id), None)


def handled_keys(state_path):
    return set((record_state.load(state_path) or {}).get("handled_message_ids") or [])


def record(state_dir, config_path, chat_id, thread_id, messages, text, reply_id, operation_id):
    """Store the user turns and the reply in one locked write."""
    path = record_state.state_path(state_dir, chat_id, thread_id)
    transcript = record_state.transcript_path(state_dir, chat_id, thread_id)
    at = record_state.datetime.now(record_state.CST).isoformat(timespec="seconds")
    entries = []
    with record_state.state_lock(path):
        data = record_state.load(path) or record_state.new_state(chat_id, thread_id)
        if thread_id is not None:
            data["message_thread_id"] = thread_id
        operations = data.get("recorded_reply_operations") or []
        if operation_id in operations:
            return
        handled = data.get("handled_message_ids") or []
        for m in messages:
            key = f"m:{chat_id}:{m['message_id']}"
            if key in handled:
                continue
            handled.append(key)
            entry = {"at": at, "message_id": int(m["message_id"]), "role": "user", "text": m.get("text") or ""}
            if m.get("from_id"):
                entry["from_id"] = int(m["from_id"])
            if m.get("from_first_name"):
                entry["from_first_name"] = m["from_first_name"]
            entries.append((int(m["message_id"]), entry))
        if not entries:
            return
        source = int(messages[-1]["message_id"])
        entries.append((source, {"at": at, "message_id": int(reply_id) if reply_id is not None else None, "role": "assistant", "text": text}))
        data["recorded_reply_operations"] = (operations + [operation_id])[-200:]
        data["handled_message_ids"] = handled[-50:]
        data["recent_turns"] = ((data.get("recent_turns") or []) + [e for _, e in entries])[-100:]
        record_state.save(path, data)
        for _, entry in entries:
            record_state._append_transcript(transcript, entry, config_path)
    for source, entry in entries:
        record_state._fire_on_record_hook(config_path, {
            "event": "turn_recorded", "chat_id": int(chat_id), "message_thread_id": thread_id,
            "source_message_id": source, "entry": entry,
        })


def record_metrics(path, batch, messages, replied_at):
    try:
        for m in messages:
            sent, landed, woken = m.get("tg_date"), batch.get("landed_at"), batch.get("woken_at")
            row = {
                "ts": round(replied_at, 2), "chat_id": str(batch["chat_id"]), "message_id": str(m["message_id"]),
                "mode": "warm" if batch.get("claimed_by") == "warm" else "direct",
            }
            if sent and landed:
                row["poll_lag_s"] = round(max(0.0, landed - sent), 2)
            if landed and woken:
                row["wake_lag_s"] = round(max(0.0, woken - landed), 2)
            if woken:
                row["reply_lag_s"] = round(max(0.0, replied_at - woken), 2)
            if sent:
                row["e2e_s"] = round(max(0.0, replied_at - sent), 2)
            metrics.record_metric(path, row)
    except Exception:
        pass  # timing must never break a delivered reply


def main():
    ap = argparse.ArgumentParser(description="Send, record and ack one Telegram reply")
    ap.add_argument("--batch-id", required=True)
    ap.add_argument("--message-id", type=int, action="append", required=True)
    ap.add_argument("--skip", type=int, action="append", default=[])
    ap.add_argument("--worker-id", default=None)
    ap.add_argument("--then-wait", metavar="WORKER_ID", default=None)
    ap.add_argument("--idle-secs", type=int, default=180)
    ap.add_argument("--total-secs", type=int, default=600)
    ap.add_argument("--base-dir", default=os.environ.get("TELEGRAM_BRIDGE_DIR", DEFAULT_BASE))
    ap.add_argument("--helper", default=os.environ.get("TELEGRAM_BOT_HELPER", DEFAULT_HELPER))
    args = ap.parse_args()

    def out(code, **fields):
        sys.stdout.buffer.write((json.dumps(fields, ensure_ascii=False) + "\n").encode("utf-8"))
        return code

    text = sys.stdin.buffer.read().decode("utf-8", "replace").strip()
    queue_dir = os.path.join(args.base_dir, "queue")
    state_dir = os.path.join(args.base_dir, "state")
    config_path = os.path.join(args.base_dir, "config.json")

    batch = find_batch(queue_dir, args.batch_id)
    if batch is None:
        return out(2, ok=False, error="batch not in queue (already acked?)")
    by_id = {int(m["message_id"]): m for m in batch.get("messages") or []}
    unknown = [i for i in args.message_id + args.skip if i not in by_id]
    if unknown:
        return out(2, ok=False, error=f"message ids not in this batch: {unknown}")

    chat_id, thread_id = str(batch["chat_id"]), batch.get("message_thread_id")
    state_path = record_state.state_path(state_dir, chat_id, thread_id)
    # Serialize replies per chat, including checking/persisting the operation
    # before sending. Pending batches are re-read after taking the send lock.
    os.makedirs(os.path.join(queue_dir, "keepers"), exist_ok=True)
    with open(os.path.join(queue_dir, "keepers", f"reply_{chat_id}.lock"), "a+") as send_lock:
        queue_store.fcntl.flock(send_lock.fileno(), queue_store.fcntl.LOCK_EX)
        batch = find_batch(queue_dir, args.batch_id)
        if batch is None:
            return out(2, ok=False, error="batch not in queue (already acked?)")
        owner = args.worker_id
        if not queue_store.owns_batch(batch, owner) or (owner and args.then_wait and args.then_wait != owner):
            return out(2, ok=False, error="worker does not own batch; stop processing")
        # Store completed and skipped IDs with the batch, not the bounded chat
        # history. Seed from the legacy chat history only for unjournaled work.
        requested = list(dict.fromkeys(args.message_id))
        with queue_store.edit_batch(queue_dir, args.batch_id, owner) as live:
            done = set(live.get("reply_done_ids") or [])
            skipped = set(live.get("reply_skipped_ids") or [])
            operations = list(live.get("reply_operations") or [])
            reserved = {i for op in operations for i in op["message_ids"]}
            history = handled_keys(state_path)
            done.update(i for i in by_id if i not in reserved and f"m:{chat_id}:{i}" in history)
            # A reserved operation cannot be silently skipped during recovery.
            skipped.update(i for i in args.skip if i not in reserved and i not in requested)

            # Recover the original grouping and body even if a new worker asks
            # to answer a different subset. Never create an overlapping send.
            wanted = [i for i in requested if i not in done and i not in skipped]
            operation = next((op for op in operations if set(wanted) & set(op["message_ids"])), None)
            if operation is None and wanted:
                if not text:
                    return out(2, ok=False, error="empty reply text on stdin for new operation")
                source = wanted[-1]
                operation = {
                    "key": f"reply:{chat_id}:{source}",
                    "message_ids": wanted,
                    "text": text,
                    "prefix": (record_state.load(config_path) or {}).get("response_prefix") or "",
                    "status": "prepared",
                }
                operations.append(operation)
            live["reply_operations"] = operations
            live["reply_done_ids"] = sorted(done)
            live["reply_skipped_ids"] = sorted(skipped)
            if operation is not None:
                operation = dict(operation)

        result = {"ok": True, "already_handled": operation is None}

        def save_operation(status, **fields):
            with queue_store.edit_batch(queue_dir, args.batch_id, owner) as live:
                entry = next(op for op in live["reply_operations"] if op["key"] == operation["key"])
                entry.update(status=status, **fields)
            operation.update(status=status, **fields)

        if operation is not None:
            messages = [by_id[i] for i in operation["message_ids"]]
            source = messages[-1]["message_id"]
            bot = _load_module("telegram_bot", args.helper)
            if operation["status"] in ("sending", "unknown"):
                # The prior process crossed the side-effect boundary. Check
                # the helper's durable ledger, but never re-send if delivery
                # is ambiguous (including death before the ledger was written).
                lookup = getattr(bot, "_ledger_lookup", None)
                hit = lookup(chat_id, operation["key"]) if lookup else None
                if hit and hit.get("status") == "SENT":
                    save_operation("sent", sent_ids=hit.get("message_ids") or [])
                else:
                    return out(1, ok=False, status="UNKNOWN",
                               error="previous reply not confirmed; inspect before retrying")
            if operation["status"] == "permanent":
                return out(1, ok=False, status="FAILED", permanent=True,
                           error_code=operation.get("error_code"),
                           error=operation.get("error") or "permanent rejection; do not resend")
            if operation["status"] in ("prepared", "retryable"):
                save_operation("sending")
                try:
                    sent = bot.send_text(
                        chat_id, operation["text"],
                        reply_to_message_id=source if chat_id.startswith("-") else None,
                        idempotency_key=operation["key"],
                        message_thread_id=thread_id, use_markdown=True,
                        prefix=operation["prefix"], structured_failure=True,
                    )
                except Exception as exc:
                    save_operation("unknown")
                    return out(1, ok=False, status="UNKNOWN", error=f"{type(exc).__name__}: {exc}"[:300])
                if not sent.get("ok"):
                    status = sent.get("status")
                    # A concrete API rejection is safe to retry using the
                    # same frozen operation. Never rely on an old FAILED
                    # ledger entry after an interrupted attempt.
                    error_code = sent.get("error_code")
                    # UNKNOWN and proxy timeouts take precedence even if an
                    # intermediary also supplied an integer error code.
                    confirmed_failed = status != "UNKNOWN" and not sent.get("ambiguous") and (
                        (status == "FAILED" and error_code is None) or (type(error_code) is int and 400 <= error_code < 500 and error_code != 408))
                    permanent = confirmed_failed and error_code in (400, 401, 403, 404, 413, 422)
                    params = sent.get("parameters")
                    retry_after = params.get("retry_after") if isinstance(params, dict) else None
                    retry_after = retry_after if type(retry_after) is int and retry_after > 0 else 0
                    error = str(sent.get("error") or sent.get("description") or sent)[:300]
                    save_operation("permanent" if permanent else "retryable" if confirmed_failed else "unknown",
                                   error_code=error_code, error=error, retry_after=retry_after)
                    return out(1, ok=False, status="FAILED" if confirmed_failed else "UNKNOWN",
                               permanent=permanent, error_code=error_code, error=error)
                ids = sent.get("message_ids") or [sent.get("message_id") or (sent.get("result") or {}).get("message_id")]
                save_operation("sent", sent_ids=ids)

            if operation["status"] != "sent":
                return out(1, ok=False, status="UNKNOWN", error="unexpected reply operation status")
            ids = operation.get("sent_ids") or []
            record(state_dir, config_path, chat_id, thread_id, messages,
                   operation["text"], ids[0] if ids else None, operation["key"])
            record_metrics(os.path.join(queue_dir, "metrics.jsonl"), batch, messages, time.time())
            with queue_store.edit_batch(queue_dir, args.batch_id, owner) as live:
                done = set(live.get("reply_done_ids") or [])
                done.update(operation["message_ids"])
                live["reply_done_ids"] = sorted(done)
                # The operation is now durable in the batch's completion set.
                live["reply_operations"] = [op for op in live["reply_operations"] if op["key"] != operation["key"]]
            result["message_ids"] = ids

        current = find_batch(queue_dir, args.batch_id)
        if current is None:
            return out(2, ok=False, error="batch disappeared while replying")
        completed = set(current.get("reply_done_ids") or []) | set(current.get("reply_skipped_ids") or [])
        remaining = [i for i in by_id if i not in completed]
        result["remaining_message_ids"] = remaining
        if current.get("manual_resolutions"):
            result["manually_reconciled"] = True
            result["remaining_callback_ids"] = [c["callback_id"] for c in current.get("callbacks", [])]
        result["acked"] = not remaining and not current.get("callbacks")
        if result["acked"]:
            if queue_store.cmd_mark_done(queue_dir, [args.batch_id], int(time.time()), owner) != 0:
                return out(1, ok=False, status="UNKNOWN", error="unresolved reply operation prevents ACK")
    # Never wait while holding the reply lock.
    if result["acked"]:
        if args.then_wait:
            claimed, reason = queue_store.wait_pending(queue_dir, args.then_wait, args.idle_secs, args.total_secs)
            result["next_batches"] = queue_store.with_context(claimed, queue_dir)
            result["wait"] = reason
        else:
            # Release only this batch's own worker, and not while it has other
            # claimed batches to reply to. Legacy unowned leases may be removed
            # only if they do not have an owner token.
            queue_store.release_worker(queue_dir, owner, only_if_finished=True)
    return out(0, **result)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except queue_store.StaleBatch as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        sys.exit(2)
