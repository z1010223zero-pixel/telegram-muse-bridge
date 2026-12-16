# Muse Remote Control Phase 3 实现与实测说明（2026-12-16）

更新时间：2026-12-16  
分支：`feat/muse-remote-control-phase3`

## 1. 实机协议验证（2026-12-16，`多吉咖啡`）

沿用 `muse_profile.py` 的无特权进程隔离边界（以 `muse-wake-duoji` 运行、不导出 Cookie/Token、严格校验 `sha256(vm_id)` 绑定），在页面内通过 `POST /api/hatch/token` 获取短期网关令牌后，使用官方 `musegadget.link_client.LinkSession(..., register_device=False)` 直连 `wss://hatch.metaaivm.com/v1/noise` 执行只读探测：

| Service | Method & Path | 实测 HTTP Status | 返回顶层结构 |
|---|---|---|---|
| `sentinel` | `GET /approvals` | **`200`** | `schema_version`, `emitted_at_ms`, `pending` / `pending_approvals`, `recent` / `recent_approvals` |
| `sentinel` | `GET /approvals/history` | **`200`** | `ok`, `result` |
| `daemon` | `GET /api/computer/context` | **`200`** | `tasks`, `computer_control_tasks`, `default_desktop_image` |

结论：通过隔离 Web 会话取得的短期令牌可直接调用官方 `sentinel` 审批服务与 `daemon` 云端浏览器/计算机上下文及二进制截图端点，彻底打通了 Phase 2 发现的 Gadget 设备令牌 `403` 权限边界。

## 2. Phase 3 交付内容（默认关闭，按账号/全局开关启用）

1. **原生审批状态机与持久化**（`gadget-gateway/muse_delivery.py`、`gadget-gateway/muse_native_approvals.py`）
   - 保持现有 v3 账本完全向后兼容，增量建表 `approval_requests`（主键 `(account, native_approval_id)`，`UNIQUE (callback_token_hash)`）。
   - 短随机不透明回调令牌 `ma:<opaque-token>:a|d`（不暴露原生审批 ID，数据库仅存 SHA-256 摘要）。
   - 原子 `BEGIN IMMEDIATE` CAS：`claim_native_approval_decision()` 校验账号、卡片 `(chat_id, thread_id, message_id)` 绑定、TTL 过期与单次消费，严格限制仅允许 `allow_once` / `deny_once`；对支付/结账类审批默认禁止在 Telegram 一键允许（仅提供拒绝按钮，并提示在 Muse 官方端核对）。
   - `finalize_native_approval_decision()` 明确区分 `APPROVAL_CONFIRMED` / `APPROVAL_DENIED` / `APPROVAL_EXPIRED` / `APPROVAL_UNKNOWN`；`APPROVAL_UNKNOWN` 永不自动重试。
   - `sync_native_approval_snapshot()` 支持同步在 Muse App/Web 端已处理的审批。
2. **隔离 Web 控制 Worker 与网桥**（`gadget-gateway/muse_web_control.py`、`gadget-gateway/muse_web_bridge.py`）
   - 以无特权 `muse-wake-<account>` 用户运行（`umask 0077`、`.session.lock` 互斥、`sha256(vm_id)` 强制绑定、无网关密钥传入、有界 stdout 与硬超时）。
   - 仅暴露三个窄子命令：`list-approvals`、`decide-approval`、`capture-browser`。
   - `capture-browser` 仅允许抓取白名单官方路径（`/api/browser-activity/actions/<id>/snapshot` 与 `/api/computer/previews/<task_id>/<sha256>`），绝不唤醒休眠 VM，绝不用本地浏览器冒充云端画面。
3. **Telegram 交互闭环**（`gadget-gateway/tg_muse_ondemand_gateway.py`）
   - 新增默认关闭开关：`enable_native_approvals`、`enable_browser_screenshots`。
   - 审批回调 `_process_native_approval_callback` 完全绕过 `_process_message()` 与原 session 锁，避免回合暂停等待审批时死锁；`/sleep` 自动检查待处理原生审批。
   - 新增 `/approvals`（按需查询待审批）与 `/screen`（按需抓取官方云端浏览器截图并通过 `ArtifactStore` + `deliver_telegram_artifact()` 私有校验投递）。

## 3. 尚未开放边界

- 实时预览（连续低帧率流）与人工接管（`browser_task.takeover`）仍保持未开放，需先完成云端截图真实任务验收与暂停写锁实证后再进入 Phase 4。
