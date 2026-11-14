# snow-agent CLI 命令体系与模块划分方案

> **状态：现行设计文档**｜2026-11-14。首期已交付 `help`、`init`、`host`、`command`、`exec`（契约见第 3—8、12 节）；树中其余顶层命令为规划中，调用返回结构化 `not_available` 错误。
> **AI Native 目标**：所有核心功能提供语义明确的 Subcommand、分层 Help、机器可读能力描述、结构化结果与可查询状态。人类、外部 Agent 和未来 Snow 自有 Agent 复用同一份能力定义及执行逻辑。

## 1. 产品定位与约束

Snow 是单一的本地 CLI + 可选 Daemon，负责跨设备执行、可复用的命令注册、自动化调度、异步任务，以及未来的 Agent 委派和 Snow 自身 Agent Loop。

实现语言为 Python；CLI、核心执行逻辑、Daemon 和目标端 Worker 共用同一工程，以 Python 包提供 `snow-agent` 命令入口。

- **第一优先级**：备用机执行循环 Job，主力机保留 meishi 等 CLI 的登录态，通过 SSH 调用主力机命令；不复制业务凭据。

- **AI Native 的最低契约**：任意能运行 CLI 的外部 Agent，无须 Snow 自有模型、Prompt 或 Skill，也能仅阅读 `--help` 完成配置和使用。

- **配置即确定性资源**：通过 `host`、`command`、`job` 等领域命令创建、检查与管理；配置、状态与权限均有可查询、可验证的明确接口。

- **执行位置是参数**：本地/跨设备执行不拆两个 subcommand；共用 `--host`。CLI/MCP/后期 TUI 调用同一 Core。

## 2. 顶层命令与分期

```text
snow-agent
├── help                 逐层帮助；支持机器可读格式
├── init                 初始化本地配置
├── host                 目标设备/SSH 连接管理
│   └── add | list | show | test | remove
├── command              注册可复用的本地/远程 CLI 入口
│   └── add | list | show | check | run | remove
├── exec                 一次性本地/远程命令执行
├── job                  定时与事件驱动的任务定义
│   └── create | list | show | update | validate | run
│       | enable | disable | history | schema | delete
├── task                 一次异步执行实例的生命周期
│   └── list | show | wait | result | logs | cancel | events
├── daemon               start | stop | status
├── config               get | set | list | path
├── doctor               检查环境、权限与运行时
├── mcp                  serve（stdio，可选接入）
├── delegate             run | targets | inspect（未来 Agent 委派）
└── agent                chat | run | session（未来 Snow 自有 Agent）
```

当前可用子树为 `help`、`init`、`host`（add|list|show|test|remove）、`command`（add|list|show|check|run|remove）与 `exec`；其余顶层命令调用即返回 `not_available`。

## 3. 任意 Agent 仅通过 help 即可自主操作

帮助采用**逐层披露**，不要求一次把完整系统放进上下文：

```bash
snow-agent --help                         # 顶层功能域 + 最常用工作流
snow-agent host --help                    # Host 命令组
snow-agent host add --help                # 具体必填参数、示例、返回结果
snow-agent command --help                 # 注册和复用 CLI 命令
snow-agent command add --help             # 注册参数和下一步操作
snow-agent help command add --format json # 同一命令的结构化规范
snow-agent host list --json               # 结构化结果输出
```

每个叶子命令的帮助至少包括：Purpose（用途）、Usage（调用形式）、Arguments/Options（类型、必填、默认值）、Examples（可直接执行的示例）、Output（返回字段及 stdout/stderr）、Errors（错误码与修复建议）、Next steps（下一步常用命令）、Side effects/Permissions（副作用与权限）。命令组与根级帮助以 Summary/Details、Usage、Options 与 SUBCOMMANDS 列表为主（根级另含 Examples 与快速路径），逐级下钻到叶子命令。
根帮助提供一条短的跨设备操作路径，不铺满参数：`host add → host test → exec`；对于需要复用的远端 CLI，再提示 `command add → command check → command run`。
所有 help 必须**离线可读**，不依赖 Daemon、网络、登录、模型或初始化；帮助和 JSON 规范从同一份命令声明生成，并用测试约束示例不失效。

