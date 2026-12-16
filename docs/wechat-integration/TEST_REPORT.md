# 测试报告

更新时间：2026-12-16

## 结论

离线单元、协议 Mock、迁移和 Linux 回归通过。真实账号、生产 Muse、生产部署和 24 小时稳定性尚未验证，不能据此宣称真实端到端交付完成。

## 环境

- Windows 10.0.26300 x64，Python 3.13.12，独立 `.venv-wechat`。
- Linux Docker `python:3.11`；旧桥接层额外安装 `jq`。
- 微信依赖：`httpx>=0.27.2,<1.0`、`cryptography>=42,<48`。
- 容器测试副本仅规范 shell 换行，不改仓库文件。

## 自动化结果

| 检查 | 命令/范围 | 结果 |
|---|---|---|
| Windows Gateway | `PYTHONPATH=gadget-gateway python -m unittest discover -s gadget-gateway/tests -v` | 97，OK，1 skipped |
| Windows WeChat | `PYTHONPATH=gadget-gateway python -m unittest discover -s wechat-bridge/tests -v` | 96，OK，1 skipped |
| Linux Gateway | 同上，`python:3.11` | 97，OK |
| Linux WeChat | 同上，`python:3.11` | 96，OK，1 skipped |
| Linux 旧桥接层 | `PYTHONPATH=gadget-gateway python3 -m unittest discover -s tests -v` | 39，OK |
| 语法 | `compileall` 覆盖 `telegram-bridge gadget-gateway custom-connectors tests wechat-bridge` | 通过 |
| Diff | `git diff --check` | 通过 |

跳过项为当前平台不允许创建符号链接；不是功能放行。

## 新增回归覆盖

### 渠道与账本

- Telegram open-turn 查询不返回微信 turn。
- Telegram fallback 只查询 Telegram finished turn。
- `has_replies()`、reply 和 delivered message 按渠道隔离。
- 同一 Muse message ID 可分别向 Telegram 和微信投递。
- v2 数据库升级到 v3 后保留旧出站 payload，并补齐文件字段。
- v2 中非 Telegram turn 的待回复与已投递记录迁移到渠道表，重启后可继续补发。
- `--check` 使用只读 `integrity_check` 和按账号分组的 inbound/outbound 状态计数。
- 迁移重复执行幂等；校验和不匹配 fail closed；DDL 失败回滚。

### 投递与恢复

- 文本按 3500 字符分片，幂等键和 client ID 稳定。
- `ret=0` 记录回执；未知响应为 `uncertain`。
- `ret=-2` 保留 payload，刷新 token 后使用同一 client ID 补发。
- `uncertain` 不进入自动重试。
- Notifier 返回 `False` 时，TurnDriver 不写 delivered，可再次尝试。
- 迟到 body 只发送新增后缀；内容感知的分片幂等键避免复用已投递前缀。
- 前一分片不确定时，后续分片不发送，避免不可恢复的乱序和永久缺文。
- 临时 journal/SQLite 故障不会终止轮询；cursor 只在整批 journal 后前进。
- 重启恢复最多同时运行 64 个任务，其余 acknowledged turn 在容量释放后继续恢复。
- 文件出站记录 `payload_kind/media_path/media_name/receipt_id`，重复发布只发送一次。
- 微信重启恢复不重置 Telegram inbound/turn 状态。

### 授权、媒体与资源

- 未授权发送者不持久化 context token、不下载媒体、不调用 Muse。
- 授权且未 journal 的附件先下载再入账；重复事件不重复下载。
- 媒体-only 消息以私有 inbox 绝对路径提交 Muse。
- 不支持或下载失败的媒体发送明确降级通知。
- inbox 只清理过期 `.bin`，保留新文件和其它文件。
- 批处理任务达到上限时，事件保留在 pending journal。
- 会话 `/new`、`/use`、`/rename` 按 event ID 幂等，重启后仍可重放。
- 每聊天最多 100 个会话，命令结果缓存最多 256 条。

### 协议与媒体安全

- 二维码状态机、PIN 校验、恶意 redirect、账号目录隔离。
- HTTPS、公网 DNS、连接固定、SNI/Host、重定向拒绝、响应大小上限。
- AES known vector、加密文件往返、非法 key/密文/填充拒绝。
- 文件名穿越、符号链接、超大文件、流式超限、取消和预取消。
- 上传 JSON、密文、DNS 固定和单次结构化文件发送。
- 日志不包含 token、二维码、PIN 和签名 URL。

## 故障与兼容性边界

- 已覆盖：提交前 journal、重复入站、send failure、context token 失效、登录失效、迁移失败、媒体攻击和队列上限。
- 部分覆盖：订阅中断、ACK-only、terminal 后迟到 body 由既有 Gateway 测试验证。
- 未覆盖：真实网络分区、真实 Muse 完全关机、跨进程同时唤醒、24 小时资源泄漏、生产 WAL 并发。

## 尚不能宣称通过

- 真实微信账号资格、扫码和消息收发。
- 真实媒体传输、context token TTL 与主动发送窗口。
- Telegram 与微信同时连接真实 Muse 的任务隔离。
- 生产 Telegram 回归、生产数据库迁移/回滚。
- Linux 无头生产部署和 24 小时稳定性。

Mock 通过不计入真实端到端验收。
