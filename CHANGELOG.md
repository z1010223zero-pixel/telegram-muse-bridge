# Telegram Muse Bridge Plus

## v3.7.0 · 2026-12-31

### English

- **Mode 1 Fast Replies, Active-Worker Ownership & Durable Reconciliation (#70, #71, #72)** — with contributions from `@sinamp00`:
  - Added `telegram-bridge/bin/reply.py` for one-step replies (duplicate check, send, state recording, latency metrics, ack, and optional warm wait) and `telegram-bridge/bin/batch_context.py` to attach bounded chat context to wake payloads.
  - Made typing/👀 reactions non-blocking, skipped the 25 s long poll when work is already queued, kept `warm.json` active so follow-up messages stay with the running worker (with per-chat locking in `reply.py`), removed continuous polling, and updated `warm-wait.sh` to detect new batches in ~0.2 s without rewriting/fsyncing `pending.json` every second while idle.
  - Unified queue requeue timeout to `600s` (was `120s` in warm worker vs `600s` in poller), followed the user's reply language, added `companions.stuck_hint`, and actually persisted latency metrics.
  - Added durable reply progress with fenced ownership: direct CLI `sendMessage` callers retain inline `429` retries up to `MAX_RETRY_AFTER_SECS` while `structured_failure=True` defers rate limits to the reply queue; `wait-pending` returns exit code `4` on `ownership_lost` (distinct from idle exit `2`).
  - Added operator-only `queue_store.py resolve-reply` CLI (including `--from-dead-letter` and immutable receipts under `queue/resolution-receipts/`) to reconcile manually confirmed `sent` / `not-sent` `UNKNOWN` operations, and fenced manual reconciliation / restored ambiguous dead letters (#72).
- **Passive `daemon` Always-On Mode (#69)**:
  - Added `keep_awake: "daemon"` (recommended always-on mode) to keep `musegadget` active and reconnect cloud-woken VMs without background Web Wake/Chromium, guarded by an auth-rejection circuit breaker. Updated `README.md`, `README_ZH.md`, and `README_FA.md`.
- **Cloud Media Batching & Transient Web-Control Retries (#67, #68)**:
  - Retried transient HTTP `502`/`503`/`504` errors on the same page during Web Control session fetch (`gadget-gateway/muse_web_control.py`, `_fetch_web_session_on_page`).
  - Batched cloud media fetches into a single Chrome session and introduced retry capping (`max_total_retries`) plus configurable `max_cloud_media_per_turn` (default `6` in templates).
- **Opt-In Non-Root Profile Socket Isolation (#66)**:
  - Added `gadget-gateway/profile_transport.py` (systemd `Accept=yes` Unix socket transport for isolated Web workers), `scripts/render_isolation.py`, `docs/isolated-operations.md`, and `tests/test_profile_isolation.py`.
- **Gateway Modularization, Idle Subscriptions, Recovery ACLs & Rollback Safety (#65)**:
  - Extracted `gadget-gateway/approval_cards.py`, `gadget-gateway/inbound_ledger.py`, and `wechat-bridge/recovery.py`; added `cross_channel_admin_id` to `gadget-gateway/config.template.json` and hardened `tg-muse-gateway.service.template` (`ProtectSystem=full`, `ProtectKernelTunables`, `ProtectKernelModules`, `ProtectControlGroups`).
  - Added `scripts/deploy_guard.sh` (`flock` deployment lock + rollback snapshots keeping `ROLLBACK_KEEP_COUNT=3`), `scripts/deploy_state.py` (on-disk revision/hash tracking), and `scripts/reconcile_gaps.py` (read-only gap inventory and offline repaired copy), along with `test_subscription_lifecycle.py` and `test_deploy_state.py`.
  - Registered new modules (`approval_cards`, `inbound_ledger`, `profile_transport`) in `pyproject.toml`.
- **CI, Tests & Documentation Hygiene (#73)**:
  - Fixed edge-case tests, enabled `ruff check .` in `.github/workflows/ci.yml` (configured with `ignore = ["E501", "E402"]` in `pyproject.toml`), expanded `bash -n` and `shellcheck` to `scripts/deploy_guard.sh` and `telegram-bridge/bin/*.sh`.
  - Archived historical v3.1 changelogs, remote-control reports, and WeChat integration reports under `docs/archive/` (`docs/archive/README.md`) and polished `README.md` / `README_ZH.md` (including the Contributors & Operations section).

### 中文

- **Mode 1 极速回复、活跃 worker 归属保护与持久化人工核对（#70、#71、#72）** — 感谢外部贡献者 `@sinamp00`：
  - 新增 `telegram-bridge/bin/reply.py`（一步完成查重、发送、状态记录、耗时指标、ack 与可选热等待）和 `telegram-bridge/bin/batch_context.py`（在唤醒载荷中附带有上限的会话上下文）。
  - “正在输入”与 👀 改为后台非阻塞执行，队列已有任务时跳过 25 秒长轮询；`warm.json` 在 worker 启动与回复期间保持有效，后续追问由当前 worker 接手（配合 `reply.py` 按会话加锁），移除持续轮询模式；`warm-wait.sh` 约 0.2 秒发现新批次，空闲时不再每秒重写并 fsync `pending.json`。
  - 统一重新入队超时为 `600s`（修复此前热等待 `120s` 与轮询 `600s` 不一致导致的重复执行）；回复语言跟随用户；新增 `companions.stuck_hint`；延迟指标真正写入。
  - 引入持久化回复进度与 fenced 所有权保护：直接 CLI `sendMessage` 调用保留最高 `MAX_RETRY_AFTER_SECS` 的内联 `429` 重试，`structured_failure=True` 时交回队列退避；`wait-pending` 在 `ownership_lost` 时返回退出码 `4`（区别于空闲退出码 `2`）。
  - 新增仅限运维使用的 `queue_store.py resolve-reply` CLI（支持 `--from-dead-letter` 与 `queue/resolution-receipts/` 永久恢复回执），用于人工核对 `UNKNOWN` 回复操作；在 #72 中进一步加固人工核对围栏并支持恢复歧义死信。
- **被动 `daemon` 常驻在线模式（#69）**：
  - 新增 `keep_awake: "daemon"`（推荐的常驻模式）：在不启用后台 Web Wake/Chromium 的前提下保持 `musegadget` 活跃并重连云端唤醒的 VM，内置鉴权拒绝熔断器。同步更新 `README.md`、`README_ZH.md`、`README_FA.md`。
- **云端媒体合批拉取与 Web Control 瞬态错误重试（#67、#68）**：
  - `gadget-gateway/muse_web_control.py`（`_fetch_web_session_on_page`）支持在会话拉取期间同页重试瞬态 HTTP `502`/`503`/`504`。
  - 将云端媒体拉取合并进单次 Chrome 会话并增加重试上限（`max_total_retries`），配置模板新增 `max_cloud_media_per_turn`（默认 `6`）。
- **可选非 root Profile Socket 隔离与渲染器（#66）**：
  - 新增 `gadget-gateway/profile_transport.py`（支持 systemd `Accept=yes` Unix Socket 的隔离 worker 传输）、`scripts/render_isolation.py`、`docs/isolated-operations.md` 及 `tests/test_profile_isolation.py`。
- **网关模块化、空闲订阅加固、恢复 ACL 与部署回滚（#65）**：
  - 拆分出 `gadget-gateway/approval_cards.py`、`gadget-gateway/inbound_ledger.py` 与 `wechat-bridge/recovery.py`；配置模板新增 `cross_channel_admin_id`；加固 `tg-muse-gateway.service.template`（`ProtectSystem=full`、`ProtectKernelTunables`、`ProtectKernelModules`、`ProtectControlGroups`）。
  - 新增 `scripts/deploy_guard.sh`（`flock` 部署互斥锁与默认保留 3 份 `.rollback.*` 快照）、`scripts/deploy_state.py`（记录落盘版本与哈希）与 `scripts/reconcile_gaps.py`（只读清点订阅缺口并生成离线修复副本），配套新增 `test_subscription_lifecycle.py`、`test_deploy_state.py`。
  - 在 `pyproject.toml` 注册新增模块（`approval_cards`、`inbound_ledger`、`profile_transport`）。
- **CI、测试与文档整理（#73）**：
  - 修复边界测试；在 `.github/workflows/ci.yml` 启用 `ruff check .`（`pyproject.toml` 中配置忽略 `E501`、`E402`），并将 `bash -n` 与 `shellcheck` 扩展到 `scripts/deploy_guard.sh` 和 `telegram-bridge/bin/*.sh`。
  - 将 v3.1 变更日志、远程控制报告及微信集成报告归档至 `docs/archive/`（含索引 `docs/archive/README.md`），润色 `README.md` / `README_ZH.md` 并补齐贡献者与运维入口说明。

## v3.6.5 · 2026-12-19

### English

- **Faster Telegram I/O (keep-alive connection pool) (#63)**: `TelegramClient` reuses persistent HTTP(S) connections via a checkout/checkin pool instead of a new TCP + TLS handshake per Bot API call, removing typically 100–500 ms from every `sendMessage`, streaming edit, upload and long poll. Only fully consumed 2xx responses are returned to the pool after `close()`, idle sockets are health-checked before reuse to discard peer-closed connections prior to writing, post-send stale-socket retries are restricted to idempotent Bot API methods (never blindly duplicating non-idempotent sends), pooled connections are closed on gateway shutdown, and `HTTPS_PROXY`/`HTTP_PROXY` auth handling and the no-redirect policy are preserved.
- **Faster wake detection (#63)**: readiness probe polls every 0.2 s for the first 20 s after starting the unit (was 1 s).
- **`/ping` command (#63)**: Telegram API and Muse socket latency, mode and gateway uptime. It never wakes Muse.
- **Setup wizard (#63)**: `scripts/setup.py --keep-awake` writes always-on mode into the generated config.
- **`on_record` hook hardening (#62)**: tracks `on_record` hook tasks to preserve record order, enforces a concurrency cap, and kills hung hook process groups on timeout.
- **Inline Markdown sandbox media embeds & limits (#59, #60, #61)**: raises the default Telegram cloud media limit to 49 MiB (#59), extracts inline Markdown sandbox media embeds with a per-turn cap of 24 (#60), and hardens extraction to visual-only and DM-only with improved Range resume and document upload timeouts (#61).
- **Cloud media fetch resilience & CI hardening (#55, #56)**: adds HTTP Range resume, stall timeout, and reconnect retries to cloud media fetch (#56); stabilizes the CI hook cleanup race and closes 3 P3 hardening items (#55).

### 中文

- **Telegram 连接复用（keep-alive 连接池）（#63）**：每次 Bot API 调用通过借出-归还（checkout/checkin）连接池复用持久 HTTP(S) 连接，流式编辑、发送与长轮询明显更快；仅在响应 `close()` 后将已完整读取的 2xx 连接归还池中，复用前先用非阻塞健康预检剔除服务端已关闭的空闲连接，请求发出后的断连重试仅限幂等方法（绝不盲目重复发送非幂等消息/媒体），网关退出时统一关闭连接池，并完整保留代理鉴权（含普通 HTTP 代理与 CONNECT 隧道）及禁止重定向策略。
- **更快的唤醒检测（#63）**：启动后前 20 秒每 0.2 秒探测一次（原为 1 秒）。
- **`/ping` 命令（#63）**：显示 Telegram 与 Muse 延迟、模式与网关运行时长（不会唤醒 Muse）。
- **安装向导（#63）**：`scripts/setup.py --keep-awake` 直接生成常驻在线配置。
- **`on_record` 钩子加固（#62）**：追踪 `on_record` 钩子任务并保持记录顺序，加入并发上限并在超时时按进程组清理卡死脚本。
- **内联 Markdown 沙盒媒体与上限调整（#59、#60、#61）**：Telegram 默认云端媒体上限提升至 49 MiB（#59）；支持提取内联 Markdown 沙盒媒体嵌入并将单轮上限提至 24（#60）；收紧为仅限可视化媒体且仅限私聊（DM-only），并加固 Range 续传与文档上传超时（#61）。
- **云端媒体抓取韧性与 CI 加固（#55、#56）**：云端媒体抓取新增 HTTP Range 断点续传、停滞超时与断线重连重试（#56）；修复 CI hook 清理竞态并完成 3 项 P3 加固（#55）。

## v3.6.4 · 2026-12-18

### English

- **WeChat Cloud Media Stability & Staged Lifecycle (P0 / P1)**:
  - Fixed `_deliver_cloud_media` `_fallback()` to recognize `pending_refresh` outbox rows (matching `publish_*`), preventing `TurnDriver` from repeatedly respawning headless Chromium on `-14` / missing `context_token`.
  - Immediately unlinks staged cloud media files upon confirmed delivery or terminal failure; preserves files still referenced by `pending`/`pending_refresh` outbox rows during `ArtifactStore.cleanup_expired(protected_paths=...)`; enforces account/global quotas, symlink checks, `os.fchmod(fd, 0o600)`, and atomic `os.replace`.
- **Cloud Media Crash Recovery, Concurrency & Validation**:
  - Added `TaskStore.load_turn_media()` and `TurnDriver.resume()` rehydration so restarts never drop undelivered cloud media attachments.
  - Serialized workspace file fetches per profile with bounded `profile_busy` retries, safe metadata parsing, `asyncio.shield` subprocess reaping, and `ConnectionClosed` handling.
  - Enforced strict boolean validation on Telegram `enable_cloud_media_forwarding` and positive-int validation on `max_cloud_media_bytes` (clamped to 49 MiB for multipart headroom); added magic-byte image/MP4 sniffing with automatic HTTP 400 fallback to `sendDocument`; hardened `validate_workspace_sandbox_path` (`unquote` + bidi + key filenames) and collision-free `media_id` keys.
- **STT, Packaging, `/cancel` & Diagnostics Hardening**:
  - Fixed `muse_stt.py` to split timeouts strictly for TCP/TLS `connect()`, restoring the full remaining timeout for POST/transcription and forbidding cross-IP re-uploads after connect; switched to `WeakKeyDictionary` + bounded STT thread pool.
  - Added missing `"muse_profile"` and `"muse_web_wake"` to `pyproject.toml` `py-modules`; imported `Iterable` in `channel_alerts.py`.
  - Added `/cancel` checks inside `TurnDriver._submit()` (after `ensure_ready()` and before `send_without_wait()`) and `_deliver_ready_media()`; suppressed misleading failure notices when cancelled.
  - Unified `validate_alert_webhook_url(..., resolve_dns=False)` via `security.validate_service_url`; tightened `sendMessageDraft` HTTP 400 heuristics; added case-insensitive STT boundary filtering, symlink checks in `muse_doctor._inspect_ledger()`/`run_health()`, `Gateway.run()` `try/finally` cleanup, scheduled turn terminal-status checks, and `setup.py` `enable_cloud_media_forwarding` awareness.

### 中文

- **微信云端媒体直传 P0 防死循环与暂存生命周期修复**：
  - 修复 `_deliver_cloud_media` 的 `_fallback()` 未识别 `pending_refresh` 导致 `TurnDriver` 每秒反复拉起 Chromium 的风暴风险。
  - 发送成功或终态失败后立即清理暂存文件；`ArtifactStore.cleanup_expired(protected_paths=...)` 保护仍在 `pending`/`pending_refresh` 队列中的待重发媒体文件；补齐账号/全局配额校验、符号链接检查、原子 `mkstemp + fchmod(0600) + os.replace`。
- **云端媒体崩溃恢复、并发与校验加固**：
  - 新增 `TaskStore.load_turn_media()` 与 `TurnDriver.resume()` 附件恢复，重启不丢未投递附件。
  - 按 `web_wake_profile` 串行化拉取并对 `profile_busy` 做有界重试，补齐异常 metadata、`asyncio.shield` 回收与 WebSocket 断连容错。
  - Telegram 端对齐严格布尔校验与 49 MiB multipart 上限、增加图片/MP4 magic-byte 嗅探与 HTTP 400 降级 `sendDocument`；加固 `validate_workspace_sandbox_path`（URL 解码穿越、bidi 控制符、密钥名）及无碰撞 `media_id`。
- **STT、打包、`/cancel` 与健康检查收口**：
  - 修复 `muse_stt.py` 超时分摊误伤 POST 上传与跨 IP 重复上传（仅分摊 `connect()` 超时、建连后恢复剩余总预算并禁止 POST 后切 IP 重试），改用 `WeakKeyDictionary` 与独立有界线程池。
  - `pyproject.toml` 补齐 `"muse_profile"` 与 `"muse_web_wake"`；`channel_alerts.py` 补齐 `Iterable` 导入。
  - `TurnDriver._submit()` 与 `_deliver_ready_media()` 补齐 `/cancel` 检查；统一 `validate_alert_webhook_url` 复用 `security.validate_service_url(..., resolve_dns=False)`；收紧 `sendMessageDraft` 400 降级、STT 大小写无关边界清理、`muse_doctor` 符号链接检查、`Gateway.run()` `try/finally`、定时任务终态检查与 `setup.py` 云端媒体权限联动。

## v3.6.3 · 2026-12-18

### English

- **Cloud Media Attachment Forwarding (PR #51)**:
  - `TurnView` & `TurnDriver` now parse Meta Muse `delta.presentation` attachments (`video`, `image`, `file`) with strict `sandbox://workspace/` confinement (blocking traversal, hidden dotfiles, and sensitive suffixes) and non-silent fallback notices with SQLite idempotency.
  - Added opt-in direct cloud media forwarding (`enable_cloud_media_forwarding: false` by default) over Noise (`/fs/raw/workspace/...`) with framed JSON + binary streaming, SHA-256 verification, Telegram `sendVideo`/`sendPhoto`/`sendDocument` dispatch, and WeChat `publish_video`/`publish_image`/`publish_file` dispatch.
- **Always-on Mode (`keep_awake`) & Persian Documentation (PR #50 / #52)**:
  - Preserved `@sinamp00`'s always-on `keep_awake` mode, owner-only `/keepawake [on|off|default]` command, cross-process `LEASE_KEEP_AWAKE`, and `README_FA.md`, hardened with async prewarm cancellation awaiting, dynamic lease TTL + `asyncio.to_thread`, strict boolean config validation, and explicit Web Wake cost notices.
- **Security, Reliability & Packaging Hardening**:
  - **WeChat offline healthcheck**: `load_wechat_config()` validates `alert_webhook_url` statically without live DNS lookups so `--offline` healthchecks and cold boots never fail on transient DNS outages (full DNS SSRF & IP pinning still run at delivery time); deduplicated alerts no longer re-dispatch webhooks.
  - **Voice / STT isolation**: randomized inbox filenames prevent same-second `voice.ogg` cross-session collisions; STT output is sanitized against forged gateway prefixes/headers and wrapped in `<untrusted_voice_transcript>` boundaries; `muse_stt.py` splits timeouts across resolved IPs, avoids retrying TLS verification errors, and bounds concurrency.
  - **Alert relay & `/cancel` / streaming**: per-account `list_undelivered(..., accounts=...)` eliminates alert relay head-of-line starvation; `_admin_chat_id_for()` enforces `allowed_user_ids` on `web_wake_admin_id`; `/cancel` interrupts pre-submit waits (`ensure_awake`, STT, `_wait_for_arm`), preserves resumed turns in `_active_turns`, and checks `send_started` accurately; `TurnDriver.run()` uses dynamic wait timeouts for responsive streaming/linger; `sendMessageDraft` skips group chats and rotates int32 `draft_id`.
  - **Cron scheduler, Prometheus & `pyproject.toml`**: `CronScheduler.run()` dispatches jobs asynchronously with per-job re-entrancy guards and bounded concurrency; group cron jobs default to `session_mode="side"`; Vixie `*/n` DOM/DOW wildcard semantics fixed; wake/submit failures record `"error"` in `scheduler_runs`; OpenMetrics gauge names drop illegal `_total` suffix and guard `inf`/`nan`; `pyproject.toml` adds `[build-system]`, package mapping, CLI entrypoints, and `pytest` `pythonpath`.

### 中文

- **云端媒体附件直传与防静默丢弃（PR #51）**：
  - `TurnView` 与 `TurnDriver` 支持解析 Meta Muse `delta.presentation` 中的 `video`、`image`、`file` 附件（严格限定 `sandbox://workspace/` 并拦截穿越、隐藏点文件及密钥后缀），默认关闭直传时提供清晰回退提示并走 SQLite 幂等去重。
  - 新增默认关闭的 `enable_cloud_media_forwarding` 直传能力：通过隔离 Noise Worker 流式拉取 `/fs/raw/workspace/...`（JSON 头 + 原始二进制流 + SHA-256 校验），Telegram 按类型走 `sendVideo`/`sendPhoto`/`sendDocument`，微信 `0600` 暂存后走 `publish_video`/`publish_image`/`publish_file`。
- **常驻在线模式（`keep_awake`）与波斯语文档（PR #50 / #52）**：
  - 保留 `@sinamp00` 的 `keep_awake` 常驻模式、`/keepawake [on|off|default]` 开关、跨进程 `LEASE_KEEP_AWAKE` 与 `README_FA.md`，并补强了异步取消等待、动态 TTL + `to_thread`、严格布尔校验与 Web Wake 成本提示。
- **审计安全、可靠性与打包加固**：
  - **微信离线健康检查**：`load_wechat_config()` 对 `alert_webhook_url` 改为纯静态校验，不再在配置加载期查 DNS（投递时仍做完整 DNS SSRF 与 IP pinning）；去重告警不再重复触发 Webhook。
  - **语音与 STT 隔离**：inbox 文件名增加随机后缀消除同秒 `voice.ogg` 跨会话覆盖；STT 转写结果过滤防伪前缀并包裹 `<untrusted_voice_transcript>` 不可信边界；`muse_stt.py` 分摊多 IP 超时预算、禁止重试证书校验错误并增加并发上限。
  - **告警中继、`/cancel` 与流式回复**：`list_undelivered()` 支持按账号过滤消除队头阻塞；`_admin_chat_id_for()` 校验 `web_wake_admin_id` 仍在白名单内；`/cancel` 可立即打断唤醒/STT/`_wait_for_arm` 阻塞并保护重启恢复中的 turn；`TurnDriver.run()` 改为动态等待超时消除流式尾帧延迟；`sendMessageDraft` 群聊直接降级并轮换 int32 `draft_id`。
  - **Cron 调度器、Prometheus 与 `pyproject.toml`**：`CronScheduler.run()` 改为受管异步派发消除全局队头阻塞；群聊定时任务默认 `session_mode="side"`；修复 `*/n` DOM/DOW 通配语义；唤醒/提交失败准确记录 `"error"`；Prometheus 规范去除 gauge 非法 `_total` 后缀并防护 `inf`/`nan`；补齐 `pyproject.toml` 构建配置、入口脚本与 `pytest` `pythonpath`。

## v3.6.2 · 2026-12-18

### English

- **P0 CI, Docker Healthchecks & WeChat Active Alerts (PR #47)**:
  - Added stdlib-only (`3.11` & `3.13`) and `lint` (`bash -n`, `shellcheck`, `compileall`) CI jobs in `.github/workflows/ci.yml`, plus offline `docker-compose.yml` healthchecks.
  - Added pure-stdlib `gadget-gateway/channel_alerts.py` (`ChannelAlertStore`) and wired WeChat `on_alert` hooks in `wechat-bridge/service.py` so `-14` session expiry and channel alerts persist safely across processes with secret redaction.
- **P1 Telegram UX, Streaming Replies, Opt-in STT & Cross-Channel Alert Relay (PR #48)**:
  - Added live Telegram streaming replies (`editMessageText` throttling), `/cancel` mid-turn interrupt, and dynamic `/help` reflecting each account's enabled capabilities.
  - Added pure-stdlib opt-in Telegram voice STT (`gadget-gateway/muse_stt.py`, disabled by default) and cross-channel relay of WeChat `ChannelAlertStore` alerts to allowlisted Telegram admin DMs.
- **P2 Modular Gateway, Prometheus Metrics, JSON Logs & Cron Scheduler**:
  - Extracted `gadget-gateway/tg_api.py` (with backward-compatible re-exports), shared `gadget-gateway/web_control_policy.py`, and root `pyproject.toml` (`v3.6.2`).
  - Added read-only Prometheus text exposition (`muse_doctor.py stats --prometheus`, strictly local `?mode=ro`, zero listening ports, zero secrets) and structured `--log-format json` logging on the gateway.
  - Added pure-stdlib optional on-demand wake Cron scheduler (`gadget-gateway/muse_scheduler.py`, disabled by default with `scheduled_jobs: []`, fail-closed allowlist validation, and isolated sibling `*.scheduler.sqlite3` WAL state).

### 中文

- **P0 CI 加固、Docker 健康检查与微信主动告警（PR #47）**：
  - 在 `.github/workflows/ci.yml` 新增纯标准库测试矩阵（Python `3.11` / `3.13`）与 `lint`（`bash -n`、`shellcheck`、`compileall`）作业，并为 `docker-compose.yml` 补齐离线健康检查。
  - 新增纯标准库 `gadget-gateway/channel_alerts.py`（`ChannelAlertStore`）并接入微信 `on_alert` 钩子，实现 `-14` 会话过期等告警的跨进程脱敏持久化。
- **P1 Telegram 流式回复、`/cancel`、动态 `/help`、可选 STT 与跨通道告警转发（PR #48）**：
  - 新增 Telegram 实时流式回复、`/cancel` 对话中断以及按账号实际开启能力动态生成的 `/help`。
  - 新增默认关闭的纯标准库 Telegram 语音转文字模块 `gadget-gateway/muse_stt.py`，并支持将微信 `ChannelAlertStore` 告警自动中继至白名单 Telegram 管理员私聊。
- **P2 网关模块化、Prometheus 指标、JSON 日志与按需唤醒 Cron 调度器**：
  - 拆分 `gadget-gateway/tg_api.py`（保持全量向后兼容重导出）、抽出共享 `gadget-gateway/web_control_policy.py` 并新增根目录 `pyproject.toml`（`v3.6.2`）。
  - 新增严格只读的 `muse_doctor.py stats --prometheus` 指标输出（本地 `?mode=ro`、零监听端口、零密钥泄露）及网关 `--log-format json` 结构化日志。
  - 新增默认关闭的纯标准库按需唤醒定时任务引擎 `gadget-gateway/muse_scheduler.py`（`scheduled_jobs: []`、fail-closed 白名单校验与独立同级 `*.scheduler.sqlite3` WAL 状态库）。

## v3.6.1 · 2026-12-17

### English

- **WeChat Live Delivery Confirmation (PR #44)**:
  - Extracted shared `parse_sendmessage_response()` in `wechat-bridge/ilink_client.py` (reused in `wechat-bridge/media.py`) to treat live Tencent iLink proto3 HTTP 200 responses returning `{"message_id": <positive uint64>}` (with omitted default `ret=0`/`errcode=0` and optional empty `errmsg`) as `SendStatus.DELIVERED` while preserving `message_id` for receipts and quote caching, keeping fail-closed `UNCERTAIN` on unknown/error payloads with key-name-only `WARNING` logs.
- **Post-v3.6.0 Audit Hardening (PR #45)**:
  - Included `/var/lib/<web_wake_profile>` in `ReadWritePaths` when `scripts/setup.py` generates WeChat Web-Control systemd units under `ProtectSystem=strict`, and updated `muse_doctor.py` to detect `ProtectHome=true`, `ProtectSystem=strict` missing profile `ReadWritePaths`, and `web_wake_profile`-only WeChat accounts.
  - Made `wechat-bridge/service.py --check` strictly read-only (`?mode=ro`, zero directory creation/chmod/WAL writes), reordered `scripts/deploy.sh` to validate `--check` against the source repo before `rsync`, and exposed `--wechat-python` on `muse_doctor.py` (`preflight` & `smoke-test`) with full passthrough from `deploy.sh` and `setup.py`.
  - Expanded `TaskStore.prune_expired()` to clean expired rows across all child/large ledger tables (`turn_replies`, `channel_turn_replies`, `delivered_messages`, `channel_delivered_messages`, `inbound_events`, `callbacks`, `subscription_gaps`, `processed_updates`, `issued_approvals`) and moved periodic TTL pruning + `PRAGMA wal_checkpoint(TRUNCATE)` off hot write paths into `_idle_watchdog` via `asyncio.to_thread`.
  - Started `/watch` preview `deadline` after Frame 1 cold start completes (with expanded worker `max_duration_sec` headroom), and made all stdlib-only offline tests hermetic without requiring `httpx` (**470/470** tests passing).

### 中文

- **微信真机投递确认修复（PR #44）**：
  - 在 `wechat-bridge/ilink_client.py` 抽出共享 `parse_sendmessage_response()`（由 `wechat-bridge/media.py` 复用），兼容腾讯 iLink proto3 省略默认值 `ret=0`/`errcode=0` 时返回的 `{"message_id": <正整数 uint64>}`（及可选空 `errmsg`），直接判定为 `SendStatus.DELIVERED` 并保留 `message_id` 回执与引用缓存；未知或异常字段继续 fail-closed 返回 `UNCERTAIN` 且仅记录顶层 key 名。
- **v3.6.0 审计加固修复（PR #45）**：
  - `scripts/setup.py` 生成启用 Web Control 的微信 systemd unit 时，在 `ProtectSystem=strict` 下自动把 `/var/lib/<web_wake_profile>` 加入 `ReadWritePaths`；`muse_doctor.py` 同步检出 `ProtectHome=true`、`ProtectSystem=strict` 漏写 profile 路径以及仅配置 `web_wake_profile` 的微信账号。
  - 将 `wechat-bridge/service.py --check` 改为严格只读（`?mode=ro`，零目录创建/改权/WAL 写入）；调整 `scripts/deploy.sh` 先对源仓库执行 `--check` 通过后再 `rsync`；为 `muse_doctor.py`（`preflight` / `smoke-test`）补齐 `--wechat-python` CLI 参数并由 `deploy.sh` 与 `setup.py` 透传。
  - 扩展 `TaskStore.prune_expired()` 同步清理 `turn_replies`、`channel_turn_replies`、`delivered_messages`、`channel_delivered_messages`、`inbound_events`、`callbacks`、`subscription_gaps`、`processed_updates`、`issued_approvals` 过期行，并将周期性清理与 `PRAGMA wal_checkpoint(TRUNCATE)` 移出热写入主线程，改为在 `_idle_watchdog` 中通过 `asyncio.to_thread` 异步执行。
  - `/watch` 预览倒计时改为首帧就绪后再重置（并放宽 worker `max_duration_sec` 裕量），同时补齐纯 stdlib 无 `httpx` 环境下的测试 mock，全量离线测试增至 **470 项全绿**。

## v3.6.0 · 2026-12-17

### English

- **Track 0 Audit Fixes (PR #40)**: Closed all 6 P1/P2 findings (cross-channel approval token rotation race & hash binding, `TelegramClient.edit_message()` bool return & retryable card sync, pre-submit local error rollback from `APPROVAL_SUBMITTING` + WeChat `LeaseTimeoutError` handling, `TurnView._presentation` key collision, group `/screen <bad_task_id>` domain leak filtering, and `persist_idle_approvals` auto-sleep gate).
- **Track 1 Single-Session `/watch` Streaming (PR #41)**: Added `watch-browser` NDJSON streaming mode (`BrowserWatchSession`) to reuse a single Noise session across the `/watch` window without cold-starting Chromium per frame.
- **Track 2 24/7 Ops Hardening (PR #42)**: Added configurable 30-day SQLite TTL retention & `PRAGMA wal_checkpoint(TRUNCATE)`, cross-user `muse_web_control.py` worker probes in `muse_doctor.py preflight`, and idempotent `scripts/deploy.sh`.
- **Track 3 Onboarding Wizard & Showcase Assets (PR #43)**: Added pure-stdlib `scripts/setup.py` wizard (`0600` configs + systemd units + preflight) and sanitized `docs/assets/` showcase diagrams linked in both READMEs.

### 中文

- **Track 0 审计修复（PR #40）**：闭环全部 6 项 P1/P2 问题（跨通道审批 token 覆盖竞态与 hash 校验、`edit_message()` 返回 `bool` 失败可重试、网络请求前本地错误回滚与微信 `LeaseTimeoutError` 捕获、`TurnView._presentation` 键冲突、群聊 `/screen <bad_task_id>` 域名过滤、`persist_idle_approvals` 自动休眠修复）。
- **Track 1 单会话 `/watch` 流式复用（PR #41）**：新增 `watch-browser` NDJSON 持久单会话模式，整个预览窗口复用单个 Noise 会话而不再逐帧冷启动 Chromium。
- **Track 2 24/7 运维加固（PR #42）**：新增可配置 30 天 SQLite TTL 留存与 WAL checkpoint、`muse_doctor.py preflight` 跨用户可读/可导入探针及幂等 `scripts/deploy.sh`。
- **Track 3 初始化向导与展示素材（PR #43）**：新增纯标准库 `scripts/setup.py` 初始化向导与脱敏版 `docs/assets/` 功能/架构展示图。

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
