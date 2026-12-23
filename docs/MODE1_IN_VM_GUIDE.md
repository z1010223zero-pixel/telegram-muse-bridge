# Telegram Muse Bridge Plus (v3.2.0)

## [v3.2.0 · SDK-first Web Wake](https://github.com/z1010223zero-pixel/telegram-muse-bridge/releases/tag/v3.2.0)

[Linux tar.gz](https://github.com/z1010223zero-pixel/telegram-muse-bridge/releases/download/v3.2.0/telegram-muse-bridge-v3.2.0-clean.tar.gz) · [ZIP](https://github.com/z1010223zero-pixel/telegram-muse-bridge/releases/download/v3.2.0/telegram-muse-bridge-v3.2.0-clean.zip) · [SHA-256](https://github.com/z1010223zero-pixel/telegram-muse-bridge/releases/download/v3.2.0/SHA256SUMS) · [Release notes](CHANGELOG.md)

Mode 2 tries the official Gadget SDK first. After 15 seconds without a connection, an opted-in account can start Chrome briefly to request a wake. The gateway checks that the Web session matches the paired VM and waits for SDK registration before forwarding messages. Chrome exits after the attempt. There is no periodic keepalive.

Existing configurations keep SDK-only behavior. The persistent profile option requires Google Chrome, an isolated Linux user and Playwright in a separate Python environment. Complete the guided login once and wait for `PERSISTENCE_VERIFIED`. Sign in again if the session expires. See [setup and rollback](gadget-gateway/DEPLOY.md#可选-web-wake).

[Full English setup and test guide](README.md) · [简体中文](README_ZH.md)

## Mode 1 reference (v2.1.0)

The following reference covers the in-VM bridge only. For the Gadget SDK gateway, use the [Mode 2 guide](gadget-gateway/DEPLOY.md).

## One-Sentence Deploy in Meta Muse

Send this message directly to your Meta Muse:

```text
Help me connect Telegram using https://github.com/z1010223zero-pixel/telegram-muse-bridge — follow AGENTS.md.
```

Muse reads [`AGENTS.md`](AGENTS.md) and sets up the scripts, `0700`/`0600` permissions, hook, and config automatically; you only create your bot in `@BotFather` and paste the token into Muse's secure connector UI.

---

## Why Telegram Muse Bridge Plus vs. MCP / Webhook Approaches?

| Capability | **telegram-muse-bridge v2.1.0 (This Repo)** | Remote MCP Connectors | Traditional Webhook Bots |
| :--- | :--- | :--- | :--- |
| **Public HTTPS server / domain** | **Not required** (long-polling inside Muse) | Required | Required |
| **Proactive instant replies (1–2s)** | **Yes** (`getUpdates --timeout 25` + `warm-wait` 1s pickup) | No (request-response only) | Yes |
| **Idle & irrelevant group token cost** | **Zero** (3-way `DROP/AMBIENT/WAKE` router in Python/Bash) | Zero | Low |
| **Delivery durability** | **Unified state machine** (`PENDING → PROCESSING → DONE / RETRY → DEAD_LETTER`, `flock` + `fsync`, send `UNKNOWN` guard) | Best-effort | Custom |
| **Multi-bot supergroups & Topics** | **Built-in** (`bot_id + chat_id + thread_id` isolation, 30-msg/24h ambient buffer, `reply_to_text` handoff) | Manual | Manual |
| **Platform-approval UX** | **`stuck_watchdog.py`** posts a 0-token hint if Muse pauses on a host-app approval | Silent hang | Silent hang |

---

## What's Inside v2.1.0

- **Unified Durable Queue State Machine (`queue_store.py`)**: `RECEIVED → PENDING → PROCESSING → DONE`, exponential-backoff `RETRY`, automatic `DEAD_LETTER` (`dead_letter.jsonl`), deterministic `event_id`, `flock` + `os.fsync()`, and single-poller `.watch.lock` (eliminating Telegram 409 conflicts).
- **Send Safety (`telegram_bot.py`)**: 24h multi-chunk idempotency ledger with `SENT / FAILED / UNKNOWN` states (timeouts record `UNKNOWN` to prevent blind double-sending), HTTP 429 `retry_after` backoff, Markdown → Telegram HTML with code-fence-aware splitting & plain-text fallback, `send-video-file`, `send-quote` (`<blockquote>`), and `is-group-admin`.
- **Zero-Token 3-Way Router (`router.py`)**: Explicit `DROP / AMBIENT / WAKE` routing with Fail-Closed user & group allowlists, `unknown_senders.json` audit log, and `bot_id + chat_id + thread_id` isolated Ambient Buffer (default 30 messages / 24h window).
- **Zero-Token Companions**: `typing_keeper.py` (4s continuous `typing...` with Forum Topic support), `stuck_watchdog.py` (180s stall / host-app approval reminder), `progress-draft.py` (editable `✓/▸/▢` checklist), and `👀` ack reactions.
- **Hardened Media & Tamper-Proof Approvals**: `media-fetch.py` enforces pre-download `file_size` caps, strict MIME/extension allowlists, and path sanitization; `approval-store.py` enforces 30-minute expiry, strict actor authorization, and SHA-256 `payload_hash` binding with single-use `--consume`.
- **Proactive Push, Latency Metrics & Ops**: `notify.py` (levels, quiet hours, `critical` bypass, media), `metrics.py` (P50/P95 end-to-end latency), `doctor.sh` (exit codes `0/1/2`), `prune-media.sh`, `release-batch.sh`, `HATCH_HOOK_DRY_RUN=1` dry-run mode, `bridge.stop` maintenance switch, per-session `transcript.md`, and optional `hooks.on_record_script` plugin hook.

---

## Repository Layout

```text
.
├── README.md                                  # English overview (this file)
├── README_ZH.md                               # 简体中文完整文档
├── AGENTS.md                                  # One-sentence auto-deploy runbook for Meta Muse
├── docs/ARCHITECTURE_AND_OPS.md               # Architecture, deployment, recovery & rollback runbook
├── .github/workflows/ci.yml                   # Automated CI (95 offline tests)
├── custom-connectors/custom.telegram-bot/
│   ├── CONNECTOR.md                           # Bot API helper docs
│   ├── connector.yaml
│   └── bin/telegram_bot.py                    # Bot API helper (HTML, code-fence split, UNKNOWN ledger, 429 retry, send-quote, is-group-admin)
├── hooks/
│   ├── telegram-bridge.template.sh            # Single-consumer poller (dry-run, bridge.stop, failure throttle, companions)
│   ├── telegram-bridge.template.json          # Hook definition + responder prompt
│   └── search-history.py                      # Keyword search across state & archives
├── telegram-bridge/
│   ├── config.template.json                   # Security, routing, companions, queue, notifications & hook config
│   ├── plugins/hindsight_sync.py              # Optional post-record plugin for Hindsight memory sync
│   └── bin/
│       ├── queue_store.py                     # Unified state machine + flock + fsync + dead_letter.jsonl
│       ├── router.py                          # 3-way DROP/AMBIENT/WAKE router + Fail-Closed allowlists
│       ├── typing_keeper.py                   # Zero-token continuous typing keeper
│       ├── stuck_watchdog.py                  # Zero-token stall / platform-approval hint observer
│       ├── approval-store.py                  # 30m expiry + SHA-256 payload_hash tamper-proof approval store
│       ├── media-fetch.py                     # Hardened inbound media fetcher (size + MIME + path sanitization)
│       ├── record-state.py                    # Per-topic state, transcript.md, /activation & /new archive-reset
│       ├── reply.py                           # One-step reply: dedupe, send, record, metrics, ack, optional warm wait
│       ├── batch_context.py                   # Attaches bounded chat context to wake payloads
│       ├── warm-wait.sh                       # ~0.2s hot follow-up wait loop (warm.json marks the active worker)
│       ├── ack-batch.sh / release-batch.sh    # Queue DONE / instant RETRY helpers
│       ├── notify.py                          # Proactive Telegram push CLI
│       ├── metrics.py                         # End-to-end latency recorder & P50/P95 reporter
│       ├── progress-draft.py                  # Editable progress checklist helper
│       ├── doctor.sh / prune-media.sh / watchdog.sh
└── tests/                                     # 39 bridge tests plus 56 under gadget-gateway/tests
```

---

## v2.1.0 Additions

- **`/conclude` Topic Distillation**: Summarize a multi-bot group topic into `summary` + `carryover_summary` and optionally trigger `hooks.on_record_script` (e.g., sync to Hindsight).
- **Risk-Tiered Approvals (`approval-store.py classify`)**: Returns `low`/`high` risk labels and `require_approval` recommendations with audit logging (never executes actions itself; workflows enforce Telegram inline approval + 30m TTL + SHA-256 `payload_hash` for high-risk actions).
- **Zero-Credential Backup & Migration (`backup-restore.sh`)**: One-command `tar.gz` backup and incremental `--merge` restore for `state/`, `archive/`, `ambient/`, and `config.json` (never exports Vault Bot Tokens).

## Verification & Rollback

Run both offline suites on Linux with Python 3.11 and Bash.

```bash
python3 -m unittest discover -s gadget-gateway/tests -v
PYTHONPATH=gadget-gateway python3 -m unittest discover -s tests -v
```

See [`docs/ARCHITECTURE_AND_OPS.md`](docs/ARCHITECTURE_AND_OPS.md) for safe upgrade backup steps, `HATCH_HOOK_DRY_RUN=1` verification, failure recovery (`dead_letter.jsonl`, `UNKNOWN` send ledger, `bridge.stop`), and the 30-second rollback procedure.

## License

MIT — see [LICENSE](LICENSE).
