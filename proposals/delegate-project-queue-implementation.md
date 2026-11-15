# 委派任务与项目串行调度实施方案

## 1. 背景与当前问题

用户持有多个模型厂商的原生 Agent 产品订阅，希望统一调度这些产品已有的能力。部分模型在自家 Agent 产品中的执行效果更好，模型能力的开放方式、订阅价格和用量权益也与独立 API 不同；有些能力无法通过单独购买 API 获得。因此，委派需要直接复用原生 Agent 及其正常登录态、订阅权益，由一个发起 Agent 给其他 Agent 派活。发起者可以是 Snow 自有 Agent，也可以是任何能够调用 Snow CLI 的外部 Agent。

主要使用场景是无人值守开发：用户在同一项目中准备多个方案，希望一次性交给 Snow，减少人工等待、切换会话和逐项发送任务的介入。同项目并行开发容易造成工作区冲突和复杂的代码合并，难以稳定交付，因此多个方案按顺序串行执行。

串行执行也需要任务级上下文隔离。把多个方案全部交给同一个长会话，会使任务边界和上下文混杂，影响实现效果；每个方案应使用独立的新会话，基于前序任务已提交的真实源码完成当前目标。现在用户需要等一个方案完成后，再手动开启或切换会话发送下一个方案，成为流程衔接的人力瓶颈。

Snow 要承接这部分衔接工作：接收多个方案，按相对固定的流程依次完成方案校准、实现、验证、提交及完成确认，再自动启动下一个方案。正常流程持续推进，异常或必要授权时才需要人工处理，使用户无需逐个守候、派发和转述进度。

当前代码已交付 `help/init/host/command/exec`，能够执行本地或 SSH 同步命令；`delegate/task/daemon` 仍是不可用的规划入口。要承接上述无人值守流程，还缺少持久任务、项目排队、独立会话管理及阶段完成确认。跨设备场景下，主力机保存源码与 Agent 登录态，备用机可以准备方案、提交和查询，任务不能依赖调用端连接存活。

现有调研还证明，原生 Agent 的 success/exit 0 往往只代表一轮对话结束，测试失败或工具被拒时仍可能给出成功信封。因此 Snow 需要明确的分阶段上报契约、独立核验与漏报续接机制，才能可靠判断何时允许下一个任务开始。

本次先验证这条完整链路。选用调研中已验证订阅登录、独立会话、机器可读观察与续接能力的 **Codex CLI**，用一个真实 Adapter 验证通用任务骨架。

## 2. 本次目标与预期使用结果

1. **统一委派入口**：人、Snow 自有 Agent 或其他能调用 Snow CLI 的外部 Agent 均可提交任务；执行端复用原生 Coding Agent 的正常登录态和订阅。本次以 Codex 实现并验证该入口。
2. **批量交付后可离开**：用户可连续提交多份方案，每次立即获得持久 Task ID；执行设备接管排队和流程衔接，本机调用端退出不影响运行，可重新查询；跨设备传输行为通过模拟测试检查。
3. **同项目可靠串行**：B 完整成功后才启动 C；不同项目不互相占用队列，重叠仓库不并发写入。C 使用独立会话，先按当前源码校准方案，保持目标与验收标准不变。
4. **形成可核验的完成闭环**：实现完成上报 → Snow 验证 → 同会话提交 → 提交完成上报 → Snow 核验结项。正常轮次结束但漏报时有限续接；失败或不确定时明确阻塞，不重复开发或提交。
5. **操作保持简单**：`--workflow` 默认 `code-change`；发起者用 submit、list/show、cancel/resume 完成日常操作，Agent 按注入提示调用 report。排队由内部调度完成。
6. **用 Codex 验证骨架可用**：交付任务持久化、Daemon/Worker、固定阶段及最小 Adapter 边界，并用真实 Codex 完成本机闭环、异常恢复及现有功能回归；SSH 请求转发只做模拟测试，不要求真实 SSH 环境。

完成后的直接使用结果：调用者连续提交 B、C，无需人工等 B 结束再发送 C，也无需逐步转述完成信息；能查到每个任务的阶段、验证结论、提交哈希及原生会话引用，失败时能定位并恢复具体任务。

