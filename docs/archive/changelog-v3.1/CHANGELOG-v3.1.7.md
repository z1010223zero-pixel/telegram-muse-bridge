# CHANGELOG — Muse 网关 v3.1.6 → v3.1.7

本版修复巴巴 v3.1.6 复审的两条新 P0（P0-1 判重误关未 acked outbox、P0-2 waiter 超时无 arm release），并补齐其要求的四类回归测试。v3.1.6 的 P0-6 已被巴巴确认修复，本版保持。双平台单测 + 五项故障注入实测通过，已部署家服/A1/GCP 三台。

## 修复

### P0-1 判重分支误关未 acked 的 callback outbox
- 新增共用 helper `Gateway._close_outbox_if_delivered`：仅当 `submit_state=acked` 或 status ∈ {submitted,running,resumed,finished,empty} 才 `on_submitted` 关闭 outbox；submitting/pending/rejected/unknown 一律保留 pending。两处判重分支（session_lock 前早段 + session_lock 内）统一走该 helper。
- callback sweep 改状态分流：delivered→mark submitted；in-flight→跳过等下轮；rejected→`bump_callback_attempt` 后用绑定 `(callback_query_id, attempt)` 的新判重键 `approval_dedup_id`（稳定负整数，不与真实正 msg_id 冲突）重投，卡片真实 msg_id 仍用于 reply 线程；unknown→`mark_callback_unknown`（submitted=2 终态，区别于 submitted=1）并向 chat 发含 approval_id 的人工核对通知后停 sweep。
- `_process_message` 新增 `dedup_msg_id` 参数：判重与 create_turn 用该键，reply_to 仍用真实 msg_id。live 审批路径绑定 attempt=0 键；sweep 对 attempt=0 额外回查 legacy 真实 msg_id 键，避免升级后把已处理 verdict 重投。
- store 新增 `attempt` 列迁移、`mark_callback_unknown`、`bump_callback_attempt`；`note_callback` 对 submitted=2 返回 False（不再重投）。

### P0-2 `_release_when_ready` 超时无 arm release（fail-open 延后 600s）
- 移除无条件 `finally: sub.release`。仅在 `_arm_floor` 成功后 release；arm 异常则 detach + 标 unknown（不释放未 arm hold）。
- 超时分支保持 hold + `_resume_pending=True` + 硬闸门，由 turn deadline/detach 收尾，绝不把未 arm 的 held/后续 snapshot 喂给 view。
- submit 未 ready 但 wait_ready(10) 成功路径同样包裹 arm：失败 detach + unknown，成功才 release。

## 回归测试（巴巴 P1-1 要求的四类）
- `test_dedup_outbox_state_matrix`：acked/rejected/submitting/unknown 判重分流（delivered 关、其余保留）。
- `test_approval_dedup_id_stable_negative` / `test_callback_unknown_terminal_and_attempt`：新判重键稳定负值、attempt 递增、unknown 终态退出 pending。
- `case_submit_not_ready_then_ready`：submit 未 ready 保持 hold→重连 arm→release，held bound reply 存活。
- `case_submit_waiter_timeout_keeps_hold`：waiter 超时不 release、_resume_pending 保持、未 arm snapshot 不泄漏。
- 保留 `test_partial_leading_whitespace_raw_prefix`（P0-6 raw 前缀闭环）。

## 实测（2026-12-07 23:55–23:59 CST）
- 单测：offset 21 / driver 20 / socket 4，Windows + Linux 双跑 OK。
- 五项故障注入 A–E 全 PASS（`/tmp/gw-inject-all-v317.log`）。
- 三台部署 sha256 一致（gw cf610ac3… / delivery 171ecb40… / driver 77cd77c4…），备份 `.bak-20261207-v316`，部署前 OPEN turns 与 pending callbacks 均空，restart 后 active + banner v3.1.7。

## 本版未修（留 P1 / 下一轮）
- P1-2 升级前 strip 坐标存量 sent_prefix 会整条重发一次（随后 raw 闭环，不无限重发；可接受，发布说明已注明）。
- 上轮 P1 仍未修：重连布尔边沿、多 task_id/无 id 终态、callback per-callback claim/ambient/legacy 饿死、_redeliver_pending/tail per-message claim、FakeSub seq 镜像。
- 多 chunk 整条重发、关停未 drain tail/resumed、deadline_override 断线无活动到期 abandon、voice_entry 旧通道、Telegram 状态行流式/富文本未做。