# 安全评审

更新时间：2026-12-16

## 评审结论

腾讯官方稳定版 `2.4.10` 是协议参考，但不能直接作为生产安全实现。Python 适配层必须修复或规避以下高风险问题后再启用真实账号。

## 已核实风险

1. **空白名单 fail-open**：`src/messaging/authorization.ts:20-21` 在 `allowFrom=[]` 时允许普通消息。
2. **授权前下载媒体**：`src/messaging/process-message.ts:157-188` 先下载/解密，再检查发送者。
3. **SSRF 与任意文件读取**：`src/cdn/pic-decrypt.ts:67-75` 直接使用服务端 URL 并跟随重定向；`process-message.ts` 允许 `file://` 和任意绝对路径出站媒体。
4. **敏感日志**：登录轮询响应、二维码 URL、AES key 可能进入日志。
5. **凭据保护不完整**：主账号文件 `0600` 不代表 sync、context token、allowFrom 等状态全部安全。
6. **资源耗尽**：远程响应全量读入内存，大小限制发生在下载/解密之后。
7. **游标丢失窗口**：稳定版 monitor 先保存游标再处理消息，崩溃可丢消息。
8. **许可证风险**：demo 与 wx-cli 无 LICENSE；wxauto/WeChatFerry 的 LICENSE 与 README 限制存在冲突。

## 强制控制

- 默认 owner-only；扫码返回的 `ilink_user_id` 自动绑定，禁止首个陌生人抢注。
- 授权检查先于解析附件、CDN 请求、模型调用和工具执行。
- 仅允许 HTTPS；校验主机白名单、端口、IP 类型；拒绝私网、环回、链路本地、组播、云元数据地址。
- 不自动跟随重定向；如业务必须跟随，逐跳重新校验并限制次数。
- 媒体流式计数，设置单文件、总时限、空闲时限和磁盘配额。
- 随机文件名、`realpath` 防穿越、拒绝符号链接与可执行文件。
- 出站文件仅允许指定媒体根目录，禁止 `file://` 和任意绝对路径。
- 凭据目录 `0700`、文件 `0600`、原子写与 fsync；chmod 失败则停止保存。
- 日志统一脱敏：二维码、PIN、token、cookie、Authorization、签名 URL、AES key。
- 消息 journal 与 cursor 事务化；至少一次恢复 + 幂等去重。
- 微信独立非 root 进程、HOME、状态目录、数据库、systemd unit 和日志。
- 主动发送限流、指数退避与熔断；不承诺不会封号。

## 上线门禁

- 未授权用户触发文本/媒体时，零 CDN 请求、零模型调用、零工具执行。
- SSRF、DNS rebinding、重定向、IPv6 元数据、非标准端口全部拒绝。
- 媒体超限、慢速传输、MIME 伪装、ZIP Slip、符号链接测试通过。
- 日志扫描无二维码/PIN/token/cookie/签名 URL。
- 杀死微信服务不影响 Telegram 生产链路。
- 数据库在线备份可恢复，迁移回滚可执行。
- 24 小时压力测试内存、FD、队列、WAL、日志和媒体磁盘有界。

## 许可证

仅移植官方 MIT 协议层并保留版权/许可声明。无 LICENSE 项目只作行为参考，不复制代码。引入新依赖时维护 lockfile/SBOM 与完整性校验。