## 3. 本次执行范围

本方案的执行任务限定为：**通用任务骨架 + 唯一的 Codex CLI Adapter + 固定 code-change 流程 + 本机闭环及恢复验收**。[委派需求](delegate-project-queue.md) 提供行为契约，其他架构与调研资料只提供相关依据，不扩大本次交付范围。

交付持久任务、执行端 Daemon、项目 FIFO、Codex 启动/观察/续接/取消、双阶段上报、有限补报循环、独立验证、受控 Git 提交和任务查询。SSH 短请求转发按本文契约实现，通过模拟传输检查编码、路由、重试与错误语义；真实 SSH 连接、远端 Codex 执行及跨设备断线验证不属于本次验收，也不作为交付阻碍。`--workflow` 可省略且默认 `code-change`；流程用 Python 固定步骤实现，只保留标识和步骤边界。

Adapter 只抽取 Codex 闭环实际需要的共性接口，不为未接入产品编写实现、占位类、产品注册项或专用协议。`delegate targets` 只可能列出当前设备满足条件的 Codex。

本次不实现 OpenCode、Claude Code、agy、ZCode Adapter，也不开展这些产品的补充实验；不实现自定义工作流注册或配置文件加载、Router、模型自动切换、MCP、Job Scheduler 或 Snow 自有 Agent。它们不构成本方案的步骤或完成条件。

执行者完成本文的实施步骤、验收与文档同步后即交付。其他 Agent 的接入需要独立需求与实施方案，本方案不授权在 Codex 闭环之后继续接入。

## 4. 调研证据与接入选择

本节采用仓库内 2026-11-15 的实测记录；报告中的推断、静态核查与未验证项不提升为已验收能力。下表只解释本次选择 Codex 的依据；其中非 Codex 产品的信息不构成实现或补测任务。

| 产品 | 已有启动、观察和续接证据 | 日志与原生查看 | 本次选型依据 |
| --- | --- | --- | --- |
| [Codex](../docs/agent-delegation-research/codex.md) E1/E4/E6/E7 | `codex exec --json`；`thread.started` 含 ID；`turn.completed`/`turn.failed`；`codex exec resume <id>` 已实测 | JSONL 工具事件、`-o` 最终消息、原生 rollout；可向用户提供 session ID 与 `codex resume` 交互式会话选择指引，按 session ID 定位的具体用法在执行端验收，查看前避免与 Snow 并发操作同会话 | 本机 ChatGPT 登录态已验证，最符合复用订阅目标；显式沙盒和 stdin；resume 不接受初次启动的 `-C/--sandbox` 参数；退出 0 不能证明业务成功 |
| [OpenCode](../docs/agent-delegation-research/opencode.md) E1/E3/E5/E6/R2 | `run --format json`；会话 ID；显式 `-s`；serve 状态/消息与 abort API | NDJSON、原生 `session list`、`export <id>`；不能把 attach 客户端退出当作执行停止 | CLI 与 Server 两种执行所有权会增加首次闭环范围；模型必须明确，plain run 取消证据不完整；本次不选 |
| [Claude Code](../docs/agent-delegation-research/claude-code.md) E2/E5/E6/E8 | `-p --output-format stream-json --verbose`；init/result；`--resume <id>`；SIGTERM 进程树停止 | 原生 transcript 与交互式 `-r`；无 `claude sessions list`；原生后台 logs 管理未完成实测 | 实测来自第三方中转鉴权，不能据此承诺官方订阅已验证；`/goal` 主要为静态核查证据；本次不选 |
| [Antigravity / agy](../docs/agent-delegation-research/antigravity.md) E3/E4/E9/E12/E14 | stream-json init/result；`--conversation <id>` 续接；向本体 PID 发 SIGINT | 工具步骤事件与原生 conversations；GUI 直接查看 CLI 会话没有充分证据 | 1.1.x 写错 cwd；1.5.3 细粒度 allow 实测失效，报告仅允许专用沙盒仓库，不能直接用于当前真实项目目标；本次不选 |
| [ZCode](../docs/agent-delegation-research/zcode.md) 第 3—6 节 | 底层 Node 运行时和桌面远控桥接为两条不同路径；报告混合实测与静态协议核查 | 底层无头任务在桌面零回显；桌面回显依赖常驻 GUI、已信任工作区与云端中继 | 最小 Demo 只读取状态与生成远控链接，不能据此确认完整派发、续接、取消闭环；桌面桥接与云端中继还会扩大首次实现范围；本次不选 |

