# Muse 原生审批架构

更新时间：2026-12-16
状态：设计已冻结到协议门禁；原生决定传输未确认，功能默认关闭。

## 1. 目标

在不替换 Gadget SDK、不引入 Electron、不启动替代浏览器、不绕过 Muse 权限的前提下，为 Telegram 和未来渠道提供统一的 Muse 原生审批能力。

本架构区分：

- **审批信号**：`needs_approval`、`approvals.snapshot`。
- **审批请求**：具有稳定原生 ID、作用域、过期时间和可校验摘要的待决事项。
- **审批决定**：用户明确作出的 approve/deny。
- **决定提交**：通过已核验的 Muse 官方或授权协议接口送达。
- **决定确认**：Muse 服务端明确接受、拒绝或结果未知。

只有五者齐全时才允许启用原生审批。真实实验已确认审批快照可接收，但原生决定提交与 Muse 确认仍缺少证据，因此默认关闭。

## 2. 非目标

- 不把现有 Telegram 回综合成消息描述为原生审批。
- 不自动批准、不破解验证码、不绕过登录或权限页。
- 不复用 Muse4AI 的 Electron 浏览器或完整应用。
- 不允许普通渠道消息伪造审批回执。
- 不在审批等待期间启动保活轮询或周期唤醒。
- 不调用 OCI API。

## 3. 证据门禁

启用原生审批前必须取得以下真实证据：

1. `approvals.snapshot` 的生产 payload schema、分页/完整性和重连行为。真实快照已确认 `schema_version=1`、`pending_approvals`、`recent_approvals`；本次 pending 为空，分页/完整性和重连行为仍未验证。
2. 审批稳定 ID、账号、session、message/task 关联字段。
3. 审批创建、更新、过期、取消和解决事件。
4. approve/deny 的官方操作路径、请求体、鉴权和响应语义。
5. 提交幂等性、重复决定处理、超时后的可查询性。
6. Muse 暂停/继续期间是否禁止其他写入。
7. 真实账号下的完整闭环：请求 → Telegram → 用户决定 → Muse 确认。

缺少任一项时，只允许记录审批状态，不允许提交决定。

## 4. 组件边界

### 4.1 `muse_native_approvals.py`

职责：

- 校验并归一化已核验的审批事件。
- 生成规范化请求哈希。
- 绑定账号、渠道、turn、session 和原生审批 ID。
- 通过注入的决定传输接口提交决定。
- 将结果归一化为 `accepted`、`rejected`、`unknown`。
- 不直接访问 Telegram、微信或任意本地路径。

### 4.2 `TurnView`

- 保留现有状态/消息归属逻辑。
- 增加可选审批门禁，不改变关闭功能时的行为。
- 审批 pending 时禁止 `complete()` / `settled()`。
- 未知审批事件不得归因给“最新 turn”。

### 4.3 `TurnDriver`

- 调用可选审批回调。
- 重启时从账本恢复 pending 审批。
- 决定提交不得获取 originating session lock。
- 审批解决后恢复原有文本/状态订阅和 settled 判定。

### 4.4 渠道适配器

Telegram：

- 增加 `reply_markup` 支持。
- 使用短 opaque callback token，不暴露原生审批 ID。
- 回调验证 actor、bot/account、chat、thread、message、token hash、过期和状态。
- 同一审批只允许一个有效决定。

微信与其他渠道：

- 通过渠道中立审批接口接收请求。
- 无按钮能力时保持 pending，不自动批准、不静默忽略。
- 不默认向所有渠道广播审批详情。

## 5. 状态机

```text
WAITING_APPROVAL
  ├─ 用户 approve/deny，提交可确认 → APPROVAL_SUBMITTING
  │    ├─ 服务端 accepted + 状态事件确认 → APPROVAL_CONFIRMED
  │    ├─ 服务端 accepted + 状态事件拒绝 → APPROVAL_DENIED
  │    ├─ 过期/取消 → APPROVAL_EXPIRED
  │    └─ 超时/断连/模糊响应 → APPROVAL_UNKNOWN
  ├─ 过期/取消 → APPROVAL_EXPIRED
  └─ 重启恢复 → WAITING_APPROVAL 或 APPROVAL_UNKNOWN
```

