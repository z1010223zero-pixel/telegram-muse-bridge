# v3.1.8 · 网关 P1 收尾（本地候选）

基于合并提交 `b827d8584e7a5405b042aedec1328cd6abc6623e`。本次只改网关和离线测试；未发布、未部署，未用真实 Telegram/Muse 或线上数据库测试。

## 行为变化

- **提交与恢复：** 建立订阅事件基线时，先保持事件不放行，再建立基线、过滤旧事件。各入口使用一致的异常清理路径。能确认还没发给 Muse 的失败，与可能已送达但无法继续跟踪的失败，分开记录；后者不自动重发。
- **晚到的重连：** 等待就绪的告警阈值不再是放弃重连的时刻。在该轮截止前恢复，先建基线再释放缓存；到截止或取消仍不能跟踪时，释放等待任务和该轮的订阅占用，不放行旧事件。
- **审批结果未知：** 把审批置为不可重投和登记 Telegram 提醒放在同一 SQLite 事务。提醒失败或重启只重试提醒，不再提交审批。若发送成功后、登记成功前进程崩溃，用户可能重复收到提醒；这不代表审批重做了。
- **明确拒绝／创建轮次前失败：** 首次尝试加最多三次重试；重试至少间隔 5、10、20 分钟，实际由定时处理触发。耗尽后转人工核对。查询只取到期工作；同一回调的前台处理和后台补投使用同一领取机制，过期的领取者不能新建一轮。
- **集成回归：** 新测试通过真实网关的审批处理、补投和 SQLite 状态机，外部端点使用替身。覆盖重启、失败提醒、退避耗尽、并发领取及旧记录迁移。

## 升级／回退边界

1. 切换版本前应停旧进程，使用 SQLite 一致性备份（或停机后备份账本及相关状态）。同一 bot 和账本不要混跑两版。
2. 迁移只增加回调字段和索引；旧未知终态没有可靠的历史通知回执，不会集中补发。若要追查历史遗漏，人工核对旧记录，不重投审批。
3. 旧版能打开新账本，但不识别新通知队列或重试时间；如需回退，先核对未完成记录。不要直接覆盖正在使用的账本或恢复旧快照，否则可能使已处理的审批重新出现。

## 验收（冻结的同一组源码）

| 项目 | Windows / Python 3.13.12 | Linux / Python 3.12.16 |
| --- | --- | --- |
| 确认水位和回调持久化 | 21/21 | 21/21 |
| turn driver 离线状态机 | 25/25 | 25/25 |
| 审批 sweep 集成（含真实 SQLite） | 12/12 | 12/12 |

两个平台的网关 `--help` 均显示 v3.1.8。Linux 临时账本还实测了 v3.1.7 → 两个 v3.1.8 实例同时打开 → v3.1.7 再打开：迁移后完整性检查正常；并发只能领取一次，过期者不能创建轮次，未知/人工状态不会被旧版补投。

从仓库根目录运行（Windows PowerShell 可先执行 `$env:PYTHONPATH=(Resolve-Path gadget-gateway).Path`，Linux 可先执行 `export PYTHONPATH="$PWD/gadget-gateway"`）：

```text
python -m unittest discover -s gadget-gateway/tests -p test_gateway_offset.py -v
python -m unittest discover -s gadget-gateway/tests -p test_callback_sweep.py -v
python gadget-gateway/tests/test_turn_driver.py
python gadget-gateway/tg_muse_ondemand_gateway.py --help
```

**未覆盖和已知基线问题：** 仓库原 CI 命令 `python -m unittest discover -s tests -v` 不设置模块路径，在 v3.1.7 与候选版都遇到相同的两个类初始化导入错误。加上上述 `PYTHONPATH` 后，Linux 上两版同为 38/39；剩余 1 项需要 Unix socket，本次隔离环境不允许创建 `AF_UNIX`。独立 socket 套件也需要此能力，A–E 五项进程故障演练本轮未跑；往期通过不作本版结果。合并／上线前建议在支持 Unix socket 的非生产 Linux 上补验。
