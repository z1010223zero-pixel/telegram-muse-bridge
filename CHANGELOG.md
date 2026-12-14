# Telegram Muse Bridge Plus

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
