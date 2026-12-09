# snow-agent CLI 命令体系与模块划分方案

> **状态：现行设计文档**。已交付 `help`、`init`、`skill`、`upgrade`、`host`、`command`、`exec`（契约见第 2、3—8、13 节）、委派链路 `delegate`、`task`、`daemon`（契约见第 10—11 节）、内置 Agent Loop `agent`（契约见第 12 节）、运维命令 `config`、`doctor`（契约见第 9 节）与自动化 `job`（契约见第 9 节）；树中其余顶层命令为规划中，调用返回结构化 `not_available` 错误。
> **AI Native 目标**：所有核心功能提供语义明确的 Subcommand、分层 Help、机器可读能力描述、结构化结果与可查询状态。人类、外部 Agent 和 Snow 内置 Agent 复用同一份能力定义及执行逻辑。

## 1. 产品定位与约束

Snow 是单一的本地 CLI + 可选 Daemon，负责局域网设备配对、可复用的命令注册、自动化调度、异步任务、Agent 委派与 Snow 内置 Agent Loop。

实现语言为 Python；CLI、核心执行逻辑、Daemon 和目标端 Worker 共用同一工程，以 Python 包提供 `snow` 与 `snow-agent` 两个等价命令入口（同一 `main`）。

- **第一优先级**：跨设备协同改为局域网 HTTP 配对：被调用方 daemon 监听、其主人浏览器确认授权，调用方凭与来源 IP 绑定的长期凭据使用委派与任务能力；不复制业务凭据，也不开放任意命令的远程执行。

- **AI Native 的最低契约**：任意能运行 CLI 的外部 Agent，无须 Snow 自有模型或 Prompt，也能仅阅读 `--help` 完成配置和使用。可选的 `skill` 命令可向已验证 Skill 目录的 Agent 写入薄的发现用 Skill，方便会加载 Skills 的调用方注意到 snow-agent；不安装也能完整使用 CLI。

- **配置即确定性资源**：通过 `host`、`command`、`job` 等领域命令创建、检查与管理；配置、状态与权限均有可查询、可验证的明确接口。

- **委派位置是参数**：委派与任务操作以 `--host` 选择本机或已配对设备；`exec`/`command` 只在本机执行。CLI/MCP/后期 TUI 调用同一 Core。

## 2. 顶层命令与分期

```text
snow-agent
├── help                 逐层帮助；支持机器可读格式
├── init                 初始化本地配置
├── skill                向已验证 Skill 目录的 Agent 安装可选的 snow 发现 Skill
├── upgrade              把当前安装更新到 PyPI 最新稳定版（--check 只查询）
├── host                 设备配对管理（调用方 pair/list/show/remove；被调用方 paired/unpair）
│   └── pair | list | show | remove | paired | unpair
├── command              注册可复用的本机 CLI 入口
│   └── add | list | show | check | run | remove
├── exec                 一次性本机命令执行
├── job                  定时采集 → 确定性粗筛 → 后续动作（已交付）
│   └── add | list | show | enable | disable
│       | run-now | history | remove
├── task                 一次异步执行实例的生命周期
│   └── list | show | cancel | pause | delete | resume | report
├── delegate             外部 Agent 委派与项目串行调度
│   └── submit | targets | models
├── daemon               start | stop | status
├── config               只读脱敏配置查看（已交付）
│   └── path | show
├── doctor               七域结构化健康诊断树（已交付）
├── mcp                  serve（stdio，可选接入）
└── agent                providers | setup | models | search | sessions | chat | run（Snow 内置 Agent，已交付）
```

当前可用子树为 `help`、`init`、`skill`、`upgrade`、`host`（pair|list|show|remove|paired|unpair）、`command`（add|list|show|check|run|remove）、`exec`、`delegate`（submit|targets|models）、`task`（list|show|cancel|pause|delete|resume|report）、`daemon`（start|stop|status）、`agent`（providers|setup|models|search|sessions|chat|run）、`job`（add|list|show|enable|disable|run-now|history|remove）、`config`（path|show）与 `doctor`；其余顶层命令（`mcp`）调用即返回 `not_available`。

### upgrade

`snow upgrade` 与 `snow-agent upgrade` 是同一命令，更新**当前进程所属的那一份安装**。版本检查只请求 `https://pypi.org/pypi/snow-agent/json`，采用未 yanked 的最高 `X.Y.Z` 稳定版。已是该版本或更高时成功退出且不改安装。`--check` 只比较版本。

- `pip` 安装执行当前解释器的 `python -m pip install --upgrade snow-agent`。发行版位于用户 site 时附加 `--user`；解释器带 PEP 668 `EXTERNALLY-MANAGED` 标记且不在虚拟环境中时附加 `--break-system-packages`。
- `pipx` 安装执行 `pipx upgrade snow-agent`。`uv tool` 安装（环境根目录有 `uv-receipt.toml`，或路径位于 `uv/tools`）执行 `uv tool upgrade --reinstall-package snow-agent snow-agent`：uv 会缓存 PyPI 索引元数据，刚发布的新版本可能被缓存挡住而误报 "Nothing to upgrade"，该参数隐含对 snow-agent 缓存的强制刷新，依赖仍走缓存。`uv-receipt.toml` 把 snow-agent 精确 pin 在某个版本（`uv tool install snow-agent==X.Y.Z`，`s-tag` 升级本地安装就是这样装的）时改执行 `uv tool install --reinstall-package snow-agent snow-agent@latest`：`uv tool upgrade` 对精确 pin 的工具不安装任何东西且仍退出 0，重装同时解除 pin。
- 源码 editable、本地路径或 VCS 安装不会被 PyPI 包覆盖，有新版本时分别返回 `upgrade_editable`、`upgrade_unmanaged`。没有发行版元数据时返回 `upgrade_not_installed`。
- `uvx` / `uv tool run` 的一次性环境没有可持久替换的安装。有新版本时返回 `upgrade_ephemeral`，下一步是 `uvx --refresh snow-agent`，或先 `uv tool install snow-agent`。
- 命令不接受包名、版本号或索引 URL，不用 sudo。安装器输出里的 URL 用户信息会从错误详情中去掉。
- 版本检查的代理选择与 curl 一致：`https_proxy`/`HTTPS_PROXY` 优先于 `all_proxy`/`ALL_PROXY`，`http_proxy` 不用于这次 HTTPS 请求，`no_proxy`/`NO_PROXY` 命中则直连。环境里没有代理变量时使用操作系统代理（macOS 系统配置、Windows Internet 设置），包括只配置了 SOCKS 的系统代理。支持 `http`、`https` 和 `socks4`/`socks4a`/`socks5`/`socks5h`；没写协议的代理地址按 HTTP 代理，缺省端口与 curl 一样是 1080。不关闭 TLS 校验。
- 版本检查的 TLS 信任由 `core/upgrade_tls.py` 提供，与安装器一致：经 `truststore`（pip 内置的同一个库）信任操作系统证书库，并叠加安装器被配置的 CA 包——`SSL_CERT_FILE`、`SSL_CERT_DIR`，`PIP_CERT` 与 pip 配置文件（`pip.conf`/`pip.ini` 各级位置及 `PIP_CONFIG_FILE`）中的 `cert`，以及 `REQUESTS_CA_BUNDLE`、`CURL_CA_BUNDLE`。`truststore` 不可导入（平台或 Python 构建不支持）时退回 `ssl.create_default_context()`。读不出或路径不存在的 CA 包被跳过；证书与主机名校验始终开启。
- `upgrade_check_failed` 的 `details.reason` 是底层错误文本（URL 用户信息已去掉），不是只有异常类名；系统证书库给出的拒绝原因使用操作系统的语言。当前安装可原地升级（`can_upgrade`）时，`next_steps` 追加安装器自己的升级命令。
- 成功后当前进程仍是旧代码。`daemon_running` 为真时，调度器要 `daemon stop` 后再 `daemon start` 才加载新代码；已经在跑的 Worker 把当前轮次跑完。
- `--check` 在有新版本但不能自动替换时仍成功退出：`can_upgrade` 为 false，`blocker` 为上面的错误码。真正执行升级时同一情况改为该错误码的失败结果。

## 3. 任意 Agent 仅通过 help 即可自主操作

帮助采用**逐层披露**，不要求一次把完整系统放进上下文：

```bash
snow-agent --help                         # 顶层功能域 + 最常用工作流
snow-agent host --help                    # Host 命令组
snow-agent host pair --help               # 具体必填参数、示例、返回结果
snow-agent command --help                 # 注册和复用 CLI 命令
snow-agent command add --help             # 注册参数和下一步操作
snow-agent help command add --format json # 同一命令的结构化规范
snow-agent host list --json               # 结构化结果输出
```

叶子命令的帮助各节按声明内容渲染：Purpose（用途）、Usage（调用形式）、Arguments/Options（类型、必填、默认值）、Examples（可直接执行的示例）、Output（返回字段及 stdout/stderr）、Errors（错误码与修复建议，声明了错误码的命令必须包含）、Next steps（下一步常用命令）、Side effects/Permissions（副作用与权限）。命令组与根级帮助以 Summary/Details、Usage、Options 与 SUBCOMMANDS 列表为主（根级另含 Examples 与快速路径），逐级下钻到叶子命令。
根帮助提供一条短的跨设备操作路径，不铺满参数：`daemon start --port → host pair → delegate submit --host`；对于需要复用的本机 CLI，提示 `command add → command check → command run`。
所有 help 必须**离线可读**，不依赖 Daemon、网络、登录、模型或初始化；帮助和 JSON 规范从同一份命令声明生成，并用测试约束示例不失效。

根帮助 OPTIONS 区声明四个根级公共选项：`--help/-h`、`--json`、`--no-input`、`--version`。`--version` 文本模式输出一行 `snow-agent 0.1.0`，`--json` 时输出 `{"schema_version":1,"kind":"version","version":"0.1.0"}`；该选项仅在根级可用，子命令携带它返回结构化 `unknown_option` 错误。

## 4. Host 设备配对：授权即边界

```bash
snow-agent daemon start --port 8801                # 被调用方：监听并输出 http://<ip>:8801
snow-agent host pair http://192.168.1.10:8801 main # 调用方：发起配对并阻塞等待确认
snow-agent host list --json
snow-agent host show main --json
snow-agent host remove main
snow-agent host paired                             # 被调用方：查看允许调用本机的设备
snow-agent host unpair main                        # 被调用方：解除配对（立即生效）
```

- `main` 为调用方本地别名；`ADDRESS` 是被调用方 daemon 启动时打印的 `http://<ip>:<port>`。配对链接输出到 stderr，只能在被调用方本机浏览器完成确认；链接只含一次性配对码，不含长期凭据。

- 每次调用必须同时满足"来源 IP 在该配对白名单内"与"携带该配对的有效凭据"；调用方 IP 变化返回 `pairing_ip_changed`，被解除配对返回 `pairing_rejected`，未配对请求得到统一 404。

- 配对只开放委派与任务操作（`delegate submit/targets`、`task list/show/cancel/pause/delete/resume`，list 透传视图与分页条件）；不存在任意命令的远程执行路径。被调用方凭据只存哈希，`host paired/unpair` 即时生效。

- 存量配置中的 SSH 主机记录不崩溃：列出时标注已移除，使用时返回 `ssh_transport_removed` 并引导重新配对。

## 5. Exec 一次性命令：本机执行

```bash
snow-agent exec -- git status
snow-agent exec --cwd /workspace/repo -- git status
```

- 本地同步执行；`--cwd` 是本机路径。`exec` 自身不产生任务 ID；持久异步执行由 `delegate submit` 提交的委派任务承载（见第 10—11 节），跨设备工作同样走委派。

- `--` 后是目标命令的 argv；默认不解释 shell 管道或重定向，需要 shell 时显式开启并额外检查权限。

- 命令结束后写出输出；直接执行保持目标命令退出码，`--json` 返回 stdout、stderr、exit_code、host、duration_ms 等字段（完整字段见 `snow-agent exec --help`）。

- 超时或中断等结果不明时使用 `unknown` 等不确定状态。

