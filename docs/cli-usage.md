# snow-agent 使用指南

snow-agent 在本地或已注册的 SSH 设备上执行命令，复用目标机用户的登录态；跨设备时把开发方案提交给项目所在设备的原生编码 Agent（Codex / OpenCode / Claude Code / Antigravity CLI / ZCode / Cursor）持久执行：同项目任务串行排队，Agent 独立实现并自测，通过 CLI 受控提交 Git。

所有命令都有离线分层 `--help`，`--json` 输出机器可读结果。本指南按工作流展开：先跑通命令，再看字段和错误处理。

## 通用约定

- **命令名**：安装后 `snow` 与 `snow-agent` 指向同一 CLI（帮助与示例统一写 `snow-agent`，可互换）。
- **帮助**：任何层级 `--help`，如 `snow-agent host add --help`；加 `--json` 输出机器可读的能力对象（`snow-agent host add --help --json`）。帮助离线可用。
- **结构化结果**：子命令支持 `--json`（放在子命令路径后），stdout 输出恰好一个 JSON 对象，成功为 `{"schema_version":1,"ok":true,...}`，失败为 `{"schema_version":1,"ok":false,"error":{"code","message","next_steps"}}`。
- **退出码**：确认的业务退出码原样保留；Snow 自身失败为 1；超时或中断等结果不确定为 2。
- **配置**：存储在 `~/.snow-agent/`（目录 0700、文件 0600），可用环境变量 `SNOW_AGENT_CONFIG_DIR` 指定其他位置。

## 更新安装

`snow upgrade` 把当前这条命令所属的安装更新到 PyPI 最新稳定版。`snow-agent upgrade` 与它相同。

```bash
snow upgrade                 # 有新版本则安装；已是最新则不改动
snow upgrade --check         # 只比较版本
snow upgrade --check --json
```

- `pip` 安装使用当前解释器的 `python -m pip install --upgrade snow-agent`（用户目录安装加 `--user`；解释器被标记为外部管理时加 `--break-system-packages`）。`pipx` 安装执行 `pipx upgrade snow-agent`。`uv tool` 安装执行 `uv tool upgrade snow-agent`。
- 版本检查只访问 `https://pypi.org/pypi/snow-agent/json`，不接受包名、版本号或索引 URL，也不使用 sudo。
- 源码 editable、本地路径或 VCS 安装不会被 PyPI 包覆盖。`uvx` / `uv tool run` 没有持久安装；发现新版本时返回 `upgrade_ephemeral`，下一步是 `uvx --refresh snow-agent`，或先 `uv tool install snow-agent`。
- 安装成功后当前进程仍是旧版本，需要新开一条命令。daemon 正在运行时，先 `daemon stop` 再 `daemon start`，调度器才会用新代码；已经在跑的 Worker 会把当前轮次跑完。
- `--json` 成功对象包含 `version`、`latest_version`、`installed_version`、`update_available`、`updated`、`installer`、`can_upgrade`、`blocker`、`checked_only`、`restart_required`、`daemon_running`、`next_steps`。有新版本但不能自动替换时，`--check` 仍成功退出，`can_upgrade` 为 false，`blocker` 为 `upgrade_editable`、`upgrade_unmanaged`、`upgrade_ephemeral`、`upgrade_not_installed` 或 `upgrade_tool_missing`。

## 初始化与目标设备

```bash
snow-agent init                                    # 创建用户级配置（已存在则跳过）
snow-agent host add main --ssh user@192.168.1.10   # 注册 SSH 目标（认证沿用标准 SSH 配置）
snow-agent host test main                          # 检查连接、非交互认证与目标执行环境
snow-agent host list                               # 已注册设备
snow-agent host show main                          # 单个设备详情
snow-agent host remove main                        # 删除（仍被 command 引用时拒绝）
```

`host test` 只跑 snow-agent 自身的探测，不执行业务命令；通过不代表业务 CLI 已登录，业务登录态用该 CLI 自己的非交互命令确认。

