结论：**可以合并**

静态审查完成，未执行包内代码、未连真实 Telegram/Muse、未核线上部署。包内三模块 sha256 与验收记录一致（gw `cf610ac3…` / delivery `171ecb40…` / driver `77cd77c4…`）。上轮 2 条 P0 均已真正修复，无新 P0。

**两条核验**

1. **P0-1 已修复**：`gw.py:1464-1485` 共用 helper 仅在 `submit_state=acked` 或 status ∈ {submitted,running,resumed,finished,empty} 时 `on_submitted`，两处判重分支（`gw.py:1575`、`gw.py:1668`）都走它。sweep 状态分流完整（`gw.py:2206-2236`）：delivered 关 outbox、in-flight 等下轮、rejected 经 `bump_callback_attempt` 用 `approval_dedup_id(cq_id,attempt)` 新键重投、unknown 落 `submitted=2` 终态并通知。`dedup_msg_id` 与真实 msg_id 的 reply 线程已分离（`gw.py:1497-1503,1677,1683-1686`），attempt=0 时 legacy 真实 msg_id 回查在 `gw.py:2200-2205`，attempt 列迁移在 `muse_delivery.py:504-514`，`note_callback` 对终态返回 False（`muse_delivery.py:684-685`）。
2. **P0-2 已修复**：`muse_turn_driver.py:292-323` 已移除无条件 `finally: release`，仅 `_arm_floor` 成功后 release，arm 异常 detach+unknown，超时保持 hold 与 `_resume_pending` 硬闸门；submit 未 ready 但 `wait_ready(10)` 成功路径同样包裹 arm（`muse_turn_driver.py:189-201`）。超时 hold 不 fail-open、也不永久泄漏：submit 路径由 900 秒 `deadline_override`、resume 路径由 `turn_max_sec` 收尾，finalize 后 tail 到期 detach。raw 前缀口径未动，保持闭环。

**问题清单（均为 P1，不阻塞合并）**

**P1-1 arm 异常处理还有两个未包裹的调用点，且 handler 先写 event 可能阻断 detach**
- 位置：`muse_turn_driver.py:140-144`（submit pre_ready）、`283-286`（resume connected）未包裹；已包裹的两处 handler 在 `195-200`、`305-310` 先 `store.event` 再 detach
- 触发：`_arm_floor` 唯一现实的异常源是末尾 `store.event` 写库失败（`232-235`）。pre_ready 路径异常发生在发送前，verdict 未送出、turn 停在 submitting，sweep 永远按 in-flight 等待，hold/view 泄漏且 `count_open` 把 VM 钉在唤醒状态；resume 路径异常后 run 不启动、无 deadline 收尾，hold 永久累积。handler 里若同一 DB 故障持续，`store.event` 先抛，detach 根本执行不到。
- 最小改法：四个 arm 调用点统一包裹；detach 放 `finally` 或最先执行，event/update 改 best-effort。

**P1-2 unknown 先终态后通知，通知失败会静默**
- 位置：`gw.py:2214-2229`
- 触发：`mark_callback_unknown` 与 event 先落盘，`send_message` 失败被吞（或 event 抛错使通知根本不发），row 已退出 pending、`note_callback` 返回 False。
- 后果：审批可能已执行却无人被告知需人工核对，终态化 defeating 了通知的目的。
- 最小改法：通知成功后再 mark unknown，或保留 pending 加 notified 标记重试；event 改 best-effort。

**P1-3 rejected / 建 turn 前失败的重试无上限、无退避**
- 位置：`gw.py:2230-2266`，周期 300 秒（`2270-2284`）；每次 rejected 还向 chat 发一条 ⚠️（`1720-1729`）
- 触发：Muse 持续 rejected（如 session 已失效），或 spawn 在建 turn 前反复失败（唤醒超时等）。
- 后果：attempt 与 turn 行无限累积、每 5 分钟一条错误消息刷屏，永不终态。
- 最小改法：设最大 attempt（如 5 次）后转 unknown 终态+人工通知，并加指数退避。

**P1-4 waiter 超时后重连不再 arm，held 事件持续累积**
- 位置：`muse_turn_driver.py:292-323`；held 累积 `muse_delivery.py:1044-1049`；resume 会话锁 `gw.py:2286-2295`
- 触发：600 秒 waiter 超时后才重连。无人再 arm/release，bound reply 也被 held 到 deadline；resume 路径会话锁最长占 `turn_max_sec`（默认 6 小时），期间该 session 的事件全进 held 列表。
- 后果：不 fail-open、不永久泄漏，但活性与内存代价偏大。
- 最小改法：waiter 持续等到 deadline/detach 为止，或超时直接 detach+unknown；held 列表设上限。

**P1-5 sweep 状态机本身无集成测试**
- 位置：`test_gateway_offset.py:293-342` 只测 helper 与 store 层；`test_turn_driver.py:589-637` 测 waiter 路径，未覆盖 `wait_ready(10)` 成功后 arm 失败
- 触发：`_sweep_pending_callbacks` 的 rejected bump 重投、legacy 回查、unknown 通知、in-flight 等待均无用例，P1-2/P1-3 正是这类路径漏检。
- 最小改法：补 sweep 四状态分流与 legacy 回查的集成用例，及 wait_ready arm 失败 detach 用例。

上轮列明的未修 P1（strip 坐标存量、重连边沿、多 task_id、per-callback claim 等）本轮未重复判定。