四家 CLI 都能输出机器可读运行信息，技术上能够构建日志跟随；首期使用价值不足以支撑另建统一日志产品。Snow 在内存中解析必要字段，只保存会话引用、阶段、退出状态和恢复证据，不复制完整对话或开放日志跟随、事件订阅、独立结果查询。最终摘要直接放在 `task show`。

Codex 首期边界：macOS 已验证 `workspace-write`；报告中的 Ubuntu 目标因 AppArmor/userns 限制不能使用该沙盒。执行端必须实测沙盒与回报通道可用；失败直接给出阻碍，不自动改为 `danger-full-access`，不替用户修改系统设置。其他设备通过同样接入验收后即可正常使用，无额外功能开关。

## 5. 命令与结果契约

```text
snow-agent delegate
  submit --cwd PATH --agent codex (--file FILE | --task TEXT)
         [--host HOST] [--workflow code-change] [--idempotency-key KEY]
  targets [--host HOST]

snow-agent task
  list [--host HOST] [--cwd PATH]
  show TASK_ID [--host HOST]
  cancel TASK_ID [--host HOST]
  resume TASK_ID [--host HOST]
  report TASK_ID --stage implemented|committed --evidence-file FILE

snow-agent daemon
  start | stop | status
```

每个叶子入口提供离线 `--help`、同源 JSON 帮助和结构化结果；`--json` 放在子命令路径后。上述是拟实现契约，目前源码尚未实现这些模块。

- `submit`：`--workflow` 默认常量 `code-change`，其他值报 `unsupported_workflow`；不加载流程 YAML/JSON。首期显式选择 Codex。输入文件在调用端读取，按 UTF-8 传输并记录内容哈希。
- `targets`：只返回已交付并验收的可用实现；当前设备缺少二进制、登录态或已确认沙盒不可用时不列出。支持 `--json` 的 `unavailable_reason` 总体诊断提示；无可用目标时解释原因，避免要求额外检查命令。项目专属限制仍在执行前核对。
- `list`：返回任务 ID、项目、FIFO 序号、状态、阶段、`queue_position`、`blocked_by`；可按目标端规范化 `cwd` 过滤。
- `show`：统一返回执行进度和最终结论，字段至少有 `task_id/host/project/agent/workflow/state/stage/queue_position/blocked_by/session/plan_adjustments/validation/commits/error/next_steps`。`session` 含原生会话 ID、执行设备及查看指引；原生对话查看不自动把调度权交给用户。
- `cancel`：排队直接取消；运行中持久化取消意图，再停止进程与核对工作区。不自动清理、回滚或提交残留变更。
- `resume`：仅对 blocked/unknown 或需要取消收尾的原任务执行核实；在对应阶段继续。completed 或正常运行中的任务不能重复启动。失败任务的正常恢复保留同一 Task ID，创建新的执行轮次与授权。
- `report`：执行端本地接口，不接受调用方任意指定远程主机。使用任务环境中的本地 IPC 地址与授权，调用方无需手写凭据；只有 `implemented/committed` 两个业务阶段。
- `daemon`：在项目所在设备启动，单用户单实例；本机提交连接不到服务时明确提示 `snow-agent daemon start`。远程服务在目标机启动，首期不额外设计 Daemon 远程控制参数。

查询 JSON 使用 `schema_version: 1` 和 `ok`，错误沿用 `SnowError` 的 code/message/next_steps。`show` 的摘要字段由 Snow 持久化记录生成，不能靠每次请求重新让模型总结。

幂等键的作用域为执行端；请求指纹包含规范化项目、Agent、默认解析后的 workflow 与输入哈希。同键同指纹返回原任务，同键不同指纹报 `idempotency_conflict`。调用端跨 SSH 重试前已生成并保留稳定 request ID，未显式提供业务幂等键时亦用该 ID 保证本次传输重试去重；不把两个独立、内容相同的提交自动合并。

