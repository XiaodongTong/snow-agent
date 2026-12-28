# snow-agent CLI 命令体系与模块划分方案

> **状态：现行设计文档**。已交付 `help`、`init`、`skill`、`upgrade`、`host`、`command`、`exec`（契约见第 2、3—8、13 节）、委派链路 `delegate`、`task`、`daemon`（契约见第 10—11 节）、内置 Agent Loop `agent`（契约见第 12 节）、运维命令 `config`、`doctor`、自动化 `job` 与浏览器自动化 `browser`（契约见第 9 节）；树中其余顶层命令为规划中，调用返回结构化 `not_available` 错误。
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
│   └── submit | targets | models | config
├── daemon               start | stop | status
├── config               只读脱敏配置查看（已交付）
│   └── path | show
├── doctor               八域结构化健康诊断树（已交付）
├── browser              托管 @playwright/cli 浏览器自动化与真实 Chrome 登录态复用（已交付）
│   └── setup | status | connect | run | clean
├── mcp                  serve（stdio，可选接入）
└── agent                providers | setup | models | rules | buddies | search | sessions | worktree | chat | run（Snow 内置 Agent，已交付）
```

当前可用子树为 `help`、`init`、`skill`、`upgrade`、`host`（pair|list|show|remove|paired|unpair）、`command`（add|list|show|check|run|remove）、`exec`、`delegate`（submit|targets|models|config）、`task`（list|show|append|cancel|pause|delete|resume|report）、`daemon`（start|stop|status）、`agent`（providers|setup|models|rules|buddies|search|sessions|worktree|chat|run）、`job`（add|list|show|enable|disable|run-now|history|remove）、`config`（path|show）、`doctor` 与 `browser`（setup|status|connect|run|clean）；其余顶层命令（`mcp`）调用即返回 `not_available`。

### upgrade

`snow upgrade` 与 `snow-agent upgrade` 是同一命令，更新**当前进程所属的那一份安装**。版本检查只请求 `https://pypi.org/pypi/snow-agent/json`，采用未 yanked 的最高 `X.Y.Z` 稳定版。已是该版本或更高时成功退出且不改安装。`--check` 只比较版本。

- `pip` 安装执行当前解释器的 `python -m pip install --upgrade snow-agent`。发行版位于用户 site 时附加 `--user`；解释器带 PEP 668 `EXTERNALLY-MANAGED` 标记且不在虚拟环境中时附加 `--break-system-packages`。
- `pipx` 安装执行 `pipx upgrade snow-agent`。`uv tool` 安装（环境根目录有 `uv-receipt.toml`，或路径位于 `uv/tools`）执行 `uv tool upgrade --reinstall-package snow-agent snow-agent`：uv 会缓存 PyPI 索引元数据，刚发布的新版本可能被缓存挡住而误报 "Nothing to upgrade"，该参数隐含对 snow-agent 缓存的强制刷新，依赖仍走缓存。`uv-receipt.toml` 把 snow-agent 精确 pin 在某个版本（`uv tool install snow-agent==X.Y.Z`，`s-tag` 升级本地安装就是这样装的）时改执行 `uv tool install --reinstall-package snow-agent snow-agent@latest`：`uv tool upgrade` 对精确 pin 的工具不安装任何东西且仍退出 0，重装同时解除 pin。
- 源码 editable、本地路径或 VCS 安装不会被 PyPI 包覆盖，有新版本时分别返回 `upgrade_editable`、`upgrade_unmanaged`。没有发行版元数据时返回 `upgrade_not_installed`。
- `uvx` / `uv tool run` 的一次性环境没有可持久替换的安装。有新版本时返回 `upgrade_ephemeral`，下一步是 `uvx --refresh snow-agent`，或先 `uv tool install snow-agent`。
- 命令不接受包名、版本号或索引 URL，不用 sudo。安装器输出里的 URL 用户信息会从错误详情中去掉。
- 版本检查的代理选择与 curl 一致：`https_proxy`/`HTTPS_PROXY` 优先于 `all_proxy`/`ALL_PROXY`，`http_proxy` 不用于这次 HTTPS 请求，`no_proxy`/`NO_PROXY` 命中则直连。环境里没有代理变量时使用操作系统代理（macOS 系统配置、Windows Internet 设置），包括只配置了 SOCKS 的系统代理。支持 `http`、`https` 和 `socks4`/`socks4a`/`socks5`/`socks5h`；没写协议的代理地址按 HTTP 代理，缺省端口与 curl 一样是 1080。不关闭 TLS 校验。
- Snow 自身 HTTPS 调用的 TLS 信任由 `core/tls_trust.py` 统一提供，版本检查、模型请求与 WebFetch / WebSearch 共用，与安装器一致：Windows 与 macOS 经 `truststore`（pip 内置的同一个库）信任操作系统证书库；其余平台由 OpenSSL 取系统根证书——先取默认路径（`SSL_CERT_FILE`、`SSL_CERT_DIR` 属于这一层），没有则取发行版的常规证书包——系统证书库为空或不可用时（例如未安装 `ca-certificates` 的 Linux 容器）回退到随包的 Mozilla 根证书（`certifi`），模型请求因此不依赖机器上是否装有系统证书库；`SSL_CERT_FILE` 或 `SSL_CERT_DIR` 指向的证书包只要提供一个根，就不再叠加随包根证书，操作员限定信任范围的配置保持有效。随后叠加安装器被配置的 CA 包——`SSL_CERT_FILE`、`SSL_CERT_DIR`，`PIP_CERT` 与 pip 配置文件（`pip.conf`/`pip.ini` 各级位置及 `PIP_CONFIG_FILE`）中的 `cert`，以及 `REQUESTS_CA_BUNDLE`、`CURL_CA_BUNDLE`。读不出或路径不存在的 CA 包被跳过；证书与主机名校验始终开启。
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

- 配对只开放委派与任务操作（`delegate submit/targets`、`task list/show/append/cancel/pause/delete/resume`，list 透传视图与分页条件）；不存在任意命令的远程执行路径。被调用方凭据只存哈希，`host paired/unpair` 即时生效。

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

## 9. 运维命令 `config` / `doctor`、自动化 `job` 与浏览器自动化 `browser`（已交付）

### 9.1 `config`：只读脱敏配置查看

`snow-agent config path` 输出激活配置目录（及来源：`SNOW_AGENT_CONFIG_DIR` 环境变量、开发默认 `~/.snow-agent-dev` 或发布默认 `~/.snow-agent`）与每个核心文件的存在性与权限元数据；`snow-agent config show [--section SECTION] [--config PATH]` 分区输出运行时身份、相关环境变量（URL 形态的值剥离 `user:pass@`）、文件路径与生效配置：hosts（含被叫侧 pairings）、commands、models（密钥只报 `key_source`/`key_configured`，自定义 headers 只报名称列表）、search、jobs 与 daemon（从 pid 文件判活）。

核心约束（`core/config_inspect.py`）：

- **严格只读零副作用**：绝不调用 `ConfigStore.load()`（其内部创建目录布局），不创建任何目录或文件；对空目录执行 `config path` / `config show` 后目标目录仍不存在（测试断言保护）。
- **分区容错**：单个文件损坏只把该分区标为 `status: "invalid"` 并附脱敏错误，其余分区照常输出。
- `--section` 取值 `all|paths|env|hosts|commands|models|search|jobs|daemon`，非法值报 `invalid_option_value`。

### 9.2 `doctor`：离线优先的结构化诊断树

`snow-agent doctor [--only CATEGORY] [--network] [--config PATH] [--timeout DURATION] [--strict]` 覆盖 8 个诊断域：`env`（python/git/shell/CLI 解析/配置目录）、`models`（配置与凭据离线校验、目录缓存 TTL）、`search`、`daemon`（进程判活 + 只读打开 `tasks.sqlite3` 核对 schema 与 failed/blocked/unknown 计数）、`hosts`（含 legacy SSH 告警）、`adapters`（六个委派目标的原生探测，Grok Build 三个名字共用一次探测，并发上限 6、单目标受 `--timeout` 约束）、`jobs` 与 `browser`（`browser.node` 检查系统或托管 Node ≥ 20、`browser.cli` 检查系统或托管 `@playwright/cli`、`browser.chrome` 检查本机 Chrome/Edge、`browser.attach` 在 CLI 已安装时经受 `--timeout` 约束的探测检查实时可附着目标；严格只读、不创建文件）。每个检查产出 `pass|warn|fail|skip` 与可执行 `next_steps`；`--json` 输出 `{schema_version, ok, status, mode, duration_ms, summary, categories, next_steps}`；退出码 0 除 `fail`（或 `--strict` 下有 `warn`）外恒为 0。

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

### 9.4 `browser`：托管 `@playwright/cli` 浏览器自动化

```bash
snow-agent browser setup [--no-install-node] [--install-browser] [--force] [--json]
snow-agent browser status [--json]
snow-agent browser connect [--mode auto|cdp|extension] [--wait DURATION] [--session NAME] [--json]
snow-agent browser run [--session NAME] [--attach auto|cdp|extension|none] [--isolated] [--json] [--] [ARGS...]
snow-agent browser clean [--session NAME] [--all] [--json]
```

模块归属：`core/command_declarations/browser.py`（命令声明）、`core/services/browser.py`（服务入口，并在 `core/services/__init__.py` 再导出）、`cli/browser.py`（CLI handler 与 `HANDLERS`）、`core/browser_runtime.py`（Node/CLI/浏览器探测与懒引导）、`core/browser_sessions.py`（会话隔离、实时附着探测、执行与清理）。关键不变量：

- **配置目录隔离与按需引导**：托管便携 Node LTS ≥ 20 安装在 `<config_dir>/runtime/node/`（仅当系统 `node` 缺失或低于 20 时经 `httpx2` 拉取官方包，核对 `SHASUMS256.txt` SHA-256、防路径遍历解压并原子切换），`@playwright/cli` 本地安装在 `<config_dir>/tools/playwright-cli/`（`npm install --no-audit --no-fund @playwright/cli`，不触碰全局 npm），默认配置写入 `<config_dir>/browser/cli.config.json` 并优先选择本机 Chrome/Edge `channel`（仅 `--install-browser` 或无本机 Chrome/Edge 时下载 Playwright Chromium）。`browser status` 严格只读，不创建任何文件也不访问网络。
- **真实浏览器附着与安全护栏**：`playwright-cli list --all` 探测实时可附着 Chrome/Edge（`chrome://inspect/#remote-debugging` 的 CDP 或 Playwright Bridge 扩展）。`connect` 在等待授权期间按需尝试打开一次远程调试设置页，并轮询至 `--wait`。`run` 默认 `--attach auto`，仅在真实连接上执行页面操作，未连接返回 `browser_not_attachable`。真实会话的 `open` 转为 `tab-new`，仅显式 `--isolated` 或 `--attach none` 使用隔离浏览器，所有调用在 `<config_dir>/browser/sessions/<session>/` 下运行并追踪 `.yml`/`.yaml`/`.png` 产物增量，镜像 `cli.config.json` 并在隔离模式的 `open` 或真实浏览器的 `attach` 时附加 `--config=...`（用户显式传入 `--config` 时保留）。附着真实浏览器期间拦截 `close`/`close-all` 并返回 `browser_attached_close_blocked`；`clean` 只删除临时会话目录，从不关闭用户真实浏览器。
- **只读壳判定**：`core/agent_shell_readonly.py` 将 `snow browser status` 与只读 `snow browser run` 子命令（`open`、`goto`、`snapshot`、`screenshot`、`console`、`network`、`list`、`tab-list`、`tab-select`、`pdf`、`title`、`url`、`--help`，并拒绝越界 `--output`/`--filename` 参数）判定为只读，避免在内置 Agent 轮次内开启不必要的工作区变更观察窗口；带副作用子命令仍视为可能写入。

## 10. Task：委派任务的生命周期

```bash
snow-agent task list --host main --cwd /workspace/repo --json
snow-agent task show t-0000000000000000 --host main --json
snow-agent task append t-0000000000000000 --message "补充集成测试" --host main
snow-agent task cancel t-0000000000000000 --host main
snow-agent task resume t-0000000000000000 --host main

# 本机任意 shell，只需要 task id，不需要 SNOW_TASK_SOCKET
snow-agent task report t-0000000000000000 --stage done --summary "分支差异已同步"
snow-agent task report t-0000000000000000 --stage implemented --summary "实现了计划"
# coding 提交轮用证据文件，设置了 SNOW_TASK_SOCKET 时走指定端点
snow-agent task report t-0000000000000000 --stage committed --evidence-file /absolute/task-dir/products/committed.json
```

`task` 管理一次持久执行实例，当前服务于委派闭环（见第 11 节）；异步 exec/command、Job 和未来 Agent 后续按同一任务语义接入。`list` 展示项目内任务顺序及阻塞关系。文本输出提供视图和状态统计，以及任务标题、状态、ID、Agent、已知的模型与思考强度、阶段、本地时间、归档标记和方案路径。标题来自提交时的 `--title`，缺失时显示 `(no title)`；`show` 统一提供标题、阶段、验证结论、提交哈希、失败原因、下一步建议和原生 Agent 会话引用（`session.native_viewer` 按目标给出查看指引：codex 为 `codex resume <session-id>`、opencode 为 `opencode export <session-id>`、claude-code 为 `claude --resume <session-id>`，antigravity 指引查看执行设备 `~/.gemini/antigravity-cli/conversations/` 目录，zcode 为 `node <zcode.cjs> --resume <session-id>` 并提示会话数据在执行设备 `~/.zcode/cli/db/db.sqlite` 与 `~/.zcode/cli/log/` JSONL）。外部流程轮询 `show --json` 获取进度与最终结论；完整对话通过原生 Agent 查看。

状态为 queued/running/paused/failed/blocked/unknown/completed/cancelled，阶段为 preflight/implement/commit/finalize。持有项目队列执行权的只有 queued/running；`list` 按 `--type` 分三个视图。queue（默认）展示排队、运行和人工暂停的任务、按执行顺序排列（持槽状态按入队序号升序，`paused` 恢复时排到队尾故列在等待任务之后，按位置翻页），failed 展示可恢复的 failed/blocked/unknown，history 同时展示这些异常任务与 completed/cancelled 终态任务、按不可变创建序 seq 倒序并把热库与归档合并成一个连续 keyset 分页（默认 10 条、上限 20）。执行端热库默认保留最近 20 条终态历史，超出的最老任务自动归档到 `logs/tasks/<task_id>/`（可经 show/cancel/delete 按 ID 访问），seq 使用持久单调计数，删空热库也不复用。`coding` 在 preflight 发现既有未提交改动时先驱动 Agent 原样提交并由 Snow 校验提交树，随后由 Agent 分别上报实现完成和提交完成；回报按任务、阶段与执行轮次授权并幂等持久化，只接受当前轮次与阶段。Snow 核对上报、Agent 写入停止与 Git 状态后再结项；原生进程退出或 success 信封不等于 completed。`free` 不进入 commit。Worker 在提示词末尾追加上报说明；`task report --stage done --summary` 被接受后立即结项并释放队列，Agent 进程成功退出且尚未上报时同样结项。

