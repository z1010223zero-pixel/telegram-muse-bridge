# Telegram Muse Bridge Plus

## v3.5.0 · 2026-12-17

### English

- **Cross-Channel Native Approvals & In-Place Card Sync (PR #33, PR #35, PR #36)**:
  - Added WeChat owner commands `/approvals`, `/approve [short_code]`, and `/deny [short_code]` backed by shared SQLite atomic CAS (`claim_native_approval_decision_by_id`), `LEASE_APPROVAL_PENDING`, strict server `remote_status` confirmation, and payment inline-Allow blocking.
  - Added automatic cross-channel Telegram interactive approval cards (`_native_approval_card_loop`): pending approvals originated on WeChat or observed from idle/startup `approvals.snapshot` automatically push inline button cards to the allowlisted Telegram admin DM within 5s, and automatically edit cards in-place (`card_closed`, clearing buttons) once decided on WeChat, Telegram, or Muse App/Web.
  - Aligned `cmd_decide_approval` with live Meta Muse sentinel protocol: skipped empty/zero payment schema placeholders (`payment_revision: 0`), preflighted against `GET /approvals` for exact `request_hash` consistency, and mapped Muse's advertised `"deny"` wire option.
- **WeChat Multimodal Vision, `/screen` & Live UX Polish (PR #32, PR #37, PR #38, PR #39)**:
  - Added WeChat `/screen [task_id]` cloud browser screenshot command (`enable_browser_screenshots`, default `false`) reusing `LEASE_BROWSER_SESSION`, `ArtifactStore`, and encrypted CDN `publish_image`.
  - Enabled owner 1-on-1 DM fallback to Muse's VM-wide `"default"` browser pool across both WeChat `/screen` and Telegram `/screen` / `/watch` (preserving strict group & side-chat isolation) with human-readable domain + status task selection.
  - Passed direct & quoted WeChat images as native multimodal vision inputs to Muse, sniffed real image/PDF file extensions, silenced noisy status bubbles by default (`emit_status_messages=false`), stripped internal `[[hatch_widget:...]]` placeholders, and recognized Tencent iLink proto3 HTTP 200 `{}` delivery confirmations across both text and media sends.
- **Real-World Stream Reliability & Link Presentation Cards (PR #34, PR #36)**:
  - Handled transparent upstream WebSocket reconnect `seq` resets in `ChatSubscription`, guarded `TurnView.complete()` against prematurely settling empty turns before `task_finished`, bypassed `seq_floor` for idempotent `approvals.snapshot` frames, and rendered Muse `delta.presentation` (`external_link`) download cards as clickable links on both WeChat and Telegram.
  - Expanded automated offline test suite to **386 tests** (all green on CI + CodeQL).

### 中文

- **微信 + Telegram 双向原生审批与跨通道卡片自动收口（PR #33、PR #35、PR #36）**：
  - 微信侧新增 `/approvals`、`/approve [短码]`、`/deny [短码]` 命令，复用共享 SQLite 原子 CAS、`LEASE_APPROVAL_PENDING` 租约、服务端 `remote_status` 终态确认与支付护栏。
  - Telegram 网关新增 5 秒跨通道审批同步循环：微信对话或空闲/启动快照中出现的待审批自动向管理员 Telegram 私聊推送交互卡片；无论在微信、Telegram 还是 Muse 官方端处理完毕，Telegram 旧卡片都会自动原地更新为终态并撤掉按钮（`card_closed`），同时清理只读提示矛盾文案。
  - 实机对齐 Meta Muse sentinel 审批协议：跳过 `payment_revision: 0` 等空/零占位字段误报、提交前改查 `GET /approvals` 保证 `request_hash` 完全一致，并自动适配 Muse 下发的 `"deny"` 拒绝动作。
- **微信多模态看图、`/screen` 浏览器截图与真机体验打磨（PR #32、PR #37、PR #38、PR #39）**：
  - 新增微信 `/screen [task_id]` 云端浏览器截图命令（默认关闭 `enable_browser_screenshots=false`），完整复用共享浏览器租约、`ArtifactStore` 与加密图传。
  - 同步优化微信 `/screen` 与 Telegram 私聊侧会话 `/screen` / `/watch`：仅限 1 对 1 主人私聊自动兼容 Muse VM 级 `"default"` 浏览器池（群聊及不同侧会话 UUID 之间继续严格隔离），多任务提示附带域名与状态。
  - 支持将微信直发/引用图片作为原生视觉输入传给 Muse、按文件头识别真实后缀、默认静默进度状态气泡（`emit_status_messages=false`）、清理 `[[hatch_widget:...]]` 内部标签，并修复腾讯 iLink proto3 空 JSON `{}` 返回被误判为 `uncertain` 的问题（覆盖文本与图片/媒体发送）。
- **实时流重连容错与公开链接卡渲染（PR #34、PR #36）**：
  - 修复 `musegadget` 上游重连导致 `seq` 回绕丢回复、修复 `TurnView.complete()` 空回复误判提前结束、`approvals.snapshot` 绕过历史 `seq_floor`，并接入 Muse `delta.presentation`（`external_link`）事件，在微信与 Telegram 自动展示可点击公开文件下载链接。
  - 自动化离线测试扩展至 **386 项**（CI 与 CodeQL 全绿）。

## v3.4.1 · 2026-12-17

### English

- **Phase 4A Live Cloud Browser Preview & Protocol Boundary Evidence (PR #23)**:
  - Added `/watch [seconds] [task_id]` low-FPS in-place live preview (`editMessageMedia`, `if_none_match_sha256` unchanged-frame skip, `control_owner` / `step_count` telemetry, Stop/Refresh inline buttons, and `LEASE_BROWSER_SESSION` lease protection).
  - Documented live VM protocol findings in `docs/MUSE_REMOTE_CONTROL_PHASE4_NOTES.md` and kept `/takeover` fail-closed (`:98` X11 / `403` debug lease endpoints).
- **Full Security, SQLite WAL, Stability & Ops Hardening (PR #24 – PR #29)**:
  - **Security & ACLs**: Enforced user-level ACL on all privileged commands (`/sleep`, `/approvals`, `/screen`, `/watch`, `/main`, `/use`, `/switch`, `/new`, `/rename`), ignored `@other_bot` commands, warned on group `use_side_chat=false`, hardened payment approval detection (raw `kind`, recursive key+value scan, camelCase/compound splitting, JSON/Cookie redaction), synced `_SAFE_ID_RE` + `".."` guard across `muse_web_bridge.py` & `muse_web_control.py`, closed main-chat & explicit `task_id` cross-session preview fallbacks, and fixed Mode 1 empty-group Fail-OPEN, callback allowlist, `from_is_bot` bypass, FD 8 lock leak, and `record-state.py` integer `--chat-id` validation.
  - **Real SQLite WAL (Schema v4) & Cross-Channel Sync**: Enabled real `PRAGMA journal_mode=WAL` + `busy_timeout=15000` with seamless v3→v4 migration, Fail-Closed `count_open_turns()`, cross-channel shared idle activity (`last_turn_activity()`) so Telegram and WeChat watchdogs never sleep each other's active VMs, wake-timeout unit reaping, and operator group-permission preservation + dual-channel `UMask=0007` template guidance.
  - **Stability & Delivery**: Separated `max_epoch` from `epoch` on both channels, moved `TokenRedactingFilter` onto root handlers, switched Web Worker timeouts to `os.killpg`, eliminated `undelivered_replies()` `LIMIT 200` starvation and >64 KiB / >32-message 6-hour turn deadlocks, drained `_tail_task` cleanly on `SubscriptionHub.shutdown()` without resurrecting subscriptions, added `notify_awake()` + `prune_idle()`, fixed `markdown_to_telegram_html()` nested placeholders / sentinel injection / `__init__` dunders and `split_text()` fence budget.
  - **WeChat iLink Resilience**: Preserved `-14` (`SESSION_EXPIRED`) replies as `pending_refresh` with exponential backoff (`10s→300s`) and immediate recovery flush, prevented `getUpdates` read timeouts from clearing alerts, fixed HTTP `408`/`429` classification and strict HTTP `206 Content-Range` validation, added fair per-account outbox sweeps, per-user `QuoteCache` isolation, and WeChat `_idle_watchdog()`.
  - **Strictly Read-Only Ops & Packaging**: Made `muse_doctor.py` and `tg_muse_ondemand_gateway.py --check` strictly read-only (`as_uri()` + `?mode=ro`), fixed `open_turns` SQL and `telegram_api_base` routing, gated host-local `voice_entry` behind opt-in `enable_voice_entry`, aligned systemd venv paths & `DEPLOY.md`, fixed non-root Docker UID/GID (`10001:10001`) + `.gitignore`, and expanded automated offline test coverage to **370 tests** (all green on CI + CodeQL).

### 中文

- **Phase 4A 云端浏览器低帧率实时预览与协议边界实证（PR #23）**：
  - 新增 `/watch [秒] [task_id]` 原地刷新实时预览（`editMessageMedia`、`if_none_match_sha256` 无变化跳过、`control_owner`/`step_count` 遥测、刷新/停止按钮与 `LEASE_BROWSER_SESSION` 全程租约护航）。
  - 在 `docs/MUSE_REMOTE_CONTROL_PHASE4_NOTES.md` 记录真机协议探测结果，`/takeover` 保持 fail-closed 门禁关闭。
- **全仓安全、真 SQLite WAL、稳定性与运维加固（PR #24 – PR #29）**：
  - **安全与权限**：`/sleep`、`/approvals`、`/screen`、`/watch`、`/main`、`/use`、`/switch`、`/new`、`/rename` 全部强制用户级白名单，忽略 `@other_bot` 命令，群白名单配 `use_side_chat=false` 明确告警；支付审批检测改为未归一化 `kind` + 递归键值扫描 + 驼峰拆分 + JSON/Cookie 脱敏；桥接与 Worker 同步收紧 `_SAFE_ID_RE` 与主对话/显式 `task_id` 跨会话截图隔离；修复 Mode 1 空群白名单 Fail-OPEN、回调鉴权、`from_is_bot` 绕过、FD 8 锁泄漏与 `record-state.py` 路径穿越。
  - **真 SQLite WAL（Schema v4）与跨通道协同休眠**：真正开启 `PRAGMA journal_mode=WAL` 并支持 v3→v4 无损升级，`count_open_turns()` 遇锁 Fail-Closed，Telegram 与微信通过共享账本 `last_turn_activity()` 协同判断空闲绝不互相休眠活跃 VM，并补齐首次唤醒超时回收与双渠道共享组 `UMask=0007` 模板指引。
  - **投递与状态机稳定性**：双端拆分 `max_epoch`/`epoch` 防 UUIDv5 碰撞，日志脱敏挂到 root handlers，Worker 超时改用 `os.killpg` 清理进程组；彻底消除 `undelivered_replies()` `LIMIT 200` 饥饿、>64 KiB / >32 条消息 6 小时卡死与 `_tail_task` 关停复活订阅；新增唤醒即刻打断 60s 退避（`notify_awake()`）与空闲侧会话订阅回收（`prune_idle()`）；修复共享 Markdown 渲染器占位符注入、`__init__` 误加粗与代码块分片越界。
  - **微信 iLink 协议韧性**：`-14` 出站保留为 `pending_refresh` 并配 `10s→300s` 指数退避冷却与恢复即刷；`getUpdates` 读超时不再误清告警；修复 HTTP `408`/`429` 分类与严格 206 `Content-Range` 校验；补齐按账号公平扫表、分用户引用缓存隔离与微信侧空闲自动休眠。
  - **只读运维与打包对齐**：`muse_doctor.py` 与 `tg_muse_ondemand_gateway.py --check` 改为严格只读，修复 `open_turns` SQL 与自定义 `telegram_api_base` 路由，`voice_entry` 改为默认关闭的显式开关 `enable_voice_entry`，对齐 systemd 模板/Docker 非 root UID `10001`/`.gitignore`，自动化测试扩展至 **370 项**（CI 与 CodeQL 全绿）。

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
- **Live Verification**: 330+ offline automated tests pass on CI + CodeQL clean; live production verified on both Telegram (multi-account bots) and WeChat (`wechat-muse-bridge.service` QR-logged in & active, `muse_doctor.py preflight` and `health` exit `0`).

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
