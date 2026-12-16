# Muse Remote Control 测试报告

更新时间：2026-12-16

## Phase 0 基线

- 目标仓库：`z1010223zero-pixel/telegram-muse-bridge`
- 开发分支：`feat/muse-remote-control`
- 基线提交：`e0ab053a8e745c50d7becd1e74fb95c4b2b563ee`
- `origin/main`：`3397234e5d7e0dbf7c5275b075b979ab1e087475`
- 基线来源：已交付的 `feat/wechat-multi-channel` 分支；`main` 尚未包含该分支，避免重复实现已有微信渠道。
- Windows Python：3.13.12
- Linux 测试容器：`python:3.11-slim`，Docker 29.2.1
- 工作树在基线创建时干净。

## 现有架构冻结

- Mode 2 Gateway 使用官方 Muse Gadget SDK、Unix socket、SQLite Turn Ledger、订阅式回复和按需唤醒。
- 保留 SDK-first Web Wake、持久化 Chrome Profile、账号摘要校验和现有休眠机制。
- Telegram 与微信为独立渠道；共享 Muse 核心、账本和订阅恢复。
- 现有 `telegram-bridge/bin/approval-store.py` 属于旧桥接层，不能先验认定为 Muse 原生审批接口。
- 当前仓库没有以 browser 命名的模块；不能先验认为已具备 Muse 云端浏览器查看能力。

## 基线回归

Linux 完整回归已重新执行并通过：

| 检查 | 结果 |
|---|---|
| Gadget Gateway | 97 项，OK |
| WeChat | 96 项，OK |
| 旧桥接层 | 39 项，OK |
| TurnDriver | 全部检查通过 |
| Unix socket | 全部检查通过 |
| `compileall` | 通过 |

## 真实实验状态

| 实验组 | 状态 | 说明 |
|---|---|---|
| A：Muse 原生审批 | BLOCKED | A1 `PASS`：真实捕获 `approvals.snapshot`；A2–A9 因决定提交、pending 请求或 App/Web 授权缺失保持 `BLOCKED` |
| B：Muse 云端浏览器截图 | BLOCKED | 真实 `browser.browse` + `look` 成功观察页面，但未获得 PNG 路径/字节，VPS-facing 传输与 Telegram 投递未验证 |
| C：实时预览 | UNTESTED | 截图真实验证前不进入实现 |
| D：手动接管 | UNTESTED | 无法确认 Muse 暂停时不开放写操作 |

### 审批静态证据（非真实验收）

- 官方 SDK 已审计的聊天事件消费者包括 `agent.status`、`task.status`、`delta.*` 和 `message.assistant`；2026-12-16 真实订阅另行捕获了 `approvals.snapshot`，但 SDK 仍未暴露原生审批决定接口。
- SDK 进一步确认订阅可携带 `approvals.snapshot` 开场事件，且 `agent.status` 可携带 `activity_code="needs_approval"`；这些是审批信号，不是已确认的审批决定接口。
- ESP32 测试夹具中的 `approvals.snapshot` 仅用于解析器压力测试，不能作为生产 schema 权威证据；Muse Apps 解析器也主动跳过该事件。
- SDK 的 `x-request-id` 是传输层 UUID，不是已确认的审批请求 ID。
- Muse4AI 的 `needs_review` 是任务/作业审查状态，不等同于 Muse 原生审批。
- 现有 Telegram approval-store 与按钮回调属于旧桥接层；回调被转换为普通聊天文本，不能证明可向 Muse 原生审批系统提交决定。
- 当前 `TurnView` 只消费已知状态/消息事件并丢弃其他事件；审批持久化、决定提交和浏览器工件状态尚未实现。
- SDK 审计未发现 Muse VM 浏览器状态、标签页、截图或直播帧的公共接口；MuseAI-Skills 静态证据随后确认内部 `look`、broker capture 和客户端观看能力，但 VPS-facing 传输仍未验证。现有 `MIRROR`、`VIDEO` 与 Web Wake Chrome 均不是 Muse 云端浏览器通道。
- 具体源码路径、函数和行号已记录于本报告后续章节及研究文档。