失败与漏报统一进入**有限恢复流程**：每个恢复周期最多执行 3 次（首次 + 最多 2 次自动重试），失败后按数据库延迟（5s、30s）排回队列，Worker 不持锁睡眠；第 3 次失败进入 `failed` 并释放项目队列，由用户 `task resume` 恢复。预算与退避持久化，daemon/Worker 重启不清零、不重复扣减；分阶段成功推进开启新阶段预算，同阶段 Worker 重启与重复核实不重置，人工 resume 才开启新恢复周期；漏报补报与异常重试共享同一 3 次上限。Git 基线漂移、提交核实歧义等重执行无法解决的问题确认进程停止后直接 `failed`（不消耗预算），进程组核验超时仍以 `agent_processes_alive` 阻塞、由 Daemon 在进程组退出后自动重审。Agent 负责实现阶段的自测；失败处理后 `resume` 续接同一会话完成实现或上报。`resume` 先核实记录的事实（进程、回报、Git 基线）再从确认阶段续接，已保存的补丁在工作区锁内恢复，HEAD 推进时重新核实实现；核实通过后排到项目**当前队尾**（保留原 task_id 与不可变 seq），核实不能续接时返回 `resume_not_ready` 并保持原状态。实现阶段缺少原生会话且无有效上报时，从不可变方案与已核实事实开新会话；commit 阶段缺会话时建立只补报剩余提交消息的新会话。queued/running/completed/cancelled 状态不能 resume（cancelled 不再有例外），归档终态同样不能 resume。preflight 发现受管仓库（含未被忽略的嵌套仓库）有未提交变更时先启动最多 2 轮独立预提交轮次由 Agent 原样提交（若提交内容与 preflight 候选树或分支祖先不符则以 `pending_commit_mismatch` 直接 failed）；若多轮后仍有未提交变更，任务以 `worktree_not_clean` 进入有限重试并最终 `failed`，Snow 不 reset/clean/stash；预算耗尽后不因工作区变干净而自动重启，清理后 `task resume` 续接。

`task append` 支持 `snow` 和 `zcode` 的两种工作流。执行端在同一写事务内检查阶段并记录追加指令，按任务和 RPC 请求 ID 去重。排队、预检和暂停任务在下一实现轮按序接收，运行中的 Snow 接收 Steer，ZCode 停止当前轮后续接。追加保留改动和重试预算。上报时检查对应轮次是否已接收全部指令，提交时复查已接受的实现报告所属轮次，free 成功退出时复查最新实现轮。仍有待应用指令时继续实现。`task show.addenda` 展示序号和应用状态。

`pause`、`cancel`、`delete` 共用统一停止流程：先持久化请求，停止本任务的 Agent 与可写工具子进程并核实写入结束；有本任务产生的未提交变更时按冻结基线程序回滚（保留用户原有改动、任务外改动与已完成提交），无法归属（preflight 未冻结基线、HEAD 偏离基线）时返回 `stop_rollback_unsafe` 并保留请求待重试。`paused` 不自动重启、不占队列；取消对排队/暂停任务直接生效，completed 可补取消（记录 `previous_state`），重复取消幂等；删除移除任务与从表、任务目录及归档（保留工作区与 Git 提交），幂等键转墓碑（同键重提返回 `task_deleted`）。没有活 Worker 时由执行端直接完成停止，daemon 停止调度也可受理。

`task report` 只接受本机调用。`done --summary` 结束 free 任务，`implemented --summary` 记录 coding 实现并保留提交轮，两者凭任务 ID 直接访问任务库。`implemented` 和 `committed` 的证据文件在未设置 `SNOW_TASK_SOCKET` 时通过本机任务库校验，设置后只连接指定的 Worker 端点，连接失败返回 `task_ipc_unreachable`。`committed` 通过校验后触发受控提交。Worker 通过 `TaskStore.socket_path` 选择任务目录地址或私有短地址，并将绑定地址传给子进程。地址仍超限时，`task show` 返回 `failed`、`error.code=ipc_socket_path_too_long`、配置目录和恢复步骤，不消耗重试预算。

跨设备查询与控制路由到执行设备的权威记录（SQLite 任务存储）；`--host` 经 HTTP 配对通道转发到执行端（凭据与来源 IP 双重校验，只开放委派与任务操作），本地调用直接读写本地核心。Daemon 与 Worker 的运行诊断日志位于执行设备配置目录的 `logs/`（`daemon.log`、`worker-<task_id>.log`），只记录阶段转换与调度事件，不含方案正文或凭据。

## 11. Delegate：完整项目变更任务与外部 Agent

```bash
# 可用目标以执行设备实际探测结果为准（snow / codex / opencode / claude-code / antigravity / zcode / Grok Build（cursor、grok、grok-build））
snow-agent delegate targets --host main
snow-agent delegate config --agent codex --json
snow-agent delegate models --agent codex

# workflow 默认 coding；自由委派显式传 free
snow-agent delegate submit --cwd /workspace/repo --agent codex --title '实现功能 B' --file ./plans/B.md
snow-agent delegate submit --cwd /workspace/repo --agent codex --workflow free --title '检查分支并写报告' --task '检查各仓库分支并写报告'
snow-agent delegate submit --cwd /workspace/repo --agent codex --title '重构方案 C 落地' --file ./plans/C.md
snow-agent delegate submit --host main --cwd /workspace/repo --agent codex --title '处理 issue 123' --file ./plans/B.md --idempotency-key issue-123-B
snow-agent delegate submit --cwd /workspace/repo --agent codex --title '修复登录失败' --task '修复登录失败并补充验证'
```

