# 测试报告

更新时间：2026-12-16

## 基线环境

- OS：Windows 10.0.26300 x64
- Python：3.13.12
- 仓库提交：`3397234`（`v3.2.0`）
- 开发分支：`feat/wechat-multi-channel`
- 目的：记录微信适配前的原始基线，区分环境限制与后续回归。

## 已执行

| 检查 | 命令 | 结果 |
|---|---|---|
| Python 语法 | `python -X utf8 -m compileall -q telegram-bridge gadget-gateway custom-connectors tests` | 通过 |
| Gadget Gateway 单测 | `python -X utf8 -m unittest discover -s gadget-gateway/tests -v` | 56/56 通过 |
| 桥接层单测 | `PYTHONPATH=gadget-gateway python -X utf8 -m unittest discover -s tests -v` | 39 项：10 通过、6 失败、23 错误 |
| GitHub CI | GitHub Actions `CI`，提交 `3397234`，Ubuntu + Python 3.11 | `completed/success` |
| Linux 容器 Gateway 单测 | Docker `python:3.11`，从 Git 对象干净检出 | 56/56 通过 |
| Linux 容器桥接层单测 | 同上，`PYTHONPATH=gadget-gateway` | 39/39 通过 |
| Linux turn driver | `PYTHONPATH=gadget-gateway python3 gadget-gateway/tests/test_turn_driver.py` | 35/35 通过 |
| Linux socket I/O | `PYTHONPATH=gadget-gateway python3 gadget-gateway/tests/test_socket_io.py` | 5/5 通过 |

## 桥接层失败归因

桥接层失败集中在当前 Windows 环境，而非代码改动：

- `ModuleNotFoundError: No module named 'fcntl'`：项目辅助脚本使用 POSIX 文件锁。
- WSL 调用失败：`execvpe(/bin/bash) failed: No such file or directory`。
- Windows 文件权限模型导致 `0o666` 与预期 `0o644` 不一致。
- 依赖 shell/WSL 的运维脚本测试无法在本机形成有效证据。

完整原始输出由本次会话工具保存在本机临时目录；不提交可能包含环境路径的原始日志。

为解决 CRLF 干扰，Linux 验证在容器内通过 `git clone /workspace /tmp/repo` 从 Git 对象重新检出 LF 文件，而不是直接测试 Windows 工作区挂载。干净检出后两套测试全部通过，与 GitHub CI 一致。

## 尚不能宣称通过

- Linux 无头生产环境回归。
- 真实 Telegram 生产通道回归。
- 真实微信扫码、登录、消息收发和主动推送。
- Muse 真实任务执行与完全关机后的冷启动恢复。
- 数据库迁移与回滚的生产数据验证。
- 双渠道并发、故障注入、媒体安全和长时间资源测试。

## 后续门禁

P1 以后每次合并前必须至少执行：

1. Gadget Gateway 全量单测。
2. 桥接层全量单测（Linux）。
3. 新增微信协议与渠道层单测。
4. Telegram 单渠道回归。
5. 微信单渠道真实账号测试（需用户扫码）。
6. 双渠道同时运行与隔离测试。
7. 数据库迁移前后备份、恢复和回滚测试。

Mock 测试通过不计入真实端到端验收。