根帮助 OPTIONS 区声明四个根级公共选项：`--help/-h`、`--json`、`--no-input`、`--version`。`--version` 文本模式输出一行 `snow-agent 0.1.0`，`--json` 时输出 `{"schema_version":1,"kind":"version","version":"0.1.0"}`；该选项仅在根级可用，子命令携带它返回结构化 `unknown_option` 错误。

## 4. Host 设备注册：连接能力，不代表业务权限

```bash
snow-agent host add main --ssh user@192.168.1.10
snow-agent host list --json
snow-agent host show main --json
snow-agent host test main
snow-agent host remove main
```

- `main` 为本地别名；SSH 地址和认证沿用标准 SSH 配置/密钥；不让模型直接管理私钥。

- `host test` 验证连接/认证和基础远程执行，不宣称 meishi 的业务登录态可用。

- 长期部署按调用端和目标端均安装 Snow 设计。SSH 承担连接与传输，目标端 Snow 承接执行和任务生命周期；首期同步入口与后续 Worker/Daemon 复用统一执行契约。

- SSH 主机密钥必须校验；拒绝静默信任未知设备。主机状态异常需有结构化错误。

## 5. Exec 一次性命令：无需提前注册

```bash
snow-agent exec -- git status
snow-agent exec --host main -- meishi unread
snow-agent exec --host main --cwd /workspace/repo -- git status
```

- 默认本地同步执行；`--host` 选择目标设备；`--cwd` 是执行主机上的路径，不是调用方路径。异步执行（返回 Task ID）随 `task` 交付。

- `--` 后是目标命令的 argv；默认不解释 shell 管道或重定向，需要 shell 时显式开启并额外检查权限。

- 远端执行的文本模式（无 `--json`）下，目标输出剥离 snow-agent 控制记录后逐块实时转发到本进程 stdout/stderr，不等待命令结束；本地执行在命令结束后写出输出。

- 直接执行保持目标命令退出码，`--json` 返回 stdout、stderr、exit_code、host、duration_ms 等字段（完整字段见 `snow-agent exec --help`）。

- SSH 断线、远端进程结果不明时使用 `unknown` 等不确定状态；不将网络故障直接视为命令未执行。

## 6. Command：可复用 CLI 入口

```bash
snow-agent command add meishi --host main --bin meishi
snow-agent command show meishi --json
snow-agent command check meishi
snow-agent command run meishi -- unread
snow-agent command list --json
snow-agent command remove meishi
```

- `command` 是命名的可执行目标配置（name、host、bin、可选 cwd），不是动态代理，也不自带 LLM。

- `command add` 仅保存配置并验证字段；`command check` 验证目标设备是否可找到/启动指定可执行程序，**不保证**其业务登录态有效；真实鉴权需运行适当的业务探测命令。

- `command run meishi -- unread` 在注册的 host 上执行注册的 bin，并把 `unread` 当 argv 传入。它不自动拦截系统里原生的 `meishi` 命令。

- `command` 可被后续 Job、外部 Agent/MCP 与 Snow Agent 引用；建议限制已注册命令的可用调用者、参数策略和远端工作目录范围。

- 注册的 Host/Command 记录不包含 SSH 私钥或业务令牌；主力机继续保留业务 CLI 的登录身份。

## 7. meishi 场景：Agent 阅读 help 后的完整链路

**一次性调用**：

```bash
snow-agent --help
snow-agent host add --help
snow-agent host add main --ssh user@192.168.1.10
snow-agent host test main
snow-agent exec --host main -- meishi unread
```

**需要多次复用**（为 Scheduler 做准备）：

```bash
snow-agent command add --help
snow-agent command add meishi --host main --bin meishi
snow-agent command check meishi
snow-agent command show meishi --json
snow-agent command run meishi -- unread
```

**Agent 的配置方式**：外部 Agent 通过 Help 发现命令，根据结构化结果完成检查和配置；未来 Snow 自有 Agent 复用相同能力声明与 Core API。若缺 SSH 地址，Agent 应询问用户，而非臆造。`meishi unread` 仅为演练示例，真实参数以实际 meishi CLI 文档和帮助为准。

## 8. help 的参考输出规范（命令自身即文档）

当前实际输出（节选自 `snow-agent command add --help`）：

