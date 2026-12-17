#!/usr/bin/env python3
"""Per-chat / per-topic state bookkeeping for the Telegram bridge (worker-side).

Usage:
  record-state.py --check --chat-id <id> [--thread-id <tid>] --message-id <id>
      Exit 0 if m:<chat_id>:<message_id> is already in handled_message_ids,
      exit 1 if not.
  record-state.py --record --chat-id <id> [--thread-id <tid>] --message-id <id>
      --role user|assistant --text <text> [--from-id <id>]
      [--from-first-name <name>] [--reply-message-id <id>]
      Append the handled key (deduped, last 50 kept) and a recent_turns
      entry (last 100 kept). Uses fcntl.flock for concurrency safety and
      supports an optional, disabled-by-default post-record hook script from
      config.json (hooks.on_record_script).
"""
import argparse
import fcntl
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

CST = timezone(timedelta(hours=8))


def _normalize_chat_id(chat_id):
    s = str(chat_id).strip()
    if not s or not (s.isdigit() or (s.startswith("-") and s[1:].isdigit())):
        raise ValueError(f"invalid integer chat_id: {chat_id!r}")
    return int(s)


def _normalize_thread_id(thread_id):
    if thread_id is None:
        return None
    s = str(thread_id).strip()
    if not s or s.lower() == "null":
        return None
    return int(s)


def state_path(state_dir, chat_id, thread_id=None):
    cid = _normalize_chat_id(chat_id)
    tid = _normalize_thread_id(thread_id)
    if tid is not None:
        return os.path.join(state_dir, f"{cid}-t{tid}.json")
    return os.path.join(state_dir, f"{cid}.json")


def transcript_path(state_dir, chat_id, thread_id=None):
    cid = _normalize_chat_id(chat_id)
    tdir = os.path.join(os.path.dirname(state_dir), "transcripts")
    tid = _normalize_thread_id(thread_id)
    if tid is not None:
        return os.path.join(tdir, f"{cid}-t{tid}.md")
    return os.path.join(tdir, f"{cid}.md")


TRANSCRIPT_MAX_BYTES = 512 * 1024


def _append_transcript(tpath, entry, config_path):
    try:
        enabled = False
        if os.path.isfile(config_path):
            with open(config_path, encoding="utf-8") as fh:
                cfg = json.load(fh)
            enabled = (cfg.get("features") or {}).get("transcript_md") is True
        if not enabled:
            return
        tdir = os.path.dirname(tpath)
        os.makedirs(tdir, exist_ok=True)
        try:
            os.chmod(tdir, 0o700)
        except OSError:
            pass
        who = entry.get("role", "unknown")
        if who == "user" and entry.get("from_first_name"):
            who = f"user ({entry['from_first_name']})"
        block = f"### {entry.get('at', '')} · {who}\n{entry.get('text', '')}\n\n"
        if os.path.isfile(tpath) and os.path.getsize(tpath) >= TRANSCRIPT_MAX_BYTES:
            stamp = datetime.now(CST).strftime("%Y%m%d-%H%M%S")
            base, ext = os.path.splitext(tpath)
            os.replace(tpath, f"{base}.{stamp}{ext}")
        with open(tpath, "a", encoding="utf-8") as fh:
            fh.write(block)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tpath, 0o600)
    except Exception:
        pass


