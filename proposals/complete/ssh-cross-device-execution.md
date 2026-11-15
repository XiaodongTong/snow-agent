# SSH 跨设备调用实施方案

## 1. 目标与范围

沿用 [CLI 命令体系与模块划分方案](../docs/cli-command-architecture.md) 的 `host`、`exec --host` 和 `command`，实现备用机通过 SSH 调用主力机上的 CLI。业务程序以主力机 SSH 登录用户的身份运行，继续使用目标机上的业务凭据，结果返回备用机供人或 Agent 处理。

接口遵循 [AI Native 与统一能力接口](../docs/ai-native-capabilities.md)：文本帮助、结构化描述和内部执行接口共用能力定义；外部 Agent 仅凭逐级帮助即可完成配置、诊断和调用。

Snow 使用 Python 实现，CLI、Execution Core 以及后续 Daemon、Scheduler 和目标端 Worker 共用同一 Python 工程与核心逻辑。以 Python 包发布，提供 `snow-agent` 命令入口；部署 Snow 的设备安装受支持的 Python 运行时及项目依赖，最低版本与依赖范围在工程配置中统一声明。

首个交付闭环包含设备注册、连接检查、同步执行、命令复用和结构化错误。优先验证 macOS、Linux；其他远端 shell 和 Windows 执行环境需要相应适配。

普通同步 SSH 执行不要求目标端安装 Snow。持久的跨设备 Agent 委派由项目所在设备的 Snow Task Daemon 管理任务生命周期和项目队列，调用端通过 SSH 提交与查询。异步执行沿用架构文档中的 Task Daemon，调度沿用 Job；文件同步和交互式终端不属于本次执行闭环。

## 2. 调用架构

```text
备用机：用户 / 外部 Agent / 后续 Scheduler
                 │
       CLI 与统一能力定义
                 │
       Host / Command 资源解析
                 │
          Execution Core
          ├── LocalExecutor → 本地程序
          └── SshExecutor
                 │ 本机 OpenSSH 客户端
                 │ 加密连接，无 PTY
主力机：sshd → 目标端执行入口 → 目标 CLI
                                  │
                         目标用户的业务登录态
```

优先调用系统 OpenSSH 客户端，复用现有 `~/.ssh/config`、密钥、ssh-agent 和跳板机配置。Snow 保存目标引用，不复制 SSH 私钥或业务令牌。SSH 只负责传输和执行，不赋予新的业务权限。

本地与远程执行统一接收 `ExecutionRequest`：`host`、`argv`、可选 `cwd`、`stdin`、`timeout`；统一返回 `ExecutionResult`。CLI、Command 和后续 Job 都调用这一 Core，不能分别拼接远程命令。

SSH 传输与目标端执行入口分开实现。首期同步入口使用临时 sh 包装器，后续由目标端 Snow 承接执行、状态查询和取消。请求与结果的序列化由执行入口适配，shell 编码和控制记录解析封装在首期适配中；上层 Host、Command、Job 和 Task 依赖统一执行契约。目标端 Snow 的协议版本和执行能力需可查询，协议不匹配时返回明确错误。

## 3. 设备和命令配置

### Host

```bash
snow-agent host add main --ssh main-mac
snow-agent host show main --json
snow-agent host test main --json
snow-agent host list --json
snow-agent host remove main
```

`main-mac` 可以是现有 SSH Host 别名，也支持架构文档中的 `user@192.168.1.10`。端口、密钥路径和跳板机优先从 SSH 配置解析，不要求重复填写。主力机须已开放 SSH 服务，备用机须能通过网络到达目标地址或配置的跳板机。

Host 仅保存 `name`、`transport=ssh`、`ssh_destination`。`local` 为内置执行目标，不经 SSH。新增资源时校验名称和 destination，拒绝空值、控制字符及会被当作 SSH 选项的输入；重复名称返回冲突，不覆盖已有配置。

`host add` 仅写配置，执行时不要求先运行 `host test`。`host test` 使用无业务副作用的远端探测，检查连接、非交互认证、`/bin/sh`、基础执行及启动输出是否污染 stdout；返回各项结果和下一步建议，不将其解释成业务认证成功。