### 静态审批证据索引（非真实验收）

| 证据 | 源码位置 | 可支持的结论 |
|---|---|---|
| NDJSON 订阅接受任意 `type=event` 字典 | `research/muse-gadget-sdk/linux/src/musegadget/link_client.py:658-705` | 可观察未枚举事件，但网关当前会丢弃未知事件 |
| `approvals.snapshot` 是订阅开场事件 | `research/muse-gadget-sdk/esp32/components/muse_apps/muse_apps_chat.c:41-49` | 服务端存在审批快照信号；生产字段和完整性未验证 |
| 约 20 KB 审批快照夹具 | `research/muse-gadget-sdk/esp32/tests/apps_vm_chat_harness.c:139-156` | 仅证明解析器可处理大事件，不是生产 schema |
| Muse Apps 跳过非状态/消息事件 | `research/muse-gadget-sdk/esp32/components/muse_apps/muse_apps_chat.c:841-858` | 官方应用示例未暴露审批操作 |
| `needs_approval` 映射到审批 presence | `research/muse-gadget-sdk/esp32/components/muse/muse_state.h:123-136` | 可识别等待审批状态，不是审批请求 ID |
| `needs_approval` 状态消费 | `research/muse-gadget-sdk/esp32/components/muse/muse_chat_session.cpp:2647-2677` | 固件只更新状态/界面，不提交决定 |
| 传输层 `x-request-id` 为 UUID | `research/muse-gadget-sdk/linux/src/musegadget/link_client.py:498-513` | 不可当作审批请求 ID |
| Telegram 回综合成普通消息 | `gadget-gateway/tg_muse_ondemand_gateway.py:1944-1969` | 现有按钮不是 Muse 原生审批 RPC |
| 未知事件被丢弃 | `gadget-gateway/muse_delivery.py:206-254` | 当前网关不会自然获得审批卡片 |
| 完成判定无审批/工件门禁 | `gadget-gateway/muse_delivery.py:367-385` | 原生审批实现前需增加独立门禁 |
| 服务端浏览器与设备会话分离 | `research/muse-remote-control/muse-skills/win4r-MuseAI-Skills-e0ab053-20261216/home/hatch/docs/browser.md:3,33-51` | 云浏览器存在；live/takeover 是客户端能力 |
| 浏览器任务、tab、screenshot 与 broker 字段 | `research/muse-remote-control/muse-skills/win4r-MuseAI-Skills-e0ab053-20261216/opt/hatch/skills/muse_db/references/schema.md:2651-2708` | 存在内部任务模型，生产归属语义未实测 |
| SDK `file.read` / `file.write` 方向 | `research/muse-gadget-sdk/linux/src/musegadget/executor.py:15-20,61-104` | Muse 读写 gadget/VPS 文件，不是 VPS 拉取 VM 文件 |

SDK 审计基线为 `d3a8b322a96c455b92a29b43051449f3c6aee52b`，目标仓库基线为 `e0ab053a8e745c50d7becd1e74fb95c4b2b563ee`；Muse4AI 审计基线为 `fad7dcbce9d5af77608593b43964b1a676999d48`；MuseAI-Skills 快照为 `089cae286446f478eebc7ac1a55e535a271f00fe`。

### 云端浏览器静态证据（非真实验收）

- 内部工具字符串包括 `browser.spawn_task`、`browser.list_tasks`、`browser.peek_task`、`browser.steer_task`、`browser.transfer_task`、`browser.close_task`。
- Browser V2 `look` 保存 VM PNG 并返回路径；`muse.browser_hand_off` 接受 `screenshot_paths`。
- broker 二进制字符串包含 `surface.capture`、`presentation_capture_start/take/refresh/discard`、`leased_target_capture/pdf`，响应包含 `png_base64`、`capture_meta`、`mime_type`、尺寸、redaction、observed page、operation/admission 与 target 状态字段。
- broker 通过 `SO_PEERCRED`、精确 cgroup 和 `--allowed-peer-uid` 隔离；空允许列表 fail closed。runtime cell 没有 broker socket 路径，CDP methods/targets 受 allowlist 和 task ownership 限制。
- 观看器静态证据支持 WebSocket/websockify 与 PNG/base64；未找到 WebRTC 证据。
- 这些证据来自公开归档的文档、schema 和二进制字符串，不是生产接口契约，也不是真实截图验收。