## 6. Command：可复用 CLI 入口

```bash
snow-agent command add meishi --host local --bin meishi
snow-agent command show meishi --json
snow-agent command check meishi
snow-agent command run meishi -- unread
snow-agent command list --json
snow-agent command remove meishi
```

- `command` 是命名的可执行目标配置（name、host、bin、可选 cwd），不是动态代理，也不自带 LLM。

- `command add` 仅保存配置并验证字段（`--host` 只接受 `local`，其他值返回 `remote_exec_unsupported`）；`command check` 验证本机能否找到指定可执行程序，**不保证**其业务登录态有效；真实鉴权需运行适当的业务探测命令。

- `command run meishi -- unread` 在注册的 host 上执行注册的 bin，并把 `unread` 当 argv 传入。它不自动拦截系统里原生的 `meishi` 命令。

- `command` 可被后续 Job、外部 Agent/MCP 与 Snow Agent 引用；建议限制已注册命令的可用调用者、参数策略和远端工作目录范围。

- 注册的 Command 记录不包含业务令牌；调用方的配对凭据只保存在其本机配置（0600），不出现在任何输出或日志中。

## 7. meishi 场景：Agent 阅读 help 后的完整链路

命令只在本机执行；跨设备委派先配对：

```bash
snow-agent --help
snow-agent host pair --help
snow-agent daemon start --port 8801                 # 在运行 meishi 的设备上
snow-agent host pair http://192.168.1.10:8801 main  # 在调用方，确认在被调用方浏览器完成
snow-agent delegate submit --host main --cwd /repo --agent codex --task '运行 meishi unread 并汇报'
```

**需要多次复用**（本机）：

```bash
snow-agent command add --help
snow-agent command add meishi --host local --bin meishi
snow-agent command check meishi
snow-agent command show meishi --json
snow-agent command run meishi -- unread
```

**Agent 的配置方式**：外部 Agent 通过 Help 发现命令，根据结构化结果完成检查和配置；Snow 内置 Agent 复用相同能力声明与 Core API。若缺配对地址，Agent 应询问用户，而非臆造。`meishi unread` 仅为演练示例，真实参数以实际 meishi CLI 文档和帮助为准。

## 8. help 的参考输出规范（命令自身即文档）

当前实际输出（节选自 `snow-agent command add --help`）：

```text
snow-agent command add — Register a reusable executable on this device.

Only saves and validates the configuration. BIN may be a name found on PATH or an absolute path. Optional --cwd is an absolute path. Business login state is not verified here.

USAGE
  snow-agent command add NAME [--host local] --bin EXECUTABLE

ARGUMENTS
  NAME  Local alias for the command.

OPTIONS
  --host HOST       Execution host; only the built-in 'local' is accepted. (default: local)
  --bin EXECUTABLE  Executable name or absolute path on this device.
  --cwd PATH        Working directory on this device (absolute path).
  --json            Emit a machine-readable result object on stdout instead of text.
  --help, -h        Show this help.

EXAMPLES
  snow-agent command add git --host local --bin git
  snow-agent command add meishi --host local --bin /opt/homebrew/bin/meishi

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

`snow-agent help command add --format json` 从同一份命令声明生成结构化对象，包括参数类型、必填与默认值、alias、结果字段、错误码、示例及版本。**JSON Help 是可选增强，文本 Help 是最低保障**。不要要求 Agent 必须先安装某个 Snow Skill；`snow-agent skill` 仅作为可选发现辅助。

## 9. 运维命令 `config` / `doctor` 与自动化 `job`（已交付）

### 9.1 `config`：只读脱敏配置查看

`snow-agent config path` 输出激活配置目录（及来源：`SNOW_AGENT_CONFIG_DIR` 环境变量、开发默认 `~/.snow-agent-dev` 或发布默认 `~/.snow-agent`）与每个核心文件的存在性与权限元数据；`snow-agent config show [--section SECTION] [--config PATH]` 分区输出运行时身份、相关环境变量（URL 形态的值剥离 `user:pass@`）、文件路径与生效配置：hosts（含被叫侧 pairings）、commands、models（密钥只报 `key_source`/`key_configured`，自定义 headers 只报名称列表）、search、jobs 与 daemon（从 pid 文件判活）。

核心约束（`core/config_inspect.py`）：

- **严格只读零副作用**：绝不调用 `ConfigStore.load()`（其内部创建目录布局），不创建任何目录或文件；对空目录执行 `config path` / `config show` 后目标目录仍不存在（测试断言保护）。
- **分区容错**：单个文件损坏只把该分区标为 `status: "invalid"` 并附脱敏错误，其余分区照常输出。
- `--section` 取值 `all|paths|env|hosts|commands|models|search|jobs|daemon`，非法值报 `invalid_option_value`。

### 9.2 `doctor`：离线优先的结构化诊断树

`snow-agent doctor [--only CATEGORY] [--network] [--config PATH] [--timeout DURATION] [--strict]` 覆盖 7 个诊断域：`env`（python/git/shell/CLI 解析/配置目录）、`models`（配置与凭据离线校验、目录缓存 TTL）、`search`、`daemon`（进程判活 + 只读打开 `tasks.sqlite3` 核对 schema 与 blocked/unknown 计数）、`hosts`（含 legacy SSH 告警）、`adapters`（六个委派目标的原生探测，Grok Build 三个名字共用一次探测，并发上限 6、单目标受 `--timeout` 约束）与 `jobs`。每个检查产出 `pass|warn|fail|skip` 与可执行 `next_steps`；`--json` 输出 `{schema_version, ok, status, mode, duration_ms, summary, categories, next_steps}`；退出码 0 除 `fail`（或 `--strict` 下有 `warn`）外恒为 0。

- 默认基于本地配置和原生 CLI 探测，SQLite 以 `mode=ro` 打开。原生 CLI 可访问账号服务。
- `--network` 增加受 `--timeout` 约束的并发只读探针：已配对 host 各发一次 `targets` RPC，模型端点按去重后的 `(provider, protocol, base_url)` 各发一次 `/models` 列表调用（401/403 → fail，无列表路由 → warn，超时/不可达 → fail）。
- 全程零凭据：探测结果、错误摘要与日志均不含密钥、token 或消息正文（`tests/test_no_secret_leak.py` 断言保护）。

### 9.3 `job`：定时采集 → 确定性粗筛 → 后续动作

```bash
snow-agent job add NAME (--spec FILE | --every DURATION | --cron EXPR) [短参数]
snow-agent job list [--enabled-only]
snow-agent job show NAME
snow-agent job enable NAME        # 重新从现在计算 next_run_at（不补跑）
snow-agent job disable NAME       # 清空 next_run_at；运行中的轮次不受影响
snow-agent job run-now NAME       # 前台立即执行一次（trigger=manual）
snow-agent job history NAME [--limit N]    # 默认 20，范围 1-100
snow-agent job remove NAME
```

```yaml
schedule:
  kind: cron            # 或 interval
  expr: '*/15 9-18 * * 1-5'
  timezone: Asia/Shanghai   # 'local'（默认）或 IANA 名称
collector:
  kind: exec            # 或 command（已注册命令名 + args）
  argv: ['/bin/echo', 'hello']
  timeout_s: 20
filter:
  mode: json_path       # always | exit_code | stdout_nonempty | contains | regex | json_path
  path: unread
  op: nonempty
  negate: false
action:
  kind: delegate        # command | exec | agent | delegate
  agent: codex
  cwd: ~/work/mail
  task_template: 'handle {{collector_stdout}}'
overlap_policy: skip    # skip（同一 job 同时最多一个运行）| allow
```

关键不变量（实现于 `core/job_schedule.py`、`core/job_filter.py`、`core/job_store.py`、`core/job_runner_core.py`、`core/job_scheduler.py`、`runtime/job_runner.py`）：

- **单 Daemon 复用**：Job 调度钩子挂载在 `runtime/daemon.py` 的 `run_loop()` 内（独立异常边界），每个 tick 先回收死 runner（`job_runner_died`）再为到期 job 拉起 `python -m snow_agent.runtime.job_runner <run_id>` 子进程；不引入第二套守护进程。
- **数据隔离**：定义与历史存放在独立的 `jobs.sqlite3`（schema v1，WAL + busy_timeout；每 job 保留最近 100 条 `job_runs`），不改 `config.json`、不碰 `tasks.sqlite3`。
- **委派 FIFO 零冲突**：`delegate` 动作以普通调用方身份走 `submit_delegation`（幂等键 `job-<name>-<run-id>`）进入标准委派队列；本机提交需 daemon 在运行，否则运行记录为 `failed`/`daemon_not_running`。
- **确定性粗筛**：采集进程未退出或退出码不在 `expect_exit_codes`（默认 `[0]`）时记采集失败（`failed`/`timed_out`；仅 `mode=exit_code` 视作未命中）；未命中结束为 `filtered`，不触发任何动作（零 LLM/零委派开销）。`command`/`exec` 动作默认把采集 stdout 作为 stdin 传入，并以 `SNOW_JOB_NAME`/`SNOW_JOB_RUN_ID`/`SNOW_JOB_TRIGGER` 环境变量注入元数据。
- **不补跑**：每次触发都从「现在」计算下一次 `next_run_at`，停机恢复后到期 job 只触发一次。
- 调度表达式为 interval（`util.parse_duration`，最小 10s）与标准 5 字段 cron（`*`、`*/step`、`a-b`、`a-b/step`、`a,b,c`；星期 0 与 7 均为周日；IANA 时区经 `zoneinfo`）。
- 校验前置：`job add` 在写入前解析调度、预编译正则、解析 collector 引用的命令与 delegate 引用的 agent/host（错误码 `invalid_job_name`、`job_already_exists`、`invalid_schedule`、`invalid_job_spec`、`command_not_found`、`host_not_found`、`unknown_agent`）。

- 备用机承担 Scheduler，主力机执行 meishi，返回数据在备用机处理。Daemon 是 Job 调度和 Task 可靠持久化的运行时。

## 10. Task：委派任务的生命周期

```bash
snow-agent task list --host main --cwd /workspace/repo --json
snow-agent task show t-0000000000000000 --host main --json
snow-agent task cancel t-0000000000000000 --host main
snow-agent task resume t-0000000000000000 --host main

