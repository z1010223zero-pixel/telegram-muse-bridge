# Telegram Muse Bridge Plus (v2.1.0) — 架构、部署、测试、故障恢复与回滚手册

## 1. 系统架构总览

本版本以 `z1010223zero-pixel/telegram-muse-bridge` 为主架构，融合了五个开源社区项目的独立可靠设计（不拼接第二套常驻 Listener、不假设未验证的 Muse 内部 API）：

```text
Telegram ── long-poll getUpdates (.watch.lock 单消费者) ──> telegram-bridge.sh
                                                                 │
                                        ┌────────────────────────┴────────────────────────┐
                                        ▼ (0 Token)                                       ▼ (0 Token)
                             router.py (三路路由)                               queue_store.py (状态机 + fsync)
                         ┌──────────┼──────────┐                         RECEIVED → PENDING → PROCESSING → DONE
                         ▼          ▼          ▼                                    │           │
                       DROP      AMBIENT     WAKE                                 RETRY ──> DEAD_LETTER
                  (unknown_    (bot_id/chat  (注入近30条/24h                       (dead_letter.jsonl)
                  senders.json)  /topic)      ambient_context)
                                               │
                     ┌─────────────────────────┼─────────────────────────┐
                     ▼                         ▼                         ▼
             typing_keeper.py          stuck_watchdog.py        Muse Responder + warm-wait.sh
             (4s 持续 typing)          (180s 审批卡死提醒)      (1s 热守候 / 长活脱钩 -> notify.py)
```

### 核心模块清单

| 模块 | 职责 | 借鉴来源 |
| :--- | :--- | :--- |
| `telegram-bridge/bin/queue_store.py` | 统一队列状态机（`PENDING/PROCESSING/RETRY/DONE/DEAD_LETTER`）、`flock` + `os.fsync()`、唯一 `event_id` | twiceyuan + ngapngap |
| `telegram-bridge/bin/router.py` | 显式 `DROP/AMBIENT/WAKE` 三路路由、默认 Fail-Closed 用户+群白名单、`bot_id+chat_id+thread_id` 30 条/24h Ambient | ngapngap + AngKS + z101 |
| `telegram-bridge/bin/typing_keeper.py` | 零 Token 持续 `typing` 保活（4s 间隔，支持 `message_thread_id`） | twiceyuan |
| `telegram-bridge/bin/stuck_watchdog.py` | 零 Token 卡死/平台审批观察器（超 180s 发一次幂等提醒） | twiceyuan |
| `telegram-bridge/bin/approval-store.py` | 30 分钟强过期 + SHA-256 `payload_hash` 防篡改 + 单次消费审批库 | 安全加固 |
| `telegram-bridge/bin/media-fetch.py` | 下载前 `file_size` 上限 + MIME/扩展名白名单 + 路径消毒 + `0600` 隔离 | AngKS + 安全加固 |
| `telegram-bridge/bin/notify.py` | 主动推送 CLI（支持 `info/done/warn/critical`、静默时段与媒体附带） | 主动通知闭环 |
| `telegram-bridge/bin/metrics.py` | 端到端延迟监控（`poll_lag_s` / `wake_lag_s` / `reply_lag_s` / `e2e_s` P50/P95） | 可观测性 |
| `telegram-bridge/bin/doctor.sh` & `prune-media.sh` | 一键体检（退出码 `0/1/2`）与过期媒体自动清理 | wechat-ilink-muse-bridge |

---

## 2. 资源与 Token 消耗特征

- **空闲时段（无消息）**：**0 LLM Token**（纯 Bash/Python 长轮询，`silent` 退出不唤醒模型）。
- **多 Bot 群聊无关消息（实测 100 条）**：**0 LLM Token**（`router.py` 直接写入 `ambient/<bot_id>/<chat_id>[-t<tid>].jsonl` 环形缓冲，不进入 `pending.json`）。
- **持续 `typing` 与审批卡死提醒**：**0 LLM Token**（独立后台伴侣脚本直接轮询本地状态文件）。
- **连续追问**：`reply.py --then-wait` / `warm-wait.sh` 约 0.2 秒热接单，省去重复冷启动系统提示词开销。

---

## 3. 安全升级与部署步骤（兼容现有生产环境）

1. **升级前全量备份**：
   ```bash
   TS=$(date +%Y%m%d-%H%M%S)
   cp -a ~/hooks/scripts/telegram-bridge.sh ~/hooks/scripts/telegram-bridge.sh.bak-$TS
   cp -a ~/workspace/telegram-bridge ~/workspace/telegram-bridge.bak-$TS
   cp -a ~/workspace/custom-connectors/custom.telegram-bot ~/workspace/custom-connectors/custom.telegram-bot.bak-$TS
   ```
