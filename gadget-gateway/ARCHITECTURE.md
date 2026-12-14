# Muse 网关 v3.2.0 架构说明

## 按需连接与 Web Wake

每个账号通过 `wake_lock` 串行执行本地启动与休眠。SDK 优先连接，默认 15 秒后可选启动独立 Web 任务。持久化模式按账号隔离系统用户与 Chrome 配置，登录和重启复验共用排他锁。后台任务只在 VM 摘要匹配时请求唤醒。Web 返回成功后仍须由 SDK 确认就绪，消息沿用下方订阅通道。参见[部署和验收](DEPLOY.md#可选-web-wake)。

> Mode 2（`gadget-gateway/`）的应答通道、状态机与恢复语义。所有模块只用 Python 标准库。

## 1. 三条通道的关系

```
发送   send_without_wait  ──► 只拿 ACK（约 1 秒），返回 muse user message id
回复   subscribe_chat     ──► 常驻订阅，持续收 chat_event，生命周期不绑定单次请求
入站   getUpdates         ──► 只从「已确认水位」拉取，处理完才推进
```

前两条是 v3.1.0 的设计（摆脱 `send_and_wait` 的 300/600 秒截断）。第三条是 v3.1.2 新增的：v3.1.1 在读到 update 的瞬间就把 offset 落盘，进程在 `create_turn` 之前崩掉，Telegram 会认为这条已消费，消息永久丢失。

## 2. 模块分层

```
┌──────────────────────────────────────────────────────────────┐
│ tg_muse_ondemand_gateway.py (2006 行)                        │
│   Telegram 入站 / 会话选择 / 唤醒 / 附件 / 命令 / 生命周期      │
│   ├─ AccountRuntime   唤醒与休眠、会话表、空闲计时             │
│   ├─ TelegramClient   原生 Bot API（无第三方依赖）             │
│   ├─ TelegramNotifier 状态行 + 正文投递，实现 driver.Notifier   │
│   ├─ _confirm_update  入站水位推进 + 乱序保护                  │
│   └─ Gateway._process_message  组装 TurnView/Notifier/Driver   │
└───────────────┬──────────────────────────────────────────────┘
                │ 每轮构造
┌───────────────▼──────────────────────────────────────────────┐
│ muse_turn_driver.py (540 行)  单轮编排                        │
│   submit() → run() → _deliver_ready() → _finalize() → _tail() │
│   负责：seq 基线、静默判定、状态行节流、恢复等待、尾随窗口       │
└───────────────┬──────────────────────────────────────────────┘
                │ 读写
┌───────────────▼──────────────────────────────────────────────┐
│ muse_delivery.py (887 行)  传输层 + 事实层                    │
│   TurnView          把 chat_event 解析成 reply/activity/task  │
│   ChatSubscription  一条 unix socket 长连接，断线重连 + gap     │
│   SubscriptionHub   按 session 复用一个订阅，多轮 attach        │
│   TaskStore         SQLite 台账（四表），跨重启恢复             │
└───────────────┬──────────────────────────────────────────────┘
                │ AF_UNIX NDJSON
┌───────────────▼──────────────────────────────────────────────┐
│ musegadget（SDK 自带服务）→ Muse 云                          │
│   {"op":"subscribe_chat"} → ready / chat_event / error        │
└──────────────────────────────────────────────────────────────┘
```

口径：SDK 有的能力直接用（订阅协议、事件语义、终态集合、字节上限），只补 SDK 没有的三件事——跨请求的长订阅、跨重启的台账、多轮共享一条订阅。

## 3. 入站语义：至少一次 + 去重

### 3.1 水位怎么走

```
getUpdates(offset = confirmed + 1)
      │
      ├─ update_id <= confirmed        → 跳过（已确认过）
      ├─ update_id 正在处理中           → 跳过（同一次拉取重复返回）
      └─ 新 update → _inflight.add() → 处理
                          │
                          ├─ 无需处理（未授权/空消息/命令/群聊环境音）→ confirm
                          ├─ 已有同 (account, user_tg_msg_id) 的 turn     → confirm + 记 duplicate_update_ignored
                          └─ create_turn() 成功 → confirm
```

`_confirm_update()`（gw.py:862）只推进「所有更早的 update 都已落地」的水位：取 `min(inflight) - 1`，没有在途时取已完成的最大值。`_save_state()` 只写这个水位，不写「刚读到的 id」。

### 3.2 为什么不会双执行

进程崩在 `create_turn` 之后、水位落盘之前，重启后 Telegram 会重投这条 update。`TaskStore.turn_by_user_msg(account, msg_id, since_sec=3600)`（muse_delivery.py:526）查到已有 turn，就只记 `duplicate_update_ignored` 并推进水位，不会再次提交给 Muse。判重键是 Telegram 的 `message_id`，不是文本。

### 3.3 崩在「已建 turn、未拿 ACK」之间

这条路径无法自动重发：Muse 侧没有幂等键，重发会让任务执行两次。`_resume_open_turns()` 会把这类行标 `unknown`，并向对应 chat 发一条「上一条可能没送到 Muse，请重发一次」，`meta.unknown_notified` 保证只发一次。这是刻意选择的「明确告知」而不是「静默重试」。

## 4. 一次 turn 的完整序列

真实入站（turn `95a71bd4`，家服，2026-12-07 17:49，v3.1.0 时期）：

| 偏移 | 事件 | 落库 kind | 说明 |
|---|---|---|---|
| +0.4s | `ready` | `subscribed` | 主会话订阅就绪 |
| +0.9s | 采样 `last_seq=34114` | `seq_floor` | 丢弃订阅开头的状态快照 |
| +1.4s | ACK `db8593fe…` | `acked` | 拿到 muse 侧 user message id |
| +7.5s | `reply done=false` | `reply` | 正文到 |
| +7.8s | `task.status=completed` | `task` | 任务终态 |
| +10.1s | 投递成功 | `delivered` | 55 字 |
| +28.5s | 终态后静默满 20s | `settled_linger` | 进入 5 秒停机窗 |
| +34.8s | 收尾 | `settled` | `finished / task=completed / elapsed=32` |

长任务（turn `91cb2865`，673 秒）：终态在第 8.5 秒到，正文第 667.5 秒到，中间 657 秒无事件——靠 `POST_TERMINAL_QUIET_S=20` 撑住，靠 `POST_TURN_TAIL_S=1800` 接住迟到正文。

## 5. 重启恢复

```
启动
 ├─ _redeliver_pending()        扫 24h 内 finished/empty、有 reply_text、无投递记录的 turn，重发
 ├─ open_turns()
 │    ├─ submitted/resumed → 新建 Driver.resume()
 │    │      ├─ 订阅已连  → 打 seq 基线 → 释放 → 正常跑
 │    │      └─ 订阅未连  → resume_waiting → 后台最长等 600s
 │    │                       └─ 连上后打基线、重置活动时钟、解除闸门
 │    └─ 其它状态 → unknown + 通知用户重发
 └─ 进入轮询
```

`_resume_pending` 是 v3.1.2 新增的闸门：在订阅恢复之前，`_is_settled()` 直接返回 False。没有它，恢复出来的 TurnView 活动时钟为 0，静默窗口一算就「已静默很久」，turn 会在订阅回来之前被判成 `finished / 无正文`。

## 6. 状态机与台账

```
submitting ──ACK ok──► submitted ──重启接管──► resumed
     │                    │
     │ ACK 异常            │ 重启时无法接管
     ▼                    ▼
  unknown              unknown        （不自动重发，通知用户）
     │
     │ 明确拒绝
     ▼
  failed
                              ┌──► finished   （正常收尾）
  submitted/resumed ─────────┤──► empty      （终态但无正文）
                              └──► abandoned  （超过 turn_max_sec）
```

- `OPEN_STATUSES` = `submitting, submitted, resumed, unknown, running`
- `ACTIVE_STATUSES` = `submitting, submitted, resumed, running`
- `count_open()` 用后者；`unknown` 故意排除，否则 ACK 丢失的幽灵 turn 会把 VM 一直拽着不睡。

| 表 | 作用 | 关键约束 |
|---|---|---|
| `turns` | 每轮一行：账号、session、chat、提交态、终态、正文、meta | `turn_id` 主键；`(account,status)` 索引 |
| `turn_events` | 逐条时间线，`kind` + JSON `detail` | `(turn_id,id)` 索引，只追加 |
| `delivered_messages` | 已投递的 muse message_id 去重表 | `(account, muse_msg_id)` 联合主键 |
| `subscription_gaps` | 断订阅窗口，起止时间与原因 | 只能事后审计，无法回放补齐 |

## 7. 关键常量

| 常量 | 值 | 为什么 |
|---|---|---|
| `POST_TERMINAL_QUIET_S` | 20.0 | 终态可能先到、正文后到；低于它会把长任务截断 |
| `POST_TERMINAL_LINGER_S` | 5.0 | 收尾前合并窗口，接住紧跟终态的 delta |
| `POST_TURN_TAIL_S` | 1800.0 | 收尾后仍可能有迟到正文，尾随任务不占会话锁 |
| `STATUS_EDIT_INTERVAL_S` | 3.0 | Telegram 编辑限流 |
| `FIRST_STATUS_DELAY_S` | 6.0 | 快速问答不额外冒状态行 |
| `no_event_stale_sec` | 900 | 15 分钟无事件只提示，不掐断 |
| `turn_max_sec` | 21600 | 6 小时绝对上限 |
| `DEFAULT_RECONNECT_MAX_SEC` | 60.0 | 断线重连退避上限 |
| `resume_ready_max_sec` | 600.0 | 重启后等订阅的上限，超时回落到普通静默规则 |
| `MAX_REPLY_BYTES` | 64 KiB | 与 SDK 侧一致 |
| `MAX_REPLIES_PER_TURN` | 32 | 防刷屏 |
| `REPLY_QUIET_S` / `EMPTY_REPLY_GRACE_S` | 3.0 / 1.0 | 沿用 SDK |

## 8. 故障处理矩阵

| 故障 | 处理 | 代价 |
|---|---|---|
| 读到 update 后、建 turn 前崩溃 | 水位未推进 → Telegram 重投 → 正常处理 | 无 |
| 建 turn 后、水位落盘前崩溃 | 重投 → `turn_by_user_msg` 判重 → 不重复执行 | 无 |
| 建 turn 后、ACK 前崩溃 | 标 `unknown` + 通知用户重发 | 用户需重发一次 |
| 订阅断开（VM 挂起） | gap_open → 指数退避 → 恢复后 gap_close | 断线期间正文永久丢失（无回放） |
| 重启时订阅还没回来 | `resume_waiting` 闸门挡住静默判定，最长等 600s | 该会话排队变长 |
| 终态先于正文 | 20 秒静默闸门 | 收尾延后约 20 秒 |
| 收尾后迟到正文 | 30 分钟尾随任务继续投递 | 多一个轻量视图 |
| Telegram 发送失败 | 记 `deliver_failed`，`_tail()` 退避重试；重启后 `_redeliver_pending()` 补发 | 可能重复一条，不会丢 |
| 同会话并发两条 | 会话锁串行 + 「已排队」提示 | 第二条体感变慢 |
| 同一 session 多视图 | `_assign_unbound_owner()` 只让最新 attach 的认领无 parent 事件 | 老视图可能漏收，不重复 |

## 9. 审视重点（按风险排序）

1. **`_is_settled()`（driver:312 附近）**：三道门——`_resume_pending`、订阅未连时的 30 秒宽限、终态后 20 秒静默。任何一道改错都会造成「截断」或「挂死」。
2. **`_confirm_update()`（gw.py:862）**：水位只能单调前进，且必须等 `min(inflight)`。`getUpdates` 的 offset 一旦越过未处理的消息，Telegram 永久丢弃。
3. **`turn_by_user_msg()` 的 1 小时窗口**：窗口过短会在长时间停机后重复执行；过长会把用户「重发同一条消息」误判成重投（Telegram 的 message_id 不同，实际不会撞）。
4. **`submit()` 的 seq 基线**：只在订阅已 ready 时打基线；新侧会话首条消息时依赖 ACK id 认领，评审请确认不会误收上一轮事件。
5. **`_deliver_ready()` 先发送后记账**：崩溃窗口内是「重复」而不是「丢失」，刻意取舍。
6. **`TaskStore`**：单连接 + `threading.Lock`，所有读写都在事件循环里同步执行，当前量级够用，不是高并发设计。

## 10. 代码地图

`tg_muse_ondemand_gateway.py`
- 124-168 配置模型（`AccountConfig` / `GatewayConfig`）
- 231-313 `load_config`（`turn_db` / `no_event_stale_sec` / `turn_max_sec` / `telegram_api_base`）
- 366-524 `TelegramClient`（原生 HTTP）
- 581-780 `AccountRuntime`（唤醒/休眠/会话表/群聊上下文）
- 781-849 `TelegramNotifier`
- 851-905 `Gateway.__init__` / 水位字段 / `_confirm_update`
- 906-935 `_save_state`（只写确认水位）
- 1312-1560 `_process_message`：唤醒 → 附件 → 会话锁 → 判重 → 建 turn → confirm → Driver.run
- 1690-1780 `_poll_account`、`_resume_open_turns`、`_redeliver_pending`

`muse_turn_driver.py`
- 107-177 `submit()`：订阅 → 基线 → 发消息 → ACK 记账
- 198-240 `resume()` / `_release_when_ready()`：恢复等待闸门
- 245-305 `run()`：主循环
- 306-360 `_tail()`：收尾后尾随 + 退避重发
- 362-390 `_is_settled()`
- 393-425 `_deliver_ready()`
- 430-500 状态行同步与节流
- 500-540 `_finalize()`

`muse_delivery.py`
- 96-318 `Reply` / `TurnView`
- 319-367 schema 与状态集合
- 371-560 `TaskStore`（含 `turn_by_user_msg`、`undelivered_finished`）
- 560-720 `ChatSubscription`（重连、gap、hold/release、多视图认领）
- 720-810 `SubscriptionHub`
- 810+ `ack_ids`、`send_without_wait`

## 11. 部署与回滚

```bash
python3 -m py_compile gw.py muse_delivery.py muse_turn_driver.py
install -m 644 gw.py               /opt/telegram-muse-bridge/gadget-gateway/tg_muse_ondemand_gateway.py
install -m 644 muse_delivery.py    /opt/telegram-muse-bridge/gadget-gateway/muse_delivery.py
install -m 644 muse_turn_driver.py /opt/telegram-muse-bridge/gadget-gateway/muse_turn_driver.py
systemctl restart tg-muse-gateway
```

回滚：每台保留 `.bak-20261207-v311`（上一版）与 `.bak-20261207-v306`（v3.0.6）。`muse_delivery.py` / `muse_turn_driver.py` 是 v3.1.x 新文件，回滚到 v3.0.6 后不再被引用。

## 12. 测试与验收

| 套件 | 数量 | 环境 | 结果 |
|---|---|---|---|
| `tests/test_turn_driver.py` | 13 项状态机 | Windows + Linux | 全绿 |
| `tests/test_socket_io.py` | 4 项 socket | 仅 Linux | 全绿 |
| `tests/test_gateway_offset.py` | 8 项水位/判重 | Windows + Linux | 全绿 |
| `tests/inject_faults.py`（A–E） | 5 项真实进程故障注入 | 家服 | 全 PASS |

`inject.py` 用假 Bot API + 假 unix socket 跑**真实网关进程**，不接触线上 bot。运行方式见 `tests/inject_faults.py` 文件头注释。

## 13. 已知缺口

1. `voice_entry.py:156` 仍是 `send_and_wait(wait_sec=50)`，语音入口没走新通道。
2. Muse 无回放接口，断线窗口内正文无法补齐，只能记 `subscription_gaps`。
3. 入站只做到「至少一次 + 判重」；若 Telegram 重投一条已被用户手动删除的消息，仍会正常处理（无可判定的重复）。
4. Telegram 侧未做消息合并，超长回复按 4096 字符切片，分片间无序号。
5. 状态行文案是 Muse 英文原文，未做中文映射。
6. 短问答会多一条「⏳ 活动 → ✅ 完成」状态行，是否改成 15 秒内收尾直接删状态行尚未定。

