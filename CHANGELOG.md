# Telegram Muse Bridge Plus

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
