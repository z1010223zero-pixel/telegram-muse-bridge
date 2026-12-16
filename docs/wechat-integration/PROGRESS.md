# 微信适配与多渠道升级进度

更新时间：2026-12-16

## 当前阶段

P0 已完成源码审计与技术路线确认；进入 P1 协议层与渠道账本并行开发。

## Git 基线

- 仓库：`z1010223zero-pixel/telegram-muse-bridge`
- 基线分支：`main`
- 基线提交：`3397234`（tag `v3.2.0`）
- 开发分支：`feat/wechat-multi-channel`
- 工作区起点：干净；未修改生产服务。
- 本机 Git 代理 `127.0.0.1:7892` 不可用；本次克隆使用命令级直连，未修改全局 Git 配置。

## 已完成

- 克隆目标仓库并创建独立开发分支。
- 建立隔离研究目录 `research/`，研究产物不进入发布包。
- 并行启动第一批五个研究 Agent：
  - Agent A：腾讯官方微信插件与 iLink 协议。
  - Agent B：`wechat-ilink-demo` 与轻量/备选实现。
  - Agent C：`wx-cli` 业务架构。
  - Agent D：现有 Telegram Muse Bridge 全量源码审计。
  - Agent E：安全、账号风控、许可证与 Linux 部署风险。
- 执行 Python 语法检查：`telegram-bridge`、`gadget-gateway`、`custom-connectors`、`tests` 全部通过 `compileall`。
- 执行 Gadget Gateway 测试基线：56 项全部通过。
- 执行桥接层测试基线：39 项中 10 项通过、6 项失败、23 项错误。失败集中于 Windows 环境缺少 `fcntl`、测试调用 WSL 失败及 POSIX 文件权限断言；不是本次改动引入。完整输出保存于本机会话工具输出目录。
- 通过 GitHub API 核实基线提交 `3397234` 的 CI 为 `completed/success`。
- 启动本机 Docker Desktop，并在 `python:3.11` 容器内从 Git 对象干净检出：Gateway 56/56、桥接层 39/39 全部通过，与 CI 一致。

## 正在执行

- Agent A/B/C/D/E 全部完成，主 Agent 已交叉核验关键版本、commit、LICENSE、协议字段、授权顺序与现有核心边界。
- P0 文档已完成：`RESEARCH.md`、`ARCHITECTURE.md`、`CAPABILITY_MATRIX.md`、`SECURITY_REVIEW.md`、`TEST_REPORT.md`、`DEPLOYMENT.md`、`ROLLBACK.md`。
- 确定最小改造路径：新增 Python iLink 协议层与渠道账本，复用现有 `TurnDriver/Notifier`、SQLite turn ledger、Muse socket 和唤醒逻辑。
- Agent F 在独立 worktree `worktrees/wechat-ilink-client` 实现 iLink 协议客户端、凭据/游标持久化与离线测试。
- Agent G 在独立 worktree `worktrees/wechat-channel-store` 实现渠道模型、加性 SQLite 迁移、入站 journal、出站投递账本与备份测试。

## 实际测试证据

```text
python -X utf8 -m compileall -q telegram-bridge gadget-gateway custom-connectors tests
# 通过，无输出

python -X utf8 -m unittest discover -s gadget-gateway/tests -v
# Ran 56 tests / OK

PYTHONPATH=gadget-gateway python -X utf8 -m unittest discover -s tests -v
# Ran 39 tests / FAILED (failures=6, errors=23)
# 主要环境原因：ModuleNotFoundError: fcntl；WSL execvpe(/bin/bash) failed；Windows 权限模型

# Linux 容器（python:3.11，从 Git 对象干净检出）
python3 -m unittest discover -s gadget-gateway/tests -v
# Ran 56 tests / OK
PYTHONPATH=gadget-gateway python3 -m unittest discover -s tests -v
# Ran 39 tests / OK
PYTHONPATH=gadget-gateway python3 gadget-gateway/tests/test_turn_driver.py
# 35/35 checks passed
PYTHONPATH=gadget-gateway python3 gadget-gateway/tests/test_socket_io.py
# 5/5 socket checks passed
```

## 已知问题与阻塞

- 真实微信扫码、ClawBot 账号资格和 Muse 生产凭据必须由用户完成或授权；在其他工作完成后统一提供扫码入口，不阻塞并行开发。
- 已建立本机 Linux 容器测试环境，可执行离线单测；P4/P5 仍需独立 Linux 无头实例和真实账号验证。
- 未获得生产环境变更授权；不会修改现有 Telegram 生产服务或生产数据库。
- 研究 Agent 仍在运行，尚不对协议细节和最终技术路线下结论。

## 下一步

1. 完成并审查 Agent F/G 的独立 worktree 产物，合入渠道模型、iLink 客户端与账本。
2. 实现微信 adapter/notifier、QR login CLI 与 Gateway 入站/出站集成。
3. 完成共享账号唤醒聚合、会话隔离、命令、burst merge、幂等恢复与 context-token 补发。
4. 完成离线故障注入与 Telegram 回归后，准备真实扫码入口。
5. 在用户扫码与授权后推进 P1 真实端到端闭环。

## 提交记录

- `cd6dcba`：初始任务检查点与研究目录隔离。
- `5310fa1`：测试基线与 Linux 环境证据。
- 待提交：P0 源码研究、架构、能力矩阵与安全评审。
