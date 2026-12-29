# Muse Remote Control 性能与资源报告

更新时间：2026-12-16

## 1. 结论

当前没有可启用的原生审批、云端浏览器截图、实时预览或接管路径，因此不存在这些功能的真实端到端性能数据。本报告不把静态估计、Mock 延迟或 HTTP 200 当作性能验收。

| 项目 | 当前证据 | 结论 |
|---|---|---|
| 文本任务主通道 | 既有 Gadget SDK、订阅和 TurnDriver | 本分支未改变 |
| 审批回调 | 新增 SQLite `BEGIN IMMEDIATE` 与 approval 唯一性检查 | 仅影响旧审批回调路径 |
| 空闲轮询/唤醒 | 未新增线程、定时器、周期任务或保活 | 无新增空闲轮询 |
| 原生审批提交 | 未实现 | 不可测 |
| 单张云浏览器截图 | 真实 `look` 观察成功，但无 PNG 工件 | 端到端不可测 |
| SDK-first 截图回传 | 真实 agent 未获得 PNG 路径/字节，未调用 `file.write` | 当前链路 `BLOCKED` |
| 实时预览 | 未实现 | 帧率、延迟、带宽不可测 |
| 人工接管 | 未实现 | 暂停、恢复和资源不可测 |

## 2. 已验证的回归成本

- Windows Gateway：100 项通过，1 项因符号链接权限跳过。
- Windows WeChat：96 项通过，1 项因符号链接权限跳过。
- Linux Gateway：100 项通过。
- Linux WeChat：96 项通过。
- Linux 旧桥接层：39 项通过。
- Linux A–E 进程故障注入：全部 PASS。
- `compileall`：通过。

这些结果证明离线功能和故障恢复未回归，不代表生产吞吐、内存或延迟达标。

## 3. 真实单次测量（2026-12-16）

- 示例账号 SDK 初次连接返回 HTTP 502；现有 Web Wake 返回 `done` 后，`muse_name` 在约 24 秒内就绪。该值仅为单次唤醒观察，不是 P50/P95，也不代表完全关机恢复。
- 截图实验从 Gateway 转发请求到最终 `delta.message_done` 约 40 秒；期间执行 `browser.browse`、`look` 和文本回复。该值包含模型/工具开销，但没有 PNG 落盘或 Telegram 投递，不能作为截图端到端延迟。
- 实验结束后服务恢复 `inactive`，无 Web Wake Chrome 残留；未新增常驻进程或周期任务。

## 4. 后续真实测量要求

获得授权测试会话后，至少记录：

- 审批：信号到卡片、用户点击到提交、提交到 Muse 确认的 P50/P95；重复点击拒绝数；unknown 状态数。
- 截图：请求到 PNG 落盘、落盘到 Telegram 接收的 P50/P95；字节数、尺寸、失败率。
- LLM 计量：SDK-first `look → file.write` 相比官方直传是否增加模型调用、tool turns、Token 和费用。
- 预览：端到端延迟、实际 fps、带宽、CPU、RSS、队列深度、断开恢复时间。
- 休眠：截图/预览/接管期间是否阻止睡眠，结束后释放时间。
- 稳定性：24 小时 systemd 运行、SQLite WAL/checkpoint、文件清理和资源上限。

未取得真实测量前，不设置或宣称性能提升百分比。