## 真实实验记录（2026-12-16）

授权：用户明确允许使用家服已配置、已配对的 Muse 账号“多吉咖啡”开展受控功能实验。

边界与恢复：

- 使用独立 UUIDv5 侧会话；未修改生产配置、未重启 `tg-muse-gateway.service`、未调用 OCI API、未执行购买或审批决定。
- 实验前 `musegadget@duoji.service=inactive`；实验中使用现有 SDK-first/Web Wake 路径唤醒，结束后恢复 `inactive`。
- 实验后 `tg-muse-gateway.service=active`，`/run/musegadget-duoji` 不存在，无 Web Wake Chrome 残留。
- 原始审批快照含历史支付展示元数据，已替换为仅含字段结构的脱敏证据；未提交原始 payload。

实测结果：

| 项目 | 结果 |
|---|---|
| 非 UUID 侧会话订阅 | HTTP 400；确认服务端要求 UUID 格式 |
| UUIDv5 侧会话 | 先发送创建，再订阅成功 |
| SDK 唤醒 | 初次 HTTP 502；现有 Web Wake 返回 `done` 后约 24 秒 `muse_name` 就绪 |
| 审批快照 | 捕获 `approvals.snapshot`，`schema_version=1`，含 `pending_approvals` / `recent_approvals`；本次 pending 为空 |
| 云端浏览器 | `browser.browse` 打开 `https://example.com/`，`look` 返回 1920×959 观察结果 |
| PNG 回传 | agent 未获得 PNG 路径/字节，未调用 `file.write`，VPS 无截图工件 |
| 浏览器展示事件 | `delta.presentation` 含 task 卡片元数据，不含 PNG/base64 帧 |

## 真实实验矩阵

### A：Muse 原生审批

| ID | 实验 | 状态 | 阻塞/证据 |
|---|---|---|---|
| A1 | SDK 捕获真实原生审批事件 | PASS | 真实捕获 `approvals.snapshot`；`schema_version=1`，pending 为空，recent 含已决记录 |
| A2 | 官方 Web 获取真实待审批请求 | BLOCKED | 未授权登录；真实快照本次无 pending 请求 |
| A3 | Telegram 单次允许，Muse 确认并恢复任务 | BLOCKED | 未找到原生决定提交接口 |
| A4 | Telegram 拒绝，Muse 确认拒绝结果 | BLOCKED | 未找到原生决定提交接口 |
| A5 | 重复点击及审批过期 | BLOCKED | 无真实请求和过期语义 |
| A6 | Gateway 重启后恢复待审批记录 | BLOCKED | 尚无真实审批记录可恢复 |
| A7 | 官方 App 已审批后的状态同步 | BLOCKED | 无授权 App/会话 |
| A8 | Chrome 完成审批后退出，SDK 继续通信 | BLOCKED | 无授权 Web 会话；不能以本地 Chrome 代替云端浏览器 |
| A9 | 不同账号、不同会话之间的审批隔离 | BLOCKED | 无多账号测试授权 |

### B：Muse 云端浏览器截图

