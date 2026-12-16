# Telegram Muse Bridge Plus (v3.3.0 未发布)

> [English](README.md) | **简体中文** | [Mode 2 按需唤醒部署手册](gadget-gateway/DEPLOY.md) | [Mode 1 架构与运维手册](docs/ARCHITECTURE_AND_OPS.md)

**双模式 Meta Muse ↔ Telegram 远程控制系统**——同一仓库同时支持 **Mode 1（Muse VM 内免服务器版）** 与 **Mode 2（VPS + 官方 Gadget SDK 多账号按需唤醒版）**，共享 Markdown→HTML 富文本渲染、代码块防劈断、群聊 0 唤醒上下文缓冲与 Hindsight 记忆同步插件。

[![CI](https://github.com/z1010223zero-pixel/telegram-muse-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/z1010223zero-pixel/telegram-muse-bridge/actions/workflows/ci.yml)
![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-green.svg)

## 微信 iLink 渠道（v3.3.0 开发中）

Mode 2 新增无头微信 iLink 适配器，与 Telegram 共用 Muse Gadget SDK、TurnDriver 和 SQLite 账本。支持 QR/PIN/redirect 登录、默认仅 owner 私聊、渠道隔离侧会话、持久回复、context token 失效补发，以及带大小和保留期限制的图片/视频/文件传输。

Telegram 与微信使用独立进程。微信默认独立 side session，不读取 Telegram 凭据；不支持群聊、语音、共享主会话或跨进程唤醒聚合。真实账号和生产验收尚未完成。详见[部署指南](docs/wechat-integration/DEPLOYMENT.md)、[能力矩阵](docs/wechat-integration/CAPABILITY_MATRIX.md)和[测试报告](docs/wechat-integration/TEST_REPORT.md)。

主聊天生成文件后自动转发到当前 Telegram 会话尚未实现：官方 SDK 目前只确认文本事件，没有可验证的结构化附件 schema。桥接层不会猜测文件路径或读取任意宿主机文件。

## [v3.2.0 · SDK 优先，Web Wake 按需唤醒](https://github.com/z1010223zero-pixel/telegram-muse-bridge/releases/tag/v3.2.0)

[Linux 压缩包](https://github.com/z1010223zero-pixel/telegram-muse-bridge/releases/download/v3.2.0/telegram-muse-bridge-v3.2.0-clean.tar.gz) · [ZIP](https://github.com/z1010223zero-pixel/telegram-muse-bridge/releases/download/v3.2.0/telegram-muse-bridge-v3.2.0-clean.zip) · [SHA-256 校验](https://github.com/z1010223zero-pixel/telegram-muse-bridge/releases/download/v3.2.0/SHA256SUMS) · [更新记录](CHANGELOG.md)

Mode 2 收到消息后先尝试官方 Gadget SDK。默认等待 15 秒仍未连接时，已启用持久化会话的账号才会启动 Chrome，核对 VM 身份并按需唤醒。浏览器完成任务后退出，网关等 SDK 注册成功再转发消息。空闲时没有定时保活。

旧配置默认继续只用 SDK。持久化会话需要 Google Chrome、独立 Linux 用户和单独安装 Playwright 的 Python 环境。首次登录后等程序自动关闭并显示 `PERSISTENCE_VERIFIED`。会话失效时需重新登录。详见[配置与回滚](gadget-gateway/DEPLOY.md#可选-web-wake)。


## 两种部署模式对比

| 特性 | **Mode 1：VM 内免服务器版（v2.1.0）** | **Mode 2：Gadget SDK 按需唤醒版（v3.2.0）** |
| :--- | :--- | :--- |
| **硬件/VPS 要求** | **零服务器**（直接跑在 Muse VM 内） | Linux VPS（单机或 A1+GCP 多机）+ 一次性蓝牙配对 [muse-gadget-sdk](https://github.com/facebookincubator/muse-gadget-sdk/tree/main/linux) |
| **24 小时随叫随到** | 受限于 Muse 云端 VM 空闲自动休眠 | 网关常驻监听 Telegram，按需连接 SDK，可选 Web Wake |
| **Muse 平时是否挂机** | VM 空闲时休眠 | **零常驻连接**（`musegadget@<account>.service` 空闲默认 10 分钟自动停止断开） |
| **多账号托管** | 一账号一 VM | **每台 VPS 仅跑 1 个网关进程**统一托管本机所有 Bot |
| **共享核心能力** | 状态机队列、三路零 Token 路由、审批防篡改、多媒体加固、`/conclude`、备份迁移 | 自动复用 `telegram_bot.py` 的 HTML 渲染与代码块分段、群聊 0 唤醒 Ambient Buffer、`/status` `/sleep` `/new` `/main` 与 `hindsight_sync.py` |

## 快速开始

### Mode 1：一句话让 Muse 自动部署（零服务器）

把下面这句话直接发给你的 Meta Muse：

```text
帮我用 https://github.com/z1010223zero-pixel/telegram-muse-bridge 把 Telegram 接入你，按仓库根目录的 AGENTS.md 自动完成部署。
```

### Mode 2：VPS 多账号按需唤醒网关（v3.2.0）

详细单机/多机（如 A1 + GCP）部署步骤、真实 socket 路径检查与 4 步验收清单见 [`gadget-gateway/DEPLOY.md`](gadget-gateway/DEPLOY.md)。

云端 VM 完全关闭时，可按账号启用 [Web Wake](gadget-gateway/DEPLOY.md#可选-web-wake)。支持独立 Chrome 持久化登录或静态 Cookie，默认关闭，仅在 SDK 连接延迟时运行。

[实测记录](gadget-gateway/DEPLOY.md#休眠恢复验收记录2026-12-14) · 云端 VM 从 `SUSPENDED` 到 SDK 就绪用时 25.1 秒，约 30 秒收到完整回复。完全关机 `OFF` 尚未验证。

- 网关脚本：`gadget-gateway/tg_muse_ondemand_gateway.py`（纯 Python 标准库，零 `pip` 依赖）
- 配置模板：`gadget-gateway/config.template.json`（默认适配 `musegadget@<account>.service` 与 `/run/musegadget-<account>/musegadget.sock`）
- 服务模板：`gadget-gateway/tg-muse-gateway.service.template`

## v3.0.5 侧会话闭环

| 命令 | 作用 |
| :--- | :--- |
| `/sessions`（`/chats` `/list`） | 列出本机账本中的侧会话，标出当前所在 |
| `/use <序号>`（`/switch`） | 切回指定侧会话，`0` = 主对话 |
| `/rename <序号> <名称>` | 给侧会话命名 |

会话记录持久化在 `state.json` 的 `sessions` 段，网关重启后自动恢复。受 Muse SDK 限制（无枚举会话接口），该列表只包含本网关接管后的会话，Muse App 里的老旁聊无法列出。

## v3.0.5 文件投递

Telegram 发来的 `document` / `audio` / `voice` / `video` 等会下载到网关所在机器（每账号一个子目录，单文件上限 20 MiB），网关再把绝对路径作为文字发给 Muse，由它用官方设备命令 `file.read`（64 KiB 分片续读）或 `system.run`（本机 bash）自行读取。不开公网端口、不用第三方图床，文件 24 小时后自动清理。

## 自动化测试

```bash
python3 -m pip install -r wechat-bridge/requirements.txt
python3 -m unittest discover -s gadget-gateway/tests -v
PYTHONPATH=gadget-gateway python3 -m unittest discover -s wechat-bridge/tests -v
PYTHONPATH=gadget-gateway python3 -m unittest discover -s tests -v
```

在 Linux 上使用 Python 3.11、Bash 和 `jq`。当前离线结果为 97 项网关、96 项微信和 39 项旧桥接测试通过（1 项依赖平台符号链接权限的测试跳过）。Mock 通过不代表真实账号验收。

## License

MIT — 见 [LICENSE](LICENSE)。
