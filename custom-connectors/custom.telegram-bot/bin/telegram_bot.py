#!/usr/bin/env python3
"""Telegram Bot API helper for the custom.telegram-bot connector.

The bot token never appears here. It is fetched as an hsurr: surrogate
from dynamic_credentials and placed into the /bot{}/ path segment, and
Muse swaps in the real token only on egress to api.telegram.org.
"""
import argparse
import fcntl
import html
import http.client
import json
import mimetypes
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
from dynamic_credentials import dynamic_credential_entry, read_json_response

CREDENTIAL = "custom.telegram-bot"
ALLOWED_HOSTS = ["api.telegram.org"]
BASE = "https://api.telegram.org/bot{}/"

# Telegram rejects message texts longer than 4096 characters; keep a safety
# margin and split at 4000. Bots may upload files up to 50 MB via sendDocument;
# refuse anything over 45 MB client-side.
TEXT_LIMIT = 4000
MAX_UPLOAD_BYTES = 45 * 1024 * 1024

# Retry policy for transient network errors and HTTP 429 rate limits.
MAX_RETRIES = 3
MAX_RETRY_AFTER_SECS = 30

# Idempotent sends: a local ledger of (chat_id, idempotency_key) -> sent
# message_ids. A repeat send with the same key within 24h returns the stored
# result without calling the API, so a retry after an ambiguous failure never
# double-sends. Ledger lives outside the workspace so a workspace reset cannot
# wipe it; override with TELEGRAM_SEND_LEDGER. File is 0600.
LEDGER_PATH = os.environ.get(
    "TELEGRAM_SEND_LEDGER",
    os.path.expanduser("~/.cache/telegram-send-ledger.json"),
)
LEDGER_TTL_SECS = 24 * 3600
LEDGER_MAX_ENTRIES = 500


@contextmanager
def _file_lock(path):
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    lock_path = path + ".lock"
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _ledger_load_unlocked():
    try:
        with open(LEDGER_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("entries"), list):
            return data["entries"]
    except (OSError, ValueError):
        pass
    return []


def _ledger_save_unlocked(entries):
    directory = os.path.dirname(LEDGER_PATH)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = LEDGER_PATH + ".tmp." + str(os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"entries": entries}, fh, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, LEDGER_PATH)
    try:
        os.chmod(LEDGER_PATH, 0o600)
    except OSError:
        pass


def _ledger_lookup(chat_id, key):
    now = time.time()
    with _file_lock(LEDGER_PATH):
        for entry in _ledger_load_unlocked():
            if entry.get("chat_id") == str(chat_id) and entry.get("key") == key:
                if now - entry.get("ts", 0) <= LEDGER_TTL_SECS:
                    return entry
    return None


def _ledger_record(chat_id, key, message_ids, status="SENT", error=""):
    now = time.time()
    with _file_lock(LEDGER_PATH):
        entries = [
            e
            for e in _ledger_load_unlocked()
            if now - e.get("ts", 0) <= LEDGER_TTL_SECS
            and not (e.get("chat_id") == str(chat_id) and e.get("key") == key)
        ]
        entries.append(
            {
                "chat_id": str(chat_id),
                "key": key,
                "status": status,
                "message_ids": list(message_ids),
                "error": error,
                "ts": now,
            }
        )
        _ledger_save_unlocked(entries[-LEDGER_MAX_ENTRIES:])