| ID | 实验 | 状态 | 阻塞/证据 |
|---|---|---|---|
| B1 | 获取真实 Muse 云端浏览器列表 | BLOCKED | SDK 无公共接口；内部工具存在，但无授权调用入口 |
| B2 | 获取当前页面截图 | BLOCKED | 真实 `look` 观察成功，但未返回 PNG 路径/字节，VPS-facing 传输未验证 |
| B3 | 获取指定标签页截图 | BLOCKED | schema 有 tab 字段；无真实 task/tab 绑定实验 |
| B4 | 截图正确发送至 Telegram | BLOCKED | 真实截图来源未验证；Telegram multipart 尚未实现 |
| B5 | 截图期间原任务正常运行 | BLOCKED | 无真实截图调用 |
| B6 | 验证截图是否需要额外 LLM 推理 | BLOCKED | SDK-first 回传依赖 agent 中介；无真实计量证据 |
| B7 | 验证无浏览器或 VM 休眠时的行为 | BLOCKED | 已验证 SDK 休眠时 HTTP 502 与 Web Wake 恢复；未验证截图请求本身的休眠行为 |
| B8 | 验证多账号浏览器隔离 | BLOCKED | 无多账号测试授权 |
| B9 | 验证浏览器截图失败及恢复 | BLOCKED | 真实出现“look 成功但 PNG 工件不可得”；尚未验证替代传输或恢复路径 |

### C：实时预览

| ID | 实验 | 状态 | 原因 |
|---|---|---|---|
| C1 | 获取真实连续画面 | UNTESTED | 核心截图链路未验证，不进入实现 |
| C2 | 验证延迟、帧率及带宽 | UNTESTED | 无真实连续画面 |
| C3 | 验证连接断开及恢复 | UNTESTED | 无真实预览连接 |
| C4 | 关闭预览后释放全部资源 | UNTESTED | 预览尚未实现 |
| C5 | 验证未授权用户无法访问 | UNTESTED | 预览尚未实现 |

### D：手动接管

| ID | 实验 | 状态 | 原因 |
|---|---|---|---|
| D1 | Muse 暂停并确认释放浏览器控制权 | UNTESTED | 无法确认暂停和写锁协议 |
| D2 | 用户完成无破坏性浏览器操作 | UNTESTED | D1 未验证前禁止开放写操作 |
| D3 | 交还控制权后原任务继续 | UNTESTED | 接管协议未验证 |
| D4 | 接管断线及超时恢复 | UNTESTED | 接管尚未实现 |
| D5 | 验证 Muse 与用户不会同时操作 | UNTESTED | 无法证明独占控制锁 |

## 本分支实现与离线回归

### 已修复：旧审批回调重复提交

独立安全审计使用 fake Telegram/Muse 复现：同一审批的两个不同 Telegram callback query ID 会产生两次 Muse 提交。

修复内容：

- `TaskStore.note_callback()` 在 `BEGIN IMMEDIATE` 事务内按 `(account, approval_id)` 收敛。
- 同一审批只接受第一个 verdict；后续不同 callback ID 被忽略。
- 同一 callback ID 的 approval/verdict 不一致被拒绝。
- 新增不同 callback ID、approve/deny 冲突和跨 SQLite 连接并发测试。

该修复属于旧桥接层安全加固，不是 Muse 原生审批实现。

### 本分支离线测试

| 环境 | 套件 | 结果 |
|---|---|---|
| Windows Python 3.13 | Gateway | 100 项，OK，1 skipped |
| Windows Python 3.13 | WeChat | 96 项，OK，1 skipped |
| Windows Python 3.13 | `compileall` | 通过 |
| Linux Python 3.11 | Gateway | 100 项，OK |
| Linux Python 3.11 | WeChat | 96 项，OK |
| Linux Python 3.11 | 旧桥接层 / A–E 故障注入 | 39 项通过；A–E 全部 PASS |

Linux 旧桥接层与故障注入在 `/tmp/repo` 临时副本中执行，仅将 Windows checkout 的 CRLF 脚本规范化为 LF；目标工作树未因测试被修改。Windows 跳过项为符号链接权限。Mock 测试不计入真实端到端验收。

## 记录规则

- `PASS` 仅用于真实环境验证成功。
- `FAIL` 用于真实环境验证失败。
- `BLOCKED` 用于存在明确授权、凭据、协议或环境阻塞。
- `UNTESTED` 用于尚未执行。
- Mock、静态源码分析和真实账号实验分开记录；HTTP 200 不视为功能成功。
