# Muse Remote Control 研究报告

更新时间：2026-12-16
状态：Phase 1 完成；静态证据已交叉核对，并完成家服“多吉咖啡”的受控真实实验。A1 通过，原生决定提交与 VPS-facing 截图传输仍阻塞。

## 1. 基线与范围

- 目标仓库：`z1010223zero-pixel/telegram-muse-bridge`
- 目标分支：`feat/muse-remote-control`
- 目标基线：`e0ab053a8e745c50d7becd1e74fb95c4b2b563ee`（已交付微信分支 HEAD）
- 官方 Gadget SDK 审计基线：`d3a8b322a96c455b92a29b43051449f3c6aee52b`
- 参考仓库：`facebookincubator/muse-gadget-sdk`、`andrew-babo/muse4ai`、`win4r/MuseAI-Skills`
- 本研究仅访问用户明确授权的家服账号“多吉咖啡”；受控实验使用独立 UUID 侧会话，未调用 OCI API、未修改生产配置、未重启 Telegram Gateway。实验结束后该账号的 `musegadget@duoji.service` 已恢复为原先的 `inactive` 状态。

## 2. 方法与证据等级

结论分为四类：

1. **源码确认**：可在指定提交的源码中定位到实现或协议说明。
2. **真实实验**：使用明确授权的 Muse 测试会话执行，必须记录请求、响应、状态转换和脱敏证据。
3. **Mock/离线测试**：只能验证本仓库逻辑，不能证明 Muse 服务端行为。
4. **未确认**：缺少权威协议、授权环境或服务端实现证据。

`HTTP 200`、测试夹具、静态示例和本地 Chrome 行为均不视为真实功能验收。

## 3. 官方 Gadget SDK 审计

### 3.1 聊天订阅

`linux/src/musegadget/link_client.py:658-705` 的 `LinkSession.subscribe_chat()`：

- 使用 `POST /chat/subscribe`。
- 请求体为 `{}` 或 `{"session_id": session_id}`。
- 使用 `application/x-ndjson` 长连接。
- 单事件上限 256 KiB。
- `_chat_event()` 接受任意包含 `type=event` 的字典，不按事件名白名单过滤。

ESP32 源码 `esp32/components/muse_apps/muse_apps_chat.c:41-49` 记录事件信封：

```json
{"event":"NAME","payload":{},"seq":1,"type":"event"}
```

已确认的事件消费者包括：

- `agent.status`
- `task.status`
- `delta.message_start`
- `delta.text_append`
- `delta.message_done`
- `message.assistant`
- `message.user`
- `widget.state_updated`

### 3.2 审批信号

源码确认两类审批相邻信号：

1. `agent.status.payload.activity_code = "needs_approval"`
   - `esp32/components/muse/muse_state.h:123-136`
   - `esp32/components/muse/muse_chat_session.cpp:2647-2677`
   - 固件将其映射为审批 presence，只更新状态/界面。
2. `approvals.snapshot`
   - `esp32/components/muse_apps/muse_apps_chat.c:41-49` 明确称其为订阅开场事件，至少 17 KB。
   - `esp32/tests/apps_vm_chat_harness.c:139-156` 构造约 20 KB 的解析器夹具，包含 `approvals[].id/text/status/detail`。
   - 该夹具不是生产 schema 权威证据。
   - `muse_apps_chat.c:841-858` 的 Muse Apps 解析器跳过该事件，不提供审批操作。

语音通话中的 `async_handoffs_pending` 只表示等待新的调用方回合，不等于审批确认：

- `linux/src/musegadget/voice_call.py:640-661`
- `esp32/components/muse/muse_voice_call_core.c:658-666`

### 3.3 未找到的审批能力

在已审计 SDK 源码中未找到：

- 批准/拒绝 RPC 或 WebSocket 操作。
- 原生审批响应 token 或 verdict 字段。
- 审批过期、取消、解析事件的权威 schema。
- Linux SDK 中类型化的审批查询/提交方法。

因此，当前只能确认“可观察审批信号”，不能确认“可原生提交审批决定”。

### 3.4 文件与浏览器能力

已确认：

