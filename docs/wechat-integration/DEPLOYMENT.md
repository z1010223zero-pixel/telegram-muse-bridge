# 部署指南

更新时间：2026-12-16

状态：P5 模板与离线验证已准备；真实账号、Linux 无头生产部署尚未验收。未经明确授权不得操作生产服务或数据库。

## 前置条件

- Linux 无头主机，Python 3.11+。
- 微信账号已开通 ClawBot/iLink Bot 入口；资格因账号而异。
- 已有官方 Muse Gadget SDK 和按需唤醒配置。
- 独立非 root 用户、HOME、状态目录和 systemd unit。
- 不新增公网监听端口；iLink 使用出站 HTTPS 长轮询。
- 同一 Muse 账号跨渠道时，保持 Telegram 与微信 session 隔离。跨进程共享唤醒和共享 session 锁尚未实现。

## 推荐布局

```text
/opt/telegram-muse-bridge/          # 只读程序
/etc/tg-muse-gateway/config.json    # 0600，Telegram 配置
/etc/wechat-muse-bridge/config.json # 0600，微信配置
/var/lib/tg-muse-gateway/           # 0700，共享 SQLite
/var/lib/wechat-muse-bridge/        # 0700，微信 state/journal/context token
/var/lib/wechat-muse-inbox/         # 0700，媒体
```

微信凭据位于 `credential_dir/<account>/credentials.json`，不得进入 Git、聊天、工单或日志。目录 `0700`、文件 `0600`，原子写并 fsync。

## 安装

1. 从审查过的 commit/release 部署，不使用自更新。
2. 创建独立用户和目录，设置权限。
3. 创建 venv 并安装 `wechat-bridge/requirements.txt`。微信服务复用仓库内 Gateway 模块，不需要 Telegram bot token。
4. 复制 `wechat-bridge/config.template.json` 到 `/etc/wechat-muse-bridge/config.json`。
5. 将 `turn_db` 指向 Telegram 正在使用的同一个 SQLite 账本；确认微信用户对账本及其 WAL 目录有写权限。
6. 按账号填写 `muse_account`、`socket_path`、`systemd_unit`。`allowed_user_ids=[]` 表示仅扫码绑定 owner。
7. 使用 sqlite online backup 备份账本，并备份 state、context token 和凭据。
8. 先执行配置检查：

   ```bash
   /opt/telegram-muse-bridge/.venv-wechat/bin/python \
     /opt/telegram-muse-bridge/wechat-bridge/service.py \
     --config /etc/wechat-muse-bridge/config.json --check
   ```

9. 在管理员终端执行登录，按提示在微信中扫码；二维码和 PIN 不进入日志：

   ```bash
   /opt/telegram-muse-bridge/.venv-wechat/bin/python \
     /opt/telegram-muse-bridge/wechat-bridge/login.py \
     --config /etc/wechat-muse-bridge/config.json --account wechat1
   ```

10. 安装 `wechat-muse-bridge.service.template` 为独立 unit，先仅启用微信做文本回归，再观察 Telegram。

## systemd 安全基线

模板包含独立非 root 用户、`NoNewPrivileges`、`PrivateTmp`、`ProtectSystem=strict`、`ProtectHome`、资源上限和受限地址族。部署时还需：

- 确认 `wechat-muse` 对共享账本、状态目录和 Muse socket 拥有最小必要权限。
- 为 `systemctl start/stop musegadget@<account>.service` 配置最小 polkit 规则或等价受控命令；不要给予任意宿主机管理权限。
- 配置 journal 保留期和磁盘配额。
- 停止微信 unit 不得停止 Telegram 网关或 Muse SDK。

## 健康检查

- systemd 进程状态和最近重启次数。
- `service.py --check` 的配置、凭据、账本完整性及 pending 数量。
- SQLite `integrity_check`、WAL 大小和 pending inbound/outbound 数量。
- Muse SDK socket 可达性。
- 待刷新、rejected、dead letter、uncertain 出站数量。
- 凭据/context token 权限、inbox 文件数和磁盘占用。

`--check` 是离线检查，不调用 iLink，也不证明真实账号在线。

## 升级

1. 停止微信渠道，保持 Telegram 不受影响。
2. 使用 sqlite online backup 备份数据库和状态。
3. 部署新版本，执行 `--check` 和离线测试。
4. 启动微信，验证文本、会话、重启恢复和待刷新补发。
5. 观察 24 小时后再考虑生产主动推送；媒体需单独真实验收。

## 卸载

- 先停止并禁用微信 unit。
- 保留数据库、state 和凭据备份，直到确认无需恢复。
- 删除程序、unit、配置或状态目录必须获得明确授权。
- 不得删除 Telegram 的配置、数据库或 inbox。
