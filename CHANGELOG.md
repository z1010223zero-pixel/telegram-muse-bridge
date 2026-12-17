# Telegram Muse Bridge Plus

## v3.4.0 · 2026-12-17

### English

- **Phase 3 Review Hardening (PR #11)**:
  - Strict `/screen` task/session matching (`select_preview_candidates`: returns `task_not_found` / `ambiguous_browser_tasks` instead of falling back to another task's screenshot, and registers artifacts under the authoritative `task_session_id`).
  - Strict native approval confirmation (`classify_decide_response` + pre-submit `GET /approvals/{id}` verification of `pending`, `expected_request_hash`, and payment guardrail).
  - Full shared SQLite WAL lease coverage: `/screen` holds `LEASE_BROWSER_SESSION`; `/approvals` and approval submissions hold `LEASE_APPROVAL_PENDING`.
  - Recoverable approval card delivery (`card_pending` → `card_sent` / `card_failed`, rotating callback tokens safely on retry).
  - Decoupled optional Web Control venv (`gadget-gateway/requirements-web-control.txt`), removing cross-channel venv path coupling.
- **Telegram Native Command Menu & Community Standards (PR #12)**:
  - Automatic startup `setMyCommands` registration per Telegram account (7 base commands + `/approvals` & `/screen` only when enabled).
  - Added `CODE_OF_CONDUCT.md`, `.github/dependabot.yml` (`increase-if-necessary` for pip), and enabled CodeQL, Dependabot alerts, Private Vulnerability Reporting, and Discussions.
- **WeChat iLink Protocol & UX Upgrades (PR #20)**:
  - QR login `--show-qr-url`, private `0600` `--qr-out`, `--qr-ascii` terminal Unicode QR rendering, and `--max-qr-refreshes` auto-refresh within the original deadline.
  - Inbound voice transcription (`voice_item.text`), private `0600` local quote cache (`quote_cache.py`) for `ref_msg` restoration, live typing indicator lifecycle (`start_typing` / 25s refresh / `stop_typing`), HTTP `Range` (`206`) resumable CDN downloads, outbound image (`type=2`) & video (`type=5`) delivery, idle-reset burst merging, and `-14` stale grace window + closed-loop `SessionAlertTracker`.
- **v3.3 `AGENTS.md`, Docker Compose & Repo Hygiene (PR #21)**:
  - Rewrote `AGENTS.md` for v3.3 (Mode 1 + Mode 2/3), added non-root `Dockerfile` & `docker-compose.yml`, archived `README_EN.md` → `docs/MODE1_IN_VM_GUIDE.md`, removed obsolete root artifacts, and documented protocol boundaries transparently.
- **Unified Ops Diagnostics CLI (PR #22)**:
  - Added `gadget-gateway/muse_doctor.py` (`preflight`, `health [--offline]`, `stats`, `smoke-test [--no-send]`) with standard `0/1/2` exit codes, `--json` output, read-only SQLite inspection, and zero secret printing.
- **Live Verification**: 330+ offline automated tests pass on CI + CodeQL clean; live production verified on both Telegram (`@djcoffee_bot`, `@z1010223outlook_bot`) and WeChat (`wechat-muse-bridge.service` QR-logged in & active, `muse_doctor.py preflight` and `health` exit `0`).

### 中文

- **Phase 3 深度审查加固（PR #11）**：
  - `/screen` 严格按任务/会话匹配（不匹配直接报错 `task_not_found` / `ambiguous_browser_tasks`，绝不回退到其他任务截图，按权威 `task_session_id` 登记工件）。
  - 原生审批提交前先重新拉取远端审批核对 `pending`、`request_hash` 与支付阻断，且必须收到明确终态字段才确认 `APPROVAL_CONFIRMED`。
  - `/screen` 纳入 `LEASE_BROWSER_SESSION`、`/approvals` 与审批提交纳入 `LEASE_APPROVAL_PENDING` 跨进程租约，彻底消除与自动休眠竞态。
  - 审批卡片投递失败可恢复（`card_pending` → `card_sent`/`card_failed`）；解耦独立 `requirements-web-control.txt`。
- **Telegram 原生 `/` 命令菜单与社区规范（PR #12）**：启动时按账号权限自动调用 `setMyCommands` 同步命令菜单；补齐 `CODE_OF_CONDUCT.md`、`dependabot.yml` 并开启 CodeQL / Dependabot / 漏洞私密上报 / Discussions。
- **微信 iLink 协议与体验升级（PR #20）**：扫码支持 `--show-qr-url` / `--qr-out`（`0600`）/ `--qr-ascii` 终端二维码与 `--max-qr-refreshes` 自动刷新；新增语音转写接收（`voice_item.text`）、本地 `0600` 引用缓存（`ref_msg`）、“正在输入”状态全生命周期、HTTP `Range` (206) 断点续传、图片/视频出站、空闲窗连发合并与 `-14` 宽限告警闭环。
- **新版 `AGENTS.md`、Docker 一键部署与仓库清理（PR #21）**：重写 `AGENTS.md` 至 v3.3，新增非 root `Dockerfile` / `docker-compose.yml`，清理根目录旧文件并补充已知协议边界透明说明。
- **统一运维诊断 CLI（PR #22）**：新增 `gadget-gateway/muse_doctor.py`（`preflight` / `health` / `stats` / `smoke-test`，标准 `0/1/2` 监控退出码，只读检查 SQLite，绝不泄露密钥）。
- **真机验收**：CI 330+ 项单测与 CodeQL 全绿；生产环境 Telegram + 微信双通道全部上线，`muse_doctor.py preflight` 与 `health` 均返回 `OK (exit=0)`。

## v3.3.0 · 2026-12-17

### English

- **Headless WeChat (iLink) Multi-Channel**: Shares the Muse Gadget SDK, `TurnDriver`, and SQLite WAL ledger with Telegram. Supports QR/PIN/redirect login, owner-only private chats, isolated side sessions, burst coalescing, context-token refresh recovery, AES-encrypted CDN media, and optional POSIX `inbox_group` (`0750`/`0640`) + opt-in RFC 2544 fake-IP DNS (`198.18.0.0/15`) for transparent proxies.
- **Cross-Process SQLite WAL Leases (`runtime_lease.py`)**: Coordinates `wake`, `sleep`, `session`, `turn_submit`, `approval_pending`, and `browser_session` leases across Telegram and WeChat processes with dead-PID/TTL reclamation and atomic sleep gating.
- **Security Hardening**: Per-account Telegram ACLs (`allowed_users`/`allowed_chats`), bound `issued_approvals` with atomic `BEGIN IMMEDIATE` CAS, HTTPS-only Telegram API with disabled redirects & token redaction, `0600` config enforcement, `O_NOFOLLOW` upload root pinning, and per-account/global inbox quotas.
- **Native Muse Approvals (Opt-In, Default Off)**:
  - Read-only `approvals.snapshot` & `needs_approval` observer (`muse_native_approvals.py`) with strict field allowlist, payment/secret redaction, `TurnView` settle gating, and sleep-blocking `LEASE_APPROVAL_PENDING`.
  - Additive `approval_requests` ledger table with opaque Telegram callback tokens (`ma:<token>:a|d`), atomic single-use CAS (`allow_once` / `deny_once`), payment inline-Allow guardrail, and `/approvals` command backed by an unprivileged isolated Web Noise worker (`muse_web_control.py` / `muse_web_bridge.py`).
- **Cloud Browser Screenshots (`/screen`, Opt-In, Default Off)**:
  - Pure-stdlib private artifact pipeline (`muse_artifacts.py`) with PNG/JPEG/WebP magic-byte, dimension, pixel-bomb, and SHA-256 verification + RFC 7578 multipart `sendPhoto`/`sendDocument` on `TelegramClient`.
  - Live-verified end-to-end on real Meta Muse VM (`1920×959` JPEG / `154,927` bytes, exact SHA-256 match, delivered via Telegram `sendPhoto`); sleeping VMs return `vm_sleeping` without waking.
- **Verification**: 312+ offline automated tests pass on CI (163 gateway, 110 WeChat, 39 legacy bridge, turn-driver, socket-IO, and Linux A–E fault injection), plus real-hardware WeChat & Telegram `/screen` acceptance.

### 中文

- **无头微信（iLink）多渠道**：与 Telegram 共享 Muse Gadget SDK、`TurnDriver` 及 SQLite WAL 账本；支持扫码/PIN 登录、owner 私聊、隔离侧会话、连发合并、context token 失效补发、AES 加密 CDN 媒体、可选 POSIX `inbox_group`（`0750`/`0640`）与透明代理 RFC 2544 Fake-IP DNS 开关（`allow_fake_ip_dns`）。
- **跨进程 SQLite WAL 租约（`runtime_lease.py`）**：统一协调 Telegram 与微信的 `wake` / `sleep` / `session` / `turn_submit` / `approval_pending` / `browser_session` 租约，支持死 PID/TTL 回收与原子休眠门禁。
- **全链路安全加固**：Telegram per-account ACL、已签发审批绑定表与 `BEGIN IMMEDIATE` 原子 CAS、强制 HTTPS / 禁重定向 / Token 脱敏 / `0600` 配置校验、`O_NOFOLLOW` 根目录防遍历与磁盘配额。
- **Muse 原生审批（默认关闭，按需开启）**：
  - 只读 `approvals.snapshot` 与 `needs_approval` 观察器（`muse_native_approvals.py`），严格字段白名单脱敏（屏蔽支付/敏感元数据），等待期间自动阻塞 settled 与空闲休眠。
  - 增量兼容 `approval_requests` 账本表、不透明回调令牌（`ma:<token>:a|d`）、单次消费 CAS（支付类禁止 Telegram 一键允许，仅保留拒绝）、`/approvals` 指令及无特权隔离 Web Noise Worker（`muse_web_control.py` / `muse_web_bridge.py`，零 Cookie 外泄）。
- **云端浏览器真实截图（`/screen`，默认关闭，按需开启）**：
  - 纯标准库私有工件安全管线（`muse_artifacts.py`）+ `TelegramClient` RFC 7578 multipart `sendPhoto`/`sendDocument`。
  - 已完成实机端到端验收：休眠 VM 返回 `vm_sleeping` 不误唤醒；活跃浏览器真实抓取 **1920×959 JPEG / 154,927 字节**（SHA-256 逐字节吻合）并经 Telegram `sendPhoto` 成功投递。
- **自动化测试**：CI 全量 312+ 项离线测试全过（网关 163 项、微信 110 项、旧桥接 39 项、TurnDriver、Socket I/O 与 A–E 故障注入），并完成微信与 `/screen` 真机验收。

## v3.2.0 · 2026-12-14

### English

- Mode 2 now supports optional Web Wake after the official SDK fails to connect within the grace period. Existing configurations keep their current behavior. Mode 1 remains available.
- Persistent Chrome profiles run under separate Linux users. Login is verified after a fresh browser start. The gateway checks the paired VM digest before requesting a wake and can notify an allowlisted administrator when sign-in is needed.
- Upgrading from v3.0.5 also brings the v3.1 subscription-based reply path, SQLite turn recovery, inbound deduplication and approval delivery fixes.
- A field test of the wake path on commit `0b9e18f` reached SDK readiness in 25.1 seconds from `SUSPENDED` and received a verified reply in about 30 seconds. Full power-off recovery and long-term session lifetime remain unverified.
- Install all five gateway Python files together. Preserve the configuration, SDK pairing, profiles and turn database. The optional profile worker requires Chrome and Playwright. See [deployment](gadget-gateway/DEPLOY.md) and [offline verification](README.md#verification--quality).

### 中文

- Mode 2 支持按账号启用 Web Wake，SDK 连接超时后才尝试网页唤醒。沿用旧配置时默认关闭，Mode 1 保持可用。
- 每个账号通过独立 Linux 用户管理浏览器会话。登录后重启浏览器复验，唤醒前校验 VM 摘要。可向白名单管理员发送登录失效提醒。
- 从 v3.0.5 升级还会获得 v3.1 系列的订阅式回复、SQLite 任务恢复、入站去重和审批投递修复。
- 在 `0b9e18f` 的实测中，云端从 `SUSPENDED` 到 SDK 就绪耗时 25.1 秒，约 30 秒收到校验回复。完全关机恢复和长期会话寿命尚未验证。
- 升级时请同时安装五个网关 Python 文件，保留原有配置、配对数据、浏览器目录和任务数据库。持久化会话需另装 Chrome 和 Playwright。详见[部署手册](gadget-gateway/DEPLOY.md)。
