# Snow Agent 委派任务与项目串行调度需求

Snow 的委派能力用于把独立开发方案交给用户已安装、已订阅的外部 Agent 执行，并让同一项目的多个方案在无人值守时依次完成实现、验证和 Git 提交。任务发起者可以是人、Snow 自有 Agent、任意能够调用 CLI/MCP 的外部 Agent，或由 Job 触发的自动化流程。Snow 提供持久任务、项目队列和固定工作流，而不是重新实现 Coding Agent。

# 用户目标与实际场景

1. **复用订阅能力**：将 Codex、OpenCode、Antigravity、Claude Code 等可自动化 Agent 作为执行目标，尽量利用各自产品的原生登录与订阅额度。是否适合接入，取决于独立的可复现调研；不能把模型 API 等同于 Agent 产品。

2. **同项目串行开发**：用户可以连续提交方案 B、C。B 先独立实现、验证、提交代码；B 全部成功后，C 才在新的 Agent 上下文中基于已提交代码执行。用户无需守在终端等待。

3. **跨项目隔离**：一个项目正在执行，不妨碍其他项目按自身队列推进。

4. **跨设备发起**：备用机负责 IM 轮询、问题归并及方案准备，主力机保存代码、Agent 安装、登录态与项目执行队列。通过现有 SSH 能力把任务提交给主力机。

5. **固定流程可复用**：开发、验证、生成提交信息、Git Commit 是可配置且受控的工作流，不依赖主 Agent 每一步重新作自由决策。

# CLI 调用契约

## 提交任务

```bash
# 在代码所在设备连续提交 B、C；命令立即返回 Task ID
snow-agent delegate submit --cwd /workspace/meishiagents --agent antigravity --workflow code-change --file ./plans/B.md
snow-agent delegate submit --cwd /workspace/meishiagents --agent antigravity --workflow code-change --file ./plans/C.md

# 备用机提交方案到主力机，任务在主力机持久化
snow-agent delegate submit --host main --cwd /workspace/meishiagents --agent antigravity --workflow code-change --file ./plans/B.md --idempotency-key issue-123-B

# 简短任务也允许直接携带指令
snow-agent delegate submit --cwd /workspace/meishiagents --agent codex --workflow code-change --task '修复登录失败并补充验证'
```

- `--host` 指定**执行设备**，缺省为 local；跨设备与本地使用同一个 subcommand。

- `--cwd` 是**执行设备上的项目根路径**，同时是默认项目队列隔离边界；目标机解析和规范化路径，避免不同路径别名导致重复队列。跨多个源码仓库的工作区也可以整体作为项目根路径。

- `--file` 是**调用端**可访问的方案文件。Snow 读取内容并安全传输为一次提交的不可变任务输入；无需让远端访问调用端路径。`--task` 是直接文本输入，二者至少提供一项，具体是否互斥由命令规范约束。

- `--agent` 指定执行 Agent；`--workflow` 选择固定步骤模板。默认 Agent 或工作流可由配置确定，但不能静默选择未经授权、未经验证的产品。

- `--idempotency-key` 用于网络重试和外部事件去重；相同提交不得生成两次实际开发任务。

- 提交是**异步持久化操作**；返回 `task_id`、`host`、`project`、`state`、`queue_position`、`workflow` 与查询提示。完成时间不受 CLI 连接生命周期限制。

## 查看任务与项目队列

```bash
snow-agent delegate targets --host main
snow-agent delegate inspect antigravity --host main
snow-agent delegate queue list --host main
snow-agent delegate queue status --host main --cwd /workspace/meishiagents
snow-agent delegate queue pause --host main --cwd /workspace/meishiagents
snow-agent delegate queue resume --host main --cwd /workspace/meishiagents

snow-agent task show task_B --host main --json
snow-agent task logs task_B --host main --follow
snow-agent task events task_B --host main --cursor 100 --json
snow-agent task result task_B --host main --json
snow-agent task cancel task_B --host main
```