# 本机任意 shell，只需要 task id，不需要 SNOW_TASK_SOCKET
snow-agent task report t-0000000000000000 --stage done --summary "分支差异已同步"
snow-agent task report t-0000000000000000 --stage implemented --summary "实现了计划"
# coding 提交轮仍用证据文件；有 socket 时走当前轮次，没有也可在该轮本地提交
snow-agent task report t-0000000000000000 --stage committed --evidence-file /absolute/task-dir/products/committed.json
```

`task` 管理一次持久执行实例，当前服务于委派闭环（见第 11 节）；异步 exec/command、Job 和未来 Agent 后续按同一任务语义接入。`list` 展示项目内任务顺序及阻塞关系（文本输出顶部为视图页眉、状态计数与细横线，每条任务为人类优先的双行卡片：首行两位补零序号 + 定宽左置状态徽章 + 标题使标题列垂直对齐，次行缩进至标题列以 ` · ` 串联任务 ID、agent、已知模型与思考强度（`模型 (档位)`，仅模型，或仅 `reasoning=档位`；ZCode 用启动时固定的 `zcode-model.json`，其他目标用已提交的 `model-selection.json`；缺失、损坏或未启动的 ZCode 省略；弱化样式，非 TTY / `NO_COLOR` 为同一纯文本）、必要阶段、本地时间区间与归档标记，有方案路径时第三行 `↳ 路径`；标题来自提交时的 `--title`，缺失显示 `(no title)`）；`show` 统一提供标题、阶段、验证结论、提交哈希、失败原因、下一步建议和原生 Agent 会话引用（`session.native_viewer` 按目标给出查看指引：codex 为 `codex resume <session-id>`、opencode 为 `opencode export <session-id>`、claude-code 为 `claude --resume <session-id>`，antigravity 指引查看执行设备 `~/.gemini/antigravity-cli/conversations/` 目录，zcode 为 `node <zcode.cjs> --resume <session-id>` 并提示会话数据在执行设备 `~/.zcode/cli/db/db.sqlite` 与 `~/.zcode/cli/log/` JSONL）。外部流程轮询 `show --json` 获取进度与最终结论；完整对话通过原生 Agent 查看。

状态为 queued/running/paused/blocked/unknown/completed/cancelled，阶段为 preflight/implement/commit/finalize。持有项目队列执行权的只有 queued/running/blocked/unknown（`paused` 与终态不占位）；`list` 按 `--type` 分两个视图：queue（默认）展示热库非终态任务、按执行顺序排列（持槽状态按入队序号升序，`paused` 恢复时排到队尾故列在等待任务之后，按位置翻页），history 展示 completed/cancelled 终态任务、按不可变创建序 seq 倒序并把热库与归档合并成一个连续 keyset 分页（默认 10 条、上限 20）。执行端热库默认保留最近 20 条终态历史，超出的最老任务自动归档到 `logs/tasks/<task_id>/`（可经 show/cancel/delete 按 ID 访问），seq 使用持久单调计数，删空热库也不复用。`coding` 在 preflight 发现既有未提交改动时先驱动 Agent 原样提交并由 Snow 校验提交树，随后由 Agent 分别上报实现完成和提交完成；回报按任务、阶段与执行轮次授权并幂等持久化，只接受当前轮次与阶段。Snow 核对上报、Agent 写入停止与 Git 状态后再结项；原生进程退出或 success 信封不等于 completed。`free` 不进入 commit。Worker 在提示词末尾追加上报说明；`task report --stage done --summary` 被接受后立即结项并释放队列，Agent 进程成功退出且尚未上报时同样结项。

失败与漏报统一进入**有限恢复流程**：每个恢复周期最多执行 3 次（首次 + 最多 2 次自动重试），失败后按数据库延迟（5s、30s）排回队列，Worker 不持锁睡眠；第 3 次失败进入 `paused` 并释放项目队列，由用户 `task resume` 恢复。预算与退避持久化，daemon/Worker 重启不清零、不重复扣减；分阶段成功推进开启新阶段预算，同阶段 Worker 重启与重复核实不重置，人工 resume 才开启新恢复周期；漏报补报与异常重试共享同一 3 次上限。Git 基线漂移、提交核实歧义等重执行无法解决的问题确认进程停止后直接 `paused`（不消耗预算），进程组核验超时仍以 `agent_processes_alive` 阻塞、由 Daemon 在进程组退出后自动重审。Agent 负责实现阶段的自测；失败处理后 `resume` 续接同一会话完成实现或上报。`resume` 先核实记录的事实（进程、回报、Git 基线）再从确认阶段续接，不重复实现或提交；核实通过后排到项目**当前队尾**（保留原 task_id 与不可变 seq），核实不能续接时返回 `resume_not_ready` 并保持原状态。实现阶段缺少原生会话且无有效上报时，从不可变方案与已核实事实开新会话；commit 阶段缺会话时建立只补报剩余提交消息的新会话。queued/running/completed/cancelled 状态不能 resume（cancelled 不再有例外），归档终态同样不能 resume。preflight 发现受管仓库（含未被忽略的嵌套仓库）有未提交变更时先启动最多 2 轮独立预提交轮次由 Agent 原样提交（若提交内容与 preflight 候选树或分支祖先不符则以 `pending_commit_mismatch` 直接 paused）；若多轮后仍有未提交变更，任务以 `worktree_not_clean` 进入有限重试并最终 `paused`，Snow 不 reset/clean/stash；预算耗尽后不因工作区变干净而自动重启，清理后 `task resume` 续接。

`pause`、`cancel`、`delete` 共用统一停止流程：先持久化请求，停止本任务的 Agent 与可写工具子进程并核实写入结束；有本任务产生的未提交变更时按冻结基线程序回滚（保留用户原有改动、任务外改动与已完成提交），无法归属（preflight 未冻结基线、HEAD 偏离基线）时返回 `stop_rollback_unsafe` 并保留请求待重试。`paused` 不自动重启、不占队列；取消对排队/暂停任务直接生效，completed 可补取消（记录 `previous_state`），重复取消幂等；删除移除任务与从表、任务目录及归档（保留工作区与 Git 提交），幂等键转墓碑（同键重提返回 `task_deleted`）。没有活 Worker 时由执行端直接完成停止，daemon 停止调度也可受理。`task report` 是本机接口：知道 task id 即可上报，不依赖 `SNOW_TASK_SOCKET`。`done` 结束 free 任务；`implemented --summary` 记录 coding 实现并保留既有提交轮；`committed` 的证据文件仍触发受控提交。有 socket 时，实现/提交的证据文件仍交给当前轮次校验。不接受远程指定。

跨设备查询与控制路由到执行设备的权威记录（SQLite 任务存储）；`--host` 经 HTTP 配对通道转发到执行端（凭据与来源 IP 双重校验，只开放委派与任务操作），本地调用直接读写本地核心。Daemon 与 Worker 的运行诊断日志位于执行设备配置目录的 `logs/`（`daemon.log`、`worker-<task_id>.log`），只记录阶段转换与调度事件，不含方案正文或凭据。

## 11. Delegate：完整项目变更任务与外部 Agent

```bash
# 可用目标以执行设备实际探测结果为准（codex / opencode / claude-code / antigravity / zcode / Grok Build（cursor、grok、grok-build））
snow-agent delegate targets --host main
snow-agent delegate models --agent codex

