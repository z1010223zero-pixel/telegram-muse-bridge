# 多渠道架构

更新时间：2026-12-16

## 目标与边界

在现有 Mode 2 网关上增加微信渠道，同时保持 Telegram 行为不变。Muse 执行、官方 Gadget SDK、SDK-first/Web Wake、turn driver、订阅与恢复逻辑保持复用；渠道层只负责协议翻译、授权、渲染和投递。

首版不改造 Mode 1 Hook 桥，不部署 OpenClaw，不引入 GUI/Electron/Windows VM/桌面 Hook。

## 进程边界

Telegram 与微信使用独立 systemd unit 和进程，避免微信协议异常或停止影响 Telegram 生产链路。两个进程共享：

- 同一 SQLite turn/delivery 账本；
- 同一 Muse account 的 socket、systemd unit 与 SDK-first/Web Wake 配置；
- `TurnDriver`、`TaskStore`、`SubscriptionHub` 和 `TurnView` 等核心组件。

微信进程不读取 Telegram bot token。微信会话默认按渠道隔离；跨进程共享同一 Muse session 前必须增加显式绑定和跨进程锁。首版通过共享账本的 open-turn 计数避免 Telegram 空闲休眠误停正在执行的微信任务。

## 分层

```text
Telegram Bot API             WeChat iLink Bot API
        │                            │
TelegramAdapter              WeChatAdapter
        │                            │
        └────────────┬───────────────┘
                     │
          Unified Channel Models
                     │
       Existing Gateway + TurnDriver
                     │
       TaskStore / SQLite Ledger
                     │
          Muse Gateway / Gadget SDK
          SDK-first + Web Wake fallback
```

## 渠道中立模型

新增 `gadget-gateway/channel_models.py`：

- `ChannelIdentity`：`channel`、`account`、`external_user_id`、`external_chat_id`。
- `IncomingMessage`：渠道事件 ID、消息 ID、发送者、文本、附件、回复/线程、原始元数据。
- `OutgoingMessage`：目的地、幂等键、文本/附件、状态消息引用。
- `Attachment`：类型、MIME、大小、安全本地路径或协议元数据。
- `ConversationContext`：渠道、会话键、Muse session、授权策略。
- `DeliveryResult`：`delivered`、`rejected`、`uncertain`、`pending_refresh`。
- `MessageReceipt`：渠道回执、远端消息 ID、时间、错误码。
- `ChannelCapabilities`：编辑、按钮、Markdown、群聊、主动推送、媒体、typing。

能力差异必须显式声明，不能假设微信支持 Telegram 的 inline keyboard、消息编辑、forum topic 或群聊。

## 微信协议层

新增 `wechat-bridge/`：

- `ilink_client.py`：二维码登录状态机、公共请求头、长轮询、文本发送、typing、错误分类。
- `context_store.py`：按账号/用户持久化 context token，记录失效状态；未假设 TTL。
- `security.py`：HTTPS/主机/IP/端口/重定向校验、日志脱敏、原子凭据写入。
- `models.py`：协议 DTO 与渠道模型映射。
- `media.py`：图片/视频/文件 AES-128-ECB、CDN 上传下载、大小限制与安全本地路径。
- `notifier.py`：持久文本/文件出站、回执、刷新补发和恢复扫描。
- `service.py`：入站 journal、burst merge、授权、会话命令、任务调度与恢复。
- `login.py`：QR/PIN/redirect 登录 CLI。
- `tests/`：离线协议、状态机、媒体、安全和故障注入测试。

协议基线为官方稳定版 `2.4.10`，选择性吸收 beta 的入站 journal 设计。媒体默认限制 20 MiB、24 小时清理，并与 Telegram File Inbox 策略对齐。语音下载和语音发送明确不支持。

## 入站可靠性

微信入站顺序固定为：

