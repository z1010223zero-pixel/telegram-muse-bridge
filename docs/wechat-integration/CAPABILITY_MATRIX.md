# 渠道能力矩阵

更新时间：2026-12-16

“已实现”表示代码和离线测试存在，不代表真实账号验收通过。

| 能力 | Telegram | 微信 iLink | 状态/约束 |
|---|---|---|---|
| 私聊文本 | 支持 | 支持 | 已实现，真实账号待验 |
| 群聊 | mention/reply/ambient | 不支持 | 不猜测群聊协议 |
| Markdown | HTML + 纯文本降级 | 纯文本 | 不发送 Telegram HTML |
| 长文本 | 代码围栏感知分片 | 3500 字符分片 | 已实现，按段幂等 |
| 消息编辑 | 状态草稿编辑 | 不支持 | 状态使用独立消息 |
| Inline Keyboard | 审批回调 | 不支持 | 不提供微信审批按钮 |
| 图片/文件/视频入站 | 20 MiB inbox | 私有 inbox | 已实现，真实 CDN 待验 |
| 文件出站 | 支持 | 上传后结构化发送 | API 已实现，真实账号待验 |
| 语音入站 | 附件 | 明确拒绝 | 发送降级通知 |
| 语音发送 | 支持 | 不支持 | 不实现 |
| 视频 | 附件 | 下载/发送 | 已实现，真实限制待验 |
| Typing | 支持 | best effort | 失败不阻断任务 |
| 主动推送 | 支持 | 依赖 context token | 失效进入 `pending_refresh` |
| 定时任务 | 现有能力 | 依赖主动推送 | token 未刷新时保留 payload |
| 会话命令 | `/new /sessions /use /rename` | 同命令 | event ID 幂等，100 会话上限 |
| 主聊天 | Telegram main | 不共享 | `/main` 明确返回不支持 |
| 多 Muse 账号 | 支持 | 配置映射 | 会话/任务按账号隔离 |
| VM 唤醒 | SDK-first + Web Wake | 复用 AccountRuntime | 跨进程唤醒聚合未实现 |
| 故障恢复 | turn ledger + 订阅恢复 | 复用 + inbound journal | cursor 后置确认 |
| Hindsight | Mode 1 hook | 复用接口 | 不默认跨渠道共享记忆 |
| 主聊天文件自动转发 | 既有附件入口 | 不适用 | 缺官方附件 schema，未实现 |

## 真实账号待验证

- ClawBot 入口资格、QR/PIN/redirect 流程。
- context token TTL、主动发送窗口、`ret:0` 的实际投递语义。
- 图片/视频/文件真实大小、格式和 CDN 限制。
- Telegram 与微信同时运行时的 Muse 任务隔离。
- 完全关机后的 Muse 恢复；既有记录只验证过 `SUSPENDED` 场景。
