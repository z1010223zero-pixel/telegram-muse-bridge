# v3.1.12 · 巴巴 v3.1.11 复审两条 P1 修复

## 行为变化

1. **post-ack 等待 ready 改为 1 秒切片循环**
   - 非 pre-ready 路径拿到 ACK 后的 `wait_ready(10.0)` 改为总 deadline 10 秒、单次切片不超过 1 秒的循环。
   - 每轮等待前、ready 返回后、等待超时后均检查 held overflow；命中立即 `_fail_tracking()` 并返回失败，不再最长延迟 10 秒。

2. **waiter 时序用例改为先阻塞再注入 overflow**
   - `submit()` 返回后先 `await asyncio.sleep(0.05)`，确认 waiter task 已首次运行并阻塞在 `wait_ready()`，再喂 overflow 并计时。
   - 新增 `_wait_for_arm()` 与 post-ack 两条“已阻塞时发生 overflow”的用例，均断言约 1 秒内 fail-closed。

3. **FakeSub overflow 顺序与 account 对齐真实订阅**
   - overflow 检查移到 held 判断之前；overflow 后即使先 `release()` 再 `feed()`，事件也会被丢弃。
   - `FakeSub` / `FakeHub` / `NotReadyHub` 增加 account 参数，默认与测试 turn 的 `t` 对齐。
   - post-ack / resume 的 `load_replies()` 断言同时检查 account 与 text。
   - 新增 release-after-overflow 不落盘用例。

## 测试

### Windows / Python 3.13.16

- offset：21/21
- sweep：15/15
- driver：35/35
- 合计：71/71
- Windows 无 `AF_UNIX`，socket 套件未运行。

### Linux / Python 3.14.4

- offset：21/21
- sweep：15/15
- driver：35/35
- socket：5/5
- 合计：76/76（含 socket）。
- A–E 故障注入：5/5 PASS。
- 日志：`/tmp/gw-inject-all-v3112.log`，最终行 `RESULT {"A": true, "B": true, "C": true, "D": true, "E": true}`。

### 已知测试噪声

- Linux 旧 offset 测试在 Python 3.14 下仍会打印测试账本未关闭的 `ResourceWarning`；21 项全部通过，警告来自旧测试清理路径。
- A–E 注入中的 fake Bot API 在 gateway 被 kill 时打印 `BrokenPipeError`，属于测试服写入已断开发送方的预期现象；五个场景均 PASS。

## 部署与复审

- 2026-12-08 已部署三台生产节点，服务均为 active；三模块 hash 与本轮验收记录一致。
- 2026-12-08 已提交巴巴通过 side chat 复审；结论：**可以合并，无 P0/P1**。
- 未连接真实 Telegram/Muse 做端到端验收。
- 复审原文：`baba-review-v3112.md`（本地工作区）。
