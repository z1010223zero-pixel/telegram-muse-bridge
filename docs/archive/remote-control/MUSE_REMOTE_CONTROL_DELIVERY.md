# Muse Remote Control 交付、部署与回滚

更新时间：2026-12-16

## 1. 当前交付状态

本分支交付的是：

- Muse 原生审批、云端浏览器、Muse4AI 与目标仓库的源码审计结果。
- 审批与浏览器架构、真实实验矩阵和安全发布门禁。
- 旧 Telegram 审批回调的 P1 幂等修复及回归测试。
- 用户授权家服“示例账号”的受控真实实验：A1 `PASS`，真实 `look` 观察成功但 VPS PNG 回传 `BLOCKED`。
- Windows/Linux 离线回归和 Linux A–E 进程故障注入证据。

本分支**没有交付可启用的原生审批、截图、实时预览或人工接管功能**。A1 为 `PASS`，A2–A9 与 B 组为 `BLOCKED`，C/D 组为 `UNTESTED`。不得把研究文档或 mock 测试描述为功能验收。

## 2. 配置模板

当前无需增加配置项，也不存在可启用的远程控制开关。

- 继续使用现有 `gadget-gateway/config.template.json`。
- 不添加 `native_approvals`、`browser_capture`、`preview` 或 `takeover` 等无代码消费的字段。
- 不启用本地 Chrome、Electron、公网 CDP/VNC/WebSocket 或 broker socket 挂载来替代缺失的官方通道。
- 保留现有账号绑定、Web Wake Profile、SQLite Turn Ledger 和 SDK-first 休眠配置。

决定提交与 VPS-facing capture 传输冻结后，再新增默认关闭配置及迁移测试。

## 3. 升级前检查

1. 确认目标提交包含本分支的审批幂等修复。
2. 备份代码、配置、SQLite 账本、SDK pairing 和现有 Chrome Profile。
3. 确认没有活跃任务正在提交旧审批回调；需要时使用现有维护窗口停止接收新消息。
4. 在 Linux/WSL 执行网关、微信、旧桥接层和 Unix socket 测试。
5. 确认数据库迁移仍为 schema v3；本分支没有引入 schema v4。

本分支只改变代码文件，不要求数据库迁移、依赖升级、额外端口或系统服务变更。

## 4. 部署验证

完成代码安装后，依次验证：

- 服务正常启动，现有 Telegram/微信文本任务回复正常。
- 同一审批的第一次 approve/deny 生效，后续不同 callback ID 被忽略。
- 同一 callback ID 携带冲突 approval/verdict 被拒绝。
- 两个 SQLite 连接并发提交同一审批时只有一个 outbox 行。
- 审批提交失败仍沿用既有错误提示，不自动批准。
- `/sleep`、空闲休眠和跨渠道 open-turn 计数行为未回归。

真实 Telegram/微信投递仍需单独授权；不得为了完成验收而调用未授权账号或 OCI API。

## 5. 回滚

本分支没有数据库 schema 变更，回滚时无需降级账本。

1. 停止接收新任务并等待正在执行的回调事务结束。
2. 恢复升级前的 `gadget-gateway/muse_delivery.py` 和相关网关文件。
3. 保留 SQLite 账本、配置、SDK pairing 和 Profile，不删除状态。
4. 重启服务并运行离线回归。
5. 观察审批回调是否恢复旧行为；旧代码会重新引入同一审批重复提交风险，因此回滚应作为短期故障处置，并尽快重新应用修复。

不要通过删除 outbox、callbacks 或任务记录来“修复”重复提交；这些记录是审计与恢复依据。

## 6. 生产发布门禁

以下项目完成前不得发布原生审批或浏览器功能：

- 修复或明确接受安全评审中的剩余 P1。
- 授权真实 Muse 会话完成 A1–A9 与 B1–B9。
- 验证暂停写锁后完成 D1–D5，再考虑人工接管。
- 完成 24 小时 systemd 稳定性、资源、备份恢复和回滚演练。
- 明确双渠道是单进程部署，还是实现跨进程 wake/sleep/session lease。