约束：

- `APPROVAL_SUBMITTING` 和 `APPROVAL_UNKNOWN` 不得自动重复提交。
- 只有存在幂等键且服务端保证幂等时才允许重试。
- 决定确认必须来自服务端响应或可关联的解决事件，不能来自按钮点击本身。
- `APPROVAL_DENIED` 是服务端确认拒绝，不等于用户点击 deny。

## 6. 持久化设计（schema v4 草案）

新增 `approval_requests`：

- `account`、`channel`、`turn_id`、`session_id`
- `native_approval_id`、`request_hash`
- `sanitized_summary`
- `state`、`expires_at`
- `card_chat_id`、`card_thread_id`、`card_message_id`
- `callback_token_hash`
- `decision`、`decided_by`、`decided_at`
- `dispatch_state`、`attempts`、`claim_until`、`next_check_at`
- `last_error`、`created_at`、`updated_at`

唯一约束：

- `(account, native_approval_id)`
- `callback_token_hash`

迁移要求：

- 加性、checksum 验证、可回滚。
- Telegram 与微信共用同一账本，必须协调升级。
- 升级前执行 online backup；未授权不操作生产数据库。

## 7. Telegram 回调安全

回调 data 示例：

```text
ma:<opaque-token>:a
ma:<opaque-token>:d
```

必须同时满足：

- 当前轮询账号与审批账号一致。
- actor 在 owner/admin 允许列表内。
- callback token hash 匹配。
- origin chat/thread/message 与卡片绑定一致。
- 审批仍为 `WAITING_APPROVAL` 且未过期。
- 原子 compare-and-set 成功。
- 不通过 `_process_message()`，不获取 originating session lock。

卡片只展示脱敏摘要，不展示 Cookie、Token、签名 URL、密钥或原始敏感 payload。

## 8. 睡眠与生命周期

- pending 审批阻止 turn settled。
- 手动 `/sleep` 和空闲看门狗必须查询账号级 pending 审批。
- 仅投递卡片失败不应让 Muse 保持唤醒；恢复任务可在下一次活跃时补投。
- 审批解决后按既有跨渠道 open-turn 规则决定是否休眠。

## 9. 故障与恢复

| 故障 | 行为 |
|---|---|
| 卡片发送失败 | 持久化 intent，按既有退避恢复；不提交决定 |
| 用户重复点击 | 单次消费，返回当前状态 |
| 决定提交超时 | 进入 `APPROVAL_UNKNOWN`，不自动重放 |
| 提交后进程崩溃 | 重启恢复为 unknown/confirmed，依据持久响应和状态事件 |
| 审批过期 | 禁用按钮，记录 `APPROVAL_EXPIRED` |
| 微信收到审批 | 保持 pending，等待支持的渠道或管理员处理 |
| 事件归属不明确 | 记录脱敏诊断，不绑定到最新 turn |

## 10. 测试门禁

离线测试：

- 事件 schema 校验和未知字段处理。
- 跨 turn/account/session 隔离。
- callback token、actor、chat/thread/message 绑定。
- 单次消费和并发 compare-and-set。
- 超时、崩溃、重复事件、过期和重启恢复。
- pending 审批阻止 settled 和 sleep。
- 日志脱敏。

真实验收：

- A1–A9 全部有明确 `PASS/FAIL/BLOCKED/UNTESTED` 记录。
- Mock 和 HTTP 200 不计入验收。

## 11. 当前实现状态

尚未实现原生审批代码。现有 Telegram 按钮继续作为旧桥接层行为存在，不得在新文档、UI 或发布说明中标注为 Muse 原生审批。

2026-12-16 的真实实验已捕获 `approvals.snapshot`，证明 SDK 订阅可观察原生审批快照；但本次没有 pending 请求，也未找到 approve/deny 传输。快照的 `display` 与 `payload` 可能包含支付等敏感元数据，任何未来持久化、日志或渠道渲染必须先做字段白名单和脱敏，不得记录原始事件。
