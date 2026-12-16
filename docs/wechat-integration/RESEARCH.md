# 源码研究与技术路线

更新时间：2026-12-16

## 结论

默认技术路线确定为：**使用 Python 实现腾讯 iLink Bot API 的独立通道适配层，不部署 OpenClaw，不引入 GUI、Electron、Windows VM、桌面自动化或 DLL Hook。**

协议移植基准选择腾讯官方 `@tencent-weixin/openclaw-weixin` 稳定版 `2.4.10`（MIT），选择性吸收 beta 的入站 journal 等可靠性修复。`wechat-ilink-demo` 仅作最小骨架对照；`wx-cli` 仅作协议与业务边界参考。两者均缺少明确 LICENSE，不直接复制代码。

## 参考项目核验

| 项目 | 核验版本/提交 | 许可证 | 维护与适用性 |
|---|---|---|---|
| Tencent `openclaw-weixin` | npm `2.4.10`；仓库 main `ffc7ae1686e84da944579af37f4fbef522183688`；beta `3.0.0-beta-1` | MIT | 官方首要参考；稳定版发布于 2026-10-11，beta 发布于 2026-11-20 |
| `x1ah/wechat-ilink-demo` | `248efbee46be7efe3c3890279d22ea2c0a59907a` | 无 LICENSE，README 自称 MIT | 仅最小 Node 骨架；登录与协议实现已落后于官方 |
| `riverfjs/wx-cli` | `dc4397ff54bfc447e3ab0ea5d937ece3a5fdd38c` | 无 LICENSE，README 自称 MIT | Go iLink CLI + Claude Code 适配层；2026-05 后停滞，无测试/CI |
| `wechaty/wechaty` | `1e5a600621ef29fb0de7f3d12472c313e86e69b7` | Apache-2.0 | 维护活跃，但核心不含真实微信协议，依赖外部 puppet；抽象过重 |
| `cluic/wxauto` | `05e5a52379c99f401dc512acfdd811b3d701da8b` | Apache-2.0，但 README 禁止生产/商业用途 | Windows UIAutomation，依赖交互式桌面，不符合约束 |
| `lich0821/WeChatFerry` | `0f5c60a034fcac234cabd000b49c9200defa7f7d` | MIT，但部分 README 又限制商业用途 | Windows DLL 注入/逆向 Hook，明确排除 |
| `wong2/weixin-agent-sdk` | `25ebdf2782991eef792e608f9effcb9cf524089b` | MIT | 官方插件社区衍生版，可作二手对照；不能替代官方核验 |
| `SkywalkerSpace/weixin-ClawBot-API` | `44cfce6d160818653ae6cb4026cc4c73f8e5fb21` | 无 LICENSE | 旧 GET 二维码与 `1.0.2` 协议，不建议作为基础 |

本地取证目录位于工作区父目录 `research/`，已排除在 Git 之外。

## 官方协议源码确认

### 登录与凭据

关键源码：`src/auth/login-qr.ts`、`src/auth/accounts.ts`。

- 登录主机固定为 `https://ilinkai.weixin.qq.com`，默认 `bot_type=3`。
- POST `ilink/bot/get_bot_qrcode`，请求体包含 `local_token_list`。
- GET `ilink/bot/get_qrcode_status`，35 秒长轮询；支持 PIN 输入。
- 状态包括 `wait`、`scaned`、`confirmed`、`expired`、`need_verifycode`、`verify_code_blocked`、`scaned_but_redirect`、`binded_redirect`。
- `confirmed` 返回 `bot_token`、`ilink_bot_id`、`baseurl`、`ilink_user_id`。
- 凭据按账号写入 JSON，文件权限 `0600`。

官方实现对 `redirect_host` 缺少严格主机白名单校验，Python 实现必须补齐。

### 公共请求与长轮询

关键源码：`src/api/api.ts`、`src/monitor/monitor.ts`、`src/storage/sync-buf.ts`。

- 公共头：`AuthorizationType: ilink_bot_token`、`iLink-App-Id: bot`、`iLink-App-ClientVersion`、`X-WECHAT-UIN`、`Authorization: Bearer <token>`。
- `channel_version` 来自包版本；`bot_agent` 默认 `OpenClaw`，仅用于观测。
- POST `ilink/bot/getupdates`，请求体为 `{ get_updates_buf, base_info }`。
- 响应包含 `ret`、`errcode`、`errmsg`、`msgs`、`get_updates_buf`、`longpolling_timeout_ms`。
- 默认长轮询 35 秒；普通错误 2 秒重试，连续 3 次后退避至 30 秒。
- 游标按账号持久化；beta 的 `InboundJournal` 将 cursor、原始消息和 `pending/processing/interrupted` 状态原子落盘，避免 cursor 先推进导致崩溃丢消息。

### context token 与主动发送

关键源码：`src/messaging/inbound.ts`、`src/messaging/send.ts`。