## 6. 代码落点与最小运行结构

现有工程事实：`core/capabilities.py` 维护同源命令声明，`cli/app.py` 分发，`core/services.py` 供入口复用；配置为 `~/.snow-agent/config.json`，目前只包含 Host/Command。`LocalExecutor/SshExecutor` 面向同步执行，不能作为持久 Agent 进程的归属方。

建议按下列职责增量实现，文件可在职责不变时合并，不先引入通用工作流框架：

| 位置 | 新增职责 |
| --- | --- |
| `core/capabilities.py`、`cli/app.py`、`core/services.py` | 命令声明、薄分发、共享提交/查询/恢复/上报服务 |
| `core/task_store.py` | SQLite 事务、任务/轮次/报告/步骤/提交与幂等记录 |
| `core/delegation.py` | 规范化项目、提交、固定 code-change 阶段、状态转换 |
| `core/agent_adapters.py`、`adapters/codex.py` | 最小接口及唯一首期实现；实际注册表只有 Codex |
| `core/task_contract.py`、`core/task_git.py` | 提示词、证据校验、授权范围、验证与受控提交 |
| `runtime/daemon.py`、`runtime/worker.py` | FIFO 出队、任务专属执行 Worker、进程观察和补报循环 |
| `core/task_transport.py` | 本地 IPC 与基于既有 SSH 执行层的短请求转发 |

```text
调用端 CLI ──本地 IPC / SSH 短请求──> 执行端 CLI/Core
                                         │
                              Daemon + SQLite Task Store
                                         │ FIFO 领取
                                 任务专属 Worker
                                  │           │
                           Codex Adapter   阶段核验 / Git
                                  │           ▲
                               Codex ──CLI 上报/提交脚本──┘
```

Daemon 负责调度；每个活动任务一个独立 Worker，Worker 拥有 Codex 及其进程组、任务级 IPC 和项目锁。Worker 通过同一 Core 事务写执行端 SQLite，Daemon 读取状态推进调度；不维护另一套备用机状态真相。这样 Daemon 重启不要求终止正在执行的 Agent。

先接普通 CLI 进程，不接 Codex app-server，不依赖 `/goal`，不建立 Router、模型切换器或新的多 Agent 统筹层。本次 Adapter 边界为 `probe/start/observe/resume/cancel`，由 Codex 实现，返回 `session_id`、执行句柄、轮次终态及错误；completed 业务判定留在工作流 Core。

## 7. 存储、项目边界与执行领取

新增 `tasks.sqlite3` 和 `tasks/<task_id>/`，位于现有配置目录下；目录 0700、敏感文件 0600。任务输入、证据与必要执行产物作为数据存放，不写到诊断日志。原生完整输出不持久复制；结构化验证记录只保留 argv、退出码、时间及摘要，过滤正文和令牌。

SQLite 新建独立 schema，不修改 Host/Command 配置结构。首期最小数据：

- `tasks`：项目键、Agent、workflow、输入引用与哈希、FIFO 序号、state/stage、session ID、阻塞原因、取消意图和时间。
- `attempts`：task、阶段、执行轮次 ID、进程身份（PID、启动时间、进程组）、原生 session、期限、补报计数、回报凭据摘要。
- `reports`：轮次、阶段、证据指纹、回执与时间；按 task/attempt/stage 唯一约束保证一次确认。人工修复后新轮次可重新上报，阶段推进只读取当前轮次记录，保留旧记录供恢复核对。
- `steps/repos/commits`：各仓库基线、阶段检查点、验证对象指纹、文件清单、验证结论、提交意图与实际哈希；无变更结果单独记录。
- `requests`：幂等键、请求指纹与 task ID。

JSON 证据先原子落盘，再在事务中记录引用；无引用的临时文件可清理。重要状态与回执使用 SQLite 事务，确认写入后才能返回 CLI 成功。未知的新 schema 版本只读报错，不自动迁移或覆盖；未来涉及破坏性变更另列方案。