# workflow 默认 coding；自由委派显式传 free
snow-agent delegate submit --cwd /workspace/repo --agent codex --title '实现功能 B' --file ./plans/B.md
snow-agent delegate submit --cwd /workspace/repo --agent codex --workflow free --title '检查分支并写报告' --task '检查各仓库分支并写报告'
snow-agent delegate submit --cwd /workspace/repo --agent codex --title '重构方案 C 落地' --file ./plans/C.md
snow-agent delegate submit --host main --cwd /workspace/repo --agent codex --title '处理 issue 123' --file ./plans/B.md --idempotency-key issue-123-B
snow-agent delegate submit --cwd /workspace/repo --agent codex --title '修复登录失败' --task '修复登录失败并补充验证'
```

- `submit` 异步持久化完整流程 Task，返回 task_id、host、project、state、queue_position、workflow。`--host` 为执行设备，默认 local；`--cwd` 为执行目录，`--deliver-from` 在隔离检出上指定仍检出交付分支的原工作区；`--title` 必填，是把需求提炼为一行少于 50 字符（最多 49 字）的标题，规范化后随任务持久化并纳入幂等指纹，`task list`/`task show` 以它为主要标识（缺失回退 `(no title)`，旧版配对端忽略该字段不报错）；`--file` 为调用端文件，提交后保存不可变快照（UTF-8，最大 256 KiB）；与 `--task` 互斥且必选其一。执行设备 daemon 未运行时返回 `daemon_not_running` 并提示 `daemon start`。
- **`--workflow` 可选，默认 `coding`。** 内置值为 `coding`（兼容旧名 `code-change`）与 `free`，其他值返回 `unsupported_workflow`。两个值都作用于已交付的全部目标。流程内部保留标识与步骤边界，不提供配置文件加载或工作流注册管理入口。
- `coding` 固定流程：启动检查（若发现既有未提交改动，先由 Agent 在独立轮次中原样提交并经 Snow 校验树与祖先关系，再冻结干净基线）→ 新 Agent 会话先按最新源码审视方案、实现并自测 → implemented 当场校验并记录 Git 快照 → 续接同任务会话生成提交信息 → committed 当场校验并提交 Git → Snow 核对进程与 Git，并把核实提交合回交付分支后结项。提交信息由同一原生会话生成，不另选模型。交付仓库从 `--cwd` 所属仓库起按该仓库的忽略规则确定：被忽略目录不进入，其中的 Git 仓库不绑定、不监控、不提交、不合回、不回滚；未被忽略的嵌套仓库仍交付，且不再扫描其内部。父仓库忽略的独立子仓库要另行把 `--cwd` 指到该仓库。未被忽略的 detached HEAD 返回 `delivery_target_unverified`。任务执行期间受管仓库产生的新提交（`HEAD` 推进）不阻塞主线任务上报与提交。
- `free` 把调用方提示词原样交给所选 Agent，并在末尾追加固定上报说明。做完执行 `task report TASK_ID --stage done --summary`，接受后结项；进程成功退出且尚未上报时同样结项。不要求干净工作区，不进入 commit 阶段，不创建 git commit。Agent 按提示词写出的报告文件是调用方要的产物，不是 Snow 受控提交。
- 任务提示中的上报命令按执行设备的安装形态渲染 CLI 入口：正式安装（PyPI wheel、`uv tool install`/`pipx` 等非 editable 安装）写入全局命令名 `snow-agent`（与同包提供的 `snow` 入口等价；提示词保持单一规范名），Agent 进程继承 daemon 环境解析到同一全局入口；源码 editable 安装（开发 checkout）绑定当前解释器以 `<解释器> -m snow_agent` 调用，保证上报命令与执行端 daemon 运行同一份代码，不受 PATH 上发布版本影响。
- `coding` 下各目标共用英文的预提交、实现、提交、漏报补报提示词。预提交轮次只提交启动前已存在的改动、不附带方案且不持久化为任务会话；实现、提交、补报提示词提供目标、要求和 CLI 上报入口。`free` 不使用这些阶段提示词；调用方提示词原样保留，Worker 只在末尾追加上报说明。实现前对照当前代码审视方案，保持目标与验收标准，按现状调整实施细节，自测通过，同步相关测试、文档与指令 harness，保留原方案，不自行 `git commit`。补报续接原会话并提供实现方案路径，已完成工作不重做；未完成先实现并自测。提交轮只整理实际改动的 commit message，不再改代码或原方案。
- 上报字段、约束与示例由 `task report --help` 提供，完整使用方式见 [CLI 使用指南](cli-usage.md#5-阶段上报由执行-agent-或本机-shell-调用)。`free` 用 `--stage done --summary` 结项；`coding` 的 implemented 可以用 `--summary`，也可以提交含方案审视与自测结论的证据文件。CLI 自动捕获仓库变更；提交上报提供 commit message，CLI 当场校验并完成提交，自动记录哈希。缺漏和状态冲突必须在调用当场报错并给出可操作的修复建议，通过后才返回成功。同一任务的等价上报再提交一次会被接受或明确返回已完成。

- 项目队列由执行端维护，以设备身份 + 仓库公共目录 + 提交时绑定的交付分支为键。原工作区、其子目录、以及 `--deliver-from` 指向同一分支的隔离 worktree 共用一条 FIFO；不同分支可各自排队，重叠仓库仍不并发写入。B 把核实提交合回该分支后 C 才启动；C 使用独立新会话，先读 B 合回后的真实源码。失败、污染、交付分支被外部改动或状态不明时由 B 阻塞 C。分支名、共同历史或 worktree 路径不能代替可核验的检出。
- 排队情况和阻塞原因通过 `task list/show` 展示，人工处理后用 `task resume` 恢复具体任务；不开放独立队列管理命令组。
- `targets` 列出已交付的名字及当前设备探测状态（二进制、已验证版本基线、登录态/凭据，opencode 另查无人值守安全的权限配置，zcode 另查 node 运行时、套餐缓存与一次最小 ping 探针）；缺失目标返回 `unavailable_reason` 而不要求额外诊断命令。其他 Agent 依据独立调研逐个接入，不预注册全部产品。Adapter 的启动/观察/续接/取消接口与业务完成核验分离，CLI/MCP/Snow 内置 Agent 复用同一 Core。
- **Adapter 模块契约**：每个产品一个模块（`src/snow_agent/adapters/<product>.py`），导出 `probe()`、`Adapter`（`start` 新会话 / `resume` 续接，返回的进程对象承载轮次事件与受控停止）与可选 `STOP_SEQUENCE`；只有已交付且通过接入验收的目标才登记到 `core/agent_adapters.py` 的注册表，`probe_target` / `adapter_for` / `stop_sequence` / `native_viewer` 按目标名分发，未注册名字返回 `unknown_agent`。Grok Build 的 `cursor`、`grok`、`grok-build` 都指向同一个模块，提交保留原名，`targets` 与 `doctor` 对这三个名字复用一次探测。取消默认 SIGTERM→SIGKILL 阶梯，antigravity 按产品中断路径覆写为 SIGINT→SIGTERM→SIGKILL。
- 各 Adapter 以产品自身验证过的非交互参数集启动，且统一显式全放行（与人用全权限一致）：codex 以 `codex exec --json --dangerously-bypass-approvals-and-sandbox` 执行、续接经 `codex exec resume <session-id>`（续接拒绝 `-C`/沙盒旗标并继承原会话策略）；opencode 以 `run --format json --auto`（提示词走 stdin）；claude-code 以 `-p --output-format stream-json --verbose --permission-mode bypassPermissions`（提示词走 stdin）；antigravity 以 `--dangerously-skip-permissions` 且提示词走 `-p` argv；zcode 以 `node <zcode.cjs> --cwd <项目> --mode yolo --json --prompt <提示词>` 执行（提示词走 argv，方案快照经 `--attach` 注入新会话轮，bundle 路径经候选探测或 `SNOW_ZCODE_CJS_PATH` 指定）、续接经 `--resume <session-id>`（轮次中途因凭据过期终止且未取得会话标识时经 `--continue` 续接当前目录最新会话）；Grok Build 以 `--print --output-format stream-json --force --trust --always-approve --workspace` 执行，提示词走位置参数。各目标版本基线与探测门槛见 [docs/design.md](design.md)。Daemon 保存输入、轮次、回报、验证、提交意图和会话引用；跨设备调用只经 HTTP 配对通道转发到执行端 daemon 的 `/v1/rpc`（一次一个 JSON 请求与响应），重试复用同一 request id，执行端按幂等键去重，丢失响应不会产生第二个任务。

## 12. Agent：内置 Agent Loop 与模型配置

```bash
snow-agent agent providers --filter zhipu --json
printf '%s\n' "$API_KEY" | snow-agent agent setup --provider zhipu --api-key-stdin --json
snow-agent agent models
snow-agent agent models --json
snow-agent agent models --config ./llm/models.yaml
snow-agent agent search list --json
printf '%s\n' "$TAVILY_API_KEY" | snow-agent agent search add --provider tavily --api-key-stdin
snow-agent agent search default tavily
snow-agent agent chat
snow-agent agent chat --config ./llm/models.yaml --cwd /workspace/repo
snow-agent agent run --task 'Summarize notes/ and write summary.md' --json
snow-agent agent run --config ./llm/models.yaml --model gpt-6-luna --task 'List the markdown files under notes/'
snow-agent agent run --goal '让 tests/test_new.py 通过' --check 'pytest -q tests/test_new.py' --json
snow-agent agent run --goal '从 notes/ 生成 summary.md' --check 'test -s summary.md' --no-review
```

- **模型请求恢复**：SDK 向 Core 提供限额类别与期限，轮次在完整的工具调用 / 结果边界重试。会话库以独立的待恢复记录保存限额预算和协议中立上下文，最终回答提交时在同一事务移除待恢复记录。CLI 与 TUI 共用恢复状态和期限。见 [模型限额恢复](cli-usage.md#模型限额恢复)。
- **入口与能力面**：`agent` 下设 `providers | setup | models | search | sessions | chat | run`。交互式终端（stdin 与 stdout 均为 TTY）直接运行 `snow-agent` 无参数即启动同一 TUI，工作区为当前目录；非交互终端输出根帮助。`agent providers` 从 models.dev 目录列出可用供应商（支持 `--filter` 与 `--refresh`）；`agent setup` 提供非交互供应商配置与模型清单拉取（`--provider` 按 id 精确、再大小写不敏感解析目录供应商；给了 `--base-url` 且等于某目录供应商的 API base 时沿用其模型元数据、显示名保持用户 slug；API key 经 `--api-key-stdin` 从 stdin 读取或 `--api-key-file` 指定文件，支持 `--dry-run` 仅拉取模型与原子写入 `models.yaml`）；`agent models` 只读模型配置元数据（id、provider、provider_name、protocol、上游 model、reasoning、default 标记、配置路径），不读密钥文件、不访问网络；`agent search` 管理 `WebSearch` 的搜索 provider 凭据（`list` 列出已接入的 provider 及配置状态与默认标记，`add --provider ID` 配合 `--api-key-stdin` 或 `--api-key-file` 添加或更新凭据，`default PROVIDER` 指定默认，`remove PROVIDER` 删除），全部离线、不读取密钥内容，「支持的 provider」列表由已接入的 provider 组件生成；`agent chat` 打开交互式 TUI（无可读模型配置时先走首跑引导向导）；`agent run --task TEXT` 前台执行并在交付后台结果后输出末轮答案与改动文件清单，`agent run --goal TEXT [--check CMD]... [--no-review] [--max-rounds N] [--max-stalls N] [--max-duration DUR] [--check-timeout SEC] [--reviewer-model ID]` 前台运行迭代目标闭环直到验收通过或触达护栏（`--task` 与 `--goal` 及 Goal 专属选项互斥）；两者均支持 `--continue` / `--session ID` 恢复持久化会话。TUI 与 `agent run` 消费同一 `AgentSession` 轮次事件流。`agent sessions` 管理内置 Agent 的持久化会话（`list` 键集分页与 `--cwd` 过滤、`show` 轮次概览与 `--messages` 完整消息、`delete` 独占锁下删除），与委派任务命令分属完全独立的存储域。

- **模型配置解析**：`models.yaml` 按 `--config PATH` > `$SNOW_AGENT_CONFIG_DIR/models.yaml` > `~/.snow-agent/models.yaml` 解析。两种顶层段可共存：`models` 扁平列表（每项必填 `id`/`provider`/`protocol`/`base_url`/`model`/`api_key_file`）与 `providers` 供应商段（必填 `id`（slug）/`protocol`/`base_url`/`models`，密钥为内联 `api_key` 或 `api_key_file` 恰好其一；每模型可带 `name`/`reasoning`/`reasoning_options` 元数据，选择 id 命名空间为 `<provider id>/<model id>`）；两类条目均可选配 `thinking_params`（覆盖思考参数翻译模式或字段名）与 `headers`（按端点覆盖请求头，支持 `{api_key}` 占位符）；可选顶层 `default_model` 与 `default_thinking`（`/model` 成功切换时一并改写，新建会话落到该默认模型时恢复仍有效的档位）。`protocol` 限 `openai`/`anthropic`；`base_url` 必须 HTTPS（loopback 主机允许 http，用于自建端点）。密钥按请求即时读取，不进命令行参数、环境变量、日志或 shell；`save_provider` 以原子写 + flock + 写前校验合并供应商段并保留既有内容。模型选择优先级 `--model ID` > `default_model` > 首个条目；id 区分大小写且不可重复。

- **供应商目录与模型发现**：供应商与模型元数据来自 models.dev；第一方供应商的 base URL 是唯一例外，由随包 `provider_endpoints.yaml` 兜底，目录带 `api` 时以目录为准；随包端点条目以 `wire_api`（`responses` 或默认 `chat_completions`）标注该端点服务的请求 API，`responses_base_urls()` 供适配器工厂按 base URL 路由。`core/provider_catalog.py` 运行时经 `httpx2` 拉取 models.dev 的 `api.json`（`SNOW_AGENT_CATALOG_URL` 可覆盖端点），缓存于配置目录 `provider-catalog.json`（7 天刷新，刷新失败回退旧缓存，无缓存报 `provider_catalog_unavailable`），并经 `match_endpoint` 把配置请求解析回目录供应商：id 精确 → 大小写不敏感 → base URL（忽略末尾斜杠，共用地址取码点序最小 id）。目录解析对缺字段、坏类型与未知结构具备容错降级：无法解析的供应商条目，以及没有目录 `api` 且无随包端点的条目，跳过并记录 `provider_catalog_provider_skipped`（无端点的 reason 为 `missing_endpoint`）；随包端点条目损坏或端点文件不是合法 YAML 时丢弃并记日志，对应供应商按无端点跳过，其余条目与进程不受影响。损坏的模型条目或思考元数据降级为无思考选项的可用模型并记录 `provider_catalog_model_degraded`。`core/provider_models.py` 在配置向导与 `agent setup` 里调用供应商自身清单端点拉取模型（openai 与 anthropic 协议均经官方 SDK `client.models.list()`），目录条目补齐每模型 reasoning 元数据；两个来源的清单都收敛为当前可选模型——端点公布了 `shutdown_date` 的模型（公布即弃用）、id 完整分段命中非对话产品词（audio、healthcare、tts、whisper、transcribe、embedding、realtime、moderation、image 等）的模型、目录标记 `deprecated` 与目录判定的非文本对话模型（无工具调用）被剔除；带日期的快照 id 在其无日期别名也在清单中时剔除，快照无自有目录记录时继承别名的目录记录；末段含字母的限定词变体（`-healthcare`、`-pro` 等，末尾 `@region` 标记先忽略）是同代变体，目录未收录时只继承基座（前缀 id）的弃用状态、族与发布日期，不继承名称与思考强度等能力元数据；同一目录模型族（`family`）内旧代折叠为最新在售代，限定词变体的折叠与排序取基座的发布日期（须已收录且同族）——变体排在基座之后、不会折叠基座，旧代变体随基座一代一起折叠，纯数字后缀（`-5`、`-0813`、ISO 日期）是新一代或快照、行为照旧；目录未收录的模型在自建端点上一律保留，在目录供应商下仅当目录已收录模型数不足未收录模型数的两倍时保留。结果按目录 `release_date` 新到旧排序（无日期者殿后）；端点无清单路由或不可达时回退目录列表并应用同样的收敛，鉴权/限流错误就地报出（错误 key 不得借目录静默「成功」）。清单在保存时固定，重新执行 `agent setup`（或 `/connect` 选同一 id）刷新。

- **协议适配与中立会话历史**：`AgentSession` 内部维护单一协议中立的部件化会话历史（`NeutralMessage` 承载 `TextPart`、`ThinkingPart`、`RedactedThinkingPart`、`OpaqueReasoningPart`、`ToolCallPart`、`ToolResultPart`），各协议适配器负责中立历史与协议原生消息的双向序列化，同协议与跨协议切换模型均保留对话上下文。`openai` 经官方 `openai` Python SDK（`AsyncOpenAI` 指向配置端点，`max_retries=0`）按端点分两条路由：base URL 命中随包端点表中 `wire_api: responses` 的条目（OpenAI 第一方 `https://api.openai.com/v1`，忽略末尾斜杠）时走 `core/model_openai_responses.py` 流式传输 POST `<base_url>/responses`——OpenAI 第一方模型在 Chat Completions 上拒绝「函数工具 + 推理」（HTTP 400），Responses 端点同时支持两者；请求 `store: false`，中立历史编码为输入项（用户与助手文本为 message、工具调用为 `function_call` 项、工具结果为 `function_call_output` 项，思考部件不回放），工具定义平铺，工具调用取自完成的 `function_call` 输出项，usage 取自 `response.completed` 帧；其余条目走 `core/model_openai.py` 流式传输 POST `<base_url>/chat/completions`（未选择思考强度且 `gpt-6-luna` 携带工具调用时保留 `reasoning_effort=none` 兼容行为）。两条路由的思考强度均由 `core/thinking_mappings.yaml` 内置翻译模式表与 `models.yaml` 的 `thinking_params` 覆盖数据化翻译（内置覆盖 zhipu/zai 与 deepseek 的 `thinking:{type:enabled|disabled}` + `reasoning_effort`、minimax 的 `thinking:{type:adaptive|disabled}` + `reasoning_effort`、alibaba/qwen 的 `enable_thinking` + `thinking_budget`、kimi/moonshot 的仅 `reasoning_effort` 以及 openrouter/openai 的 `passthrough`）：翻译所得 `reasoning_effort` 在 Responses 路由作为 `reasoning.effort` 发送，未选择时不带 `reasoning`、由端点取模型默认。`anthropic` 经官方 `anthropic` Python SDK（`AsyncAnthropic`，与 `openai` SDK 共用单一 `httpx2` 传输栈与 600s 停顿超时）流式传输 `<base_url>/v1/messages`，由官方 SDK 承载 SSE 解码与内容块装配（含 `thinking`/`signature` 与 `redacted_thinking` 块的多轮原样回放），并支持按条目 `headers` 覆盖鉴权头或协议版本头。各适配器均在流式阶段对思考增量额外发出纯展示的 `ThinkingDelta` 事件（Chat Completions 取 `delta.reasoning_content`，Responses 取 `response.reasoning_summary_text.delta`，Anthropic 取 `thinking_delta`），会话循环原样透传给 TUI 渲染，但绝不进入 `reply`、协议中立历史与日志。协议错误映射为结构化错误码（如 `model_auth_failed`、`model_rate_limited`、`model_request_failed`、`model_stream_interrupted`、`model_request_timeout`）。
- **模型传输诊断**。OpenAI 两条路由按 SDK 是否已返回响应流区分 `create_stream` 和 `read_stream`。远端协议错误或读连接异常在创建阶段报 `model_request_failed`，在读取阶段报 `model_stream_interrupted`。正常 EOF 缺少协议完成信号时也报 `model_stream_interrupted`。HTTP 状态、鉴权、限额、停顿超时及取消沿用各自路径。INFO 级 `agent_model_error` 记录 `wire_api`、`phase`、`category`、`code` 和实际收到的 `status_code`，排除异常原文、上游正文、请求头、URL 和用户内容。断流轮次回滚历史并重新交付已领取的后台通知，未完成的工具调用不执行。

