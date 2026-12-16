# Muse Remote Control 安全评审

更新时间：2026-12-16
状态：Phase 1 独立安全审计完成；已修复现有审批幂等 P1，原生审批与浏览器功能仍未实现。

## 1. 审计范围

- 目标仓库：`z1010223zero-pixel/telegram-muse-bridge`
- 目标基线：`e0ab053a8e745c50d7becd1e74fb95c4b2b563ee`
- 官方 SDK：`d3a8b322a96c455b92a29b43051449f3c6aee52b`
- 审计方式：源码阅读、离线测试、只读 fake Telegram/Muse 探针，以及用户明确授权的家服“多吉咖啡”受控真实实验。
- 真实实验未修改生产配置、未重启 Telegram Gateway、未调用 OCI API；仅按需启动并在结束后停止 `musegadget@duoji.service`，恢复原始 `inactive` 状态。

## 2. 总体结论

基线 Gateway 离线套件通过，WeChat 离线套件通过；但独立审计确认现有 Telegram 审批存在重复执行、审批记录未绑定、全局账号授权和跨进程协调四项 P1 风险。

本分支已修复其中“同一审批不同 callback ID 导致重复提交”的 P1，并新增回归测试。其余风险仍需独立修复或明确接受；不能因为离线套件通过而宣称生产安全验收完成。

原生 Muse 审批、云端浏览器截图、实时预览和手动接管均无可验证实现，因此这些功能没有安全 `PASS`。

## 3. 已修复

### P1-1：审批幂等按 callback ID 而非 approval ID

原问题：

- `callbacks` 主键为 `(account, callback_query_id)`。
- 同一审批的两次真实点击具有不同 callback query ID，因此产生两个 outbox 行和两个 Muse turn。
- 独立探针复现：两个不同 query ID、相同 `approve:approval-shared`，得到两次提交。

修复：

- `TaskStore.note_callback()` 在 `BEGIN IMMEDIATE` 事务内按 `(account, approval_id)` 检查并收敛。
- 同一账号、同一审批只接受第一个 verdict；后续不同 callback ID 直接忽略。
- 同一 callback ID 的 approval/verdict 不一致也拒绝。
- 跨连接并发写入由 SQLite 写事务串行化。

代码：

- `gadget-gateway/muse_delivery.py:1332`
- `gadget-gateway/tests/test_callback_sweep.py:149`

回归测试：

- 不同 callback ID、同一审批只提交一次。
- approve 后 deny 被忽略。
- 两个 SQLite 连接并发记录同一审批，仅一个成功。

该修复只加固旧桥接层的合成审批传输，不等于实现 Muse 原生审批。

## 4. 剩余 P1

### P1-2：回调未校验已签发审批记录

现状：

- 授权用户可提交任意语法合法的 `approve:<id>` / `deny:<id>`。
- 网关不校验审批是否存在、账号/bot/chat/thread/card message 是否绑定、payload hash、过期、pending 状态或是否已消费。
- 旧 Mode 1 approval-store 有这些校验，但 Mode 2 未调用。

影响：

- 旧卡片在过期、会话替换、请求变化或已解决后仍可能被转发。
- 无法拒绝未知、陈旧、重绑定或冲突的审批。

门禁：

- 原生审批实现前，新功能默认关闭。
- 不得将任意 callback ID 当作可信原生审批请求。
- 需要已签发审批记录、opaque token、哈希、TTL 和原子 compare-and-set。

### P1-3：Telegram 授权跨账号全局共享

现状：

- ACL 只定义在 `GatewayConfig`，所有 `AccountConfig` 共用一组 allowed users/chats。
- 消息授权允许 global user 或 global chat；callback 对 user/chat 更严格，但仍是全局。
- 微信已有 per-account ACL，两者语义不一致。

影响：

- 若账号属于不同信任域，任一全局允许用户可操作所有账号。
- allowed-chat 模式下普通群成员可创建任务。

门禁：

- 多账号生产部署前必须明确是单一共享信任域，还是引入 per-account ACL。
- 新审批/浏览器能力必须按目标账号校验 actor。

### P1-4：跨进程 wake/sleep/session 协调缺失

现状：

- Telegram 与微信使用进程内 `asyncio.Lock`。
- 两者都可能先唤醒、后创建 durable turn。
- 共享主 session 操作没有跨进程串行化。

影响：

- Telegram 可能在微信正在唤醒/提交但尚无 open turn 时休眠 VM。
- 重叠唤醒和共享 session 竞争可能导致失败或模糊提交。

门禁：

- 双渠道同时生产运行前必须实现 lease-based 跨进程协调或证明单进程部署。
- 新审批 pending 和浏览器 lease 必须纳入统一睡眠门禁。

## 5. P2 与加固项

### P2-1：账号身份碰撞

配置未拒绝重复 account name、bot token、socket path 或 systemd unit。account name 被用作账本和状态身份，重复会别名化数据；重复 bot token 会产生竞争 poller。

建议：启动时拒绝重复/path-unsafe account name 和 bot token；共享 socket/unit 必须显式配置并测试。

### P2-2：附件缺少聚合配额，Telegram 文件权限过宽