- Gadget/app → VM 可通过 `/fs/upload` 上传。
- VM → gadget/app 可通过 `/fs/raw/<path>` 按 Range 读取；这属于 Hatch 文件 API，不等于 Gadget SDK 暴露了同名 VM 文件读取能力。
- Linux SDK 的 `LinkSession.request()` 可发起通用请求，但没有类型化的 VM 文件读写 API。
- Linux SDK 的 `file.read` 是 **Muse 通过 `link.invoke` 读取 VPS/gadget 侧文件**；`file.write` 是 **Muse 通过 `link.invoke` 写入 VPS/gadget 侧文件**。不能把 `file.read` 理解为 VPS 按 VM 路径主动拉取文件。
- App 层对 `~/...` 和 `/NAME` 路径有权限检查；服务端 `/fs/read`、`/fs/write` 的实际 403 行为未实测。

`protocols/MIRROR.md` 是 Gadget LVGL 屏幕镜像，`protocols/VIDEO.md` 是手机相机到 Gadget 的流，均不是 Muse 云端浏览器。

### 3.5 MuseAI-Skills 云端浏览器证据

审计快照：`win4r/MuseAI-Skills`，HEAD `089cae286446f478eebc7ac1a55e535a271f00fe`。该快照是内部组件、二进制和文档的公开归档，不是统一开源许可证项目，也不是稳定公共 SDK。

静态证据确认 Muse 拥有独立的服务端浏览器：

- `home/hatch/docs/browser.md:3,33-51`：浏览器由 Muse 服务端持有，与设备 session/cookie 分离；验证码可暂停任务；下载进入 Muse workspace；实时观看和接管是客户端能力，并非所有客户端都提供。
- `opt/hatch/skills/muse_db/references/schema.md:2651-2708`：`runtime.browser_tasks` 包含 task、browser session、root session、agent、tab、screenshot、状态、broker instance 和 deadline 等字段。
- 快照中的浏览器工具和 broker 二进制字符串显示 `browser.spawn_task`、`browser.list_tasks`、`browser.peek_task`、`browser.steer_task`、`browser.transfer_task`、`browser.close_task`。
- Browser V2 的静态证据显示 `look` 可在 Muse VM 保存 PNG，`muse.browser_hand_off` 可通过 `screenshot_paths` 接收路径；2026-12-16 的真实 agent-facing `look` 成功观察页面，但未向 agent 返回 PNG 路径或字节，不能据此认定 SDK-first 回传可用。
- broker 暴露 `surface.capture`、`presentation_capture_start`、`presentation_capture_take`、`presentation_capture_refresh`、`presentation_capture_discard`、`leased_target_capture`、`leased_target_pdf` 等 capture 操作；响应字段包括 `png_base64`、`capture_meta`、`mime_type`、`width`、`height`、`redactions_present`、`observed_page`、`operation_id`、`multi_tab_available`、`sensitive_site_policy`、`admission_revision`、`deferred_boot`、`has_target`。

隔离边界同样明确：

- broker Unix socket 使用 `SO_PEERCRED`，要求精确 cgroup 身份和 `--allowed-peer-uid`；空允许列表 fail closed。
- runtime cell 没有 broker socket 路径；VPS 不能把本地端口转发或任意路径当作 broker 访问授权。
- CDP 方法和 targets 受 allowlist 与 task ownership 限制。
- 观看器证据支持 WebSocket/websockify 与 PNG/base64 截图；未找到云浏览器观看器使用 WebRTC 的证据。
- 以上均为静态证据，未证明 VPS 可直接调用 capture API，也未证明任何公开、稳定的直播/ takeover RPC。

可行性排序因此修正为：

1. **官方 Web 画面通道**：若经授权验证其来源、鉴权和暂停写锁，仍是最直接的实时路线。
2. **SDK-first 工件回传**：`browser look → VM PNG 路径 → Muse agent 读取 PNG → Muse 调用 gadget file.write → VPS inbox`。该路线符合 SDK 方向，但真实 `look` 未暴露 PNG 路径/字节，agent 明确报告无法调用 `file.write`；该路线当前为 `BLOCKED`，且需要额外 LLM/tool 中介。
3. **受支持 VM 内部 broker/capture 调用**：内部能力存在，但 VPS 不可直连 broker；必须由官方提供受支持的调用入口，不能自行放宽 peer/cgroup 限制。
4. **授权 CDP**：仅在 Muse 明确支持、端点私有且可绑定 task/browser 时考虑；当前没有可用授权入口。
5. **Muse 生成截图文件**：仅作为明确标注的降级工件，不得称为实时浏览器画面。

许可证边界：`README.en.md:516-520` 明确未授予仓库级统一开源许可。可以记录协议事实和独立安全实现，但不能把该归档的二进制或实质源码直接再分发到目标仓库。

## 4. Muse4AI 审计