def markdown_to_telegram_html(text):
    """Convert common Markdown constructs into Telegram-safe HTML.

    Preserves fenced code blocks, inline code, links, bold, italic,
    strikethrough, and simple headings while escaping all raw HTML characters.
    """
    if not text:
        return ""
    placeholders = {}
    sentinel = f"\x00PH_{secrets.token_hex(4)}_"

    def _stash(rendered):
        token = f"{sentinel}{len(placeholders)}\x00"
        placeholders[token] = rendered
        return token

    # 1. Fenced code blocks ```lang\n...\n```
    def _repl_fenced(m):
        lang = (m.group(1) or "").strip()
        code = html.escape(m.group(2))
        if lang:
            lang_safe = html.escape(lang, quote=True)
            return _stash(f'<pre><code class="language-{lang_safe}">{code}</code></pre>')
        return _stash(f"<pre><code>{code}</code></pre>")

    out = re.sub(r"```([^\n`]*)\n([\s\S]*?)```", _repl_fenced, text)

    # 2. Inline code `...`
    def _repl_inline(m):
        return _stash(f"<code>{html.escape(m.group(1))}</code>")

    out = re.sub(r"`([^`\n]+)`", _repl_inline, out)

    # 3. Escape remaining raw HTML characters
    out = html.escape(out)

    # 4. Links [label](https://...)
    def _repl_link(m):
        label = m.group(1)
        url = m.group(2)
        if not re.match(r"^https?://", url, re.IGNORECASE):
            return m.group(0)
        return _stash(f'<a href="{url}">{label}</a>')

    out = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", _repl_link, out)

    # 5. Headings (# Title -> <b>Title</b>)
    out = re.sub(r"(?m)^#{1,6}\s+(.+)$", r"<b>\1</b>", out)

    # 6. Bold **text** and __text__ (avoid mangling Python dunders like __init__ or intraword a__b__c)
    out = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", out)

    def _repl_dunder_bold(m):
        inner = m.group(1)
        if re.fullmatch(r"[a-z][a-z0-9_]*", inner):
            return m.group(0)
        return f"<b>{inner}</b>"

    out = re.sub(r"(?<!\w)__(?!\s)(.+?)(?<!\s)__(?!\w)", _repl_dunder_bold, out)

    # 7. Strikethrough ~~text~~
    out = re.sub(r"~~(.+?)~~", r"<s>\1</s>", out)

    # 8. Italic *text* (avoid matching list bullets at line start)
    out = re.sub(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)", r"<i>\1</i>", out)

    # Restore placeholders in reverse order so nested placeholders (e.g. [`code`](url)) expand cleanly.
    for token, rendered in reversed(list(placeholders.items())):
        out = out.replace(token, rendered)
    return out


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def build_url(method):
    # Do NOT use url_with_surrogate_path_segment here. It percent-encodes
    # the surrogate colon, and then the egress swap does not match it and
    # Telegram returns 404. The raw surrogate in /bot{}/ swaps correctly.
    entry = dynamic_credential_entry(CREDENTIAL)
    surrogate = str(entry["surrogate"]).strip()
    return (BASE + method).replace("{}", surrogate, 1)


def _is_parse_error(result_or_body):
    if isinstance(result_or_body, dict):
        desc = str(result_or_body.get("description") or "").lower()
        return result_or_body.get("error_code") == 400 and (
            "parse entities" in desc or "can't find end of" in desc
        )
    text = str(result_or_body).lower()
    return "parse entities" in text or "can't find end of" in text


def _read_http_error_text(exc):
    raw = exc.read()
    if raw is None:
        return ""
    if isinstance(raw, (bytes, bytearray)):
        return raw.decode("utf-8", errors="replace")
    if isinstance(raw, str):
        return raw
    return str(raw)


def _parse_http_error_json(exc):
    try:
        return json.loads(_read_http_error_text(exc))
    except (ValueError, TypeError):
        return None


def call(method, payload=None, retries=None, defer_rate_limit=False):
    if retries is None:
        retries = 0 if method == "getUpdates" else MAX_RETRIES
    # sendMessage has no server idempotency key. An uncertain HTTP outcome
    # may already have delivered a message; never retry it inside transport.
    ambiguous_send = method == "sendMessage"
    url = build_url(method)
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    attempt = 0
    while True:
        request = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.build_opener(NoRedirect()).open(
                request, timeout=35
            ) as resp:
                return read_json_response(resp)
        except urllib.error.HTTPError as exc:
            body_json = _parse_http_error_json(exc)
            if exc.code == 429 and ambiguous_send:
                # Validate Telegram's 429 shape first: malformed or mismatched
                # bodies are ambiguous and must be recorded as UNKNOWN.
                valid_429 = (
                    isinstance(body_json, dict) and body_json.get("ok") is False
                    and type(body_json.get("error_code")) is int and body_json["error_code"] == 429
                    and isinstance(body_json.get("parameters", {}), dict)
                )
                if not valid_429:
                    raise
                params = body_json.get("parameters", {})
                delay = params.get("retry_after")
                if "retry_after" in params and (type(delay) is not int or delay <= 0):
                    raise
                if defer_rate_limit:
                    # The reply queue owns backoff and the retry budget.
                    return body_json
                retry_after = delay if type(delay) is int else 1
                if retry_after > MAX_RETRY_AFTER_SECS or attempt >= retries:
                    return body_json
                time.sleep(retry_after)
                attempt += 1
                continue
            if exc.code == 429 and attempt < retries:
                retry_after = 1
                if isinstance(body_json, dict):
                    retry_after = int(
                        (body_json.get("parameters") or {}).get("retry_after") or 1
                    )
                time.sleep(min(max(retry_after, 1), MAX_RETRY_AFTER_SECS))
                attempt += 1
                continue
            if exc.code >= 500 and ambiguous_send:
                raise
            if exc.code >= 500 and attempt < retries:
                time.sleep(2 ** attempt)
                attempt += 1
                continue
            if isinstance(body_json, dict):
                return body_json
            raise
        except (urllib.error.URLError, TimeoutError, OSError):
            if not ambiguous_send and attempt < retries:
                time.sleep(2 ** attempt)
                attempt += 1
                continue
            raise