Telegram inbox 使用 `0755` 目录和 `0644` 文件；微信清理主要按年龄，缺少 per-account/global 字节配额。

影响：授权或失陷账号可耗尽磁盘；本机其他用户可读 Telegram 附件。

建议：私有目录/文件、原子配额、保留期和符号链接/清理竞态测试。

### P2-3：微信无 ID fallback 哈希不完整

fallback 哈希未包含 sender 和媒体身份。不同授权用户的相同文本在同一毫秒可能碰撞；媒体差异可能被忽略。

建议：哈希包含 account、sender、协议 ID 和媒体指纹。

### P2-4：Telegram API transport 配置 fail-open

`telegram_api_base` 未强制 HTTPS/host 白名单；`urlopen` 默认跟随重定向；token 嵌入 URL；配置文件权限未强制校验。

建议：拒绝非 HTTPS/非预期 host，禁用重定向，启动时拒绝 group/other-readable token 配置，并做 canary token 扫描。

### P2-5：原生审批快照含敏感展示元数据

真实 `approvals.snapshot` 的 `recent_approvals[].display` 与 `payload` 可包含支付方式、金额、交易页 URL、截图引用和请求作用域等敏感元数据。当前 Gateway 会丢弃未知事件，但未来审批观察器不得记录原始 payload。

建议：

- 仅持久化白名单字段；展示文本单独脱敏，支付字段默认不进入日志。
- 原始事件仅可在私有、短期、显式审计目录中处理，并设置权限与保留期。
- 对审批卡片、截图和网络请求执行 canary secret 扫描。
- 未完成字段级脱敏测试前，不向 Telegram/微信渲染原生审批详情。

### 潜在危险 API

`WeChatMediaManager._read_upload_file` 接受任意普通非符号链接路径；`WeChatNotifier.publish_file` 可发送文件。当前未找到生产调用链，因此不是已证明的可达任意文件泄露。启用文件回复前必须限制允许根目录并防 TOCTOU。

## 6. 浏览器相关攻击面

MuseAI-Skills 静态证据确认内部 `look`、broker capture 与观看器能力，但也确认了必须保留的隔离边界：

- broker Unix socket 通过 `SO_PEERCRED`、精确 cgroup 和 `--allowed-peer-uid` 授权；空允许列表 fail closed。
- runtime cell 没有 broker socket 路径；不得通过挂载 socket、放宽 peer 校验或公网转发绕过隔离。
- CDP methods/targets 受 allowlist 和 task ownership 限制，不能把内部 CDP 当作任意 VPS 调试入口。
- Gadget SDK `file.read` 是 Muse 读取 gadget/VPS 文件，`file.write` 是 Muse 写入 gadget/VPS 文件；不能把 VM 路径事件交给宿主机任意文件读取。
- SDK-first 截图需要 `look → agent 读取 → file.write → VPS inbox`，必须验证中间 agent 身份、artifact 归属和额外推理成本。真实 `look` 未返回 PNG 路径/字节，因此该链路当前不可用。
- 真实 `delta.presentation` 仅含 browser task 卡片元数据，不含 PNG/base64 帧；不得将卡片事件当作截图工件。

在实现前必须满足：

- 截图/预览/takeover 按账号、session、task 和 action 授权。
- 临时链接或凭据短寿命、可撤销、无 Token/Cookie URL。
- 不开放公网 CDP/VNC/WebSocket。
- 截图同意、脱敏、私有存储、保留期和审计。
- 对截图、日志和网络请求做 canary secret 扫描。
- 并发 takeover/wake/Muse 操作测试。
- 未确认 Muse 暂停和写锁前不开放输入。

## 7. 测试证据

| 测试 | 结果 |
|---|---|
| Windows Gateway 全套 | 100 tests，OK，1 skipped |
| Windows WeChat 全套 | 96 tests，OK，1 skipped |
| Linux Gateway 全套 | 100 tests，OK |
| Linux WeChat 全套 | 96 tests，OK |
| `compileall` | 通过 |
| Linux 旧桥接层 | 39 tests，OK |
| Linux A–E 进程故障注入 | A–E 全部 PASS |
| 真实 Muse 审批快照 | A1 `PASS`；仅脱敏结构证据 |
| 真实 Muse 云端浏览器 | `look` 观察成功；VPS PNG 工件 `BLOCKED` |
| 真实 Telegram/WeChat 投递 | 未执行 |
| 生产环境 | 未操作 |

Linux 旧桥接层与故障注入使用 `/tmp/repo` 临时副本并规范化脚本 CRLF；未修改目标工作树。Windows 跳过项为符号链接权限；旧桥接层和 Unix socket 测试需 Linux/WSL。Mock 测试不计入真实端到端验收。

## 8. 发布门禁

- [ ] 修复或明确接受剩余 P1。
- [ ] 在 Linux/WSL 重跑旧桥接层和 A–E 故障注入。
- [ ] 增加 stale/expired/cross-account/cross-process 审批测试。
- [ ] 真实账号验收需明确授权。
- [ ] 完成 SQLite WAL 并发、online backup、迁移和回滚演练。
- [ ] 完成 24 小时 systemd 稳定性与资源测试。
- [ ] 浏览器功能在真实截图和暂停写锁验证前保持关闭。