审计基线：`fad7dcbce9d5af77608593b43964b1a676999d48`，产品版本 `2.1.0-beta.4`，Electron `45.6.1`。

### 4.1 Direct Channel 不是普通 HTTP 客户端

Muse4AI 的 Direct Channel 将浏览器页面中的 Muse 会话与以下协议层组合使用：

- Muse 网站 session/cookie 生命周期和固定代理。
- `wss://hatch.metaaivm.com/v1/noise`。
- `Noise_XX_25519_AESGCM_SHA256` 握手与加密传输。
- protobuf wire 编解码。
- 通过加密通道复用 HTTP-like stream，访问 `/chat/stream`、`/chat/subscribe`、`/chat/history`、`/api/session/list` 和 `/fs/*`。

核心证据：

- `desktop/src/shared/gateway/client.ts:5-52,298-377,412-583`
- `desktop/src/shared/gateway/noise.ts:1-204`
- `desktop/src/shared/gateway/proto.ts:1-105`
- `desktop/src/page/gatewayPage.ts:6-9,31-41,63-163`

页面桥接将 token、cookie 和密钥保留在隐藏的 `https://muse.ai/robots.txt` 页面闭包内，不向主进程返回凭据。Python 可以移植加密与 wire protocol，但难以无风险替代浏览器管理的会话、cookie、origin、随机数和流式行为。对现有 SDK-first 架构而言，直接复制该传输层复杂度高且缺乏必要性。

### 4.2 审批机制必须区分

| 机制 | 实际含义 | 证据 |
|---|---|---|
| Muse Direct Channel 鉴权 | 网站会话 + 每 VM gateway token | `gatewayPage.ts:31-41`；`client.ts:298-377` |
| 网站登录/验证码/checkpoint | 用户在可见 Muse 窗口人工完成 | `main/accounts.ts:412-505`；`renderer/screens/Accounts.tsx:312-447` |
| Muse4AI OAuth/MCP 配对 | 本地授权服务器 + 六位配对码 | `main/api/oauth/service.ts:32-35,206-256` |
| Muse4AI permissions | 本地 API scope：`read`、`generate`、`staff` | `shared/api/scope.ts:3-34` |
| Electron 浏览器能力 | 窗口、标签页、截图、弹窗和账号 session | `main/accounts.ts`；`main/extraPages.ts` |
| Sentinel/authd connector approval | 仅声明 service 常量，未找到实现或调用 | `client.ts:43-49` |

Muse4AI 仓库没有展示 OS-native 或 Muse 任务原生审批机制。六位 OAuth 配对码显示在 Muse4AI 桌面应用中，并输入其本地授权页，不能作为目标仓库的原生任务审批协议。

### 4.3 网站登录与验证码

未找到验证码破解或 checkpoint 绕过实现。参考项目采用人工接管：

- 可见 Muse 窗口处理密码、OTP 和验证。
- 应用检测登录完成。
- 不保存密码或确认码。
- checkpoint 要求用户手动完成。

`main/adapter/muse/httpProtocol.ts:36-62` 对异常、checkpoint、登录失败、配额和 HTTP 401/403 分类；连续两次 401/403 后才报告 `needs_login`。

### 4.4 浏览器、截图、直播与接管

以下能力依赖 Electron/Chromium：

- `main/accounts.ts:169-205`：每账号 `persist:acc-${accountId}` 分区，cookie 不跨账号复制，固定代理，拒绝权限请求和页面下载。
- `main/accounts.ts:530-546`：约每秒 `webContents.capturePage()`，最大宽度 960，JPEG quality 70，base64 data URL 驱动预览。
- `main/accounts.ts:555-628`：隐藏 `BrowserWindow` 加载 Muse 页面，复用账号 session 和代理。
- `main/extraPages.ts:29-35,160-299`：`window.open` 成为子弹窗或 `WebContentsView` 标签页。
- `shared/extraPages.ts:6-13,50-188`：最多 8 个标签页、4 个弹窗；URL 日志移除路径和查询。

可移植的是标签页顺序、弹窗决策、redaction、account lease 等编排规则；实际嵌入标签页、截图和直播需要 Chromium/Electron 或另一套浏览器自动化，均不符合本任务约束。

`main/coordinator.ts:2670-2718` 的接管协调使用 account lease：暂停新提交，同时让已接受的 HTTP 任务继续只读执行，结束接管后释放 lease 并复验 session。该编排思路可借鉴，但不能证明 Muse 云端浏览器已暂停写操作。

### 4.5 文件与可靠性

可借鉴的纯逻辑：

