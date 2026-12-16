# 渠道能力矩阵

更新时间：2026-12-16

| 能力 | Telegram 现状 | 微信 iLink 目标 | 降级/约束 |
|---|---|---|---|
| 私聊文本 | 支持 | 支持 | 无 |
| 群聊 | 支持 mention/reply/ambient | 首版不支持 | 不猜测群聊协议 |
| Markdown | Telegram HTML + 纯文本降级 | 纯文本/兼容渲染 | 不发送 Telegram HTML |
| 长文本 | 代码围栏感知分片 | 4000 字符上限，分片 | 每段独立幂等 |
| 消息编辑 | 状态草稿编辑 | 不支持可靠编辑 | 节流状态消息或仅最终回复 |
| Inline Keyboard | 审批回调 | 不支持 | 文本审批或禁用审批动作 |
| 文件/图片 | 20 MiB inbox | 目标支持 | 媒体闭环后开放；默认大小/TTL 限制 |
| 语音入站 | 支持附件 | 协议可收到，可能无转写 | 明确提示暂不支持语音内容 |
| 语音发送 | 支持 | 不在范围 | 不实现 |
| 视频 | 附件 | 协议支持，待实测 | 媒体阶段开放 |
| Typing | 支持 | 官方 API 支持 | 失败不阻断任务 |
| 主动推送 | 支持 | 依赖 context token | 失效进待刷新队列 |
| 定时任务 | 现有能力 | 依赖主动推送 | token 过期不得静默丢弃 |
| 会话切换 | `/new /sessions /use /rename` | 复用 side session | 命令不带 `@` 判断 |
| 主聊天 | Telegram main | 不默认共享 | 显式身份绑定后再考虑 |
| 多 Muse 账号 | 支持 | 支持映射 | 会话与任务按账号隔离 |
| VM 唤醒 | SDK-first + Web Wake | 复用 | 按底层 Muse 账号聚合 |
| 故障恢复 | turn ledger + 订阅恢复 | 复用并增加 journal | cursor 不先于持久化推进 |
| Hindsight | Mode 1 hook 可同步 | 复用现有 hook 接口 | 不默认跨渠道共享记忆 |

## 已验证与未验证

源码确认：文本协议、长轮询、context token、typing、媒体加密与上传字段存在。

真实账号未验证：扫码资格、PIN/redirect、context token TTL、主动发送窗口、媒体实际限制、群聊范围、`ret:0` 的投递语义。