def _call_with_parse_fallback(method, payload, defer_rate_limit=False):
    wire_payload = {k: v for k, v in payload.items() if not k.startswith("_")}
    call_kw = {"defer_rate_limit": True} if defer_rate_limit else {}
    result = call(method, wire_payload, **call_kw)
    if (
        isinstance(result, dict)
        and not result.get("ok")
        and wire_payload.get("parse_mode")
        and _is_parse_error(result)
    ):
        fallback = dict(wire_payload)
        fallback.pop("parse_mode", None)
        if "_plain_text" in payload:
            fallback["text"] = payload["_plain_text"]
        result = call(method, fallback, **call_kw)
        if isinstance(result, dict):
            result["parse_fallback"] = True
        return result
    return result


def send_message_once(chat_id, payload, idempotency_key=None, force_retry=False, defer_rate_limit=False):
    """One sendMessage call with SENT / FAILED / UNKNOWN ledger state tracking.

    If a previous send with the same key timed out (status == UNKNOWN), we refuse
    to blindly double-send unless force_retry=True. Confirmed FAILED entries may
    be retried safely; SENT entries return duplicate=True without calling the API.
    """
    if idempotency_key:
        hit = _ledger_lookup(chat_id, idempotency_key)
        if hit is not None:
            st = hit.get("status", "SENT")
            if st == "SENT":
                ids = hit.get("message_ids", [])
                return {
                    "ok": True,
                    "duplicate": True,
                    "status": "SENT",
                    "message_id": ids[0] if ids else None,
                    "message_ids": ids,
                }
            if st == "UNKNOWN" and not force_retry:
                return {
                    "ok": False,
                    "ambiguous": True,
                    "status": "UNKNOWN",
                    "error": "previous send timed out with unknown delivery state; inspect before retrying",
                }
    try:
        result = _call_with_parse_fallback("sendMessage", payload, defer_rate_limit=defer_rate_limit)
        if not isinstance(result, dict) or type(result.get("ok")) is not bool:
            raise ValueError("invalid sendMessage response")
        if result.get("ok") and (not isinstance(result.get("result"), dict)
                                 or type(result["result"].get("message_id")) is not int):
            raise ValueError("sendMessage success response missing message_id")
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, ValueError) as exc:
        if idempotency_key:
            _ledger_record(chat_id, idempotency_key, [], status="UNKNOWN", error=str(exc)[:200])
        return {
            "ok": False,
            "ambiguous": True,
            "status": "UNKNOWN",
            "error": str(exc)[:200],
        }
    code = result.get("error_code")
    params = result.get("parameters", {})
    invalid_rate_limit = code == 429 and (
        not isinstance(params, dict) or ("retry_after" in params and
        (type(params["retry_after"]) is not int or params["retry_after"] <= 0)))
    if not result.get("ok") and (result.get("ambiguous") or result.get("status") == "UNKNOWN"
                                 or type(code) is not int or code == 408 or not 400 <= code < 500
                                 or invalid_rate_limit):
        if idempotency_key:
            _ledger_record(chat_id, idempotency_key, [], status="UNKNOWN", error=str(result)[:200])
        return {"ok": False, "status": "UNKNOWN", "ambiguous": True,
                "error": str(result.get("description") or result)[:200]}
    if idempotency_key:
        if result.get("ok"):
            _ledger_record(chat_id, idempotency_key, [result["result"]["message_id"]], status="SENT")
        else:
            _ledger_record(
                chat_id,
                idempotency_key,
                [],
                status="FAILED",
                error=str(result.get("description") or result)[:200],
            )
    return result