- **工具与工作区路径语义**：文件工具为 Glob（模式匹配列文件）、Grep（默认字面量子串搜索，`regex: true` 按正则匹配，语法错误报 `invalid_regex`）、Read（按行窗口读取）、Write（新建或整体覆盖已有的普通文件，原子写入并保留权限位）、Edit（`old_text` 恰好出现一次的精确替换，0 次报 `old_text_not_found`、多次报 `old_text_not_unique`，失败时文件字节级不变；成功原子写入并保留权限位）；另有 Bash 工具以工作区根为 cwd 经 `/bin/bash -c`（无 bash 回退 sh）非交互执行 shell 命令（`command` ≤ 8192 字符、`timeout` 为前台等待秒数 1–600 默认 30，无逐条审批；前台等待内结束直接返回，超前台等待则经 `core/agent_background.py` 的 `BackgroundCommandManager` 转入后台继续运行并立即返回 `backgrounded: true`、`command_id` 与截至当时的输出；每条命令自启动起硬上限 24 小时，触达硬上限终止整个进程组并通知超时，完成后自动把包含命令与结果的自包含通知交付模型——运行中在安全步进点注入，空闲时自动开启新轮并与排队用户消息按发生先后依次交付，随失败或取消轮回滚的结果不丢失并在后续轮次重新交付；每流缓冲 256 KiB、信封序列化预算 60 KiB；后台命令不跨进程存活，恢复会话自动检测并告知模型此前未完成的后台命令已不存在；独立 `BashTool(root)` 无后台管理器时保留严格超时终止语义供 Goal 验收命令使用）。文件工具按常规文件系统语义访问路径：相对路径以工作区为基准，绝对路径与 `..` 按原样生效，symlink 在直接访问与遍历中都跟随（遍历与 skill 配套文件列举对目录做 `(st_dev, st_ino)` 环路防护），不拦截任何路径——`.git/`、`.env` 类条目与配置引用的密钥文件就是普通文件；仅含 `\x00` 的路径与模式报 `invalid_params`，其余保留 `not_found` / `not_a_directory` / `not_regular_file` / `not_utf8` 等资源与健壮性检查。路径位于工作区内时结果与改动台账以工作区相对 POSIX 路径表示，位于工作区外时以规范化绝对 POSIX 路径表示。结果上限带截断标记：Glob/Grep 各 200 条，Read 2000 行 / 256 KiB（单次调用读取 8 MiB），Write 内容 256 KiB，Edit `old_text`/`new_text` 各 256 KiB、可编辑文件 8 MiB，Grep 单文件扫描 512 KiB（单次调用 8 MiB），单行缓冲 1 MiB（超长行按标记截断、余量跳过），单匹配行保留 500 字符。

- **Web 工具与搜索 provider**：`WebFetch`（`core/web_fetch.py`）读取一个 http(s) URL——逐跳跟随重定向（上限 5 次），HTML 经标准库 `html.parser` 转为带标题的可读文本（丢弃脚本、样式与按标签或 ARIA role 识别的页面框架，优先 `main`/`article`/`role="main"` 正文区域，正文区域几乎读不到内容时回退整页），其余文本类型原样返回，未标明类型的正文按内容嗅探，二进制内容报 `binary_content`；读取 2 MiB、返回文本 48 KiB，超限截断并标注。`WebSearch`（`core/agent_web_tools.py` + `core/web_search.py`）始终提供给模型：参数与结果形态与 provider 无关，未配置 provider 时返回 `web_search_unconfigured` 与配置指引。provider 是无状态组件（`core/search_providers.py`：端点、请求构造、响应归一化），在注册表中登记即接入，传输、状态码分类、默认优先与故障切换由 `web_search` 统一承担；凭据保存在配置目录的 `search.yaml`（`core/search_config.py`，内联 `api_key` 或 `api_key_file` 引用恰好其一，规则与 models.yaml 相同，写前校验、flock、原子写、0600）。同一次调用在默认 provider 因服务故障失败时依次改用其余已配置 provider，空结果与关键词被拒不切换；成功结果带 `fell_back` 与 `failed`（provider、类别、状态码），全部失败时 `error.failures` 逐项给出恢复建议。两次调用之间重新读取配置，会话内新增的 provider 立即可用。

- **Skills 能力体系**（`core/agent_skills.py` 发现与解析，`agent chat` 与 `agent run` 共用）：统一发现三层来源的 skill——项目级 `<workspace>/.agents/skills/`、全局 `<配置目录>/skills/`（遵循 `SNOW_AGENT_CONFIG_DIR`）、包内置 `snow_agent/skills/builtin/`；同名覆盖优先级项目级 > 全局 > 内置，只保留生效条目及其来源。每个 skill 为独立目录 + `SKILL.md`（YAML frontmatter `name`/`description` + Markdown 正文）+ 可选配套文件；`SKILL.md` 可为指向可读普通文件的符号链接，发现读取链接目标、调用加载同一目标的正文。frontmatter 缺失、YAML 损坏、文件不可读或断链/循环链接的目录单独跳过并记录 `agent_skill_scan` 诊断，不影响其他 skill 与会话。渐进式披露：会话建立时经 `AgentSession` 的 `primer` 参数把摘要清单（名称/来源/`SKILL.md` 路径/描述）作为首条历史消息注入每轮请求（`/clear` 重建、失败轮恢复后均保留），模型按描述匹配或用户点名后用 `Read` 读取正文与配套文件，没有 skill 专用工具；Snow 委派与任务管理经内置 `snow` skill 指导由 CLI 完成。直接调用：`/{skill-name} [参数]` 由 Snow 解析并把 skill 正文、`SKILL.md` 所在目录与命令后的文本作为当次任务交给模型；`agent chat` 的 `/` 候选在系统命令之后列出各生效 skill 及来源（每次打开重新发现），运行中提交的调用走 Queue 通道；`agent run --task` 以已发现的 `/<skill-name>` 开头时同样直接加载。内置 skill：`snow` 的单一事实源是安装模板 `skills/snow/SKILL.md`（发现与读取时动态渲染委派目标，与外部 `snow-agent skill` 安装不漂移）、`skill-creator`（指导用文件工具创建或更新 skill）与 `plan-drafting`。会话层支持可复用的 `SkillExclusion` 条目排除规则（同时约束发现、名称查找、`/{skill-name}` 解析与 `Read` 及其符号链接目标）：子会话从主会话有效范围继承排除规则并屏蔽内置来源的 `snow`，同时保留三层发现与同名覆盖顺序及独立的项目级/全局 `snow`。子 Agent 角色文件的 `tools` 列出 `Subagent`、`Skill`、`SkillCreate`、`Snow` 时角色照常加载，这四个名字不授予工具；`explore` 额外限定为 `Glob`/`Grep`/`Read`/`WebFetch`/`WebSearch`/`Bash`（旧配置超范围项按有效子集过滤，未知工具名仍报错）。

