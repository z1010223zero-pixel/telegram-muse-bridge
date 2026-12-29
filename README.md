<div align="center">

![Telegram & WeChat Muse Bridge](docs/assets/social-preview.png)

# Telegram & WeChat Muse Bridge

**24/7 Self-Hosted Remote Control for Meta Muse AI Agents — Telegram, WeChat (iLink), On-Demand Wake-Up, Native Approvals, `/screen` & Live `/watch`**

[![CI](https://github.com/z1010223zero-pixel/telegram-muse-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/z1010223zero-pixel/telegram-muse-bridge/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/z1010223zero-pixel/telegram-muse-bridge?color=blueviolet)](https://github.com/z1010223zero-pixel/telegram-muse-bridge/releases)
[![Stars](https://img.shields.io/github/stars/z1010223zero-pixel/telegram-muse-bridge?style=flat&color=gold)](https://github.com/z1010223zero-pixel/telegram-muse-bridge/stargazers)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

**English** · [简体中文](README_ZH.md) · [فارسی](README_FA.md) · [Mode 2 Deploy Guide](gadget-gateway/DEPLOY.md) · [WeChat Setup](docs/wechat-integration/DEPLOYMENT.md) · [Architecture & Ops](docs/ARCHITECTURE_AND_OPS.md)

</div>

---

- **Zero public ports, zero webhooks**: Outbound-only HTTPS/long-polling and Noise XX encrypted transport built on the official [Meta Muse Gadget SDK](https://github.com/facebookincubator/muse-gadget-sdk).
- **Dual-channel on one durable ledger**: Always-on **Telegram** (stdlib-only core, multi-account) + optional headless **WeChat (iLink)** sharing one SQLite WAL (Schema v4) turn ledger and cross-process wake/sleep leases.
- **On-demand sleep or passive `daemon` mode**: Stop `musegadget` automatically when idle for zero idle overhead, or use `keep_awake: "daemon"` to reconnect cloud-woken VMs within ≤60s without background Web Wake/Chromium (with an auth-rejection circuit breaker).
- **Full remote control UX**: Real-time streaming replies, `/cancel` interruption, interactive native approval cards (payments fail-closed), `/screen` screenshots, and single-session `/watch` live cloud browser preview.

---

## 3-Minute Quick Start

### Mode 2 — 24/7 VPS Multi-Account Gateway (Recommended)

1. **Clone & pair [muse-gadget-sdk](https://github.com/facebookincubator/muse-gadget-sdk/tree/main/linux)**, then hand wake/sleep control to the gateway:
   ```bash
   sudo systemctl disable --now musegadget@<account>.service
   ```
2. **Run the zero-dependency setup wizard** (Python 3.10+ stdlib only):
   ```bash
   sudo python3 /opt/telegram-muse-bridge/scripts/setup.py
   ```
   Generates `0600` configs with fail-closed defaults, writes `0644` systemd units, never echoes tokens, and runs `muse_doctor.py preflight`. Supports `--non-interactive` with `--bot-token-env` / `--bot-token-stdin`.
3. **Start & upgrade safely**:
   ```bash
   sudo systemctl daemon-reload && sudo systemctl enable --now tg-muse-gateway.service
   # Safe idempotent upgrades (preview first with --dry-run):
   sudo bash /path/to/reviewed-checkout/scripts/deploy.sh --skip-wechat
   ```

### Mode 1 — Zero-Server In-VM Bridge

Send this one line directly to your Meta Muse:

```text
Help me connect Telegram using https://github.com/z1010223zero-pixel/telegram-muse-bridge — follow AGENTS.md.
```

See [`docs/MODE1_IN_VM_GUIDE.md`](docs/MODE1_IN_VM_GUIDE.md) for the complete Mode 1 guide.

<details>
<summary><strong>Add WeChat (iLink) Channel to Mode 2</strong></summary>

Shares the same SQLite ledger (`/var/lib/tg-muse-gateway/turns.sqlite3`) and cross-process wake/sleep leases with Telegram — supporting QR auto-refresh, WeChat voice transcription, `ref_msg` quote restoration, live typing indicators, HTTP Range (206) resumable CDN downloads, outbound image/video/file, idle-reset burst merging, and `-14` stale grace tracking:

```bash
python3 -m venv /opt/wechat-muse-bridge/venv
/opt/wechat-muse-bridge/venv/bin/pip install -r /opt/telegram-muse-bridge/wechat-bridge/requirements.txt
# Configure /etc/wechat-muse-bridge/config.json (see wechat-bridge/config.template.json)
/opt/wechat-muse-bridge/venv/bin/python /opt/telegram-muse-bridge/wechat-bridge/login.py \
  --config /etc/wechat-muse-bridge/config.json --account <name> \
  --show-qr-url --max-qr-refreshes 3
```

Full guide: **[`docs/wechat-integration/DEPLOYMENT.md`](docs/wechat-integration/DEPLOYMENT.md)**.

</details>

<details>
<summary><strong>Docker Compose (Self-Hosted VPS / NAS)</strong></summary>

```bash
mkdir -p config data
cp gadget-gateway/config.template.json config/tg-gateway.json
cp wechat-bridge/config.template.json  config/wechat.json
# Edit configs and mount host musegadget sockets in docker-compose.yml, then:
docker compose up -d tg-gateway
# Optional WeChat channel:
docker compose run --rm wechat-bridge python3 /app/wechat-bridge/login.py \
  --config /config/wechat.json --account <name> --show-qr-url --max-qr-refreshes 3
docker compose --profile wechat up -d wechat-bridge
```

</details>

<details>
<summary><strong>Upgrade Safety & Cross-Channel Approval Details</strong></summary>

- Run `scripts/deploy.sh` from a separate, reviewed checkout. Omit `--skip-wechat` for a dual-channel installation. Run with `--dry-run` first.
- `scripts/deploy.sh` enforces `--chmod=D755,F644`, never uses `--delete`, validates `--check` before syncing, runs `muse_doctor.py preflight`, preserves host-local voice modules, and keeps only the 3 most recent `.rollback.*` snapshots on success.
- After preflight, `VERSION` and `DEPLOYMENT.json` describe the on-disk revision and top-level module hashes; verify service restarts separately. Existing systemd units require a separate update.
- **Cross-channel approvals** use the account's effective Telegram user allowlist. For multiple private users, set `accounts[].cross_channel_admin_id` to one authorized positive integer ID (otherwise falls back to an allowlisted `web_wake_admin_id`). Without an explicit or fallback recipient, only a single eligible user receives cards. Chat-only accounts receive none.
- Full manual deployment guide (Web Wake, native approvals, `/screen`, `/watch`): **[`gadget-gateway/DEPLOY.md`](gadget-gateway/DEPLOY.md)**.

</details>

---

## Feature Showcase & Architecture

<div align="center">

![Telegram & WeChat Muse Bridge Feature Showcase — Dual-channel Telegram & WeChat, Native Approval Cards with Payment Guard, and Single-Session /watch Cloud Browser Preview](docs/assets/feature-showcase.png)

*Sanitized capability overview: synchronized Telegram & WeChat turns on a shared SQLite WAL ledger, atomic native approval cards with fail-closed payment blocking, and single-session `/watch` cloud browser preview.*

</div>

<div align="center">

![Telegram & WeChat Muse Bridge Mode 2 Architecture Overview — Telegram & WeChat Channels, Shared SQLite WAL v4 Ledger with 30-day Retention, On-Demand Gadget SDK, Isolated Worker, and Ops Tooling](docs/assets/architecture-overview.png)

*Mode 2 system and operations topology: zero public listening ports, shared SQLite WAL v4 ledger with 30-day TTL retention + `WAL TRUNCATE`, isolated unprivileged workers, and idempotent ops tooling (`setup.py`, `deploy.sh`, `muse_doctor.py`).*

</div>

<details>
<summary><strong>Mermaid Topology Diagram</strong></summary>

```mermaid
flowchart LR
    TG["Telegram Bot(s)\n(Long-Polling, No Webhook)"] --> GW["tg_muse_ondemand_gateway.py\n(Stdlib-only, Multi-Account)"]
    WX["WeChat (iLink)\n(Headless QR/PIN, AES Media)"] --> WXS["wechat-bridge/service.py\n(Isolated Process)"]

    GW <--> DB[("SQLite WAL Ledger\nturns.sqlite3 + turns.leases.sqlite3")]
    WXS <--> DB

    GW -->|On-Demand Unix Socket| SDK["musegadget@account.service\n(Official Meta Muse Gadget SDK)"]
    WXS -->|On-Demand Unix Socket| SDK

    GW -.->|Isolated OS User\nmuse-wake-account| WEB["muse_web_control.py\n(Zero Cookie Export)"]

    SDK <-->|Noise XX Encrypted| VM["Meta Muse Cloud VM\n(Chat · Side Sessions · File Ops)"]
    WEB <-->|Short-Lived Web Noise| VM
    WEB -->|sentinel /approvals| APPR["Native Approvals\n(Allow Once / Deny)"]
    WEB -->|daemon /computer/context| SCR["Cloud Browser Preview\n(/screen · /watch Live)"]
```

</details>

<details>
<summary><strong>Headline Features Matrix</strong></summary>

| Area | Capabilities |
| :--- | :--- |
| **Multi-Channel (Telegram + WeChat)** | Always-on **Telegram** (multi-bot, supergroups, Forum Topics, Markdown→HTML, code-fence splitter, 0-wake group ambient buffer, optional streaming replies & STT) + headless **WeChat iLink** (QR/PIN login with auto-refresh, owner-only private chats, per-user quote cache, AES-encrypted resumable CDN media, `-14` backoff cooldown & proactive alert relay). |
| **24/7 On-Demand Wake & Auto-Sleep** | Shared SQLite cross-channel activity tracking (`musegadget@<account>` stops after `idle_timeout_sec`). Passive **`keep_awake: "daemon"`** reconnects cloud-woken VMs without background Web Wake/Chromium and trips an auth-rejection circuit breaker. Optional **SDK-first Web Wake** wakes suspended cloud VMs (~25s field-verified) with isolated per-account Chrome profiles and `sha256(vm_id)` identity binding. |
| **Native Muse Approvals (Opt-In)** | Real-time `approvals.snapshot` & `needs_approval` observer with strict PII/JSON/Cookie redaction, sleep-blocking `LEASE_APPROVAL_PENDING`, startup stuck-approval recovery, and interactive Telegram inline cards (`ma:<opaque-token>:a\|d`) backed by atomic SQLite CAS (`allow_once` / `deny_once`, payment Allow blocked on Telegram). |
| **Cloud Browser `/screen` & `/watch`** | Real Muse cloud VM browser screenshots (`1920×959` verified live) via isolated Web Noise worker with **single-session persistent `/watch` streaming**, strict session/task isolation, SHA-256 unchanged-frame skipping, in-place `editMessageMedia` + Stop/Refresh buttons + `LEASE_BROWSER_SESSION`, and `0600` private `ArtifactStore`. Never wakes sleeping VMs; never fakes local Chrome. |
| **Crash-Safe Durable Delivery** | Long-lived `subscribe_chat` streaming with immediate wake reconnect & idle side-session pruning, SQLite WAL (Schema v4) ledger with configurable **30-day TTL retention** & periodic **`PRAGMA wal_checkpoint(TRUNCATE)`**, cross-process SQLite leases, `kill -9` restart recovery, >64 KiB safe truncation, and explicit `UNCERTAIN` guards. |
| **Security & 24/7 Ops Hardening** | Zero public listening ports, no webhooks, strict user-level ACL on privileged commands, HTTPS-only API validation with redirects disabled & handler-level token redaction, `0600` configs/credentials, `O_NOFOLLOW` symlink-safe media handling, pure-stdlib **`scripts/setup.py`**, rollback-safe **`scripts/deploy.sh`**, optional non-root socket isolation, and read-only **`muse_doctor.py`**. |

</details>

<details>
<summary><strong>Deployment Modes Comparison (Mode 1 vs Mode 2)</strong></summary>

| Capability | **Mode 1: In-VM Bridge** | **Mode 2: VPS On-Demand Gateway** |
| :--- | :--- | :--- |
| **Extra VPS / Hardware** | **None** (runs inside Meta Muse VM) | Any Linux VPS / home server + one-time pairing via [muse-gadget-sdk](https://github.com/facebookincubator/muse-gadget-sdk/tree/main/linux) |
| **Channels** | Telegram | **Telegram + WeChat (iLink)** |
| **24/7 Overnight Wake-Up** | Limited by Muse VM scale-to-zero | **Always-on listener** + on-demand SDK, passive `daemon` mode & optional Web Wake |
| **Multi-Account Hosting** | 1 VM per account | **1 gateway manages all local Muse accounts** |
| **Long-Running Tasks (>10 min)** | Hook polling | **Event-driven `subscribe_chat` + SQLite crash recovery** |
| **Native Approvals & Browser Preview** | Legacy approval store | **Native `sentinel` approval cards + `/screen` & live `/watch` VM preview** |

</details>

---

## Bot Commands & Ops Diagnostics

| Command | Wake VM? | Description |
| :--- | :---: | :--- |
| `/status` | No | Show awake/sleeping state, active session, and idle sleep countdown |
| `/sleep` | No | Immediately disconnect `musegadget` (blocked safely if a turn or native approval is pending) |
| `/cancel` (`/stop`) | No | Cancel tracking for an in-flight turn and release the session lock |
| `/ping` | No | Latency check: Telegram API round-trip, Muse socket round-trip (only if already running), mode and gateway uptime |
| `/keepawake [daemon\|on\|off\|default]` | On `on` / keeps unit running on `daemon` | `daemon` (recommended) keeps `musegadget` running passively so cloud-woken VMs auto-connect within ≤60s without background Web Wake/Chromium, with an auth-rejection circuit breaker; `on` proactively prewarms via `ensure_awake()` |
| `/new` | No | Create a fresh isolated Side Chat (`UUIDv5`) |
| `/main` | No | Switch back to Muse main chat |
| `/sessions` | No | List tracked side chats (`/use <n>` to switch, `/rename <n> <name>` to label) |
| `/approvals` | No | Query pending Muse native approvals and issue interactive cards *(opt-in)* |
| `/screen` | No | Capture and send the active Muse cloud browser screenshot via `sendPhoto` *(opt-in)* |
| `/watch [sec]` | No | Bounded low-FPS in-place cloud browser live preview with Stop/Refresh buttons & `LEASE_BROWSER_SESSION` *(opt-in)* |

### Ops Diagnostics CLI (`muse_doctor.py`)

Standard monitoring exit codes (`0=OK`, `1=WARN`, `2=CRIT`), zero secret output:

```bash
python3 gadget-gateway/muse_doctor.py preflight  --tg-config /etc/tg-muse-gateway/config.json --wechat-config /etc/wechat-muse-bridge/config.json
python3 gadget-gateway/muse_doctor.py health     --tg-config /etc/tg-muse-gateway/config.json --wechat-config /etc/wechat-muse-bridge/config.json
python3 gadget-gateway/muse_doctor.py stats      --tg-config /etc/tg-muse-gateway/config.json --wechat-config /etc/wechat-muse-bridge/config.json --prometheus
python3 gadget-gateway/muse_doctor.py smoke-test --tg-config /etc/tg-muse-gateway/config.json --no-send
```

---

## Reference

<details>
<summary><strong>Known Limitations & Protocol Boundaries</strong></summary>

- **WeChat outbound voice bubbles are dropped by Tencent's iLink channel**: Inbound voice messages work via WeChat's server-side transcription (`voice_item.text`), but Tencent's iLink server silently drops outbound bot voice items. Send audio as files/videos instead.
- **WeChat iLink bot scope**: iLink is an official bot identity; it only receives messages sent directly to the bot and cannot read personal chat history, contacts, or Moments.
- **Muse VM Gadget SDK vs. Web User Token**: The Gadget SDK device token (`vm_auth_token`) can chat over `musegadget`, but Muse's VM returns `403` for `sentinel /approvals*` and `daemon /api/computer/context`. Native approvals and `/screen` therefore use an isolated, unprivileged per-account Web Noise worker (`muse_web_control.py`) with zero cookie/token export.
- **Payment approvals fail closed**: Payment-related Muse approvals (including camelCase/compound terms) are never allowed via Telegram inline buttons and must be confirmed directly inside the official Meta Muse Web/App UI.
- **Exclusive browser takeover (`/takeover`) stays gated**: Live probes confirmed Muse's cloud browser runs on X11 `:98` and returns `403` on debug lease endpoints, so `/takeover` intentionally remains fail-closed until an official write-lock input API exists.

</details>

<details>
<summary><strong>Verification & Automated Offline Test Suite</strong></summary>

Every push and PR runs **719+ automated offline tests**, **Ruff**, **`shellcheck`**, **stdlib-only Python 3.11 / 3.13 matrices**, and **CodeQL** on GitHub Actions CI:

```bash
python3 -m pip install -r wechat-bridge/requirements.txt "ruff>=0.8,<1.0"
ruff check .
bash -n hooks/telegram-bridge.template.sh scripts/deploy.sh scripts/deploy_guard.sh telegram-bridge/bin/*.sh
python3 -m compileall -q telegram-bridge gadget-gateway custom-connectors tests wechat-bridge scripts hooks
PYTHONPATH=gadget-gateway python3 -m unittest discover -s gadget-gateway/tests -v   # 447 tests
PYTHONPATH=gadget-gateway python3 -m unittest discover -s wechat-bridge/tests -v    # 159 tests
PYTHONPATH=gadget-gateway python3 -m unittest discover -s tests -v                  # 113 tests
PYTHONPATH=gadget-gateway python3 gadget-gateway/tests/test_turn_driver.py          # lifecycle & recovery
PYTHONPATH=gadget-gateway python3 gadget-gateway/tests/test_socket_io.py            # NDJSON streaming & gaps
```

</details>

<details>
<summary><strong>Repository Layout</strong></summary>

```text
.
├── README.md / README_ZH.md / README_FA.md    # English, Chinese, and Persian docs
├── AGENTS.md                                  # Automated deployment runbook for Meta Muse
├── pyproject.toml                             # Packaging metadata, Ruff & pytest config
├── Dockerfile & docker-compose.yml            # Containerized Telegram + WeChat deployment (UID 10001)
├── CHANGELOG.md / SECURITY.md / CONTRIBUTING.md
├── gadget-gateway/                            # Mode 2: 24/7 VPS Multi-Account Gateway
│   ├── tg_muse_ondemand_gateway.py            # Multi-account Telegram gateway + /approvals + /screen + /watch
│   ├── tg_api.py                              # Telegram Bot API client, keep-alive pool, formatting & redaction
│   ├── muse_delivery.py                       # Long-lived subscribe_chat, TurnView, SQLite WAL (v4) ledger
│   ├── muse_turn_driver.py                    # Turn lifecycle: submit → stream → deliver → tail
│   ├── runtime_lease.py                       # Cross-process SQLite WAL wake/sleep/session/approval/browser leases
│   ├── muse_native_approvals.py               # Strict allowlist sanitizer & native approval state machine
│   ├── muse_artifacts.py                      # Pure-stdlib image verification, private store & TG upload
│   ├── muse_web_control.py / muse_web_bridge.py / profile_transport.py
│   ├── muse_scheduler.py / muse_stt.py / channel_alerts.py / web_control_policy.py
│   ├── muse_doctor.py                         # Unified read-only ops CLI (preflight / health / stats / smoke-test)
│   ├── muse_profile.py / muse_web_wake.py     # Optional SDK-first Web Wake
│   ├── DEPLOY.md / ARCHITECTURE.md
│   └── tests/                                 # 447 gateway, security, lease, approval, preview & doctor tests
├── wechat-bridge/                             # Mode 2: Headless WeChat iLink Channel
│   ├── service.py / login.py / ilink_client.py / media.py / notifier.py / quote_cache.py / security.py
│   └── tests/                                 # 159 WeChat offline tests
├── scripts/                                   # setup.py wizard, deploy.sh & deploy_guard.sh rollback guard
├── custom-connectors/custom.telegram-bot/     # Shared Markdown→HTML renderer & code-fence splitter
├── telegram-bridge/ & hooks/                  # Mode 1: In-VM queue, 3-way router, Hindsight sync plugin
└── docs/                                      # Active guides + docs/archive/ for historical reports & v3.1 logs
```

</details>

<details>
<summary><strong>Roadmap</strong></summary>

- [x] **v3.0 – v3.2**: Multi-account on-demand Gadget SDK gateway, event-driven `subscribe_chat`, SQLite crash recovery, file inbox, SDK-first Web Wake
- [x] **v3.3 – v3.4**: Headless WeChat iLink channel, cross-process SQLite WAL leases, native Muse approvals, `/screen`, Docker Compose, and `muse_doctor.py` ops CLI
- [x] **Phase 4A**: Bounded low-FPS in-place live cloud browser preview (`/watch` via `editMessageMedia`, `sha256` change skip, Stop/Refresh buttons, `LEASE_BROWSER_SESSION`)
- [x] **v3.6.0**: Single-session persistent `/watch` Noise streaming, SQLite 30-day TTL retention + periodic `WAL TRUNCATE`, cross-user `muse_doctor.py preflight` worker probe, pure-stdlib `scripts/setup.py` wizard, and idempotent `scripts/deploy.sh`
- [x] **v3.6.x**: Passive `keep_awake: "daemon"` with auth-rejection circuit breaker, streaming replies (`sendMessageDraft` + throttled edit fallback), `/cancel`, optional STT, Cron scheduler, Prometheus metrics, batched single-session cloud media, rollback-safe `deploy_guard.sh`, optional non-root socket isolation, and Ruff + expanded `shellcheck` CI
- [ ] **Phase 4B (Gated)**: Exclusive human takeover (`browser_task.takeover`) — intentionally fail-closed until Muse exposes a third-party pause-write-lock API (evidence in [`docs/MUSE_REMOTE_CONTROL_PHASE4_NOTES.md`](docs/MUSE_REMOTE_CONTROL_PHASE4_NOTES.md))
- [ ] **v3.7.0 (Planned)**: Incremental modular split of `tg_muse_ondemand_gateway.py` and `muse_delivery.py`

</details>

---

## Contributors & Operations

- [@z1010223zero-pixel](https://github.com/z1010223zero-pixel) — creator and maintainer
- [@sinamp00](https://github.com/sinamp00) — always-on mode, keep-alive Telegram connections, `/ping`, `on_record` hook fixes, Mode 1 fast replies, Persian documentation

Operations & historical docs: [non-root service staging, gap review and deployment rollback](docs/isolated-operations.md) · [documentation archive](docs/archive/README.md).

If **Telegram & WeChat Muse Bridge** helps you run your Meta Muse 24/7 from your phone, consider giving this repo a **Star ⭐**! Questions or ideas? Open an [Issue](https://github.com/z1010223zero-pixel/telegram-muse-bridge/issues) or submit a [Pull Request](CONTRIBUTING.md).

**License**: MIT — see [LICENSE](LICENSE).