def build_file_url(file_path):
    entry = dynamic_credential_entry(CREDENTIAL)
    surrogate = str(entry["surrogate"]).strip()
    return ("https://api.telegram.org/file/bot{}/" + file_path).replace(
        "{}", surrogate, 1
    )


def download_file(file_id, out_path):
    result = call("getFile", {"file_id": file_id})
    if not result.get("ok"):
        raise RuntimeError(f"getFile failed: {result}")
    file_path = result["result"]["file_path"]
    url = build_file_url(file_path)
    request = urllib.request.Request(url)
    try:
        with urllib.request.build_opener(NoRedirect()).open(
            request, timeout=60
        ) as resp:
            data = resp.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"file download failed: HTTP {exc.code} {_read_http_error_text(exc)[:200]!r}"
        )
    with open(out_path, "wb") as fh:
        fh.write(data)
    return {"ok": True, "file_path": file_path, "bytes": len(data), "out": out_path}


def _split_keep(text, sep):
    """Split text on sep, keeping sep attached to the end of each piece."""
    if not text:
        return []
    parts = text.split(sep)
    pieces = [p + sep for p in parts[:-1]]
    if parts[-1]:
        pieces.append(parts[-1])
    return pieces


def _update_fence_state(text, open_fence):
    """Track whether a Markdown fenced code block (```lang) is currently open."""
    fence = open_fence
    for line in text.splitlines():
        m = re.match(r"^\s*```([^`]*)$", line)
        if m:
            if fence is None:
                fence = m.group(1).strip()
            else:
                fence = None
    return fence