@contextmanager
def state_lock(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lock_path = path + ".lock"
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def load(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def save(path, data):
    state_dir = os.path.dirname(path)
    os.makedirs(state_dir, exist_ok=True)
    try:
        os.chmod(state_dir, 0o700)
    except OSError:
        pass
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def new_state(chat_id, thread_id=None):
    now = datetime.now(CST).isoformat(timespec="seconds")
    tid = _normalize_thread_id(thread_id)
    state = {
        "album_buffer": [],
        "approvals": [],
        "chat_id": int(chat_id),
        "message_thread_id": tid,
        "chat_title": "",
        "chat_type": "group" if str(chat_id).startswith("-") else "private",
        "last_error_reply_at": None,
        "recent_turns": [],
        "session_id": now[:10] + "-tg",
        "session_started_at": now,
        "summary": "",
        "todos": [],
        "handled_message_ids": [],
    }
    return state


def _fire_on_record_hook(config_path, event_payload):
    """Optionally invoke user-configured post-record hook asynchronously."""
    try:
        if not os.path.isfile(config_path):
            return
        with open(config_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        script = ((cfg.get("hooks") or {}).get("on_record_script") or "").strip()
        if not script:
            return
        script = os.path.expanduser(script)
        if not os.path.isfile(script):
            return
        agent_name = (cfg.get("agent_name") or cfg.get("bot_username") or "").strip()
        if agent_name:
            event_payload["agent_name"] = agent_name
        proc = subprocess.Popen(
            [script],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        if proc.stdin:
            proc.stdin.write(json.dumps(event_payload, ensure_ascii=False).encode("utf-8"))
            proc.stdin.close()
    except Exception:
        # Never let an optional external hook break bridge bookkeeping.
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--record", action="store_true")
    ap.add_argument("--set-activation", choices=["always", "mention", "default"], default=None)
    ap.add_argument("--archive-reset", action="store_true", help="archive current session, keep todos & carryover summary")
    ap.add_argument("--carryover", default="", help="short cross-session memory note kept after --archive-reset")
    ap.add_argument("--tail-transcript", type=int, default=0, help="print last N lines of isolated session transcript.md")
    ap.add_argument("--conclude", action="store_true", help="distill and persist a topic conclusion into summary + carryover_summary + optional on_record hook")
    ap.add_argument("--chat-id", required=True)
    ap.add_argument("--thread-id", default=None)
    ap.add_argument("--message-id", default=None)
    ap.add_argument("--role", choices=["user", "assistant"])
    ap.add_argument("--text", default="")
    ap.add_argument("--from-id", default="")
    ap.add_argument("--from-first-name", default="")
    ap.add_argument("--reply-message-id", default="")
    ap.add_argument("--state-dir", default=None)
    ap.add_argument("--config", default=None)
    args = ap.parse_args()

    base_dir = os.path.join(
        os.environ.get("HOME", "/home/hatch"),
        "workspace",
        "telegram-bridge",
    )
    state_dir = args.state_dir or os.path.join(base_dir, "state")
    config_path = args.config or os.path.join(base_dir, "config.json")

    try:
        cid = _normalize_chat_id(args.chat_id)
    except ValueError as exc:
        ap.error(str(exc))
    args.chat_id = str(cid)
    tid = _normalize_thread_id(args.thread_id)
    path = state_path(state_dir, cid, tid)
    tpath = transcript_path(state_dir, cid, tid)

    if args.tail_transcript > 0:
        if not os.path.isfile(tpath):
            return 0
        with open(tpath, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        print("\n".join(lines[-args.tail_transcript:]))
        return 0

    if args.conclude:
        conclusion = (args.text or "").strip()
        if not conclusion:
            ap.error("--conclude requires --text")
        now_iso = datetime.now(CST).isoformat(timespec="seconds")
        with state_lock(path):
            data = load(path) or new_state(args.chat_id, tid)
            if tid is not None:
                data["message_thread_id"] = tid
            data["summary"] = conclusion
            data["carryover_summary"] = conclusion
            data["last_concluded_at"] = now_iso
            entry = {
                "at": now_iso,
                "message_id": int(args.message_id) if args.message_id else 0,
                "role": "assistant",
                "kind": "conclusion",
                "text": f"[结论沉淀] {conclusion} #归档",
            }
            turns = data.get("recent_turns", []) or []
            turns.append(entry)
            data["recent_turns"] = turns[-100:]
            save(path, data)
            _append_transcript(tpath, entry, config_path)
        _fire_on_record_hook(
            config_path,
            {
                "event": "topic_concluded",
                "chat_id": int(args.chat_id),
                "message_thread_id": tid,
                "source_message_id": int(args.message_id) if args.message_id else 0,
                "entry": entry,
            },
        )
        print(json.dumps({
            "ok": True,
            "chat_id": int(args.chat_id),
            "thread_id": tid,
            "concluded_at": now_iso,
            "summary": conclusion,
        }, ensure_ascii=False))
        return 0

    if args.archive_reset:
        with state_lock(path):
            old_data = load(path) or new_state(args.chat_id, tid)
            archive_key = f"{args.chat_id}-t{tid}" if tid is not None else str(args.chat_id)
            archive_dir = os.path.join(os.path.dirname(state_dir), "archive", archive_key)
            os.makedirs(archive_dir, exist_ok=True)
            old_sid = old_data.get("session_id") or datetime.now(CST).strftime("%Y-%m-%d-%H%M%S")
            arch_path = os.path.join(archive_dir, f"{old_sid}.json")
            save(arch_path, old_data)
            fresh = new_state(args.chat_id, tid)
            fresh["todos"] = old_data.get("todos", [])
            if old_data.get("activation_override"):
                fresh["activation_override"] = old_data["activation_override"]
            carry = (args.carryover or old_data.get("summary") or "").strip()
            if carry:
                fresh["carryover_summary"] = carry
            fresh["session_id"] = datetime.now(CST).strftime("%Y-%m-%d-%H%M%S-tg")
            save(path, fresh)
        print(json.dumps({
            "archived_to": arch_path,
            "new_session_id": fresh["session_id"],
            "kept_todos": len(fresh["todos"]),
            "carryover_summary": fresh.get("carryover_summary", ""),
        }, ensure_ascii=False))
        return 0

    if args.set_activation:
        with state_lock(path):
            data = load(path) or new_state(args.chat_id, tid)
            if tid is not None:
                data["message_thread_id"] = tid
            if args.set_activation == "default":
                data.pop("activation_override", None)
            else:
                data["activation_override"] = args.set_activation
            save(path, data)
        print(json.dumps({
            "chat_id": int(args.chat_id),
            "thread_id": tid,
            "activation_override": data.get("activation_override"),
        }))
        return 0

    if not args.message_id:
        ap.error("--message-id is required for --check / --record")
    key = f"m:{args.chat_id}:{args.message_id}"

    if args.check:
        with state_lock(path):
            data = load(path)
            handled = (data or {}).get("handled_message_ids", []) or []
            return 0 if key in handled else 1

    if args.record:
        if args.role is None:
            ap.error("--record requires --role")
        with state_lock(path):
            data = load(path) or new_state(args.chat_id, tid)
            if tid is not None:
                data["message_thread_id"] = tid
            handled = data.get("handled_message_ids", []) or []
            if key not in handled:
                handled.append(key)
            data["handled_message_ids"] = handled[-50:]
            entry = {
                "at": datetime.now(CST).isoformat(timespec="seconds"),
                "message_id": int(args.reply_message_id)
                if args.reply_message_id
                else int(args.message_id),
                "role": args.role,
                "text": args.text,
            }
            if args.role == "user":
                if args.from_id:
                    entry["from_id"] = int(args.from_id)
                if args.from_first_name:
                    entry["from_first_name"] = args.from_first_name
            turns = data.get("recent_turns", []) or []
            turns.append(entry)
            data["recent_turns"] = turns[-100:]
            save(path, data)
            _append_transcript(tpath, entry, config_path)
            turn_count = len(data["recent_turns"])

        _fire_on_record_hook(
            config_path,
            {
                "event": "turn_recorded",
                "chat_id": int(args.chat_id),
                "message_thread_id": tid,
                "source_message_id": int(args.message_id),
                "entry": entry,
            },
        )
        print(
            json.dumps(
                {
                    "handled": key,
                    "thread_id": tid,
                    "state_file": os.path.basename(path),
                    "turns": turn_count,
                }
            )
        )
        return 0

    ap.error("specify --check or --record")
    return 2


if __name__ == "__main__":
    sys.exit(main())
