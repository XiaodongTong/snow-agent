# snow-agent

Cross-device command execution and agent orchestration CLI.

snow-agent 把目标设备（host）与可复用命令（command）作为确定性资源管理：先注册可通过 SSH 访问的目标设备，再在本地或目标机上执行命令，直接复用目标机用户的登录态与业务凭据，不复制私钥或业务令牌。跨 Agent 任务委派（delegate）与自动化调度（job/task/daemon）在 [docs](docs/) 中规划，随迭代交付。

## 安装

需要 Python >= 3.10，无第三方运行时依赖：

```bash
pip install .          # 常规安装
pip install -e .       # 开发安装
```

安装后获得 `snow-agent` 命令入口。

## 当前可用命令

```text
snow-agent help [COMMAND...]        # 分层帮助；--format json 输出同源的结构化能力描述
snow-agent init                     # 初始化用户级配置
snow-agent host add|list|show|test|remove          # 目标设备注册与 SSH 连通性检查
snow-agent command add|list|show|check|run|remove  # 可复用命令注册、检查与执行
snow-agent exec [--host HOST] [--cwd PATH] [--timeout DURATION] -- COMMAND [ARGS...]
```

无参数调用 `snow-agent` 预留给未来的交互式 TUI，当前降级为输出根帮助。

`job`、`task`、`daemon`、`config`、`doctor`、`mcp`、`delegate`、`agent` 已在命令树中声明但尚未实现，调用返回结构化 `not_available` 错误。

根级支持 `snow-agent --version`：文本模式输出一行 `snow-agent 0.1.0`；`--json` 输出 `{"schema_version":1,"kind":"version","version":"0.1.0"}`。该选项仅在根级可用。

退出码：确认的业务退出码原样保留；Snow 自身失败为 1；超时或中断等结果不确定的情况为 2。

文本模式（无 `--json`）下，远端执行的输出剥离 snow-agent 控制记录后逐块实时转发到本进程 stdout/stderr，不等待命令结束；`--json` 时 stdout 只有一个结果对象，字段契约见 `snow-agent exec --help`。

配置存储在 `~/.snow-agent/`（目录 0700、文件 0600、原子写入），用环境变量 `SNOW_AGENT_CONFIG_DIR` 可指定其他位置。

## 快速上手

本地执行，无需任何配置：

```bash
snow-agent exec -- git status
```

跨设备执行（备用机调用主力机上已登录的业务 CLI）：

```bash
snow-agent host add main --ssh user@192.168.1.10   # 注册目标设备，认证沿用标准 SSH 配置
snow-agent host test main                          # 检查连接、认证与目标执行环境
snow-agent exec --host main -- meishi unread       # 在目标机上执行一次
```

对需要反复调用的 CLI，注册为可复用命令：

```bash
snow-agent command add meishi --host main --bin /opt/homebrew/bin/meishi
snow-agent command check meishi
snow-agent command run meishi -- unread
```

每个命令都有分层 `--help`；外部 Agent 无需预置专属 Skill，仅凭逐级帮助与结构化结果即可完成配置、检查、执行和错误恢复。