- `delegate` 管理委派目标、工作流、提交和项目队列；`task` 管理一次执行实例及其状态、事件、日志、结果和取消。

- `--host` 在任务查询和队列管理中具有同一含义。远端任务 ID 由执行设备负责持久化，不能仅靠备用机缓存恢复。

- `task result` 给出最终摘要、验证结果、提交哈希、产物引用与失败分类；完整日志单独获取。外部 Agent 能持续轮询或消费事件后续统筹。

## 固定工作流

```bash
snow-agent delegate workflow add code-change --file ./workflows/code-change.yaml
snow-agent delegate workflow list
snow-agent delegate workflow show code-change
snow-agent delegate workflow validate code-change
```

`code-change` 是一个完整项目变更任务，而不是单次 Agent 进程调用。默认步骤：

1. **Preflight**：确认项目路径、Agent 能力、Git 状态及工作区没有未归属的变更；发现不安全工作区时暂停而不是自动清理。

2. **Implement**：启动独立的原生 Agent 会话，仅提供本任务方案、必要项目背景和真实源码；保存进程、会话与产物引用。

3. **Validate**：执行项目配置的构建、测试或验收命令并收集退出码；不把 Agent 自述的“已完成”视为验证通过。

4. **Commit message**：将变更摘要交给可配置 Agent 生成提交信息；允许使用低成本模型。

5. **Git commit**：由受控 Git 脚本审查/暂存本任务变更并提交，记录 commit hash；不能误提交用户其他变更。

6. **Finish**：记录完成事件并释放执行权，随后启动本项目下一个已排队任务。

每个步骤应能明确配置执行主体和完成条件。不能无声跳过验证或 Commit；缺少必要条件时明确停止并要求人工处理。

# 项目串行队列与状态语义

- **队列键**：执行设备身份 + 规范化项目根路径；相同项目只有一个活动写入型开发工作流，不同项目可以并行。

- **FIFO**：任务 B、C 连续提交后，B 占用本项目执行权直到整个工作流完成；C 处于 queued。B 成功提交后 C 开始，并使用独立的新会话；C 基于真实文件和 B 的 Git 状态，不继承 B 的冗长对话。

- **失败即暂停**：B 在实现、验证、提交任一阶段失败，或工作区出现无法确认的修改，项目队列进入 paused/blocked；不得继续执行 C。人工检查和修复后通过队列 resume 或任务恢复策略继续。

- **不确定状态**：SSH 断线、Daemon 重启、外部进程失联等不能等同于任务失败或未执行。记录 unknown，核实远端状态/工作区后再决定是否恢复，禁止自动重复开发或二次提交。

- **取消**：排队任务可以直接取消；运行中取消应请求目标 Agent 停止，并确认进程与工作区状态。取消结果不明确时暂停项目队列。

- **持久化**：Daemon 保存任务输入、步骤状态、队列顺序、执行主体、事件游标、幂等键、必要的会话引用与产物。重启后能够查询、恢复或明确阻断，不依赖发起方在线。

- **执行权边界**：Snow 的队列只约束经过 Snow 调度的写入任务，不能阻止用户或 IDE 直接编辑同一目录；Preflight 必须检测 Git/工作区冲突。

# 跨设备执行与架构职责

```text
外部 Agent / Snow Agent / 用户 / Job（IM Loop）
                    |
               CLI 或 MCP
                    |
              Snow 命令层
                    |
              Host / SSH 层
                    |
        主力机 Snow Task Daemon
          |         |          |
    Task Store  Project Queue  Workflow Engine
                                   |
                             Agent Adapter
                                   |
                         本机已登录 Coding Agent
                                   |
                           项目代码与 Git
```

