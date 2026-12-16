# Muse 云端浏览器架构

更新时间：2026-12-16
状态：研究与协议门禁阶段；真实实验确认 agent-facing `browser.browse` + `look` 可观察 Muse 云端页面，但未获得可回传 PNG，VPS-facing 截图传输仍阻塞，功能默认关闭。

## 1. 目标

让 Telegram 用户看到 Muse 实际使用的云端浏览器画面，并在安全条件满足时进行短时直播预览和人工接管。

本架构只允许以下来源：

1. 官方 Muse 云端浏览器截图/直播接口。
2. 官方 Web 浏览器画面通道。
3. 经授权验证的 CDP 通道。
4. 受支持的 VM 内部浏览器截图接口。
5. Gadget SDK/文件返回路径。
6. 明确标注为降级方案的 Muse 生成截图文件。

禁止用本地 Chrome 页面、Gadget 屏幕镜像、手机相机视频或 Muse4AI Electron 窗口冒充 Muse 云端浏览器。

## 2. 已确认与未确认

已确认：

- SDK 存在 VM 文件上传 `/fs/upload` 和 Hatch 文件读取 `/fs/raw/<path>`。
- Linux Gadget SDK 的 `file.read` 是 Muse 读取 VPS/gadget 文件，`file.write` 是 Muse 写入 VPS/gadget 文件；不存在按 VM 路径主动拉取文件的类型化 SDK API。
- MuseAI-Skills 快照确认服务端浏览器任务模型、Browser V2 `look` 生成 VM PNG、`screenshot_paths` handoff，以及 broker capture 操作和 PNG/base64 响应字段。
- 2026-12-16 真实 `browser.browse` + `look` 成功观察 `https://example.com/`（1920×959），但 agent 未获得 PNG 路径/字节，未调用 `file.write`，VPS 没有截图工件。
- 真实 `delta.presentation` 仅包含 browser task 卡片元数据，不包含 PNG/base64 帧字段。
- broker socket 通过 `SO_PEERCRED`、精确 cgroup 和 `--allowed-peer-uid` 隔离；空允许列表拒绝访问，runtime cell 没有 broker socket 路径。
- 观看器静态证据支持 WebSocket/websockify，未找到 WebRTC 证据。
- `protocols/MIRROR.md` 是 Gadget LVGL 屏幕镜像。
- `protocols/VIDEO.md` 是手机相机到 Gadget 的 H.264/VP8 流。
- 目标仓库 Chrome Profile 只用于 Muse 登录和 Web Wake。
- Muse4AI 的截图、标签页、弹窗和直播依赖 Electron/Chromium。

未确认：

- agent-facing `look` 返回的 PNG 路径/字节，以及 SDK-first `file.write` 回传链路。
- VPS 可调用 Muse 云端浏览器 capture 的官方接口、鉴权和响应传输。
- 截图与账号、VM、task、session、browser tab 的权威绑定字段。
- 登录页、验证码页和授权弹窗是否可截图及其脱敏要求。
- Muse 暂停时是否关闭所有写入口。
- 是否存在官方人工接管或写锁协议。

因此 B1–B9 真实实验保持 `BLOCKED`，C/D 组不进入实现。真实 `look` 已证明内部观察能力存在，但不能证明 VPS 已获得截图工件或调用授权。

## 3. 路由优先级

### 路线 1：官方 Muse 云端浏览器接口

优先核验：

- 截图方法、请求体、鉴权和响应类型。
- browser/task/session 绑定。
- 直播帧订阅、背压、分辨率、帧率和终止语义。
- 临时凭据生命周期。
- 服务端是否保证暂停期间无并发写入。

只有真实抓包或官方源码证明可用时才启用。

### 路线 2：官方 Web 画面通道

允许使用经授权、符合权限要求的 Web 通信机制。必须验证：

- 画面来自 Muse VM，而不是本地浏览器。
- 账号和 VM 绑定。
- 不暴露长期 Cookie/Token。
- 不依赖未授权逆向或绕过权限。

### 路线 3：受支持的 VM 内部 broker/capture

内部 capture 能力已经存在，但 broker 不是 VPS 可直接访问的网络服务：

- Unix socket 以 `SO_PEERCRED` 校验 peer，要求精确 cgroup 与允许 UID。
- 空 `--allowed-peer-uid` 列表必须保持 fail closed。
- runtime cell 没有 broker socket 路径，CDP methods/targets 受 allowlist 和 task ownership 限制。
- 不得通过放宽 peer 检查、挂载 broker socket 或开放公网端口来“打通”链路。

只有官方提供受支持的 VM 内调用入口并完成授权实验后才可启用。

### 路线 4：授权 CDP

仅在用户明确授权且 Muse 支持时使用。必须满足：

- CDP 端点不可公网访问。
- 短生命周期凭据。
- account/task/browser 绑定。
- 只允许截图和明确批准的输入操作。
- 不开放任意页面导航、文件读取或调试求值。

当前没有已验证的 VPS-facing CDP 入口。

### 路线 5：SDK/文件返回路径

若 Muse agent 通过 Browser V2 `look` 在 VM 内生成截图，理论链路为：

1. `browser look` 返回 VM PNG 路径。
2. Muse agent 读取该 PNG。
3. Muse 通过 Gadget SDK `file.write` 将 PNG 写入 VPS/gadget inbox。
4. Gateway 校验已登记的文件身份、归属、大小和 MIME 后接收。

`file.write` 的方向是 Muse → gadget/VPS；不能把 SDK `file.read` 当作 VPS 读取 VM 文件的 API。2026-12-16 真实实验中，agent 报告 `look` 只返回截图引用和观察结果，没有 PNG 文件、路径、字节数或 SHA-256，因此该链路在当前工具暴露下为 `BLOCKED`；不得用本地 Chrome 或伪造工件补齐。

