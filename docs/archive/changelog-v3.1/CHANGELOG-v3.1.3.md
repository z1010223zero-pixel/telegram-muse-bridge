# v3.1.3 修复清单（对应巴巴 2026-12-07 评审的 9 条 P0）

基线：v3.1.2（sha256 网关 194608dd…）。本版只修 P0 与少量低成本 P1，不改 Telegram 呈现层。

## P0

1. **已完成 update 反复派发 / 忙轮询** — `tg_muse_ondemand_gateway.py` `_poll_account`
   - 跳过条件增加 `_done_updates`；整批都是已知 id 时 `sleep(1.0)` 节流，避免 long-poll 立即返回形成空转。
   - 新增 `processed_updates` 持久表：confirm 时落盘，重启后重投的 update（含 /new 等命令）先查 `was_processed` 再决定派发，命令不再重复执行。

2. **失败 update 被水位越过 / 永久钉住水位** — `_guard_update` / `_confirm_update` / `_process_message`
   - 失败 id 从 inflight 移入 `_retry_updates`（仍阻塞水位），按 `2s×失败次数` 退避，靠 Telegram 重投重新派发；连续 3 次才 confirm 并通知用户重发。
   - 水位 = `min(inflight ∪ retry) - 1`，失败 id 不会被更晚的 confirm 越过。
   - `_process_message` 所有终局路径都 confirm：附件保存失败、唤醒超时显式 confirm；其余异常向上抛给 guard 重试，不再吞掉后钉死水位。

3. **判重键缺 chat_id、1 小时窗口不够** — `muse_delivery.py` `turn_by_user_msg`
   - 键改为 `(account, chat_id, user_tg_msg_id)`，去掉时间窗口；新增 `idx_turns_dedup` 索引。
   - 判重提前到唤醒/下载/排队提示之前（`_process_message` 早段），internal 审批回执也走同一判重。

4. **订阅 readline 只有 64 KiB 上限** — `muse_delivery.py` `_connect_once`
   - `open_unix_connection(..., limit=MAX_SOCKET_LINE=4 MiB)`，与发送侧对齐；大 NDJSON 不再断订阅记 gap。

5. **断订阅 / 恢复超时被误判「无正文结束」** — `muse_turn_driver.py` `_is_settled` / `_release_when_ready` / `run`
   - 断订阅改为硬闸门：`_subscription_ok()` 为 False（resume 未决或 socket 未连）时 `_is_settled` 恒 False，去掉 30 秒静默宽限。
   - `run()` 的 empty 提前收尾分支同样受 `_subscription_ok()` 约束。
   - 恢复超时不再回落普通规则就收尾：重置活动时钟，收尾仍要求「已连接 + 静默」；`turn_max_sec` 仍是硬兜底。

6. **正文未及时落盘、补发按 turn 一刀切** — `muse_delivery.py` `turn_replies` 表 / `muse_turn_driver.py` `_deliver_ready` / `gw.py` `_redeliver_pending`
   - 新增 `turn_replies`：每条 reply 一变化即 `save_reply`（`_feed_view` 与 `_record` 两处）。
   - resume 时 `load_replies` 重建 view，并按 `delivered_messages` 标记已发，正文不因重启丢失。
   - 只有 `done` 的 reply 才记 delivered；final 时未 done 的 partial 发出但不记账，done 后只补发增量（`_partial_sent`）。
   - 补发改为按 message 粒度 `undelivered_replies()`（最旧优先），并新增 `_redelivery_loop` 每 300s 周期扫描；保留旧 turn 级兜底（仅对无 turn_replies 的历史行）。

7. **parentless status 被所有 view 同时消费** — `muse_delivery.py` `TurnView._status`
   - 无 parent 的 status 只给 owner（`only_turn_on_session`）；tail 旧视图不再被新终态/running 影响。
   - 已知本任务 task_id 后，外来 task 的 running/terminal 一律忽略；`task_id` 落 turns 表，resume 恢复，避免快照旧终态提前收尾。

8. **resume 期间 hold 的真事件被 seq_floor 丢掉** — `muse_turn_driver.py` `resume` / `_arm_floor` / `_release_when_ready`
   - baseline 在 hold/attach **之前**捕获（`last_seq`, `last_row_seq`），floor 用该 baseline，不再取 sleep 后的 last_seq；held 的本轮 bound 事件 seq>baseline 必然存活。
   - 镜像 SDK 双语义序列：message 行与 status/delta 分开计 seq（`last_row_seq` / `row_floor` / `row_start`），floor 不会误杀低 row-seq 的完成行。

9. **callback 先副作用后 confirm，重投双执行审批** — `gw.py` `_process_callback` / `muse_delivery.py` `callbacks` 表
   - 解析出 verdict 后、任何 answer/edit/internal 提交之前先 `note_callback`（唯一键 account+callback_query_id）；重投命中即跳过副作用只 confirm。
   - internal 审批回执也走 `(account, chat_id, msg_id)` 判重。

## 顺带修复的低成本 P1
- submit 失败（unknown/rejected/invalid）统一 `sub.detach`，死视图不再吞 unbound 回复。
- `deadline_override` 在订阅恢复且有活动后清除，长任务不再被 900s 误杀。
- `TurnView.acknowledge` 与 `ack_ids` 统一解析 response/result/flat 三种包裹，view 与 DB 的 user_ids 不再口径不一致。
- `_save_state` 写 tmp 后 fsync 文件与目录；关停先 drain/cancel handler 任务再关 hub/store。

## 已知边界（未改，与评审一致）
- Muse 无回放接口，断线期间正文永久丢失，只记 `subscription_gaps`。
- create_turn 后、ACK 前崩溃不自动重试（无幂等键），标 unknown 并提示用户重发。
- `voice_entry.py` 仍旧通道；Telegram 状态行流式编辑/富文本呈现未开始。