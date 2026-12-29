# v3.1.5 修复清单（对应巴巴 v3.1.4 复审的 3 条 P0 + 部分 P1）

基线 v3.1.4。本轮修掉复审判定仍 fail-open / 误标 submitted / 坐标错位的三条 P0。

## P0

1. **resume baseline=0 fail-open，快照旧事件被认领** — `muse_turn_driver.py` `resume` / `_release_when_ready`
   - 不再 pre-hold 捕获 (0,0) baseline；改 `baseline=None`，在 ready 后由 `_arm_floor` 捕获**重连快照之后**的 last_seq/last_row_seq 再 arm floor。
   - 配合 v3.1.4 的 bound 豁免：快照里的 unbound 旧 status/reply（seq≤post-snapshot floor）被过滤，本轮 bound 正文必存活。submit 未 ready 路径同理由 _arm_floor 的 0.4s 稳定窗口覆盖。

2. **callback 以「turn 存在」标 submitted，吞掉提交失败的 verdict** — `gw.py` `_process_message` / `_process_callback` / `_sweep_pending_callbacks`
   - 新增 `on_submitted` 钩子：仅在 `driver.submit()` 返回 ok（acked）时调用，此刻才 `mark_callback_submitted`；rejected/unknown/ack_invalid 不标记，保持 pending。
   - internal 审批回执绕过 group ambient 路由（`outcome="DIRECT"`），不再被当群上下文消费。
   - 启动即 sweep 一次（`_resume_open_turns`），不等 300s；sweep 每条以独立 task 投递，长审批 turn 不阻塞 redelivery loop 与其他 pending；submitted 在 ack 时即标，不等整轮。
   - 旧迁移行 chat_id=NULL 不再静默标 submitted，改告警隔离待人工核对。

3. **partial sent_chars 与 DB 原文坐标不一致** — `muse_delivery.py` `turn_replies.sent_prefix` / `muse_turn_driver.py` / `gw.py`
   - 改存**已发前缀文本** `sent_prefix`（非字符数），与原文同坐标系；`save_reply` 发现新文本不以旧前缀开头即重置 sent_prefix/sent_chars。
   - `undelivered_replies` 在 Python 侧按 `full.startswith(prefix)` 判定未发后缀，前缀失配重置为整段重发；`_redeliver_pending` 与 driver 同口径。

## 顺带修复的 P1
- P1-1 driver.submit 把**完整 ack** 传给 acknowledge（不再预选 truthy 无 id 的 response），与 ack_ids 同口径，已提交 turn 不再被误判 ack_invalid。
- P1-3 callback sweep 独立 task + ack 即标 submitted（见 P0-2）。
- P1-4 旧 callbacks 迁移行告警隔离（见 P0-2）。

## 回归测试（新增/更新）
- offset：partial 前缀坐标与原文一致、失配重置（test_partial_prefix_coordinate_matches_raw_text）；partial 未发后缀可恢复且不记 delivered（更新为 sent_prefix 口径）。（17 项）
- driver：bound reply 豁免 floor、running task_id 落盘拒外来终态、resume floor 保 held bound。（18 项）

## 已知边界（未改，列下一轮）
- 多 running task 只持久化最后一个 task_id（P1-6）；tail 与 sweep 无 per-message claim 锁（P1-7）；
  重连静默重置依赖轮询观察 False→True（P1-5）；post-confirm turn 异常无进程内恢复调度（P1-2）；
  多 chunk 整条重发；关停未统一 drain tail/resumed；deadline_override 断线无活动到期 abandon。
- Muse 无回放；create_turn 后 ACK 前崩溃不重试改提示重发；voice_entry 仍旧通道。