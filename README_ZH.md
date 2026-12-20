<div align="center">

![Telegram & 微信 Muse 远程控制桥](docs/assets/social-preview.png)

# Telegram & 微信 Muse 远程控制桥 (`v3.6.0`)

**Meta Muse AI 助手的 7×24 自托管远程控制网关 —— 同时支持 Telegram 与微信（iLink）、云端 VM 按需唤醒/跨通道协同休眠、原生审批交互卡片、云端浏览器截图（`/screen`）与低帧率实时预览（`/watch`）**

[![CI](https://github.com/z1010223zero-pixel/telegram-muse-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/z1010223zero-pixel/telegram-muse-bridge/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/z1010223zero-pixel/telegram-muse-bridge?color=blueviolet)](https://github.com/z1010223zero-pixel/telegram-muse-bridge/releases)
[![Stars](https://img.shields.io/github/stars/z1010223zero-pixel/telegram-muse-bridge?style=flat&color=gold)](https://github.com/z1010223zero-pixel/telegram-muse-bridge/stargazers)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

[English](README.md) · **简体中文** · [فارسی](README_FA.md) · [Mode 2 部署手册](gadget-gateway/DEPLOY.md) · [微信渠道部署](docs/wechat-integration/DEPLOYMENT.md) · [架构与运维](docs/ARCHITECTURE_AND_OPS.md)

</div>

---

> **不开公网端口、无需 Webhook、平时零挂机开销 —— 直接用自己的 Telegram Bot 和微信 7×24 掌控 Meta Muse。**
> 基于官方 [Meta Muse Gadget SDK](https://github.com/facebookincubator/muse-gadget-sdk) 构建，内置 SQLite WAL（Schema v4）持久账本、跨进程唤醒/休眠租约、Muse 原生审批卡片与实机验证的云端浏览器截图及实时预览（`/screen`、`/watch`）。

## 为什么做这个项目？

Meta Muse 云端 VM 空闲时会自动休眠，官方客户端也无法直接把你自己的 Telegram Bot、微信和私有自动化流程打通。本仓库在一个代码库内提供 **两种部署模式**，丰俭由人：

- **Mode 1 —— VM 内免服务器版**：直接跑在 Meta Muse 云端 VM 内，发一句话按 `AGENTS.md` 自动部署，**零额外服务器成本**。
- **Mode 2 —— 7×24 VPS 多账号按需唤醒网关（推荐）**：在你的 Linux VPS / 家服上运行轻量纯标准库网关，平时保持 **Telegram 与微信常驻监听、Muse 连接零挂机**；仅在授权消息到达时按需拉起 `musegadget@<account>.service`（云端休眠时可自动 SDK 优先 + 网页唤醒），长任务跨小时流式回传不截断，空闲后自动休眠断开。

---

## 功能展示

<div align="center">

![Telegram & 微信 Muse 远程控制桥 v3.6.0 功能展示 —— Telegram 与微信双渠道共享账本、原生审批卡片与支付拦截、单会话 /watch 云端浏览器实时预览](docs/assets/feature-showcase.png)

*全脱敏核心能力展示：Telegram 与微信双渠道共享 SQLite WAL 账本、原子原生审批卡片与支付类强制拦截、以及单会话复用 `/watch` 云端浏览器实时预览。*

</div>

---

## 系统架构

<div align="center">

![Telegram & 微信 Muse 远程控制桥 v3.6.0 Mode 2 系统与运维架构图 —— 双渠道网关、SQLite WAL v4 30 天留存账本、按需 SDK、隔离 Worker 与运维工具链](docs/assets/architecture-overview.png)

*Mode 2（`v3.6.0`）系统与运维拓扑：零公网监听端口、共享 SQLite WAL v4 账本（30 天 TTL 留存 + `WAL TRUNCATE`）、无特权隔离 Worker 及幂等运维工具链（`setup.py`、`deploy.sh`、`muse_doctor.py`）。*

</div>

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

---

## 核心特性

| 模块 | 能力说明 |
| :--- | :--- |
| **Telegram + 微信双渠道** | **Telegram** 支持多账号、超群/话题（Forum Topics）、Markdown→HTML 富文本渲染、代码块防劈断、群聊 0 唤醒上下文缓冲；**微信（iLink）** 支持无头扫码自动刷新、默认仅 owner 私聊、分用户隔离引用缓存、AES 加密断点续传图片/视频/文件、`-14` 退避冷却与按账号公平出站补发。 |
| **按需唤醒 + 跨通道协同休眠** | Telegram 与微信通过共享 SQLite 活跃时间协同休眠（绝不互相休眠活跃 VM，空闲达到 `idle_timeout_sec` 自动停止 `musegadget@<account>`）；支持可选 **SDK 优先 Web Wake**，休眠云端 VM 实测 ~25 秒恢复就绪，每账号独立隔离 Linux 用户与 Chrome Profile，严格校验 `sha256(vm_id)` 绑定。 |
| **Muse 原生审批卡片（可选开启）** | 实时解析 `approvals.snapshot` 与 `needs_approval`，严格白名单与 JSON/Cookie 脱敏，等待期间自动持有 `LEASE_APPROVAL_PENDING` 阻止误休眠，启动期自动恢复卡死审批；Telegram 支持不透明回调令牌卡片（`ma:<token>:a\|d`）与 SQLite `BEGIN IMMEDIATE` 原子单次消费 CAS（支付类含驼峰/复合词禁止 Telegram 一键允许，仅允许拒绝）。 |
| **云端浏览器 `/screen` & `/watch`** | 通过无特权隔离 Web Worker 拉取 Muse 云端 VM 真实浏览器截图（真机实测 **1920×959 JPEG / SHA-256 逐字节吻合**），支持 **单会话持久 `/watch` 流式预览**（整个 120 秒预览窗口仅复用 1 个 Noise 会话，不再逐帧冷启动 Chromium）、主/侧会话严格隔离、`editMessageMedia` 原地刷新、`sha256` 无变化跳过与 `LEASE_BROWSER_SESSION` 全程护航。默认绝不唤醒休眠 VM，绝不用本地浏览器冒充。 |
| **崩溃恢复与防重发账本** | 基于长连接 `subscribe_chat` 流式接收（唤醒秒级打断退避 + 空闲侧会话自动回收），真 SQLite WAL（Schema v4）持久账本内置可配置 **30 天 TTL 自动留存清理** 与周期性 **`PRAGMA wal_checkpoint(TRUNCATE)`**，搭配跨进程租约（`wake`/`sleep`/`session`/`turn_submit`/`approval_pending`/`browser_session`），支持 `kill -9` 重启续传、>64 KiB 安全截断与 `UNCERTAIN` 不确定态防盲目重发。 |
| **默认安全加固与 7×24 运维** | 不开任何公网监听端口、特权命令强制用户级白名单、强制 HTTPS + 禁用 3xx 重定向 + Handler 级 Token 脱敏、`0600` 配置与凭据、`O_NOFOLLOW` 防符号链接穿越；配套纯标准库 **`scripts/setup.py`** 交互式初始化向导、幂等安全部署脚本 **`scripts/deploy.sh`**（强制 `--chmod=D755,F644`、禁用 `--delete`）以及支持跨用户 Worker 可读/可导入校验的只读诊断 CLI **`muse_doctor.py`**。 |

---

## 两种部署模式对比

| 维度 | **Mode 1：VM 内免服务器版（`v2.1.0`）** | **Mode 2：VPS 多账号按需唤醒网关（`v3.6.0`）** |
| :--- | :--- | :--- |
| **硬件 / VPS 需求** | **零服务器**（直接运行在 Muse VM 内） | 任意 Linux VPS / 家服 + 一次性配对 [muse-gadget-sdk](https://github.com/facebookincubator/muse-gadget-sdk/tree/main/linux) |
| **支持渠道** | Telegram | **Telegram + 微信（iLink）** |
| **7×24 随时唤醒** | 受限于云端 VM 空闲休眠 | **网关常驻监听** + 按需拉起 SDK 与可选 Web Wake |
| **多账号托管** | 一账号一 VM | **单台主机 1 个网关进程**统一托管本机所有账号 |
| **跨小时长任务** | Hook 轮询 | **事件驱动 `subscribe_chat` + SQLite 断电/崩溃续传** |
| **原生审批 & 浏览器预览** | 旧桥接审批 | **原生 `sentinel` 审批按钮闭环 + `/screen` 与 `/watch` 实时预览** |

---

## 快速开始

### 方案 A — Mode 2：VPS 7×24 Telegram 按需唤醒网关（推荐）

1. **安装仓库并配对官方 SDK**：将仓库部署至 `/opt/telegram-muse-bridge`，按 [facebookincubator/muse-gadget-sdk](https://github.com/facebookincubator/muse-gadget-sdk/tree/main/linux) 完成配对，并关闭 24 小时自启把启停权交给网关：
   ```bash
   sudo systemctl disable --now musegadget@<account>.service
   ```
2. **运行交互式初始化向导**（纯 Python 3.10+ 标准库，零第三方 `pip` 依赖）：
   ```bash
   sudo python3 /opt/telegram-muse-bridge/scripts/setup.py
   ```
   自动以原子方式生成 `0600` 权限的 Telegram / 微信 `config.json`（保留全部 fail-closed 默认值与共享 `turn_db`）以及 `0644` 权限的 systemd unit（共享组 `Group=muse-bridge` + `UMask=0007`），全程绝不回显 Token，并自动执行 `muse_doctor.py preflight`。自动化场景可使用 `--non-interactive` 配合 `--bot-token-env` 或 `--bot-token-stdin`。
3. **加载并启动 systemd 服务**（后续升级推荐使用 `scripts/deploy.sh`）：
   ```bash
   sudo systemctl daemon-reload && sudo systemctl enable --now tg-muse-gateway.service
   # 幂等安全生产部署与升级（强制 --chmod=D755,F644、禁用 --delete、重启前校验 --check 与 preflight）：
   sudo bash /path/to/reviewed-checkout/scripts/deploy.sh --skip-wechat
   ```
   升级时请从独立的、已审核的源码目录运行，先加 `--dry-run` 预览。双渠道安装请去掉 `--skip-wechat`。预检通过后，`VERSION` 和 `DEPLOYMENT.json` 记录磁盘源码版本和顶层模块哈希，服务重启结果需单独核对。同步会保留宿主机本地语音扩展模块，并在部署成功后仅保留最近 3 份 `.rollback.*` 回滚快照。已有 systemd 单元需单独更新。

   **跨渠道审批**遵循账号生效的 Telegram 用户白名单。只有一个可接收私聊的用户时自动选择该用户。多人时请在账号中设置 `cross_channel_admin_id`，值为白名单内的正整数用户 ID（未设置时回退到白名单内的 `web_wake_admin_id`）。多人均未指定或仅允许群聊时，不推送跨渠道审批卡并记录告警。

   完整手动部署、Web Wake、原生审批与 `/screen` 配置指南见：**[`gadget-gateway/DEPLOY.md`](gadget-gateway/DEPLOY.md)**。

### 方案 B — 叠加启用微信（iLink）渠道

与 Telegram 共享同一 SQLite 账本（`/var/lib/tg-muse-gateway/turns.sqlite3`）与跨进程唤醒/休眠租约，支持 **扫码自动刷新**、**微信语音转写接收**、**`ref_msg` 引用消息还原**、**“正在输入”状态**、**HTTP Range (206) 媒体断点续传**、**图片/视频/文件出站**、**空闲窗连发合并** 与 **`-14` 抖动宽限告警闭环**：

```bash
python3 -m venv /opt/wechat-muse-bridge/venv
/opt/wechat-muse-bridge/venv/bin/pip install -r /opt/telegram-muse-bridge/wechat-bridge/requirements.txt
# 参照 wechat-bridge/config.template.json 配置 /etc/wechat-muse-bridge/config.json
/opt/wechat-muse-bridge/venv/bin/python /opt/telegram-muse-bridge/wechat-bridge/login.py \
  --config /etc/wechat-muse-bridge/config.json --account <账号名> \
  --show-qr-url --max-qr-refreshes 3
```
完整指南见：**[`docs/wechat-integration/DEPLOYMENT.md`](docs/wechat-integration/DEPLOYMENT.md)**。

### 方案 C — Docker Compose 一键自托管（VPS / NAS）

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

### 方案 D — Mode 1：一句话让 Muse 自动部署（零服务器）

直接把下面这句话发给你的 Meta Muse：

```text
帮我用 https://github.com/z1010223zero-pixel/telegram-muse-bridge 把 Telegram 接入你，按仓库根目录的 AGENTS.md 自动完成部署。
```

Mode 1 完整文档见 [`docs/MODE1_IN_VM_GUIDE.md`](docs/MODE1_IN_VM_GUIDE.md)。

---

## 常用指令速查

| 指令 | 是否唤醒 VM | 作用 |
| :--- | :---: | :--- |
| `/status` | 否 | 查看唤醒/休眠状态、当前会话与空闲休眠倒计时 |
| `/sleep` | 否 | 立即休眠断开连接（有运行中任务或待处理原生审批时自动拦截） |
| `/ping` | 否 | 延迟测速：检测 Telegram API 与 Muse 连接往返延迟、当前模式与网关运行时长（不会唤醒休眠 VM） |
| `/keepawake [daemon\|on\|off\|default]` | `on` 时主动唤醒；`daemon` 仅保活进程 | 常驻模式：`daemon`（推荐）仅保持 `musegadget` 被动运行，云端 VM 主动醒来后 ≤60s 自动上线，不后台拉起 Web Wake/Chromium，且带连续 401/配对失效自动熔断停机保护；`on` 会主动预热*（若叠加 `web_wake_profile`，云端挂起时会自动拉起 Chromium 重新唤醒，请注意云端配额与资源开销）* |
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
python3 gadget-gateway/muse_doctor.py stats      --tg-config /etc/tg-muse-gateway/config.json --wechat-config /etc/wechat-muse-bridge/config.json
python3 gadget-gateway/muse_doctor.py smoke-test --tg-config /etc/tg-muse-gateway/config.json --no-send
```

---

## 已知限制与协议边界（透明说明）

- **微信机器人暂无法发出语音条（腾讯通道限制）**：可以**收**用户发来的语音（利用微信自带 `voice_item.text` 语音转写），但腾讯 iLink 通道侧会静默丢弃机器人发出的语音消息；如需发送音频，建议作为文件或视频发送。
- **微信 iLink 仅限机器人会话范围**：走官方 iLink 机器人通道，不读取个人主号聊天记录、通讯录或朋友圈，无逆向封号风险。
- **Muse VM Gadget SDK 与 Web 用户态权限边界**：Gadget SDK 设备令牌（`vm_auth_token`）仅支持聊天与文件接口，访问 `sentinel /approvals*` 和 `daemon /api/computer/context` 会返回 `403`；因此原生审批与 `/screen` 通过按账号隔离的无特权 Web Noise Worker（`muse_web_control.py`）实现，且绝不向主进程导出任何 Cookie 或令牌。
- **支付类审批强制阻断**：涉及支付/扣款（含驼峰与复合金融词）的 Muse 原生审批默认拒绝在 Telegram 内联按钮里一键放行，必须回到 Meta Muse 官方页面确认。
- **独占式接管（`/takeover`）保持门禁关闭**：实机探测确认云端浏览器运行于 X11 `:98` 且调试租约端点返回 `403`，在官方开放安全写锁输入接口前 `/takeover` 默认 fail-closed。

---

## 自动化测试与验证

每次提交与 PR 均通过 GitHub Actions 全量 **370+ 项离线自动化测试**与 **CodeQL** 安全扫描（涵盖状态机、并发 CAS、权限安全、故障注入与 Unix Socket 流式传输）：

```bash
python3 -m pip install -r wechat-bridge/requirements.txt
python3 -m compileall -q telegram-bridge gadget-gateway custom-connectors tests wechat-bridge
bash -n hooks/telegram-bridge.template.sh
PYTHONPATH=gadget-gateway python3 -m unittest discover -s gadget-gateway/tests -v   # 209 项网关/安全/审批/预览/体检测试
PYTHONPATH=gadget-gateway python3 -m unittest discover -s wechat-bridge/tests -v    # 122 项微信渠道测试
PYTHONPATH=gadget-gateway python3 -m unittest discover -s tests -v                  # 39 项旧桥接测试
PYTHONPATH=gadget-gateway python3 gadget-gateway/tests/test_turn_driver.py          # 生命周期与恢复校验
PYTHONPATH=gadget-gateway python3 gadget-gateway/tests/test_socket_io.py            # NDJSON 流式与断连校验
```

<details>
<summary><strong>目录结构总览</strong></summary>

```text
.
├── README.md                                  # 英文主页
├── README_ZH.md                               # 简体中文主页（本文件）
├── AGENTS.md                                  # v3.4 自动部署指南（Mode 1 + Mode 2/3）
├── Dockerfile & docker-compose.yml            # 容器化一键部署（Telegram + WeChat，固定非 root UID 10001）
├── CHANGELOG.md                               # 中英双语更新日志
├── SECURITY.md                                # 安全模型与漏洞反馈策略
├── CONTRIBUTING.md                            # 贡献指南
├── gadget-gateway/                            # Mode 2：7×24 VPS 多账号按需唤醒网关
│   ├── tg_muse_ondemand_gateway.py            # Telegram 多账号网关 + /approvals + /screen + /watch
│   ├── muse_delivery.py                       # subscribe_chat 订阅、TurnView、SQLite WAL (v4) 账本
│   ├── muse_turn_driver.py                    # 单回合编排：submit → stream → deliver → tail
│   ├── runtime_lease.py                       # 跨进程 SQLite WAL 租约（wake/sleep/session/approval/browser）
│   ├── muse_native_approvals.py               # 原生审批白名单脱敏与状态机
│   ├── muse_artifacts.py                      # 纯标准库图像校验、私有存储与幂等投递
│   ├── muse_web_control.py                    # 无特权隔离 Web Noise Worker（零 Cookie 外泄）
│   ├── muse_web_bridge.py                     # 网关到隔离 Worker 的纯标准库异步网桥
│   ├── muse_doctor.py                         # 统一只读运维诊断 CLI（preflight / health / stats / smoke-test）
│   ├── muse_profile.py / muse_web_wake.py     # 可选 SDK 优先 Web Wake
│   └── tests/                                 # 209 项测试与 A–E 故障注入
├── wechat-bridge/                             # Mode 2：无头微信 iLink 渠道
│   ├── service.py / login.py / ilink_client.py / media.py / notifier.py / quote_cache.py / security.py
│   └── tests/                                 # 122 项测试
├── scripts/                                   # 纯标准库 setup.py 初始化向导与幂等安全 deploy.sh 部署脚本
├── custom-connectors/custom.telegram-bot/     # 共享 Markdown→HTML 渲染与代码块防劈断
├── telegram-bridge/ & hooks/                  # Mode 1：VM 内队列、三路零 Token 路由、Hindsight 同步
└── docs/                                      # Mode 1 指南、研究报告、安全评审、微信集成与 Phase 2–4 文档
```

</details>

---

## 路线图

- [x] **v3.0 – v3.2**：多账号按需唤醒 Gadget SDK 网关、事件驱动 `subscribe_chat`、SQLite 崩溃恢复、文件收件箱、SDK 优先 Web Wake
- [x] **v3.3 – v3.4**：无头微信 iLink 渠道（自动刷新二维码、语音转写、引用还原、Typing、断点续传、图/视频出站）、跨进程 SQLite WAL 租约、原生审批、`/screen`、Docker 一键部署与 `muse_doctor.py` 运维 CLI
- [x] **Phase 4A**：有界低帧率原地实时预览（`/watch` 通过 `editMessageMedia` 原地刷新、`sha256` 无变化跳过重传、停止/刷新按钮、`control_owner` 遥测与 `LEASE_BROWSER_SESSION` 全程护航）
- [x] **v3.6.0**：单会话持久 `/watch` Noise 流式复用、SQLite 30 天 TTL 留存清理 + 周期性 `WAL TRUNCATE`、`muse_doctor.py preflight` 跨用户 Worker 可读/可导入校验、纯标准库 `scripts/setup.py` 向导与幂等安全 `scripts/deploy.sh`
- [ ] **Phase 4B（门禁保持关闭）**：独占式人工接管（`browser_task.takeover`）——实机探测确认云端浏览器走 X11 `:98` 且调试租约返回 `403`，详见 `docs/MUSE_REMOTE_CONTROL_PHASE4_NOTES.md`

## 支持项目

如果 **Telegram & WeChat Muse Bridge** 帮你把 Meta Muse 变成了 7×24 随叫随到的私人助理，欢迎在右上角点一颗 **Star ⭐**，让更多 Meta Muse 和自托管 AI 开发者看到这个项目！

欢迎提 [Issue](https://github.com/z1010223zero-pixel/telegram-muse-bridge/issues) 反馈需求或提交 [Pull Request](CONTRIBUTING.md)。

## License

MIT — 详见 [LICENSE](LICENSE)。

## 双渠道运维

参见[非 root 服务配置生成、历史断档复核与部署回滚](docs/isolated-operations.md)。隔离模式需要单独生成和审核服务单元，升级源码不会自动切换生产用户。
