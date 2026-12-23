#!/usr/bin/env python3
"""Attach the chat context a responder needs to each queued batch.

The worker used to spend separate tool calls reading config.json and
state/<chat>.json before it could answer. This puts a bounded copy of that data
in the wake payload instead.

  batch_context.py [--base-dir <dir>] < batches.json > batches-with-context.json
"""
import argparse
import json
import os
import sys

DEFAULT_BASE = os.path.expanduser("~/workspace/telegram-bridge")
MAX_TURNS = 12
MAX_TURN_CHARS = 600
MAX_SUMMARY_CHARS = 1500
MAX_TODOS = 10
MULTI_BOT_PLACEHOLDER = "__MULTI_BOT_GROUP_CHAT_ID__"


def _load(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _clip(value, limit):
    text = str(value or "")
    return text if len(text) <= limit else text[:limit] + "…"


def build(batch, base_dir, config):
    chat_id, thread_id = str(batch.get("chat_id")), batch.get("message_thread_id")
    name = f"{chat_id}.json" if thread_id is None else f"{chat_id}-t{thread_id}.json"
    state = _load(os.path.join(base_dir, "state", name))
    handled = set(state.get("handled_message_ids") or [])
    completed = set(batch.get("reply_done_ids") or []) | set(batch.get("reply_skipped_ids") or [])
    reserved = {i for op in batch.get("reply_operations") or [] for i in op.get("message_ids", [])}
    context = {
        "summary": _clip(state.get("summary"), MAX_SUMMARY_CHARS),
        "carryover_summary": _clip(state.get("carryover_summary"), MAX_SUMMARY_CHARS),
        "todos": [_clip(json.dumps(t, ensure_ascii=False) if isinstance(t, dict) else t, 200)
                  for t in (state.get("todos") or [])[:MAX_TODOS]],
        "recent_turns": [
            {"role": t.get("role"), "from": t.get("from_first_name", ""), "text": _clip(t.get("text"), MAX_TURN_CHARS)}
            for t in (state.get("recent_turns") or [])[-MAX_TURNS:] if isinstance(t, dict)
        ],
        "pending_reply_message_ids": sorted(reserved),
        "already_handled_message_ids": [
            m.get("message_id") for m in batch.get("messages") or []
            if m.get("message_id") in completed or (m.get("message_id") not in reserved and f"m:{chat_id}:{m.get('message_id')}" in handled)
        ],
    }
    if chat_id.startswith("-"):
        groups = config.get("groups") or {}
        context["group_policy"] = groups.get(chat_id) or groups.get(MULTI_BOT_PLACEHOLDER) or {}
    return context


def attach(batches, base_dir):
    config = _load(os.path.join(base_dir, "config.json"))
    # Keep internal send-journal data (including the frozen reply body) out
    # of the model's wake payload.
    return [dict({k: v for k, v in b.items() if k not in ("reply_operations", "manual_resolutions", "restore_decision")},
                 manually_reconciled=bool(b.get("manual_resolutions")),
                 context=build(b, base_dir, config)) for b in batches]


def main():
    ap = argparse.ArgumentParser(description="Attach chat context to queued batches")
    ap.add_argument("--base-dir", default=os.environ.get("TELEGRAM_BRIDGE_DIR", DEFAULT_BASE))
    args = ap.parse_args()
    batches = json.loads(sys.stdin.buffer.read().decode("utf-8") or "[]")
    sys.stdout.buffer.write((json.dumps(attach(batches, args.base_dir), ensure_ascii=False) + "\n").encode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