项目路径在执行端 `realpath`，设备身份取执行端持久 ID，不使用调用端 Host 别名作为队列权威。FIFO 按数据库序号而非客户端时间排序。任务出队前和写入前都重新检查。

工作区内发现并冻结独立 Git 仓库清单，包含根仓库及独立子仓库；不跟随目录符号链接。用 Git 的实际 worktree/git-dir/common-dir 身份识别别名与重叠，按固定顺序取得项目和仓库锁，防止不同 `cwd` 同时写入同一仓库。子模块、嵌套仓库的父子 Gitlink 提交编排不由首期自动推断；发现此类结构返回具体限制，不跳过仓库继续执行。多独立仓工作区可以正常交付。

无法识别任何受管 Git 仓库时返回 `project_not_git`。Preflight 要求所有受管仓库没有未归属的工作区/暂存区变更，无 merge/rebase 等进行中操作，并保存每仓库 HEAD 与分支基线。失败阻塞具体任务；不 `reset/clean/stash`。源码目录不放 Snow 控制文件，避免污染 Git。

领取采用 SQLite 比较更新与 Worker 持有的 OS 文件锁共同约束；Worker 启动失败且确认未启动 Agent 才退回待执行。不能仅按租约超时重发任务：进程是否仍执行与是否持锁必须核实。不同项目且仓库不重叠可并行，同一项目的阻塞任务始终挡住后续队列。

## 8. 状态与固定执行流程

任务状态：`queued/running/blocked/unknown/completed/cancelled`；具体失败原因用结构化 error 表达。阶段：`preflight/implement/validate/commit/finalize`。正常流程：

```text
queued
  → preflight
  → implement（新 Codex 会话；先校准方案）
  → implemented 上报 + 本轮与写入进程停止
  → validate（Snow 独立验证）
  → commit（续接本任务会话；受控 Git 脚本）
  → committed 上报 + 本轮与写入进程停止
  → finalize（核对 Git 与证据）
  → completed → 下一个任务
```

### 8.1 校准方案与实现