2. **解压覆盖脚本（绝不覆盖你现有的 `config.json` 与 `state/`）**：
   只覆盖 `bin/*`、`telegram_bot.py`、`telegram-bridge.sh`；对照 `config.template.json` 按需将新增字段（`security`、`companions`、`notifications`、`queue`）手工并入你的 `config.json`（保持 `chmod 600`）。
3. **只读干跑验证（零副作用）**：
   ```bash
   HATCH_HOOK_DRY_RUN=1 bash ~/hooks/scripts/telegram-bridge.sh
   bash ~/workspace/telegram-bridge/bin/doctor.sh
   ```
4. **24 小时稳定性观察**：
   运行 24 小时后执行 `python3 ~/workspace/telegram-bridge/bin/metrics.py summary` 与 `python3 ~/workspace/telegram-bridge/bin/queue_store.py inspect`，确认 `DEAD_LETTER == 0` 且 P95 延迟符合预期。

---

## 4. 故障恢复指南

| 故障现象 | 排查命令 | 恢复操作 |
| :--- | :--- | :--- |
| **消息卡在 `PROCESSING` 未回复** | `python3 ~/workspace/telegram-bridge/bin/queue_store.py inspect` | 超过 600s 自动进入 `RETRY`；未发送的任务可立即重投：先确认当前 worker_id，再执行 `release-batch.sh --worker-id <worker_id> <batch_id>`。已尝试发送的任务必须消耗有限重试额度；永久拒绝（如 403）进入死信，429 遵守退避及 retry_after |
| **出现死信任务（`DEAD_LETTER > 0`）** | `cat ~/workspace/telegram-bridge/queue/dead_letter.jsonl` | 排查 `last_error` 字段，人工确认后可重新入队或归档清理 |
| **发送状态 UNKNOWN** | 核实 Telegram 实际投递情况 | 见下文「人工对账」；不要编辑 ledger 或直接 ACK。 |
| **维护期间需要临时停机** | `touch ~/workspace/telegram-bridge/queue/bridge.stop` | 轮询脚本立刻进入静默暂停；恢复只需 `rm ~/workspace/telegram-bridge/queue/bridge.stop` |
| **未授权用户/群被拦截需放行** | `cat ~/workspace/telegram-bridge/queue/unknown_senders.json` | 仅在 Muse 主会话确认后，将用户 ID 加入 Hook `allowlist` 或将群 ID 加入 `config.json` 的 `security.allowed_group_ids` |

---

## 5. 一键回滚方案

如升级后出现任何异常，30 秒内无损回滚到升级前状态：

```bash
touch ~/workspace/telegram-bridge/queue/bridge.stop
cp -a ~/hooks/scripts/telegram-bridge.sh.bak-<TS> ~/hooks/scripts/telegram-bridge.sh
cp -a ~/workspace/telegram-bridge.bak-<TS>/bin/* ~/workspace/telegram-bridge/bin/
cp -a ~/workspace/custom-connectors/custom.telegram-bot.bak-<TS>/bin/telegram_bot.py \
      ~/workspace/custom-connectors/custom.telegram-bot/bin/telegram_bot.py
rm -f ~/workspace/telegram-bridge/queue/bridge.stop
bash ~/workspace/telegram-bridge/bin/doctor.sh
```


### 人工对账（Mode 1）

先在 Telegram 核实整个回复（含全部分片）。仅对已停止发送的
`unknown` / `sending` 操作，使用运行 bridge 的同一用户、HOME 和
`TELEGRAM_SEND_LEDGER` 环境。若命令报告 chat 正忙，稍后重新查看 Telegram 再决定。

```sh
# 确认整条回复已送达：只让 worker 补记原文，不重新发送。
python3 ~/workspace/telegram-bridge/bin/queue_store.py resolve-reply \
  --batch-id BATCH --key KEY --outcome sent
# 仅当所有分片均确定未送达时，用新尝试键重试原正文、原分组：
python3 ~/workspace/telegram-bridge/bin/queue_store.py resolve-reply \
  --batch-id BATCH --key KEY --outcome not-sent --confirm-none-delivered
```

命令本身不发送、不整批 ACK，释放旧 owner、重设本批重试预算，将原操作交回
worker。原 ledger 不作删除或覆盖。如果任一分片为 SENT、只有部分收到、或无法
确定全部结果，不要重发全文；保留记录，人工补齐/核实后才能按 sent 补记。
若是已耗尽预算的 UNKNOWN 死信，命令额外加 `--from-dead-letter`；
使用该批最新死信记录，原件不变，永久恢复回执在 `queue/resolution-receipts/`。
若在写入中途退出，以同样的参数重跑；勿删除回执或自行修改队列。

对账后的批次会用新 owner 正常处理剩余消息和 callback。仅在主会话**已完成**
相应工作时，对这个批次用 `ack-batch.sh --worker-id OWNER` 并逐个提供剩余
`--handled-message-id ID`、`--handled-callback-id ID`；普通回复由 reply.py 自动处理。
不要把未处理项的 ID 当作批量清除参数。