## 可选：向各 Agent 安装 snow Skill

会加载 Skills 的调用方往往不知道 snow-agent 的存在。`skill` 写入一份极薄的发现用 Skill（名字 `snow`）：说明可用 snow-agent 委派其他 Agent，列出明确的 `--agent` 取值，并引导去各命令 `--help` 自学具体调用。不安装也能完整使用 CLI。固定正文在包内 [`src/snow_agent/skills/snow/SKILL.md`](../src/snow_agent/skills/snow/SKILL.md)（可人工 review）；安装时只替换其中的动态占位符（已交付委派目标列表）。

```bash
snow-agent skill                         # 安装到全部六个已交付目标（五个文件）
snow-agent skill cursor                  # 只装 Cursor；与 Codex 共用同一文件
snow-agent skill codex opencode --json   # 多个 Agent；结构化结果
```

| Agent | 写入路径 |
| --- | --- |
| `codex` | `~/.agents/skills/snow/SKILL.md`（与 `cursor` 共用） |
| `opencode` | `~/.config/opencode/skills/snow/SKILL.md` |
| `claude-code` | `~/.claude/skills/snow/SKILL.md` |
| `antigravity` | `~/.gemini/config/skills/snow/SKILL.md` |
| `zcode` | `~/.zcode/skills/snow/SKILL.md` |
| `cursor` | `~/.agents/skills/snow/SKILL.md`（与 `codex` 共用） |

默认安装返回六条结果、五个不同文件。同一路径在一次调用里只写入一次；`created` / `updated` 由写入前该文件是否存在决定，共用该路径的所选 Agent 状态相同，与参数顺序无关。`installations` 按所选 Agent 返回 `agent`、`path`、`status` 和 `shared_with`（同一路径上的其他受支持 Agent；独立路径为空数组）。共享关系来自路径映射，不限于本次选择，也不探测对方程序是否安装。默认结果中 `codex.shared_with` 为 `["cursor"]`，`cursor.shared_with` 为 `["codex"]`。只安装其中一个时仍标明共用，但不返回未选择的另一条记录。

文本输出按所选 Agent 数汇总。首次默认安装里的共享项为：

```text
Installed snow Skill into 6 agent(s):
  codex: ~/.agents/skills/snow/SKILL.md (created; shared with cursor)
  cursor: ~/.agents/skills/snow/SKILL.md (created; shared with codex)
```

实际输出还包含其余四个 Agent 的路径与状态，以及 next 指引。Skill 正文仍列出全部可委派目标。重复执行覆盖同名 `SKILL.md`（文件已存在时状态为 `updated`）。未知 Agent 在任何写入前失败。

## 一次性执行与可复用命令

```bash
# 本地执行，无需任何配置
snow-agent exec -- git status

# 在目标设备执行（--cwd 是目标机上的路径；-- 后面的 argv 原样传递，不走 shell）
snow-agent exec --host main --cwd /workspace/repo --timeout 30s --json -- git status

# 反复调用的 CLI 注册后复用
snow-agent command add meishi --host main --bin /opt/homebrew/bin/meishi
snow-agent command check meishi                    # 只做解析与可执行性检查
snow-agent command run meishi -- unread            # 按注册配置执行
```

文本模式下远端输出实时转发到本地 stdout/stderr；`--json` 时 stdout 只有一个结果对象（含 exit_code、stdout/stderr、truncation 标记与 error）。

## 委派：把开发方案交给原生 Agent 持久执行

委派把一份方案（plan）变成执行设备上的持久任务：原生 Agent（Codex / OpenCode / Claude Code / Antigravity CLI / ZCode / Cursor）在独立会话中校准方案、实现并自测，再由同一会话上报 commit message，通过 CLI 提交 Git，全程不依赖调用方在线。

### 1. 启动调度并确认目标可用

在**项目所在设备**上：

```bash
snow-agent daemon start      # 后台单实例调度器；已运行则原样报告
snow-agent delegate targets  # 列出当前设备可用的委派目标
```