| 模块 | 责任 | 不负责 |
| --- | --- | --- |
| CLI/MCP | 提交、查询、暂停、取消和机器可读结果；使用同一个 Core 契约 | 保持长任务进程存活 |
| Host/SSH | 已注册设备认证、请求转发、上传不可变任务输入、获取结果 | 复制 Agent 业务登录凭据 |
| 目标机 Task Daemon | 持久任务和事件、协调重试与恢复、唯一项目队列权威 | 代替 Coding Agent 写业务代码 |
| Project Queue | 同项目串行、公平排队、暂停/继续、执行权控制 | 规划方案和生成代码 |
| Workflow Engine | 按配置推进 Preflight、Implement、Validate、Commit 等步骤 | 每步靠 LLM 自由判断流程 |
| Agent Adapter | 启动/观察/取消原生 Agent，转换能力与结果，保留原生会话信息 | 假设每个产品支持相同无头接口 |
| Job Scheduler | 周期/事件采集、去重、形成方案并调用 `delegate submit` | 自己实现第二套委派队列 |
| Task Store | SQLite 等本地持久化实现，保存任务、事件、幂等与产物引用 | 在备用机重复维护项目写入真相 |

对于可靠跨设备委派，**项目所在主力机运行 Snow Daemon**；备用机只需通过 SSH 远程提交并查询。普通 `snow-agent exec --host main` 仍可在目标机没有 Snow 的情况下执行，不与持久委派能力混淆。SSH 非交互会话是否能访问某个 Agent 的登录态与图形桌面环境，必须由对应产品调研验证。

# 自动化入口示例

备用机的 Job 执行 IM CLI 拉取消息 → 去重并归并 Issue → 形成可执行方案 → 使用 `delegate submit --host main --cwd <项目>` 提交。主力机按项目队列执行并记录状态。备用机随后使用 `task events/result` 获取结论，决定是否更新 Issue 或向 IM 发出报告。Job 不直接访问主力机项目代码，也不需要持有主力机 Coding Agent 的账号。

# 安全与无人值守边界

- 对目标设备、允许的项目目录、可执行 Agent、命令参数和工作流步骤执行权限检查。SSH host key 必须验证，不自动信任陌生设备。

- 登录凭据留在真实执行设备；测试 CLI 的订阅登录、额度和交互授权能否在非交互/SSH 环境使用，不绕过产品授权或付费限制。

- 默认只能执行明确授权的开发、验证和 Git 操作；危险 Git 操作、生产部署、删除/迁移数据、需要提权或额外认证的步骤应停下等待授权。

- Agent 运行日志可包含敏感数据，应脱敏并按明确边界存储。输出和状态必须能被脚本稳定解析。

- 不将一个产品在桌面上可操作推断为可无人值守委派；未通过接入验收的 Agent 不出现在可用目标列表。

# 验收场景

1. 在同一项目连续提交 B、C，立即获得两个不同 Task ID；B 实现、验证、Git 提交全部成功后才开始 C。

2. C 的 Agent 是独立会话，读取 B 已提交的源码；不需要人工再次发送 C。

3. B 验证失败、工作区污染或远程状态不明时 C 不会启动；项目状态可查询、可人工恢复。

4. 两个不同项目的委派能各自推进，不相互占用队列。

5. 备用机通过 SSH 提交主力机本地项目任务，断开 SSH 后主力机仍能执行、查询并保存结果；SSH 重试同一幂等键不重复执行。

6. 任务与队列能够经 Daemon 重启恢复；失联执行绝不直接当作未运行而重试。

7. 固定工作流能使用不同 Agent 分别承担实现与生成提交信息，最终 Git 操作由受控命令执行。

8. CLI、MCP 与未来 Snow 自有 Agent 共享相同能力和结果契约；任意兼容外部 Agent 仅通过 Help 就能发现用法。

# 接入调研依赖

Codex、OpenCode、Antigravity、Claude Code 分别验证 CLI 的被委派能力；Zcode 仅验证桌面应用能否作为受控委派执行端。调研需提供真实运行命令、结果格式、登录/订阅行为、SSH/无人值守能力、任务恢复与停止、适配器输入输出和可复现实验。Snow 依据证据决定各 Adapter 能力矩阵、可用目标和降级策略，不能先把未验证能力写成既有事实。