```text
snow-agent command add — Register a reusable executable on a host.

Only saves and validates the configuration. BIN may be a name found via the target's SSH session PATH or an absolute path. Optional --cwd is an absolute path on the target host. Business login state is not verified here.

USAGE
  snow-agent command add NAME --host HOST --bin EXECUTABLE

ARGUMENTS
  NAME  Local alias for the command.

OPTIONS
  --host HOST       Registered host alias, or the built-in 'local'. (default: local)
  --bin EXECUTABLE  Executable name or absolute path on the target host.
  --cwd PATH        Working directory on the target host (absolute path).
  --json            Emit a machine-readable result object on stdout instead of text.
  --help, -h        Show this help.

EXAMPLES
  snow-agent command add meishi --host main --bin /opt/homebrew/bin/meishi
  snow-agent command add git --host local --bin git

OUTPUT
  stdout: confirmation; --json: {schema_version, ok, command:{name, host, bin, cwd}}.

ERRORS
  command_already_exists  A command with this name exists; nothing was overwritten.
  ...

NEXT STEPS
  snow-agent command check NAME
  snow-agent command show NAME

SIDE EFFECTS
  Writes the command entry to the user-level configuration file.
```

`snow-agent help command add --format json` 从同一份命令声明生成结构化对象，包括参数类型、必填与默认值、alias、结果字段、错误码、示例及版本。**JSON Help 是可选增强，文本 Help 是最低保障**。不要要求 Agent 必须先安装某个 Snow Skill。

## 9. Job Scheduler：复用 Host/Command，而非每次重复配置（规划中）

```bash
snow-agent job schema --format json
snow-agent job create --file ./jobs/meishi-unread.yaml
snow-agent job validate meishi-unread
snow-agent job enable meishi-unread
snow-agent job run meishi-unread
snow-agent job history meishi-unread --json
```

Job 资源定义 Trigger、Steps（Collect/Filter/Action）、时区、去重、幂等、并发、超时与补跑策略。人类、外部 Agent 与未来 Snow 自有 Agent 可根据 `job create --help` 和 `job schema` 创建同一种结构化配置；调度器只执行经过验证的 Job 定义。

```yaml
id: meishi-unread
trigger:
  cron: '*/5 * * * *'
  timezone: Asia/Shanghai
steps:
  - id: collect
    type: command
    name: meishi
    args: [unread]
  - id: filter
    type: filter
    mode: rules
    input: collect.stdout
```

> 以上 YAML **仅为候选 Schema 示例**，规则表达式、step 引用与接口字段需在实现阶段确定。

- `validate` 只检查配置不执行；实际执行 `run` 生成 Task；`enable` 使定时触发生效。

- 粗筛应尽可能使用确定性规则，不必经过 Agent；符合要求的事件再按配置产生操作。

- 备用机承担 Scheduler，主力机执行 meishi，返回数据在备用机处理。Daemon 是 Job 调度和 Task 可靠持久化的运行时。

## 10. Task 统一执行实例（规划中）

```bash
snow-agent task list --json
snow-agent task show task_123 --json
snow-agent task wait task_123 --timeout 30s
snow-agent task result task_123 --json
snow-agent task logs task_123 --follow
snow-agent task events task_123 --cursor 100 --json
snow-agent task cancel task_123
```

`task` 是一次执行实例（由异步 exec、command、job 或未来 delegate/agent 创建），不是 Job 定义。任务状态要区分 queued/running/waiting_approval/completed/failed/cancelled/unknown。事件需可持久化和按游标消费，以便发起 Agent 后续恢复和统筹；不能把未知执行状态自动重试。

## 11. Delegate 与 Agent：未来任务委派与自有 Agent

```bash
snow-agent delegate targets
snow-agent delegate inspect codex
snow-agent delegate run --agent codex --cwd /repo --task '修复登录错误'
snow-agent delegate run --agent opencode --host main --cwd /repo --task '补充测试'

snow-agent agent chat
snow-agent agent run --task '分析当前代码'
snow-agent agent session resume session_123
```

- `delegate` 专门针对外部 Agent（本机/跨机统一 `--host`），执行端能力必须调研验证。主 Agent **不限产品**。

- `agent` 是未来 Snow 自己的 Agent Loop、TUI 与无头执行入口。启用后，`snow-agent` 可作为默认 TUI 入口，`snow-agent agent run` 用于非交互任务。它与外部 Agent 一样从统一能力定义发现工具，并通过相同 Core API 执行。首期的 CLI、Help 和调度不依赖自有 Agent。

