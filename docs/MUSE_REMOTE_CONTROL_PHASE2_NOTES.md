# Muse Remote Control Phase 2 协议探查与工程进展（2026-12-16）

更新时间：2026-12-16  
分支：`feat/muse-remote-control-phase2`

## 1. 受控协议探查结论（轨道 B）

通过家服已登录账号 **多吉咖啡** 的隔离 Chrome Profile（`muse-wake-duoji`，只读检查前端静态资产，未导出 Cookie/Token、未触发业务写操作）与官方 Gadget SDK（`LinkSession`）只读探针，确认了以下协议事实：

### 1.1 官方 Noise RPC 路由表（来源：`muse.ai` 官方生产前端脚本）

所有原生审批与云端浏览器接口均挂载在同一 Muse VM Noise 网关（`/v1/noise`）上：

- **原生审批（`service: "sentinel"`）**：
  - `GET /approvals`（`egress.approvals`）
  - `GET /approvals/{approval_id}`（`egress.approval`）
  - `POST /approvals/{approval_id}/decide`（`egress.approval.decide`）：请求体含 `approval_id`、`decision`（`allow_once` / `deny_once` / `allow_always` / `deny_always` 等），响应返回 `{"approval": {...}}`。
  - `GET /approvals/history`（`egress.approval.history`）
- **云端浏览器截图 / 预览 / 接管（`service: "daemon"`）**：
  - `GET /api/browser-activity/actions/{action_id}/snapshot`（`responseType: "binary"`, `channel: "media"`）
  - `GET /api/computer/previews/{task_id}/{sha256}`（`responseType: "binary"`, `channel: "media"`）
  - `GET /api/computer/subscribe`
  - `GET /api/browser-task/{task_id}` 与 `GET /api/browser-task/{task_id}/lease`
  - `POST /api/browser-task/{task_id}/present`、`PATCH /api/browser-task/{task_id}/viewer`
  - `POST /api/browser-task/{task_id}/takeover`、`/takeover-attempt`、`/heartbeat`、`/release`、`/end-and-release`、`/stop`、`/close`

### 1.2 Gadget SDK 设备令牌权限实测（2026-12-16 实机验证）

使用 `多吉咖啡` 的官方 Gadget SDK 配对凭据（`vm_auth_token`）建立 Noise 连接后，执行只读 `GET` 探测结果：

| Service | Method & Path | 实测 HTTP Status |
|---|---|---|
| `sentinel` | `GET /approvals` | `403` |
| `sentinel` | `GET /approvals/history` | `403` |
| `daemon` | `GET /api/browser/lease` | `403` |
| `daemon` | `GET /api/session/list` | `403` |
| `daemon` | `GET /api/computer/context` | `403` |
| `daemon` | `GET /fs/list?path=/` | `403` |

**架构结论**：
1. Gadget SDK 设备令牌在服务端被严格限制在 Gadget 控制面与 `/chat/*` 会话订阅范围内，无法直接调用 `sentinel` 审批决策接口或 `daemon` 浏览器截图/接管接口（均返回 `403`）。
2. 因此在纯 Gadget SDK 通道下，网关可安全实现**只读审批观察 + 脱敏提醒 + 休眠/settled 门禁**；若后续要进一步打通“在 Telegram 直接点击允许/拒绝提交给 `sentinel`”或“直接拉取 `/api/browser-activity/actions/{action_id}/snapshot` 截图”，必须走经过用户明确授权的 **Muse Web 会话隔离 worker**（类似 `muse_profile.py` 的无特权进程隔离，不导出 Cookie/Token）。

## 2. 本轮已落地的工程能力（轨道 A）

1. **只读原生审批观察器与 P2-5 脱敏管线**（`gadget-gateway/muse_native_approvals.py`）
   - 严格字段白名单解析 `approvals.snapshot`，自动屏蔽支付/结账/钱包元数据与敏感 Token/URL Query/卡号。
   - 接入 `TurnView`（识别 `approvals.snapshot` 与 `needs_approval`，pending 期间阻止 `complete()` / `settled()`，非主回合隔离）。
   - 接入 `TurnDriver` + `RuntimeLeaseStore`：pending 期间自动持有并续租 `LEASE_APPROVAL_PENDING`，跨进程阻止 Telegram/微信空闲看门狗误休眠 VM；审批结束后立即释放。
   - 支持默认关闭的配置开关 `notify_native_approvals`（Telegram 与微信均已接入，按需开启）。
2. **Telegram 媒体上传与私有工件安全管线**（`gadget-gateway/muse_artifacts.py`、`gadget-gateway/tg_muse_ondemand_gateway.py`）
   - 纯标准库实现 PNG/JPEG/WebP magic bytes、宽高与总像素（防解压炸弹）校验、私有 `0700`/`0600` 原子落盘、单账号与全局磁盘配额、`O_NOFOLLOW` + SHA-256 读回校验与 TTL 过期清理。
   - 扩展 `TelegramClient`：新增标准库 RFC 7578 `multipart/form-data` 上传、`send_photo()`、`send_document()` 及 `send_message(..., reply_markup=...)`，复用 HTTPS 校验、禁止重定向、429 退避与 Token 脱敏。
   - `deliver_telegram_artifact()` 复用 `outbound_deliveries`（`payload_kind="file"`）实现幂等投递与 `UNCERTAIN` 模糊回执保护。