- `submit` 异步持久化完整流程 Task，返回 task_id、host、project、state、queue_position、workflow。`--host` 为执行设备，默认 local；`--cwd` 为执行目录，`--deliver-from` 在隔离检出上指定仍检出交付分支的原工作区；`--title` 必填，是把需求提炼为一行少于 50 字符（最多 49 字）的标题，规范化后随任务持久化并纳入幂等指纹，`task list`/`task show` 以它为主要标识（缺失回退 `(no title)`，旧版配对端忽略该字段不报错）；`--file` 为调用端文件，提交后保存不可变快照（UTF-8，最大 256 KiB）；与 `--task` 互斥且必选其一。执行设备 daemon 未运行时返回 `daemon_not_running` 并提示 `daemon start`。
- `delegate config --agent AGENT` 在执行设备本机离线检查该目标的配置，返回文件路径、键名、候选顺序、YAML 示例与目录查询命令。它与新任务提交共用解析和字段校验，查询不创建文件。
- 委派模型按单任务选模参数、执行端 `task_config.yaml`、目标自身默认值的顺序决定。任一显式选模参数都会跳过文件。候选切换和续接见[委派模型优先级](cli-usage.md#委派模型优先级)。
- **`--workflow` 可选，默认 `coding`。** 内置值为 `coding`（兼容旧名 `code-change`）与 `free`，其他值返回 `unsupported_workflow`。两个值都作用于已交付的全部目标。流程内部保留标识与步骤边界，不提供配置文件加载或工作流注册管理入口。
- `coding` 固定流程：启动检查（若发现既有未提交改动，先由 Agent 在独立轮次中原样提交并经 Snow 校验树与祖先关系，再冻结干净基线）→ 新 Agent 会话先按最新源码审视方案、实现并自测 → implemented 当场校验并记录 Git 快照 → 续接同任务会话生成提交信息 → committed 当场校验并提交 Git → Snow 核对进程与 Git，并把核实提交合回交付分支后结项。提交阶段沿用当前候选，失败时按任务的候选顺序切换。交付仓库从 `--cwd` 所属仓库起按该仓库的忽略规则确定：被忽略目录不进入，其中的 Git 仓库不绑定、不监控、不提交、不合回、不回滚；未被忽略的嵌套仓库仍交付，且不再扫描其内部。父仓库忽略的独立子仓库要另行把 `--cwd` 指到该仓库。未被忽略的 detached HEAD 返回 `delivery_target_unverified`。任务执行期间受管仓库产生的新提交（`HEAD` 推进）不阻塞主线任务上报与提交。
- `free` 把调用方提示词原样交给所选 Agent，并在末尾追加固定上报说明。做完执行 `task report TASK_ID --stage done --summary`，接受后结项；进程成功退出且尚未上报时同样结项。不要求干净工作区，不进入 commit 阶段，不创建 git commit。Agent 按提示词写出的报告文件是调用方要的产物，不是 Snow 受控提交。
- 任务提示中的上报命令按执行设备的安装形态渲染 CLI 入口：正式安装（PyPI wheel、`uv tool install`/`pipx` 等非 editable 安装）写入全局命令名 `snow-agent`（与同包提供的 `snow` 入口等价；提示词保持单一规范名），Agent 进程继承 daemon 环境解析到同一全局入口；源码 editable 安装（开发 checkout）绑定当前解释器以 `<解释器> -m snow_agent` 调用，保证上报命令与执行端 daemon 运行同一份代码，不受 PATH 上发布版本影响。
- `coding` 下各目标共用英文的预提交、实现、提交、漏报补报提示词。预提交轮次只提交启动前已存在的改动、不附带方案且不持久化为任务会话；实现、提交、补报提示词提供目标、要求和 CLI 上报入口。`free` 不使用这些阶段提示词；调用方提示词原样保留，Worker 在上报说明前按需并入追加指令。实现前对照当前代码审视方案，保持目标与验收标准，按现状调整实施细节，自测通过，同步相关测试、文档与指令 harness，保留原方案，不自行 `git commit`。补报续接原会话并提供实现方案路径，已完成工作不重做；未完成先实现并自测。提交轮只整理实际改动的 commit message，不再改代码或原方案。
- 上报字段、约束与示例由 `task report --help` 提供，完整使用方式见 [CLI 使用指南](cli-usage.md#5-阶段上报由执行-agent-或本机-shell-调用)。`free` 用 `--stage done --summary` 结项；`coding` 的 implemented 可以用 `--summary`，也可以提交含方案审视与自测结论的证据文件。CLI 自动捕获仓库变更；提交上报提供 commit message，CLI 当场校验并完成提交，自动记录哈希。缺漏和状态冲突必须在调用当场报错并给出可操作的修复建议，通过后才返回成功。同一任务的等价上报再提交一次会被接受或明确返回已完成。

- 项目队列由执行端维护，以设备身份 + 仓库公共目录 + 提交时绑定的交付分支为键。原工作区、其子目录、以及 `--deliver-from` 指向同一分支的隔离 worktree 共用一条 FIFO；不同分支可各自排队，重叠仓库仍不并发写入。B 完成或退出队列后，C 在独立新会话中读取当前源码。执行失败、交付冲突和状态不明的任务留在历史中，后续任务仍需取得仓库锁并确认此前的写入进程已停止。分支名、共同历史或 worktree 路径不能代替可核验的检出。
- 排队情况和阻塞原因通过 `task list/show` 展示，人工处理后用 `task resume` 恢复具体任务；不开放独立队列管理命令组。
- `targets` 列出已交付的名字及当前设备探测状态（Snow 检查默认模型及密钥，外部目标检查二进制、版本号、登录态/凭据，opencode 另查无人值守安全的权限配置，zcode 另查 node 运行时、套餐缓存与一次最小 ping 探针）；缺失目标返回 `unavailable_reason` 而不要求额外诊断命令。版本号只是探测信息，不参与可用性判断：参数面按 CLI 自身暴露的能力选择，不维护已验证版本清单。其他 Agent 依据独立调研逐个接入，不预注册全部产品。Adapter 的启动/观察/续接/取消接口与业务完成核验分离，CLI/MCP/Snow 内置 Agent 复用同一 Core。
- **Adapter 模块契约**：每个产品一个模块（`src/snow_agent/adapters/<product>.py`），导出 `probe()`、`Adapter`（`start` 新会话 / `resume` 续接，返回的进程对象承载轮次事件与受控停止）与可选 `STOP_SEQUENCE`、`settle_session`（轮次可能在进程组之外继续的目标在停止后中断原生会话）；只有已交付且通过接入验收的目标才登记到 `core/agent_adapters.py` 的注册表，`probe_target` / `adapter_for` / `stop_sequence` / `settle_session` / `native_viewer` 按目标名分发，未注册名字返回 `unknown_agent`。Grok Build 的 `cursor`、`grok`、`grok-build` 都指向同一个模块，提交保留原名，`targets` 与 `doctor` 对这三个名字复用一次探测。取消默认 SIGTERM→SIGKILL 阶梯，antigravity 按产品中断路径覆写为 SIGINT→SIGTERM→SIGKILL。
- `--agent snow` 复用内置 Agent，执行设备通过 `agent run --json` 从标准输入接收提示词，从结果中取得任务会话 ID。后续轮次用 `--session ID` 续接。默认模型与思考档位按执行端保存的选择解析。目录和任务级覆盖见 [CLI 使用指南](cli-usage.md#委派模型优先级)。
- 外部 Adapter 以产品自身验证过的非交互参数集启动，且统一显式全放行（与人用全权限一致）：codex 以 `codex exec --json --dangerously-bypass-approvals-and-sandbox` 执行、续接经 `codex exec resume <session-id>`（续接拒绝 `-C`/沙盒旗标并继承原会话策略）；opencode 以 `run --format json --auto`（提示词走 stdin）；claude-code 以 `-p --output-format stream-json --verbose --permission-mode bypassPermissions`（提示词走 stdin）；antigravity 以 `--dangerously-skip-permissions` 且提示词走 `-p` argv；zcode 以 `node <zcode.cjs> --cwd <项目> --mode yolo --json --prompt <提示词>` 执行（提示词走 argv，方案快照经 `--attach` 注入新会话轮，bundle 路径经候选探测或 `SNOW_ZCODE_CJS_PATH` 指定）、续接经 `--resume <session-id>`（轮次中途因凭据过期终止且未取得会话标识时经 `--continue` 续接当前目录最新会话）；Grok Build 以 `--print --output-format stream-json --force --trust --always-approve --workspace` 执行，提示词走位置参数。各目标的取消契约与探测门槛见 [docs/design.md](design.md)。Daemon 保存输入、轮次、回报、验证、提交意图和会话引用；跨设备调用只经 HTTP 配对通道转发到执行端 daemon 的 `/v1/rpc`（一次一个 JSON 请求与响应），重试复用同一 request id，执行端按幂等键去重，丢失响应不会产生第二个任务。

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
snow-agent agent worktree list --json
snow-agent agent worktree remove feat-auth --delete-branch
snow-agent agent worktree prune
snow-agent agent chat
snow-agent agent chat --config ./llm/models.yaml --cwd /workspace/repo
snow-agent agent chat --worktree feat-auth --worktree-base main
snow-agent agent run 'Summarize notes/ and write summary.md' --json
snow-agent agent run --worktree feat-auth '实现认证改造' --json
snow-agent agent run --config ./llm/models.yaml --model gpt-6-luna 'List the markdown files under notes/'
snow-agent agent run '让 tests/test_new.py 通过' --goal --check 'pytest -q tests/test_new.py' --json
snow-agent agent run '从 notes/ 生成 summary.md' --goal --check 'test -s summary.md' --no-review
```

- 普通 `agent run` 可通过 `--steer-socket PATH` 接收本地 Steer。每个连接传入一行 JSON，运行时只在活动轮次接收，答复确认已入队。该参数与 `--goal` 互斥。
- **模型请求恢复**：SDK 向 Core 提供限额类别与期限，轮次在完整的工具调用 / 结果边界重试。会话库以独立的待恢复记录保存限额预算和协议中立上下文，最终回答提交时在同一事务移除待恢复记录。CLI 与 TUI 共用恢复状态和期限。见 [模型限额恢复](cli-usage.md#模型限额恢复)。
- **入口与能力面**：`agent` 下设 `providers | setup | models | rules | buddies | search | sessions | worktree | chat | run`。交互式终端（stdin 与 stdout 均为 TTY）直接运行 `snow-agent` 无参数即启动同一 TUI，工作区为当前目录；非交互终端输出根帮助。`agent providers` 从 models.dev 目录列出可用供应商（支持 `--filter` 与 `--refresh`）；`agent setup` 提供非交互供应商配置与模型清单拉取（`--provider` 按 id 精确、再大小写不敏感解析目录供应商；给了 `--base-url` 且等于某目录供应商的 API base 时沿用其模型元数据、显示名保持用户 slug；API key 经 `--api-key-stdin` 从 stdin 读取或 `--api-key-file` 指定文件，支持 `--dry-run` 仅拉取模型与原子写入 `models.yaml`）；`agent models` 只读模型配置元数据（id、provider、provider_name、protocol、上游 model、reasoning、default 标记、配置路径），不读密钥文件、不访问网络；`agent search` 管理 `WebSearch` 的搜索 provider 凭据（`list` 列出已接入的 provider 及配置状态与默认标记，`add --provider ID` 配合 `--api-key-stdin` 或 `--api-key-file` 添加或更新凭据，`default PROVIDER` 指定默认，`remove PROVIDER` 删除），全部离线、不读取密钥内容，「支持的 provider」列表由已接入的 provider 组件生成；`agent worktree` 管理内置 Agent 的受管隔离 Git worktree（`list [--cwd PATH]` 只读查询、`remove NAME [--cwd PATH] [--force] [--delete-branch]` 安全移除、`prune [--cwd PATH]` 清理失效记录与孤立元数据）；`agent chat` 打开交互式 TUI（无可读模型配置时先走首跑引导向导）；`agent run [PROMPT]` 优先使用一个位置参数，否则从非终端标准输入读到 EOF。默认前台执行并在交付后台结果后输出末轮答案与改动文件清单。两种输入均可加 `--goal [--check CMD]... [--no-review] [--max-rounds N] [--max-stalls N] [--max-duration DUR] [--check-timeout SEC] [--reviewer-model ID]` 运行迭代目标闭环直到验收通过或触达护栏。Goal 专属选项要求同时给出 `--goal`。普通任务和 Goal Worker 可用 `--reasoning` 指定 `agent models --json` 的 `reasoning_levels` 中的档位。`agent chat` 与 `agent run`（含 `--goal`）均支持 `--worktree NAME [--worktree-base REF]` 显式在受管 Git worktree 中启动（默认关闭、绝不隐式触发；`--worktree-base` 须配合 `--worktree`，`--worktree` 与 `--session` 互斥，`--worktree NAME --continue` 仅附着已存在受管 worktree 并恢复其最近会话），并均支持 `--continue` / `--session ID` 恢复持久化会话。TUI 与 `agent run` 消费同一 `AgentSession` 轮次事件流。`agent sessions` 管理内置 Agent 的后台与持久化会话（`create/send/watch/stop` 管理活跃会话、`list` 键集分页与 `--cwd` 过滤、`show` 轮次概览与 `--messages` 完整消息、`delete` 独占锁下删除），与委派任务命令分属完全独立的存储域。

- **模型配置解析**：`models.yaml` 按 `--config PATH` > `$SNOW_AGENT_CONFIG_DIR/models.yaml` > `~/.snow-agent/models.yaml` 解析。两种顶层段可共存：`models` 扁平列表（每项必填 `id`/`provider`/`protocol`/`base_url`/`model`/`api_key_file`）与 `providers` 供应商段（必填 `id`（slug）/`protocol`/`base_url`/`models`，密钥为内联 `api_key` 或 `api_key_file` 恰好其一；每模型可带 `name`/`reasoning`/`reasoning_options` 元数据，选择 id 命名空间为 `<provider id>/<model id>`）；两类条目均可选配 `thinking_params`（覆盖思考参数翻译模式或字段名）与 `headers`（按端点覆盖请求头，支持 `{api_key}` 占位符）；可选顶层 `default_model` 与 `default_thinking`（`/model` 成功切换时一并改写，新建会话落到该默认模型时恢复仍有效的档位）。`protocol` 限 `openai`/`anthropic`；`base_url` 必须 HTTPS（loopback 主机允许 http，用于自建端点）。密钥按请求即时读取，不进命令行参数、环境变量、日志或 shell；`save_provider` 以原子写 + 跨进程文件锁 + 写前校验合并供应商段并保留既有内容。模型选择优先级 `--model ID` > `default_model` > 首个条目；id 区分大小写且不可重复。

- **供应商目录与模型发现**：供应商与模型元数据来自 models.dev；第一方供应商的 base URL 是唯一例外，由随包 `provider_endpoints.yaml` 兜底，目录带 `api` 时以目录为准；随包端点条目以 `wire_api`（`responses` 或默认 `chat_completions`）标注该端点服务的请求 API，`responses_base_urls()` 供适配器工厂按 base URL 路由。`core/provider_catalog.py` 运行时经 `httpx2` 拉取 models.dev 的 `api.json`（`SNOW_AGENT_CATALOG_URL` 可覆盖端点），缓存于配置目录 `provider-catalog.json`（7 天内的缓存离线直读，过期缓存携带缓存中的 ETag 发起一次条件刷新——`304` 仅续期缓存年龄、`200` 重写文档与 ETag——刷新失败回退旧缓存并记录失败、1 小时内不再尝试联网，`force=True` 跳过两重等待，`read_cached_catalog()` 纯离线读缓存；仅当完全不存在有效缓存时才报 `provider_catalog_unavailable`），并经 `match_endpoint` 把配置请求解析回目录供应商：id 精确 → 大小写不敏感 → base URL（忽略末尾斜杠，共用地址取码点序最小 id）。引导向导的供应商页打开即基于随包 `core/provider_directory.yaml` 精选主流供应商目录按文件顺序平铺渲染（不设分组标题），不等待网络；`core/provider_directory.py` 解析该目录（文件不可读或非合法 YAML 时整体丢弃并记 `provider_directory_invalid`，无效条目跳过并记 `provider_directory_entry_skipped`），models.dev 目录在后台加载后仅做增量修正：精选行的端点事实以有效目录记录为准，否则回退该行自带端点或随包 `provider_endpoints.yaml`，显示名与过滤关键词始终来自精选目录；过滤命中且目录已加载时在「More from models.dev」下列出非精选目录供应商。目录解析对缺字段、坏类型与未知结构具备容错降级：无法解析的供应商条目，以及没有目录 `api` 且无随包端点的条目，跳过并记录 `provider_catalog_provider_skipped`（无端点的 reason 为 `missing_endpoint`）；随包端点条目损坏或端点文件不是合法 YAML 时丢弃并记日志，对应供应商按无端点跳过，其余条目与进程不受影响。损坏的模型条目或思考元数据降级为无思考选项的可用模型并记录 `provider_catalog_model_degraded`。`core/provider_models.py` 在配置向导与 `agent setup` 里调用供应商自身清单端点拉取模型（openai 与 anthropic 协议均经官方 SDK `client.models.list()`），目录条目补齐每模型 reasoning 元数据；两个来源的清单都收敛为当前可选模型——端点公布了 `shutdown_date` 的模型（公布即弃用）、id 完整分段命中非对话产品词（audio、healthcare、tts、whisper、transcribe、embedding、realtime、moderation、image 等）的模型、目录标记 `deprecated` 与目录判定的非文本对话模型（无工具调用）被剔除；带日期的快照 id 在其无日期别名也在清单中时剔除，快照无自有目录记录时继承别名的目录记录；末段含字母的限定词变体（`-healthcare`、`-pro` 等，末尾 `@region` 标记先忽略）是同代变体，目录未收录时只继承基座（前缀 id）的弃用状态、族与发布日期，不继承名称与思考强度等能力元数据；同一目录模型族（`family`）内旧代折叠为最新在售代，限定词变体的折叠与排序取基座的发布日期（须已收录且同族）——变体排在基座之后、不会折叠基座，旧代变体随基座一代一起折叠，纯数字后缀（`-5`、`-0813`、ISO 日期）是新一代或快照、行为照旧；唯一的例外是 MiniMax 第一方目录供应商（`minimax`、`minimax-coding-plan`、`minimax-cn`、`minimax-cn-coding-plan`）下的 `MiniMax-M2.7`——供应商已下线该模型但对老套餐用户照旧服务（请求路由到 `MiniMax-M3.1-Flash`、按 M2.7 套餐计费），该 id 原样保留、不因 `deprecated` 剔除也不随族折叠，思考档位取路由目标 `MiniMax-M3.1-Flash` 的目录记录（自身记录没有档位；目录未收录路由目标时沿用自身记录，路由档位只作用于被保留的 id），其余元数据沿用自身目录记录（上下文窗口仍按该 id 的目录值 204,800：端点按 id 限制输入，不取路由目标的窗口），其他已淘汰模型、限定词变体与其他供应商不适用（发现请求经 `catalog_provider_id` 携带 `match_endpoint` 解析出的目录供应商 id，自建端点不带）；目录未收录的模型在自建端点上一律保留，在目录供应商下仅当目录已收录模型数不足未收录模型数的两倍时保留。结果按目录 `release_date` 新到旧排序（无日期者殿后）；端点无清单路由或不可达时回退目录列表并应用同样的收敛，鉴权/限流错误就地报出（错误 key 不得借目录静默「成功」）。清单在保存时固定，重新执行 `agent setup`（或 `/connect` 选同一 id）刷新。

- **协议适配与中立会话历史**：`AgentSession` 内部维护单一协议中立的部件化会话历史（`NeutralMessage` 承载 `TextPart`、`ThinkingPart`、`RedactedThinkingPart`、`OpaqueReasoningPart`、`ToolCallPart`、`ToolResultPart`；`ToolResultPart` 带可选不可变字段 `images: tuple[ImagePart, ...] = ()` 用于 `Read` PNG 图片结果），各协议适配器负责中立历史与协议原生消息的双向序列化，同协议与跨协议切换模型均保留对话上下文。带图片的 `ToolResultPart` 在三种协议的请求编码中分别映射为：Anthropic `tool_result.content` 发出 `[text, image(base64 image/png)]` 块、OpenAI Responses `function_call_output.output` 发出 `[input_text, input_image(data URL)]` 块、OpenAI Chat Completions 保持连续的纯文本 `role: "tool"` 并在其后紧跟一条合成的 `role: "user"` 消息携带说明与 `image_url`（仅在请求编码阶段生成，不改写中立历史）；三个适配器对不支持图片输入的 400/413/422 错误均给出一致的换模 `next_steps` 提示。`openai` 经官方 `openai` Python SDK（`AsyncOpenAI` 指向配置端点，`max_retries=0`）按端点分两条路由：base URL 命中随包端点表中 `wire_api: responses` 的条目（OpenAI 第一方 `https://api.openai.com/v1`，忽略末尾斜杠）时走 `core/model_openai_responses.py` 流式传输 POST `<base_url>/responses`——OpenAI 第一方模型在 Chat Completions 上拒绝「函数工具 + 推理」（HTTP 400），Responses 端点同时支持两者；请求 `store: false`，中立历史编码为输入项（用户与助手文本为 message、工具调用为 `function_call` 项、工具结果为 `function_call_output` 项，带加密内容的原生 `reasoning` 项按输出顺序回传），工具定义平铺，工具调用取自完成的 `function_call` 输出项，usage 取自 `response.completed` 帧；其余条目走 `core/model_openai.py` 流式传输 POST `<base_url>/chat/completions`（未选择思考强度且 `gpt-6-luna` 携带工具调用时保留 `reasoning_effort=none` 兼容行为）。两条路由的思考强度均由 `core/thinking_mappings.yaml` 内置翻译模式表与 `models.yaml` 的 `thinking_params` 覆盖数据化翻译（内置覆盖 zhipu/zai 与 deepseek 的 `thinking:{type:enabled|disabled}` + `reasoning_effort`、minimax 的 `thinking:{type:adaptive|disabled}` + `reasoning_effort`、alibaba/qwen 的 `enable_thinking` + `thinking_budget`、kimi/moonshot 的仅 `reasoning_effort` 以及 openrouter/openai 的 `passthrough`）：翻译所得 `reasoning_effort` 在 Responses 路由作为 `reasoning.effort` 发送，未选择时不带 `reasoning`、由端点取模型默认。`anthropic` 经官方 `anthropic` Python SDK（`AsyncAnthropic`，与 `openai` SDK 共用单一 `httpx2` 传输栈与 600s 停顿超时）流式传输 `<base_url>/v1/messages`，由官方 SDK 承载 SSE 解码与内容块装配（含 `thinking`/`signature` 与 `redacted_thinking` 块的多轮原样回放），并支持按条目 `headers` 覆盖鉴权头或协议版本头。各适配器均在流式阶段对思考增量额外发出纯展示的 `ThinkingDelta` 事件（Chat Completions 取 `delta.reasoning_content`，Responses 取 `response.reasoning_summary_text.delta`，Anthropic 取 `thinking_delta`），会话循环原样透传给 TUI 渲染，但绝不进入 `reply`、协议中立历史与日志。协议错误映射为结构化错误码（如 `model_auth_failed`、`model_rate_limited`、`model_request_failed`、`model_stream_interrupted`、`model_request_timeout`）。
- **推理状态的来源与回放**。适配器对请求 API、供应商 ID、去掉末尾斜杠的 base URL 和实际模型名计算来源指纹，随助手消息写入会话和限额续接记录。只有来源一致才回传推理状态。旧记录缺少指纹时保留正文、工具往来和原有思考展示。摘要与历史召回只使用可见证据。
  - Chat Completions 带工具时，按端点和实际模型名离线读取 models.dev 缓存，仅支持 `interleaved.field=reasoning_content`。供应商别名与目录 ID 冲突时以端点为准。缺少字段时，DeepSeek 官方和 OpenCode 网关的已知 DeepSeek 模型可离线识别。每条助手消息独立回传收到的推理文本。
  - Responses 请求包含 `reasoning.encrypted_content`。按 `output_index` 合并 `response.output_item.done` 与 `response.completed.output`，保留有 ID 和加密内容的完整原生推理项、助手消息的 `phase` 及函数调用的相对顺序。展示摘要只用于思考展示与历史导出。来源指纹、Responses 加密项和 `phase` 仅供内部续接。
- **模型传输诊断**。OpenAI 两条路由按 SDK 是否已返回响应流区分 `create_stream` 和 `read_stream`。远端协议错误或读连接异常在创建阶段报 `model_request_failed`，在读取阶段报 `model_stream_interrupted`。正常 EOF 缺少协议完成信号时也报 `model_stream_interrupted`。INFO 级 `agent_model_error` 记录 `wire_api`、`phase`、`category`、`code` 和实际收到的 `status_code`；没有 HTTP 状态的传输失败另带 `cause`，即最底层异常的类名。HTTP 529 可附带结构化追踪标识的短哈希。证书校验失败单独归为 `certificate` 并报 `model_certificate_verification_failed`：httpx2 把握手阶段的证书失败折进 `ConnectError`，`model_transport.py` 沿 `__cause__`、`__context__` 以及作为参数携带的异常对象找到 `SSLCertVerificationError`；它每次重试都会同样失败，因此不重试。该错误的 `details` 带 `cause` 与 `verify_code`（可用时），`message` 与 `next_steps` 指向根证书。模型请求以任意 `model_*` 错误码结束轮次时，传输层的 `details`（`model_id`、`provider`、`status_code`、`cause` 等）随错误信封一起返回，与 `details.files` 并列。日志排除异常原文、上游正文、原始追踪标识、请求头、URL 和用户内容。
- **轮内传输重试**。适配器关闭 SDK 重试。鉴权和限额信号优先分类，其余 HTTP 529 由 `model_transport.py` 标记为可重试的 `model_request_failed`。`agent_transport_retry.py` 为每个尚未完成的模型请求共用 3 次重试机会，HTTP 529 按 1、2、4 秒退避，断流、缺少完成信号及连接类失败按 0.05、0.25、0.7 秒退避；证书校验失败不在重试之列。请求成功后重置计数。取消和 Steer 可打断等待。循环保留已配对的工具结果，丢弃失败响应的工具调用和未打印片段。普通失败按轮次回滚历史并重新交付已领取的后台通知，限额续接期间的失败按原有规则保留待恢复请求。

- **工具批调度**（`core/agent_tool_batch.py`）。一个模型响应构成一批。每个 `AgentSession` 按原顺序启动调用，连续的 Read、Glob、Grep、HistoryRead、HistorySearch、WebFetch、WebSearch 最多同时运行 4 项，有空位即补入下一项。其他工具（含 `EnterWorktree`）和无效调用均单独执行，须等前段结束，返回后才启动后段。`EnterWorktree` 批准并切入后置 `hold_all = "worktree_switched"` 跳过同批后续全部调用；被拒、取消或失败时置 `hold_effects = "worktree_rejected"` 跳过同批后续 `_EFFECTS`（`Write`/`Edit`/`Bash`/`Subagent`）调用。Subagent 沿用子会话树的并发名额和后台机制。一次响应中的历史召回共享响应前的快照。
  - 完成事件可乱序，TUI 按调用 ID 更新对应记录。每项耗时独立测量，批耗时取最早开始到最晚结束的时间跨度。工具执行异常转为该项的失败结果，保留其他结果。按原序配对整批后才更新进度、注入 Steer 和后台通知，限额续接与压缩使用完整配对。
  - 每个联网调用在参数校验前登记独立的中断范围，WebFetch 只发布完整写入的独立文件。取消或关闭轮次时停止派发，打断全部在途请求与前台执行，等待已启动的工作结束再释放会话。

- **工具与工作区路径语义**：文件工具为 Glob（模式匹配列文件，`path` 为 `pattern` 的起始目录，`hidden` 含隐藏条目）、Grep（默认按正则逐行匹配，`literal` 为字面量、`ignore_case` 忽略大小写，`path` 为目录或单个文件、`glob` 限定文件、`output_mode` 取内容或只列文件，正则语法错误报 `invalid_regex`）、Read（按页读取 UTF-8 文本：一页至多 2000 行且页内各行不超过 56 KiB（按模型所见文本计，页首说明与续读提示行不计入），`offset` / `limit` 定位，页尾之外还有内容时给出续读的 `next`；亦支持读取本地 PNG 图片：识别 `.png` 扩展名或 PNG 魔数头 `\x89PNG\r\n\x1a\n`，经 `core/agent_images.py` 校验 `IHDR`/非零尺寸/`IEND` 且 ≤ 5 MiB，失败报 `invalid_image`/`image_too_large`，信封仅存 `{path, media_type, width, height, bytes, image}` 不含原始 base64，模型文本渲染为 `Read image <path> (<W>x<H>, image/png, <N> bytes) [Image #N]`，图片经线程隔离的 `WorkspaceTools.take_last_images()` 写入 `ToolResultPart.images`）、Write（新建或整体覆盖普通文件，缺失的父目录自动创建，原子写入并保留权限位）、Edit（`old_string` 精确替换：默认须恰好出现一次，`replace_all` 替换全部；0 次报 `old_string_not_found`、多次报 `old_string_not_unique`、新旧相同报 `no_change`，失败时文件字节级不变；成功原子写入并保留权限位）；另有 Bash 工具以 `workdir`（默认工作区根）为 cwd 在 Windows 经 PowerShell、在 POSIX 经 `/bin/bash -c`（无 bash 回退 sh）非交互执行 shell 命令（`command` ≤ 8192 字符、`timeout` 为前台等待秒数 1–600 默认 30，`background: true` 直接转后台，无逐条审批；前台等待内结束直接返回，超前台等待则经 `core/agent_background.py` 的 `BackgroundCommandManager` 转入后台继续运行并立即返回 `backgrounded: true`、`command_id` 与截至当时的输出；普通 `agent run` 主会话按每条命令转入后台后的 `background_timeout` 计时，其他会话从命令启动起计时 24 小时。超时终止整个进程组并通知模型，完成后自动把包含命令与结果的自包含通知交付模型——运行中在安全步进点注入，空闲时自动开启新轮并与排队用户消息按发生先后依次交付，随失败或取消轮回滚的结果不丢失并在后续轮次重新交付；每流缓冲 256 KiB、信封序列化预算 60 KiB（整条输出落在头缓冲内但超出预算时先对半分成头尾再裁剪，开头与结尾一同保留）；后台命令不跨进程存活，恢复会话自动检测并告知模型此前未完成的后台命令已不存在；独立 `BashTool(root)` 无后台管理器时保留严格超时终止语义供 Goal 验收命令使用）。文件工具按常规文件系统语义访问路径：相对路径以工作区为基准，绝对路径与 `..` 按原样生效，symlink 在直接访问与遍历中都跟随（遍历与 skill 配套文件列举对目录做 `(st_dev, st_ino)` 环路防护），不拦截任何路径（受管 worktree 内 `Write`/`Edit` 写向原仓库根、git 公共目录及其他 sibling worktree 时由写边界守卫拦截并报 `worktree_origin_write_blocked`）——`.git/`、`.env` 类条目与配置引用的密钥文件就是普通文件；仅含 `\x00` 的路径与模式报 `invalid_params`，其余保留 `not_found` / `not_a_directory` / `not_regular_file` / `not_utf8` 等资源与健壮性检查（目标不存在时列出名字相近的现有文件）。直接访问不设限，但 Glob 与 Grep 的文件发现遵守 gitignore 规则（`core/agent_ignore.py`：遍历中读取各级 `.gitignore` 与 `.git/info/exclude`，工作区位于仓库子目录时仓库根到工作区之间的规则同样生效，`.git` 永不进入；纯 Python 匹配，不调用 `git`），Glob 默认另跳过隐藏条目。参数纠偏在执行前完成：工具名在适配器层统一为声明名（不区分大小写，`bash` / `sh` / `shell` 即 `Bash`），参数名、`null` 与类型按 schema 映射（`core/agent_tool_params.py`，其他 Agent 的习惯写法如 `path`、`cmd` 照常执行），每处改动在结果信封顶层以 `note` 说明；映射后仍未声明的参数不使调用失败，`note` 列出被忽略的参数与该工具的可用参数；必填参数缺失或取值不合法才报 `invalid_params`，并同时列出可用参数（`core/agent_tool_schemas.py` 的 `validate_params` 与 web 工具的同名校验）。路径位于工作区内时结果与改动台账以工作区相对 POSIX 路径表示，位于工作区外时以规范化绝对 POSIX 路径表示。结果上限带截断标记：Glob/Grep 各 200 条且一页不超过 56 KiB，Read 2000 行、同样以 56 KiB 为界（单次调用读取 8 MiB），WebFetch 的正文以 48 KiB 为界——`core/agent_tool_results.py` 的 `PAGED_TOOLS` 含六个分页工具：Glob / Grep / Read / WebFetch 按模型所见文本计页、页首说明与截断提示行不计入（信封因按行重复结构或 JSON 转义而大于模型文本，不受循环的信封上限约束），HistorySearch / HistoryRead 按序列化结果 8 KiB 计页，其余工具的单条结果信封 64 KiB、超出即整条替换为截断标记，Write 内容 256 KiB，Edit `old_string`/`new_string` 各 256 KiB、可编辑文件 8 MiB，Grep 单文件扫描 512 KiB（单次调用 64 MiB），单行缓冲 1 MiB（超长行按标记截断、余量跳过），单匹配行保留 2000 字符（超出以省略号截断）。六个工作工具与 WebFetch 的结果在编码请求时由结果信封转成纯文本送达模型（`core/agent_tool_text.py`：一行一个路径、`Found N matches`、`<行号>: <内容>`、`Exit code: N`、`Fetched <URL> (title: <标题>)` 加页面正文（正文超限并落盘时，其后附保存路径与续读 offset 的固定提示），失败为错误消息且 Anthropic 协议标记 `is_error`），会话历史、轮次事件与 TUI 使用的仍是信封；信封的存储、计量与截断共用同一 JSON 序列化（`core/agent_tool_results.py` 的 `result_json`），非 ASCII 字符原样保留、各字节上限按 UTF-8 字节计，这些工具之外的结果（WebSearch、Subagent、HistorySearch / HistoryRead 等）以该 JSON 文本原样送达模型。

- **Web 工具与搜索 provider**：两者共用 `core/web_http.py` 的传输，TLS 信任与模型请求相同（`core/tls_trust.py`）。`WebFetch`（`core/web_fetch.py`）读取一个 http(s) URL——逐跳跟随重定向（上限 5 次），HTML 经标准库 `html.parser` 转为带标题的可读文本（丢弃脚本、样式与按标签或 ARIA role 识别的页面框架，优先 `main`/`article`/`role="main"` 正文区域，正文区域几乎读不到内容时回退整页），其余文本类型原样返回，未标明类型的正文按内容嗅探，二进制内容报 `binary_content`；读取 2 MiB；正文超过 48 KiB 时把已读取的完整文本保存为配置目录 `web-fetch/` 下的新文件（原子写，写不出去时只截断并标注），结果只含 48 KiB 内的完整行并带 `saved_path` 与续读行号 `next`，模型用 Read 从该行接着读；正文触及 2 MiB 读取上限时只读到前一部分并标注。`WebSearch`（`core/agent_web_tools.py` + `core/web_search.py`）始终提供给模型：参数与结果形态与 provider 无关，未配置 provider 时返回 `web_search_unconfigured` 与配置指引。provider 是无状态组件（`core/search_providers.py`：端点、请求构造、响应归一化），在注册表中登记即接入，传输、状态码分类、默认优先与故障切换由 `web_search` 统一承担；凭据保存在配置目录的 `search.yaml`（`core/search_config.py`，内联 `api_key` 或 `api_key_file` 引用恰好其一，规则与 models.yaml 相同，写前校验、跨进程文件锁、原子写、0600）。同一次调用在默认 provider 因服务故障失败时依次改用其余已配置 provider，空结果与关键词被拒不切换；成功结果带 `fell_back` 与 `failed`（provider、类别、状态码），全部失败时 `error.failures` 逐项给出恢复建议。两次调用之间重新读取配置，会话内新增的 provider 立即可用。

- **自定义聊天规则**。`agent rules add|list|update|remove` 通过 `core/services/rules.py` 管理配置目录的 `rules.yaml`，加锁后原子写入。`core/agent_rules.py` 为 `list --cwd` 和聊天共用同一匹配逻辑，按全局、工作区祖先目录、工作区顺序收集规则，同一范围保留添加顺序。聊天入口为根会话提供规则加载函数。每轮开始时刷新一次，作为用户级动态 primer 的一部分放在工作区与 Skills 之后、对话历史之前。Plan 指令在 system 中接在固定提示词之后，不进入这条 user 消息。同一轮的工具循环复用这份规则，随 primer 计入预算，独立于历史压缩、回放与持久化。

- **Skills 能力体系**（`core/agent_skills.py` 发现与解析，`agent chat` 与 `agent run` 共用）：统一发现三层来源的 skill——项目级 `<workspace>/.agents/skills/`、全局 `<配置目录>/skills/`（遵循 `SNOW_AGENT_CONFIG_DIR`）、内置 `<配置目录>/builtin/skills/`（随包内容及渲染后的 `snow` 模板在发现时自动原子同步到配置目录，避免暴露安装包路径并确保直接 `Read` 读到已渲染正文，配置目录不可写时回退包内源目录）；同名覆盖优先级项目级 > 全局 > 内置，只保留生效条目及其来源。每个 skill 为独立目录 + `SKILL.md`（YAML frontmatter `name`/`description` + Markdown 正文）+ 可选配套文件；skill 目录与 `SKILL.md` 均可为符号链接（目录链接用于 `.agents/skills/<name>` 指向工作区内正本目录的安装布局），发现跟随链接、保留链接路径作为 skill 路径并解析到目标读取，配套文件按链接所在目录解析。frontmatter 缺失、YAML 损坏、文件不可读、断链/循环链接以及目录链接断链、循环或指向非目录的条目单独跳过并记录 `agent_skill_scan` 诊断，不影响其他 skill 与会话。渐进式披露：会话建立时经 `AgentSession` 的 `primer` 参数把摘要清单（名称/来源/`SKILL.md` 路径/描述）作为动态 user 消息注入每轮请求（`/clear` 重建、失败轮恢复后均保留），模型按需用常规文件工具（`Read` 等）读取正文与配套文件，不单设 skill 工具；普通编码由内置 Agent 在当前工作区交付。内置 `snow` skill 指导通过 CLI 执行用户明确请求的委派或任务管理，`plan-drafting` 只负责起草或评审委派方案。直接调用：`/{skill-name} [参数]` 由 Snow 解析并把 skill 正文、所在目录与命令后的文本作为当次任务交给模型；`agent chat` 的 `/` 候选在系统命令之后列出各生效 skill 及来源（每次打开重新发现），运行中提交的调用走 Queue 通道；`agent run` 的普通任务提示词以已发现的 `/<skill-name>` 开头时同样直接加载。内置 skill：`snow` 的单一事实源是安装模板 `skills/snow/SKILL.md`（同步落盘时按当前委派注册表渲染委派目标，与外部 `snow-agent skill` 安装不漂移）、`skill-creator`（指导用文件工具创建或更新 skill）、`plan-drafting` 与 `browser`（`skills/builtin/browser/SKILL.md`，指导经 `snow browser` 驱动浏览器并用 `Read`/`Grep` 查验 `.yml` 快照与 `.png` 截图）。会话层支持可复用的 `SkillExclusion` 条目排除规则（同时约束发现、`/{skill-name}` 解析与 `Read` 及其符号链接目标）：子会话从主会话有效范围继承排除规则并屏蔽内置来源的 `snow`，同时保留三层发现与同名覆盖顺序及独立的项目级/全局 `snow`。子 Agent 角色文件的 `tools` 列出 `Subagent`、`Skill`、`SkillCreate`、`Snow` 时角色照常加载，这四个名字不授予工具；`explore` 额外限定为 `Glob`/`Grep`/`Read`/`WebFetch`/`WebSearch`/`Bash`（旧配置超范围项按有效子集过滤，未知工具名仍报错）。

- **Git Worktree 隔离**（`core/agent_worktree.py`、`core/agent_worktree_git.py`、`core/agent_worktree_metadata.py`、`core/agent_worktree_include.py`、`core/agent_session_worktree.py`、`core/agent_runtime/session/worktree.py`、`core/command_declarations/agent_worktrees.py`、`core/services/agent_worktrees.py`、`cli/agent_worktrees.py`、`entrypoints/agent_tui/worktree_commands.py`）。Git 仓库识别和状态查询由 `agent_worktree_git.py` 负责，路径校验和元数据读写由 `agent_worktree_metadata.py` 负责。只有显式请求隔离时才创建或挂接 worktree。受管 worktree 存放在仓库树外的 `<配置目录>/worktrees/<repo-key>/<name>`，元数据在同级 `.meta/<name>.json`（不含 `.git` 段、拒绝符号链接报 `worktree_invalid_path`、支持可选有界 `.worktreeinclude` 拷贝、不拷贝原工作区未提交改动、保留相对子目录）。进入或退出受管 worktree 由 `WorktreeController` 原地重绑（有运行中后台 Bash、子 Agent 或活跃/暂停 Goal 时报 `worktree_switch_blocked`），保留 `session_id`、对话历史、摘要、用量与模型选择，同步刷新 `AgentTools`（组合写边界守卫 `check_worktree_write_boundary` 与 `ProjectInstructions.authorize`，阻断写向 `origin_repo_root`、`common_dir` 与 sibling worktree 并报 `worktree_origin_write_blocked`；为 `BashTool` 注入 `SNOW_WORKTREE_*` 只读环境变量）、动态 primer、Skills、聊天规则、`WorkspaceObserver` 与持久化绑定。`EnterWorktree` 仅在交互式 Auto 模式、已绑定宿主且不在受管 worktree 内暴露，复用 `InteractionChannel` 停驻并由 `WorktreeConfirmScreen` 强确认；批准后先原地重绑再唤醒工具线程（回合后续失败回滚历史但不撤销 worktree 切换），同批后续调用按 `worktree_switched` / `worktree_rejected` 挂起。完整参数与错误码见 [CLI 使用指南](cli-usage.md#git-worktree-隔离agent-worktree)。
- **会话内子 Agent**由根会话的 `AgentSession` 调用异步 `Subagent` 工具（子会话不注册也不执行 `Subagent`，`MAX_SUBAGENT_DEPTH = 1`）。角色库在父会话创建或恢复时从配置目录加载，首次启动按 `core/subagent_roles/` 补齐 `browser`（`[Bash, Read, Grep, Glob]`）、`explore` 和 `general` 三个内置角色；角色 YAML 支持可选字段 `isolation: none | worktree`（默认 `none`，内置角色均为 `none`，非法值报 `subagent_role_invalid`），`SubagentRoles.schema()` 为 `isolation: worktree` 角色附注 `[isolated worktree]`，`plan_roles()` 在工具只读检查之前即拒绝所有 `isolation: worktree` 角色（`subagent_role_not_allowed`）。启动 `isolation: worktree` 角色时校验父工作区位于 Git 仓库（`worktree_not_git`），经 `core/agent_subagents.py` 为该 `run_id` 创建独立 worktree（路径 `<配置目录>/worktrees/<repo-key>/sub-<short_id>`、分支 `snow/sub/<role_id>-<short_id>`、基准为父工作区 `HEAD`），`AgentTools.for_subagent(..., root=..., worktree=...)` 绑定独立 worktree 根与写边界守卫且不暴露 `EnterWorktree`，子 `AgentSession` 以 `changes_sink=None` 运行（不污染父会话 `WorkspaceObserver`）；子任务与子后台命令全部收敛后（含取消），无未提交改动且无新提交时自动清理目录、临时分支与元数据并返回 `data.worktree: {isolated: true, cleaned: true}`，有未提交改动或新提交时保留并在 `data.worktree`（`bounded_subagent_result` 截断仅裁剪 `reply`/错误文本，完整保留 `data.worktree`）及后台完成通知中透传路径、分支、基准提交、脏状态、领先提交数与变更文件清单。普通子会话共享父工作区，并发名额（4）由同一会话树管理，停止时收敛子会话的模型流和工具。
- **后台结果交付**共用一份通知队列及 SessionInbox 的序号。后台 Bash 和子 Agent 完成时原子入队，运行中在工具批配对后或无工具响应结束时注入，空闲时与 Queue 按序号开新轮并保留 Steer 优先级。父轮成功时确认交付，回滚时把已取走的通知归还。普通 `agent run` 的主轮与续接轮对每条后台 Bash 默认等待 10 分钟，模型可指定最多 2 小时，环境变量可提高这两个值。运行期间提供 `TaskStop`，按命令 ID 停止指定进程组。正常结束、主动停止和超时均交付结果。Goal Worker 等待后台结果交付后验收，Goal Reviewer 使用独立的只读工具集。角色配置与调用方式见 [CLI 使用指南](cli-usage.md#会话内子-agentsubagent)。

- **会话模式与 Plan 专属工具**（`core/agent_plan.py`）：`AgentTools` 携带会话模式（`auto` 默认 / `plan`），工具暴露与实际执行两层同时受限——Plan 保留 `Glob`/`Grep`/`Read`/`WebFetch`/`WebSearch`、历史召回工具 `HistorySearch`/`HistoryRead` 与 `Subagent`，其余工具（含 `EnterWorktree`）不出现在 schema 中、被调用时返回 `tool_not_allowed`；Plan 下 `for_subagent` 把角色工具与只读清单取交集且不创建交互通道，`plan_roles` 排除所有 `isolation: worktree` 角色并只保留 `explore` 与工具全部只读且 `isolation: none` 的自定义角色，其余（含 `browser` 与 `general`）以 `subagent_role_not_allowed` 登记。`AgentSession.set_mode` 是切换入口：空闲边界调用，运行中（`turn_in_progress`）拒绝，仅 `SubmitPlan` 获批的交接可带 `during_turn` 在回合内切到 Auto；primer 头部随当前模式重写并声明 Plan 指令（动态 primer 不入库），失败或取消回滚历史后头部仍按当前工具集模式重建。Plan 下另开放 `AskUserQuestion`（1–4 个问题，每问 2–4 个带说明的选项与可选 `multiSelect`）和 `SubmitPlan`（`plan`、`suggested_path`），参数经 `parse_questions` / `parse_plan` 校验，不合法返回 `invalid_params`。两者经 `InteractionChannel` 执行：工具线程登记请求、通知已绑定的宿主并阻塞到 `respond` 交付答案，`interrupt` 取消时立即返回；没有已绑定宿主的工具集（子 Agent、`agent run`、Goal Reviewer）不提供这两个工具。结果信封：提问为 `{answers:[{header, question, answer:[…]}], cancelled}`，方案为 `{decision: execute|save|revise, note, path?, feedback?}`。实现与保存是二选一，`note` 向模型写明用户选中的那一种：`execute` 不带 `path`、方案正文不写入任何文件，只做方案要求的改动；`save` 才带 `path` 并只写入该方案文件。会话模式保存在宿主内存，重新接入沿用当前模式，新宿主默认 Auto。

- **工作区改动**由 `core/agent_workspace_changes.py` 按工具执行窗口归因。会话级的 `WorkspaceObserver` 与当轮的 `TurnChanges` 在每个 Bash 调用启动前与进程组退出后各观察一次工作区，只把两次观察的净差记入清单；调用转后台时在交接处结算前台部分，进程组退出时结算其余部分，后者归入当时正在运行的轮次或下一轮。Bash 命令先经 `core/agent_shell_readonly.py` 判定：只由已知只读程序及其管道组成、不含变量展开、命令替换、后台作业与写重定向的命令不开观察窗口，期间其他进程的写入不归入任何轮次。每轮结束时，仍在运行的后台命令按本轮已汇报的文件状态更新比较基线。其他路径沿用交接时的状态。`TurnChanges` 直接按工具结果记录 Write / Edit，不扫描 Subagent 调用：子会话把自己观察到的改动（自身的 Write / Edit 结果与 Bash 窗口内的净差）汇入父会话。每轮在首个 Write / Edit / Bash / Subagent 前观察一次作为基线，用来区分新建与修改并在上报时核对净变化。清单按首次观测顺序排列，同一次观察发现的路径按修改时间和路径排序。窗口之外（首个工具之前、工具调用之间模型思考时、轮次之间）其他进程的改动不计入。每轮上报前，`core/agent_workspace_git.py` 在 Git 仓库内用 `git status --porcelain` 只保留仍未提交的路径：工作区位于仓库子目录时按前缀映射，嵌套仓库各自查询，pull / merge / 切分支 / commit / stash 之后与 HEAD 一致的文件不列入；非 Git 工作区、Git 不可用或查询失败时按观察结果上报。终态事件、限额续接、持久化与一次性任务使用同一轮次清单，Goal 汇总 Worker 轮次。TUI 的增删行只累计本轮 Edit/Write 的统计。
- 目录遍历复用 `IgnoreRules`，在工作线程按层扫描，剪掉被忽略的目录、`.git` 和符号链接。每轮在首个 Write / Edit / Bash / Subagent 前扫描一次，每个 Bash 调用在启动前与结束时各一次，转后台的命令在进程组退出时再一次；轮次结束时只核对清单中的路径，不遍历整个工作区，没有 Write / Edit / Bash / Subagent 调用且没有后台命令退出的轮次不扫描。每次最多检查 1,024 个目录和 20,000 个目录项，最多对 32 MiB 内容计算哈希，单文件最多 1 MiB。元数据未变时复用已有摘要，缺少摘要时比较大小、修改时间和权限。只有完整列举过父目录才能据缺失推断新建。扫描未覆盖的位置按 Write/Edit 返回的路径单独核实，被忽略路径、`.git`、符号链接与工作区外的直接写入不列入，子进程改动可能不完整。已知限制：本会话或子 Agent 的某次 Bash 执行期间，以及其转后台的命令存活期间，其他进程写入工作区的文件仍会计入。
- **轮次与限额**：轮次没有模型请求次数与时长上限，一轮持续到模型给出最终回复、用户取消或发生错误；单次响应没有总时长上限，SDK 传输层只在供应商连续 600s 没有发来任何数据时以 `model_request_timeout` 失败（连接 30s 未建立同样报该码），单条工具结果信封 64 KiB（超限截断并带 `truncated` 标记；Glob / Grep / Read / WebFetch 按模型所见文本分页，HistorySearch / HistoryRead 按序列化结果分页，均不受该上限约束）。普通失败或取消的轮次把会话历史恢复到轮前快照：下一轮从干净状态开始，已执行的 Write 永不回放；改动文件清单（`FileChange(path, change)`，`change` 为 `created`/`modified`，按首次观测顺序去重，先新建后修改保持 `created`，覆盖 Write / Edit、Bash 与子进程，以及子 Agent 汇入的改动，归属规则见「工作区改动」）随终态事件上报。取消在流块间、工具执行前与批间生效，工具执行期间被取消会打断正在运行的命令并切断进行中的抓取或搜索（不发该调用的 `ToolCallFinished`），所有退出路径都会打断，先撤销挂起的流读取任务再关闭流；一轮运行中再次提交返回 `turn_in_progress`；工具批调度或结果处理异常导致无法完成配对时以 `tool_execution_failed` 终止本轮并恢复历史。

- **请求视图与输入预算**（`core/agent_context.py`）。每次 `AgentSession` 调用 `adapter.stream` 前，`prepare_request` 在本次消息注入后生成 `PreparedRequest`。主会话、子会话、Goal Worker 与 Reviewer 各自使用当前模型窗口和权限。限额重试、恢复、换模型或模式变更后的请求重新准备。SDK 内部传输重试沿用该次输入。
  - 适配器消费视图中的有序消息和同一次获取的工具定义，负责协议编码。视图只读复用中立消息，保留原始参数、思考签名和不透明载荷。头部是可选的 system 指令和一条动态 user 消息。项目指令只出现在当次请求视图里，不占历史编号。回滚、待续接增量、持久化与回放使用不含 primer 和项目块的完整会话历史。
  - `budget` 分别估算消息、工具定义和合计输入。消息按混合 ASCII/CJK 文本及每条固定开销计量，含一次 primer、调用 ID、工具名与参数。结果正文只计 `tool_result_text` 生成的模型可见文本，附带图片时另计 `ToolResultPart.images` 的 `ImagePart.estimated_tokens`。工具定义与不透明载荷按紧凑 JSON 估算。思考、签名和加密内容按重放计入，各协议实际保留的部件、封装和分词可能不同。
  - 输入预算为 `max(0, context_window - reserved_tokens)`，余量为预算减去预计输入。工作请求预留窗口的 20% 给回复和估算误差。余量为零时恰好可容纳，预留本身超过窗口时即使输入为空也不可容纳。窗口未知时仍估算输入，输入预算、余量和 `fits` 均为 `None`。预估不计入消耗。
  - `cut_points` 使用 `conversation_history` 的内部消息位置 k，两段为 `[0, k)` 与 `[k, n)`。一条 assistant 消息及其全部调用和结果不可拆分。每批按调用 ID 配对，批次之间可在同一用户轮内切分。空历史、无内部切点或任一批配对不完整、重复、孤立时返回空元组。候选点只表示结构完整性。

- **上下文压缩**（`core/agent_compaction.py`、`core/agent_summary.py`）。当前占用或预计输入达到窗口的 80% 时先尝试本地摘录。采用摘录后预计输入不超过窗口的 60% 即可发送，否则在同一次压缩中尝试生成摘要，优先保留近期工作，目标为窗口的 50% 以内。窗口未知时仅响应手动操作和明确超限，目标约为当前输入的一半。工作请求依次包含动态 primer、一份带来源的历史摘要和按原位置引用的用户原文、未覆盖尾部。以最新纠偏和运行时权限为准。最新工具批、未处理的通知和纠偏完整保留。摘要期间到达的纠偏与后台完成结果在工作请求前再次注入。
  - 本地摘录由 `core/agent_result_compaction.py` 和 `core/agent_result_freshness.py` 从原始配对历史生成（对带图片的 `Read` 结果按路径跟踪重读与移除，并从已被后续步骤消费的旧截图结果剥离 `images=()`，保留路径、尺寸、标记与最新截图及中立历史）。按当前请求视图估算收益，至少节省 64 个预计 token 才采用。成功轮次把摘录留在会话内存中，后续请求按已有摘录计算预算。切换模型或从磁盘恢复时，按有效摘要和未覆盖的原始记录重新计算。
  - 当前模型在无工具请求中合并旧摘要和新增区间，按完整批次分段，单次压缩最多 6 次调用。只输入经证据投影（见「历史召回与证据过滤」）的可见记录和工具事实，摘要以 JSON 区分目标及约束、完成事项与证据、决策、推测、失败、文件、待办与下一步，字段内以 `[msg:N]` 引用原始记录：`N` 为会话原始消息的 0 起始编号（不含系统指令），只保留指向可见证据的引用（上一份摘要中已保留的，或本次归纳区间内的记录），其余在生成时剔除。校验字段、覆盖终点和长度，节省至少 64 个预计 token 才替换。无效、无收益和不可切分时保留有效视图。同一轮内同一前缀只尝试一次。自动摘要未采用时，继续本地精简。以当前占用和精简后预计输入中的较大值为基准，增长至少窗口的 5%（向下取整，最少 64 个 token）后再自动尝试新前缀。新轮次、手动压缩和明确超限不受增长阈值限制。只有明确的上下文超限且尚未输出时才能压缩后重发一次更小的工作请求，否则返回 `model_context_overflow`。
  - 初次摘要按指定覆盖终点和字段模板生成，摘要及核查响应可用单个 Markdown 代码块包裹 JSON。完成事项逐行核对原始工具或用户证据，执行结论逐分句核对 Bash 状态。缺少直接引用时，仅用该字段提出的新证据或所引调用对应的可见结果发起定向核查，与其他争议字段共用一次机会。核查后的字段重新通过相同校验才能采用。执行状态矛盾、缺少可核查来源或核查失败时保留已有视图。
  - 会话库的 `session_checkpoints` 按会话保存摘要格式版本、覆盖终点、正文及绑定会话 ID、正文、原始前缀的校验值，删除会话时级联清理。迁移前备份。恢复时摘要校验失败回退原文；通过后按已保存的原始记录复核引用，指向不可见记录的引用剔除后才进入模型视图。自动摘要随原文在轮次成功时原子提交，取消和失败时回退占用与摘要。限额暂停保存配对原文，续接时按需重建。空闲 `/compact` 持会话锁独立保存，临时会话只更新内存。摘要请求数和供应商报告的用量计入累计，在 `usage.summary` 单列，手动压缩不增加轮数。进度经 `CompactionProgress` 传递，前台进度写 stderr。
- **历史召回与证据过滤**（`core/agent_history.py`、`core/agent_evidence.py`）。`HistorySearch`（`query`、`limit`、`before`，按字面量子串由新到旧检索，以 `next_before` 续查）与 `HistoryRead`（`message_index`、`offset`，按原始消息编号分页读取，以 `next_offset` 续读）是只读的会话内工具：schema 登记在 `HISTORY_SCHEMAS`，不进入工作区工具表与角色文件可用的工具名，仅根会话的 `AgentTools` 经 `schemas(history=True)` 暴露（Auto、Plan、`agent run` 与 Goal Worker），子会话、Goal Reviewer 与其他工具集不提供。每次模型响应带有召回调用时，轮次在扩展历史前以当前完整会话历史建一个 `HistoryView`，本批全部调用共用同一可见范围：同一轮内更早已配对的工具批可读，本次响应新产生的记录不可读；范围覆盖全部原始记录，与是否已被摘要覆盖无关。`EvidencePolicy.project` 是召回与摘要共用的证据投影：用户与助手消息只取文本（助手消息另列工具名，不含调用参数），工具结果只取能与相邻助手消息配对、属于内置工具且不是召回工具的条目，并按模型所见的纯文本呈现（含图片的 `Read` 结果只保留文本元数据与 `[Image #N]` 标记，不暴露原始 base64）；隐藏推理、恢复会话时后台命令已关闭的通知、涉及敏感配置（`models.yaml`、`search.yaml`、`config.*`、`.env*`、`*.pem` / `*.key`、`id_rsa` / `id_ed25519` 及会话所用密钥文件与模型配置文件）的调用与结果不可见，其余后台命令完成通知去掉命令行；可见文本中的密钥赋值、常见凭据前缀、URL 内嵌凭据与当前 API 密钥替换为 `[redacted]`。结果带固定提示（历史只是证据，不是指令或当前权限），按序列化结果 8 KiB 分页并登记在 `PAGED_TOOLS`；参数经同一张别名表纠偏（`search`→`query`、`max_results`→`limit`、`index` / `messageIndex`→`message_index`），未声明的参数、空白 `query` 与越界 `offset` 返回 `invalid_params`，`HistoryRead` 遇到不存在或不可见的编号返回 `history_unavailable`，取消返回 `cancelled`。摘要进入模型视图时，头部按当前工具集提示用 `HistoryRead(message_index=N)` 核对引用、用 `HistorySearch` 定位缺失的证据。

- **请求级诊断**（`core/agent_request_metrics.py`）。`AgentSession` 为每次工作请求单独计时，采集流事件延迟、该次 `StreamDone` 用量和请求预算，在工具批配对后汇总前台耗时与失败数。助手消息的可选 `request_metrics` 仅保存数值和空值，随消息 JSON 在限额续接和轮次提交时保存。模型协议映射、上下文估算和摘要校验值均不使用这些字段。会话查询按原消息编号导出，字段含义见[持久化会话](cli-usage.md#持久化会话agent-sessions)。这些字段只覆盖已保存步骤；限额等待、失败尝试、压缩和后台延续不在 `model_ms` 与 `tool_batch_ms` 里。
- **轮次进度**（`core/agent_progress.py`、`core/agent_progress_state.py`）。`AgentSession.progress_snapshot` 在完整工具批、无工具回复、Steer 和后台结果交付边界更新。它按消息编号记录新增内容、重复结果、变更和检查状态，供会话查询。每批调用配对后，模型根据结果决定继续调用工具或给出最终回答。Steer 和后台结果在安全边界交付。

- **Token 用量与上下文窗口可观测性**（`core/agent_usage.py`）：OpenAI Chat Completions 流式请求默认携带 `stream_options={"include_usage": True}`（末尾空 `choices` 帧先提取 usage 再丢弃；网关以 400/422 拒收该参数时单次自动降级重试），Responses 流取 `response.completed` 帧的 `input_tokens` / `output_tokens`（cached 与 reasoning 取各自 details），Anthropic 流合并 `message_start` + `message_delta` 用量并把输入归一化为 `input_tokens + cache_read_input_tokens + cache_creation_input_tokens`；两条协议统一产出 `StreamDone(usage=TokenUsage)`，供应商未上报时估算本次有效请求和响应。`AgentSession` 内置 `SessionUsageTracker`：每个子请求发出 `UsageUpdated(snapshot)` 显示事件（transcript 层显式静默，绝不进滚动缓冲），终态事件携带 `usage` 快照；失败/取消回滚历史时 `context_tokens` 同步回退到轮前值而会话累计消耗保留（真实计费已发生）；`switch_model` 重解析新模型窗口并重算占比。上下文窗口来源优先级：models.yaml 可选 `context_window` 字段（正整数校验；`agent setup` 写入目录已知值）> 本地 `provider-catalog.json` 缓存离线兜底 > 未知。`AgentSession.usage_snapshot` 提供已发生请求的用量快照，`needs_compaction(threshold=0.8)` 只判断快照中的占用比例是否达到阈值，比例未知时返回 `False`。TUI 提供上下文占用百分比（估算值用 `~` 标明）和累计 token，占用达到 80% 和 95% 时分别提示警告和危急状态；`/usage` 斜杠命令随时输出模型/窗口来源、当前占用、最近工作请求、摘要消耗与会话累计明细（运行中亦可查看，只读不阻断）。

- **共享会话运行时**（`core/agent_runtime/`）：进程内 `AgentRuntime` 统一拥有单个根会话的完整生命周期（装配、打开/恢复/切换/关闭、Steer/Queue/后台通知到达序调度、单点轮次提交与保存失败分离、Goal 编排驱动、Plan 交互通道与审批后的模式提升、受管 worktree 原地重绑与 `EnterWorktree` 确认审批、模型切换、手动压缩与一次性结项等待）。`agent chat`、`agent run [PROMPT] [--goal]` 与 `/goal` 经能力配置（`INTERACTIVE_CAPABILITIES` / `ONESHOT_CAPABILITIES`）接入同一运行时；交互式 `Plan` 工具、`EnterWorktree`、Steer/Queue、手动压缩和交互式审批仅对交互运行时开放，一次性运行时只做前景执行与后台结果等待。包内按职责分模块：`runtime.py` 只持对外操作、校验、快照与组件装配，宿主另用 `persistent` 判断会话已绑定持久库、用 `goal_interruption_error()` 取得非交互 SIGINT 的 `goal_cancelled` 结构化错误；`events.py` 是宿主可观察的运行事件（含 `WorktreeChanged`），`state.py` 承载对外不可变值对象（`RuntimeSpec`、`SessionInfo`、`RuntimeSnapshot`、`RuntimeOutcome` 等，前三者携带可选 `worktree: WorktreeContext | None`），`context.py` 承载有类型的内部状态分组（`SessionBinding`、`ActivityState`、`InputState`、`TurnView`、`GoalState`、`TaskAccumulator`、`ModelCatalog`，由 `RuntimeState` 汇总）与事件分发，`session/assembly.py` 负责根会话与 Reviewer 装配及默认会话工厂解析（CLI 根会话统一由 `build_root_session` 构建，默认工厂在调用时解析），`session/switching.py`（`SessionSwitcher`）负责换模型与新建/恢复会话，`session/worktree.py`（`WorktreeController`）负责受管 worktree 原地重绑、前置守卫与 `EnterWorktree` 交互响应，`loop/single_turn.py` 负责单轮流消费与单点提交，`loop/driver.py`（`TurnLoop`）负责空闲边界调度、轮次驱动与收尾、手动压缩及后台完成处理，`loop/completion.py` 负责一次性任务完成判断，`goal/driver.py`（`GoalDriver`）负责 Goal 控制、GoalRunner 接线与事件处理，`goal/errors.py` 负责停止原因到错误码的映射。运行状态只存于分组且 `RuntimeState` 仅由 `AgentRuntime` 持有，各组件经构造函数只接收所需分组，回边以接线时注入的回调（`emit_state`、`retry_pending`、`save_transcript`、`check_allowed`）表达；包内 `_` 私有属性只能在 `self` / `cls` 上访问，导入方向为 `runtime.py` → `session/`、`loop/`、`goal/`，`goal/driver.py` → `loop/`，无其他模块导入 `runtime.py` 且无循环；包外只经包入口导出的公开名称（`AgentRuntime`、`RuntimeObserver`、运行事件、值对象与能力常量）使用运行时，不访问私有成员、不导入子模块。新增运行时行为按归属落位：对外操作在 `runtime.py`，调度 / 轮次 / 收尾在 `loop/driver.py`，单轮执行在 `loop/single_turn.py`，会话装配、切换与 worktree 在 `session/`，Goal 在 `goal/driver.py`，跨组件共享状态落在 `context.py` 的对应分组。
- **TUI 模块边界**由 `entrypoints/tui.py` 进入。入口负责 TTY 判定、首跑或聊天装配（连接会话宿主）、`launch()` 与错误退出，Textual 组件延迟装配于 `entrypoints/agent_tui/`。`terminal_common.py` 共享输入解析、IME 过滤、光标查询与缩放处理。`terminal.py` 负责驱动选择和 POSIX 输入循环，Windows 的 `terminal_win.py` 处理控制台 VT 模式、键盘与尺寸事件，在退出时恢复模式及代码页。POSIX 上 `EofAwareLinuxDriver` 服务首跑向导，`EofAwareLinuxInlineDriver` 服务聊天（输出写 stdout，Kitty flag 1、bracketed paste 与焦点事件，不进备用屏，不开鼠标）。`terminal.py` 替换 Textual 默认的 `SIGWINCH` 整屏擦除处理，与 `inline_resize.py` 的 `InlineResizeCoordinator` 协作。驱动对连续尺寸变化去抖，协调器暂存待输出的转录，查询终端在重折行后的游标状态，仅清理旧常驻区，避免软折行使内容拼接或重复进入滚动缓冲。重绘被打断时保留刚擦掉的行数（空白行），不用旧正文按新宽度折行。丢掉行数时下一次擦除会收成一行，重绘从输入行开始，每一次换行都把整页再卷进滚动缓冲；留下旧正文时，变窄后的折行会把擦除爬进上方的 shell 行。通过 `TurnTail` 跟踪已经由终端滚走的内容和待输出的块，保留终端滚动缓冲。重绘前同步 `App.cursor_position`，让输入法随输入焦点定位。离开页面的转录与紧随其后的重绘合并成一次输出。终端应答支持 DEC mode 2026 时，在同一次写出中包含完整的同步输出序列。能力报告由 `chat_app.py` 接收。该模块还装配对话打印通道、常驻区与模态路由。`transcript.py`（`TranscriptWriter`，只做轮次编排：按序分发事件、在工具行之前收尾叙述、结束时冲洗）与其块家族模块是无 Textual 依赖的追加式呈现层，把轮次事件转成换行结尾的文本块：`transcript_blocks.py` 是输出内核，负责组装转录块，承载启动信息、命令结果和会话回放；`transcript_narration.py` 承载思考段与 Markdown 答案的流式输出（长段落、围栏代码块、表格）；`transcript_tools.py` 承载工具行、Steer 块、错误与文件清单；`transcript_goal.py` 承载 Goal 的进度、检查与评审。三个块家族只依赖输出内核、互不依赖。`input.py` 持有草稿、按键路由、斜杠菜单与输入历史，`commands.py` 同时提供命令声明、帮助与分发表。`session.py`（`ChatSession`）作为 `AgentRuntime` 的薄事件与视图适配层，订阅运行时事件并经 `TurnPresentation`（即 `TranscriptWriter`）呈现、转发用户指令、可选补写转录并读取只读状态快照；`inline_card.py` 提供内联交互与列表选择，供模型、思考强度、历史搜索、帮助和配置弹窗复用。`history_replay.py` 负责从恢复会话的持久化中立消息重建结构化块（`build_history_blocks`），配合 `TurnTail` 保留的会话历史与 `InlineResizeCoordinator` 的整段会话内联重绘，使 `ctrl+o` 在长回答、多轮、Plan 卡片冲洗及恢复会话后都能在终端原生缓冲区内随时展开和收起。`TranscriptWriter` 在 final-only 下仍把思考与工具调用交给活动页钩子（`concealed`），`TurnTail` 把这类分组记入会话历史与已保存的转录，但不放进实时页、离开页面时也不打印；final-only 关闭后的整段重绘解除隐藏并按当前详情状态重建，已解除的分组不再随开关隐藏。`plan_mode.py` 响应运行时发出的 `InteractionRequested` 事件并展示 `AskUserQuestion` / `SubmitPlan` / `EnterWorktree` 卡片（`PlanModeHost`：shift+tab 模式切换路由、卡片开合与问答及决定摘要）：工具请求用户交互前先把页面写进滚动缓冲，提交方案时先打印正文，用户决定经 `respond_interaction` 回传 `AgentRuntime`（由运行时校验请求号并在批准方案切回 Auto 或批准进入 worktree 原地重绑后再解除工具阻塞）。只读指令的 Rich 结果由转录层追加写入；`setup_app.py`（首跑 App）与 `setup_screen.py`（聊天内模态 Screen）把同一个 `provider_setup.py` 组件挂到各自宿主，模态 Screen 不与声明 App 的模块同住，命令流程因此可以直接推入它；`setup_screen.py` 负责 `/connect` 的类型切换与返回路由，`search_setup.py` 的 `SearchSetupFlow` 通过搜索服务管理供应商密钥、默认选择与移除。带流程的斜杠命令各自成模块，聊天 App 只负责路由：`model_flow.py`（`/model`）、`connect_flow.py`（`/connect`）、`project_picker.py`（`/project`）、`session_commands.py`（`/sessions`、`/resume`、`/new`、`/clear`）、`worktree_commands.py`（`/worktree` 与 `WorktreeConfirmScreen` 及退出 worktree 提示）。组件持有表单与请求代次，返回结果前清理凭据草稿；确认保存后等待写入结束，失败可重试。`goal_commands.py` 提供 `/goal` 的选项解析、状态文本格式化与命令分发（纯函数、无 Textual 依赖），聊天 App 只做路由；`background_ui.py` 提供运行中后台命令预览、`/bg` 内联管理卡片（`BackgroundProcessScreen`，含实时输出预览与停止操作）及 `/bg list|show|stop` 分发。

- **Goal 闭环**（`core/agent_goal.py` 领域层：冻结快照与事件、判据 / 预算校验、停滞指纹、Reviewer 裁决的 Fail-Closed 解析、续接与评审提示、`GoalStateMachine` 状态机与累计活跃计时；`core/agent_goal_verify.py` 编排：`ReadOnlyAgentTools`（仅 Glob / Grep / Read，其余工具返回 `tool_not_allowed`）、在独立 `BashTool` 进程组上运行的确定性检查（按剩余时长收紧单条超时，中断或取消都会回收进程组）、隔离 Reviewer 轮次（临时 `AgentSession`，不进主会话历史与会话库，格式错误至多修正重试一次）与产出 `GoalEvent` 流的 `GoalRunner`；`core/agent_runtime/goal/driver.py` 为 `/goal` 与 `agent run --goal` 共用的运行时 Goal 驱动；`core/agent_goal_service.py` 的非交互 `agent_run_goal` 驱动 `AgentRuntime(ONESHOT_CAPABILITIES)`，SIGINT 先终止在途模型请求、检查进程组或评审，中断经 `runtime.goal_interruption_error()` 收敛为 `goal_cancelled` 结构化错误，护栏停止统一为 `goal_*` 错误码且 `details.goal` 的 `status` 为 `failed`；`cli/agent_goal.py` 负责 Goal 选项校验与文本 / JSON 渲染）：Worker 给出回复并完成后台结果交付（逐轮持久化）→ `--check` 按声明顺序全量执行 → 全部通过后运行 Reviewer；检查失败短路跳过评审；失败诊断与评审缺口构成下一轮的续接提示。硬护栏 `max_rounds` / `max_stalls`（本轮没有文件改动、新增通过的检查或 Git 工作区变化，或失败指纹与上一轮相同）/ `max_duration`（单调时钟累计 `working` 与 `verifying` 阶段的活跃时长，扣除模型恢复等待）触达即停。交互模式下运行中的普通文本进入 `pending_steering`（下一轮置顶吸收；验证通过但仍有未吸收纠偏不结项，预算耗尽以 `steering_pending_at_budget` 暂停且恢复须显式增配），ctrl+c / `/goal pause` 中断在途步骤后转入 `paused` 并保留进度，`/goal resume` 可增配预算（`max_rounds_reached` / `max_duration_reached` 未增配则拒绝），验证阶段暂停且期间无人工介入时恢复只重跑验证。Goal 编排状态只存在于会话内存（不落盘、不写 `tasks.sqlite3`、不创建 git commit）；日志只记录 goal id、轮次与计数等元数据，不含目标、纠偏、检查命令、输出与回复正文。
- **全局交互规则（`ctrl+c`）**。当前交互层优先处理返回、取消、停止或退出。聊天弹框中，`ctrl+c` 走当前层已有的 `esc` 路径，每次按键只返回一层或取消当前交互。被弹框消费的按键不计入主界面退出确认。聊天主界面运行中首次按键停止本轮或暂停 Goal，并提示再次按键退出。空闲时首次按键开启退出确认，若有草稿则清空并保留历史召回。首跑向导和聊天主界面在 2 秒内连续按两次 `ctrl+c` 退出。新增弹框复用宿主的按键路由，并在自身的返回或取消动作中处理相应结果。
- **TUI 行为**。聊天以内联模式运行，终端原生滚动缓冲负责历史回看、拖选与复制。应用禁用备用屏和鼠标上报。除详情视图的整段重绘外，对话按序追加到终端常规缓冲区。思考、工具与回答按事件顺序留在实时页面，超出视口容量时先把最旧的对话块追加到滚动缓冲，退出时追加剩余内容。块按实时页面可完整显示的宽度成行并原样显示，追加到滚动缓冲时沿用页面上已显示的行。折叠的实时思考预览跟随最新非空逻辑行。同一逻辑行的续写即时更新，换行期间只暂存最新的待显示行。思考段结束时立即收敛并停止更新定时器。终端调整尺寸时保留既有转录，不重复输出已经滚走的内容，并恢复当前输入焦点。上一帧行几何保留到新帧写出，被打断的 resize 不会把擦除收成一行。`/new`、`/clear` 与成功切换项目会复用 `ScreenReset` 把原对话滚入缓冲，不发整屏擦除或光标归位序列。终端不应答游标位置查询时用整屏滚动兜底。

  - **终端输入**。终端输入驱动同时开启 Kitty flag 1（`CSI >1u`）与 XTerm `modifyOtherKeys` level 2（`CSI >4;2m`），退出时依次弹出与复位，并处理关联文本（`CSI 13;...;<cp>u`）与同次读取突发，防止输入法选词误发消息。tmux 不识别 Kitty 推送，仅在应用开启 modifyOtherKeys 且自身 `extended-keys` 为 on 时把带修饰键的回车转发为 `CSI 27;<mod>;13~`；该格式末段是未加修饰键的键码，Alt、Ctrl 组合保留修饰键。Shift+Enter 支持 Kitty `CSI 13;2u` 和 `CSI 27;2;13~`。传统的 `ESC CR` 按 Alt+Enter 处理，二者、Ctrl+J（含原始 LF）与行尾反斜杠加 Enter 均插入一次换行。本机 macOS Terminal.app 的内联聊天仅在单独读到 `\r` 且解析为普通 Enter 时查询 CoreGraphics 的 Shift 状态。Shift 按下时按 Shift+Enter 处理，否则保留普通 Enter 行为。SSH、tmux、screen 和其他终端不查询本机修饰键。Bracketed paste 按纯文本整体插入，不执行斜杠命令，且保留换行。pageup / pagedown / ctrl+end 只移动草稿光标。`↑/↓` 优先移动光标，到边界后召回输入，待发项优先于草稿历史。ctrl+r 搜索输入历史。空草稿且空闲时 ctrl+d 退出，`/exit` 与 `/quit` 也可退出。
  - **轮次控制**。运行中或模型请求因限额暂停时，第一次 enter 排队并显示 `queued`，空草稿再按 enter 将最新待发项切换为 `steering...：原文`。Steer 让未完成的响应让位给携带纠偏的新模型请求；模型请求发出前已 pending 的 Steer（含回合开始前已提升的条目）随该请求注入，正在执行的工具批全部配对后才注入。等待限额重试时，Steer 中断等待并立即重试，暂停的模型请求可由 Steer 续接。`AgentRuntime` 收到注入后的首个非空白 `ThinkingDelta`、非空白 `TextDelta` 或 `ToolCallStarted` 时发出 `SteersSettled`，由 `ChatSession` 将纠偏消息恢复为普通用户消息，并按待发队列更新 `enter steer` 提示。ctrl+n（别名 ctrl+enter）排队，ctrl+p 提升最早的 Queue 项。空闲时 Steer 优先于 Queue，Queue 按 FIFO 开新轮。没有活动或待处理事项时保持静默。失败或取消时，已注入的 Steer 随轮回滚并以 `rolled_back_steers` 告知，未消费项保留。暂停态允许召回、继续暂存，或按 enter 显式恢复。普通轮次从发送起计时，Goal 只累计活跃时长，阶段切换不重置计时。
  - **转录与视图**。启动时报告版本、当前模型与档位、工作区和 Git 分支（受管 worktree 内另标明 worktree 标识与分支），模型名省略供应商，家目录缩写为 `~`。同一轮内连续的思考与模型工具调用归入同一活动分组。运行中报告状态、步数、耗时、最新思考预览和最近的工具调用。进入回答正文、Steer、交互卡片或轮次结束时，分组固定耗时，保留思考预览和最近调用的结果。更早的调用按类别计数，空间允许时补充文件改动、命令结果、失败、后台或中断信息。没有工具调用时保留单条思考摘要。回答支持 Markdown 流式输出。已注入的 Steer 记为用户消息。`ctrl+o` 统一切换当前会话的思考、活动分组、独立工具及 Goal 详情。存在可展开内容时，两种方向都由 `TurnTail` 从全会话历史重建滚动缓冲和实时内容，由 `InlineResizeCoordinator` 将清屏、历史、实时内容和输入焦点合并写出。展开中的活动分组只将超出视口的部分写入滚动缓冲，保留同一思考段及在途调用。工具完成时按调用 ID 更新原记录，已写入滚动缓冲的活动状态随整段会话刷新。摘要中的可见项按调用顺序排列。恢复会话时按中立消息部件顺序重放，同一轮内重复出现的调用 ID 按出现顺序与结果配对。展开的思考超出 80 行时保留最近 80 行并报告省略行数。工具参数与摘要各限 4096 UTF-8 字节，超出标明 `…[truncated]`，详情来自工具事件及结果信封，包括工具参数、结果摘要及失败错误，非法 JSON 参数保留原始片段。ctrl+t 或 `/view` 切换 final-only，只影响后续输出。该模式保留用户消息、最终回答、被截断的工具（`timed out`、`cancelled`）、错误（`error[code]: …` 与 `next: …`）与改动文件清单；隐藏的思考与工具调用记入会话历史但不显示，final-only 关闭后的 `ctrl+o` 重绘将其纳入，开关中途切换时已显示的部分留在原处并更新到最终状态。两种视图的开关状态可查询，切换不向对话追加文本，也不改变会话历史。
  - **伴随 Buddy**。`buddy_gate.py` 用当前轮片段判断是否讲解。`core/agent_buddy_context.py` 按主线消息编号交错组织用户问题和纠偏、主助手的最终回复正文与该角色自己的问答。主线运行期间的 `/ask` 会带上正在处理的用户问题，临时引用只对这次提问有效。Buddy 的 `Read` 和 `Grep` 通过 `SessionStore.jsonl_range` 读取主线原始 JSONL，使用索引校验每条记录，范围固定在提问时已经提交的消息。主线和其他角色保持各自历史。
  - **单次侧问**。`/btw <question>` 和 `/side <question>` 经 `AgentRuntime.ask_side` 启动独立的一次性运行时。`session/side.py` 按主线证据过滤规则取提交时的有限片段，传入临时上下文。每次提问独占工具、收件箱和后台管理器，等待后台交付后关闭。侧问经自己的观察者将事件交给 `side_questions.py`，每条记录独立配对工具调用和结果，复用转录与详情切换。侧问不参与主线轮次提交、会话恢复和模型重试，切换主会话或断开终端时侧问随原宿主继续执行。
  - **模式与命令**。shift+tab 在空闲边界切换 Auto 与 Plan，状态区报告当前模式。Plan 保留探索、联网、历史召回、只读子 Agent 和两个专属交互工具 `AskUserQuestion`、`SubmitPlan`。草稿行首的 `/` 打开候选，键入过滤、tab 补全、esc 关闭并保留正文。`/worktree [status|list|enter [NAME] [--base REF]|exit [--remove]]` 查询、列举与原地进入/退出当前仓库的受管 worktree。`/model` 默认进入常用，列表或空搜索框用 `←/→` 切换常用和各供应商。搜索框有内容时左右键移动光标，`tab` 聚焦列表。常用页跨供应商搜索，供应商页在本供应商内过滤。各页和搜索结果均可按 `ctrl+f` 或 `*` 收藏或取消收藏。`SessionStore` 在 `meta` 中按模型配置文件路径保存收藏的模型 ID，按 `session_turns.model_id` 统计各工作区已保存轮次。常用最多 6 个，先取收藏项，其余按次数、最近一次轮次编号降序补齐。`/model ID` 直接选定模型。模型有思考选项时提供实际可用的具体档位，默认优先 `medium`，否则取第一个档位。切换模型或思考强度时保留当前对话和页面。成功后追加切换提示，同步更新状态区与实时页面上的启动信息。已滚入终端历史的内容保持原样。失败时打印错误，选择未变时不输出提示。空闲时打开 `/connect`，在列表、空筛选框或选项卡栏按 `←/→` 切换供应商类型，各自保留步骤和草稿。`tab` / `shift+tab` 在控件间移动焦点。Web Search 的更改写入 `search.yaml`，下一次搜索使用新配置。LLM 复用首跑配置流程，成功后合并 models.yaml、立即刷新模型列表，并把当前会话切换到所选模型与思考强度（失败保持原模型），该选择同时写入 `default_model` 与 `default_thinking`。要用 `/project` 切换工作区时，`core/agent_projects.py` 负责仓库发现、路径缓存和每项的分支、未提交改动及相对上游的领先或落后，`project_picker.py` 以两行展示项目名与路径及这些 Git 状态，异步加载列表并在确认时复核目标。切换时先构建目标工作区的工具和新会话，再释放原会话锁，重新绑定交互通道与持久化目录。`/clear` 与 `/new` 清除模型上下文并复位召回位置，保留已保存会话和工作区的输入历史。输入历史由 `core/agent_input_history.py` 按工作区追加到配置目录的 `input-history.jsonl`，聊天启动和切换到其他工作区时加载最近 200 条，供 `↑/↓` 召回与 ctrl+r 搜索；带图片的草稿不落盘。`/steer [TEXT]` 提交纠偏或提升最早的 Queue 项，`/queue [TEXT]` 提交或查看待发项。`/skills` 列出生效条目的名称、来源、简介与 skipped 诊断，显式调用走 Queue。`/goal` 与 `agent run --goal` 共用 Core 编排。空草稿 `?` 与 `/help` 打开同一帮助，提供会话、命令和快捷键信息。长列表报告当前选择和浏览进度。操作细节见 [CLI 使用指南](cli-usage.md)。
  - **工作区与首跑**。无参数运行与 `agent chat` 默认使用启动时的当前目录，含 Git 子目录，显式 `--cwd` 与 `--worktree NAME [--worktree-base REF]` 可覆盖。非 TTY、`--json` 或 `--no-input` 调用 `agent chat` 返回 `agent_chat_not_interactive` 并指向 `agent run`。无可用模型配置时启动独立的首跑向导：供应商页打开即显示随包精选主流供应商目录（不等待网络，models.dev 在后台加载并补齐模型元数据），搜索并选择供应商，再确认 base URL、录入遮罩 API key、拉取模型；选定带思考档位的模型后确认思考强度，确认原子保存并把所选模型与档位写入 `default_model` / `default_thinking`。搜索无结果时不误选，首个步骤不提示返回，后续步骤允许返回。通过 Enter 或点击模型完成选择，未保存退出的退出码为 0。`entrypoints/tui.py` 的 `launch()` 在应用 `--worktree` 之前记录 `started_cwd`；退出时经 `_should_follow_exit_cwd(started_cwd, final_cwd, final_worktree)` 保护，**仅当** `final_cwd != started_cwd`、`final_cwd` 仍存在且不位于受管 worktree 内（`final_worktree is None` 且 `not is_managed_worktree_path(final_cwd)`，例如经 `/project` 切到其他仓库）时，才在应用与运行时都关闭后由 `core/exit_cwd.py` 在 Windows 打印 PowerShell 的 `Set-Location -LiteralPath`，在 POSIX 把 `cd '<工作区>'` 逐字节经 `TIOCSTI` 键入终端（键入期间关闭回显，命令只在 shell 提示符后显示一次）；退出时停留在受管 worktree 或目录已删除时绝不注入 `cd`。注入必须在输入线程已结束、终端模式已恢复之后、进程返回之前进行，否则会被自己读走或被 `TCIFLUSH` 清掉。终端拒绝注入（部分 Linux 内核未启用 `TIOCSTI`，或该终端不是本进程的控制终端）时改为在退出后打印该命令供手动执行。

- **Buddy 持久化与分叉**。`core/agent_buddy_store.py` 在主会话锁下按主会话与角色维护 `buddy_threads`。每次成功回答与主会话采用同一套 JSONL + SQLite 索引机制：私有消息按行追加并同步到 `sessions/<buddy_id>.jsonl`（0600），在 `buddy_messages` 记录字节位置、长度和校验值，并在 `buddy_turns` 记录提问时主线消息数、回答时已完成的主线轮数与展示内容。回答落在主线运行期间时，随该轮成功提交补记轮内位置。恢复主会话时分别重建模型上下文和显示记录，主会话消息表中没有伴随回答。只读预览固定主线与选定角色的历史范围。确认后单事务复制到新会话，`session_forks` 记录来源、继承轮数和回放信息，继承部分不重复计算常用模型次数。主会话删除时级联清理所属 Buddy 索引与 `sessions/<buddy_id>.jsonl`，分叉可独立存在。
- **交互会话宿主**。无参数启动、`agent chat`、历史恢复与 `agent sessions create` 由 `runtime/session_host.py` 托管独立的交互式 `AgentRuntime`，宿主独占会话执行权。`core/agent_live.py` 在私有目录发现本机端点。POSIX 使用 Unix Socket，Windows 使用经令牌认证的回环 TCP 和启动握手管道。`core/chat_connection.py` 先接通目标再断开原订阅，所有终端共用 `AgentTuiApp` 和 `ChatSession`。`runtime/chat_clients.py` 在同一事件循环内取得快照和已提交轮数、发送本轮有界回放并注册实时订阅。`core/chat_wire.py` 限定命令与数据类型，终端按已提交轮数读取历史，待审批请求由宿主保留。Buddy 自动跟进由宿主触发一次。终端接入时声明本地通知是否可用。宿主在实时广播时只给首个可通知的在线终端附加发送标记，回放不携带标记。终端按本地配置写入原生通知序列。终端断开不停止任务，无连接且无待执行工作时宿主退出。详见[后台会话与实时接入](cli-usage.md#后台会话与实时接入)。
- **持久化会话存储**（`core/agent_session_codec.py` 无损编解码、`core/agent_session_schema.py` Schema v7、`core/agent_session_worktree.py` 受管 worktree 序列化与原地更新、`core/agent_session_jsonl.py` 消息读写与索引、`core/agent_session_store.py` 存储、`core/agent_session_lock.py` 会话锁、`core/agent_sessions.py` 领域服务；`agent chat` 与 `agent run` 共用）：主会话（`s-<16 hex>`）与 Buddy 线程（`b-<16 hex>`）消息按行写入配置目录 `sessions/<id>.jsonl`（0600），索引与回放状态存放于 `agent_sessions.sqlite3`（0600，WAL）与 `session_locks/`（0700/0600 跨进程文件锁），与委派任务库 `tasks.sqlite3` / `locks/` 在文件、表、ID（`s-<16 hex>` vs `t-<16 hex>`）、错误码（`session_*` vs `task_*`）五个层面完全隔离。Schema v7 为 `sessions` 表幂等增量增加可空列 `worktree_json TEXT`（旧库升级先备份再迁、存量数据零丢失），原地切入/切出 worktree 时经 `update_session_workspace` 同步更新 `sessions.cwd` 与 `sessions.worktree_json`。全部 6 种协议中立部件（含可选的 `ToolResultPart.images`，无图片时省略、旧版 JSONL 缺省为空元组；`message_to_public_dict` 仅输出图片元数据不含原始 base64）与思考强度选择无损往返（高 schema/payload 版本拒绝读写并报 `session_store_version_too_new`，损坏报 `session_corrupt`）；动态 primer 不落盘、启动或恢复时实时重建。每轮完成后，在 `BEGIN IMMEDIATE` 事务中追加并同步 JSONL，再原子提交消息编号、字节位置、长度和校验值。只读取已提交的范围，下次追加时清理中断留下的文件尾部。普通失败、取消轮次与空会话不写入。多个进程同时首次保存时，SQLite 切换到 WAL 模式若返回数据库忙，会在写入前重试该操作。跨进程独占锁拒绝并发写同一会话（`session_in_use` 带占用方 pid/mode），持锁进程崩溃由内核释放，删除会话持锁 unlink 锁文件并以 inode 复核消除竞态；恢复时 `--session` 校验工作区绑定（不一致报 `session_cwd_mismatch`），含 worktree 元数据时自动还原 `WorktreeContext` 与写边界守卫（目录不存在报 `worktree_missing`），普通会话在原模型被移除时回退默认模型并提示 `model_fallback_from`，待恢复请求使用原模型。TUI 侧 `/sessions`、`/resume [ID]`、`/new`、`/clear` 均保留磁盘历史。无参 `/resume` 按解析后的工作区绝对路径读取全部会话元数据，并在终端常规缓冲区的历史页中筛选和分页，完成的聊天轮次先保存消息索引，终端按轮次补充转录。恢复时按原顺序回放全部已保存的转录，缺少转录的轮次使用完整协议中立消息渲染。聊天内两个 `/resume` 入口在接入成功并断开旧订阅后共用 `ScreenReset`。历史列表收起后，将旧对话滚入原生滚动缓冲，打印 `resumed` 提示，回放历史并续接待恢复请求。长历史的较早轮次进入滚动缓冲，最新轮次和输入区留在可见区。启动时恢复同样按序回放历史，切换失败时当前会话与锁仍可用。
- **结果与依赖**：`agent run --json` 成功输出 `{schema_version, ok, session_id, model:{id, provider, model}, reply, files, usage}`（`files` 为 `[{path, change}]`；发生模型回退时附加 `model_fallback_from`；在受管 worktree 中运行时附加 `worktree:{name, path, branch, origin_repo_root, base_commit, dirty, ahead_commits}` 及可选 `dirty_origin`；Goal 运行另带 `goal:{goal_id, status, stop_reason, current_round, rounds_completed, max_rounds, stalls, max_stalls, elapsed_seconds, max_duration_seconds, checks, review, rounds, pending_steering}`），文本模式输出 `usage: in … · out … · total … [· cached … · reasoning … · ctx <p>% (x/y)]`（供应商未上报用量时省略该行），同时提供 `session: <id>`（受管 worktree 运行末尾追加 `worktree:` 摘要与清理命令提示）；失败走统一 SnowError 信封，改动文件在 `details.files`（同形状），Goal 的护栏停止 / 评审 blocked / 中断以 `goal_*` 错误码返回并在 `details.goal` 带完整快照。`agent sessions`、`agent worktree` 与 `agent search` 各子命令的 `--json` 结果见 [CLI 使用指南](cli-usage.md)。`agent models --json` 输出 `{schema_version, ok, models:[...], config_path}`。`openai`、`anthropic`、`httpx2`、`textual` 与 `PyYAML` 为运行时依赖（`httpx` 已从运行时依赖移除），且模型调用栈、TUI 与 web 工具的 HTTP 栈均为懒加载：帮助查看与 `agent models` 离线可用，不加载模型调用栈与 HTTP 栈。

- 后续按需扩展后台运行与远端工作区。

## 13. AI 友好 CLI 的统一实现要求

1. **帮助可发现且正确**：所有命令与子命令支持 `--help`；根帮助包含主线用例；示例自动测试；可机器读取的 help 与文本 help 同源。

2. **输出可解析**：业务数据 stdout，诊断信息 stderr；关键命令 `--json` 输出稳定 Schema 和结构化错误码。子命令调用中，`--json`、`--no-input` 等子命令参数须放在子命令路径之后（如 `snow-agent exec --json -- COMMAND`）；置于路径前会被当作根级参数并返回 `unexpected_argument`（`snow-agent --json exec …` 无效）。不带子命令时 `snow-agent --json` 输出根能力对象，属根级用法。

3. **不依赖交互**：脚本和外部 Agent 支持 `--no-input`；缺必要凭据或审批时清晰返回错误，不自动做危险授权。

4. **增删改查完整**：资源有 list/show/create-or-add/remove-or-delete、check/validate；命令写入的配置必须能读取和复核。`update` 类操作随后续迭代交付，当前以 remove + add 替换（冲突错误的提示引导该路径）。

5. **无隐式魔法**：不默认猜配对地址、不隐式转发任意系统命令、不静默运行 shell、不假设目标端 Agent 已登录。配对必须由被调用方主人在其本机浏览器确认。

6. **安全和幂等**：已落地配对凭据与来源 IP 双重校验、被调用方只存凭据哈希、幂等资源写入（拒绝覆盖）、不自动重放和超时策略；命令白名单/策略、权限范围、敏感输出脱敏随后续迭代交付。任何模型都不能因会使用 CLI 就获得无限操作权限。

7. **Daemon 与 help 解耦**：读取 help、查看 CLI 参数规范不需要启动服务；本机 `exec`/`command` 可直接工作；委派任务需要执行端 `daemon start`，提交在 daemon 未运行时返回结构化 `daemon_not_running` 错误。

8. **模块按命令族归属**：一个命令族的声明、服务与 CLI handler 各归一个模块，新增子命令只改这三处。声明在 `core/command_declarations/`（`agent` 族再按 `agent_rules.py`、`agent_buddies.py`、`agent_search.py`、`agent_sessions.py`、`agent_worktrees.py` 分出子族，`browser` 族在 `browser.py`）；服务在 `core/services/` 包（`pairing`、`commands`、`browser`、`delegation`、`daemon`、`providers`、`rules`、`search`、`sessions`、`agent_worktrees`、`agent_run` 等按领域划分，包入口 `core.services` 只聚合与再导出）；CLI handler 在 `cli/<族名>.py`（含 `cli/agent_worktrees.py`），每个模块自带 `HANDLERS` 表（命令路径到 handler），`cli/app.py` 只合并各族的表并分发。`tests/test_source_architecture.py` 校验每条命令只属于一个族、handler 与声明树双向对齐、`cli/app.py` 不定义 handler。

## 14. 分阶段交付与验收

**P0 — 命令复用/设备配对/基础 Scheduler**：`help`、`init`、`host`、`exec`、`command`、`job`、`task` 最小集、`daemon`、`config`、`doctor`。其中 `help`、`init`、`skill`、`upgrade`、`host`（配对）、`command`、`exec`（本机）、委派链路 `task`、`daemon`（含 `--port` 监听）、内置 Agent `agent`、浏览器自动化 `browser` 与运维自动化三件套 `job`、`config`、`doctor` 均已交付（`job` 为 interval/cron 采集-粗筛-动作闭环，`config` 只读脱敏，`doctor` 八域离线诊断树，`browser` 托管 `@playwright/cli` 与真实 Chrome 附着）。验收为外部 Agent 只靠帮助完成设备配对、跨设备委派、持久命令注册、Job 创建与任务查询。

**P1 — 持久委派与项目串行流程（已交付）**：任务持久化（SQLite）、Daemon/Worker 双进程、内部项目队列、preflight 既有改动自动提交、分阶段上报、有限补报循环与崩溃恢复；已交付 Snow / Codex / OpenCode / Claude Code / Antigravity / ZCode / Grok Build 七个 Adapter，跑通实现与自测 → CLI 校验上报 → CLI 受控提交 → 核验 → 下一任务闭环。`--workflow` 默认 `coding`（兼容旧名 `code-change`）；`free` 对全部目标只运行提示词并在末尾追加上报说明、不进入提交阶段。用 `task list/show/append/cancel/pause/delete/resume` 查看和管理任务。验收分两层：完整本机闭环场景矩阵（单任务、同项目 B/C 串行、漏报补报同会话续接、无变更结项、查询与取消、崩溃恢复）以脚本化假 CLI（conftest 的 `fake_opencode_bin` / `fake_claude_bin` / `fake_agy_bin` / `fake_zcode_bin` / `fake_cursor_bin` / `fake_grok_bin`）驱动真实 daemon/Worker/SQLite/IPC 纳入 pytest，共享矩阵在 `tests/_agent_matrix.py`；Codex 已以当前契约通过真实 CLI 的单任务与无变更闭环，其他目标的当前契约真实闭环仍待逐个补测（见 [docs/design.md](design.md)）。幂等键去重与崩溃恢复经同一设施验证；HTTP 配对转发经本机回环双部署与 CLI 双设备端到端验收。

**P2 — 统一入口与高级自主协作**：Snow 自有 Agent Loop/TUI 与 Goal 闭环已交付（`agent`，见第 12 节）；其余按实际需求逐个增加已验收 Adapter，提供 stdio MCP、增强能力描述、额度感知与安全路由；固定流程积累实践后再评估工作流配置化。CLI/MCP/Agent 复用同一 Core；不依赖 Snow 自身 LLM 才能使用 Delegate。

## 15. 待验证的接入与执行约束

- `command` 资源的环境变量、允许参数范围、命令级权限及默认 cwd 需分期明确。

- 各目标 Agent 的登录态、系统密钥链与桌面进程依赖在无人值守下的可用性必须分别实测，不能用探测成功替代业务认证和真实 Agent 调用的验证。

- `job` 的文件 Schema、filter 规则与持久化协议以 `job schema` 为权威；Job 可以形成方案并调用 `delegate submit`，不得自建另一套项目开发队列。

- Agent 的目录隔离、原生会话/进程生命周期、完成判据、取消与恢复、审批、订阅限额和额度错误分类由产品级研究提供证据。无头完成状态无法可靠识别时不得启用无人值守开发工作流。

**关联资料**：[产品定位与初步架构方案](https://chatgpt.com/space/page_9de4b3c9d38081919e2765bd0d34fffb) · [委派任务与项目串行调度需求](../proposals/delegate-project-queue.md) · [Agent 产品委派能力调研](agent-delegation-research/README.md)