### 路线 6：Muse 生成截图文件

仅作为明确标注的降级方案，例如“任务生成的截图文件”，不得标注为“实时浏览器画面”。

## 4. 工件模型

`muse_artifacts.py` 职责：

- 接收已核验的 Muse artifact 事件或 SDK 文件句柄。
- 绑定 `account`、`channel`、`turn_id`、`session_id`、`native_artifact_id`。
- 计算 SHA-256。
- 校验 PNG/JPEG magic bytes，不只信任扩展名。
- 限制字节数、尺寸、解码时间和像素数。
- 原子写入私有 per-account 目录。
- 记录获取、投递、过期和清理状态。

建议 schema v4 `artifacts` 字段：

- `account`、`channel`、`turn_id`、`session_id`
- `native_artifact_id`、`event_seq`
- `kind`、`private_path`、`sha256`、`mime`、`byte_size`
- `width`、`height`
- `ingest_state`、`created_at`、`expires_at`
- `last_error`

唯一约束建议：`(account, native_artifact_id)`。

## 5. 安全约束

- 仅允许官方 Muse host 或已固定 DNS 的授权端点。
- 仅 HTTPS；拒绝重定向或逐跳重新校验。
- 拒绝私网、环回、链路本地、组播和云元数据地址，除非明确授权的 VM 内端点。
- 流式计数，限制总大小、总时限、空闲时限和磁盘配额。
- 不接受 `file://`、任意绝对路径、路径穿越或符号链接。
- 截图可能包含 Cookie 页面、Token、二维码、隐私数据；日志只记录 ID、哈希和大小。
- 工件目录 `0700`、文件 `0600`，Linux 部署验证最终权限。
- 不在公开日志、Git 或文档中提交真实敏感截图。

## 6. Telegram 投递

目标仓库当前 Telegram client 只有 JSON Bot API，需要增加：

- multipart 上传。
- `sendPhoto`。
- `sendDocument`。
- chat/thread/reply 锚点保留。
- 429 与现有退避机制复用。

投递流程：

1. 工件获取并私有落盘。
2. 在 `outbound_deliveries` 写入持久 intent。
3. 上传到 Telegram。
4. 记录明确回执；未知结果不盲目自动重试。
5. 过期后清理私有文件和账本引用。

规则：

- 只投递给 originating turn 的 channel/chat/thread。
- 不向所有渠道广播截图。
- 投递失败不让 Muse 保持唤醒。
- 迟到工件通过账本独立恢复，不依赖 open-turn。

## 7. 实时预览

核心截图真实验证前不实现。启用后必须满足：

- 短生命周期凭据，绑定账号、task 和 browser。
- 显式用户启动，最长持续时间。
- 自适应分辨率/帧率，默认低帧率。
- 有界队列，丢弃旧帧而不是无限积压。
- 用户停止、任务结束、超时或异常时立即释放资源。
- 不开放公网 CDP/VNC/WebSocket。
- 预览不改变 Muse 任务状态，不触发出行输入。

建议默认值：

- 最大持续时间：5 分钟。
- 最大帧率：1–2 fps。
- 最大宽度：960 px。
- 最大并发预览：每账号 1。
- 空闲超时：30 秒。

以上为安全默认草案，真实测量后调整。

## 8. 人工接管

硬门禁：

1. 必须有真实证据证明 Muse 已暂停。
2. 必须证明暂停期间 Muse 不会执行写操作。
3. 必须存在账号级独占 lease。
4. 必须限制允许的输入和目标页面。
5. 用户结束或超时后释放 lease，并复验 session/task 状态。

未满足第 1–2 项前禁止实现。不能仅凭 `needs_approval`、`needs_review`、页面不可见或客户端 spinner 停止就认定 Muse 已暂停。

禁止：

- 自动填写或提交登录凭据。
- 破解验证码。
- 绕过权限确认。
- 在 Muse 仍运行时与 AI 并发操作同一浏览器。
- 将接管窗口开放给未授权用户。

## 9. 生命周期与休眠

- `/screen` 默认不唤醒睡眠 VM。
- 截图命令不中断正在执行的任务。
- 已唤醒任务中的截图按需获取，不增加周期轮询。
- 预览和 takeover 必须显式计时，不能作为保活机制。
- 任务 settled 后只允许有界工件补投，不保持 Muse 唤醒。
- 睡眠前检查活跃预览/takeover lease。

## 10. 测试门禁

离线测试：

- artifact 归属和跨渠道隔离。
- MIME/magic/size/像素校验。
- SSRF、重定向、DNS rebinding、路径穿越、符号链接。
- Telegram multipart、429、超时和未知回执。
- 私有文件权限、原子写、配额和清理。
- 预览队列有界、超时释放和 lease 互斥。

真实验收：

- B1–B9 记录真实截图来源、账号/VM/task 绑定和 Telegram 接收证据。
- C1–C5 验证预览资源、凭据、帧率和终止。
- D1–D5 验证暂停写锁、独占接管和恢复。
- 本地 Chrome、Mock、HTTP 200 和静态源码不计入验收。

## 11. 当前实现状态

尚未实现截图、预览或接管代码。真实实验已确认内部 `look` 可观察云端页面，但未验证 agent-facing PNG 导出或授权 VPS-facing 传输；当前不启动替代浏览器，不读取任意路径，不把本地 Chrome、Gadget 镜像、手机视频或 Muse4AI Electron 画面作为 Muse 云端浏览器证据。
