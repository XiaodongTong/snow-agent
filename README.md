# snow-agent

> 人在外面，用身边的备用机指挥主力机干活；把开发方案委派给原生编码 Agent，出门回来只看 commit。

你是不是也经常遇到这些场景：
- **业务 CLI 的登录态全在主力机上**：换到备用机，想查数据或跑命令，重新登录麻烦，拷贝私钥与凭据又不安全。
- **给 AI 编码 Agent 派活，终端一关会话就丢**：长任务无法排队；装了多个 Agent（Codex、Claude Code、OpenCode 等）各自为政，缺乏统一的队列、独立验证与受控提交。

`snow-agent` 解决两件事：**跨设备复用已登录 CLI**（私钥与令牌不出机器），以及**把开发方案委派给原生编码 Agent 持久执行**（调用方离线照跑，独立验证通过才提交）。

---

## 核心能力

- **跨设备命令执行（登录态不出机器）**
  通过 `host` 注册目标设备，用 `exec --host` 经 SSH 远程调用主力机上的业务 CLI。直接复用目标机当前用户的登录态与权限，无需在备用机上配置或复制任何私钥与业务 Token。设备与命令均为注册即校验的确定性资源。

- **可复用命令**
  通过 `command` 将目标设备上的常用 CLI 注册为命名命令。注册时自动做可执行性检查（`command check`），日常调用只需 `command run <name>` 传入参数。

- **跨 Agent 任务委派（比会话更长寿）**
  通过 `delegate submit` 将开发方案交给执行端设备的原生编码 Agent（已支持 Codex、OpenCode、Claude Code、Antigravity CLI、ZCode）。
  - **离线持久运行**：提交后立即返回任务 ID，后台守护进程接管执行，终端关闭或网络断开不影响任务进行；
  - **项目队列排队**：同项目任务 FIFO 串行，异常时自动暂停防污染；
  - **独立核验与受控提交**：Agent 实现后由 Snow 独立执行验证命令，验证通过才执行 Git 提交，不凭 Agent 凭空汇报；
  - **AI Native**：任何外部 Agent 无需预装专属 Prompt 或 Skill，仅凭 `--help` 分层帮助即可自主感知能力与排错。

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

### 1. 本地体验（30 秒）
初始化配置并尝试本地执行：
```bash
snow-agent init
snow-agent exec -- git status
```

### 2. 跨机调用已登录 CLI
在备用机上注册主力机并执行远程命令：
```bash
snow-agent host add main --ssh user@192.168.1.10   # 注册设备（沿用标准 SSH 配置）
snow-agent host test main                          # 连通性与执行环境检查
snow-agent exec --host main -- meishi unread       # 直接调用主力机上已登录的命令
```

### 3. 注册常用命令
将高频远程命令注册为固定入口：
```bash
snow-agent command add meishi --host main --bin /opt/homebrew/bin/meishi
snow-agent command check meishi                    # 检查可执行性
snow-agent command run meishi -- unread            # 之后直接运行
```

### 4. 委派任务给原生编码 Agent
在项目所在机器上启动后台调度：
```bash
snow-agent daemon start
```
提交开发方案给编码 Agent（以 Codex 为例）：
```bash
snow-agent delegate submit --cwd /path/to/repo --agent codex --file ./plans/B.md
snow-agent task show <task_id>                     # 查询执行阶段、验证结果与提交状态
```
提交后即可关闭终端。任务完成后回来查看 Git commit 即可。使用 `snow-agent task list/cancel/resume` 可随时查看和管理任务。

---

## 当前边界

以下能力仍在规划中，尚未交付：定时调度（`job`）、配置管理（`config`）、环境检查（`doctor`）、MCP 接入与内置 Agent Loop。

---

## 深入了解

全部命令参数、跨设备委派完整工作流、状态机与错误处理规范，请查阅完整文档：
- [CLI 使用指南](docs/cli-usage.md)