def split_text(text, limit=TEXT_LIMIT):
    """Split text into chunks of at most `limit` characters, keeping fenced code blocks balanced.

    If a chunk ends inside an open ```lang block, appends a closing ``` and
    reopens ```lang at the start of the next chunk so Markdown/HTML formatting
    never breaks across chunks.
    """
    if limit <= 0:
        raise ValueError("limit must be positive")
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    # Reserve headroom for closing/reopening code fence markers if needed.
    soft_limit = max(limit - 32, limit // 2)
    units = []
    for para in _split_keep(text, "\n\n"):
        if len(para) <= soft_limit:
            units.append(para)
            continue
        for line in _split_keep(para, "\n"):
            if len(line) <= soft_limit:
                units.append(line)
            else:
                for i in range(0, len(line), soft_limit):
                    units.append(line[i : i + soft_limit])

    chunks = []
    current = ""
    open_fence = None

    for unit in units:
        close_overhead = 5 if open_fence is not None else 0
        if current and len(current) + len(unit) + close_overhead > limit:
            if open_fence is not None:
                suffix = "\n```" if not current.endswith("\n") else "```"
                chunks.append(current + suffix)
                reopen = f"```{open_fence}\n" if open_fence else "```\n"
                if len(reopen) >= limit:
                    reopen = "```\n"
                if len(reopen) + len(unit) + 5 > limit:
                    budget = max(1, limit - len(reopen) - 5)
                    piece, rest = unit[:budget], unit[budget:]
                    current = reopen + piece
                    open_fence = _update_fence_state(piece, open_fence)
                    if rest:
                        # Flush oversized tail cleanly on next iteration via strict cap
                        suffix2 = "\n```" if (open_fence is not None and not current.endswith("\n")) else ("```" if open_fence is not None else "")
                        chunks.append((current + suffix2)[:limit])
                        current = (reopen + rest) if open_fence is not None else rest
                        open_fence = _update_fence_state(rest, open_fence)
                else:
                    current = reopen + unit
                    open_fence = _update_fence_state(unit, open_fence)
            else:
                chunks.append(current)
                current = unit
                open_fence = _update_fence_state(unit, None)
        else:
            current += unit
            open_fence = _update_fence_state(unit, open_fence)

    if current:
        chunks.append(current)
    # Final hard length guarantee: never emit a chunk > limit.
    bounded = []
    for ch in chunks:
        if len(ch) <= limit:
            bounded.append(ch)
        else:
            for i in range(0, len(ch), limit):
                bounded.append(ch[i : i + limit])
    return bounded


def _prepare_text_payload(
    chat_id,
    plain_text,
    reply_to_message_id=None,
    message_thread_id=None,
    parse_mode=None,
    use_markdown=False,
):
    payload = {"chat_id": chat_id}
    if use_markdown:
        payload["text"] = markdown_to_telegram_html(plain_text)
        payload["parse_mode"] = "HTML"
        payload["_plain_text"] = plain_text
    else:
        payload["text"] = plain_text
        if parse_mode and parse_mode != "plain":
            payload["parse_mode"] = parse_mode
            payload["_plain_text"] = plain_text
    if reply_to_message_id is not None:
        payload["reply_to_message_id"] = reply_to_message_id
    if message_thread_id is not None:
        payload["message_thread_id"] = message_thread_id
    return payload


def send_text(
    chat_id,
    text,
    reply_to_message_id=None,
    idempotency_key=None,
    message_thread_id=None,
    parse_mode=None,
    use_markdown=False,
    prefix="",
    structured_failure=False,
    defer_rate_limit=None,
):
    """Send a text message, auto-splitting overlong texts with full idempotency.

    Checks idempotency BEFORE splitting so retries of completed multi-chunk
    sends never duplicate. Multi-chunk sends also record per-part keys so a
    retry after a mid-split failure skips already-sent chunks.
    """
    if defer_rate_limit is None:
        defer_rate_limit = structured_failure
    if idempotency_key:
        hit = _ledger_lookup(chat_id, idempotency_key)
        if hit is not None:
            st = hit.get("status", "SENT")
            if st == "SENT":
                ids = hit.get("message_ids", [])
                return {
                    "ok": True,
                    "duplicate": True,
                    "status": "SENT",
                    "chunks": len(ids),
                    "message_id": ids[0] if ids else None,
                    "message_ids": ids,
                }
            if st == "UNKNOWN":
                return {
                    "ok": False,
                    "ambiguous": True,
                    "status": "UNKNOWN",
                    "error": "previous multi-chunk send timed out with unknown state",
                }

    if prefix:
        text = f"{prefix}{text}"
    chunks = split_text(text, TEXT_LIMIT)
    if len(chunks) <= 1:
        payload = _prepare_text_payload(
            chat_id,
            text,
            reply_to_message_id=reply_to_message_id,
            message_thread_id=message_thread_id,
            parse_mode=parse_mode,
            use_markdown=use_markdown,
        )
        return send_message_once(chat_id, payload, idempotency_key, defer_rate_limit=defer_rate_limit)

    message_ids = []
    for idx, chunk in enumerate(chunks):
        part_key = f"{idempotency_key}:part:{idx}" if idempotency_key else None
        payload = _prepare_text_payload(
            chat_id,
            chunk,
            reply_to_message_id=reply_to_message_id if idx == 0 else None,
            message_thread_id=message_thread_id,
            parse_mode=parse_mode,
            use_markdown=use_markdown,
        )
        result = send_message_once(chat_id, payload, part_key, defer_rate_limit=defer_rate_limit)
        if not result.get("ok"):
            if structured_failure:
                # A frozen reply operation can safely resume previously sent
                # chunks using their per-part keys only after explicit rejection.
                return dict(result, failed_chunk=idx)
            raise RuntimeError(f"sendMessage chunk {idx} failed: {result}")
        if result.get("duplicate"):
            mid = result.get("message_id")
        else:
            mid = result["result"]["message_id"]
        message_ids.append(mid)

    if idempotency_key:
        _ledger_record(chat_id, idempotency_key, message_ids)
    return {"ok": True, "chunks": len(chunks), "message_ids": message_ids}


def call_multipart(method, fields, file_field, file_path):
    """POST a multipart/form-data request with one file part and retry support."""
    boundary = "----muse-tg-" + uuid.uuid4().hex
    body = bytearray()
    for name, value in fields.items():
        if value is None:
            continue
        body += f"--{boundary}\r\n".encode("utf-8")
        body += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(
            "utf-8"
        )
        body += str(value).encode("utf-8") + b"\r\n"
    filename = os.path.basename(file_path).replace('"', "_")
    content_type = (
        mimetypes.guess_type(filename)[0] or "application/octet-stream"
    )
    body += f"--{boundary}\r\n".encode("utf-8")
    body += (
        f'Content-Disposition: form-data; name="{file_field}"; '
        f'filename="{filename}"\r\n'
    ).encode("utf-8")
    body += f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
    with open(file_path, "rb") as fh:
        body += fh.read()
    body += b"\r\n"
    body += f"--{boundary}--\r\n".encode("utf-8")
    url = build_url(method)
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    raw_body = bytes(body)

    attempt = 0
    while True:
        request = urllib.request.Request(url, data=raw_body, headers=headers)
        try:
            with urllib.request.build_opener(NoRedirect()).open(
                request, timeout=180
            ) as resp:
                return read_json_response(resp)
        except urllib.error.HTTPError as exc:
            body_json = _parse_http_error_json(exc)
            if exc.code == 429 and attempt < MAX_RETRIES:
                retry_after = int(
                    ((body_json or {}).get("parameters") or {}).get("retry_after") or 1
                )
                time.sleep(min(max(retry_after, 1), MAX_RETRY_AFTER_SECS))
                attempt += 1
                continue
            if exc.code >= 500 and attempt < MAX_RETRIES:
                time.sleep(2 ** attempt)
                attempt += 1
                continue
            if isinstance(body_json, dict):
                return body_json
            raise
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt < MAX_RETRIES:
                time.sleep(2 ** attempt)
                attempt += 1
                continue
            raise


def upload_file(
    method,
    file_field,
    chat_id,
    file_path,
    caption,
    reply_to_message_id=None,
    message_thread_id=None,
    extra_fields=None,
):
    if not os.path.isfile(file_path):
        print(f"error: file not found: {file_path}", file=sys.stderr)
        sys.exit(2)
    size = os.path.getsize(file_path)
    if size > MAX_UPLOAD_BYTES:
        print(
            f"error: file too large: {size} bytes > {MAX_UPLOAD_BYTES} bytes limit",
            file=sys.stderr,
        )
        sys.exit(2)
    fields = {"chat_id": chat_id}
    if caption:
        fields["caption"] = caption
    if reply_to_message_id is not None:
        fields["reply_to_message_id"] = reply_to_message_id
    if message_thread_id is not None:
        fields["message_thread_id"] = message_thread_id
    if extra_fields:
        fields.update(extra_fields)
    return call_multipart(method, fields, file_field, file_path)


def main():
    parser = argparse.ArgumentParser(description="Telegram Bot API helper")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("get-me")

    p_updates = sub.add_parser("get-updates")
    p_updates.add_argument("--offset", type=int, default=None)
    p_updates.add_argument("--timeout", type=int, default=0)
    p_updates.add_argument(
        "--allowed-updates",
        default="message,callback_query,edited_message",
        help="comma-separated Telegram update types to poll",
    )

    p_send = sub.add_parser("send-message")
    p_send.add_argument("--chat-id", required=True)
    p_send.add_argument("--text", required=True)
    p_send.add_argument("--reply-to-message-id", type=int, default=None)
    p_send.add_argument("--message-thread-id", type=int, default=None)
    p_send.add_argument(
        "--parse-mode", choices=["plain", "HTML", "MarkdownV2"], default="plain"
    )
    p_send.add_argument(
        "--markdown",
        action="store_true",
        help="convert common Markdown to Telegram HTML with plain-text fallback",
    )
    p_send.add_argument(
        "--prefix",
        default="",
        help="optional response prefix prepended to the message text",
    )
    p_send.add_argument(
        "--idempotency-key",
        default=None,
        help="repeat sends with the same key return the stored result instead of re-sending (24h)",
    )

    p_quote = sub.add_parser("send-quote")
    p_quote.add_argument("--chat-id", required=True)
    p_quote.add_argument("--text", required=True)
    p_quote.add_argument("--header", default="", help="optional bold header above the blockquote")
    p_quote.add_argument("--reply-to-message-id", type=int, default=None)
    p_quote.add_argument("--message-thread-id", type=int, default=None)
    p_quote.add_argument("--idempotency-key", default=None)

    p_action = sub.add_parser("send-chat-action")
    p_action.add_argument("--chat-id", required=True)
    p_action.add_argument("--action", default="typing")
    p_action.add_argument("--message-thread-id", type=int, default=None)

    p_edit = sub.add_parser("edit-message")
    p_edit.add_argument("--chat-id", required=True)
    p_edit.add_argument("--message-id", required=True, type=int)
    p_edit.add_argument("--text", required=True)
    p_edit.add_argument(
        "--parse-mode", choices=["plain", "HTML", "MarkdownV2"], default="plain"
    )
    p_edit.add_argument("--markdown", action="store_true")

    p_sendfile = sub.add_parser("send-file")
    p_sendfile.add_argument("--chat-id", required=True)
    p_sendfile.add_argument("--path", required=True)
    p_sendfile.add_argument("--caption", default=None)
    p_sendfile.add_argument("--reply-to-message-id", type=int, default=None)
    p_sendfile.add_argument("--message-thread-id", type=int, default=None)

    p_sendphoto = sub.add_parser("send-photo-file")
    p_sendphoto.add_argument("--chat-id", required=True)
    p_sendphoto.add_argument("--path", required=True)
    p_sendphoto.add_argument("--caption", default=None)
    p_sendphoto.add_argument("--reply-to-message-id", type=int, default=None)
    p_sendphoto.add_argument("--message-thread-id", type=int, default=None)

    p_sendvideo = sub.add_parser("send-video-file")
    p_sendvideo.add_argument("--chat-id", required=True)
    p_sendvideo.add_argument("--path", required=True)
    p_sendvideo.add_argument("--caption", default=None)
    p_sendvideo.add_argument("--reply-to-message-id", type=int, default=None)
    p_sendvideo.add_argument("--message-thread-id", type=int, default=None)

    p_approval = sub.add_parser("send-approval")
    p_approval.add_argument("--chat-id", required=True)
    p_approval.add_argument("--text", required=True)
    p_approval.add_argument("--approval-id", required=True)
    p_approval.add_argument("--reply-to-message-id", type=int, default=None)
    p_approval.add_argument("--message-thread-id", type=int, default=None)
    p_approval.add_argument("--idempotency-key", default=None)

    p_react = sub.add_parser("react")
    p_react.add_argument("--chat-id", required=True)
    p_react.add_argument("--message-id", required=True, type=int)
    p_react.add_argument("--emoji", default="👍")

    p_answer = sub.add_parser("answer-callback")
    p_answer.add_argument("--callback-query-id", required=True)
    p_answer.add_argument("--text", default=None)

    p_remove = sub.add_parser("remove-keyboard")
    p_remove.add_argument("--chat-id", required=True)
    p_remove.add_argument("--message-id", required=True, type=int)

    p_getfile = sub.add_parser("get-file")
    p_getfile.add_argument("--file-id", required=True)

    p_download = sub.add_parser("download-file")
    p_download.add_argument("--file-id", required=True)
    p_download.add_argument("--out", required=True)

    sub.add_parser("set-commands")
    sub.add_parser("get-commands")

    p_adm = sub.add_parser("is-group-admin")
    p_adm.add_argument("--chat-id", required=True)
    p_adm.add_argument("--user-id", type=int, required=True)

    args = parser.parse_args()

    if args.command == "get-me":
        result = call("getMe")
    elif args.command == "get-updates":
        allowed = [
            u.strip() for u in (args.allowed_updates or "").split(",") if u.strip()
        ] or ["message", "callback_query"]
        payload = {
            "timeout": args.timeout,
            "allowed_updates": allowed,
        }
        if args.offset is not None:
            payload["offset"] = args.offset
        result = call("getUpdates", payload, retries=0)
    elif args.command == "send-message":
        result = send_text(
            args.chat_id,
            args.text,
            reply_to_message_id=args.reply_to_message_id,
            idempotency_key=args.idempotency_key,
            message_thread_id=args.message_thread_id,
            parse_mode=args.parse_mode,
            use_markdown=args.markdown,
            prefix=args.prefix,
        )
    elif args.command == "send-quote":
        quoted = f"<blockquote>{html.escape(args.text)}</blockquote>"
        if args.header:
            quoted = f"<b>{html.escape(args.header)}</b>\n{quoted}"
        q_payload = {
            "chat_id": args.chat_id,
            "text": quoted,
            "parse_mode": "HTML",
            "_plain_text": f"{args.header}\n> {args.text}" if args.header else f"> {args.text}",
        }
        if args.reply_to_message_id is not None:
            q_payload["reply_to_message_id"] = args.reply_to_message_id
        if args.message_thread_id is not None:
            q_payload["message_thread_id"] = args.message_thread_id
        result = send_message_once(args.chat_id, q_payload, args.idempotency_key)
    elif args.command == "send-chat-action":
        action_payload = {"chat_id": args.chat_id, "action": args.action}
        if args.message_thread_id is not None:
            action_payload["message_thread_id"] = args.message_thread_id
        result = call("sendChatAction", action_payload)
    elif args.command == "edit-message":
        if len(args.text) > TEXT_LIMIT:
            print(
                f"error: edit text is {len(args.text)} characters, over the "
                f"{TEXT_LIMIT} limit; send a new message instead",
                file=sys.stderr,
            )
            sys.exit(2)
        edit_payload = _prepare_text_payload(
            args.chat_id,
            args.text,
            parse_mode=args.parse_mode,
            use_markdown=args.markdown,
        )
        edit_payload["message_id"] = args.message_id
        result = _call_with_parse_fallback("editMessageText", edit_payload)
    elif args.command == "send-file":
        result = upload_file(
            "sendDocument",
            "document",
            args.chat_id,
            args.path,
            args.caption,
            args.reply_to_message_id,
            args.message_thread_id,
        )
    elif args.command == "send-photo-file":
        result = upload_file(
            "sendPhoto",
            "photo",
            args.chat_id,
            args.path,
            args.caption,
            args.reply_to_message_id,
            args.message_thread_id,
        )
    elif args.command == "send-video-file":
        result = upload_file(
            "sendVideo",
            "video",
            args.chat_id,
            args.path,
            args.caption,
            args.reply_to_message_id,
            args.message_thread_id,
            extra_fields={"supports_streaming": "true"},
        )
    elif args.command == "send-approval":
        reply_markup = {
            "inline_keyboard": [
                [
                    {
                        "text": "✅ 同意",
                        "callback_data": f"approve:{args.approval_id}",
                    },
                    {
                        "text": "❌ 拒绝",
                        "callback_data": f"deny:{args.approval_id}",
                    },
                ]
            ]
        }
        approval_payload = {
            "chat_id": args.chat_id,
            "text": args.text,
            "reply_markup": reply_markup,
        }
        if args.reply_to_message_id is not None:
            approval_payload["reply_to_message_id"] = args.reply_to_message_id
        if args.message_thread_id is not None:
            approval_payload["message_thread_id"] = args.message_thread_id
        result = send_message_once(
            args.chat_id,
            approval_payload,
            args.idempotency_key or f"approval:{args.approval_id}",
        )
    elif args.command == "react":
        result = call(
            "setMessageReaction",
            {
                "chat_id": args.chat_id,
                "message_id": args.message_id,
                "reaction": [{"type": "emoji", "emoji": args.emoji}],
            },
        )
    elif args.command == "answer-callback":
        payload = {"callback_query_id": args.callback_query_id}
        if args.text:
            payload["text"] = args.text
        result = call("answerCallbackQuery", payload)
    elif args.command == "remove-keyboard":
        result = call(
            "editMessageReplyMarkup",
            {
                "chat_id": args.chat_id,
                "message_id": args.message_id,
                "reply_markup": {"inline_keyboard": []},
            },
        )
    elif args.command == "get-file":
        result = call("getFile", {"file_id": args.file_id})
    elif args.command == "download-file":
        result = download_file(args.file_id, args.out)
    elif args.command == "set-commands":
        result = call(
            "setMyCommands",
            {
                "commands": [
                    {"command": "todos", "description": "查看未完成待办"},
                    {"command": "status", "description": "查看当前会话状态"},
                    {"command": "new", "description": "开启新会话"},
                    {"command": "reset", "description": "重置当前会话"},
                    {"command": "history", "description": "按关键词检索历史对话"},
                    {"command": "conclude", "description": "沉淀本话题讨论结论"},
                ]
            },
        )
    elif args.command == "get-commands":
        result = call("getMyCommands")
    elif args.command == "is-group-admin":
        resp = call("getChatAdministrators", {"chat_id": args.chat_id})
        if resp.get("ok") and isinstance(resp.get("result"), list):
            matched = next((m for m in resp["result"] if (m.get("user") or {}).get("id") == args.user_id and m.get("status") in ("administrator", "creator")), None)
            result = {"ok": True, "is_admin": matched is not None, "status": matched.get("status") if matched else None}
        else:
            result = {"ok": False, "is_admin": False, "error": resp}
    else:
        parser.error("unknown command")

    print(json.dumps(result, ensure_ascii=False))
    if args.command == "get-updates" and not (
        isinstance(result, dict) and result.get("ok") is True
    ):
        sys.exit(1)


if __name__ == "__main__":
    main()