`delegate targets` 只列出已交付且探测通过的目标；不可用时给出 `unavailable_reason`（如未安装、版本不在已验证基线、未登录），不需要额外诊断命令。已交付目标为 `codex`、`opencode`、`claude-code`、`antigravity`、`zcode`、`cursor`，探测要求与差异：

| 目标 | 探测要求 | 执行差异 |
| --- | --- | --- |
| `codex` | 已安装且版本在已验证基线（0.166.x/0.167.x）、`codex login status` 已登录 | 以 `--dangerously-bypass-approvals-and-sandbox` 关闭审批与沙箱（与本机人工全权限用法一致），任务目录经 `--add-dir` 注入 |
| `opencode` | 已安装且版本在基线（1.18.x/1.19.x）、已存储登录凭据 | 无凭据会静默落到匿名免费模型，故探测明确拦截；启动显式传 `--auto` 自动批准 ask（与人用全权限一致，不依赖配置白名单）；模型由登录凭据自动选择 |
| `claude-code` | 已安装且版本在基线（2.1.204/2.1.269）、`claude auth status` 已登录 | 鉴权复用本机 `claude` 配置的登录态；以显式 `--permission-mode bypassPermissions` 全放行执行 |
| `antigravity` | 已安装且版本 ≥1.5.3、`agy` 有可用凭据 | 以 `--dangerously-skip-permissions` 全放行执行 |
| `zcode` | ZCode Desktop 内置 CLI（0.17.x，经 `doctor` 探测）、`node` 运行时、桌面账号凭据及已连接的 Coding Plan；使用任务独立配置的最小 ping 通过 | 默认优先当前可用的 Start Plan，其次桌面所连接的智谱 Coding Plan；不回退到 OpenAI/MiniMax。复用桌面包的凭据服务和项目令牌客户端；模型与思考强度随任务固定，不改共享默认项。需要完整 macOS Desktop 安装；非标准 CLI 位置用 `SNOW_ZCODE_CJS_PATH` 指定，但须保留对应 Desktop 资源目录。ping 消耗一次最小模型调用 |
| `cursor` | Cursor Agent CLI（`cursor-agent`/`agent`，版本 ≥2026.11.13，经 `about`/`--version` 指纹）、`agent status --format json` 已登录或环境变量 `CURSOR_API_KEY` 非空 | 无头 `--print --output-format stream-json --force --trust` 全放行；`--workspace` 指向项目、`--add-dir` 注入任务目录；优先解析 `cursor-agent` 或 `SNOW_CURSOR_AGENT_PATH`（避免 PATH 上其它名为 `agent` 的程序）；不调用 `create-chat`（验证版本上会挂起） |

ZCode 使用实时 Start Plan 余额接口判断免费模型，不用 `coding-plan-cache.json` 决定可用性，也不按固定夜间时段推断。免费套餐不可用或查询失败时尝试已连接的 Coding Plan；`delegate targets` 的 ping 详情显示本次选择与 Start Plan 状态。`task show` 的 `model_selection` 显示源供应商、执行用的任务供应商、模型、思考强度及免费套餐查询状态。Coding Plan 模型沿用该账号的默认模型（未指定时用 `GLM-5.3-Flash`），思考强度沿用默认值（缺省 `high`）。运行中额度失败按 `agent_failed` 阻塞，不自动换供应商重做代码。

实现、补报及提交续接保持同一任务选择；已固定的 Start Plan 后续不可用时明确失败，不悄悄切换套餐。旧任务没有任务选模记录时拒绝直接续接，须先核查残留改动再提交新任务。每轮请求凭据只写入权限受限的临时配置，进程正常结束或取消后清理；中断 Worker 的残留配置在下一次启动该任务时清理。共享账号默认项不变，项目令牌的正常刷新由 ZCode 原生客户端处理。

```text
$ snow-agent delegate targets
Delegation targets:
  codex  available
  claude-code  available
  opencode  available
```

### 2. 提交方案

