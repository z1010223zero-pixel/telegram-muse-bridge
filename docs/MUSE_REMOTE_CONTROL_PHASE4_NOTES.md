# Muse Remote Control Phase 4 协议实证与交付说明（2026-12-17）

更新时间：2026-12-17  
分支：`feat/phase4-live-browser-preview`

## 1. 实机协议实证（2026-12-17，`多吉咖啡`）

沿用 Phase 3 的无特权隔离 Web 控制 Worker（`muse-wake-duoji`、`sha256(vm_id)` 强绑定、零 Cookie/Token 外泄），对活跃 Meta Muse VM 的云端浏览器与租约接口执行了只读实机探测：

| Service | Method & Path | 实测 HTTP Status | 关键返回字段 / 结论 |
| :--- | :--- | :---: | :--- |
| `daemon` | `GET /api/computer/context` | **`200`** | 返回 `tasks[]`，含 `browser_task_id`、`session_id`、`status`、`display_state`、`control_owner`、`step_count`、`current_site`（`domain`/`page_title`）、`latest_screenshot`（`url`/`sha256`/`action_id`）、`updated_at_ms` |
| `daemon` | `GET /api/browser-task/{task_id}` | **`200`** | 返回 `session_id`、`display`（`:98`）、`width`（`1920`）、`height`（`1080`）、`depth`（`16`）、**`lease: {"control_owner": "agent"}`**、`takeover_attempt_reports` |
| `daemon` | `GET /api/browser-task/{task_id}/lease` | **`403`** | `{"code": "forbidden", "message": "browser debug tools are available only to the Hatch team"}` |
| `daemon` | `GET /api/browser/lease` | **`403`** | `{"code": "forbidden", "message": "matched route missing from endpoint ACL"}` |

### 工程边界结论
1. **可安全交付（Phase 4A）**：低帧率原地实时预览（`/watch`）+ 实时任务/控制权遥测（`control_owner`、`step_count`、`status`、`domain`）完全基于已实测 `HTTP 200` 的官方只读接口，且可通过 `sha256` 变更检测避免重复拉取与重传相同画面。
2. **维持门禁关闭（Phase 4B）**：独占式人工接管（`browser_task.takeover`）涉及 X11/VNC 显示面（`:98`）交互且调试租约端点返回 `403`，缺乏可供第三方 Telegram 网关安全持有写锁与输入回放的官方公开接口；因此 `/takeover` 保持 fail-closed，明确引导用户回到 Meta Muse 官方网页端接管。

## 2. Phase 4A 交付内容（默认关闭，按账号/全局开关开启）

1. **隔离 Worker 增量能力**（`gadget-gateway/muse_web_control.py`、`gadget-gateway/muse_web_bridge.py`）
   - `extract_preview_candidates()` 保留 `task_status`、`control_owner`、`step_count`、`updated_at_ms`。
   - `capture-browser` 新增 `--if-none-match-sha256`（命中相同摘要直接返回 `unchanged: true`，跳过二进制流下载与重传）与 `--include-task-lease`（只读查询 `GET /api/browser-task/{task_id}` 返回权威 `control_owner`）。
2. **Telegram 原地刷新能力**（`gadget-gateway/tg_muse_ondemand_gateway.py`）
   - `TelegramClient` 新增 RFC 7578 multipart `edit_message_media()`（`attach://photo` 原地替换图片不刷屏）与 `edit_message_caption()`。
   - 新增默认关闭开关：`enable_live_browser_preview`（并支持 `live_preview_interval_sec` 下限 3s / 默认 5s、`live_preview_max_duration_sec` 上限 120s / 默认 60s），开启后自动同步 `/watch` 到 Telegram 原生 `/` 命令菜单。
   - `/watch [秒数] [task_id]`：
     - 全程持有并续租共享 SQLite WAL `LEASE_BROWSER_SESSION`（阻止空闲自动休眠，结束/手动停止/异常时立即释放）。
     - 第 1 帧后严格锁定 `task_id`（防止中途串任务）；发图附带内联按钮 `🔄 立即刷新` / `⏹ 停止预览`（不透明回调 `mw:<token>:now|stop`，绑定账号+会话+消息 ID）。
     - 画面无变化时仅原地更新 Caption 状态与倒计时，不重复上传图片；画面变化时用 `editMessageMedia` 原地刷新；结束后自动移除按钮并更新终态标题。
   - `/takeover`：明确返回门禁说明，绝不伪造接管行为。
