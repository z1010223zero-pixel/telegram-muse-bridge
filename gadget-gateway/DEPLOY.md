# Gadget SDK 按需唤醒网关部署手册（Mode 2 · v3.2.0）

适用于已经在 Linux VPS（单机或多机，如 Oracle A1 + GCP）上完成 [facebookincubator/muse-gadget-sdk](https://github.com/facebookincubator/muse-gadget-sdk/tree/main/linux) 配对的用户。

## 核心架构

- **唯一常驻进程**：每台托管 `musegadget@*.service` 的机器各自运行 1 个轻量的 `tg-muse-gateway.service`（纯 Python 3.10+ 标准库，零 `pip` 依赖）。
- **Muse 平时完全休眠**：所有 `musegadget@<account>.service` 均设为 `disabled` + `inactive`，空闲时对 Meta/Muse **零连接、零流量**。
- **按需唤醒 + 空闲自动休眠**：白名单用户在 Telegram 发消息（文字或 ≤2 MiB 图片）时自动 `systemctl start musegadget@<account>.service`，通过 `{"op": "muse_name"}` 确认就绪后转发消息；空闲 `idle_timeout_sec`（默认 600 秒）后自动 `systemctl stop`。
- **完整复用仓库核心能力**：自动加载 `telegram_bot.py` 的 **Markdown → Telegram HTML 渲染**与**代码块安全分段**（HTML 解析异常自动降级纯文本）、群聊 **0-唤醒 Ambient Buffer**（非 `@` 消息静默缓存，最多 30 条/24h，被 `@` 时自动附带上下文），以及可选的 `hooks.on_record_script`（如 `telegram-bridge/plugins/hindsight_sync.py`）。

---

## 可选 Web Wake

当云端 VM 完全关闭，单独启动本机 Gadget 仍无法连接时，可以按账号启用 Web Wake。消息、文件和回复仍由官方 SDK 处理。以下两种模式互斥。

### 持久化浏览器会话（推荐）

网关仍只依赖标准库。在 Linux 上为每个账号创建独立的非特权用户，仅登录和兜底时运行已安装的 Google Chrome。浏览器自行保存和更新会话，不导出 Cookie。服务端撤销登录或浏览器未保留会话时仍需重新登录。

1. 在网关目录安装 `muse_profile.py`，保持脚本和虚拟环境由 root 管理。用 `python3 -m venv /opt/muse-web-wake/venv` 创建虚拟环境，执行 `/opt/muse-web-wake/venv/bin/pip install playwright==1.66.0`。网关以 root 启动子进程时会先切换到指定用户并清空附加组。
2. 例如创建系统用户 `muse-wake-example`，家目录 `/var/lib/muse-wake-example`，权限 0700。在该用户的私有图形会话中完成下方 VM 绑定后，使用 `/opt/muse-web-wake/venv/bin/python /opt/telegram-muse-bridge/gadget-gateway/muse_profile.py login "$VM_SHA256"` 登录。保持窗口打开，等待程序校验 VM、自动关闭并重启浏览器复验。仅 PERSISTENCE_VERIFIED 表示跨重启验证通过。勿公开远程桌面或调试端口。
3. 用已配对设备的官方 SDK 查询唯一目标 VM，计算其 vm_id 原始 UTF-8 字节的 SHA-256 小写十六进制摘要。在该账号中配置 `web_wake_profile` 为上述系统用户名，`web_wake_vm_sha256` 为摘要。可将 `web_wake_admin_id` 设为白名单内的管理员私聊 ID，登录失效、拒绝访问或绑定异常时提醒，连续失败最多每六小时一次。
4. 在该用户下运行 `/opt/muse-web-wake/venv/bin/python /opt/telegram-muse-bridge/gadget-gateway/muse_profile.py check "$VM_SHA256"`。只查会话，不提交唤醒。确认 MATCHED 和 VM 状态后启用。登录窗口与唤醒任务应共用家目录内的 `.session.lock` 排他锁。重新配对后重新核对摘要。
5. 真实验收需区分 OFF、SUSPENDED 和 UNKNOWN。检查 MATCHED、起始状态、WAKE_ACCEPTED、SDK 新注册及实际消息响应。登录和浏览器启动本身可能唤醒 VM。回滚时清空 `web_wake_profile` 并重启网关。

### 休眠恢复验收记录（2026-12-14）

在版本 `0b9e18f` 上，设备 API 连续两次返回 `SUSPENDED`，同一台 VM 的 Web 会话返回 `UNKNOWN`。SDK 三次连接收到 HTTP 502，随后 Web Wake 被接受，浏览器退出，SDK 完成新注册。从启动到 SDK 就绪用时 25.1 秒，约 30 秒内收到独立会话的完整随机校验回复。测试直接调用网关与 SDK，未覆盖手机 Telegram 入口、完全关机 `OFF` 或长期登录有效性。

复测时先用设备 API 记录同一台 VM 的真实状态。Web 返回 `UNKNOWN` 时仅在 SDK 优先尝试后发送一次唤醒。日志中的 `WAKE_ACCEPTED` 只表示 HTTP 请求成功，还需确认新注册和实际回复。独立测试会话使用符合 RFC 4122 的 UUID，任意字符串可能被后端拒绝。正常热启动应跳过 Web Wake。

### 静态 Cookie 文件（兼容模式）

1. 在网关主机为每个账号单独准备一个凭据文件，例如 `/etc/tg-muse-gateway/account1.cookie`。由服务用户持有，目录权限 `0700`，文件权限 `0600`。只在该文件中保存对应 Muse 登录会话的单行 Cookie 请求头值，格式为 `name=value; name2=value2`，省略 `Cookie:`。不要将会话值写入仓库、聊天、终端命令或配置 JSON。确认登录账号对应本地 Gadget，填错会唤醒其他 VM。
2. 在对应的 `accounts[]` 对象中设置 `"web_wake_cookie_file": "/etc/tg-muse-gateway/account1.cookie"` 和 `"web_wake_after_sec": 15`。省略路径或设为 `null` 即关闭。按下方升级步骤安装五个 Python 文件，等当前任务结束后重启网关。
3. 让云端 VM 自然休眠，保持网页和 App 关闭。用白名单账号发一条消息，查看网关日志。冷启动应依次看到 `Web Wake submitted`、SDK 的 `Ready` 和 Telegram 实际回复。再次发消息应直接回复。单独执行 `/sleep` 只会停止本地服务，无法证明云端已关机。
4. 遇到 HTTP 401/403 或登录重定向时检查登录会话。更新凭据文件后，下次唤醒会重新读取。回滚时将路径设为 `null` 并重启网关。

SDK 启动后先独立尝试 15 秒。仍未就绪时，网关在同一账号的唤醒锁内启动一次 Web 任务，最多运行 90 秒，受剩余 `wake_timeout_sec` 限制。通常每 2 秒查询一次会话，两次 POST 至少间隔 10 秒。SDK 就绪、超时或取消后停止安排新请求，已发出的 HTTP 请求可能仍在完成。Web 失败后 SDK 继续探测。

协议参考 [Muse4AI GatewayClient 固定版本](https://github.com/andrew-babo/muse4ai/blob/00b898bbb8c91d190d45d430205724454c232524/desktop/src/shared/gateway/client.ts#L188-L230)。GET `/api/session?vm_state=live`，POST `/api/hatch/vm/wake` 只提交 `vm_id` 和从 0 开始的 `retry_count`。RUNNING、LIVE、READY、缺失状态及 DISABLED 跳过 POST。UNKNOWN 在 SDK 已尝试连接后允许一次 POST。只有 SDK 的 `muse_name` 探测成功才转发消息。

## 1. 先停掉现有 `musegadget` 常驻服务并确认真实路径

在每台托管 Muse 实例的机器上执行：

```bash
# 查看本机实际运行的所有 musegadget 模板实例
systemctl list-units --type=service --all 'musegadget@*'

# 核对真实 socket 文件路径（注意大小写！）
ls -la /run/musegadget-*/musegadget.sock

# 取消开机自启并立即停止（改为由网关按需拉起）
sudo systemctl disable --now musegadget@<account1>.service musegadget@<account2>.service
```

> **防 409 冲突提醒**：如果之前在 Muse 云端 VM 里跑过旧的 VM 内桥接轮询且用的是同一个 Bot Token，记得先停掉旧轮询，避免两端同时 `getUpdates`。

---

## 2. 安装仓库与配置

以下步骤用于首次安装。升级时请保留现有配置、会话目录、状态文件和 SQLite 数据库，按文末升级步骤替换程序文件。先执行 `sha256sum -c SHA256SUMS --ignore-missing` 校验下载包，确认所选文件显示 OK。

```bash
sudo mkdir -p /opt/telegram-muse-bridge /etc/tg-muse-gateway /var/lib/tg-muse-gateway
# 将整个仓库放到 /opt/telegram-muse-bridge（保留目录结构以便自动复用 telegram_bot.py 与 plugins/）
sudo cp -r . /opt/telegram-muse-bridge/
sudo chmod 0755 /opt/telegram-muse-bridge/gadget-gateway/tg_muse_ondemand_gateway.py

sudo cp /opt/telegram-muse-bridge/gadget-gateway/config.template.json /etc/tg-muse-gateway/config.json
sudo chmod 0600 /etc/tg-muse-gateway/config.json
```

编辑 `/etc/tg-muse-gateway/config.json`：
- `allowed_user_ids`：填入你自己的 Telegram 数字 User ID（**必填**，Fail-Closed 安全门槛）。
- `accounts`：按本机实际托管的账号填入 `name`、`bot_token`、真实 `socket_path`（`/run/musegadget-<account>/musegadget.sock`，即使误填目录脚本也会自动补齐 `musegadget.sock`）和 `systemd_unit`（`musegadget@<account>.service`）。
- `hooks.on_record_script`（可选）：填 `/opt/telegram-muse-bridge/telegram-bridge/plugins/hindsight_sync.py` 即可启用 Hindsight 记忆同步。

---

## 3. 启动网关服务

```bash
sudo cp /opt/telegram-muse-bridge/gadget-gateway/tg-muse-gateway.service.template /etc/systemd/system/tg-muse-gateway.service
sudo systemctl daemon-reload
sudo systemctl enable --now tg-muse-gateway.service
sudo journalctl -u tg-muse-gateway.service -n 30 --no-pager
```

---

## 4. 四步验收

1. **初始全休眠**：`systemctl is-active 'musegadget@*.service'` 全部为 `inactive`。
2. **`/status` 不唤醒**：手机给 Bot 发 `/status`，秒回 `💤 已休眠`，服务仍保持 `inactive`。
3. **发消息按需唤醒**：发一句 `你好`（或带文字的图片），先显示 `⏳ 正在唤醒 ...`，随后收到 HTML 格式化的 Muse 回复；此时仅该账号实例变为 `active`，其余账号仍为 `inactive`。
4. **手动 & 自动休眠**：发 `/sleep` 立即变为 `inactive`；或正常聊完后静置 `idle_timeout_sec`（默认 600s），`journalctl` 中应出现 `Stopping musegadget@... (reason=idle 600s)`。

---

## 侧会话管理（v3.0.5 新增）

v3.0.2 修好了 `/new` 的 UUIDv5 问题，但每次 `/new` 都是一个全新侧会话，旧侧会话无法回到。v3.0.5 补上了完整闭环：

| 命令 | 作用 | 是否唤醒 Muse |
| :--- | :--- | :--- |
| `/sessions`（别名 `/chats` `/list`） | 列出本机账本里已有的侧会话（序号、名称、创建时间），并标出当前所在会话 | 否 |
| `/use <序号>`（别名 `/switch`） | 切回指定侧会话；`/use 0` 等价 `/main` | 否（下次发消息时才连） |
| `/rename <序号> <名称>` | 给侧会话起个人类可读的名字 | 否 |

实现要点：

- 会话偏好按 `chat_id:thread_id` 记账，存放于 `/var/lib/tg-muse-gateway/state.json` 的 `sessions` 段（与 `offsets` 同级，0600 权限），网关重启后自动回灌，不会因为重启丢会话。
- 会话记录包含 `mode`（main/side）、`epoch`（第几个侧会话）、`created`（创建时间戳）、`labels`（自定义名称）。
- **注意**：账本只覆盖本网关接管后创建/切换过的会话。Muse 官方 `service.py` 只认 `subscribe_chat` / `muse_name`，`muse_api.py` 只有 `/fetch_vms` 与 `/device_token/refresh`，**没有任何枚举历史会话的接口**，因此网关无法列出你在 Muse App 或旧桥里建的老旁聊——那些只能从 Muse 侧进入。

## 文件投递（v3.0.5）

Telegram 的 `document` / `audio` / `voice` / `video` / `video_note` / `animation` 现在会落到网关所在机器的本机磁盘，再把绝对路径交给 Muse。**不开公网端口、不走第三方图床、全程 Noise 加密隧道。**

链路：

1. 网关用 Bot API `getFile` 下载（单文件上限 20 MiB，这是 Telegram 的硬上限；可用 `inbox_max_bytes` 调低）；
2. 存到 `<inbox_dir>/<账号>/<下载时间戳>-<安全文件名>`，目录 0755、文件 0644，因为设备命令以 `MUSEGADGET_RUN_AS`（默认 `muse`）这个非特权账户执行；
3. 网关把「文件名 / 大小 / 类型 / 本机绝对路径」作为文字发给 Muse，并提示它用官方设备命令读取。

Muse 侧可用的原生命令（见 SDK `executor.py`）：

| 命令 | 能力 | 边界 |
| :--- | :--- | :--- |
| `file.read` | 按绝对路径读文件，返回 base64 | 每次最多 64 KiB，带 `offset`，用 `next_offset` 续读到 `eof` |
| `system.run` | 在本机 bash 执行 | 单流输出 96 KiB 截断，超时默认 120 s、最大 600 s |

补充行为：

- 图片如果是以「文件」形式发的（`document` + `image/*`）、且 ≤2 MiB，会走原有的图片通道直接投给 Muse，不落盘。
- `inbox` 按账号隔离，每账号一个子目录；`inbox_retention_sec`（默认 86400 s）到期自动删除，网关启动时和每次落盘后各清理一次。
- `muse` 账户只有读权限，写不进去；网关目录本身仍是 0700 root，不受影响。

> 注意：设备命令需要 Muse 端允许该设备执行命令。若 Muse 侧没有放行，`file.read` 会失败，此时把文件内容贴成文字或给公网链接仍是兜底方案。

## 多机部署说明（如 A1 + GCP）

`tg-muse-gateway` 直接调用本机 `systemctl` 管理本机 `musegadget@*.service`。账号分布在多台 VPS 时，**每台机器各部署一个 `tg-muse-gateway.service`**，各自配置本机负责的那几个账号即可，零跨机依赖。

## v3.0.5 实机加固说明

- **内置 `dynamic_credentials` 惰性垫片**：在 VPS 脱离 Muse 沙箱运行时自动注入只读占位模块，确保 `telegram_bot.py` 的 Markdown→HTML 渲染与代码块防劈断开箱生效，启动日志显式打印 `HTML renderer: enabled`。
- **`wake_timeout_sec` 默认 600 秒**，可在 `defaults` 或单个账号中配置。
- **`use_side_chat` 默认 `false`**：默认走 Muse 主对话，规避官方 `service.py` 在自定义 Side Chat 遇到后端 HTTP 400 时不自动重建的问题（仍可在 Telegram 内手动发 `/new` 切换 Side Chat）。
- **标准 UUIDv5 `session_id`（v3.0.5 根治 `/new` HTTP 400）**：`make_session_id()` 改为生成确定性 RFC 4122 UUIDv5，满足 Muse 后端 UUID 校验，`/new` 触发后端返回 404 后由官方 `service.py` 自动创建全新 Side Chat。

---

## v3.2.0 升级与应答通道

v3.0.x 的 `send_and_wait(wait=N)` 把「发送」和「等回复」绑在一次 RPC 里：deadline 一到，SDK 会 `task.cancel()` 掉订阅任务，之后所有 delta 无人接收；服务端还有 `MAX_WAIT_S=600` 的硬上限，调大 `reply_timeout_sec` 会让消息直接发不出去。

v3.1 起拆成两段：发送只等 ACK（约 1 秒），回复由网关自己持有的常驻 `subscribe_chat` 订阅持续接收。v3.1.2 补上了入站与恢复的边界。

### 文件（必须放在同一目录）

| 文件 | 作用 |
| :--- | :--- |
| `tg_muse_ondemand_gateway.py` | 入站轮询、唤醒、命令、附件、turns 台账 |
| `muse_web_wake.py` | 可选云端唤醒，默认关闭，模块需随网关安装 |
| `muse_delivery.py` | `subscribe_chat` 长连接、`TurnView` 事件解析、SQLite 四表 |
| `muse_turn_driver.py` | 单轮编排：submit → run → deliver → finalize → tail |

### 新增配置（都有默认值）

```json
{
  "turn_db": "/var/lib/tg-muse-gateway/turns.sqlite3",
  "no_event_stale_sec": 900,
  "turn_max_sec": 21600
}
```

`telegram_api_base` 仅在本地故障注入时指向假 Bot API，生产不要改。

### 升级步骤

重启前建议确认没有在跑的 turn：

```bash
sudo python3 - <<'PY'
import sqlite3
c = sqlite3.connect('/var/lib/tg-muse-gateway/turns.sqlite3')
print(c.execute("select turn_id,account,status from turns where status in ('submitting','submitted','resumed')").fetchall())
PY
```

确认没有正在运行的任务后，先备份安装目录、配置和数据库。进入新版本解压目录下的 `gadget-gateway/` 后运行以下命令。

```bash
sudo install -m 644 tg_muse_ondemand_gateway.py /opt/telegram-muse-bridge/gadget-gateway/
sudo install -m 644 muse_profile.py             /opt/telegram-muse-bridge/gadget-gateway/
sudo install -m 644 muse_web_wake.py            /opt/telegram-muse-bridge/gadget-gateway/
sudo install -m 644 muse_delivery.py            /opt/telegram-muse-bridge/gadget-gateway/
sudo install -m 644 muse_turn_driver.py         /opt/telegram-muse-bridge/gadget-gateway/
sudo systemctl restart tg-muse-gateway
sudo journalctl -u tg-muse-gateway -n 5 --no-pager   # 应看到 Gateway v3.2.0 starting
```

### 验收

1. **表结构**：`turns` / `turn_events` / `delivered_messages` / `subscription_gaps` 四张表存在。
2. **一轮对话**：发一条消息，`turn_events` 里应依次出现 `subscribed` → `seq_floor` → `acked` → `delivered` → `settled`。
3. **长任务**：让 Muse 跑一个超过 5 分钟的任务，`settled` 应发生在正文投递之后，而不是 300 秒处。
4. **重启恢复**：跑任务期间 `sudo systemctl restart tg-muse-gateway`，重启日志应出现 `resuming turn ...`；若订阅尚未回来，先记 `resume_waiting`，恢复后继续收事件。

### 自动化测试

```bash
cd gadget-gateway
python3 tests/test_turn_driver.py      # 13 项状态机
python3 tests/test_gateway_offset.py   # 8 项水位/判重
python3 tests/test_socket_io.py        # 4 项 socket（仅 Linux）
python3 tests/inject_faults.py A B C D E   # 真实进程故障注入（仅 Linux）
```

### 已知边界

- Muse 没有历史/回放接口，断订阅窗口内的正文补不回来，只能记 `subscription_gaps`。
- **`create_turn()` 之后、ACK 之前崩溃**：无法安全重试（Muse 无幂等键，重发会把任务执行两遍）。重启后会通知用户「可能没送到，请重发」，不会静默丢弃。
- `voice_entry.py` 仍走旧的 `send_and_wait(wait_sec=50)`，语音入口未纳入新通道。
- 回滚：安装目录保留 `*.bak-*`，覆盖回去并重启即可。