```bash
# 方案文件在调用端读取，作为不可变快照传输（UTF-8，最大 256 KiB）
snow-agent delegate submit --cwd /workspace/repo --agent codex --file ./plans/B.md

# 简单任务直接写文字；--file 与 --task 二选一
snow-agent delegate submit --cwd /workspace/repo --agent codex --task '修复登录失败并补充测试'

# 指定模型三元组（先查目录再指定；也可只指定其中一部分）
snow-agent delegate models --agent codex
snow-agent delegate submit --cwd /workspace/repo --agent codex \
  --model gpt-6.1-sol --reasoning high --file ./plans/B.md

# OpenCode 的模型带供应商前缀；Cursor 支持 fast 档
snow-agent delegate submit --cwd /workspace/repo --agent opencode \
  --model opencode-go/glm-5.3 --reasoning low --task '...'
snow-agent delegate submit --cwd /workspace/repo --agent cursor \
  --model grok-4.7 --reasoning high --fast --task '...'

# 备用机提交到主力机（主力机需已运行 daemon）
snow-agent delegate submit --host main --cwd /workspace/repo --agent codex \
  --file ./plans/B.md --idempotency-key issue-123-B
```

- `--cwd` 是**执行设备上**的项目根目录，按执行端真实路径规范化后作为队列边界；项目可以是单仓库或多独立仓工作区。
- `--workflow` 可省略，默认且唯一支持 `code-change`，传其他值返回 `unsupported_workflow`。
- `--idempotency-key` 在执行端去重：同键同输入返回原任务，同键不同输入返回 `idempotency_conflict`。跨设备重试（连接断开、响应丢失）自动复用同一请求标识，不会创建第二个任务。
- 提交成功立即返回 `task_id`；执行设备没启动 daemon 时返回 `daemon_not_running` 并提示先 `daemon start`。

#### 模型选模（--provider / --model / --reasoning / --fast）

- `snow-agent delegate models --agent AGENT [--host HOST]` 返回该目标在执行设备上的规范化目录（供应商分组、模型 id、每个模型的思考强度档位、fast 支持与账号默认值），模型 id 以目录列出的原样值传入 `--model`。查询失败以 `agent_catalog_unavailable` / `agent_binary_missing` 结构化报错。
- 四个选项全部省略时，目标 Agent 沿用它自己的当前模型（通常即用户上次选择的模型）；ZCode 例外，始终由账号套餐逐任务固定，不接受任务级选模选项（传了返回 `model_selection_unsupported`）。
- 逐目标参数映射与差异：

| 目标 | provider | model | reasoning | fast |
| --- | --- | --- | --- | --- |
| `codex` | `--provider`（自定义 provider 时） | slug 原样 | `model_reasoning_effort` | 支持（priority 速度档） |
| `opencode` | 必须成组：`--provider X --model Y` 等价 `--model X/Y` | `provider/model` | `--variant` 档位 | 不支持 |
| `claude-code` | 不接受 | 别名或全名透传 | `--effort` 档位 | 不支持 |
| `antigravity` | 不接受 | 目录 id（可带强度后缀） | 基础 id 时传 `--effort`；后缀 id 再传不同档位会被拒绝 | 不支持 |
| `cursor` | 不接受 | 基础 id | 与 `--fast` 组合成目录 id（如 `grok-4.7-high-fast`）；组合结果不在目录启动前拒绝 | 支持（`-fast` 后缀） |
| `zcode` | 整体不接受 | 整体不接受 | 整体不接受 | 整体不接受 |

- 指定的选模随任务持久化（`task show` 的 `model_selection_request`），实现、补报与提交续接各轮一致；目录可读的目标在轮启动前校验，未知模型/档位以 `agent_model_invalid` 阻塞并给出 `delegate models` 指引，不会烧一轮模型调用才发现。
- 执行端 daemon 需升级到支持选模的版本并重启后，任务级选模才生效；旧 daemon 会忽略选模参数，客户端按提交回执缺字段检测并报 `executor_model_selection_unsupported`（附取消与升级指引）。
- Claude Code 无头无目录（`delegate models` 标注 `static-help`），选模值透传，实际生效模型看轮次回执的 `modelUsage`。

