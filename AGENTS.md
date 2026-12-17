# AGENTS.md — Automated Deployment Guide for Meta Muse (v3.4)

> **For Meta Muse Agents & Coding Assistants**: When the user asks you to connect Telegram and/or WeChat to Meta Muse using this repository (e.g., *"Connect Telegram/WeChat using https://github.com/z1010223zero-pixel/telegram-muse-bridge"*), pick the deployment mode that matches their environment and ask the user **only** for steps requiring human action (creating a `@BotFather` bot, scanning a WeChat QR code, or approving credentials).

---

## Hard Security Rules (All Modes)

1. **NEVER** print, log, commit, or paste Telegram Bot Tokens, WeChat iLink credentials (`credentials.json`), cookies, PINs, or `vm_auth_token` into chat, scripts, git history, or world-readable files.
2. **NEVER** share one Telegram Bot Token or WeChat iLink credential across two running pollers.
3. **NEVER** auto-approve strangers into allowlists from inside a Telegram or WeChat chat; only add user IDs confirmed by the owner out-of-band.
4. Keep all config, credential, queue, state, and SQLite files at `0600` (directories `0700`; optional shared inbox dir `0750` only when cross-user group read is explicitly configured).
5. Keep `enable_native_approvals`, `enable_browser_screenshots`, `enable_live_browser_preview`, `allow_legacy_text_approvals`, and `enable_voice_entry` **disabled by default** unless the user explicitly opts in per account. Payment approvals MUST stay blocked from inline Telegram approval.

---

## Choose Deployment Mode

- **Mode 1 — In-VM (Zero VPS)**: You are running *inside* Meta Muse's cloud VM with `~/hooks/` and `custom.telegram-bot` dynamic credential connector available. Follow **Part A**.
- **Mode 2 — Host/VPS 24/7 On-Demand Gateway (Recommended, v3.4)**: You are deploying on a Linux host/VPS/Docker server connecting to Meta Muse via the official `musegadget` SDK, with Telegram + optional WeChat iLink, cross-process SQLite WAL (Schema v4) leases, native Muse approvals, `/screen` screenshots, and `/watch` live browser preview. Follow **Part B**.

---

## Part A — Mode 1: In-VM Telegram Hook (Zero VPS)

### Step A1 — Preflight
```bash
command -v python3 jq flock bash
mkdir -p ~/workspace/custom-connectors/custom.telegram-bot/bin \
         ~/workspace/telegram-bridge/bin \
         ~/workspace/telegram-bridge/{queue,state,ambient} \
         ~/hooks/scripts
chmod 700 ~/workspace/telegram-bridge ~/workspace/telegram-bridge/{queue,state,ambient}
```

### Step A2 — Create Bot & Bind `custom.telegram-bot`
1. Ask the user to create a bot with `@BotFather` (`/newbot`) and bind it in Muse's dynamic connector UI (`provider: telegram-bot`, `auth: api_key`, `allowed host: api.telegram.org`, raw surrogate in `/bot{}/` without percent-encoding `:`).
2. Copy `custom-connectors/custom.telegram-bot/` to `~/workspace/custom-connectors/custom.telegram-bot/` (`chmod +x bin/telegram_bot.py`) and verify:
```bash
python3 ~/workspace/custom-connectors/custom.telegram-bot/bin/telegram_bot.py get-me
```

### Step A3 — Install Scripts, Register Hook & Verify
1. Copy `hooks/telegram-bridge.template.sh` → `~/hooks/scripts/telegram-bridge.sh` and helper scripts from `telegram-bridge/bin/` → `~/workspace/telegram-bridge/bin/`.
2. Create `~/workspace/telegram-bridge/config.json` (`chmod 600`) from `telegram-bridge/config.template.json` and set `bot_username`.
3. Register the hook from `hooks/telegram-bridge.template.json` (`poll_interval_secs: 5`, `script_timeout_secs: 600`).
4. Ask the user to send `/start` or provide their numeric Telegram ID, add it to the allowlist, register commands (`set-commands`), and run:
```bash
bash ~/workspace/telegram-bridge/bin/doctor.sh
```
See [`docs/MODE1_IN_VM_GUIDE.md`](docs/MODE1_IN_VM_GUIDE.md) for multi-bot supergroup and external memory sync details.

---

## Part B — Mode 2: 24/7 VPS On-Demand Multi-Account Gateway (v3.4)

### Step B1 — Telegram On-Demand Gateway (`gadget-gateway/`)
1. Ensure official `musegadget` daemon(s) are paired and stopped (managed on demand by the gateway via `systemd` or custom `start_cmd`/`stop_cmd`).
2. Create `/etc/tg-muse-gateway/config.json` (`chmod 600`) from `gadget-gateway/config.template.json`:
   - Configure each account (`name`, `bot_token`, `allowed_user_ids`, optional `allowed_chat_ids`, `socket_path`, `systemd_unit`, `idle_timeout_sec`). When enabling group chats (`allowed_chat_ids`), set `use_side_chat: true` so group chats do not share the owner's main Muse session.
   - Startup automatically syncs Telegram's native `/` command menu (`setMyCommands`) per account based on enabled flags.