- **会话内子 Agent**由根会话的 `AgentSession` 调用异步 `Subagent` 工具（子会话不注册也不执行 `Subagent`，`MAX_SUBAGENT_DEPTH = 1`）。角色库在父会话创建或恢复时从配置目录加载，启动子任务时解析模型、凭据、思考档位和按角色展开的默认/显式工具清单。子会话使用独立的中立历史，角色系统指令与过滤后的 skill primer 由各模型适配器编码，任务作为用户消息。并发名额（4）由同一会话树管理，停止时收敛子会话的模型流和工具。
- **后台结果交付**共用一份通知队列及 SessionInbox 的序号。后台 Bash 和子 Agent 完成时原子入队，运行中在工具批配对后或无工具响应结束时注入，空闲时与 Queue 按序号开新轮并保留 Steer 优先级。父轮成功时确认交付，回滚时把已取走的通知归还。CLI 和 Goal Worker 等待所有后台结果交付，Goal Reviewer 使用独立的只读工具集。角色配置与调用方式见 [CLI 使用指南](cli-usage.md#会话内子-agentsubagent)。

- **会话模式与 Plan 专属工具**（`core/agent_plan.py`）：`AgentTools` 携带会话模式（`auto` 默认 / `plan`），工具暴露与实际执行两层同时受限——Plan 保留 `Glob`/`Grep`/`Read`/`WebFetch`/`WebSearch` 与 `Subagent`，其余工具不出现在 schema 中、被调用时返回 `tool_not_allowed`；Plan 下 `for_subagent` 把角色工具与只读清单取交集且不创建交互通道，`plan_roles` 只保留 `explore` 与工具全部只读的自定义角色，其余（含 `general`）以 `subagent_role_not_allowed` 登记。`AgentSession.set_mode` 是切换入口：空闲边界调用，运行中（`turn_in_progress`）拒绝，仅 `SubmitPlan` 获批的交接可带 `during_turn` 在回合内切到 Auto；primer 头部随当前模式重写并声明 Plan 指令（动态 primer 不入库），失败或取消回滚历史后头部仍按当前工具集模式重建。Plan 下另开放 `AskUserQuestion`（1–4 个问题，每问 2–4 个带说明的选项与可选 `multiSelect`）和 `SubmitPlan`（`plan`、`suggested_path`），参数经 `parse_questions` / `parse_plan` 校验，不合法返回 `invalid_params`。两者经 `InteractionChannel` 执行：工具线程登记请求、通知已绑定的宿主并阻塞到 `respond` 交付答案，`interrupt` 取消时立即返回；没有已绑定宿主的工具集（子 Agent、`agent run`、Goal Reviewer）不提供这两个工具。结果信封：提问为 `{answers:[{header, question, answer:[…]}], cancelled}`，方案为 `{decision: execute|save|revise, note, path?, feedback?}`。会话模式只存在于内存，`/new`、`/clear`、`/resume` 与恢复的会话一律从 Auto 开始。

- **轮次与限额**：轮次没有模型请求次数与时长上限，一轮持续到模型给出最终回复、用户取消或发生错误；单次响应没有总时长上限，SDK 传输层只在供应商连续 600s 没有发来任何数据时以 `model_request_timeout` 失败（连接 30s 未建立同样报该码），单条工具结果信封 64 KiB（超限截断并带 `truncated` 标记）。失败或取消的轮次把会话历史恢复到轮前快照：下一轮从干净状态开始，已执行的 Write 永不回放；改动文件清单（`FileChange(path, change)`，`change` 为 `created`/`modified`，按首次改动顺序、不重复，先新建后修改保持 `created`；覆盖 Write / Edit，经 Bash 命令间接改动的文件不进清单）随终态事件上报。取消在流块间、工具执行前与批间生效，工具执行期间被取消会打断正在运行的命令并切断进行中的抓取或搜索（不发该调用的 `ToolCallFinished`），所有退出路径都会打断，先撤销挂起的流读取任务再关闭流；一轮运行中再次提交返回 `turn_in_progress`；工具调用抛出意外异常时以 `tool_execution_failed` 终止本轮并恢复历史。

- **Token 用量与上下文窗口可观测性**（`core/agent_usage.py`）：OpenAI Chat Completions 流式请求默认携带 `stream_options={"include_usage": True}`（末尾空 `choices` 帧先提取 usage 再丢弃；网关以 400/422 拒收该参数时单次自动降级重试），Responses 流取 `response.completed` 帧的 `input_tokens` / `output_tokens`（cached 与 reasoning 取各自 details），Anthropic 流合并 `message_start` + `message_delta` 用量并把输入归一化为 `input_tokens + cache_read_input_tokens + cache_creation_input_tokens`；两条协议统一产出 `StreamDone(usage=TokenUsage)`，供应商未上报时按混合 ASCII/CJK 比例对历史保守估算。`AgentSession` 内置 `SessionUsageTracker`：每个子请求发出 `UsageUpdated(snapshot)` 显示事件（transcript 层显式静默，绝不进滚动缓冲），终态事件携带 `usage` 快照；失败/取消回滚历史时 `context_tokens` 同步回退到轮前值而会话累计消耗保留（真实计费已发生）；`switch_model` 重解析新模型窗口并重算占比。上下文窗口来源优先级：models.yaml 可选 `context_window` 字段（正整数校验；`agent setup` 写入目录已知值）> 本地 `provider-catalog.json` 缓存离线兜底 > 未知。`AgentSession.usage_snapshot` 与 `needs_compaction(threshold=0.8)` 是后续自动上下文压缩的唯一判定底座。TUI 呈现：工作区信息行显示上下文占用条与百分比（估算占比加 `~`），列宽允许时显示累计 token，占用区域在 ≥80% 和 ≥95% 时分别使用警告和危急色；`/usage` 斜杠命令随时输出模型/窗口来源、当前占用、最近一次请求与会话累计明细（运行中亦可查看，只读不阻断）。

- **TUI 模块边界**由 `entrypoints/tui.py` 进入。入口负责 TTY 判定、首跑或聊天装配、`launch()` 与错误退出，Textual 组件延迟装配于 `entrypoints/agent_tui/`。`terminal.py` 承载 XTerm/Kitty 输入解析（IME 关联文本与同批突发）、共享的 EOF 退出输入循环和两个驱动：`EofAwareLinuxDriver` 服务全屏首跑向导，`EofAwareLinuxInlineDriver` 服务聊天（输出写 stdout，Kitty flag 1、bracketed paste 与焦点事件，不进备用屏、不开鼠标；覆写 `start_application_mode` 将上游直接发 `\x1b[2J` 的 `SIGWINCH` 处理替换为 30ms 去抖 `_on_sigwinch` 与第 2 列 `query_cursor_row`）。`inline_resize.py` 承载 `InlineResizeCoordinator` 与无 `\x1b[2J` / `\x1b[H` 的行内重绘/擦除/游标同步逻辑：在 resize 去抖期间抑制未对齐重绘并缓存 `write_transcript` 块、查询重折行后游标行并按宽度重算 `TurnTail` / 旧帧占用行数用逐行 `CSI 2K` 清除旧常驻区、裁剪 `InlineUpdate` 行尾补齐空格（含非默认背景，反色/下划线/删除线空格保留），写满列宽的行先裁到宽度减一，再追加 `\x1b[K`。变窄时擦除在重折行后的常驻区之外至多再向上两行；终端已经卷出视口的页面整块不打印，仍留在屏幕上的块只去掉卷走的前缀（清除范围不是整个视口），并在每次布局及 `InlineUpdate` 前同步 `App.cursor_position`（含内联弹窗）。离开页面的转录块由同一协调器与紧随其后的重绘合并为一次写出（起止都在光标停放位）；终端应答支持同步输出（DEC mode 2026）时，每次重绘在同一次写出内包在一对同步输出序列之间，`chat_app.py` 为内联驱动接受该能力报告（Textual 默认只对非内联驱动启用），不应答时不发出。`chat_app.py` 是内联 App：常驻区布局（含 `Screen` 禁用滚动条 `scrollbar-size: 0 0` 防止窄屏重排闪出滚动条）、通过 `InlineResizeCoordinator` 挂载对话打印通道与模态路由与退出手势，只做装配与命令路由。`transcript.py`（`TranscriptWriter`，只做轮次编排：按序分发事件、在工具行之前收尾叙述、结束时冲洗）与其块家族模块是无 Textual 依赖的追加式呈现层，把轮次事件转成换行结尾的文本块（final-only / tool-detail 只作用于之后的输出）：`transcript_blocks.py` 是输出内核（块的合成与分隔空行、调色板、换行），并承载横幅、分隔线、命令结果与会话回放这些会话级块；`transcript_narration.py` 承载思考段与 Markdown 答案的流式输出（长段落、围栏代码块、表格）；`transcript_tools.py` 承载工具行、Steer 块、错误与文件清单；`transcript_goal.py` 承载 Goal 的分隔线与检查 / 评审行。三个块家族只依赖输出内核、互不依赖（配合纯 Rich 的 `brand.py`、`palette.py` 与 `markdown_render.py`），提供半像素块雪花品牌横幅、无底色语义配色、轻量 Markdown 渲染、长段落/围栏代码块平滑流式输出与工具详情的裁剪渲染；`input.py` 持有草稿、按键路由、斜杠菜单与输入历史，`commands.py` 同时提供命令声明、帮助与分发表。`session.py`（ChatSession）通过 Textual Worker 驱动轮次，管理 FIFO、暂停、取消与选模，经 `TurnPresentation`（即 `TranscriptWriter`）呈现事件；`inline_card.py` 提供内联卡片布局与带选中位置的列表，供模型、思考强度、历史搜索、帮助和配置弹窗复用。`plan_mode.py` 把聊天绑定为 `AskUserQuestion` / `SubmitPlan` 的宿主（`PlanModeHost`：交互通道的绑定、shift+tab 模式切换、卡片开合与问答及决定摘要）并提供这两张卡片：卡片覆盖实时区，所以工具开始时先把页面写进滚动缓冲并打印方案正文，卡片的结果经交互通道回到停驻的工具线程。只读指令的 Rich 结果由转录层追加写入；`setup_app.py`（首跑 App）与 `setup_screen.py`（聊天内模态 Screen）把同一个 `provider_setup.py` 组件挂到各自宿主，模态 Screen 不与声明 App 的模块同住，命令流程因此可以直接推入它；`search_setup.py` 提供 `/search` 的供应商选择器与遮罩密钥输入卡片、可注入的配置协作者与命令流程（`SearchCommands`）。带流程的斜杠命令各自成模块，聊天 App 只保留一行路由：`model_flow.py`（`/model`）、`connect_flow.py`（`/connect`）、`session_commands.py`（`/sessions`、`/resume`、`/new`、`/clear`）。组件持有表单与请求代次，返回结果前清理凭据草稿；确认保存后等待写入结束，失败可重试。`goal_commands.py` 提供 `/goal` 的选项解析、状态文本格式化与命令分发（纯函数、无 Textual 依赖），聊天 App 只做路由；`background_ui.py` 提供运行中后台命令条（`#bg-view`）、`/bg` 内联管理卡片（`BackgroundProcessScreen`，含实时输出预览与原地停止及 `on_resize` 预览自适应）及 `/bg list|show|stop` 分发；`session.py` 同时持有内存中的 Goal 状态机并驱动 Core 的 `GoalRunner`，订阅 `BackgroundCommandManager` 负责后台完成通知的空闲调度与会话切换/退出清理。

- **Goal 闭环**（`core/agent_goal.py` 领域层：冻结快照与事件、判据 / 预算校验、停滞指纹、Reviewer 裁决的 Fail-Closed 解析、续接与评审提示、`GoalStateMachine` 状态机与累计活跃计时；`core/agent_goal_verify.py` 编排：`ReadOnlyAgentTools`（仅 Glob / Grep / Read，其余工具返回 `tool_not_allowed`）、在独立 `BashTool` 进程组上运行的确定性检查（按剩余时长收紧单条超时，中断或取消都会回收进程组）、隔离 Reviewer 轮次（临时 `AgentSession`，不进主会话历史与会话库，格式错误至多修正重试一次）与产出 `GoalEvent` 流的 `GoalRunner`；`core/agent_goal_service.py` 的非交互 `agent_run_goal` 经 `services.agent_run_goal` 薄转发取得注入的 Snow 能力后端与会话构造缝隙（子模块不反向依赖 `services`，能力图保持无环），SIGINT 在事件循环内转为暂停请求——先终止在途模型请求、检查进程组或评审，再收敛为 `goal_cancelled`——护栏停止统一为 `goal_*` 错误码且 `details.goal` 的 `status` 为 `failed`；`cli/agent_goal.py` 负责 `--task` / `--goal` 模式拆分、选项校验与文本 / JSON 渲染）：每轮一个 Worker 轮次（照常逐轮持久化）→ `--check` 按声明顺序全量执行 → 全部通过后运行 Reviewer；检查失败短路跳过评审；失败诊断与评审缺口构成下一轮的续接提示。硬护栏 `max_rounds` / `max_stalls`（本轮无文件与检查进展且 Git 工作区无变化，或失败指纹与上一轮相同）/ `max_duration`（单调时钟累计 `working` 与 `verifying` 阶段的活跃时长，扣除模型恢复等待）触达即停。交互模式下运行中的普通文本进入 `pending_steering`（下一轮置顶吸收；验证通过但仍有未吸收纠偏不结项，预算耗尽以 `steering_pending_at_budget` 暂停且恢复须显式增配），ctrl+c / `/goal pause` 中断在途步骤后转入 `paused` 并保留进度，`/goal resume` 可增配预算（`max_rounds_reached` / `max_duration_reached` 未增配则拒绝），验证阶段暂停且期间无人工介入时恢复只重跑验证。Goal 编排状态只存在于会话内存（不落盘、不写 `tasks.sqlite3`、不创建 git commit）；日志只记录 goal id、轮次与计数等元数据，不含目标、纠偏、检查命令、输出与回复正文。
- **全局交互规则（`ctrl+c`）**。当前交互层优先处理返回、取消、停止或退出。聊天弹框中，`ctrl+c` 走当前层已有的 `esc` 路径，每次按键只返回一层或取消当前交互。被弹框消费的按键不计入主界面退出确认。聊天主界面运行中首次按键停止本轮或暂停 Goal，并提示再次按键退出。空闲时首次按键开启退出确认，若有草稿则清空并保留历史召回。首跑向导和聊天主界面在 2 秒内连续按两次 `ctrl+c` 退出。新增弹框复用宿主的按键路由，并在自身的返回或取消动作中处理相应结果。
- **TUI 行为**：`agent chat` 以内联模式运行（`app.run(inline=True, mouse=False)`，内联驱动无视调用方的 mouse 参数）：从不进入备用屏、不开启任何鼠标上报——鼠标上报一开，终端就把拖选与滚轮交给应用，选择、复制与滚动随之失效；应用自身没有滚动条，对话逐行打印进终端常规缓冲区，滚动回看、拖选与复制交给终端原生 scrollback；已打印的行是最终文本，不可再修改、删除或隐藏，应用也永不清除终端滚动缓冲。转录块只在常驻区上方逐行写入并逐行清除行尾，不做整屏擦除：页面占满终端时常驻区顶行就是屏幕首行，整屏擦除会被 tmux 连同常驻区一起存进滚动缓冲。思考按事件顺序留在页面上，不挂在底部常驻区：输出过程中只占一行，跟随最后一个非空逻辑行（按行身份识别换行，内容相同的相邻两行也是换行；末尾空行与纯空白行不切换预览）——放得下时从左到右打出，超过行宽时文字窗口始终对齐该行尾部：每次文本更新立即显示放得下的最右侧字符，按显示列宽裁剪且不切半宽字符，没有新文本时不位移，终端改宽后按可用列数重新对齐；仅当该行超过可用宽度时窗口左右两缘向背景色渐隐（行没有自己的底色、终端默认背景未知，用 `dim` 由终端向自身背景减淡），宽度刚好或有余量时不渐隐。文本换到另一个非空逻辑行时在该行内做 300ms 替换，缓动 cubic-bezier(.4, 0, .2, 1)：旧行先淡出、新行随后淡入，全程保持一行布局，不推挤输入区、不向滚动缓冲写入；替换结束后至少停留 800ms，动画与停留期间到达的新行只保留最新一行，停留结束后一次替换直接落到当时最新的一行，不逐个播放；同一行续写只跟随尾部、不开始或重启替换，第一条非空行直接显示。行静止时页面不持有定时器，回合结束、取消、ctrl+o 切换与页面重置都会结束在途替换，段结束后那一行留在该位置。页面是尚未写入滚动缓冲的最近内容滚动窗口：思考行、工具行与其间的回答按事件顺序留在页面上，早先的轮次放得下就留在页面上；块按其写入滚动缓冲时的行数占位（含块间分隔空行，展开的思考行与工具行按展开后的行数计），页面预算为终端高度减去待发预览、菜单、输入框与状态行等常驻行（它们增高时页面随之让位），放不下时最旧的块先行写入（单个块高过页面时整块写入），退出时页面剩余部分写入滚动缓冲。ctrl+o 是页面与其后输出的同一开关：同时展开或收起页面上全部思考行与工具行，并对之后的输出生效（思考行使用柔和弱化色与斜体，展开为标题加带左侧细引导线缩进 `  │ ` 的逐行正文，折行超过 80 行时只显示最近 80 行并标注更早行数）。页面完整保留与滚动缓冲一致的 SGR 色彩、强调样式、代码高亮与块间空行，滚入滚动缓冲前后样式一致；整体界面使用终端原生背景（`ansi_default` / `transparent`），不铺设深底色块，语义色区分用户消息、助手正文、思考、工具、普通系统提示、成功反馈（文件变更/目标达成）、警告与错误。启动横幅以 6×13 半像素块「冰川雪晶」雪花 Logo（窄屏 `<44` 列自动退化为紧凑 `❄` 标题行）展示产品版本、`模型 · 思考档位`（模型名不带供应商）与缩写工作区/分支，工作区信息行使用同一模型标签并区分路径、分支、模型与思考强度色彩层级。最新输出后依次排列待发预览、斜杠候选、输入区、活动行和工作区信息行。输入区随草稿换行增长并带提示符，候选列表超出可见范围时标出当前位置。活动行复用轮次与 Goal 阶段事件，活跃时用单调时钟驱动旋转指示与耗时，阶段切换不重置计时，空闲或暂停后停止动画；空闲且没有后台命令、待发项与停止结果时不占行。工作区信息行用 `~` 缩写家目录，异步读取 Git 命名分支并在路径过长时保留末尾目录，按终端列宽缩减次要徽标。无参数运行与 `agent chat` 默认使用启动时的当前目录（即使在 Git 子目录中），显式 `--cwd` 覆盖。enter 发送草稿：运行中或模型请求因限额暂停时先排队并显示 `queued`，空草稿再次 enter 将最新待发消息提升为 Steer 并显示 `steering...：原文`，替换未完成的模型响应或在工具批配对后注入；新回复正文开始显示后切回普通用户消息。有待发消息时活动行可提示 `enter steer`。等待模型限额重试时 Steer 立即结束等待并重试，模型请求暂停时以 Steer 续接；空闲时启动下一轮（全空白草稿继续被暂停的待发项）；ctrl+n（备选别名 ctrl+enter）把草稿加入 Queue 通道，ctrl+p 把最早一条 queue 提升为 steer；shift+enter（含 Kitty `CSI 13;2u` 与 XTerm `modifyOtherKeys` `CSI 27;2;13~`，以及终端可上报的 alt+enter、行尾 `\` + enter）插入换行；`ctrl+j` 为无操作（原始 LF 不被当作发送也不换行）；pageup/pagedown/ctrl+end 只移动草稿光标；终端输入驱动以 Kitty flag 1（`CSI >1u`）替代 `REPORT_ALL_KEYS`，并处理 Kitty 关联文本（`CSI 13;...;<cp>u`）与同次读取突发，防止中文输入法选词按 Enter 误发消息（若终端在独立写入中发出无法与普通 Enter 区分的裸 `\r`，不以字符范围或任意延时吞掉正常发送）；bracketed paste 按纯文本整体插入，不因内容含 `/` 或换行被执行或拆分。`esc` 关闭斜杠菜单。`ctrl+d` 在空草稿且空闲时退出，`/exit` 与 `/quit` 显式退出。运行中的输入控制分 Steer 与 Queue 两条通道：Steer 只在安全步进点（工具批全部配对完成后、无工具响应刚完成时或恢复等待结束时）注入当前轮，Queue 在轮次期间保持 pending、仅空闲边界且无未消费 Steer 时按 FIFO 开新轮（Steer 始终优先于 Queue）；已注入的 Steer 随失败/取消轮回滚并在终态事件与转录提示中以 `rolled_back_steers` 告知，未消费项原样保留。取消或失败切入暂停态后，`↑` 召回最近待发项、ctrl+n 继续暂存（维持暂停）、空草稿或带草稿 enter 显式恢复（Steer 优先弹出）。`↑/↓` 在多行输入内先移动光标、到边界召回会话输入历史（待发项优先于草稿历史），ctrl+r 搜索历史。对话按真实事件时序逐行打印并以空行分隔块：用户消息 `❯ …`（粗体强调锚点与正文，续行缩进）、思考增量为柔和弱化斜体行（无思考则不打印）、工具行在调用结束时打印（`→ Name ok` / `→ Name failed (code)` / 未完成 `→ Name cancelled`）、安全步进点注入的输入按用户消息布局进入对话（final-only 模式照常），进入滚动缓冲时使用普通用户消息样式、正文按轻量 Markdown 流式渲染（各级标题左对齐无全宽方框，代码块无深底色并带 `╭─ <lang>` / `│ ` / `╰─` 轻量边框与语法高亮，长段落含无空格中文与围栏代码块均持续按行平滑流式输出，表格在该块完整后一次性排版）、最终答复位于本轮工具调用之后；有改动文件时以克制绿色打印 `files: <path> (<change>), …`（成功、失败与取消都打印，final-only 模式照常；`agent run` 文本输出契约不变）；普通系统提示使用中性弱化色与成功态分离；错误块 `error[code]: …` 与 `  next: …` 任何模式下必打印。ctrl+o 切换工具详情，是页面与其后输出的同一开关：页面上尚未写入滚动缓冲的思考行与工具行同时展开（思考行为标题加带左侧细引导线缩进 `  │ ` 的逐行正文，工具行追加输入参数 JSON（非法参数显示原始片段）与结果摘要（摘要键 `path`、`change`、`exit_code`、`bytes`、`start_line`，外加 `timed_out` / `truncated` 状态与 `note`，失败可见错误码与错误消息）），再按则同时收起，之后的输出跟随当前状态；参数与结果摘要各按 4096 UTF-8 字节裁剪并标注 `…[truncated]`，数据全部取自工具结果信封而不回读工作区；ctrl+t 或 `/view` 切换 final-only 输出（开启后不再打印思考行、工具行与工具前过渡文本，仅保留用户消息、最终答复、错误块与改动文件清单）。已写入滚动缓冲的行不可变更，ctrl+t 只作用于开启之后的输出；工作区信息行显示 `final-only` / `tool-detail` 徽标，切换本身不向对话打印任何内容，开关不改变会话历史。shift+tab 在空闲边界切换 Auto 与 Plan 会话模式：Plan 只读，只保留探索工具、联网工具、只读子 Agent 与两个 Plan 专属工具（`AskUserQuestion`、`SubmitPlan`），工作区信息行以 `plan` / `auto` 徽标显示当前模式，交互契约见 [CLI 使用指南](cli-usage.md)。页面是尚未写入滚动缓冲的最近内容滚动窗口：块按其写入滚动缓冲时的行数占位（含块间分隔空行），预算为终端高度减去输入框、状态行等常驻行，页面满后最旧的块按顺序写入滚动缓冲，退出时页面剩余部分写入滚动缓冲。斜杠命令：草稿行首 `/` 打开候选菜单（最多 5 行，输入过滤、tab 补全、esc 保留正文关闭）；`/model [ID]` 打开按供应商分组的可搜索模型选择器，列表项只显示不带供应商命名空间的模型名（`entry.model` 与 id 及 id 末段都不同时追加 ` · <model>`，仍支持按供应商、名称与 id 过滤），焦点留在查询框即可用 `↑`/`↓` 移动高亮并用 `enter` 确认；所选模型带 `reasoning_options` 时继续弹出思考强度选择弹窗（列表适应终端高度，只列真实档位并停在当前档位或该模型的起始档位；带思考选项的模型始终使用具体档位，`medium` 优先，否则取第一个档位）；`/connect` 空闲时以内联卡片复用首跑供应商配置流程（保存合并进本会话加载的 models.yaml 并即时刷新 `/model` 列表，取消或失败回到聊天且会话与配置不变，详见 [CLI 使用指南](cli-usage.md)）；`/clear` 与 `/new` 空闲时重置模型上下文与输入召回，并把屏幕重置为首个画面：页面内容写入滚动缓冲、常驻区上方各行滚入 scrollback，不擦除已打印的对话行；`/steer [TEXT]`（带文本提交 Steer，无参数提升最早一条 queue 为 steer）与 `/queue [TEXT]`（带文本提交 Queue，无参数打印待发摘要或 `inbox is empty.`）；`/skills` 列出生效 skill（名称、来源、简介与 skipped 诊断）或带名显式触发（始终以 Queue 通道提交）；`/goal` 在会话内启动与管理迭代目标闭环（`/goal [选项] OBJECTIVE` 启动、运行中文本进入下一轮纠偏、ctrl+c 暂停、`/goal status | pause | resume | clear`，与 `agent run --goal` 共用同一 Core 编排，交互契约详见 [CLI 使用指南](cli-usage.md)）；`/help` 与空草稿 `?` 打开同一帮助卡片列出当前会话信息、命令与快捷键。内联卡片适应终端尺寸并在 `on_resize` 时同步重算宽度与预览，选项列表显示高亮位置和总数。已知终端行为：常驻区在屏幕底部收缩时残留空白行直到后续输出或增长顶掉，滚动缓冲不受影响；终端 resize（`SIGWINCH`）时由 `EofAwareLinuxInlineDriver` 与 `InlineResizeCoordinator` 做 30ms 去抖与待输出转录缓存，并以第 2 列 DSR 查询重折行后的游标行、用逐行 `CSI 2K` 清除重折行后的旧常驻区残余行（替代上游会导致 tmux 整屏推入滚动缓冲和 xterm.js 视口留白的 `\x1b[2J`；变窄时至多再擦两行游标误差，不把整个视口从第 0 行擦掉），再按新高度裁剪 `TurnTail`（已卷出视口的整块不打印，部分仍在屏幕上的块保留）、刷新活动组件/弹窗并去掉 `InlineUpdate` 行尾补齐空格（含非默认背景，附 `\x1b[K`）后重绘常驻区，已打印的对话行留在滚动缓冲中。页面形状每次变化后（块写入、`ctrl+o`、终端变窄或变矮、让位、模态弹窗）以及每次 `InlineUpdate` 前，宿主同步把 `App.cursor_position` 重新定位到输入行或焦点弹窗控件的屏幕偏移——Textual 只在输入控件自身的按键事件里更新它且原本延迟到下一帧，而帧尾光标定位依赖该值；中文输入法的候选窗跟随它，保证候选窗不落在页面中间。草稿编辑器关闭 `TextArea` 默认的光标闪烁，空闲且没有弹窗的会话不向终端写出字节：闪烁每 0.5 秒重绘整个常驻区，而 inline 帧先回到常驻区左上角、帧内终端光标两次落在常驻区首行行首，输入法组词文本随之在常驻区左上角闪现。轮次进行中，离开页面的对话行与紧随其后的常驻区重绘合并为一次写出，写出前后终端光标都停在输入行或焦点弹窗控件的光标位置，不存在把光标留在常驻区左上角的独立写出；终端应答支持同步输出（DEC mode 2026）时，每次重绘的全部字节在同一次写出内包在同步输出的开始与结束序列之间，终端只呈现完整的帧，不应答时不发出同步输出序列、帧内光标路径不变。空闲时经 `/model` 切换模型（同协议或跨协议）或调整思考强度均在原会话上切换适配器并保留当前对话，不开启新会话；切换成功后复用 `ScreenReset` 将当前页面滚入 scrollback 并以新的 `模型 · 思考档位` 标签重打横幅（提示打印在横幅下方），与工作区信息行保持一致；无变更或失败时保留原横幅与原模型。需要交互终端：`--json`/`--no-input` 或非 TTY 调用 `agent chat` 返回结构化 `agent_chat_not_interactive` 并指向 `agent run`。models.yaml 缺失或为空时进入首跑引导向导（仍为全屏 App，流程不变：加载目录 → 供应商页焦点留在搜索框直接 `↑`/`↓` 高亮与 Enter 确认、空结果不误选、首屏无 `esc back` 提示 → Base URL 单输入步 → 遮罩 API key 单输入步回车即拉取模型 → 模型列表 Enter 或点击直接原子保存并进入会话），未保存退出以退出码 0 结束。

- **持久化会话存储**（`core/agent_session_codec.py` 无损编解码、`core/agent_session_schema.py` Schema v2、`core/agent_session_store.py` 存储与锁、`core/agent_sessions.py` 领域服务；`agent chat` 与 `agent run` 共用）：会话独立存放于配置目录 `agent_sessions.sqlite3`（0600，WAL）与 `session_locks/`（0700/0600 flock 锁），与委派任务库 `tasks.sqlite3` / `locks/` 在文件、表、ID（`s-<16 hex>` vs `t-<16 hex>`）、错误码（`session_*` vs `task_*`）五个层面完全隔离。全部 6 种协议中立部件与思考强度选择无损往返（高 schema/payload 版本拒绝读写并报 `session_store_version_too_new`，损坏报 `session_corrupt`）；动态 primer 不落盘、启动或恢复时实时重建。仅完整结束的轮次在单 `BEGIN IMMEDIATE` 事务内原子提交（失败/取消轮次与空会话零污染；崩溃恢复到最近完整轮次边界，工具调用与结果必然成对）；跨进程独占锁拒绝并发写同一会话（`session_in_use` 带占用方 pid/mode），持锁进程崩溃由内核释放，删除会话持锁 unlink 锁文件并以 inode 复核消除竞态；恢复时 `--session` 校验工作区绑定（不一致报 `session_cwd_mismatch`），普通会话在原模型被移除时回退默认模型并提示 `model_fallback_from`，待恢复请求使用原模型。TUI 侧 `/sessions`、`/resume [ID]`、`/new`、`/clear` 均保留磁盘历史。无参 `/resume` 按解析后的工作区绝对路径读取全部会话元数据，并在终端常规缓冲区的全视口历史页中筛选和分页，完成的聊天轮次将终端转录与协议中立消息在同一事务中保存。恢复时按原顺序回放全部已保存的转录，缺少转录的轮次使用完整协议中立消息渲染。聊天内两个 `/resume` 入口在加载成功并收尾旧会话后台资源后共用 `ScreenReset`。历史列表收起、终端布局稳定后，先提交旧页面的对话块，再将旧对话滚入原生滚动缓冲，从 `resumed …` 分隔线开始回放并续接待恢复请求。长历史的较早轮次进入滚动缓冲，最新轮次和输入区留在可见区。启动时恢复沿用横幅后的回放，切换失败时当前会话与锁仍可用。
- **结果与依赖**：`agent run --json` 成功输出 `{schema_version, ok, session_id, model:{id, provider, model}, reply, files, usage}`（`files` 为 `[{path, change}]`；发生模型回退时附加 `model_fallback_from`；Goal 运行另带 `goal:{goal_id, status, stop_reason, current_round, rounds_completed, max_rounds, stalls, max_stalls, elapsed_seconds, max_duration_seconds, checks, review, rounds, pending_steering}`），文本模式在 files 之后、`session: <id>` 之前输出一行紧凑 `usage: in … · out … · total … [· cached … · reasoning … · ctx <p>% (x/y)]`（供应商未上报用量时省略该行），末行输出 `session: <id>`；失败走统一 SnowError 信封，改动文件在 `details.files`（同形状），Goal 的护栏停止 / 评审 blocked / 中断以 `goal_*` 错误码返回并在 `details.goal` 带完整快照。`agent sessions` 各子命令 的 `--json` 结果见 [CLI 使用指南](cli-usage.md)。`agent models --json` 输出 `{schema_version, ok, models:[...], config_path}`；`agent search` 各子命令的 `--json` 结果见 [CLI 使用指南](cli-usage.md)。`openai`、`anthropic`、`httpx2`、`textual` 与 `PyYAML` 为运行时依赖（`httpx` 已从运行时依赖移除），且模型调用栈、TUI 与 web 工具的 HTTP 栈均为懒加载：帮助查看与 `agent models` 离线可用，不加载模型调用栈与 HTTP 栈。

- 后续按需扩展会话自动压缩/裁剪、后台运行与远端工作区。

## 13. AI 友好 CLI 的统一实现要求

1. **帮助可发现且正确**：所有命令与子命令支持 `--help`；根帮助包含主线用例；示例自动测试；可机器读取的 help 与文本 help 同源。

2. **输出可解析**：业务数据 stdout，诊断信息 stderr；关键命令 `--json` 输出稳定 Schema 和结构化错误码。子命令调用中，`--json`、`--no-input` 等子命令参数须放在子命令路径之后（如 `snow-agent exec --json -- COMMAND`）；置于路径前会被当作根级参数并返回 `unexpected_argument`（`snow-agent --json exec …` 无效）。不带子命令时 `snow-agent --json` 输出根能力对象，属根级用法。

3. **不依赖交互**：脚本和外部 Agent 支持 `--no-input`；缺必要凭据或审批时清晰返回错误，不自动做危险授权。

4. **增删改查完整**：资源有 list/show/create-or-add/remove-or-delete、check/validate；命令写入的配置必须能读取和复核。`update` 类操作随后续迭代交付，当前以 remove + add 替换（冲突错误的提示引导该路径）。

5. **无隐式魔法**：不默认猜配对地址、不隐式转发任意系统命令、不静默运行 shell、不假设目标端 Agent 已登录。配对必须由被调用方主人在其本机浏览器确认。

6. **安全和幂等**：已落地配对凭据与来源 IP 双重校验、被调用方只存凭据哈希、幂等资源写入（拒绝覆盖）、不自动重放和超时策略；命令白名单/策略、权限范围、敏感输出脱敏随后续迭代交付。任何模型都不能因会使用 CLI 就获得无限操作权限。

7. **Daemon 与 help 解耦**：读取 help、查看 CLI 参数规范不需要启动服务；本机 `exec`/`command` 可直接工作；委派任务需要执行端 `daemon start`，提交在 daemon 未运行时返回结构化 `daemon_not_running` 错误。

8. **模块按命令族归属**：一个命令族的声明、服务与 CLI handler 各归一个模块，新增子命令只改这三处。声明在 `core/command_declarations/`（`agent` 族再按 `agent_search.py`、`agent_sessions.py` 分出子族）；服务在 `core/services/` 包（`pairing`、`commands`、`delegation`、`daemon`、`providers`、`search`、`sessions`、`agent_run` 等按领域划分，包入口 `core.services` 只聚合与再导出）；CLI handler 在 `cli/<族名>.py`，每个模块自带 `HANDLERS` 表（命令路径到 handler），`cli/app.py` 只合并各族的表并分发。`tests/test_source_architecture.py` 校验每条命令只属于一个族、handler 与声明树双向对齐、`cli/app.py` 不定义 handler。

## 14. 分阶段交付与验收

**P0 — 命令复用/设备配对/基础 Scheduler**：`help`、`init`、`host`、`exec`、`command`、`job`、`task` 最小集、`daemon`、`config`、`doctor`。其中 `help`、`init`、`skill`、`upgrade`、`host`（配对）、`command`、`exec`（本机）、委派链路 `task`、`daemon`（含 `--port` 监听）、内置 Agent `agent` 与运维自动化三件套 `job`、`config`、`doctor` 均已交付（`job` 为 interval/cron 采集-粗筛-动作闭环，`config` 只读脱敏，`doctor` 离线诊断树）。验收为外部 Agent 只靠帮助完成设备配对、跨设备委派、持久命令注册、Job 创建与任务查询。

**P1 — 持久委派与项目串行流程（已交付）**：任务持久化（SQLite）、Daemon/Worker 双进程、内部项目队列、preflight 既有改动自动提交、分阶段上报、有限补报循环与崩溃恢复；已交付 Codex / OpenCode / Claude Code / Antigravity / ZCode / Grok Build 六个 Adapter，跑通实现与自测 → CLI 校验上报 → CLI 受控提交 → 核验 → 下一任务闭环。`--workflow` 默认 `coding`（兼容旧名 `code-change`）；`free` 对六个目标只运行提示词并在末尾追加上报说明、不进入提交阶段。查看与恢复收敛到 task list/show/cancel/resume。验收分两层：完整本机闭环场景矩阵（单任务、同项目 B/C 串行、漏报补报同会话续接、无变更结项、查询与取消、崩溃恢复）以脚本化假 CLI（conftest 的 `fake_opencode_bin` / `fake_claude_bin` / `fake_agy_bin` / `fake_zcode_bin` / `fake_cursor_bin` / `fake_grok_bin`）驱动真实 daemon/Worker/SQLite/IPC 纳入 pytest，共享矩阵在 `tests/_agent_matrix.py`；Codex 已以当前契约通过真实 CLI 的单任务与无变更闭环，其他目标的当前契约真实闭环仍待逐个补测（见 [docs/design.md](design.md)）。幂等键去重与崩溃恢复经同一设施验证；HTTP 配对转发经本机回环双部署与 CLI 双设备端到端验收。

**P2 — 统一入口与高级自主协作**：Snow 自有 Agent Loop/TUI 与 Goal 闭环已交付（`agent`，见第 12 节）；其余按实际需求逐个增加已验收 Adapter，提供 stdio MCP、增强能力描述、额度感知与安全路由；固定流程积累实践后再评估工作流配置化。CLI/MCP/Agent 复用同一 Core；不依赖 Snow 自身 LLM 才能使用 Delegate。

## 15. 待验证的接入与执行约束

- `command` 资源的环境变量、允许参数范围、命令级权限及默认 cwd 需分期明确。

- 各目标 Agent 的登录态、系统密钥链与桌面进程依赖在无人值守下的可用性必须分别实测，不能用探测成功替代业务认证和真实 Agent 调用的验证。

- `job` 的文件 Schema、filter 规则与持久化协议以 `job schema` 为权威；Job 可以形成方案并调用 `delegate submit`，不得自建另一套项目开发队列。

- Agent 的目录隔离、原生会话/进程生命周期、完成判据、取消与恢复、审批、订阅限额和额度错误分类由产品级研究提供证据。无头完成状态无法可靠识别时不得启用无人值守开发工作流。

**关联资料**：[产品定位与初步架构方案](https://chatgpt.com/space/page_9de4b3c9d38081919e2765bd0d34fffb) · [委派任务与项目串行调度需求](../proposals/delegate-project-queue.md) · [Agent 产品委派能力调研](agent-delegation-research/README.md)
