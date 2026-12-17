#!/usr/bin/env python3
"""Three-way zero-token message router & ambient buffer for telegram-muse-bridge (Phase 4).

Routes every inbound Telegram message into one of three explicit outcomes:
  - DROP:    Unauthorized user/group (Fail-Closed by default), self-message, or
             invalid event -> never wakes LLM; unauthorized senders are logged
             to queue/unknown_senders.json for owner review in main Muse chat.
  - AMBIENT: Authorized group message that does not mention/reply to this bot ->
             appended to ambient/<bot_id>/<chat_id>[-t<tid>].jsonl (default max
             30 entries + 24h time window), 0 LLM tokens.
  - WAKE:    Authorized DM, group @mention, reply to bot, valid command, or
             session with activation_override == "always" -> wakes Muse with
             fresh ambient_context from the exact (bot_id, chat_id, thread_id).

Usage:
  router.py --bot-id <bot_username> --base-dir <dir> --allowlist '<json array>'
            [--config <path>] [--now <ts>] [--dry-run]
  Reads JSON array of extracted messages on stdin; outputs JSON:
    {"wake": [...], "ambient_count": N, "drop_count": M, "ambient_by_bucket": {...}}
"""
import argparse
import fcntl
import json
import os
import re
import sys
import time
from contextlib import contextmanager

DEFAULT_BASE = os.path.expanduser("~/workspace/telegram-bridge")
DEFAULT_AMBIENT_MAX = 30
DEFAULT_AMBIENT_WINDOW_SECS = 86400  # 24h
DROPPED_CAP = 200


def _safe_bot_id(raw):
    s = re.sub(r"[^A-Za-z0-9_.-]+", "_", (raw or "default").lstrip("@").strip())
    return s or "default"


def _norm_tid(tid):
    if tid is None:
        return None
    s = str(tid).strip()
    if not s or s.lower() == "null":
        return None
    return int(s)


@contextmanager
def _lock(lock_path):
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _atomic_write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _ambient_path(base_dir, bot_id, chat_id, tid):
    bdir = os.path.join(base_dir, "ambient", bot_id)
    if tid is not None:
        return os.path.join(bdir, f"{chat_id}-t{tid}.jsonl")
    return os.path.join(bdir, f"{chat_id}.jsonl")


