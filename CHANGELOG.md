# Telegram Muse Bridge Plus

## v3.3.0-unreleased · 2026-12-16

### English

- Adds a headless WeChat iLink channel sharing the existing Muse Gadget SDK, turn driver and SQLite ledger with Telegram.
- Adds QR/PIN/redirect login, owner-only authorization, channel-isolated side sessions, durable inbound journaling, burst coalescing and idempotent session commands.
- Adds durable text/file delivery receipts, context-token refresh replay, and explicit uncertainty handling without blind automatic retries.
- Adds image/video/file transfer with AES encryption, DNS pinning, size limits and private inbox retention; voice remains unsupported.
- Upgrades the ledger additively to schema v3 and fixes Telegram/WeChat recovery and delivery-ID isolation.
- Hardens legacy Telegram approval callbacks so the first verdict for an approval wins across distinct callback IDs and concurrent SQLite connections.
- Adds Muse remote-control research, approval/browser architecture and release gates. Native approval, cloud-browser capture, preview and takeover remain disabled pending authorized real-session verification.
- Adds authorized real-session evidence for Muse approval snapshots and cloud-browser `look`; native approval submission and VPS screenshot transfer remain blocked.
- Offline suites pass: 100 gateway, 96 WeChat and 39 legacy bridge tests, plus Linux A–E fault injection. Real-account and production acceptance remain pending.

### 中文

- 新增无头微信 iLink 渠道，与 Telegram 共用 Muse Gadget SDK、TurnDriver 和 SQLite 账本。
- 支持 QR/PIN/redirect 登录、默认 owner-only、渠道隔离侧会话、入站 journal、连发合并和会话命令幂等。
- 新增持久文本/文件投递回执、context token 失效补发；不确定结果不盲目自动重试。
- 新增图片/视频/文件传输，包含 AES 加密、DNS 连接固定、大小限制和私有 inbox 保留期；语音暂不支持。
- 账本加性升级到 schema v3，修复 Telegram/微信恢复与投递 ID 隔离问题。
- 加固旧 Telegram 审批回调：同一审批在不同 callback ID 和并发 SQLite 连接下只接受第一个决定。
- 新增 Muse 远程控制研究、审批/浏览器架构与发布门禁；原生审批、云端浏览器截图、预览和接管在授权真实会话验证前保持关闭。
- 新增经授权的真实会话证据：可捕获 Muse 审批快照，云端浏览器 `look` 可观察页面；原生审批提交与 VPS 截图回传仍阻塞。
- 离线测试通过：网关 100 项、微信 96 项、旧桥接 39 项，以及 Linux A–E 故障注入。真实账号和生产验收仍待完成。

## v3.2.0 · 2026-12-14

### English

- Mode 2 now supports optional Web Wake after the official SDK fails to connect within the grace period. Existing configurations keep their current behavior. Mode 1 remains available.
- Persistent Chrome profiles run under separate Linux users. Login is verified after a fresh browser start. The gateway checks the paired VM digest before requesting a wake and can notify an allowlisted administrator when sign-in is needed.
- Upgrading from v3.0.5 also brings the v3.1 subscription-based reply path, SQLite turn recovery, inbound deduplication and approval delivery fixes.
- A field test of the wake path on commit `0b9e18f` reached SDK readiness in 25.1 seconds from `SUSPENDED` and received a verified reply in about 30 seconds. Full power-off recovery and long-term session lifetime remain unverified.
- Install all five gateway Python files together. Preserve the configuration, SDK pairing, profiles and turn database. The optional profile worker requires Chrome and Playwright. See [deployment](gadget-gateway/DEPLOY.md) and [offline verification](README.md#verification).

### 中文

- Mode 2 支持按账号启用 Web Wake，SDK 连接超时后才尝试网页唤醒。沿用旧配置时默认关闭，Mode 1 保持可用。
- 每个账号通过独立 Linux 用户管理浏览器会话。登录后重启浏览器复验，唤醒前校验 VM 摘要。可向白名单管理员发送登录失效提醒。
- 从 v3.0.5 升级还会获得 v3.1 系列的订阅式回复、SQLite 任务恢复、入站去重和审批投递修复。
- 在 `0b9e18f` 的实测中，云端从 `SUSPENDED` 到 SDK 就绪耗时 25.1 秒，约 30 秒收到校验回复。完全关机恢复和长期会话寿命尚未验证。
- 升级时请同时安装五个网关 Python 文件，保留原有配置、配对数据、浏览器目录和任务数据库。持久化会话需另装 Chrome 和 Playwright。详见[部署手册](gadget-gateway/DEPLOY.md)。
