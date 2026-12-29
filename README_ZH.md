<div align="center">

![Telegram & 微信 Muse 远程控制桥](docs/assets/social-preview.png)

# Telegram & 微信 Muse 远程控制桥

**Meta Muse AI 助手的 7×24 自托管远程控制网关 —— Telegram、微信（iLink）、按需唤醒、原生审批卡片、`/screen` 与 `/watch` 实时预览**

[![CI](https://github.com/z1010223zero-pixel/telegram-muse-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/z1010223zero-pixel/telegram-muse-bridge/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/z1010223zero-pixel/telegram-muse-bridge?color=blueviolet)](https://github.com/z1010223zero-pixel/telegram-muse-bridge/releases)
[![Stars](https://img.shields.io/github/stars/z1010223zero-pixel/telegram-muse-bridge?style=flat&color=gold)](https://github.com/z1010223zero-pixel/telegram-muse-bridge/stargazers)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

[English](README.md) · **简体中文** · [فارسی](README_FA.md) · [Mode 2 部署手册](gadget-gateway/DEPLOY.md) · [微信渠道部署](docs/wechat-integration/DEPLOYMENT.md) · [架构与运维](docs/ARCHITECTURE_AND_OPS.md)

</div>

---

- **零公网端口、无需 Webhook**：纯出站 HTTPS/长轮询 + Noise XX 加密通道，基于官方 [Meta Muse Gadget SDK](https://github.com/facebookincubator/muse-gadget-sdk) 构建。
- **双渠道共享持久账本**：常驻 **Telegram**（纯标准库核心、多账号）+ 可选无头 **微信（iLink）** 共享同一 SQLite WAL（Schema v4）账本与跨进程唤醒/休眠租约。
- **按需休眠或被动 `daemon` 常驻**：空闲自动断开 `musegadget` 实现零挂机开销；或开启 `keep_awake: "daemon"` 让云端主动醒来的 VM ≤60s 自动重连，不后台拉起 Web Wake/Chromium（带连续鉴权失败熔断保护）。
- **完整远程交互体验**：实时流式回复、`/cancel` 中途取消、原生审批卡片（支付类默认拦截）、`/screen` 截图与单会话 `/watch` 云端浏览器实时预览。

---

## 3 分钟快速开始

### Mode 2 —— 7×24 VPS 多账号网关（推荐）

1. **克隆仓库并配对官方 [muse-gadget-sdk](https://github.com/facebookincubator/muse-gadget-sdk/tree/main/linux)**，关闭 24 小时自启把启停权交给网关：
   ```bash
   sudo systemctl disable --now musegadget@<account>.service
   ```
2. **运行零依赖交互式初始化向导**（Python 3.10+ 纯标准库）：
   ```bash
   sudo python3 /opt/telegram-muse-bridge/scripts/setup.py
   ```
   自动原子生成 `0600` 配置（保留全部 fail-closed 默认值）与 `0644` systemd unit，绝不回显 Token，并自动执行 `muse_doctor.py preflight`。自动化场景支持 `--non-interactive` 配合 `--bot-token-env` / `--bot-token-stdin`。
3. **启动与安全升级**：
   ```bash
   sudo systemctl daemon-reload && sudo systemctl enable --now tg-muse-gateway.service
   # 幂等安全升级（建议先加 --dry-run 预览）：
   sudo bash /path/to/reviewed-checkout/scripts/deploy.sh --skip-wechat
   ```

### Mode 1 —— VM 内免服务器版

直接把下面这句话发给你的 Meta Muse：

```text
帮我用 https://github.com/z1010223zero-pixel/telegram-muse-bridge 把 Telegram 接入你，按仓库根目录的 AGENTS.md 自动完成部署。
```

Mode 1 完整文档见 [`docs/MODE1_IN_VM_GUIDE.md`](docs/MODE1_IN_VM_GUIDE.md)。

<details>
<summary><strong>叠加启用微信（iLink）渠道</strong></summary>

与 Telegram 共享同一 SQLite 账本（`/var/lib/tg-muse-gateway/turns.sqlite3`）与跨进程唤醒/休眠租约，支持扫码自动刷新、微信语音转写接收、`ref_msg` 引用消息还原、“正在输入”状态、HTTP Range (206) 断点续传、图片/视频/文件出站、空闲窗连发合并与 `-14` 抖动宽限告警闭环：

```bash
python3 -m venv /opt/wechat-muse-bridge/venv
/opt/wechat-muse-bridge/venv/bin/pip install -r /opt/telegram-muse-bridge/wechat-bridge/requirements.txt
# 参照 wechat-bridge/config.template.json 配置 /etc/wechat-muse-bridge/config.json
/opt/wechat-muse-bridge/venv/bin/python /opt/telegram-muse-bridge/wechat-bridge/login.py \
  --config /etc/wechat-muse-bridge/config.json --account <账号名> \
  --show-qr-url --max-qr-refreshes 3
```

完整指南见：**[`docs/wechat-integration/DEPLOYMENT.md`](docs/wechat-integration/DEPLOYMENT.md)**。

</details>

<details>
<summary><strong>Docker Compose 一键自托管（VPS / NAS）</strong></summary>

```bash
mkdir -p config data
cp gadget-gateway/config.template.json config/tg-gateway.json
cp wechat-bridge/config.template.json  config/wechat.json
# 按需编辑配置并在 docker-compose.yml 挂载宿主机 musegadget Unix Socket 后启动：
docker compose up -d tg-gateway
# 可选启用微信渠道（先扫码一次）：
docker compose run --rm wechat-bridge python3 /app/wechat-bridge/login.py \
  --config /config/wechat.json --account <账号名> --show-qr-url --max-qr-refreshes 3
docker compose --profile wechat up -d wechat-bridge
```

</details>

<details>
<summary><strong>升级安全与跨渠道审批说明</strong></summary>

- 升级时请从独立的、已审核的源码目录运行 `scripts/deploy.sh`，先加 `--dry-run` 预览；双渠道安装请去掉 `--skip-wechat`。
- `scripts/deploy.sh` 强制 `--chmod=D755,F644`、禁用 `--delete`、同步前校验 `--check`、运行 `muse_doctor.py preflight`、保留宿主机本地语音扩展模块，并在部署成功后仅保留最近 3 份 `.rollback.*` 回滚快照。
- 预检通过后，`VERSION` 和 `DEPLOYMENT.json` 记录磁盘源码版本和顶层模块哈希，服务重启结果需单独核对。已有 systemd 单元需单独更新。
- **跨渠道审批**遵循账号生效的 Telegram 用户白名单。只有一个可接收私聊的用户时自动选择该用户；多人时请在账号中设置 `cross_channel_admin_id`（值为白名单内正整数用户 ID，未设置时回退到白名单内的 `web_wake_admin_id`）；多人均未指定或仅允许群聊时不推送跨渠道审批卡并记录告警。
- 完整手动部署、Web Wake、原生审批与 `/screen` / `/watch` 配置指南见：**[`gadget-gateway/DEPLOY.md`](gadget-gateway/DEPLOY.md)**。

</details>

---

## 功能展示与系统架构

<div align="center">

![Telegram & 微信 Muse 远程控制桥功能展示 —— Telegram 与微信双渠道共享账本、原生审批卡片与支付拦截、单会话 /watch 云端浏览器实时预览](docs/assets/feature-showcase.png)

*全脱敏核心能力展示：Telegram 与微信双渠道共享 SQLite WAL 账本、原子原生审批卡片与支付类强制拦截、以及单会话复用 `/watch` 云端浏览器实时预览。*

</div>

<div align="center">

![Telegram & 微信 Muse 远程控制桥 Mode 2 系统与运维架构图 —— 双渠道网关、SQLite WAL v4 30 天留存账本、按需 SDK、隔离 Worker 与运维工具链](docs/assets/architecture-overview.png)

*Mode 2 系统与运维拓扑：零公网监听端口、共享 SQLite WAL v4 账本（30 天 TTL 留存 + `WAL TRUNCATE`）、无特权隔离 Worker 及幂等运维工具链（`setup.py`、`deploy.sh`、`muse_doctor.py`）。*

</div>

<details>
<summary><strong>Mermaid 拓扑图</strong></summary>

```mermaid
flowchart LR
    TG["Telegram Bot（多账号）\n长轮询 · 无需公网端口"] --> GW["tg_muse_ondemand_gateway.py\n纯 Python 标准库 · 多账号托管"]
    WX["微信 iLink 渠道\n无头扫码 · AES 加密媒体"] --> WXS["wechat-bridge/service.py\n独立进程运行"]

    GW <--> DB[("SQLite WAL 共享账本\nturns.sqlite3 + turns.leases.sqlite3")]
    WXS <--> DB

    GW -->|按需 Unix Socket| SDK["musegadget@account.service\n官方 Meta Muse Gadget SDK"]
    WXS -->|按需 Unix Socket| SDK

    GW -.->|无特权隔离用户\nmuse-wake-account| WEB["muse_web_control.py\n零 Cookie / Token 外泄"]

    SDK <-->|Noise XX 加密通道| VM["Meta Muse 云端 VM\n对话 · 侧会话 · 设备文件读写"]
    WEB <-->|短期 Web Noise 会话| VM
    WEB -->|sentinel /approvals| APPR["原生审批闭环\n仅此次允许 / 拒绝"]
    WEB -->|daemon /computer/context| SCR["云端浏览器预览\n/screen · /watch 实时刷新"]
```

</details>

<details>
<summary><strong>核心特性详表</strong></summary>

| 模块 | 能力说明 |
| :--- | :--- |
| **Telegram + 微信双渠道** | **Telegram** 支持多账号、超群/话题（Forum Topics）、Markdown→HTML 富文本渲染、代码块防劈断、群聊 0 唤醒缓冲、可选流式回复与 STT；**微信（iLink）** 支持无头扫码自动刷新、默认仅 owner 私聊、分用户引用缓存、AES 加密断点续传图片/视频/文件、`-14` 退避冷却与主动告警转发。 |
| **按需唤醒 + 跨通道协同休眠** | Telegram 与微信共享 SQLite 活跃时间协同休眠（空闲达 `idle_timeout_sec` 自动停止 `musegadget@<account>`）；被动 **`keep_awake: "daemon"`** 让云端主动醒来的 VM ≤60s 自动重连且带鉴权熔断保护；可选 **SDK 优先 Web Wake**（实测 ~25s 恢复就绪），每账号独立隔离 Linux 用户与 Chrome Profile，严格校验 `sha256(vm_id)`。 |
| **Muse 原生审批卡片（可选开启）** | 实时解析 `approvals.snapshot` 与 `needs_approval`，严格白名单与 JSON/Cookie 脱敏，等待期间持有 `LEASE_APPROVAL_PENDING` 防误休眠；Telegram 支持不透明回调令牌卡片（`ma:<token>:a\|d`）与 SQLite `BEGIN IMMEDIATE` 原子 CAS（支付类禁止 Telegram 一键允许，仅允许拒绝）。 |
| **云端浏览器 `/screen` & `/watch`** | 通过无特权隔离 Web Worker 拉取 Muse 云端 VM 真实浏览器截图（真机实测 **1920×959 JPEG / SHA-256 吻合**），支持 **单会话持久 `/watch` 流式预览**、主/侧会话严格隔离、`editMessageMedia` 原地刷新、`sha256` 无变化跳过与 `LEASE_BROWSER_SESSION` 全程护航。 |
| **崩溃恢复与防重发账本** | 基于长连接 `subscribe_chat` 流式接收，SQLite WAL（Schema v4）账本内置 **30 天 TTL 自动留存清理**与周期性 **`PRAGMA wal_checkpoint(TRUNCATE)`**，搭配跨进程租约、支持 `kill -9` 重启续传、>64 KiB 安全截断与 `UNCERTAIN` 不确定态防盲目重发。 |
| **默认安全加固与 7×24 运维** | 零公网监听端口、特权命令强制用户级白名单、强制 HTTPS + 禁用 3xx 重定向 + Token 脱敏、`0600` 配置与凭据、`O_NOFOLLOW` 防符号链接穿越；配套 **`scripts/setup.py`**、带回滚保护的 **`scripts/deploy.sh`**、可选非 root Socket 隔离与只读诊断 CLI **`muse_doctor.py`**。 |

</details>

<details>
<summary><strong>两种部署模式对比（Mode 1 vs Mode 2）</strong></summary>

| 维度 | **Mode 1：VM 内免服务器版** | **Mode 2：VPS 多账号按需唤醒网关** |
| :--- | :--- | :--- |
| **硬件 / VPS 需求** | **零服务器**（直接运行在 Muse VM 内） | 任意 Linux VPS / 家服 + 一次性配对 [muse-gadget-sdk](https://github.com/facebookincubator/muse-gadget-sdk/tree/main/linux) |
| **支持渠道** | Telegram | **Telegram + 微信（iLink）** |
| **7×24 随时唤醒** | 受限于云端 VM 空闲休眠 | **网关常驻监听** + 按需拉起 SDK、被动 `daemon` 常驻与可选 Web Wake |
| **多账号托管** | 一账号一 VM | **单台主机 1 个网关进程**统一托管本机所有账号 |
| **跨小时长任务** | Hook 轮询 | **事件驱动 `subscribe_chat` + SQLite 断电/崩溃续传** |
| **原生审批 & 浏览器预览** | 旧桥接审批 | **原生 `sentinel` 审批按钮闭环 + `/screen` 与 `/watch` 实时预览** |

</details>

---

## 常用指令与运维诊断

| 指令 | 是否唤醒 VM | 作用 |
| :--- | :---: | :--- |
| `/status` | 否 | 查看唤醒/休眠状态、当前会话与空闲休眠倒计时 |
| `/sleep` | 否 | 立即休眠断开连接（有运行中任务或待处理原生审批时自动拦截） |
| `/cancel`（`/stop`） | 否 | 中途取消当前进行中任务的跟踪并释放会话锁 |
| `/ping` | 否 | 延迟测速：检测 Telegram API 与 Muse 连接往返延迟、当前模式与网关运行时长（不会唤醒休眠 VM） |
| `/keepawake [daemon\|on\|off\|default]` | `on` 时主动唤醒；`daemon` 仅保活进程 | `daemon`（推荐）仅保持 `musegadget` 被动运行，云端 VM 主动醒来后 ≤60s 自动上线，不后台拉起 Web Wake/Chromium，且带连续 401/配对失效熔断保护；`on` 会主动预热 |
| `/new` | 否 | 新建一个隔离侧会话（`UUIDv5`） |
| `/main` | 否 | 切回 Muse 主对话 |
| `/sessions` | 否 | 列出侧会话（`/use <序号>` 切换，`/rename <序号> <名称>` 命名） |
| `/approvals` | 否 | 查询当前待处理原生审批并下发交互卡片*（需开启配置开关）* |
| `/screen` | 否 | 抓取并发送当前 Muse 云端浏览器真实截图*（需开启配置开关）* |
| `/watch [秒]` | 否 | 低帧率原地刷新云端浏览器实时预览（带刷新/停止按钮、`sha256` 去重与租约保护，*需开启开关*） |

### 一键运维诊断 CLI（`muse_doctor.py`）

遵循标准监控退出码（`0=OK`、`1=WARN`、`2=CRIT`），支持 `--json`，绝不输出任何密钥：

```bash
python3 gadget-gateway/muse_doctor.py preflight  --tg-config /etc/tg-muse-gateway/config.json --wechat-config /etc/wechat-muse-bridge/config.json
python3 gadget-gateway/muse_doctor.py health     --tg-config /etc/tg-muse-gateway/config.json --wechat-config /etc/wechat-muse-bridge/config.json
python3 gadget-gateway/muse_doctor.py stats      --tg-config /etc/tg-muse-gateway/config.json --wechat-config /etc/wechat-muse-bridge/config.json --prometheus
python3 gadget-gateway/muse_doctor.py smoke-test --tg-config /etc/tg-muse-gateway/config.json --no-send
```

---

## 参考与细节

<details>
<summary><strong>已知限制与协议边界（透明说明）</strong></summary>

- **微信机器人暂无法发出语音条（腾讯通道限制）**：可以**收**用户发来的语音（利用微信自带 `voice_item.text` 语音转写），但腾讯 iLink 通道侧会静默丢弃机器人发出的语音消息；如需发送音频，建议作为文件或视频发送。
- **微信 iLink 仅限机器人会话范围**：走官方 iLink 机器人通道，不读取个人主号聊天记录、通讯录或朋友圈，无逆向封号风险。
- **Muse VM Gadget SDK 与 Web 用户态权限边界**：Gadget SDK 设备令牌（`vm_auth_token`）仅支持聊天与文件接口，访问 `sentinel /approvals*` 和 `daemon /api/computer/context` 会返回 `403`；因此原生审批与 `/screen` 通过按账号隔离的无特权 Web Noise Worker（`muse_web_control.py`）实现，且绝不向主进程导出任何 Cookie 或令牌。
- **支付类审批强制阻断**：涉及支付/扣款（含驼峰与复合金融词）的 Muse 原生审批默认拒绝在 Telegram 内联按钮里一键放行，必须回到 Meta Muse 官方页面确认。
- **独占式接管（`/takeover`）保持门禁关闭**：实机探测确认云端浏览器运行于 X11 `:98` 且调试租约端点返回 `403`，在官方开放安全写锁输入接口前 `/takeover` 默认 fail-closed。

</details>

<details>
<summary><strong>自动化测试与验证</strong></summary>

每次提交与 PR 均通过 GitHub Actions 全量 **719+ 项离线自动化测试**、**Ruff**、**`shellcheck`**、**纯标准库 Python 3.11 / 3.13 矩阵** 与 **CodeQL** 安全扫描：

```bash
python3 -m pip install -r wechat-bridge/requirements.txt "ruff>=0.8,<1.0"
ruff check .
bash -n hooks/telegram-bridge.template.sh scripts/deploy.sh scripts/deploy_guard.sh telegram-bridge/bin/*.sh
python3 -m compileall -q telegram-bridge gadget-gateway custom-connectors tests wechat-bridge scripts hooks
PYTHONPATH=gadget-gateway python3 -m unittest discover -s gadget-gateway/tests -v   # 447 项网关/安全/审批/预览/体检测试
PYTHONPATH=gadget-gateway python3 -m unittest discover -s wechat-bridge/tests -v    # 159 项微信渠道测试
PYTHONPATH=gadget-gateway python3 -m unittest discover -s tests -v                  # 113 项桥接与向导测试
PYTHONPATH=gadget-gateway python3 gadget-gateway/tests/test_turn_driver.py          # 生命周期与恢复校验
PYTHONPATH=gadget-gateway python3 gadget-gateway/tests/test_socket_io.py            # NDJSON 流式与断连校验
```

</details>

<details>
<summary><strong>目录结构总览</strong></summary>

```text
.
├── README.md / README_ZH.md / README_FA.md    # 英文、中文与波斯语文档
├── AGENTS.md                                  # 自动部署指南（Mode 1 + Mode 2）
├── pyproject.toml                             # 打包元数据、Ruff 与 pytest 配置
├── Dockerfile & docker-compose.yml            # 容器化一键部署（固定非 root UID 10001）
├── CHANGELOG.md / SECURITY.md / CONTRIBUTING.md
├── gadget-gateway/                            # Mode 2：7×24 VPS 多账号按需唤醒网关
│   ├── tg_muse_ondemand_gateway.py            # Telegram 多账号网关 + /approvals + /screen + /watch
│   ├── tg_api.py                              # Telegram Bot API 客户端、连接池、格式化与脱敏
│   ├── muse_delivery.py                       # subscribe_chat 订阅、TurnView、SQLite WAL (v4) 账本
│   ├── muse_turn_driver.py                    # 单回合编排：submit → stream → deliver → tail
│   ├── runtime_lease.py                       # 跨进程 SQLite WAL 租约（wake/sleep/session/approval/browser）
│   ├── muse_native_approvals.py               # 原生审批白名单脱敏与状态机
│   ├── muse_artifacts.py                      # 纯标准库图像校验、私有存储与幂等投递
│   ├── muse_web_control.py / muse_web_bridge.py / profile_transport.py
│   ├── muse_scheduler.py / muse_stt.py / channel_alerts.py / web_control_policy.py
│   ├── muse_doctor.py                         # 统一只读运维诊断 CLI（preflight / health / stats / smoke-test）
│   ├── muse_profile.py / muse_web_wake.py     # 可选 SDK 优先 Web Wake
│   └── tests/                                 # 447 项测试与 A–E 故障注入
├── wechat-bridge/                             # Mode 2：无头微信 iLink 渠道
│   ├── service.py / login.py / ilink_client.py / media.py / notifier.py / quote_cache.py / security.py
│   └── tests/                                 # 159 项测试
├── scripts/                                   # setup.py 向导、deploy.sh 与 deploy_guard.sh 回滚守卫
├── custom-connectors/custom.telegram-bot/     # 共享 Markdown→HTML 渲染与代码块防劈断
├── telegram-bridge/ & hooks/                  # Mode 1：VM 内队列、三路零 Token 路由、Hindsight 同步
└── docs/                                      # 活跃文档 + docs/archive/（历史研究报告与 v3.1 日志）
```

</details>

<details>
<summary><strong>路线图</strong></summary>

- [x] **v3.0 – v3.2**：多账号按需唤醒 Gadget SDK 网关、事件驱动 `subscribe_chat`、SQLite 崩溃恢复、文件收件箱、SDK 优先 Web Wake
- [x] **v3.3 – v3.4**：无头微信 iLink 渠道、跨进程 SQLite WAL 租约、原生审批、`/screen`、Docker 一键部署与 `muse_doctor.py` 运维 CLI
- [x] **Phase 4A**：有界低帧率原地实时预览（`/watch` 通过 `editMessageMedia` 原地刷新、`sha256` 去重、停止/刷新按钮与 `LEASE_BROWSER_SESSION`）
- [x] **v3.6.0**：单会话持久 `/watch` Noise 流式复用、SQLite 30 天 TTL 留存清理 + 周期性 `WAL TRUNCATE`、`muse_doctor.py preflight` 跨用户 Worker 校验、纯标准库 `scripts/setup.py` 向导与幂等安全 `scripts/deploy.sh`
- [x] **v3.6.x**：被动 `keep_awake: "daemon"` 与鉴权熔断保护、流式回复（`sendMessageDraft` + 节流降级）、`/cancel`、可选 STT、Cron 调度、Prometheus 指标、单会话批量云端媒体转发、`deploy_guard.sh` 自动回滚、可选非 root Socket 隔离，以及 Ruff + 全量 `shellcheck` CI
- [ ] **Phase 4B（门禁保持关闭）**：独占式人工接管（`browser_task.takeover`）——实机探测确认云端浏览器走 X11 `:98` 且调试租约返回 `403`，详见 [`docs/MUSE_REMOTE_CONTROL_PHASE4_NOTES.md`](docs/MUSE_REMOTE_CONTROL_PHASE4_NOTES.md)
- [ ] **v3.7.0（规划中）**：渐进拆分 `tg_muse_ondemand_gateway.py` 与 `muse_delivery.py`

</details>

---

## 贡献者与运维

- [@z1010223zero-pixel](https://github.com/z1010223zero-pixel) — 发起人与维护者
- [@sinamp00](https://github.com/sinamp00) — 常驻模式、Telegram 长连接池、`/ping`、`on_record` hook 修复、Mode 1 快速回复与波斯语文档

运维与历史文档：[非 root 服务配置生成、历史断档复核与部署回滚](docs/isolated-operations.md) · [文档归档索引](docs/archive/README.md)。

如果 **Telegram & WeChat Muse Bridge** 帮你把 Meta Muse 变成了 7×24 随叫随到的私人助理，欢迎在右上角点一颗 **Star ⭐**！有问题或建议欢迎提 [Issue](https://github.com/z1010223zero-pixel/telegram-muse-bridge/issues) 或 [Pull Request](CONTRIBUTING.md)。

**License**：MIT — 详见 [LICENSE](LICENSE)。