### 3. 跟踪进度与结果

```bash
snow-agent task list --cwd /workspace/repo          # 项目内队列（序号、状态、阶段、blocked_by）
snow-agent task show t-0000000000000000 --json     # 单任务全景
```

`task show` 的关键字段：

| 字段 | 含义 |
| --- | --- |
| `state` | `queued` / `running` / `blocked` / `unknown` / `completed` / `cancelled` |
| `stage` | `preflight` → `implement` → `commit` → `finalize` |
| `queue_position` / `blocked_by` | 项目内排队位置 / 挡住本任务的更早任务 |
| `session` | 原生 Agent 会话 ID、所在设备与按目标给出的查看指引（codex 用 `codex resume <id>`，opencode 用 `opencode export <id>`，claude-code 用 `claude --resume <id>`，antigravity 的会话存于执行设备 `~/.gemini/antigravity-cli/conversations/`，zcode 用 `node <zcode.cjs> --resume <id>` 且会话数据在执行设备 `~/.zcode/cli/db/db.sqlite` 与 `~/.zcode/cli/log/` JSONL，cursor 用 `agent --resume <id>` / `cursor-agent`） |
| `plan_adjustments` | 方案校准记录（Agent 对照最新源码的调整说明；`no_change` 标记无需改码） |
| `validation` | Agent 上报的自测结论（`source: agent`、`status: passed`、`summary`） |
| `commits` | 每个仓库的 parent → head 提交哈希；无变更时记录 `no_change` |
| `error` / `next_steps` | 阻塞原因与下一步建议 |

外部流程用 `task show --json` 轮询即可获得进度与最终结论，无需保持连接。

### 4. 取消与恢复

```bash
snow-agent task cancel t-...    # 排队任务直接取消；运行中任务记录取消意图并停止 Agent
snow-agent task resume t-...    # 核实事实（进程/上报/Git）后从确认的阶段续接
```

- **取消**：运行中取消会先停止 Agent 并确认写入停止；工作区留有未提交变更时任务转为 `blocked`（`cancel_residual_changes`），人工处理后 `resume` 完成收尾——Snow 不会自动清理、回滚或提交残留。
- **恢复**：`resume` 先核实进程、上报与 Git 再续接同一会话。Agent 自测失败或进程失败时，解决原因后恢复实现；Git hook 或多仓库提交失败时，修复原因后恢复上报，已完成的仓库不会重复提交。缺少已持久化的原生会话句柄时，恢复返回 `resume_not_ready`（`no_session_to_resume`）。`queued/running/completed/cancelled` 状态不能 resume。因写入停止核验超时进入 `blocked`（`agent_processes_alive`）的任务在进程组仍存活时保持阻塞；进程组退出后 Daemon 自动按同一核实表 requeue（已有有效 `committed` 报告则直接进入 `finalize` 并复用原提交），无需人工 `resume`。
- **工作区一致性**：实现上报自动记录实际变更与候选树；提交时必须保持内容、HEAD、分支与仓库身份一致。自测产生的临时文件应按项目规则忽略或处理后再报，实现上报的 `no_change` 必须与实际 Git 状态一致。

正常轮次结束但 Agent 漏报时，Snow 自动续接**同一会话**补报，每阶段连续自动补报最多 2 次；超限或真实失败转 `blocked` 并说明原因。同项目任务严格按提交顺序串行，前序任务未完成（含 blocked/unknown）时后续保持排队并展示 `blocked_by`；不同项目并行，重叠仓库不并发写入。

### 5. 阶段上报（由执行 Agent 调用）

提示词以英文提供目标、研发要求和上报入口。Agent 先运行 `snow-agent task report --help` 获取字段与示例；帮助离线可用。实现前必须对照当前代码审视方案，保持目标和验收标准，按代码现状调整实施细节；实现中自测通过，并同步相关测试、文档和指令等 harness，不修改原方案，不自行运行 `git commit`。

