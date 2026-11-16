# snow-agent

> 不用在各个 Agent 窗口之间来回切换。在同一个终端内，把开发任务派给不同的编码 Agent；关掉窗口、离开电脑，任务照样排队执行、独立验证、受控提交。

你是不是也经常遇到这样的场景：
- **在各个 Agent 窗口之间来回切换**：电脑里装了 Codex、Claude Code、OpenCode 等各种 Agent，派活时要在不同窗口或客户端之间反复跳转、各自盯进度。
- **终端一关会话就丢**：各个 Agent 各自为政，长任务无法离线排队，人离开或网络中断后执行中止，更缺乏跨 Agent 的统一项目队列、独立结果验证与受控提交纪律。

`snow-agent` 让你**在一个终端窗口内统筹所有 Agent 的持久执行**：通过统一入口将方案委派给指定原生 Agent，后台守护进程接管排队与执行；代码实现后由 Snow 独立运行验证命令，验证通过才受控提交 Git。此外，也提供跨设备命令执行与常用命令管理等辅助能力。

---

## 核心能力

- **跨 Agent 统一委派（告别窗口切换与会话中断）**
  通过 `delegate submit --agent <name>`，在一个终端内把开发方案交给任意原生编码 Agent。
  - **一个入口统筹**：无需打开多个 Agent 客户端或终端分屏，统一提交、统一查进度；
  - **离线持久运行**：提交后立即返回任务 ID，后台守护进程接管执行，终端关闭或网络断开不影响任务进行；
  - **项目队列排队**：同项目任务 FIFO 串行推进，异常时自动暂停防污染；
  - **独立核验与受控提交**：Agent 实现后由 Snow 独立执行验证命令，验证通过才执行 Git 提交，不凭 Agent 凭空汇报；
  - **AI Native**：任何外部 Agent 无需预装专属 Prompt 或 Skill，仅凭 `--help` 分层帮助即可自主感知能力与排错。

- **辅助能力：设备连接与常用命令**
  - **跨设备命令执行**：通过 `host` 注册设备，经 SSH 调用远端命令（`exec --host`），直接复用远端当前用户的登录态与权限；
  - **常用命令托管**：通过 `command` 将常用 CLI 注册为命名命令并自动检查可执行性，日常使用 `command run` 快速调用。

---

## 已支持的 Agent

运行 `snow-agent delegate targets` 可一键检测本机已安装且可用的 Agent：

| 标识 (`--agent`) | 对应工具 | 特点与运行环境 |
| --- | --- | --- |
| `codex` | Codex CLI | 沙盒隔离执行，任务目录按需授权 |
| `claude-code` | Claude Code CLI | 复用本机登录态，无人值守执行 |
| `opencode` | OpenCode CLI | 自动识别凭据与模型，需配置放行权限 |
| `antigravity` | Antigravity CLI (`agy`) | 全放行模式执行，建议独立沙盒仓库 |
| `zcode` | ZCode Desktop | 经桌面端内置 bundle 无头执行 |

---

## 安装

已发布至 [PyPI](https://pypi.org/project/snow-agent/0.1.0/)，要求 Python >= 3.10，零第三方运行时依赖：

```bash
pip install snow-agent         # PyPI 安装
uvx snow-agent --version       # 免安装直接运行（推荐尝鲜）
pipx install snow-agent        # 独立环境安装
```

---

## 快速开始

### 1. 委派任务给原生编码 Agent（本机主线）

初始化配置并启动后台调度器：
```bash
snow-agent init
snow-agent daemon start
snow-agent delegate targets                        # 查看本机可用的 Agent
```

提交开发方案给编码 Agent（以 Codex 为例）：
```bash
snow-agent delegate submit --cwd /path/to/repo --agent codex --file ./plans/feat.md
snow-agent task show <task_id>                     # 查询执行阶段、验证结果与提交状态
```
提交后即可关闭终端，后台守护进程接管排队与执行；任务完成且验证通过后自动受控提交 Git。使用 `snow-agent task list/cancel/resume` 可随时查看和管理任务。

### 2. 辅助能力：跨设备调用与常用命令

如需跨机调用或管理常用命令：
```bash
snow-agent host add main --ssh user@192.168.1.10   # 注册设备
snow-agent exec --host main -- meishi unread       # 跨机执行远端命令
snow-agent command add meishi --host main --bin /opt/homebrew/bin/meishi
snow-agent command run meishi -- unread            # 作为命名命令快速复用
```

---

## 当前边界

以下能力仍在规划中，尚未交付：定时调度（`job`）、配置管理（`config`）、环境检查（`doctor`）、MCP 接入与内置 Agent Loop。此外，跨设备命令执行与跨设备委派转发仍属早期功能，持续完善中。

---

## 深入了解

全部命令参数、跨设备委派完整工作流、状态机与错误处理规范，请查阅完整文档：
- [CLI 使用指南](docs/cli-usage.md)