### Command

```bash
snow-agent command add meishi --host main --bin /opt/homebrew/bin/meishi
snow-agent command show meishi --json
snow-agent command check meishi --json
snow-agent command run meishi -- --help
```

Command 保存 `name`、`host`、`bin` 和可选 `cwd`，其中路径均属于执行目标。`command add --cwd` 与 `exec --cwd` 使用相同路径语义；未指定时使用目标登录用户的默认工作目录，不映射备用机路径。

`bin` 可以是远端可执行文件名或绝对路径。文件名按 SSH 非交互会话的 PATH 查找；绝对路径适用于不在该 PATH 中的程序。`command check` 验证路径解析和可执行性，不擅自向业务程序发送 `--version`、`--help` 或业务探测参数。启动验证由调用者通过 `command run` 使用该 CLI 实际支持的参数完成。

Host、Command 配置采用带 `schema_version` 的用户级配置文件，原子写入，并发修改须避免丢失更新；配置目录仅当前用户可写。删除被 Command 引用的 Host 时返回引用列表，调用者修改或移除引用后再删除。当前仓库没有运行时配置存量；实现时仍应拒绝写入无法识别的较新版本，避免破坏配置。

## 4. SSH 执行契约

```bash
snow-agent exec -- git status
snow-agent exec --host main -- meishi --help
snow-agent exec --host main --cwd /Users/example/workspace/repo -- git status
snow-agent exec --host main --timeout 30s --json -- meishi unread
snow-agent command run meishi --json -- unread
```

`--` 前属于 Snow，后面的内容是目标 argv。默认同步执行且无需 Daemon；`--json`、`--timeout` 等公共参数统一放在具体操作的 `--` 之前。`meishi unread` 沿用架构文档的场景示例，真实业务调用以目标 CLI 帮助为准。

### 连接与权限

