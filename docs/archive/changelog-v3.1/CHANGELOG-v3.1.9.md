# v3.1.9 · 巴巴复审五项 P1 修复（本地候选）

基于 v3.1.8 本地提交 `31efeef`。本次只改网关和离线测试；未推送 GitHub、未开 PR、未部署，也未连接真实 Telegram/Muse 或线上数据库。

## 行为变化

- **held 缓冲上限：** 每个等待建立 seq 基线的 turn 最多缓存 2048 个事件、16 MiB。超限时立即清空该 turn 的缓存、标记 overflow，并由 driver fail-closed detach；不会静默丢弃后继续跟踪。arm 前和 0.4 秒 arm 窗口内发生的超限都能拦截。
- **arm 期间断线：** 断线与其它 arm 错误分开处理。断线保持 hold，重新等待连接并重建基线，直到本轮截止时间；其它 arm 错误仍 fail-closed。已发送或已恢复的 turn 不会因这次断线被自动重投。
- **seq_floor 审计：** 改走已有 best-effort `_arm_event`。审计写失败只记警告，不再把订阅跟踪误判为失败。
- **SQLite 重复投递：** `note_delivered` 遇到重复键 `IntegrityError` 后显式 rollback，避免后续 `advance_callback` 或带 claim 的 `create_turn` 报 “cannot start a transaction within a transaction”。
- **callback claim 续约：** 新增独立 60 秒续约循环。即使 Telegram redelivery 顺序处理一批消息、总耗时超过 1800 秒 lease，活跃 claim 仍会被续约，不会被后台 sweep 抢走。

## 升级／回退边界

1. 本版没有新增数据库列或迁移；账本结构兼容 v3.1.8。
2. 切换前停旧进程，并做 SQLite 一致性备份。同一 bot 和账本不要混跑两版。
3. held overflow 是显式失败：该 turn 会转为 failed/unknown 并停止跟踪，不会重投审批或消息。需人工核对 Muse 结果。

## 验收（冻结的同一组源码）

| 项目 | Windows / Python 3.13.16 | Linux / Python 3.14.4 |
| --- | --- | --- |
| 确认水位和回调持久化 | 21/21 | 21/21 |
| turn driver 离线状态机 | 28/28 | 28/28 |
| 审批 sweep 集成（含真实 SQLite） | 14/14 | 14/14 |
| Unix socket 订阅套件 | 不支持 AF_UNIX，未跑 | 5/5 |

Linux A–E 五项进程故障注入全部 PASS，日志 `/tmp/gw-inject-all-v319.log`，最终行 `RESULT {"A": true, "B": true, "C": true, "D": true, "E": true}`。隔离测试源码在家服 `/tmp/gwtest-v319/`。

复测命令（仓库根目录）：

```text
# Windows PowerShell
$env:PYTHONPATH=(Resolve-Path gadget-gateway).Path
python -m unittest discover -s gadget-gateway/tests -p test_gateway_offset.py -v
python -m unittest discover -s gadget-gateway/tests -p test_callback_sweep.py -v
python gadget-gateway/tests/test_turn_driver.py
python gadget-gateway/tg_muse_ondemand_gateway.py --help

# Linux
export PYTHONPATH="$PWD/gadget-gateway"
python3 -m unittest discover -s gadget-gateway/tests -p test_gateway_offset.py -v
python3 -m unittest discover -s gadget-gateway/tests -p test_callback_sweep.py -v
python3 gadget-gateway/tests/test_turn_driver.py
python3 gadget-gateway/tests/test_socket_io.py
```

**未覆盖：** 未做三台生产部署、真实 Telegram/Muse 端到端验收或巴巴 v3.1.9 复审。Linux 的旧 offset 测试在 Python 3.14 下会打印测试账本未关闭的 `ResourceWarning`，但 21 项全部通过；该警告来自旧测试清理路径，不是网关运行路径。