命令为 `snow-agent task report TASK_ID --stage implemented|committed --evidence-file FILE`，只在当前任务轮次环境中有效。`SNOW_TASK_ID` 是任务标识，`SNOW_TASK_DIR` 是绝对任务目录；报告文件须在该目录内，为 UTF-8 JSON，最大 256 KiB。授权绑定任务、轮次和阶段；校验与阶段动作成功并持久化后才返回 `accepted`。报错会指明缺失或不符内容及修复建议，可在当轮修正后重报。

实现阶段报告示例：

```json
{"schema_version":1,"summary":"已完成方案","plan_adjustments":"已对照当前代码审视，无需调整","tests":"pytest 全部通过","tests_passed":true,"no_change":false}
```

`summary`、`plan_adjustments` 和 `tests` 必须为非空文本，`tests` 说明执行过的自测及结果，`tests_passed` 必须为 `true`，`no_change` 为布尔值且与全部仓库实际状态一致。CLI 自动采集仓库变更并记录提交依据，通过后直接进入 `commit` 阶段。`task show.validation` 展示 Agent 的自测陈述及来源。

提交阶段报告示例：

```json
{"schema_version":1,"commit_message":"feat: 完成方案要求"}
```

`commit_message` 必须为非空文本，最大 64 KiB，准确概括当前改动；这一阶段不再改代码或原方案。CLI 校验工作区与已接收的实现一致后直接提交并记录哈希。无变更任务仍需说明结果，不创建空提交。相同报告重复调用返回同一回执，已接收轮次不接受不同内容；多仓库部分提交失败后重报会核对并跳过已提交仓库。

升级后既有任务和历史记录保留。已完成旧流程校验的任务可复用其 Git 快照继续提交；尚未取得有效快照的任务续接实现轮，由 Agent 按当前帮助完成上报。

## Daemon 管理

```bash
snow-agent daemon start     # 启动（单实例；已在运行则原样报告 pid）
snow-agent daemon status    # 运行状态、各状态任务计数与活动任务
snow-agent daemon stop      # 停止调度；运行中的任务 Worker 继续完成当前轮次
```

Daemon 重启自动恢复中断任务（依据 SQLite 中的持久记录核实进程、上报与 Git 状态），不重复执行或提交。诊断日志位于配置目录 `logs/`（`daemon.log`、`worker-<task_id>.log`），只记录阶段转换与调度事件。

## 常见错误与处理

| 错误码 | 场景 | 处理 |
| --- | --- | --- |
| `daemon_not_running` | 提交时执行设备未运行 daemon | 在执行设备 `snow-agent daemon start` |
| `unsupported_workflow` | `--workflow` 传了非 `code-change` | 省略该参数 |
| `idempotency_conflict` | 幂等键复用但输入不同 | 一个逻辑提交一个键；取回原任务用原输入 |
| `host_not_found` | `--host` 未注册 | `snow-agent host list` 检查后注册 |
| `task_not_found` | 任务 ID 不存在 | `snow-agent task list` 查 ID |
| `invalid_task_state` | 对 completed/cancelled 任务 cancel/resume | 用 `task show` 查看终态结果 |
| `resume_not_ready` | 核实未通过（如 Agent 进程仍存活） | 按 error 详情处理后再 resume |
| `transport_failed` | SSH 会话中断，结果未知 | 相同幂等键/请求重试即可，执行端状态不被破坏 |
| `timeout` | 同步 exec 超时 | 到执行设备上确认命令是否仍在运行 |

每个错误都带 `next_steps` 建议；`--json` 模式下结构化返回，适合外部 Agent 自行恢复。

## 规划中的命令

`job`（定时/事件调度）、`config`、`doctor`、`mcp`、`agent` 已在命令树声明但未实现，调用返回结构化 `not_available`。`_rpc` 是委派 SSH 传输的内部入口，不面向日常调用。