任务输入在提交时冻结；出队时记录最新各仓库 HEAD。注入 [需求中的校准提示](delegate-project-queue.md#默认流程与提示词契约)，要求 Agent 先对照最新源码，保留目标、需求边界与验收标准，只修正实施细节。

原始方案只读；调整摘要与理由写入任务产物 `plan-adjustments.md`，没有调整也要明确记录检查结果。不得自动改写调用端 C.md，也不能因为实现困难而缩减目标。目标冲突导致 blocked。

自验与文档同步后生成 `implemented.json` 并上报，字段包括：

```json
{
  "schema_version": 1,
  "plan_adjustments_file": "plan-adjustments.md",
  "changes": [{"repo": "/workspace/repo", "paths": ["src/a.py", "tests/test_a.py"]}],
  "validation": [{"repo": "/workspace/repo", "argv": ["python3", "-m", "pytest", "-q"]}],
  "no_change": false
}
```

证据中的相对产物路径只能解析到本任务产物目录；repo 必须属于已冻结集合，文件清单必须与 Git 跟踪/新增/删除/重命名的实际变更一致。验证命令按 argv 执行，来自当前项目指令、方案或已确认构建入口；不能执行任意插入的提权、删除、部署命令。需要 shell 时必须显式命令与相应权限检查，不能将模型字符串直接拼为 shell。

### 8.2 独立验证

上报只是收据，不立刻执行测试。确认 Codex 本轮退出与所有任务写入进程停止后，再比较工作区与暂存区，固化 HEAD、文件清单、文件内容哈希和待提交 Diff 指纹。

Snow 独立运行核实后的测试/构建/验收命令，并保存每条命令退出码。执行前后核对候选源码指纹，只有源码未漂移且检查全部成功才形成验证凭据。测试生成的缓存依项目既有忽略规则处理；无法归属的产物不自动删除或提交。没有有效验收命令时阻塞，不接受 Agent 只写“已验证”。

验证失败不自动无限返工，不直接进入补报循环；记录失败原因，用户处理后 `task resume` 续接原会话修复，再重新上报与验证。

### 8.3 提交与二次上报

验证通过后创建提交阶段轮次，续接同一 session，提示“实现已确认；生成提交信息，调用指定提交脚本；不要继续改源码，不要重复开发”。提交脚本为任务产物目录内由 Snow 生成的只读 Python 入口，通过同一任务 IPC 调用 `task_git` Core，不增加公开工作流或 Git 子命令。

脚本负责：

1. 校验任务、阶段、轮次授权，要求有效验证凭据；复核 HEAD、候选文件内容、暂存区和分支与验证对象一致。
2. Agent 提供提交信息文件，Core 按每仓库已验证的路径清单暂存、检查实际暂存树，再执行普通 Git Commit；不接受任意 Git argv，不执行 push、amend、reset、clean 或回滚。
3. 提交前持久化意图（仓库、parent HEAD、候选 tree），提交后记录 hash。保留项目 Git hooks；hook 失败或改变源码、暂存树导致与已验证对象不一致时停止并重新核验，不能跳过 hook 换取成功。
4. 多仓按固定顺序提交，保存每仓库结果；失败时不回滚成功仓库，恢复只处理未完成项。

脚本返回成功及哈希后，Agent 生成 `committed.json`，内容为各仓库 parent/head；若整个任务验证后无变更，脚本返回 `no_change`，Agent 仍需上报 `committed`，明确没有创建提交，不能制造空提交。

Finalization 用 Git 实际对象验证哈希存在、父提交与记录一致、提交树等于已验证候选树、分支 HEAD 对应、工作区与暂存区无遗漏或未归属变更。全部有效且本轮与写入进程停止才 completed。Agent 擅自提前提交或绕过脚本时，不仅靠 hash 自动补认可，先阻塞核实。

## 9. 上报授权与补报循环

Worker 创建任务专属本地 Unix socket，路径在任务授权目录内；通过环境注入 `SNOW_TASK_ID/SNOW_ATTEMPT_ID/SNOW_TASK_SOCKET/SNOW_REPORT_TOKEN`。凭据绑定 task/attempt/阶段和允许操作，既不出现在命令参数、提示词正文，也不写日志；本机 socket 仅同用户可访问。此机制约束误报与跨任务串线，不宣称能隔离同一 OS 用户下的恶意程序。

`task report` 使用绝对 CLI 入口和任务环境，读取受限证据文件，调用本地 Worker 的 Core 服务。Agent 运行于主力机，因此上报不依赖备用机连接。`implemented` 上报成功后返回 `accepted`，不是“整个任务 completed”；`committed` 同理。

同轮次、同阶段、同证据指纹重复上报返回同一回执；冲突证据报 `report_conflict`，过期授权报 `stale_attempt`，阶段越序报 `invalid_stage`。回执持久化后响应丢失时允许安全重试。收到实现上报不能令正在执行的 Agent 立即被自动强杀；要求其结束并观察停止，超时仍活动则阻塞并执行受控停止。

Codex 沙盒能否访问 Unix socket、读取只读方案、写证据与调用 Snow CLI，现有调研未覆盖。接入验收必须实际跑通这些操作；只开放任务目录和最小 IPC 所需权限，不能为回报失败静默关闭沙盒。权限不足就返回具体问题。

外层循环不依赖各家原生 `/goal`：

```text
等待本轮终态并确认停止
  有鉴权/权限/进程错误或仍无法判定 → blocked/unknown
  有当前阶段有效上报 → 核验并推进
  正常轮次结束但缺少上报：
    先核对现有文件、提交意图与 Git，确定缺少的确是上报/未完工作
    达到 2 次自动续接或阶段期限 → blocked(missing_report)
    否则持久化补报计数与新轮次授权 → resume 同一 session
    提示缺少阶段、现有证据、准确上报命令；不重发原开发指令
```

首期每阶段自动补报最多 2 次，阶段总期限默认 60 分钟，补报不刷新期限。每次启动即持久化截止时间；超时停止后核实，不能把超时当正常漏报。连续补报既无新证据也无状态进展时可提前阻塞。人工 `resume` 在核实后开始新的恢复轮次与期限，不抹除历史次数。

已提交但未上报时，恢复提示中直接给出经核实的已有 hash，要求补报，禁止再 commit。进程异常、验证失败、权限不足、会话丢失不按“遗漏提示词”重试；只给出可执行恢复建议。原会话无法恢复时阻塞；用户可取消原任务、人工收尾后重新提交，不能自动新会话重做。

## 10. Codex Adapter 的首期实现

- `probe`：检查二进制及报告验证过的参数、`codex login status`、原生会话持久化能力、沙盒实际写入边界和任务上报通道。版本基线来自报告的 0.166.0/0.167.0，升级按参数及端到端契约回归，不把任意更高版本视为自动兼容。
- `start`：使用 Python subprocess argv，`cwd=project`，初次启动采用 `codex exec --json --sandbox workspace-write -C <project> --add-dir <task-dir> -`。只读输入在受保护任务目录中，stdin 传简短契约与文件引用，传完立即 EOF；不能让 Codex 继承 Daemon stdin。完整用户输入不塞入 argv 或日志。
- `observe`：解析 `thread.started.thread_id` 并立即持久化；只抽取轮次终态、错误和必要进程信息。`turn.completed` + exit 0 仅表示可检查上报；工具失败、权限失败不转业务成功。不将任意 tool output 保存到诊断日志。
- `resume`：`codex exec resume <session_id> --json <本轮提示>`，不传它不支持的 `-C/--sandbox`，继承原会话边界；实际提示经可用的安全输入通道传递，优先先验收 resume stdin，未支持时只传不含用户正文的短文件引用。显式 ID，不用 `--last`，防止续错会话。
- `cancel`：持有真实 PID/进程组；先请求优雅停止，再限时终止并核实子进程。报告有 SIGTERM/SIGINT 与断线中断证据，但深层派生进程仍须验收；不能仅用 `kill -0` 或 PID 存在断定原进程仍在运行，须匹配启动身份。
- 原生查看：`task show` 给出目标设备、session ID 和原生交互恢复指引；原生 session 文件路径只是执行端路径。交互式查看期间不允许另一路对同会话发出续接，操作建议先停止/阻塞相应任务再人工接管。

现有报告没有验证 Codex 在同一个会话中执行“双阶段 report + 受控提交脚本”的完整链路。首个验收必须实测这一点；不能将此前 fib 任务成功当作 Snow 契约已成立。

## 11. 传输契约、重启与异常恢复

复用现有 Host 配置、BatchMode、host key 校验和安全 argv 编码。远程通过短命令启动目标端 Snow 的内部 RPC 转发器，结构化请求由 stdin 传入并限长；方案只作为数据，不拼进 shell。转发器调用目标端 Core/Daemon，持久化成功后响应，SSH 不持有 Agent 进程。

同步 `SshExecutor` 的“命令退出”不代表委派完成。提交响应丢失时只以同一 request ID/幂等键重试，由目标端返回原 Task。远程 `list/show/resume/cancel` 同样路由目标端；传输失败不修改远端业务状态。

Daemon start 取得实例锁；stop 停止新调度，现有 Worker 继续持有项目锁完成工作，不把任务误判为终止。重启重新接入已有 Worker；Worker 也死亡时先核对 Agent 身份、原生会话、已持久上报及各仓库 Git：

| 核实结果 | 动作 |
| --- | --- |
| Worker/Agent 确认仍在执行 | 接回观察；保持项目执行权，不并发 resume |
| Agent 确认停止，上报已落盘 | 重算验证/Git 前提，推进已确认阶段 |
| Git commit 前后发生崩溃 | 对照持久提交意图、parent/tree 和实际 HEAD 查找唯一匹配提交；匹配才记入记录，无/多匹配则阻塞；绝不直接再 commit |
| 进程停止且只缺上报 | 在阶段期限与补报额度内续接原会话 |
| 工作区、进程或提交无法确认 | unknown，维持项目阻塞，`show` 解释缺少哪些事实 |
| 已请求取消 | 确认写入停止；工作区干净才 cancelled 并释放；否则 blocked，人工处理后 `resume` 只做核实收尾 |

对于取消后人工保留并提交的残留变更，恢复需核实进程已停止、所有仓库干净且当前 HEAD 变化可以解释；保存新的收尾基线，结束原取消任务，后续任务再基于最新代码校准。不覆盖原实现基线冒充任务已成功。

## 12. 分步实施与验收

### 第一步：通用骨架与假 Adapter 验证

实现 Task Store、项目规范化与锁、固定阶段函数、Daemon/Worker、提交/查询/取消/恢复、上报 Core 及离线 Help。测试使用可控假进程模拟正常结束、上报、漏报、迟报、子进程存活和崩溃；假 Adapter 只用于测试，不出现在产品目标列表。

通过后应能证明：B/C FIFO、不同项目独立、重叠仓库互斥、任务持久化、阶段和回报幂等、取消不自动清理、恢复不重复执行。此步不注册其他产品，不引入通用工作流配置。

### 第二步：只接 Codex，先跑本机真实闭环

在已登录且沙盒可用的主机建立专用测试 Git 仓库，配置正常提交身份与可运行验证命令，依次完成：

1. Codex 读取方案、写代码、自验、调用 `report implemented`；Snow 独立验证；同会话提交、`report committed`；Snow 核验并结项。
2. 连续提交 B、C，让 B 改变 C 原方案引用的接口；C 使用不同 session，先校准方案再实现，目标与验收不缩水。
3. 可控提示制造一次实现漏报、一次提交漏报，验证续接同一 session，补报已提交阶段不产生第二个提交。
4. 制造伪成功、验证失败、错误 hash、过期/越序上报、上报后继续写入，确认不放行 C。
5. 验证无变更任务不造空提交、文档同步、原生会话可查看，以及回报通道在 `workspace-write` 下可用。

只有通过以上验收才将 Codex 注册为首期可用目标；这是正常接入交付条件，不新增用户功能开关或手动启用步骤。

### 第三步：本机恢复与传输契约测试

在本机验证调用端退出、同幂等键重试与重新查询。使用模拟 SSH 传输测试短请求编码、文件内容传输、目标端路由、响应丢失后的重试及错误分类，确认传输失败不篡改业务状态。测试不连接真实 SSH 主机，不要求远端设备、账号、登录态或远端沙盒；模拟结果不得标为真实跨设备验收。

分别在实现后上报前、上报落盘响应前、验证后、Git commit 已发生但记录/上报尚未完成时中断进程或 Daemon，证明任务、锁、提交意图与原生 session 足以恢复或明确阻塞。多独立仓工作区验证部分提交失败后只继续未提交仓库；运行中取消验证写入停止与人工收尾。

单元与集成测试纳入现有 pytest；运行不依赖真实 SSH 服务的现有执行、SSH 模拟、结果协议与日志脱敏回归，保证同步 exec 行为不变。失败查根因，不能用删用例或降低核验标准换取通过。

### 本方案完成标准

以下条件全部满足后结束本方案执行并交付：

1. 本文命令及固定流程已实现，`--workflow` 默认生效；可用目标中仅有验收通过且当前设备可用的 Codex。
2. 通用骨架测试、本机 Codex B/C 真实闭环、漏报补报、取消与本机恢复验收、SSH 传输契约模拟测试均通过，并保留可复现命令及脱敏证据。
3. 验证失败、过期上报、进程未知与部分提交等分支能够明确阻塞，不误放行后续任务、不重复提交。
4. 不依赖真实 SSH 服务的现有同步执行、SSH 模拟、结果协议与日志脱敏回归通过；文档与分层 Help 同步。

若缺少本机 Codex 登录或沙盒等本次验收条件，记录具体阻碍与未完成项，不能宣称相应验收完成，也不能通过改接其他 Agent 代替 Codex 验收。真实 SSH 验证不列为待完成步骤，不因缺少远端环境阻塞本方案交付。

## 13. 文档与验证设施同步

实现时原位更新 README 的已交付命令、`docs/cli-command-architecture.md` 的对应契约、能力声明与 Help 验收测试。持久任务与完成契约在现有 CLI/委派设计文档内同步，主题确实跨界时再拆到独立文档并维护 AGENTS 功能路由。AGENTS/README 不引用提案文件。调研报告保留实验事实，Codex 的 Snow 契约验收证据单独记录。
