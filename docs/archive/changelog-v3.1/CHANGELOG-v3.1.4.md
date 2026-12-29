# v3.1.4 修复清单（对应巴巴 v3.1.3 复审的 6 条 P0 + 部分 P1）

基线 v3.1.3。本轮修掉复审仍判定可触发的丢失/钉死/误认领路径，并补回归测试。

## P0

1. **confirm 后异常把水位永久钉死** — `gw.py` `_guard_update` / `_confirm_update`
   - guard 捕获异常时先判断 `upd_id <= confirmed` 或 `was_processed`：已 confirm 的 id 不再入 retry（Telegram 不会重投），改由 resume/补发恢复 turn。
   - `_confirm_update` 清除所有 `<= confirmed` 的陈旧 retry id，水位不再被钉住。

2. **callback verdict 先记账后提交、失败即永久丢失** — `muse_delivery.py` callbacks outbox / `gw.py` `_process_callback` / `_sweep_pending_callbacks`
   - callbacks 表增 `submitted/chat_id/thread_id/msg_id/actor`；`note_callback` 改为 outbox：未 submitted 返回 True（需投递，含崩溃后重投），已 submitted 返回 False（跳过）。
   - 仅当 verdict 的 turn 落盘（`turn_by_user_msg` 命中）才 `mark_callback_submitted`；internal 调用传入 `upd_id`，水位在 create_turn 即推进，不再等整轮。
   - 新增 `_sweep_pending_callbacks`（随 300s 周期）重投 pending；synthetic 复用卡片 (chat_id,msg_id)，靠判重避免重复 turn。

3. **重启 resume baseline=0 fail-open，快照旧事件被认领** — `muse_delivery.py` `feed`
   - bound 事件（parent ∈ user_ids）豁免 seq_floor：本轮正文即使 baseline 未知/为 0 也必存活；floor 只过滤 unbound/status。

4. **running task_id 没落盘，resume 后认领旧终态** — `muse_delivery.py` `_status`
   - running 时也 emit `("task","running",task_id)` 并经 `_feed_view` 落 turns.task_id；resume 恢复后拒外来 task 终态。

5. **重连后静默时钟不重置，重连瞬间误判无正文收尾** — `muse_turn_driver.py` `run`
   - 跟踪 `_prev_conn_ok`；订阅 False→True 时重置 `view.last_activity=now`，静默窗口从重连起算。

6. **partial 正文失败/未 done 补发不闭环、全文重复** — `muse_delivery.py` `turn_replies.sent_chars` / `muse_turn_driver.py` / `gw.py` `_redeliver_pending`
   - 新增 `sent_chars` 持久列 + `note_partial_sent`；partial 发出即落盘已发长度。
   - resume 从 `sent_chars` 重建 `_partial_sent`；`undelivered_replies` 改为「未发后缀」口径（done 未发 + partial 已发前缀），补发只发 suffix，done 才 note_delivered。

## 顺带修复的 P1
- P1-2 失败计数键改 `(account, upd_id)`，跨账号不串扰。
- P1-3 `save_reply` 冲突时更新 `turn_id`，旧文本不再挂错 turn。
- P1-4 `acknowledge` 与 `ack_ids` 统一「选第一个带 id 的包裹」，view/DB 口径一致。
- P1-5 `_feed_view` 的 `store.event` 异常只记日志，不再撕掉整条订阅。

## 回归测试（新增）
- offset：confirm 后异常不钉水位、失败计数按账号隔离、callback outbox pending/submitted、partial 未发后缀可恢复且不记 delivered。（16 项）
- driver：bound reply 豁免 floor、running task_id 落盘且拒外来终态。（18 项）

## 已知边界（未改）
- Muse 无回放；create_turn 后 ACK 前崩溃不重试改提示重发；voice_entry 仍旧通道。
- 多 chunk 发送失败仍整条重发（P1-6）；关停未统一 drain tail/resumed 任务（P1-8）；deadline_override 断线无活动到期仍 abandon（P1-7）——列为下一轮。