- Adapter 能力声明需暴露是否支持无头任务、结果查询、会话恢复、取消、结构化事件、订阅额度状态；不存在时标记未知或不支持，不伪造能力。

- 委派任务由统一 Task Daemon 追踪，完成后可以被主 Agent 查询或订阅，以便继续编排。

## 12. AI 友好 CLI 的统一实现要求

1. **帮助可发现且正确**：所有命令与子命令支持 `--help`；根帮助包含主线用例；示例自动测试；可机器读取的 help 与文本 help 同源。

2. **输出可解析**：业务数据 stdout，诊断信息 stderr；关键命令 `--json` 输出稳定 Schema 和结构化错误码。子命令调用中，`--json`、`--no-input` 等子命令参数须放在子命令路径之后（如 `snow-agent exec --json -- COMMAND`）；置于路径前会被当作根级参数并返回 `unexpected_argument`（`snow-agent --json exec …` 无效）。不带子命令时 `snow-agent --json` 输出根能力对象，属根级用法。

3. **不依赖交互**：脚本和外部 Agent 支持 `--no-input`；缺必要凭据或审批时清晰返回错误，不自动做危险授权。

4. **增删改查完整**：资源有 list/show/create-or-add/remove-or-delete、check/validate；命令写入的配置必须能读取和复核。`update` 类操作随后续迭代交付，当前以 remove + add 替换（冲突错误的提示引导该路径）。

5. **无隐式魔法**：不默认猜 Host、不隐式转发任意系统命令、不静默运行 shell、不假设目标端 CLI 登录态能通过 SSH 非交互会话复用。

6. **安全和幂等**：已落地 SSH 主机密钥验证、幂等资源写入（拒绝覆盖）、不自动重放和超时策略；命令白名单/策略、权限范围、敏感输出脱敏随后续迭代交付。任何模型都不能因会使用 CLI 就获得无限操作权限。

7. **Daemon 与 help 解耦**：读取 help、查看 CLI 参数规范不需要启动服务；同步 SSH exec 可直接工作；Job 和持久任务需要 Daemon。

## 13. 分阶段交付与验收

**P0 — SSH/命令复用/基础 Scheduler**：`help`、`init`、`host`、`exec`、`command`、`job`、`task` 最小集、`daemon`、`config`、`doctor`。其中 `help`、`init`、`host`、`exec`、`command` 已交付并通过帮助驱动的验收；`job`/`task`/`daemon`/`config`/`doctor` 随后续迭代交付。P0 验收为外部 Agent 只靠帮助完成设备注册、远程 meishi 调用、持久命令注册、Job 创建、启用、结果查询。运行时不依赖 LLM。
**P1 — 强化协议与运行时**：统一 JSON Help、Job Schema 版本化、stdio MCP、持久事件、重启/断线恢复、权限/幂等/审批和目标端 Snow Worker。
**P2 — 外部 Agent 委派与 Snow 自身 Agent**：`delegate` + Adapter 能力矩阵、会话续接和主 Agent 恢复；随后补充 `agent chat/run`、自有 Loop、TUI。研究 Codex、Gemini CLI、OpenCode、Claude Code、Zcode、Antigravity 时区分官方能力与未经确认的猜测。

## 14. 待确认的设计细节

- `command` 资源是否需再提供环境变量、允许参数范围、命令级权限以及默认 cwd？建议分期添加，不阻塞首期。

- 宿主 SSH 非交互环境与用户图形登录会话是否能共享 meishi 的认证状态，需要实际测试；`host test` 和 `command check` 不应给出虚假保证。

- `job` 的正式文件结构、filter 规则 DSL 和状态存储格式尚未确定，应由 `job schema` 和运行时验证共同约束。

- 后续 Adapter 的目录映射、工作区隔离、订阅额度和会话恢复需要独立研究。

**关联资料**：[产品定位与初步架构方案](https://chatgpt.com/space/page_9de4b3c9d38081919e2765bd0d34fffb) · [Agent 接入与额度感知｜调研任务书](https://chatgpt.com/space/page_9eec1d7358188191bfb8dcc2dfefb4d2)