def _read_ambient(path, now, max_entries, window_secs):
    if not os.path.isfile(path):
        return []
    cutoff = now - window_secs if window_secs > 0 else 0
    rows = []
    try:
        with open(path, encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    obj = json.loads(ln)
                except ValueError:
                    continue
                if cutoff and int(obj.get("ts") or 0) < cutoff:
                    continue
                rows.append(obj)
    except OSError:
        return []
    return rows[-max_entries:]


def _append_ambient(path, entry, now, max_entries, window_secs, lock_path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        os.chmod(os.path.dirname(path), 0o700)
    except OSError:
        pass
    with _lock(lock_path):
        rows = _read_ambient(path, now, max_entries, window_secs)
        rows.append(entry)
        rows = rows[-max_entries:]
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)


def _record_unknown_sender(base_dir, msg, reason, now, lock_path):
    u_path = os.path.join(base_dir, "queue", "unknown_senders.json")
    with _lock(lock_path):
        data = {}
        if os.path.isfile(u_path):
            try:
                data = json.load(open(u_path, encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
        key = f"{msg.get('chat_id')}:{msg.get('from_id')}"
        rec = data.get(key) or {
            "chat_id": msg.get("chat_id"),
            "from_id": msg.get("from_id"),
            "from_username": msg.get("from_username", ""),
            "from_first_name": msg.get("from_first_name", ""),
            "reason": reason,
            "count": 0,
            "first_seen": now,
        }
        rec["count"] = int(rec.get("count") or 0) + 1
        rec["last_seen"] = now
        rec["reason"] = reason
        data[key] = rec
        _atomic_write_json(u_path, data)


def _load_activation_override(base_dir, chat_id, tid):
    sdir = os.path.join(base_dir, "state")
    spath = os.path.join(sdir, f"{chat_id}-t{tid}.json") if tid is not None else os.path.join(sdir, f"{chat_id}.json")
    if not os.path.isfile(spath):
        return None
    try:
        return json.load(open(spath, encoding="utf-8")).get("activation_override")
    except (OSError, ValueError):
        return None


def main():
    ap = argparse.ArgumentParser(description="3-way message router (DROP/AMBIENT/WAKE)")
    ap.add_argument("--bot-id", required=True)
    ap.add_argument("--base-dir", default=DEFAULT_BASE)
    ap.add_argument("--config", default=None)
    ap.add_argument("--allowlist", default="[]")
    ap.add_argument("--now", type=int, default=None)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    now = args.now if args.now is not None else int(time.time())
    bot_id = _safe_bot_id(args.bot_id)
    cfg_path = args.config or os.path.join(args.base_dir, "config.json")
    cfg = {}
    if os.path.isfile(cfg_path):
        try:
            cfg = json.load(open(cfg_path, encoding="utf-8"))
        except (OSError, ValueError):
            cfg = {}

    raw_in = sys.stdin.read().strip()
    msgs = json.loads(raw_in) if raw_in else []

    try:
        allow_users = {int(x) for x in json.loads(args.allowlist or "[]")}
    except Exception:
        allow_users = set()

    sec = cfg.get("security") or {}
    fail_closed_users = sec.get("fail_closed_allowlist", True) is not False
    fail_closed_groups = sec.get("fail_closed_groups", True) is not False

    # Backward-compatible allowed groups: security.allowed_group_ids UNION configured groups keys
    allowed_groups = set()
    for g in sec.get("allowed_group_ids") or []:
        if str(g).lstrip("-").isdigit():
            allowed_groups.add(str(g))
    groups_map = cfg.get("groups") or {}
    for gk in groups_map.keys():
        if gk != "__MULTI_BOT_GROUP_CHAT_ID__" and str(gk).lstrip("-").isdigit():
            allowed_groups.add(str(gk))

    gp = cfg.get("group_prefilter") or {}
    req_mention_default = gp.get("require_mention_default", True) is not False
    ambient_enabled = gp.get("ambient_buffer_enabled", True) is not False
    ambient_max = int(gp.get("ambient_buffer_max_entries") or DEFAULT_AMBIENT_MAX)
    ambient_window = int(gp.get("ambient_buffer_window_secs") or DEFAULT_AMBIENT_WINDOW_SECS)
    act_toggle = (cfg.get("features") or {}).get("activation_toggle") is True

    lock_path = os.path.join(args.base_dir, "queue", ".queue.lock")

    wake_msgs = []
    ambient_count = 0
    drop_count = 0

    for msg in msgs:
        cid = msg.get("chat_id")
        cid_s = str(cid)
        tid = _norm_tid(msg.get("message_thread_id"))
        fid = msg.get("from_id")
        fname = (msg.get("from_username") or "").lstrip("@").lower()
        is_group = cid_s.startswith("-")
        text = msg.get("text") or ""
        m_kind = msg.get("media_kind") or "text"

        # 1. Always DROP self messages
        if fname and fname == bot_id.lower():
            drop_count += 1
            continue

        # 2. Private DM routing (Fail-Closed user allowlist)
        if not is_group:
            if fail_closed_users and (not allow_users or (fid not in allow_users)):
                drop_count += 1
                if not args.dry_run:
                    _record_unknown_sender(args.base_dir, msg, "unauthorized_dm_user", now, lock_path)
                continue
            msg["route"] = "WAKE"
            wake_msgs.append(msg)
            continue

        # 3. Group routing (Fail-Closed group allowlist when enforced — empty list denies all groups)
        if fail_closed_groups and (not allowed_groups or cid_s not in allowed_groups):
            drop_count += 1
            if not args.dry_run:
                _record_unknown_sender(args.base_dir, msg, "unauthorized_group", now, lock_path)
            continue

        gcfg = groups_map.get(cid_s) or {}
        g_allow_from = {int(x) for x in (gcfg.get("allow_from") or []) if str(x).lstrip("-").isdigit()}
        if g_allow_from and fid not in g_allow_from and not msg.get("from_is_bot"):
            drop_count += 1
            if not args.dry_run:
                _record_unknown_sender(args.base_dir, msg, "unauthorized_group_user", now, lock_path)
            continue

        # Determine whether mention is required for this (chat_id, thread_id)
        req_mention = gcfg["require_mention"] if "require_mention" in gcfg else req_mention_default
        if act_toggle:
            ov = _load_activation_override(args.base_dir, cid_s, tid)
            if ov == "always":
                req_mention = False
            elif ov == "mention":
                req_mention = True

        mentions_bot = bool(msg.get("mentions_bot"))
        reply_to_bot = bool(msg.get("reply_to_bot"))
        is_cmd_for_me = text.startswith("/") and (
            f"@{bot_id}".lower() in text.lower() or "@" not in text.split()[0]
        )

        if req_mention and not (mentions_bot or reply_to_bot or is_cmd_for_me or m_kind == "service"):
            # Route -> AMBIENT (0 LLM tokens!)
            ambient_count += 1
            if ambient_enabled and not args.dry_run:
                apath = _ambient_path(args.base_dir, bot_id, cid_s, tid)
                amb_entry = {
                    "ts": now,
                    "message_id": msg.get("message_id"),
                    "from_id": fid,
                    "from_username": msg.get("from_username", ""),
                    "from_first_name": msg.get("from_first_name", ""),
                    "text": text,
                    "reply_to_from_username": msg.get("reply_to_from_username", ""),
                    "reply_to_text": (msg.get("reply_to_text") or "")[:300],
                }
                _append_ambient(apath, amb_entry, now, ambient_max, ambient_window, lock_path)
            continue

        msg["route"] = "WAKE"
        wake_msgs.append(msg)

    # Collect fresh ambient_context ONLY for group buckets that actually triggered WAKE
    ambient_by_bucket = {}
    if ambient_enabled:
        seen_buckets = set()
        for m in wake_msgs:
            cid_s = str(m.get("chat_id"))
            if not cid_s.startswith("-"):
                continue
            tid = _norm_tid(m.get("message_thread_id"))
            bkey = f"{cid_s}:{tid if tid is not None else 'main'}"
            if bkey in seen_buckets:
                continue
            seen_buckets.add(bkey)
            apath = _ambient_path(args.base_dir, bot_id, cid_s, tid)
            ambient_by_bucket[bkey] = _read_ambient(apath, now, ambient_max, ambient_window)

    print(json.dumps({
        "wake": wake_msgs,
        "ambient_count": ambient_count,
        "drop_count": drop_count,
        "ambient_by_bucket": ambient_by_bucket,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