- VM 状态解释：`UNKNOWN` 应 connect-first，不能一律视为休眠；`DISABLED` 不唤醒。
- 事件/历史归一化：最终答案要求 `display_text_ready === true` 且消息终态；运行中的任务覆盖看似就绪的文本。
- 持久 send intent、history reconciliation、不盲目重发模糊提交。
- 有界上传/下载、精确字节校验和清理。
- 接管 lease 和脱敏原则。

相关文件：

- `shared/gateway/vmState.ts:6-23`
- `shared/gateway/events.ts`
- `main/execution.ts:180-211,282-379`
- `main/httpRunner.ts:83-227,330-395,732-748`
- `shared/gateway/upload.ts:1-119`
- `main/adapter/muse/httpChannel.ts:278-339`

### 4.6 目标仓库结论

目标仓库已采用不同的、较低风险的架构：

- Unix socket NDJSON 到 `musegadget`。
- 明确的 subscription gap 记录和指数退避。
- send once、acknowledge、stream、deliver、settle 生命周期。
- 重启恢复 open turns，不盲目重发未知提交。
- Playwright Chrome 仅用于登录/wake，不接触 Muse VM 浏览器。

因此应借鉴状态解释、事件解析、持久 reconciliation 和有界传输，不直接复制 Electron 会话层或加密传输。除非 SDK 无法满足具体需求，否则保留现有 `musegadget` 主通道。

### 4.7 许可证

- `LICENSE:1-21`：MIT，copyright `(c) 2026 Andrew Babo`。
- `desktop/LICENSES/muse2api.txt:1-54`：适配 MUSE2API 的 MIT 声明，涉及页面 selector、in-page script、附件匹配和上传/发送逻辑。
- `desktop/LICENSES/VibesAI-api.txt:1-37`：仅在实际移植 VibesAI 派生代码时相关。

复制或改编实质源码时必须保留适用 MIT 版权与许可声明；纯行为重实现也应避免无意识复制受保护表达。

## 5. 目标仓库接入审计

### 5.1 现有观察点

- `muse_delivery.py:206-254` 的 `TurnView.feed()` 只接受已知状态/消息事件，未知事件被丢弃。
- `ChatSubscription._dispatch()` 可将原始事件交给可选 `on_event`，但 Telegram 网关未使用。
- `muse_turn_driver.py:664-684` 的 `_is_settled()` 是统一生命周期门禁。
- `_deliver_ready()` 和 `_tail()` 当前只处理文本。
- `outbound_deliveries` 已支持 `payload_kind="file"`、媒体路径、回执和幂等键，可复用为截图投递账本。

最小安全接入点应在 `TurnView` 内完成事件归属归一化，再由 `TurnDriver` 调用可选审批/工件回调。直接监听原始事件容易重复实现 session/turn 归属逻辑，并产生跨回合误归因。

### 5.2 现有缺口

- Telegram `TelegramClient` 只有 JSON Bot API 调用，没有 multipart、`sendPhoto` 或 `sendDocument`。
- 审批请求、截图工件缺少独立持久状态。
- `/sleep` 与空闲看门狗没有显式 pending-approval 门禁。
- 微信 notifier 已有 `publish_file()`，但共享 driver 未调用；微信没有审批按钮能力。

### 5.3 生命周期约束

- `needs_approval` 当前被 `TurnView` 视为 busy，因此不会正常 settled。
- 但审批等待没有独立持久化、过期、恢复或睡眠门禁。
- 原生审批实现必须让决定提交路径绕过正在等待审批的 session lock，否则会死锁。
- 截图投递失败不应让 Muse 保持唤醒；只有截图获取/关联需要在 turn settled 前完成。

## 6. 能力矩阵

| 能力 | 源码证据 | 真实证据 | 当前结论 |
|---|---|---|---|
| 观察 Muse 文本/状态事件 | 有 | 基线回归使用 Mock | 可复用 |
| 观察 `needs_approval` | 有 | 本次未出现 pending 状态 | 可识别状态，不能代替审批请求 |
| 接收 `approvals.snapshot` | 有 | A1 `PASS` | 已捕获生产快照；`schema_version=1`，含 `pending_approvals` / `recent_approvals` |
| 提交原生 approve/deny | 未找到 | `BLOCKED` | 禁止实现猜测性提交 |
| 读取 VM 文件 | 有 `/fs/raw` 源码路径 | 无 | 需真实授权实验 |
| 上传 VM 文件 | 有 `/fs/upload` 源码路径 | 无 | 需真实授权实验 |
| Muse 云端浏览器任务/截图 | SDK 无公共接口；内部快照有 `look`、broker capture | 真实 `browser.browse` + `look` 成功；VPS 工件 `BLOCKED` | 内部能力存在，agent-facing `look` 未返回可回传 PNG |
| Muse 云端浏览器直播 | 内部观看器有 WebSocket/websockify 证据 | `UNTESTED` | 客户端能力，不是已验证公共 SDK API |
| 手动接管 | 文档确认部分客户端支持，暂停写锁协议未确认 | `UNTESTED` | 未确认暂停与独占写锁前禁止实现 |
| Telegram 图片/文件发送 | 当前缺失 | 无 | 可独立实现，但需与工件来源门禁绑定 |
| 微信审批/截图 | 当前缺失 | 无 | 渠道中立接口预留，不默认自动批准 |