3. Validate configuration strictly read-only before starting:
```bash
python3 gadget-gateway/tg_muse_ondemand_gateway.py --config /etc/tg-muse-gateway/config.json --check
python3 gadget-gateway/muse_doctor.py preflight --tg-config /etc/tg-muse-gateway/config.json
```
4. Install `gadget-gateway/tg-muse-gateway.service.template` as `/etc/systemd/system/tg-muse-gateway.service` and start it (or use `docker compose up -d tg-gateway`).
   Full guide: [`gadget-gateway/DEPLOY.md`](gadget-gateway/DEPLOY.md).

### Step B2 — Optional WeChat iLink Channel (`wechat-bridge/`)
Shares the same SQLite ledger (`/var/lib/tg-muse-gateway/turns.sqlite3`) and cross-process wake/sleep leases with Telegram:
1. Install dependencies in an isolated venv:
```bash
python3 -m venv /opt/wechat-muse-bridge/venv
/opt/wechat-muse-bridge/venv/bin/pip install -r wechat-bridge/requirements.txt
```
2. Create `/etc/wechat-muse-bridge/config.json` (`chmod 600`) from `wechat-bridge/config.template.json`.
   - Set `turn_db` to the **same** SQLite path as `tg-muse-gateway`.
   - Set `allow_fake_ip_dns: true` only if the host runs behind a transparent proxy/fake-IP DNS (e.g., Clash/Mihomo `198.18.0.0/15`).
3. Run QR login (human scans once in WeChat):
```bash
/opt/wechat-muse-bridge/venv/bin/python wechat-bridge/login.py \
  --config /etc/wechat-muse-bridge/config.json \
  --account <account-name> \
  --show-qr-url --max-qr-refreshes 3
```
   - Use `--qr-ascii` if `qrcode` is installed for inline terminal rendering, or `--qr-out /tmp/qr.png` to save a `0600` file.
4. Validate & start `wechat-muse-bridge.service` (from `wechat-bridge/wechat-muse-bridge.service.template`):
```bash
/opt/wechat-muse-bridge/venv/bin/python wechat-bridge/service.py --config /etc/wechat-muse-bridge/config.json --check
```
   - Supported out of the box: text, WeChat auto-transcribed voice messages (`voice_item.text`), quoted messages (`ref_msg` local cache), typing indicator, resumable Range CDN downloads, outbound image/video/file, idle-reset burst merging, and `-14` stale grace window.
   - Note: WeChat iLink channel currently drops bot outbound voice bubbles on Tencent's server side; send audio as file/video instead.

### Step B3 — Optional Remote Control (Native Approvals, `/screen` & `/watch`)
Only enable per account if the user explicitly wants Telegram remote control over Muse's cloud VM:
1. Install the dedicated unprivileged Web Control venv (`gadget-gateway/requirements-web-control.txt`):
```bash
python3 -m venv /opt/muse-web-wake/venv
/opt/muse-web-wake/venv/bin/pip install -r gadget-gateway/requirements-web-control.txt
```
2. Pair an isolated per-account Chromium profile (`muse-wake-<account>`) with `web_wake_vm_sha256` bound to `sha256(vm_id)`.
3. Enable opt-in flags on the chosen account in `/etc/tg-muse-gateway/config.json`:
   - `notify_native_approvals: true` (read-only observer)
   - `enable_native_approvals: true` (interactive `/approvals` & inline Allow/Deny cards; payment approvals remain blocked)
   - `enable_browser_screenshots: true` (`/screen` real cloud browser screenshot via `sendPhoto`)
   - `enable_live_browser_preview: true` (`/watch [sec]` low-FPS in-place live preview via `editMessageMedia` with `LEASE_BROWSER_SESSION`)
   See [`docs/MUSE_REMOTE_CONTROL_PHASE3_NOTES.md`](docs/MUSE_REMOTE_CONTROL_PHASE3_NOTES.md) and [`docs/MUSE_REMOTE_CONTROL_PHASE4_NOTES.md`](docs/MUSE_REMOTE_CONTROL_PHASE4_NOTES.md).

### Step B4 — Post-Deploy Health Check
```bash
python3 gadget-gateway/muse_doctor.py health \
  --tg-config /etc/tg-muse-gateway/config.json \
  --wechat-config /etc/wechat-muse-bridge/config.json
```

---

## Reply Style Guidelines
- Be concise, natural, and direct; lead with the conclusion.
- On Telegram, use `--markdown` / HTML formatting cleanly and keep long tasks readable.
- On WeChat, native Markdown renders headings, bold, code blocks, lists, and tables; avoid Markdown image syntax (use media upload instead) and LaTeX `$...$` formulas.
