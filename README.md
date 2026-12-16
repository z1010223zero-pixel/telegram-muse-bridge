# Telegram Muse Bridge Plus (v3.3.0-unreleased)

> **English** | [简体中文](README_ZH.md) | [Gadget On-Demand Gateway Deploy](gadget-gateway/DEPLOY.md) | [Architecture & Ops Runbook](docs/ARCHITECTURE_AND_OPS.md)

**Dual-mode Telegram remote control for Meta Muse AI agents — choose either zero-server In-VM polling (Mode 1) or 24/7 VPS On-Demand Wake-Up via the official Meta Muse Gadget SDK (Mode 2), sharing the same Markdown→HTML renderer, code-fence-aware splitter, 0-wake group ambient buffer, and Hindsight memory sync plugin.**

[![CI](https://github.com/z1010223zero-pixel/telegram-muse-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/z1010223zero-pixel/telegram-muse-bridge/actions/workflows/ci.yml)
![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-green.svg)

## WeChat iLink channel (v3.3.0 development)

Mode 2 now has a headless WeChat iLink adapter that shares the Muse Gadget SDK, turn driver and SQLite ledger with Telegram. It supports QR/PIN/redirect login, owner-only private chats, isolated side sessions, durable replies, context-token refresh recovery, and image/video/file transfers with size and retention limits.

Telegram and WeChat run as independent processes. WeChat defaults to its own side sessions, does not read Telegram credentials, and does not support group chats, voice, shared main sessions or cross-process wake aggregation. Real-account and production validation are still pending. See the [deployment guide](docs/wechat-integration/DEPLOYMENT.md), [capability matrix](docs/wechat-integration/CAPABILITY_MATRIX.md) and [test report](docs/wechat-integration/TEST_REPORT.md).

Automatic relay of files generated in the Muse main chat is not implemented: the official SDK currently exposes verified text events but no structured attachment schema. The bridge does not guess file paths or read arbitrary host files.

## [v3.2.0 · SDK-first Web Wake](https://github.com/z1010223zero-pixel/telegram-muse-bridge/releases/tag/v3.2.0)

[Linux tar.gz](https://github.com/z1010223zero-pixel/telegram-muse-bridge/releases/download/v3.2.0/telegram-muse-bridge-v3.2.0-clean.tar.gz) · [ZIP](https://github.com/z1010223zero-pixel/telegram-muse-bridge/releases/download/v3.2.0/telegram-muse-bridge-v3.2.0-clean.zip) · [SHA-256](https://github.com/z1010223zero-pixel/telegram-muse-bridge/releases/download/v3.2.0/SHA256SUMS) · [Release notes](CHANGELOG.md)

Mode 2 tries the official Gadget SDK first. After 15 seconds without a connection, an opted-in account can start Chrome briefly to request a wake. The gateway checks that the Web session matches the paired VM and waits for SDK registration before forwarding messages. Chrome exits after the attempt. There is no periodic keepalive.

Existing configurations keep SDK-only behavior. The persistent profile option requires Google Chrome, an isolated Linux user and Playwright in a separate Python environment. Complete the guided login once and wait for `PERSISTENCE_VERIFIED`. Sign in again if the session expires. See [setup and rollback](gadget-gateway/DEPLOY.md#可选-web-wake).


---

## Two Deployment Modes (Choose What Fits You)

| Capability | **Mode 1: In-VM Bridge (v2.1.0)** | **Mode 2: Gadget On-Demand Gateway (v3.2.0)** |
| :--- | :--- | :--- |
| **Extra hardware / VPS** | **None** (runs inside Meta Muse VM) | Linux VPS (e.g. Oracle A1 / GCP) + one-time BLE pairing via [muse-gadget-sdk](https://github.com/facebookincubator/muse-gadget-sdk/tree/main/linux) |
| **Overnight / idle responsiveness** | Limited by Muse cloud VM scale-to-zero | Always-on Telegram listener with on-demand SDK connection and optional Web Wake |
| **Muse idle resource footprint** | Sleeps when VM idles | **Zero idle Muse connection** (`musegadget@<account>.service` auto-stops after idle timeout) |
| **Multi-account hosting** | 1 VM per Muse account | **1 gateway manages all local bots** (`musegadget@*.service`) on each host |
| **Shared rich features** | Markdown→HTML, code-fence split, 3-way `DROP/AMBIENT/WAKE` router, `hindsight_sync.py`, durable queue & approvals | Reuses `telegram_bot.py` Markdown→HTML & code-fence split, 0-wake group ambient buffer, `/status` `/sleep` `/new` `/main`, and `hooks.on_record_script` |

---

## Quick Start

### Mode 1: One-Sentence Deploy in Meta Muse (Zero VPS)

Send this message directly to your Meta Muse:

```text
Help me connect Telegram using https://github.com/z1010223zero-pixel/telegram-muse-bridge — follow AGENTS.md.
```

### Mode 2: VPS On-Demand Gateway (`gadget-gateway/`, v3.2.0)

1. Extract the release and install the full project under `/opt/telegram-muse-bridge`. Pair your Muse account(s) via [facebookincubator/muse-gadget-sdk](https://github.com/facebookincubator/muse-gadget-sdk/tree/main/linux) and disable 24/7 autostart (`sudo systemctl disable --now musegadget@<account>.service`).
2. Copy `gadget-gateway/config.template.json` to `/etc/tg-muse-gateway/config.json` (`0600`), fill `allowed_user_ids`, each account's `bot_token`, `socket_path` (`/run/musegadget-<account>/musegadget.sock`), and `systemd_unit` (`musegadget@<account>.service`).
3. Install `gadget-gateway/tg-muse-gateway.service.template` as `/etc/systemd/system/tg-muse-gateway.service` and start it. Full Chinese deployment & 4-step verification guide: [`gadget-gateway/DEPLOY.md`](gadget-gateway/DEPLOY.md).

Optional [Web Wake](gadget-gateway/DEPLOY.md#可选-web-wake) runs only when SDK connection stalls. Choose an isolated, on-demand Chrome profile per account or a static cookie file. Disabled by default.

[Field test](gadget-gateway/DEPLOY.md#休眠恢复验收记录2026-12-14) · A suspended VM reconnected in 25.1 seconds and returned a verified SDK reply in about 30 seconds. Full power-off recovery remains unverified.

---

## Earlier changes in v3.1.2

- **Acknowledgement-based reply channel (v3.1.0)**: the gateway no longer blocks on `send_and_wait`. Sending only waits for the Muse ACK, replies arrive over a long-lived `subscribe_chat` stream owned by the gateway, so the SDK's 300/600 second deadline no longer truncates long answers.
- **SQLite turn ledger + restart recovery (v3.1.0+)**: four tables (`turns`, `turn_events`, `delivered_messages`, `subscription_gaps`) record every turn. After a `kill -9`, `submitted` turns are re-attached, undelivered bodies are re-sent, and delivered messages are de-duplicated by Muse message id.
- **At-least-once inbound (v3.1.2)**: the Telegram offset is persisted only after a turn is durably created. A crash mid-handling now causes redelivery, and `turn_by_user_msg()` prevents the same update from being executed twice. A crash between `create_turn()` and the Muse ACK cannot be retried safely (Muse has no idempotency key), so the gateway tells the user to resend instead of silently dropping it.
- **Recovery gate (v3.1.2)**: a turn restored after a restart is not allowed to settle while its subscription is still down (`_resume_pending`), and a live turn gets a 30 s grace on disconnect. Without this, a resumed turn was declared "finished, no text" within seconds.
- **Failure-injection harness (`gadget-gateway/tests/inject_faults.py`)**: runs the real gateway against a fake Bot API and a fake musegadget socket to reproduce the five failure modes (crash before commit, send failure, 60 s subscription outage, ACK-only, terminal-then-late-body).

## Earlier changes in v3.0.5

- **On-Demand Multi-Account Gadget Gateway (`gadget-gateway/tg_muse_ondemand_gateway.py`)**: Zero third-party pip dependencies (Python 3.10+ stdlib only). Polls Telegram 24/7 while keeping every `musegadget@<account>.service` stopped until an authorized message arrives; probes `{"op": "muse_name"}` over `/run/musegadget-<account>/musegadget.sock` (with automatic directory→`musegadget.sock` fallback), supports text & ≤2 MiB images, and auto-stops idle instances after `idle_timeout_sec` (default 600s).
- **Direct Reuse of v2.1.0 Core Modules**: Automatically loads `markdown_to_telegram_html`, code-fence-aware `split_text`, and HTML parse-error fallback from `custom-connectors/custom.telegram-bot/bin/telegram_bot.py`; implements 0-wake group Ambient Buffering (max 30 msgs / 24h) and fires `hooks.on_record_script` (compatible with `telegram-bridge/plugins/hindsight_sync.py`).
- **Zero-Wake Local Commands**: `/status` (awake/sleep state & idle countdown), `/sleep` (immediate disconnect), `/new` (fresh Side Chat `session_id`), `/main` (main Muse chat).
- **File Inbox (v3.0.5)**: Telegram documents, audio, voice, video and animations are downloaded to `<inbox_dir>/<account>/` on the gateway host (20 MiB cap) and handed to Muse as an absolute path, so it can read them with the SDK's own `file.read` (64 KiB chunks) or process them with `system.run`. No public port, no third-party upload service. Files are pruned after `inbox_retention_sec` (24 h by default).
- **Side-Chat Ledger (v3.0.5)**: `/sessions` lists previously created side chats, `/use <n>` switches back to one, `/rename <n> <name>` labels it. State is persisted in `state.json` so restarts keep your place. Note: only sessions created after this gateway took over are tracked — the Muse SDK exposes no API to enumerate older chats.

---

## Repository Layout

```text
.
├── README.md                                  # English overview (this file)
├── README_ZH.md                               # 简体中文完整文档
├── AGENTS.md                                  # One-sentence auto-deploy runbook for Meta Muse (Mode 1)
├── docs/ARCHITECTURE_AND_OPS.md               # Architecture, deployment, recovery & rollback runbook
├── wechat-bridge/                             # v3.3.0: headless WeChat iLink channel, login, media and tests
├── docs/wechat-integration/                   # Research, architecture, security, tests and deployment
├── gadget-gateway/                            # Mode 2 (v3.2.0): VPS On-Demand Gateway for Muse Gadget SDK
│   ├── tg_muse_ondemand_gateway.py            # Multi-account 24/7 Telegram listener + on-demand wake/sleep
│   ├── muse_profile.py                        # Optional isolated Chrome login and VM binding
│   ├── muse_web_wake.py                       # Optional cloud VM wake fallback
│   ├── muse_delivery.py                       # Long-lived chat subscription, TurnView, SQLite turn ledger
│   ├── muse_turn_driver.py                    # Single-turn orchestration: submit → run → deliver → tail
│   ├── tests/                                 # State-machine, socket and fault-injection suites
│   ├── ARCHITECTURE.md                        # v3.1 reply channel, state machine and recovery matrix
│   ├── config.template.json                   # Clean template (musegadget@<account>.service + full .sock path)
│   ├── tg-muse-gateway.service.template       # systemd unit template
│   └── DEPLOY.md                              # Single/multi-host deployment & 4-step verification runbook
├── custom-connectors/custom.telegram-bot/     # Shared Telegram Bot API helper (HTML, code-fence split, ledger)
├── hooks/                                     # Mode 1: In-VM hook poller & history search
├── telegram-bridge/                           # Mode 1: Queue state machine, router, companions & plugins
│   ├── config.template.json
│   ├── plugins/hindsight_sync.py              # Shared post-record Hindsight memory sync plugin
│   └── bin/
└── tests/                                     # 39 legacy bridge tests; gateway and WeChat suites live beside their code
```

---

## Verification

Run the offline suites on Linux with Python 3.11, Bash and `jq`. No live accounts or Chrome installation are needed.

```bash
python3 -m pip install -r wechat-bridge/requirements.txt
python3 -m unittest discover -s gadget-gateway/tests -v
PYTHONPATH=gadget-gateway python3 -m unittest discover -s wechat-bridge/tests -v
PYTHONPATH=gadget-gateway python3 -m unittest discover -s tests -v
```

Current offline results: 97 gateway tests, 96 WeChat tests and 39 legacy bridge tests pass (one platform-dependent symlink test is skipped). Mock success is not real-account acceptance.

## License

MIT — see [LICENSE](LICENSE).
