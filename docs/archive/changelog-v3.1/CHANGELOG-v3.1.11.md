# v3.1.11 · 巴巴 v3.1.10 复审三条 P1 修复

## 行为变化

1. **waiter overflow 检测切片降到 1 秒**
   - `_wait_for_arm()` 与 `_release_when_ready()` 的 `wait_ready()` 最长等待由 30 秒降为 1 秒。
   - pre-ready 已 overflow 但 ready 永不到达时，fail-closed / detach / 通知最长约 1 秒内发生，不再声称“立即”但实际等待 30 秒。

2. **SQLite execute 失败测试先证明事务已回滚**
   - UPDATE 被 trigger 拒绝后，测试先断言 `not store._db.in_transaction`，再清理 trigger 并立即 `advance_callback` / `create_turn`。
   - 避免测试自身 `commit()` 掩盖生产代码 rollback 回归。

3. **FakeSub 与真实 ChatSubscription 语义对齐**
   - `wait_ready()` 改为 ready event / timeout 语义，不再 0.01 秒轮询。
   - overflow 后后续事件直接丢弃，不重新进入 held 缓冲。
   - `detach()` 后重新分配 unbound owner。
   - `release()` 走与真实 `_feed_view()` 一致的持久化、异常隔离和 `changed` 通知路径。
   - post-ack 与 resume 用例新增 `load_replies()` 落盘断言；新增 detach owner 恢复用例。

## 测试

### Windows / Python 3.13.16

- offset：21/21
- sweep：15/15
- driver：32/32
- 合计：68/68
- Windows 无 `AF_UNIX`，socket 套件未运行。

### Linux / Python 3.14.4

- offset：21/21
- sweep：15/15
- driver：32/32
- socket：5/5
- 合计：73/73（含 socket）。
- A–E 故障注入：5/5 PASS。
- 日志：`/tmp/gw-inject-all-v3111.log`，最终行 `RESULT {"A": true, "B": true, "C": true, "D": true, "E": true}`。

### 已知测试噪声

- Linux 旧 offset 测试在 Python 3.14 下仍会打印测试账本未关闭的 `ResourceWarning`；21 项全部通过，警告来自旧测试清理路径。
- A–E 注入中的 fake Bot API 在 gateway 被 kill 时打印 `BrokenPipeError`，属于测试服写入已断开发送方的预期现象；五个场景均 PASS。

## 部署与复审边界

- 2026-12-08 已部署家服 / A1 / GCP 三台生产节点，banner 与三模块 hash 已验证；备份后缀 `.bak-20261208-v3110`。
- 巴巴 v3.1.11 复审结论：需修改、无 P0；已部署版无需仅因 P1 立即回滚，但合并前应修完。复审提出 2 条更细 P1，由 v3.1.12 处理。
- 尚未连接真实 Telegram/Muse 做端到端验收。
- v3.1.11 未推送 GitHub、未开 PR、未合并。
