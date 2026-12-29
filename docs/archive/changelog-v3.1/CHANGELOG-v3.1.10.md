# v3.1.10 · 巴巴 v3.1.9 复审五项 P1 修复

## 行为变化

1. **held 缓存状态在重入时保留**
   - `ChatSubscription.hold()` 仅在首次创建该 turn 的 held entry 时清零字节计数和 overflow 标记；重复 `hold()` 不再清掉已有计数与标记。
   - 修复 before-arm 洪泛被后续 `hold()` 重置的问题。

2. **断线 waiter 期间 overflow 立即 fail-closed**
   - `_wait_for_arm()` 与 `_release_when_ready()` 在每轮、`wait_ready()` 返回后检查 held overflow。
   - overflow 时清除 tracking、标记 `unknown` 并通知，不再等到订阅恢复。

3. **孤立 surrogate 不再撕掉订阅**
   - held 事件字节统计改用 `json.dumps(event, ensure_ascii=True).encode("ascii")`，不会因 `ensure_ascii=False().encode("utf-8")` 遇到孤立 surrogate 抛 `UnicodeEncodeError`。
   - 真实 socket 测试确认订阅保持连接，surrogate 在正文 `strip_controls()` 时被移除。

4. **resume 的 arm 断线使用整轮 deadline**
   - resume 已连接但 arm 窗口断线时，不再设置 900 秒 `deadline_override`，直接启动使用整轮 `turn_max_sec` 的 ready waiter。
   - 新增假时钟用例：901 秒后恢复，held bound reply 仍按整轮 deadline 正常送达。

5. **SQLite 手写事务统一异常 rollback**
   - 初始化迁移、update/event、forget_delivery、gap_open/gap_close、note_processed、save_reply、note_partial_sent 改为连接上下文事务。
   - `note_delivered` 也使用连接上下文；仅 `IntegrityError` 返回 False，其它异常 rollback 后抛出。
   - 新增真实 SQLite 注入：UPDATE execute 失败与 COMMIT 被拒后，立即 `advance_callback` / `create_turn` 均可继续写入，不会卡在事务内。

## 测试

### Windows / Python 3.13.16

- offset：21/21
- sweep：15/15（新增 execute/commit 故障 rollback 用例）
- driver：31/31（新增 post-ack held 跨断线、waiter overflow、resume 901 秒 deadline 用例）
- 合计：67/67
- Windows 无 `AF_UNIX`，socket 套件未运行。

### Linux / Python 3.14.4

- offset：21/21
- sweep：15/15
- driver：31/31
- socket：5/5（含 held 上限与 surrogate 真实订阅用例）
- A–E 故障注入：5/5 PASS
- 日志：`/tmp/gw-inject-all-v3110.log`，最终行 `RESULT {"A": true, "B": true, "C": true, "D": true, "E": true}`。

### 已知测试噪声

- Linux 旧 offset 测试在 Python 3.14 下仍可能打印测试账本未关闭的 `ResourceWarning`；21 项全部通过。该警告来自旧测试清理路径，不是网关运行路径。
- A–E 注入中的 fake Bot API 在 gateway 被 kill 时打印 `BrokenPipeError`；这是测试服写入已被杀进程连接的预期现象，五个场景均 PASS，不影响网关生产路径判断。

## 部署与复审边界

- 2026-12-08 已部署家服 / A1 / GCP 三台生产节点，banner 与三模块 hash 已验证；备份后缀 `.bak-20261208-v319`。
- 巴巴 v3.1.10 复审结论：需修改、无 P0；已部署版无需仅因 P1 立即回滚，但合并前应修完。复审提出 3 条更细 P1，由 v3.1.11 处理。
- 尚未连接真实 Telegram/Muse 做端到端验收。
- v3.1.10 未推送 GitHub、未开 PR、未合并。
