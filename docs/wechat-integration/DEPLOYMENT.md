# 部署指南

更新时间：2026-12-16

状态：P1 开发中；以下为交付前目标流程，真实账号与生产部署尚未验证。

## 前置条件

- Linux 无头主机，Python 3.11+。
- 微信已开通 ClawBot 入口；资格因账号而异。
- 已有 Muse Gadget SDK 与按需唤醒配置。
- 微信渠道使用独立非 root 用户、HOME、状态目录和 systemd unit。
- 不新增公网监听端口；iLink 使用出站 HTTPS 长轮询。

## 安装边界

推荐布局：

```text
/opt/telegram-muse-bridge/          # 只读程序
/etc/tg-muse-gateway/config.json    # 0600
/var/lib/tg-muse-gateway/           # 0700，SQLite/state
/var/lib/wechat-muse-bridge/        # 0700，微信凭据/journal
/var/lib/wechat-muse-inbox/         # 0700，媒体
/var/log/wechat-muse-bridge/        # 0700，轮转日志
```

微信凭据不得放入 Git、聊天或工单。目录 `0700`，文件 `0600`，原子写并 fsync。

## 配置原则

- Telegram 与微信 channel 独立启用/停用。
- 每个渠道映射到明确的 Muse account/socket/systemd unit。
- 微信默认 owner-only，主人来自扫码返回的 `ilink_user_id`。
- 同一 Muse 账号多渠道运行时，唤醒与休眠按底层账号聚合。
- 不默认共享 Telegram main session；跨渠道共享必须显式授权。

具体配置字段以代码合入后的 `config.template.json` 为准。微信使用独立配置 `wechat-bridge/config.template.json`，其中 `turn_db` 必须指向 Telegram 网关正在使用的同一个 SQLite 账本；微信进程不读取 Telegram bot token。

## 安装

1. 从审查过的 release 或 commit 部署，不使用自更新。
2. 创建独立用户与目录，设置权限。
3. 创建 Python venv，安装锁定依赖。
4. 生成 Telegram 与微信两份配置，先仅启用 Telegram，执行回归。
5. 备份 SQLite 与状态文件；确认微信服务账号对共享账本目录有写权限，对 Muse socket 有连接权限。
6. 启用微信渠道，执行本地 `login` 获取二维码。
7. 用户在本机管理员会话扫码；二维码和 PIN 不进日志。
8. 运行 `doctor`/`status`/`health`，确认凭据权限、journal、SQLite 和 SDK socket。
9. 先发测试文本，再验证长任务、重启恢复和主动推送。

## systemd 安全基线

微信 unit 至少应包含：

- `User=`/`Group=` 独立非 root 账号。
- `NoNewPrivileges=true`。
- `PrivateTmp=true`。
- `ProtectSystem=strict`，仅状态目录可写。
- `ProtectHome=true`。
- `Restart=always` 与有限 `RestartSec`。
- `MemoryMax`、`TasksMax`、`LimitNOFILE`。
- 日志轮转与保留期。

可基于 `wechat-bridge/wechat-muse-bridge.service.template` 创建 unit，并按实际账号补充 Muse socket 的组/ACL 权限。Telegram 与微信必须使用不同 unit；停止微信 unit 不得停止 Telegram 网关或 Muse SDK。

## 健康检查

- 进程存活与 systemd 状态。
- iLink 长轮询最近成功时间。
- 凭据与 context token 文件权限。
- SQLite `integrity_check` 与 pending journal 数量。
- Muse SDK socket 可达性。
- 待刷新/死信/uncertain 出站数量。
- 媒体目录大小与文件数。

## 升级

1. 停止微信渠道，保持 Telegram 生产不受影响。
2. 使用 sqlite online backup 备份数据库。
3. 备份配置、state、journal 与凭据。
4. 部署新版本并执行迁移 dry-run。
5. 启动微信渠道，执行健康检查与文本回归。
6. 观察 24 小时后再考虑启用媒体与主动推送。

## 卸载

- 先停止并禁用微信 unit。
- 保留数据库与凭据备份，直到确认无需恢复。
- 删除程序、unit、配置和状态目录前必须获得明确授权。
- 不得删除 Telegram 的配置、数据库或 inbox。
