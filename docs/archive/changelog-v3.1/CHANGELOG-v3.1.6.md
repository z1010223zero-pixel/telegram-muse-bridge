# CHANGELOG — Muse 网关 v3.1.5 → v3.1.6

本版针对巴巴 v3.1.5 复审的剩余 3 个 P0（P0-2 callback 重投判重吞掉、P0-3 submit 未 ready fail-open、P0-6 sent_prefix 坐标不一致）逐条修复。双平台单测 + 五项故障注入实测通过，已部署家服/A1/GCP 三台。

## 修复（对应 v3.1.5 剩余 P0）

### P0-2 callback sweep 重投被 turn 判重吞掉
`_process_message` 的两处判重分支（session_lock 前早段 + session_lock 内）现在都调用 `on_submitted(existing turn_id)` 关闭对应 outbox；对非 acked 的既有 turn 额外告警。这样被拒/未知 task 的 verdict 重投后，sweep 经判重路径仍能 mark submitted，不再永久 pending、每 300s 空 spawn。

### P0-3 submit 未 ready 路径未 arm floor、fail-open
driver `submit` 不再在 `wait_ready(10)` 失败后立即 release hold。ready 落地则 `_arm_floor(sub,"submit",None)`（post-snapshot seq，bound 豁免）后 release；仍未 ready 则保持 hold + `_resume_pending=True`，后台 `_release_when_ready` 在重连 ready 后 arm，与 resume 同口径。snapshot 不再以 seq_floor=0 fail-open 声称完整。

### P0-6 sent_prefix 存 strip 后文本与 DB 原文坐标不一致
`_deliver_ready` 改用 RAW `reply.text` 比对/切片，只对要 publish 的后缀 strip；`_partial_sent`/`note_partial_sent` 存原文前缀；`_redeliver_pending` 存 `full`（非 strip）；resume 按 raw sent_prefix 重建。带前导空白的部分正文补发可正确闭环，不再每 300s 重发整条。

## 回归测试
- `test_partial_leading_whitespace_raw_prefix`：前导空白正文存 raw 前缀、后缀切片正确、第二次 sweep 闭环、非 done 不标 delivered。

## 实测（2026-12-07 23:34–23:38 CST）
- 单测：offset 18 / driver 18 / socket 4，Windows + Linux 双跑 OK。
- 五项故障注入 A–E 全 PASS（`/tmp/gw-inject-all-v316.log`）。
- 三台部署 sha256 一致（gw 1be3f45c… / delivery 203e7c66… / driver 2590b9dc…），备份 `.bak-20261207-v315`，restart 后 active + banner v3.1.6。

## 本版未修（留 P1 / 下一轮）
- 重连静默重置仍依赖轮询观察布尔边沿（P1-1）；多 running task 仅持久化最后一个 task_id + 无 id 终态可穿透（P1-2）；callback sweep 无 per-callback claim、internal 仍可能消费 ambient、legacy pending 饿死（P1-3）；_redeliver_pending/tail 无 per-message claim（P1-4）；_arm_floor 写库异常卡死 resume（P1-5）；FakeSub 不镜像真实 seq 更新（P1-6）。
- 多 chunk 整条重发、关停未 drain tail/resumed、deadline_override 断线无活动到期 abandon、voice_entry 旧通道、Telegram 状态行流式/富文本未做。