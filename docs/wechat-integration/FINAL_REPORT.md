# 微信多渠道适配最终报告

更新时间：2026-12-16

## 状态

代码、离线测试、安全加固和 Linux 部署材料已准备到可审查状态；**真实微信账号、真实 Muse 任务、生产并发和生产部署尚未验收，因此不宣称生产交付完成**。

- 仓库：`z1010223zero-pixel/telegram-muse-bridge`
- 分支：`feat/wechat-multi-channel`
- 基线：`main` / `v3.2.0` / `3397234`
- 共享账本与恢复提交：`6e9e813`
- 微信运行时提交：`53800a0`

## 已实现

### 共享核心与 Telegram 隔离

- Telegram 与微信作为独立渠道适配器，复用官方 Muse Gadget SDK、`TurnDriver`、SQLite 账本、订阅与恢复逻辑。
- SQLite 加性升级到 schema v3；保留 Telegram 旧行、投影 ID 和原有查询路径。
- turn、reply、delivered message、inbound journal 和 outbound delivery 均按渠道隔离。
- Telegram 重启恢复只读取 Telegram turn，不再误发微信回复。
- 未确认投递不会写入 delivered；`uncertain` 不盲目自动重试。
- Telegram 空闲判断继续使用跨渠道 open-turn 计数，避免微信任务期间误休眠共享 Muse。

### 微信渠道

- 无头 iLink HTTPS 长轮询，不部署 OpenClaw、Electron、Windows VM 或桌面微信。
- QR/PIN/redirect 登录状态机；默认 owner-only，扫码账号自动成为 owner。
- 文本收发、连发合并、入站 journal、cursor 后置确认、持久去重。
- 独立 side session，以及 `/new`、`/sessions`、`/use`、`/rename`、`/status`；命令按 event ID 幂等。
- 文本按 3500 字符分片；持久化 payload、client ID、回执和 context-token 失效补发。
- 图片、视频和文件上传/下载；AES-128-ECB、DNS 连接固定、SNI/Host 保留、大小限制和私有 inbox。
- 语音明确不支持；媒体-only 消息将私有附件路径交给 Muse。
- 入站任务和重启恢复均受 64 任务上限约束；容量不足时由持久 journal 或恢复队列继续处理。
- 临时 journal/SQLite 故障不会终止轮询；cursor 只在整批 journal 成功后前进。

### 运维与交付

- 独立 systemd unit、配置模板、部署、健康检查、升级与回滚文档。
- `--check` 校验配置、凭据、SQLite `integrity_check` 和按账号分组的 inbound/outbound 状态计数。
- CI 增加微信依赖安装、语法检查和微信离线套件。
- 所有凭据、context token、session state 和 inbox 均按私有文件/目录策略写入。

## 测试证据

| 环境 | 套件 | 结果 |
|---|---|---|
| Windows Python 3.13 | Gadget Gateway | 97 项，OK，1 skipped |
| Windows Python 3.13 | WeChat | 96 项，OK，1 skipped |
| Linux `python:3.11` 容器 | Gadget Gateway | 97 项，OK |
| Linux `python:3.11` 容器 | WeChat | 96 项，OK，1 skipped |
| Linux `python:3.11` + `jq` | 旧桥接层 | 39 项，OK |
| Linux 容器 | TurnDriver / Unix socket / `compileall` | 通过 |
| 仓库 | `git diff --check`、凭据模式扫描 | 通过 |

跳过项为当前平台不允许创建符号链接。Mock 与离线测试不计入真实端到端验收。

最终审查发现并已修复：

1. 迟到回复后缀复用旧分片键而被静默丢弃。
2. 临时 journal/SQLite 故障导致轮询任务永久退出。
3. v2 非 Telegram 回复与已投递记录未迁移到渠道表。
4. 前一分片不确定时仍发送后续分片。
5. 重启恢复绕过批处理任务上限。

## 明确限制

- 真实账号资格、扫码、context token TTL、主动发送窗口和风控未验证。
- 真实媒体 CDN、真实 Muse 任务、Telegram/微信同时运行尚未验收。
- 跨进程共享 session 锁未实现；当前必须保持渠道 session 隔离。
- 跨进程共享唤醒锁和 Web Wake 聚合未实现。
- 主聊天文件自动转发到当前 Telegram 会话未实现：官方 Muse Gadget SDK 只确认文本事件，未找到可验证的结构化附件 schema；未添加猜测性路径解析或任意文件读取。
- 未完成 24 小时压力测试、生产 WAL 并发、生产数据库迁移/回滚和 Linux 无头生产部署。
- schema v3 不被 v3.2.0 及更早二进制接受；回退旧代码前必须停止微信并恢复升级前 online backup。

## 真实验收门禁

- [ ] 用户扫码并授权真实微信测试账号。
- [ ] 真实微信文本发送、接收和 Muse 回复。
- [ ] 真实图片、视频、文件上传与下载。
- [ ] 会话命令、重启恢复、token 刷新补发和 uncertain 人工处理。
- [ ] Telegram 与微信同时连接真实 Muse，验证任务和会话隔离。
- [ ] Telegram 生产核心回归无变化。
- [ ] 生产数据库 online backup、迁移与回滚演练获得明确授权。
- [ ] Linux systemd 部署和 24 小时稳定性观察。

## 下一步

先由用户完成真实微信扫码和测试授权，再执行真实文本、媒体、会话和双渠道 Muse 验收。未经明确授权，不操作生产服务、生产数据库或 OCI 资源。
