# Agent 工作指令

## 1. 项目整体架构

### 背景与目标

`snow-agent` 是面向本地与跨设备场景的轻量级 Agent 协同与自动化编排工具（单一本地 CLI + 可选 Daemon；安装后 `snow` 与 `snow-agent` 为同一入口），旨在解决多设备与多 AI Agent 之间的能力调用、任务调度与协同委派问题：

- **跨设备协同与本地命令执行**：被调用方以 `daemon start --port` 在局域网监听并输出 `http://<ip>:<port>` 地址；调用方 `host pair` 发起配对、由被调用方本机浏览器确认后获得长期调用凭据。凭据与调用方 IP 绑定，任一不满足即拒绝；未配对请求得不到任何可用信息。两个方向各自独立配对、互不隐含授权。本地与跨设备的任意命令执行通道（原 SSH 方式）已移除：`exec` 与 `command` 只在本机执行，跨设备只开放委派与任务操作。
- **可复用资源与自动化调度**：将目标设备（`host`）、可执行命令（`command`）与定时/事件任务（`job`）作为确定性资源管理，支持数据采集、确定性规则粗筛与后续动作编排。
- **异步任务与跨 Agent 委派**：通过独立于单次调用生命周期的持久异步任务（`task`）管理长耗时执行与状态查询；跨 Agent 委派（`delegate`）把任务交给执行设备上的原生编码 Agent 持久执行，不预设固定主 Agent。`--workflow coding`（默认，兼容旧名 `code-change`）是代码变更闭环：若启动前工作区已有未提交改动（如方案文档），preflight 先调用该任务的 Agent 在独立轮次中原样提交并由 Snow 校验，再冻结基线进入实现与受控提交；交付落在提交时原工作区检出的命名分支上，隔离 worktree 的提交在结项前由 Snow 合回该分支，同一仓库公共目录上的同一分支串行排队；`--workflow free` 只把提示词交给所选 Agent 运行（Worker 在原文后追加固定上报说明），不要求干净工作区、不进入提交阶段、不创建 git commit；本机 `task report TASK_ID --stage done --summary` 不依赖 socket 即可结项，进程成功退出且尚未上报时同样结项。两种流程都覆盖已交付的全部目标。内置 Agent Loop（`agent`）已交付：models.yaml 模型配置（含多供应商 `providers` 段、TUI 首跑向导与非交互 `agent providers` / `agent setup --api-key-stdin`：向导供应商页打开即显示随包主流供应商精选目录、不等待网络，models.dev 容错目录在后台加载并补齐模型元数据，过滤命中时在「More from models.dev」下列出非精选目录供应商，精选行的端点事实以有效目录记录为准、否则回退随包端点数据，目录缓存 7 天内离线直读、过期经 ETag 条件刷新、刷新失败回退旧缓存并按 1 小时退避；选定带思考档位的模型后先确认思考强度，首跑保存同时写入 `default_model` 与 `default_thinking`；聊天内 `/connect` 保存后把当前会话切换到所选模型与思考强度并记住为新会话默认，失败保持原模型；模型清单优先取供应商自身 `/models` 端点并按生命周期与最新一代收敛排序（唯一例外是 MiniMax 第一方目录供应商下 `MiniMax-M2.7` 按原 id 保留：供应商已下线该模型但对老套餐照旧服务并按原套餐计费，其他已淘汰模型与其他供应商不适用），目录供应商按 id（含大小写不敏感）或 base URL 解析以补齐元数据）+ 协议中立会话历史与工作区文件工具循环（Glob/Grep/Read/Write/Edit/Bash，支持文件改写与 Shell 执行；Glob / Grep 的文件发现遵守 `.gitignore` 且 `.git` 永不进入，六个工具与 WebFetch 的结果在编码请求时由结果信封转成纯文本送达模型（信封仍是历史、轮次事件与 TUI 的数据），工具名与参数按其他 Agent 的习惯写法纠偏并在结果 `note` 中说明；Bash 的 `timeout` 为前台等待秒数 1–600 默认 30，超前台等待后由 `core/agent_background.py` 转后台继续运行、硬上限 24 小时，完成后自动交付自包含结果给模型，运行中在安全步进点注入、空闲时与排队消息按发生先后开新轮、随失败/取消轮回滚不丢失并在后续轮次重交付；`ctrl+c` 只终止当前轮自己转后台的命令而保留此前轮次的后台命令，退出/切会话全部终止，恢复会话告知模型此前未完成后台命令已不存在；TUI 提供转后台与完成的追加记录、运行中后台命令计数与摘要，以及 `/bg` 实时预览和停止操作；`agent run` 与 Goal Worker 在返回或验收前等待后台结果交付，验收命令保持严格超时终止）+ 联网工具 WebFetch / WebSearch（抓取网页并转为可读文本，正文超过 48 KiB 时把已读取的完整文本落盘到配置目录 `web-fetch/`，结果给出保存路径与续读 offset、模型用 Read 接着读；搜索经以组件登记的 provider 执行，本期接入 Exa 与 Tavily，凭据保存在配置目录 `search.yaml`，默认 provider 因服务故障失败时在同一次调用内自动切换，工具参数与结果形态与 provider 无关）+ Skills 能力体系（项目/全局/内置三层 skill 目录与覆盖优先级，随包内置 skill 自动物化到配置目录 `builtin/skills/`（含已渲染的 `snow` 模板），`SKILL.md` 可为指向普通文件的符号链接；会话注入名称、来源、`SKILL.md` 路径与描述，模型按需用常规文件工具读取正文与配套文件；`/{skill-name} [参数]` 由 Snow 解析并把 skill 正文与参数交给当次任务，`/` 候选列出各生效 skill 及来源；内置 `skill-creator` 指导用文件工具创建或更新 skill，`snow` 指导经 CLI 委派与管理任务；`/search` 通过内联选择器录入或更换搜索供应商密钥，保存后对当前会话即时生效）+ `agent chat` TUI（对话以内联方式追加到终端滚动缓冲，可回看先前的命令输出；`/model` 按供应商分组选模型与思考强度（列表项只展示不带供应商命名空间的模型名，思考页只列真实档位，带思考选项的模型始终落在具体档位：`medium` 优先，否则取第一个档位），切换模型或思考档位时保留会话上下文和当前页面，只追加切换提示并更新状态区（失败或无变更时保留原模型；成功切换把所选模型与思考档位写入 models.yaml 的 default_model 与 default_thinking，下次不带 --model 的新会话沿用，--continue 与 --session 仍用该会话自己的记录）；ctrl+o 工具详情与 ctrl+t Final-only 只看结论两个开关不向对话打印说明、只更新视图状态：ctrl+t 只作用于之后的输出（已写入滚动缓冲的行不受影响）；ctrl+o 统一切换当前会话全部轮次的思考、活动分组、独立工具与 Goal 详情，后续输出沿用选择。有可展开内容时，展开和收起都在终端常规缓冲区内清屏并重绘整段会话（`CSI 2J` + `CSI 3J` + `CSI H`），保持输入焦点与原生滚动。分组超过视口时保留正在更新的思考和工具调用，按调用顺序原位更新结果。恢复会话按持久化中立消息的部件顺序重建详情。同一轮内连续的思考与模型工具调用在实时页面上聚合成单个活动分组（运行中展示动态步数、耗时、最新思考预览及最近工具的滑动窗口，进入正文、Steer、卡片或结项时自动收折为分类步数摘要并在存在文件变更、命令结果、后台或中断项时附带关键结果摘要，纯思考无工具时保持单条思考记录，按 ctrl+o 可随时按时间顺序完整展开或收起全部思考与工具详情）；shift+tab 在空闲边界切换 Auto（默认，完整工具集）与只读的 Plan 会话模式（运行中不切换、只提示；`/new`、`/clear`、`/project`、`--continue`、`--session`、`/resume` 进入的会话一律 Auto，`agent run` 无 Plan 模式；状态区以 `auto`、`plan` 标明模式，终端空间有限时仍可确认 Plan 模式）：Plan 下工具暴露与实际执行两层都只保留 `Glob` / `Grep` / `Read`、`WebFetch` / `WebSearch`、`HistorySearch` / `HistoryRead` 与只读 `Subagent`（其余调用返回 `tool_not_allowed`），会话上下文声明 Plan 模式，不启动也不恢复 `/goal`；另开放仅 `agent chat` Plan 会话提供的 `AskUserQuestion`（1–4 问、单选 / 多选 / 自由输入，回合停驻在内联卡片上、作答后同回合继续，`esc` 或 `ctrl+c` 从选项列表取消并把 `cancelled` 返回模型）与 `SubmitPlan`（先打印方案正文再弹确认卡片：批准并在同回合内切到 Auto 实现、批准并切到 Auto 只把方案写入建议路径、或留在 Plan 带反馈继续修改），卡片打开前实时页面先写进滚动缓冲，问答与决定摘要留在转录中，二者经 `core/agent_plan.py` 的 `InteractionChannel` 让工具线程停驻等待宿主回传；错误块在任何过滤下必打印；思考按事件顺序显示，折叠时跟随最新非空逻辑行，连续换行时合并待显示内容。启动时展示版本、当前模型与思考档位、工作区和 Git 分支，模型名不带供应商。聊天提供待发预览、斜杠候选、会话活动状态和耗时，工作区路径用 `~` 缩写家目录。实时内容超出视口容量时，最旧的对话块按顺序写入滚动缓冲，退出时写入剩余内容；会话内 Steer / Queue / Stop 三元输入控制：运行中 enter 通过 `SessionInbox` 排队，显示 `queued`；空草稿再次 enter 将最新待发消息切换为 Steer，显示 `steering...：原文`。未完成的模型响应立即让位给携带纠偏的新请求，模型请求发出前已 pending 的 Steer 随该请求注入，工具批全部配对后注入并发出 `SteerInjected`；携带纠偏的请求首次返回非空白思考、正文或工具调用时切回普通用户消息，Final-only 下同样生效，再次限额时显示重试时间；等待模型限额重试时 Steer 立即结束等待并当场重试（同一限额的短等待按原期限重新挂起，不消耗自动重试次数），限额暂停的请求由空草稿 enter 提升待发消息后以 Steer 续接，`/model` 换模型后改在新模型上续接且不沿用旧模型的期限与重试预算；ctrl+n / `/queue` 排队待发、ctrl+p / `/steer` 提升队头为 Steer，空闲边界 Steer 优先于 Queue 逐条开新轮；ctrl+c 中断执行与待发项完全正交并进入暂停态，注入后随失败/取消轮回滚的 Steer 经 `rolled_back_steers` 告知；以上均为内置会话内存控制，不持久化、与委派 Task-FIFO 无关）/ `agent run` 前台执行并交付后台结果；每轮完整结束即原子持久化到配置目录独立的 `agent_sessions.sqlite3`（与委派任务库 `tasks.sqlite3` 完全隔离，`core/agent_progress.py` 记录已配对的工具结果、改动与检查，模型决定继续调用工具或给出最终回答。普通失败/取消轮次与空会话不落盘，模型限额保存已配对的请求及期限，续接沿用工具结果（聊天中暂停的请求可换模型续接），动态 primer 不入库、启动或恢复时实时重建），`agent chat` / `agent run` 支持 `--continue`（恢复该工作区最近会话）与 `--session <id>`（校验会话工作区绑定，普通会话在原模型被移除时回退默认模型，待恢复请求使用原模型），跨进程经 `session_locks/` 独占锁互斥（占用报 `session_in_use`，持锁进程崩溃由内核自动释放）；`agent sessions list|show|delete` 离线管理持久化会话（键集分页与 `--cwd` 过滤），TUI `/project` 可搜索本地 Git 仓库并在所选仓库根目录开启新会话（空缓存时后台扫描，`ctrl+r` 手动刷新，已保存会话保留原工作区绑定），`/sessions`、`/resume [ID]`（无参打开当前工作区的历史列表，按标题、摘要或模型过滤；左右翻页，上下跨页选行）逐轮回放全部已保存的聊天转录，缺少转录的轮次从完整协议中立历史重建；聊天内 `/resume` 成功时先将原对话滚入终端原生滚动缓冲，再标明恢复的会话并回放目标历史，可见区保留目标会话最新轮次与输入区，取消或失败时仍可继续原会话；`/new`、`/clear` 保留磁盘历史并重置当前会话界面，将原对话滚入 scrollback 并保留已打印行；OpenAI 与 Anthropic 协议分别经官方 `openai` / `anthropic` SDK（共用单一 `httpx2` 传输栈）承载：`openai` 协议按 base URL 分路由，命中随包端点表 `wire_api: responses` 的 OpenAI 第一方端点走 Responses API（第一方模型在 Chat Completions 上拒绝「函数工具 + 推理」），其余走 Chat Completions；思考强度参数按内置映射数据与 `models.yaml` 的 `thinking_params` 覆盖翻译；OpenCode 网关（`opencode.ai/inference/...`、`opencode.ai/zen/...`）请求自动携带每个会话稳定的 `x-opencode-session`（主会话沿用持久化会话 id，恢复会话保持不变；独立子会话各有自己的值，`headers` 显式配置优先）；第一方供应商缺少目录 api 时，base URL 与协议由随包端点表兜底，目录带 api 时以目录为准。Token 用量与上下文占比可观测性已交付：OpenAI Chat Completions 流式默认带 `stream_options`（400/422 拒收自动单次降级）并采集末尾 usage 帧，Responses 流采集 `response.completed` 帧 usage，Anthropic 合并 `message_start`/`message_delta` 并按 `input + cache_read + cache_creation` 归一化输入；统一 `TokenUsage` 经 `UsageUpdated` 与终态事件透传，失败/取消回滚历史时占用回退而累计保留；`AgentSession.usage_snapshot` 与 `needs_compaction(threshold)` 反映已发生请求的占用情况。每次调用适配器前，`core/agent_context.py` 按当前模型窗口、有效消息和可用工具定义生成独立请求视图，预估输入并标记完整工具批之间的候选切点。预估不计费用。当前占用或预计输入达到窗口 80% 时，优先在请求视图中精简已被后续模型步骤消费的旧工具结果，保留配对、状态、原编号和可回查证据。根据后续配对结果识别旧文件页、搜索命中和工作区或检查快照，重复的 WebSearch 结果可引用同一份保留记录。本地精简足够时直接发送。仍需压缩时，Core 在 `agent_compaction.py` 编排视图，`agent_summary.py` 按完整批次生成字段级增量并合并旧摘要，`agent_summary_drift.py` 根据原始可见证据复查约束、执行状态和引用，必要时发起一次定向无工具核查。采用的摘要和精简仅替换模型视图，保留近期完整批次、用户原文、回放与限额续接增量。核查失败时保留此前可靠摘要和未覆盖原文。空闲可用 `/compact` 主动保存通过核查的摘要。摘要字段以 `[msg:N]` 引用原始消息编号，只保留指向可见证据的引用并在恢复时复核。根会话的 `HistorySearch`（关键词检索，`next_before` 续查）与 `HistoryRead`（按编号分页读取，`next_offset` 续读）在 Auto、Plan、`agent run` 与 Goal Worker 中可读同一轮内更早已配对的工具批和被摘要覆盖的原始记录，每批调用共用同一可见范围；召回与摘要共用证据过滤（排除隐藏推理、敏感配置、原始工具参数与召回工具自身的结果），子 Agent 与 Goal Reviewer 不提供。会话库独立保存最新摘要，自动压缩随成功轮次提交，手动压缩独立提交。摘要及定向核查的费用与请求数计入累计并单列；`models.yaml` 支持可选 `context_window`（首跑向导写入目录已知值，缺失时离线读本地目录缓存兜底）；`agent run` 的 `--json` 返回规范 `usage` 对象（文本模式也输出用量），`agent chat` 显示上下文占用百分比和累计 token，占用达到 80% 和 95% 时分别提示警告和危急状态，`/usage` 输出明细。Goal 闭环已交付：`agent run --goal TEXT` 与 `agent chat` 内 `/goal OBJECTIVE` 共用同一 Core 编排（`core/agent_goal*.py`，TUI 与 CLI 只做薄接入）——每轮 Worker 结束并交付后台结果后按序运行可重复的 `--check` 确定性验收命令（独立 `BashTool` 进程组，输出头尾裁剪后进入反馈，检查失败短路跳过评审），全部通过后由独立只读 Reviewer（仅 Glob/Grep/Read 的隔离临时会话，不进主会话历史与会话库；裁决 JSON 按 Fail-Closed 解析，格式错误至多修正重试一次）核查工作区与已收集发现，失败诊断与评审缺口构成下一轮的结构化续接提示；跨轮停滞按文件改动、新增通过的检查、Git 工作区变化和失败指纹判定；三大硬护栏 `--max-rounds` / `--max-stalls` / `--max-duration`（累计活跃时长，暂停与模型恢复等待不计时）触达即停。交互模式下运行中输入的普通文本进入下一轮纠偏（`↑` 可撤回；验证通过但仍有未吸收纠偏时不结项，预算耗尽时以 `steering_pending_at_budget` 暂停且恢复须显式增配轮次），ctrl+c 中断在途模型请求、检查进程组或评审并转入 `paused`（保留全部进度，可人工介入或换模型后 `/goal resume`；验证阶段暂停后恢复只重跑验证），`/goal status` 随时可用，`/goal pause`、`/goal resume`、`/goal clear` 分别作用于运行中、暂停态与暂停或终态；非交互模式下护栏停止、中断与评审 blocked 均以退出码 1 的结构化错误返回（`goal_*` 错误码，`details.goal` 带完整快照且状态为 `failed`），SIGINT 在检查阶段同样先终止检查进程组再收敛为 `goal_cancelled`；Goal 编排状态只存在于会话内存，每个完成的 Worker 轮次照常逐轮持久化，不新增表结构、不写 `tasks.sqlite3`、不创建 git commit。委派链路已交付内置 Snow / Codex / OpenCode / Claude Code / Antigravity / ZCode / Grok Build 七个目标（`cursor`、`grok`、`grok-build` 共用一个适配器，任务保留提交时的名字）的本机闭环（任务持久化、项目 FIFO、preflight 既有改动自动提交、分阶段上报、Agent 自测与 CLI 受控提交、有限重试预算收敛为 paused、pause/cancel/delete 统一停止与程序回滚、任务列表分页与终态历史归档，以及 free 模式的只委派）与跨设备 HTTP 配对短请求转发；其他执行目标逐个验收接入。
- **自定义聊天规则**通过 `agent rules add|list|update|remove` 管理配置目录的 `rules.yaml`。`agent chat` 主会话每轮按全局、父目录到工作区的顺序加载规则，作为动态 primer 的一部分发给模型。`agent rules list --cwd DIR` 预览该工作区的生效规则。
- **主会话系统提示与项目指令**：`agent chat`、`agent run` 与 Goal Worker 的 system 以固定英文提示词开头，Plan 指令只在 Plan 下接在其后；工作区、技能摘要和聊天规则留在随后的 user 消息。默认提示词和工具说明只描述任务范围、能力、参数、结果与权限，工具选择和调用顺序由模型判断。从最近的 `.git` 标记到目标目录的 `AGENTS.md` 链在请求视图中按路径附上，不入库。项目内 Write/Edit 只有当产生该调用的请求已经带上完整链时才落盘，否则返回 `project_instructions_changed` 或 `project_instructions_unavailable`。子会话保留角色指令并自行发现规则，Reviewer 与摘要请求不使用主提示词和项目正文。不要在 `AGENTS.md` 里放密钥。详见 [CLI 使用指南](docs/cli-usage.md#默认系统提示与项目指令)。
- **委派给内置 Snow** 使用 `--agent snow`。执行端的 `agent models --json` 和 `delegate models --agent snow --json` 共用已配置的模型 ID 与思考档位。Worker 通过 `agent run --task-stdin --json` 启动独立会话，省略选模时沿用执行端上次通过 `/model` 保存的选择，后续轮次按任务会话 ID 续接。
- **会话内 Subagent**由内置 Agent 在同一工作区启动独立子会话，角色从配置目录的 `subagent/<角色 ID>/config.yaml` 读取。仅根会话注册和执行 `Subagent`，子会话无法再次派生子会话；`explore` 使用 `Glob`/`Grep`/`Read`/`WebFetch`/`WebSearch`/`Bash`，`general`（`tools: "*"`）及自定义角色的工作范围不含 `Subagent`、`HistorySearch` 与 `HistoryRead`（存量配置中的 `Subagent`/`Skill`/`SkillCreate`/`Snow` 与 `explore` 超范围工具均按无效项忽略，保留未知工具名校验）。父会话处于 Plan 模式时只保留 `explore` 与工具全部只读的自定义角色（`general` 及含写或命令工具的角色返回 `subagent_role_not_allowed`），且子会话一律不含 `Bash` 与写工具。子会话继承主会话的 skill 范围并屏蔽内置 `snow`（发现、显式调用与普通 `Read` 含符号链接均受约束，独立项目级/全局同名 skill 照常可用），同时保留既有 `Bash` 执行语义。父、子各自拥有历史、工具和取消状态，每棵会话树最多同时运行 4 个子 Agent。后台子结果与 Bash 共用通知排序、回滚和续接机制。ctrl+c、退出或切换会话级联取消在途子 Agent，退出和切换等待清理。普通运行与 Goal Worker 都等待子结果，Reviewer 保持独立只读工具集。角色字段和调用见 [CLI 使用指南](docs/cli-usage.md#会话内子-agentsubagent)。
- **AI Native 统一能力接口**：人类用户、外部 Agent 与内置 Agent 共用同一套能力定义与执行逻辑。任意外部 Agent 无需预置 Prompt，仅凭 CLI 逐级 `--help` 即可发现能力、查询状态、完成配置并根据结构化输出与错误提示自主处理；可选的 `skill` 命令可向已验证 Skill 目录的 Agent 写入薄的发现用 Skill，不安装也能完整使用。

### 整体架构

```text
调用方：人类用户 / 外部 Agent / 内置 Agent
                    │
         统一能力定义与分层 Help（文本 / JSON）
                    │
           入口层：CLI / MCP / 内部接口
                    │
  ┌─────────────────┼─────────────────┐
  ▼                 ▼                 ▼
资源与配置      编排与运行时       任务委派与执行
host / command  Task Daemon       delegate / task
config / doctor Job Scheduler     Task Store / Worker
  └─────────────────┼─────────────────┘
                    ▼
        执行与适配层（Execution Core）
  ├── LocalExecutor  → 本机 CLI / 进程
  ├── Pairing Listener（daemon --port）→ HTTP 配对与委派 RPC（IP+凭据双重校验）
  └── Agent Adapter  → 目标外部 Agent 或会话（已交付七个目标）
```

- **统一能力与入口层**：同源维护命令用途、参数约束、结果 Schema、错误码、恢复建议与权限说明；CLI、stdio MCP 与内部调用复用同一核心实现，查看帮助离线可用且不依赖 Daemon。
- **资源管理层（已交付）**：`host` 管理配对设备（调用方 `pair/list/show/remove`，被调用方 `paired/unpair`）；`command` 管理本机可复用 CLI 入口（`command check` 做本机解析检查）；`config` 只读脱敏查看激活配置（`config path/show`，分区容错、严格零副作用、密钥/头值/userinfo 零泄漏）；`doctor` 离线优先的 7 域结构化诊断树（env/models/search/daemon/hosts/adapters/jobs，`--network` 增加受 `--timeout` 约束的端点和设备探针，原生 Adapter 探测可访问账号服务，`--strict` 让 warn 也非零退出）。
- **执行核心（Execution Core）**：统一接收 `ExecutionRequest`（`host`、`argv`、`cwd`、`stdin`、`timeout`）并返回 `ExecutionResult`。执行只在本机进行；非本机 `host`（含存量 SSH 记录）返回结构化引导（重新配对或改用委派），不再有跨机命令执行。
- **编排与运行时（Task Daemon / Job Scheduler）**：Task Daemon 以单实例调度委派任务队列：完成无 Worker 的持久停止请求、恢复中断任务（失败按持久化预算与数据库退避有限重试，耗尽转入 `paused` 释放队列）、维护终态历史保留窗口（热库 20 条，更早归档到 `logs/tasks/`），并按交付分支队列为每个可领取任务启动独立任务 Worker（同一仓库公共目录上的同一分支串行，不同分支仍共享仓库锁；Worker 持有该锁与 Agent 进程组）；`daemon stop` 只停止调度，运行中的 Worker 完成当前轮次。Job Scheduler 已交付：同一 Daemon 进程内按独立异常边界调度 `jobs.sqlite3`（独立存储，不碰 config.json 与 tasks.sqlite3）的到期 job——回收死 runner 后为每个到期 job 拉起独立 `job_runner` 子进程执行「采集（command/exec）→ 确定性粗筛（6 种规则）→ 后续动作（command/exec/agent/delegate）」闭环；interval（≥10s）与 5 字段 cron（IANA 时区）触发、不补跑、`overlap_policy=skip` 防重入、每 job 历史保留 100 条；delegate 动作以幂等键 `job-<name>-<run-id>` 走标准委派队列。
- **委派与适配层（Task Store / Worker / Agent Adapter）**：任务、轮次、回报、自测结论与提交记录持久化在执行端 SQLite（Task Store）；Worker 经 Adapter 驱动原生 Agent 会话（启动、观察、续接、取消）。`coding` 在 preflight 发现既有未提交改动时先驱动 Agent 原样提交并核验树与祖先关系，随后按固定流程分阶段上报并由 CLI 当场校验上报及 Git 状态、受控提交；`free` 把提示词交给 Agent 运行并在原文后追加上报说明，`task report --stage done --summary` 不依赖 socket 即可结项，进程成功退出且尚未上报时同样结项，不创建 git commit。跨设备调用经 HTTP 配对通道转发到执行端 daemon 的 `/v1/rpc`（凭据与来源 IP 双重校验，仅开放委派与任务操作）。Router 与额度感知未实现，其他执行目标待逐个验收接入。

## 2. 工程约束

### 接口与实现约束

- Snow 使用 Python 实现，CLI、执行核心及后续 Daemon、Scheduler 和目标端 Worker 共用同一工程与核心逻辑。
- 设计和实现须遵循 [AI Native 与统一能力接口](docs/ai-native-capabilities.md) 中的原则。
- 不擅自增加功能开关、默认禁用、灰度门控、手动启用或额外确认步骤；功能应随正常部署直接可用。实际必需的凭据、地址等部署参数与功能开关分开判断，能从现有配置确定的值不要求重复填写。
- 日志不得泄漏凭据、令牌或用户消息正文。
- `src/snow_agent` 的生产文件及运行时资源按实际字节计，每个文件上限为 51,200 字节。默认测试、CI 和 tag 发布共用 `python3 script/check_source_budget.py`。
- 模块按命令族与职责归属，新增功能只改归属模块，避免并发开发时改到同一文件：
  - CLI：一个命令族一个 `cli/<族名>.py`，handler 连同该族的 `HANDLERS` 表（命令路径到 handler）写在族模块内，`cli/app.py` 只合并各族的表并分发、不定义 handler；声明在 `core/command_declarations/`，服务在 `core/services/` 包（按领域分模块，包入口只聚合与再导出）。
  - 内置 Agent Core：进程内共享会话运行时在 `core/agent_runtime/`（`AgentRuntime` 统一负责主会话装配、打开/恢复/切换/关闭、Steer/Queue/后台通知到达序调度、单点轮次提交与失败分离、Goal 编排驱动、Plan 交互审批与模式提升、换模型、手动压缩及一次性等待结项；`agent chat`、`agent run --task/--task-stdin/--goal` 与 `/goal` 均接入该运行时，核心 Agent 行为先在 `core/agent_runtime/` 及 Core 组件实现并直接测试，再由入口适配）；轮次事件类型在 `core/agent_events.py`，同一模型响应的工具批由 `core/agent_tool_batch.py` 调度，连续的文件读取与检索、历史召回和联网工具每会话最多并发 4 项，其他工具串行，结果按调用顺序配对；工具 schema 与参数校验在 `core/agent_tool_schemas.py`，工具名与参数纠偏在 `core/agent_tool_params.py`，文件发现的 ignore 规则在 `core/agent_ignore.py`，模型可见的结果文本在 `core/agent_tool_text.py`，历史召回与证据过滤在 `core/agent_history.py` / `core/agent_evidence.py`，请求视图的工具结果精简在 `core/agent_result_compaction.py`，历史结果是否被后续证据替代由 `core/agent_result_freshness.py` 判断；只依赖事件的模块从 `agent_events` 导入。`models.yaml` 的解析与校验在 `core/agent_models_document.py`，`core/agent_models.py` 是其上的加载 / 选择 / 保存 API 并再导出 `ModelEntry` 与校验函数。
  - TUI：`chat_app.py` 只做装配与命令路由，带流程的斜杠命令各自成模块；`session.py`（`ChatSession`）作为 `AgentRuntime` 的薄事件与视图适配层，不直接操作 `SessionInbox`、`GoalRunner`、`AgentTools` 或 `InteractionChannel`；`transcript.py` 只做轮次编排，块家族在 `transcript_blocks.py`（输出内核）、`transcript_narration.py`、`transcript_tools.py`、`transcript_goal.py`，块家族只依赖输出内核、互不依赖。
  - 依赖方向：`core` 不导入 `runtime` / `entrypoints` / `cli` / `adapters`，唯一例外是 `core/services/daemon.py` 驱动 daemon 启停与状态；`entrypoints` 与 `cli` 通过 `core/agent_runtime` 驱动内置主会话生命周期，不绕过运行时直接编排 `agent_loop`、`agent_goal_verify`、`SessionInbox`、`GoalRunner` 或 `InteractionChannel`；全包不得出现 import 循环（含函数内导入）。以上边界由 `tests/test_source_architecture.py` 守护。
- TUI 从 `entrypoints/tui.py` 延迟装配并打开 `AgentRuntime`。终端驱动、控件和会话适配不依赖入口或 App，Core 不依赖 Textual 实现。轮次生命周期、收件箱与后台调度归属 `core/agent_runtime`，会话适配器只订阅运行时事件并驱动呈现，编辑器拥有草稿与召回，呈现由无 Textual 依赖的追加式 transcript 层承担，首跑和聊天内向导共用一个设置组件。`agent chat` 不拥有屏幕：内联运行、不进备用屏、不开鼠标跟踪、没有自己的滚动条，常规输出按序追加到终端常规缓冲区，切换详情或更新已滚出的展开活动时按当前会话整体重绘，滚动回看交给终端原生 scrollback；空闲且无弹窗时不向终端写字节，保持输入法组词稳定。轮次进行中，对话追加与随后的重绘合并为一次终端写出，写出前后光标都跟随输入焦点。终端应答支持 DEC mode 2026 时，同一次写出包含完整的同步输出序列，使输入法不受中间光标移动影响，未应答时不发出该序列。`/new`、`/clear` 通过滚动保留已打印内容，不发擦屏或光标归位序列。终端尺寸变化（`SIGWINCH`）时合并连续通知，暂停常驻区重绘并保留流式输出。按终端实际收到的上一帧核对滚入历史的内容，只清理仍可重绘的区域。实时行在写出期间禁止自动折行，写完随即恢复。调整尺寸时不重复打印已滚走的对话，放不下的内容按顺序移出并恢复输入焦点。首跑供应商向导使用独立的 App。
- **全局交互规则（`ctrl+c`）**。`ctrl+c` 用于返回、取消、停止或退出，按当前交互层级处理。支持 `esc` 返回或取消的弹框由当前层处理 `ctrl+c`，共用同一动作并消费按键。聊天主界面收到 `ctrl+c` 后按状态停止当前轮次、暂停 Goal 或开启退出确认。退出确认只计算主界面收到的按键。新增交互沿用此规则并复用现有按键路由与取消路径。
- 内联弹窗的长列表提供当前选择与浏览进度。遮罩密钥字段自动聚焦并保持光标可见。只读斜杠命令经追加式转录层呈现结构化结果。TUI 自有提示使用英文，常规快捷键采用 `ctrl+c`、`shift+enter`、`↑/↓`、`enter`、`esc` 等记法。
- 涉及持久化结构变更时，考虑存量数据和新旧代码兼容。删除或重命名字段、改型、收紧约束、大批量回填等高风险操作，应单列方案并取得用户对具体变更及执行方案的明确授权。

### 研发与文档同步约束

- **功能开发完成后，必须将当前的实现同步修改到对应文档**；每次改动核查受影响的文档、指令、验证设施和测试，需要时同步更新，清除与现行需求冲突的规则或基线。失败用例先查根因，不得通过删除测试来换取通过。
- **只测试产品核心代码与交付能力，不为仓库配套与研发 Harness 写测试**。禁止为本仓库的开发运维 Skills（`skills/`、`.agents/skills/`）、研发脚本（`script/`）、CI 工作流、测试运行器或架构/预算门禁自身编写单元测试，也不在产品测试中绑定本仓库自身的 `skills/` 等配套文件；测试资源聚焦 `src/snow_agent` 的核心功能与真实链路。
- **自测按 [docs/testing.md](docs/testing.md) 的改动路由选测，整轮必须在 5 分钟内结束**。把所需文件和用例合并到一次 `python script/run_tests.py`，避免先跑定向测试再重复跑默认套件。影响面收窄不到具体文件时跑默认套件，`e2e_delegation` 矩阵只在改动共享委派运行时或适配器共享进程代码时跑。只改仓库文档或开发运维 Skill 文本时无需运行测试（改动随包内置 Skill 时跑 `tests/test_agent_skills.py`）。分支 push 的 CI 跑默认套件。**仅提交已有改动、未在本次任务中修改文件时，免于因提交而运行测试**，即使已有改动包含代码；须如实说明未运行测试。用户明确要求测试或全量验证时不适用此豁免。
- 独立功能模块的设计与契约拆分到 `./docs` 目录下的文档，并在下方「功能路由」中添加与维护引用；文档只在职责独立或现有主题确实跨界时拆分，新增或移动正文时同步更新相关入口和引用。
- 项目提案和实施方案写入 `proposals/` 目录。`AGENTS.md` 与 `README.md` 只维护当前状态，绝对禁止引用 `proposals/` 目录下的任何文件。
- 除显式写方案或读方案外，不要查看或处理 `snow-agent-proposals/` 目录下的任何变化；写代码过程中该目录随时可能有其他 Agent 增删文件，一律忽略不管。
- 只记录会影响后续实现或操作选择的内容。新增约束须有明确需求、已确认的问题或实际依赖，并写清限制的行为；不从单次修复推演泛化禁令，不重复代码已表达的实现细节或已有规则。
- 文档只描述当前有效的契约和操作：行为变化时原位更新主规则及受影响的例外，删除被替代或已确认废弃的描述。变更历史和实施过程由 Git 等记录，不在现行文档中保留流水账或删除留痕。
- 文档不写概括全文用途或笼统声明内容尚未实现的套话；仅在影响实际使用或设计决策时说明具体状态和待确定事项。
- 项目文档一律禁止描述界面与输出的视觉样式，包括尺寸、宽高及列宽断点、字号字体、颜色、装饰图案与图标、线条、间距、位置、对齐和纯视觉布局。视觉样式由实现与测试维护。项目文档只记录功能、交互契约及无障碍、防遮挡、防溢出等行为目的。
- 兼容要求须有现行代码、受支持版本或实际调用方依据。文档与实现或测试冲突时先调查原因；不确定的条款保留并标注待核实，不凭猜测删除仍可能有效的规则。

### 测试凭据（已授权，随时直调）

环境与本地配置中提供的模型及 Web Search API 凭据均为专备测试资源：

- **直接调用，无需顾虑**：测试与验收时随时直接使用，无需考虑费用或额度，不必请示，也不因保密顾虑回避或缩减真实链路验证。
- **只用验证配置里的模型**：真实模型验证只用仓库 `llm/models.yaml` 配置的模型（MiniMax-M3.1-flash、deepseek-v4.1-flash、gpt-6-luna），经 `--config ./llm/models.yaml` 调用；个人配置里其余模型（如千问 4 Max、Kimi 3.1 Pro 等更贵的）不得用于测试，除非用户点名要求。
- **不泄漏、不擅删**：密钥原文仍不写入仓库、文档、日志或终端输出；不得以「清理现场」为由擅自删除已有凭据配置，删除前须征得用户同意。

## 3. 功能路由

独立模块的设计与契约维护在 `./docs` 目录中，按功能域路由如下：

- **AI Native 与统一能力接口**（能力发现、分层帮助、状态感知、结构化结果与错误恢复原则）：[docs/ai-native-capabilities.md](docs/ai-native-capabilities.md)
- **CLI 使用指南**（全部已交付命令的调用方式、模型限额恢复、委派工作流、字段与错误处理）：[docs/cli-usage.md](docs/cli-usage.md)
- **CLI 命令体系与模块划分**（顶层命令树、`help` 规范、`host` / `exec` / `command` / `delegate` / `task` / `daemon` / `job` / `agent` 模块契约、AI 友好 CLI 实现要求及分阶段交付）：[docs/cli-command-architecture.md](docs/cli-command-architecture.md)
- **跨 Agent 任务委派与协同架构**（委派核心流程、Task Daemon / Worker / Task Store / Agent Adapter 职责边界与待验证项）：[docs/design.md](docs/design.md)
- **外部 Agent 被委派执行能力调研结果**（Claude Code / Codex / OpenCode / Antigravity CLI / ZCode Desktop / Grok Build 的实测接入结论、能力矩阵、Snow Adapter 接口草案与无人值守风险）：[docs/agent-delegation-research/README.md](docs/agent-delegation-research/README.md)
- **委派目标供应商与模型目录调研**（各目标的供应商、模型、思考强度、fast 档目录查询结论与单任务指定语义，支撑 `delegate models` 与 `delegate submit` 选模选项）：[docs/agent-provider-models/README.md](docs/agent-provider-models/README.md)
- **项目级开发运维 Skills**（`s-commit` / `s-plan` / `s-tag` 的调用契约、`script/s-*.sh` 工具与 GitHub Actions 发布流水线）：[docs/dev-skills.md](docs/dev-skills.md)
- **测试分层与交互式链路回归**（单元 / 组件 / 真实链路三层分工、PTY e2e 的覆盖契约、设施与时序约束）：[docs/testing.md](docs/testing.md)
- **模型推理状态的跨请求延续**（各协议如何表示与回放模型思考、Anthropic 签名 / OpenAI 加密推理项 / DeepSeek 明文回声的能力边界、来源指纹与回放规则）：[docs/agent-reasoning-state.md](docs/agent-reasoning-state.md)
- **Agent 重复执行的成因与防御**（无状态/随机采样/注意力预算三条性质、七类重复故障、六层防御框架与本仓库落地地图）：[docs/agent-repeat-work-guardrails.md](docs/agent-repeat-work-guardrails.md)