1. 校验账号与发送者授权；未授权者不下载媒体、不唤醒、不回复。
2. 将原始消息与 cursor 原子写入 journal/`inbound_events`。
3. 以 `(channel, account, external_event_id)` 持久去重。
4. 短窗口合并同一用户连发消息，避免重复唤醒。
5. 创建共享 turn，确认入站事件已持久化。
6. 唤醒 Muse、提交任务、异步订阅回复。
7. 回复通过渠道 notifier 投递并写入 `outbound_deliveries`。

cursor 只能在消息持久化后推进；进程崩溃后从 journal 恢复，不依赖服务端重投。

## 会话与隔离

- Telegram 保持现有 UUIDv5 会话规则和主聊天行为。
- 微信默认使用按渠道隔离的 side session；不默认共享 Telegram main session。
- 同一 Muse 账号可被多渠道映射，但会话锁必须按 `muse account + session` 串行。
- 跨渠道共享会话必须显式绑定身份并授权；首版不自动绑定。
- 微信 `/main` 不与 Telegram 共享 main session；需显式绑定能力后再开放，否则返回不支持说明。

## SQLite 兼容迁移

现有 `turns` 保留 Telegram 投影字段，新增：

- `channel TEXT NOT NULL DEFAULT 'telegram'`
- `external_chat_id TEXT`
- `external_message_id TEXT`

新增表：

- `schema_migrations`：迁移版本与校验和。
- `inbound_events`：渠道事件 journal、cursor、状态与去重。
- `outbound_deliveries`：跨渠道投递、幂等键、状态、错误、文本/文件 payload 与补发。
- `channel_turn_replies`：微信 reply 与已发送前缀。
- `channel_delivered_messages`：按渠道隔离的 Muse message ID 投递记录。

当前 schema 版本为 3。v2 数据库加性迁移到 v3，旧行默认 `channel='telegram'`。

迁移必须：

- 使用显式事务和 `PRAGMA user_version`。
- 旧行回填 `channel='telegram'`。
- 保留旧主键和旧查询路径。
- 迁移前备份；回滚版本可忽略新表/新列。
- 不对历史重复数据直接新建唯一索引。

## 出站状态机

- `delivered`：渠道确认接受。
- `rejected`：服务端明确拒绝，进入死信，不自动重试。
- `uncertain`：传输结果不明，暂停自动重试，等待人工或安全补偿。
- `pending_refresh`：context token 失效，等待用户下一条入站刷新后补发。

长文本复用代码围栏感知分片；每段有幂等键。微信不支持编辑时，状态消息采用节流的新消息，不伪装 Telegram 编辑能力。

## 共享 Muse 运行时

渠道可映射到同一 Muse socket/systemd unit。当前实现：

- Telegram idle watchdog 使用跨渠道 open-turn 计数，避免微信任务执行期间误休眠。
- 微信 `/sleep` 不直接停机，避免影响 Telegram。
- 订阅按 session 隔离；不同渠道默认不共享 session。
- 微信进程内同一 session 的 turn 串行。

尚未实现跨进程共享 session 锁、共享唤醒锁和 Web Wake 聚合。因此当前安全边界是不同渠道使用不同 session；同一渠道双进程或显式共享 session 不属于已交付能力。

## 主聊天文件转发边界

官方 Muse Gadget SDK 当前只确认 `delta.text_append`、`delta.message_done` 和 `message.assistant` 的文本字段，未找到可验证的结构化附件/文件传输事件。因此“主聊天生成文件后自动投递到当前 Telegram 会话”尚未实现。

桥接层不会从回复文本猜测文件路径，也不会读取任意宿主机路径。需要官方附件 schema 或明确授权的文件传输接口后才能实现；当前仅支持用户主动上传附件到私有 inbox，以及已验证本地路径的微信文件出站 API。

## 实施顺序

1. P1：微信文本入站 → 共享 turn → Muse → 微信回复；Telegram 不变。
2. P2：提取渠道模型与账本，双渠道同时运行，验证隔离。
3. P3：媒体、会话命令、typing、主动推送与降级。
4. P4：Linux 故障注入、安全审计、回归与资源测试。
5. P5：systemd、配置、升级/回滚与发布。