SshExecutor 使用参数数组启动本机 `ssh`，不经过本地 shell。默认采用 `BatchMode=yes`、`StrictHostKeyChecking=yes` 和 `-T`，避免自动化卡在输入提示，并拒绝未知或变化的主机密钥；禁用 agent 转发和无关端口转发。地址、认证等配置继续由 OpenSSH 处理。相关选项语义见 [OpenSSH 配置手册](https://man.openbsd.org/ssh_config)。

已有可信 known_hosts 记录直接复用；缺少记录时返回修复建议，由设备管理者核实指纹并配置可信记录。Snow 不静默写入扫描到的密钥。连接超时和保活用于发现不可达或中断，命令总超时独立计算。

目标 CLI 的权限来自 SSH 用户及其现有业务身份。注册 Command 是复用配置，不形成沙箱，也不会限制同一用户通过 `exec` 执行其他程序。若需要只允许某些业务操作，应在目标设备使用专用系统账户、SSH 服务端限制或业务 CLI 本身的授权机制落实。

### argv 与工作目录

OpenSSH 会把命令参数用空格连接后发送到远端，不能因为本地使用参数数组就假设远端仍保留 argv 边界。见 [ssh 命令执行说明](https://man.openbsd.org/ssh.1)。

实现集中维护 POSIX shell 编码器：逐个引用可执行文件、cwd 和参数，正确处理空字符串、空格、单引号、换行、美元符号和 shell 元字符，拒绝 argv 无法表示的 NUL。远端固定包装器通过位置参数执行 `"$@"`，不对业务参数做 `eval`，不把用户输入拼进脚本正文。内部 shell 仅承担参数还原、切换目录和结果回报。

`--cwd` 首期要求目标端绝对路径；目录不存在或无权限时，返回准备阶段错误，不能退回其他目录继续执行。管道、重定向和通配符默认作为字面参数传递；需要 shell 的调用者可显式执行 `sh -c`，帮助须说明其执行任意脚本的语义，执行权限与目标账户一致。

### 输入、输出与结果确认

包装器通过命令参数传入，不占用业务 stdin。同步调用转发 stdin 并正确关闭 EOF；stdout、stderr 并行消费，避免大输出死锁。不分配 PTY，保留两个输出流。

`ssh` 的退出值既可能来自远端，也可能是自身错误码 255，因此不能仅据它判断业务是否执行或成功。见 [ssh 退出状态](https://man.openbsd.org/ssh.1#EXIT_STATUS)。本方案通过临时包装器回报结果：

- 每次执行生成随机关联标识；包装器在 stderr 发送带版本、标识、类型和边界的控制记录，类型至少覆盖准备失败和目标退出码。
- 本地解析器跨数据块识别并移除匹配记录，保留其余输出；必须覆盖 stderr 无末尾换行和任意字节。关联标识用于减少碰撞，不是对恶意远端的安全边界。
- 包装器等待前台目标退出后报告真实状态，包括 255；缺少有效退出记录时不推断目标退出码。后台脱离进程不纳入该前台调用的完成保证。
- 控制记录确认执行结果，输出流是否完整另行标记；即使已收到退出记录，后续传输中断仍可能使输出不完整。

文本模式流式转发清理控制记录后的输出；JSON 模式 stdout 只输出一个结果对象，不混入进度或帮助。OpenSSH 诊断和目标 stderr 共用传输流，结果字段明确说明可能包含两者，不伪造可靠的来源区分。SSH 启动脚本若向 stdout 输出额外文字，应由 `host test` 报告并修复，否则业务 JSON 可能被污染。

JSON 结果至少包含 `schema_version`、`host`、`status`、`execution`、`exit_code`、`transport_exit_code`、`stdout`、`stderr`、`output_complete`、`duration_ms` 和可空 `error`。`execution` 区分 `not_started`、`finished`、`unknown`。JSON 捕获须有明确的输出上限和截断标记，达到上限后继续排空管道；非 UTF-8 输出采用带编码标记的 Base64，不能静默损坏字节。

## 5. 错误与恢复

| 情况 | 结果语义 | 调用方后续操作 |
| --- | --- | --- |
| Host 不存在、参数无效、本机 ssh 无法启动 | `failed / not_started`，`exit_code=null` | 查询配置或修复本机环境 |
| 包装器明确报告 cwd 或可执行文件准备失败 | `failed / not_started`，结构化准备错误 | 修复目标路径或运行 `command check` |
| 收到目标退出记录，退出码为 0 | `completed / finished` | 消费结果，另检查输出完整性 |
| 收到目标退出记录，退出码非 0 | `failed / finished`，保留业务退出码 | 按目标 CLI 错误处理 |
| 已发起 SSH 调用但没有可靠结果记录，包括断线 | `unknown / unknown`，`exit_code=null` | 运行连接诊断，并查询业务侧实际状态 |
| 总超时或用户中断且未得到目标退出确认 | `unknown / unknown`，附超时或中断原因 | 检查目标操作是否仍在执行 |

已确认业务退出时，Snow 进程保留其退出码。Snow 自身失败统一退出 1，不确定结果退出 2；数值可能与业务码相同，机器调用者通过 JSON 字段区分来源。错误对象包含 `code`、不泄密的 `message` 和 `next_steps`。不以依赖语言或版本的 SSH stderr 文本作为“业务未执行”的证据；无法可靠细分认证、网络或主机密钥原因时，返回通用连接错误及 `host test` 建议。

不自动重试执行请求，也不因连接恢复就重放命令。首期同步入口中，关闭本地 SSH 进程不能保证远端及其子进程停止；超时和中断只终止本地等待及连接。目标端 Snow Worker 后续负责进程生命周期、持久状态和按请求去重，支持调用端重连查询与可靠取消；这些能力必须以目标端确认的状态为依据。

日志仅记录关联 ID、Host 别名、阶段、耗时和错误码，不记录完整 argv、stdin、业务输出或未经处理的 SSH 调试信息。同步输出作为调用结果返回，不自动写入诊断日志。

## 6. 业务登录态验证

必须区分三个层次：`host test` 验证 SSH 和执行环境，`command check` 验证程序可执行性，实际业务命令验证认证可用性。

主力机图形终端中的成功登录不能证明 SSH 非交互会话可用。执行身份、HOME、PATH、系统钥匙串或其他认证后端均可能影响结果。实施时以真实目标 CLI 的非交互帮助和无副作用业务查询验证：

1. 确认 SSH 用户就是持有业务登录态的目标用户。
2. 通过 `command check` 核实程序路径，必要时注册绝对路径。
3. 通过 `command run` 执行该 CLI 实际支持的帮助或身份查询，再运行所需业务查询。
4. 若认证后端要求图形交互，返回具体依赖和修复方向；不能通过复制令牌、强制交互 shell 或自动解锁钥匙串掩盖问题。部署目标端 Snow Worker 时，验证其运行用户和会话环境。

## 7. 实施步骤

| 步骤 | 交付内容 | 完成条件 |
| --- | --- | --- |
| 1. 能力声明与本地基线 | 建立 Python 工程和包发布配置，声明运行时版本与依赖；提供 snow-agent 命令入口、统一命令声明、公共参数及本地 Executor | 包安装后命令可用；离线逐级 help 可读；本地 argv、退出码和 JSON 契约可验证 |
| 2. 配置资源 | 实现 init、Host 与 Command 的增查删、配置校验及原子写入 | 可以保存并读回目标；不覆盖冲突配置、不产生悬空引用 |
| 3. SSH 传输与执行入口 | 分离 SSH 传输和目标端执行入口；实现首期 POSIX 编码器、包装器控制记录及 host test | 参数边界正确；业务退出码与传输结果可区分；上层不依赖包装器协议 |
| 4. 执行闭环 | 实现远程 exec、command check/run、超时和输出处理 | 同一 Core 完成本地与远端调用；错误和恢复建议可解析 |
| 5. 真实双机验收 | 备用机调用主力机目标 CLI，核实非交互业务身份 | 不复制业务凭据即可完成目标业务查询，或准确定位认证环境障碍 |
| 6. 接入 Task 与 Job | 将相同 ExecutionRequest/Result 接到架构文档定义的 Daemon | `--async` 返回可查询 Task；发起 CLI 退出不终止 Daemon 持有的 SSH 调用 |

步骤 1—5 形成可独立使用的同步交付。步骤 6 随 Task/Job 运行时交付，任务持久化、事件和调度策略由对应运行时统一实现；Daemon 重启后无法确认的远端执行必须标记 `unknown`，不能自动补跑。

实现时同步更新 CLI 架构文档中的参数、Command 检查语义、输出字段及阶段状态，并更新 README 的实际可用命令与安装方式；帮助、JSON 能力描述和测试示例从统一声明生成。

## 8. 验证与验收

- **帮助驱动**：一个未预装 Snow 专用 Skill 的 Agent，仅凭根帮助和逐级帮助完成 `host add → host test → exec`，以及 `command add → command check → command run`；帮助读取不访问网络、不启动 Daemon。
- **安全与参数**：使用临时密钥、独立 known_hosts 和隔离 sshd 做集成验证；未知/变化主机密钥及认证失败不会触发业务命令。空值、引号、中文、换行、`$()`、分号、通配符均按原始 argv 到达目标，不产生额外执行。
- **结果协议**：覆盖业务退出码 0、非 0、255、准备失败、记录跨块、无末尾换行、二进制输出、并发大输出和截断。控制记录不出现在业务输出中，截断不会阻塞进程。
- **故障语义**：覆盖连接前失败、执行中断线、业务完成后回传中断、总超时和用户中断。用会写入计数文件的测试命令确认失败不会自动重放；无结果确认时不宣称成功、未执行或已取消。
- **凭据与环境**：确认备用机配置和日志没有私钥、业务令牌、消息正文或完整业务参数；真实双机验证程序不在默认 PATH、SSH 与图形会话认证环境不同等情况。
- **异步衔接**：接入步骤 6 后，退出发起 CLI 仍可查询 Task；中断 Daemon 或 SSH 后保留已知结果与不确定状态，不能据本地进程消失标记远端已取消。
