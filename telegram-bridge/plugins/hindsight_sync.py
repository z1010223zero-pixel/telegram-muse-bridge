#!/usr/bin/env python3
"""Optional post-record plugin for telegram-muse-bridge -> Hindsight memory sync.

Triggered asynchronously by record-state.py via config.json:
  "hooks": {
    "on_record_script": "~/workspace/telegram-bridge/plugins/hindsight_sync.py"
  }

Filters out ordinary chatter and only retains turns containing either:
  1) A GitHub repository URL (https://github.com/<owner>/<repo>), or
  2) One of the configured archive tags (default: #归档, #archive, #项目, #推文, #视频, [归档]).

Configuration (env vars take precedence, fallback to ~/.config/telegram-muse-bridge/hindsight.json):
  HINDSIGHT_API_URL    e.g. https://hindsight.example.com (required)
  HINDSIGHT_BANK_ID    shared Hindsight bank ID used by OpenClaw (required)
  HINDSIGHT_API_KEY    optional Bearer token if your Hindsight API requires auth
  HINDSIGHT_AGENT_NAME optional fallback agent name if config.json omits agent_name
  HINDSIGHT_SYNC_TAGS  optional comma-separated trigger tags
  HINDSIGHT_ASYNC      "true" (default) or "false"
"""
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

DEFAULT_CONFIG_PATH = os.path.expanduser(
    "~/.config/telegram-muse-bridge/hindsight.json"
)
LOG_PATH = os.path.expanduser("~/.cache/telegram-muse-bridge-hindsight.log")
DEFAULT_TAGS = ["#归档", "#archive", "#项目", "#推文", "#视频", "[归档]"]

GITHUB_REPO_RE = re.compile(
    r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?(?:/[^\s)\]>]*)?(?=[\s)\]>]|$)",
    re.IGNORECASE,
)


def _log(msg):
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {msg}\n")
    except OSError:
        pass


def _load_config():
    cfg = {}
    cfg_path = os.environ.get("HINDSIGHT_PLUGIN_CONFIG", DEFAULT_CONFIG_PATH)
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except (OSError, ValueError) as exc:
            _log(f"warn: failed reading {cfg_path}: {exc}")

    api_url = (os.environ.get("HINDSIGHT_API_URL") or cfg.get("api_url") or "").strip().rstrip("/")
    bank_id = (os.environ.get("HINDSIGHT_BANK_ID") or cfg.get("bank_id") or "").strip()
    api_key = (os.environ.get("HINDSIGHT_API_KEY") or cfg.get("api_key") or "").strip()
    fallback_agent = (
        os.environ.get("HINDSIGHT_AGENT_NAME") or cfg.get("agent_name") or "muse"
    ).strip()

    raw_tags = os.environ.get("HINDSIGHT_SYNC_TAGS")
    if raw_tags:
        trigger_tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
    elif isinstance(cfg.get("sync_tags"), list) and cfg["sync_tags"]:
        trigger_tags = [str(t).strip() for t in cfg["sync_tags"] if str(t).strip()]
    else:
        trigger_tags = list(DEFAULT_TAGS)

    async_raw = os.environ.get("HINDSIGHT_ASYNC")
    if async_raw is not None:
        use_async = async_raw.strip().lower() not in ("0", "false", "no")
    else:
        use_async = bool(cfg.get("async", True))

    return {
        "api_url": api_url,
        "bank_id": bank_id,
        "api_key": api_key,
        "fallback_agent": fallback_agent,
        "trigger_tags": trigger_tags,
        "async": use_async,
    }


def _extract_matches(text, trigger_tags):
    repos = []
    seen = set()
    for m in GITHUB_REPO_RE.finditer(text):
        repo = m.group(1).rstrip(".,;:!?")
        key = repo.lower()
        if key not in seen:
            seen.add(key)
            repos.append(repo)

    lower_text = text.lower()
    matched_tags = [t for t in trigger_tags if t.lower() in lower_text]
    return repos, matched_tags


def _post_retain(cfg, item):
    bank_quoted = urllib.parse.quote(cfg["bank_id"], safe="")
    url = f"{cfg['api_url']}/v1/default/banks/{bank_quoted}/memories"
    payload = {"items": [item], "async": cfg["async"]}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if cfg["api_key"]:
        headers["Authorization"] = f"Bearer {cfg['api_key']}"

    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.status, resp.read().decode("utf-8", errors="replace")[:300]


def main():
    raw = sys.stdin.read()
    if not raw.strip():
        return 0
    try:
        event = json.loads(raw)
    except ValueError as exc:
        _log(f"error: invalid stdin JSON: {exc}")
        return 0

    entry = event.get("entry") or {}
    text = (entry.get("text") or "").strip()
    if not text:
        return 0

    cfg = _load_config()
    if not cfg["api_url"] or not cfg["bank_id"]:
        _log("skip: HINDSIGHT_API_URL or HINDSIGHT_BANK_ID not configured")
        return 0

    repos, matched_tags = _extract_matches(text, cfg["trigger_tags"])
    if not repos and not matched_tags:
        return 0

    agent_name = (event.get("agent_name") or cfg["fallback_agent"]).strip()
    chat_id = event.get("chat_id")
    thread_id = event.get("message_thread_id")
    role = entry.get("role") or "unknown"
    when = entry.get("at") or datetime.now(timezone.utc).isoformat(timespec="seconds")
    src_msg_id = event.get("source_message_id") or entry.get("message_id") or "0"
    topic_label = f"topic {thread_id}" if thread_id is not None else "main"

    lines = [
        f"[Telegram Muse 记录] 执行 Agent: {agent_name} | 角色: {role} | 会话: chat {chat_id} ({topic_label}) | 时间: {when}"
    ]
    if repos:
        repo_links = ", ".join(f"{r} (https://github.com/{r})" for r in repos)
        lines.append(f"关联 GitHub 仓库: {repo_links}")
    if matched_tags:
        lines.append(f"命中标签: {', '.join(matched_tags)}")
    lines.append(f"消息内容:\n{text[:3000]}")

    tags = [
        "source:telegram-muse-bridge",
        f"agent:{agent_name}",
        f"role:{role}",
    ]
    if thread_id is not None:
        tags.append(f"topic:{thread_id}")
    for r in repos:
        tags.append(f"repo:{r.lower()}")
    for t in matched_tags:
        clean_t = t.lstrip("#[]").rstrip("]").strip()
        if clean_t:
            tags.append(f"tag:{clean_t}")

    doc_id = f"tg-muse:{agent_name}:{chat_id}:{thread_id or 'main'}:{src_msg_id}:{role}"
    item = {
        "content": "\n".join(lines),
        "context": f"Telegram conversation via {agent_name} ({topic_label})",
        "timestamp": when,
        "document_id": doc_id,
        "tags": tags,
    }

    try:
        status, resp_preview = _post_retain(cfg, item)
        _log(f"ok: status={status} agent={agent_name} doc={doc_id} repos={repos} tags={matched_tags} resp={resp_preview}")
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as exc:
        _log(f"error: retain failed for doc={doc_id}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
