# 微信适配与多渠道升级进度

更新时间：2026-12-16

## 当前阶段

P0–P3 的离线实现已完成，P4 回归与安全加固已完成首轮，P5 部署模板和文档已准备。真实微信账号、真实 Muse 任务和生产部署尚未验证，因此不宣称功能已交付。

## Git 基线

- 仓库：`z1010223zero-pixel/telegram-muse-bridge`
- 基线分支：`main`
- 基线提交：`3397234`（tag `v3.2.0`）
- 开发分支：`feat/wechat-multi-channel`
- 已提交检查点：`53800a0`（共享账本 `6e9e813`，微信运行时 `53800a0`）
- 未修改生产服务、生产数据库或 OCI 资源。

## 已完成

- 五个研究 Agent 完成官方插件、轻量实现、wx-cli、现有网关与安全/许可证审计。
- 确认腾讯官方 `@tencent-weixin/openclaw-weixin` 稳定版 `2.4.10` 为协议基线；不部署 OpenClaw。
- 实现 iLink HTTPS 客户端、QR/PIN/redirect 登录、长轮询、文本发送、typing 与错误分类。
- 实现公共请求头、无损字符串 ID、调用方持有 cursor、响应大小限制和 DNS 连接固定。
- 实现 owner-only 授权、授权前媒体处理、日志脱敏、私有原子凭据写入。
- 实现渠道中立模型和加性 SQLite v3 迁移，保留 Telegram 旧查询与投影字段。
- 实现入站 journal、cursor 后置确认、burst merge、任务上限、会话命令幂等和数量上限。
- 实现微信独立 side session、`/new`、`/sessions`、`/use`、`/rename`、`/status`；`/main` 和 `/sleep` 明确降级。
- 实现持久出站账本、文本分片、回执、context token 失效后的 `pending_refresh` 补发。
- 实现图片/视频/文件 AES-128-ECB 上传下载、20 MiB 限制、私有 inbox、24 小时清理；语音明确不支持。
- 实现入站媒体下载到私有 inbox，并将本地附件路径交给 Muse；不实现任意路径读取。
- 修复 Telegram 恢复误读微信 turn、跨渠道 Muse message ID 误去重、未确认投递被标记完成等缺陷。
- 修复会话命令缓存在进程重启后无法重放的问题。
- 最终审查修复迟到回复后缀丢失、临时 journal 故障终止轮询、v2 非 Telegram 回复迁移遗漏、不确定分片后继续发送和恢复任务突破上限。
- `--check` 增加 SQLite 完整性与按账号队列状态计数。
- 增加 Telegram/微信恢复隔离、投递确认、媒体集成、会话幂等、队列上限、inbox 清理和 v2→v3 迁移回归测试。
- 准备独立 systemd unit、配置模板、部署/回滚文档和 CI 微信套件。

## 实际测试证据

| 环境 | 套件 | 结果 |
|---|---|---|
| Windows Python 3.13 | Gadget Gateway | 97 项，OK，1 skipped |
| Windows Python 3.13 | WeChat | 96 项，OK，1 skipped |
| Linux `python:3.11` 容器 | Gadget Gateway | 97 项，OK |
| Linux `python:3.11` 容器 | WeChat | 96 项，OK，1 skipped |
| Linux `python:3.11` 容器 + jq | 旧桥接层 | 39 项，OK |
| Linux 容器 | `compileall` 全目录 | 通过 |

Windows 跳过项为符号链接权限；Linux 跳过项为符号链接创建权限。Mock 测试不计入真实端到端验收。

## 已验证的协议事实

- 官方文本上限基线 4000 字符，桥接层按 3500 分片。
- 入站文本/图片/语音/文件/视频 item type 分别为 `1/2/3/4/5`。
- 上传媒体类型 image/video/file 为 `1/2/3`，出站图片/文件/视频为 `2/4/5`。
- 上传要求明文 MD5/大小、填充后密文大小、随机 filekey/AES key，并读取 `x-encrypted-param`。
- `ret=-2` 需要刷新 context token；`ret=-14` 表示会话失效。
- 未核实 context token TTL、主动发送窗口、真实媒体限制和账号资格。

## 明确未完成

- 真实微信扫码、PIN/redirect、消息收发、媒体上传下载。
- 真实 Muse 任务、Telegram 与微信同时运行的生产证据。
- Telegram 生产服务回归和 Linux 无头生产部署。
- 跨进程共享 session 锁；当前默认不共享 session。
- 跨进程共享唤醒锁和 Web Wake 聚合；Telegram 侧只通过跨渠道 open-turn 计数避免误休眠。
- 主聊天文件自动转发到当前 Telegram 会话：官方 Muse Gadget SDK 只确认文本事件，未提供可验证的结构化附件 schema。未添加猜测性路径解析或任意文件读取。
- 24 小时压力测试、生产数据库迁移/恢复、PR 与发布。

## 下一步门禁

1. 推送审查分支并创建 PR；不直接合并或发布。
2. 由用户扫码并提供真实账号测试授权。
3. 验证真实微信文本、媒体、会话和 Muse 任务闭环。
4. 验证 Telegram/微信同时运行、重启恢复和渠道隔离。
5. 获得明确授权后才进行生产部署或数据库迁移演练。