- context token 按 `accountId:userId` 保存到内存与 `context-tokens.json`。
- 入站消息携带的 token 必须原样回显到出站消息。
- 稳定版没有 TTL、刷新或过期检测；beta 增加 miss 时从磁盘重载，但源码注释仍指出多进程场景可能失效。
- 出站文本骨架包含 `from_user_id`、`to_user_id`、`client_id`、`message_type=2`、`message_state=2`、`item_list`、`context_token`、`run_id`。
- 文本 item `type=1`，图片/语音/文件/视频为 `2/3/4/5`；文本上限 4000。
- `ret=-14` 在官方稳定版中暂停账号 1 小时后继续使用旧 token；没有自动刷新或重新扫码。不能把它描述为已解决的会话恢复。

### 媒体与 CDN

关键源码：`src/cdn/upload.ts`、`src/cdn/cdn-upload.ts`、`src/cdn/pic-decrypt.ts`、`src/cdn/aes-ecb.ts`、`src/media/media-download.ts`。

- 上传生成 16 字节 `filekey` 与 AES key，计算明文 MD5、原始大小和填充后大小。
- 媒体使用 AES-128-ECB + PKCS#7 加密。
- 上传内容类型 `application/octet-stream`，要求 HTTP 200 且响应头 `x-encrypted-param` 非空。
- 下载优先 `full_url`，否则使用服务端 CDN 基地址与 `encrypted_query_param`。
- 图片可在无 key 时尝试明文下载；语音、文件、视频缺 key 时跳过。
- 当前官方出站发送器实现图片、视频、文件；语音类型已定义但未实现发送。
- 官方实现对 `full_url`、`upload_full_url`、`mediaUrl` 缺少完整 SSRF/重定向防护，Python 实现必须增加 HTTPS、主机白名单、端口、内网地址和重定向校验。

### 白名单与边界

- 官方插件为 direct-only，不提供群聊策略。
- 稳定版依赖 OpenClaw `allowFrom`/pairing；无配置时回退到扫码账号 `userId`。
- beta 改为 owner-only：仅允许与扫码账号相同的发送者。
- 本项目应采用更严格的默认策略：扫码返回的 `ilink_user_id` 自动成为唯一 owner；非 owner 不唤醒、不回复、不记正文。

## 轻量实现与业务参考

### `wechat-ilink-demo`

`bot.mjs` 仅实现最小二维码登录、长轮询、文本发送、typing 和简单命令。没有媒体下载/上传、AES、现代 PIN/redirect 状态机、context token 持久化、消息 ID 去重或持久任务恢复。README 宣称的媒体与语音能力不能视为该 demo 的已实现能力。

### `wx-cli`

- Go 核心提供 iLink CLI 和多 profile 凭据管理。
- 自动回复层硬编码 `claude --print`、`--session-id/--resume`、`~/.claude/projects` 和 `bypassPermissions`，不能直接切换到 Muse。
- 个人入站先保存游标再处理消息，崩溃可能跳过未处理消息。
- 个人入站没有持久消息 ID 去重；webhook 的去重仅内存 30 秒。
- 无持久任务队列、崩溃恢复、systemd、健康检查或指数退避。
- 媒体全量读入内存，直接使用服务端文件名，存在路径穿越风险。

可借鉴：profile 隔离、JSON Lines 进程边界、token 仅由发送 helper 持有。不可借鉴：Claude 守护层、游标先推进、无锁并发、`bypassPermissions`。

## 技术路线决策

1. 新增独立 Python iLink 客户端，按登录、API、长轮询、context store、发送、媒体分层。
2. 以官方稳定版协议字段为基线，不复制 OpenClaw 生命周期、routing、session 或 hook。
3. 接受明确的 Python 依赖候选 `httpx`/`aiohttp` 与 `cryptography`；具体选型在现有网关并发模型中确定。
4. 入站必须先持久化 journal/队列，再确认 cursor；复用现有 SQLite turn 账本与 at-least-once 恢复。
5. context token 增加持久化、年龄观测、失效队列和“用户下一条消息刷新后补发”；不宣称已知真实 TTL。
6. 媒体默认限制大小、类型、TTL 和磁盘总量；所有远端 URL 强制安全校验，禁止自动跟随 HTTP 重定向。
7. 保留官方 MIT 版权与许可声明；不复制无 LICENSE 项目代码。

## 尚需真实账号验证

- ClawBot 开通资格与扫码/PIN/redirect 状态。
- `channel_version` 的服务端接受范围。
- context token 实际寿命、主动发送窗口与频率限制。
- `ret:0` 是否等于真实投递，以及 `-2/-14` 的精确恢复语义。
- 图片、文件、视频的上传/下载大小、格式、加密和 TTL。
- 语音入站处理与降级文案；语音发送不在当前范围。
- 单账号多 poller 并发、登录过期和风控表现。

## 来源

- https://github.com/Tencent/openclaw-weixin
- https://www.npmjs.com/package/@tencent-weixin/openclaw-weixin
- https://github.com/x1ah/wechat-ilink-demo
- https://github.com/riverfjs/wx-cli
- https://github.com/wechaty/wechaty
- https://github.com/cluic/wxauto
- https://github.com/lich0821/WeChatFerry
- https://github.com/wong2/weixin-agent-sdk
- https://github.com/SkywalkerSpace/weixin-ClawBot-API
