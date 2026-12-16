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
- `context_store.py`：按账号/用户持久化 context token，记录刷新时间和失效状态。
- `security.py`：HTTPS/主机/IP/端口/重定向校验、日志脱敏、原子凭据写入。
- `models.py`：协议 DTO 与渠道模型映射。
- `tests/`：离线协议、状态机、安全和故障注入测试。

协议基线为官方稳定版 `2.4.10`，选择性吸收 beta 的入站 journal 设计。媒体 AES/CDN 在文本闭环后实现，默认限制 20 MiB、24 小时清理，并与 Telegram File Inbox 策略对齐。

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
- `outbound_deliveries`：跨渠道投递、幂等键、状态、错误与补发。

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

渠道可映射到同一 Muse socket/systemd unit。唤醒与休眠按底层 Muse 账号聚合：

- 任一线程有任务时不休眠。
- 唤醒锁和 Web Wake 按 Muse 账号共享，避免双渠道同时唤醒。
- 订阅按 session 隔离；不同渠道默认不共享 session。
- 同一 session 的 turn 串行，避免回复串线。

## 实施顺序

1. P1：微信文本入站 → 共享 turn → Muse → 微信回复；Telegram 不变。
2. P2：提取渠道模型与账本，双渠道同时运行，验证隔离。
3. P3：媒体、会话命令、typing、主动推送与降级。
4. P4：Linux 故障注入、安全审计、回归与资源测试。
5. P5：systemd、配置、升级/回滚与发布。