## 7. 技术路线结论

在真实协议证据补齐前，采用“双门禁、窄接口、默认关闭”的路线：

1. 保留 Gadget SDK 作为主任务通道，保留 SDK-first Web Wake 和现有休眠机制。
2. 审批模块只消费已核验事件，不将 Telegram 回综合成为原生审批。
3. 浏览器模块只接受 Muse 云端工件，不读取事件中的任意本地路径，不启动替代浏览器。
4. 共享核心只增加可选、渠道中立的审批/工件回调；Telegram 与微信独立渲染。
5. 审批决定必须单次消费、明确区分 accepted/rejected/unknown，unknown 不自动重放。
6. 截图必须绑定账号、turn、session、原生 artifact ID、SHA-256、MIME 和大小，并私有落盘。
7. 真实 A1–A9、B1–B9、C1–C5、D1–D5 未执行前，不宣称功能交付。

## 8. 独立安全审计结论

Agent F 确认四项 P1：

1. 旧审批 outbox 按 callback query ID 幂等，同一审批的两次真实点击可产生两次 Muse 提交。
2. 旧审批回调未校验已签发记录、账号/卡片绑定、TTL 和消费状态。
3. Telegram ACL 跨账号全局共享，不是 per-account 授权隔离。
4. Telegram/微信 wake、sleep 和 session 锁缺少跨进程协调。

本分支已修复第 1 项：`TaskStore.note_callback()` 在写事务内按 `(account, approval_id)` 收敛，并新增并发、重复点击和冲突 verdict 回归测试。该修复不改变“合成聊天回执”性质，也不构成原生审批。

其余风险和完整门禁见 `docs/MUSE_REMOTE_CONTROL_SECURITY_REVIEW.md`。

## 9. 真实实验记录与剩余阻塞

2026-12-16，用户明确授权使用家服已配对的“多吉咖啡”账号。实验使用独立 UUIDv5 侧会话，未修改配置、未重启 Telegram Gateway、未调用 OCI API，结束后 `musegadget@duoji.service` 恢复为 `inactive`，无 Web Wake Chrome 残留。

- 非 UUID 侧会话 ID 被服务端 `/chat/subscribe` 拒绝为 HTTP 400；UUIDv5 侧会话可先由发送创建，再成功订阅。该行为与现有 Gateway 的 `make_session_id()` 一致。
- SDK 首次连接持续返回 HTTP 502；调用现有 Web Wake 兜底返回 `done` 后，SDK 在约 24 秒内报告 `muse_name=多吉咖啡`。
- 订阅真实捕获 `approvals.snapshot`：`schema_version=1`，包含 `pending_approvals`、`recent_approvals`；本次 `pending_approvals` 为空。A1 因此为 `PASS`，但不证明存在决定提交接口。
- 真实 `browser.browse` 打开 `https://example.com/`，`look` 返回 1920×959 的 “Example Domain” 观察结果；agent 未获得 PNG 路径/字节，未调用 `file.write`，VPS 没有生成截图工件。B2/B4 因此仍为 `BLOCKED`。
- `delta.presentation` 真实事件包含 browser task 卡片元数据，但不包含 PNG/base64 帧字段；不能把它当作截图传输。
- 原始审批快照含历史支付展示元数据。实验产物已替换为仅含字段结构的脱敏证据，后续实现不得记录原始审批 payload。

剩余阻塞：

- 未找到 approve/deny 的官方操作路径、鉴权、响应与确认语义，A2–A9 保持 `BLOCKED`。
- 未获得 VPS-facing screenshot/capture 传输，B1–B9 保持 `BLOCKED`，不进入 C/D 组实现。
- 未执行登录、验证码处理、购买或任何审批决定。
