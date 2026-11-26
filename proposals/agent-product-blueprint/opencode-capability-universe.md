# OpenCode 能力宇宙补充笔记（非权威主文档）

> **Supplement / non-authoritative**：并行调研草稿 / 补充证据笔记，**不是**产品线主蓝图，不作为权威契约或阶段排期依据。  
> **请先读**：[agent-product-blueprint.md](./agent-product-blueprint.md)（唯一主蓝图）· [opencode-capability-evolution.md](./opencode-capability-evolution.md)（权威演进附录）· [snow-agent-product-roadmap.md](./snow-agent-product-roadmap.md)（薄索引）。  
> 若本文与主蓝图轴编号或阶段叙事冲突，**以主蓝图为准**；本文仅保留细粒度 OpenCode 证据（如 Explore 首现、`opencode pair` 语义辨析）。

- **仓库**：`anomalyco/opencode`（历史亦称 `sst/opencode`）
- **调研 tip**：`/tmp/opencode` @ `dc390b6a040ed9ea241599f25f51ddfd8a61734e`（2026-11-26）
- **版本跨度**：`v0.0.1` → `v2.4.2`（主线公开史约 2025-05 → 2026-11）
- **证据优先级**：① schema / `specs/v2` ② 仓内 docs MDX ③ `CHANGELOG.md`（V2）④ GitHub release body ⑤ `git log` / tag 首现
- **用途**：补充 OpenCode 表面穷尽枚举；**全屏 TUI chrome 非能力轴**（见 F）。

---

## A) 能力宇宙分层（相对已交付 OpenCode 表面力求穷尽）

每一轴给出：**定义 / 为何存在 / OpenCode 证据 / 历史依赖（sequencing）**。

### A1. 模型与供应商层（Providers / Models）

| 项 | 内容 |
| --- | --- |
| **定义** | 可插拔 LLM（及图像/视频/语音）供应商；会话级选模与 variant/effort。 |
| **为何存在** | 编码 Agent 的「脑」必须可换、可计费、可降级；否则工具循环无处落地。 |
| **证据** | Docs `providers.mdx` / `models.mdx`；全程贯穿。早期非交互与权限窗已在 **v0.0.51**（2025-05-17）。V2 持续加 Claude Agent、models.dev 目录、服务档等（CHANGELOG v2.3–v2.4）。 |
| **依赖** | 无前置产品轴；是一切循环的底座。 |

### A2. Agent Loop + 取消（Execution engine）

| 项 | 内容 |
| --- | --- |
| **定义** | 多步「模型 → 工具 → 历史」循环；进程本地 `SessionExecution`；可 interrupt。 |
| **为何存在** | 没有循环就没有「Agent」；没有 Stop 就无法止损烧钱/跑飞。 |
| **证据** | `specs/v2/session.md`：「Execution Is Process-Local」「Interruption stops locally owned execution without deleting pending input」。Escape interrupt 可证不晚于 **v0.1.127**（2025-06-24，release）。 |
| **依赖** | A1；与 A3 工具面共生。 |

### A3. 工作区行动面（Tools）

| 项 | 内容 |
| --- | --- |
| **定义** | 内置工具：读/搜/改文件、Shell、Web、问答、技能、子代理、MCP、自动化、媒体等。 |
| **为何存在** | 编码产品要改真实仓库、跑命令、拉上下文；纯聊天不够。 |
| **证据** | Docs `tools.mdx`；实现 `packages/core/src/tool/plugin/`：`read` `glob` `grep` `edit` `write` `patch` `shell` `webfetch` `websearch` `question` `skill` `subagent` `todo` `image-generate` `video-generate` `mcp-resource` `mcp-events` `automation` `session-interrupt` `session-search` `cd` `codemode-agents` `opencode` `machine` `artifact` …。契约：`specs/v2/tools.md`。 |
| **依赖** | A2；危险动作依赖 A4 权限才敢默认开。 |

### A4. 权限与策略（Permissions / Policies）

| 项 | 内容 |
| --- | --- |
| **定义** | 有序规则 `(action, resource) → allow \| ask \| deny`；未匹配默认 `ask`。 |
| **为何存在** | 给 Shell/写文件/外联时必须可控；角色模式（Plan）靠权限硬化，而非文案。 |
| **证据** | Docs `permissions.mdx`；schema `packages/schema/src/permission.ts`；早期 permission window / non-interactive tool flags：**v0.0.51**。Bash 按命令模式：**v0.9.0**（2025-09）。V2 字段 `permissions` / `shell` / `subagent`（相对 V1 `permission`/`bash`/`task`）。 |
| **依赖** | A3；被 A5 Agents 细化（agent 规则后追加）。 |

### A5. Agent 角色 / 模式（Agents：Build / Plan / Explore / …）

| 项 | 内容 |
| --- | --- |
| **定义** | 命名助手配置：system/instructions、model、`mode`（`primary`\|`subagent`\|`all`）、permissions、steps。内置可见：`build`（默认 primary）、`plan`（primary）、`general`/`explore`（subagent）。 |
| **为何存在** | 同一循环里切换「规划闸门 vs 实施 vs 只读侦察」，降低误改；subagent 分裂上下文。 |
| **证据** | Docs `agents.mdx`；实现 `packages/core/src/plugin/agent.ts` + `plugin/plan.ts`；schema `packages/schema/src/agent.ts`；`defaultID = "build"`（`packages/core/src/agent.ts`）。mode→agent 合并：**v0.4.0**（2025-08-08，`#1689`）。详见 **§C**。 |
| **依赖** | A4（Plan/Explore 是权限+指令组合）；A6 Session 存所选 agent。 |

### A6. 持久 Session（对话运营对象）

| 项 | 内容 |
| --- | --- |
| **定义** | 跨进程可续接的会话：消息投影、durable events、claim/recovery、fork/move。 |
| **为何存在** | 长任务、多客户端（TUI/Desktop/Web）、崩溃恢复都需要「会话」是一等资源。 |
| **证据** | `specs/v2/session.md` 全文；自 **0.0.45** 起即有 indefinite sessions + auto-compact。 |
| **依赖** | A2；是 A7 Inbox、A8 Compaction 的挂载点。 |

### A7. 交互控制（Steer / Queue / Interrupt-resume）★ 多轴之一

| 项 | 内容 |
| --- | --- |
| **定义** | Session Inbox 投递语义：`Delivery = steer \| queue`；与 Stop/interrupt 正交。 |
| **为何存在** | 长工具批中途纠偏（steer）与边看边预约后续（queue），避免「整轮作废」或「只能干等」。 |
| **证据** | schema `packages/schema/src/session-inbox.ts`；core `session/inbox.ts`（`Promotable = "input" \| "steer"`）；`specs/v2/session.md` Delivery 段；TUI docs `cli/tui.mdx`。契约化：**2026-08-12** `a7642737c` / `#42109`。详见 **§D**。 |
| **依赖** | A2 + A6；历史前身是 2026-02 前后「queued messages」（弱形态）。 |

### A8. 上下文压缩（Compaction）

| 项 | 内容 |
| --- | --- |
| **定义** | 临近上下文上限时，把较旧历史换成结构化摘要 + 保留近窗（默认约 15k tokens）；亦可手动 compact。 |
| **为何存在** | 「无限会话」承诺；否则长编码任务必撞窗。 |
| **证据** | Docs `compaction.mdx`；**0.0.45** release：「auto-compact/summarize for indefinite sessions」。V2：inbox 控制项 `compaction`；背景 compaction 配置（CHANGELOG / `#64290`）。`specs/v2/session.md`「Compaction Rebuilds Active History」。 |
| **依赖** | A6；控制项与 A7 同 inbox，形成投递边界。 |

### A9. 指令与项目记忆（Instructions / AGENTS.md / CWD）

| 项 | 内容 |
| --- | --- |
| **定义** | 内容寻址的 instruction 源：内置、环境发现、agent skill 指引、MCP、API 管理条目；按 delta 同步。 |
| **为何存在** | 仓库约定与会话状态分离，避免每次把整本说明书塞进 prompt。 |
| **证据** | `specs/v2/session.md`「Instructions Are Value Deltas」；docs `instructions.mdx`。 |
| **依赖** | A6；与 A10 Skills 协作（按需加载）。 |

### A10. Skills（按需说明书）

| 项 | 内容 |
| --- | --- |
| **定义** | `SKILL.md`（或根级 `.md`）目录发现；`skill` 工具按需加载；权限 action `skill`。 |
| **为何存在** | 任务专用流程不占常驻上下文；可与 Claude/Agents 目录兼容。 |
| **证据** | Docs `skills.mdx`；schema `skill.ts`；tool `tool/plugin/skill.ts`。首发 release：**v1.0.186**（2025-12-22）「Added Agent Skills support」；commit `8fe0715928`（2025-12-21）。 |
| **依赖** | A3 工具 + A9；成熟度晚于基础工具与 Session。 |

### A11. Subagents / 后台子代理

| 项 | 内容 |
| --- | --- |
| **定义** | 子会话执行专项 agent（general/explore/自定义）；父会话可并发；结果回报。 |
| **为何存在** | 大搜索/并行调研不污染主上下文；后台化提高父会话吞吐。 |
| **证据** | Docs `agents.mdx`（subagent + `subagent` 权限）；早期 task tool UI：**v0.1.99**（2025-06）。Explore 内置：**v1.0.120**（2025-11-28 左右，`813d287a09`）。**Background Subagents by Default**：**v2.3.0**（2026-11-13，CHANGELOG / `#63382`）。 |
| **依赖** | A4–A6；后台化依赖稳定 Session + 回报协议。 |

### A12. 人机澄清（Question tool）

| 项 | 内容 |
| --- | --- |
| **定义** | 结构化提问工具；客户端渲染表单；权限 `question`。 |
| **为何存在** | 偏好/歧义不能靠瞎猜；交互式收集优于纯文本往返。 |
| **证据** | Docs tools/permissions；commit `e37fd9c105`（2026-01-07）；release **v1.1.7**（含「Add interactive question tool」）。Build/Plan 默认 allow；general 默认 deny（`plugin/agent.ts`）。 |
| **依赖** | A3 + 客户端呈现；与 A4 绑定。 |

### A13. MCP / Plugins / Hooks（扩展面）

| 项 | 内容 |
| --- | --- |
| **定义** | MCP servers（tools/prompts/resources/events）；插件 SDK；工具/GUI/自动化扩展。 |
| **为何存在** | 产品不预置所有工具；生态扩展是成熟度标志。 |
| **证据** | Docs `mcp-servers.mdx` / `plugins.mdx`；MCP 容错可证不晚于 **v0.1.121**（2025-06-23）。Custom tools：**v0.10.0**。V2.4：MCP protocol probe、MCP Events、plugin auto-update（CHANGELOG **v2.4.0**）。 |
| **依赖** | A3 注册模型 + A4；Events 触发 A15 Automations。 |

### A14. Snapshots / Undo-Redo / Worktree

| 项 | 内容 |
| --- | --- |
| **定义** | 步进前后文件快照；`/undo` `/redo` 联回对话与文件；会话可迁 worktree。 |
| **为何存在** | 编码要可回退；与 Git 提交互补（快照偏近窗操作）。 |
| **证据** | Docs `snapshots.mdx`；**v0.1.173**（2025-07-01）「snapshot functionality」。Worktree 修补自 **v0.5.29** 一带。Inbox `move` 控制项（schema）。 |
| **依赖** | A3 写工具 + A6；move 与 A7 同 inbox 边界。 |

### A15. Goal 循环

| 项 | 内容 |
| --- | --- |
| **定义** | `/goal <objective>`：会话持续直到 reviewer 确认完成；pause/resume/clear；有 rounds/stalls 上限。 |
| **为何存在** | 把「做到算完」从用户盯梢变成运行时闭环。 |
| **证据** | schema `packages/schema/src/goal.ts`；commit `8de0323975`（2026-10-28）；CHANGELOG **v2.2.1**（2026-10-29）。 |
| **依赖** | A2+A6+A7（长跑与续写）；常与 A11 并行。 |

### A16. Automations（定时 / 事件唤醒）

| 项 | 内容 |
| --- | --- |
| **定义** | Trigger：`at` / `every` / `cron` / MCP `event`；Action：prompt / code / shell；可指向 session 或 subagent。 |
| **为何存在** | 无人值守重复工作；把 Agent 从「人对着聊」扩到「事件驱动」。 |
| **证据** | schema `automation.ts`；CHANGELOG **v2.4.0**（2026-11-23）；前身 experimental schedules → automations（`62d06fab22`，2026-11-16，含于 v2.3.1+）。`/automation` + tools。 |
| **依赖** | A6 Session wake；MCP Events（A13）；可选 A11。 |

### A17. 入口面（同一能力，多客户端）

| 项 | 内容 |
| --- | --- |
| **定义** | TUI / Desktop / Web（`opencode pair`）/ `opencode run` / API / ACP / SDK——连同一 server。 |
| **为何存在** | 能力语义一份；入口只是投影。 |
| **证据** | `v1.0.0`（2025-10-31）：TUI 重写仍「connects to the same opencode server」。Docs `cli/web.mdx`：`opencode pair` 签发一次性浏览器/App 登录链（**不是**跨设备命令主机配对，见 **§E**）。 |
| **依赖** | A6–A7 服务端契约；**全屏布局属 chrome，见 F**。 |

### A18. Ops / 诊断（次轴）

Config、service、providers connect、用量/Console、网络代理文档等——支撑可运维，但不构成编码闭环的主因果链。

### 依赖顺序总图（实现时序 ≈ 产品成熟序）

```text
A1 Providers
 └─ A2 Loop+Cancel
     └─ A3 Tools ── A4 Permissions ── A5 Agents(Plan/Build/Explore)
     └─ A6 Session ── A7 Steer/Queue ── A8 Compaction
                    └─ A9 Instructions ── A10 Skills
                    └─ A11 Subagents(+bg) ── A12 Question
                    └─ A13 MCP/Plugins ── A16 Automations
                    └─ A14 Snapshots/Worktree
                    └─ A15 Goal
     └─ A17 Multi-entry (chrome ≠ capability)
```

**OpenCode 主场止于单运行时会话宇宙。跨运行时编排（多设备 host 配对执行权、跨 Agent 委派 FIFO）不是其强调轴——见 §E。**

---

## B) 时代时间线摘要（v0.0 → v2.4）

| Era | 版本窗 | 长出了什么 |
| --- | --- | --- |
| **A 内核** | 2025-05 · `0.0.45`–`v0.0.51` | Session + **auto-compact**；LSP；permission UI；非交互工具限制；可配置 shell；图片粘贴 |
| **B 手眼扩展** | 2025-06–07 · `v0.1`–`v0.3` | MCP；task/subagent UI；Escape interrupt；**Snapshot**；**Plan mode 已存在**（`v0.3.13` 已调 bash） |
| **C 角色一等** | 2025-08–09 · `v0.4`–`v0.10` | **mode→agent**（`v0.4.0`）；Plan/Build 与权限反复硬化；bash 命令模式权限；custom tools |
| **D 1.0 表面** | 2025-10–12 · `v1.0.x` | OpenTUI 重写（**chrome**）；**Explore** subagent（~`v1.0.120`）；**Skills**（`v1.0.186`） |
| **E 人机控件** | 2026-01–02 · `v1.1.x` | **Question**（`v1.1.7`）；Plan enter/exit tools（`v1.1.19`）；queued messages 与 abort 交互 |
| **F Inbox 契约** | 2026-06–08 | V2 runtime；`session_input_inbox` → **Generic Session Inbox**（`Delivery=steer\|queue`，2026-08-12）；App 跟进（2026-08-25） |
| **G 纵深与生态** | 2026-09–11 · `v2.2`–`v2.4` | Steer 后台化（`v2.2.0`）；**`/goal`**（`v2.2.1`）；后台 subagent 默认（`v2.3.0`）；Desktop Browser、**Automations**、Video、MCP Events（`v2.4.0`）；Plan 规则进 system/instructions（`v2.4.x`） |

要点：**工具+权限+会话+压缩几乎从第一天起就齐备**；Steer/Queue 用了约一年才从弱排队长成 schema/specs 一等契约；Automations/Browser 等生态在交互控制稳定后才大规模出现。

---

## C) Plan / Build / Explore：是否存在、如何工作、引入时点、与权限关系

### 结论

三者**都存在**，但是不同层级：

| ID | 可见 mode | 角色 |
| --- | --- | --- |
| **`build`** | `primary`（**默认**） | 执行型编码 agent；工具按全局+agent 权限 |
| **`plan`** | `primary` | 规划闸门：禁改普通项目文件；可写 `~/.opencode/plan/*`；shell 仍走权限 |
| **`explore`** | `subagent` | 只读侦察：deny-by-default 再 allow 读/搜/web/只读 shell |

另有隐藏 `compaction` / `title` / `summary`，及 `general` subagent（宽工具但禁嵌套 subagent、禁 question）。

文档原文（`services/site/src/docs/content/agents.mdx`）：

> **Build** … Default coding agent.  
> **Plan** … Explores and plans without editing normal project files. It may write OpenCode plan files when asked, and shell commands remain permission-controlled.  
> **Explore** … Searches and reads code or web sources without editing files.

### 如何工作（现行实现）

1. **Build**（`packages/core/src/plugin/agent.ts`）：`defaultID`；`question` allow；其余靠默认 Info permissions（schema 默认 allow-all + `.env` ask）。
2. **Plan**（`packages/core/src/plugin/plan.ts`）：
   - `instructions.selected` 声明 Plan mode 行为与计划文件目录；
   - `instructions.unselected` 在切走时明确「Plan 限制失效」；
   - permissions：`edit *` **deny**，再 `edit ~/.opencode/plan/*` **allow**；
   - `execute.after` hook：若因 `Permission.BlockedError` 失败，改写为明确错误文案。
3. **Explore**：system prompt 强制只搜索分析；permissions 先 `* * deny`，再放开 `shell|grep|glob|webfetch|websearch|read`；`subagent` deny。

用户用 Tab / `/agents` / Shift+Tab 在 primary 间切换；`@explore` 等拉起 subagent（自 `v0.4.0` 叙事）。

### 引入时点（证据分层）

| 里程碑 | 证据 | 日期/版本 |
| --- | --- | --- |
| Plan **已存在**（调 bash） | release `v0.3.13` body：「enable bash tool in plan mode」；commit `05bb127a8e` | 2025-07-15/16 |
| Mode 概念并入 Agent | release `v0.4.0`「Merge agent and mode」；`c34aec060f` | 2025-08-08 |
| Plan/Build 权限拉锯 | 多条 release/fix（禁 plan bash 改仓、切 build 通知、去掉 plan edit 等） | 2025-08–09 |
| Explore 内置 | release `v1.0.120`「Added explore agent…」；`813d287a09` | 2025-11-28 |
| Plan enter/exit **工具** | release `v1.1.19`；commits `3997d3f2d7` / `758e3465b9` | 2026-01-13/14 |
| Plan instructions 硬化 | `30ef864fe7`「agent instructions … Plan mode」；CHANGELOG v2.4.x 亦提 Plan rules in system prompt | 2026-11 |

**诚实未知**：Plan **第一次**以完整产品形态引入的精确 tag——早于 `v0.3.13`，但更早 release body 未写 “introduce plan”。以「不晚于 2025-07-16 已存在」记录。

### 与 Permissions 的关系

- Plan/Explore **不是**独立运行时，而是 **Agent.Info.permissions + instructions/system** 的配置包。
- 全局 `permissions` 先加载，agent 规则后追加，「last match wins」（`permissions.mdx`）。
- Plan 的「不能改仓库」= `edit` deny + 目录例外 + hook 文案；**不是**去掉 Shell 工具本身。
- Subagent 继承/隔离曾出过安全修（如 plan deny 继承相关 PR `#26597`）——说明权限是模式的真正闸门。

---

## D) 交互控制（Steer / Queue / Stop）——作为众多轴中的一轴

### 四类对象禁止混名

| 概念 | OpenCode 语义 | 不是什么 |
| --- | --- | --- |
| **Steer** | `Delivery="steer"`（默认）：在下一 **Safe Step Boundary**、甚至 mid-work 下一次模型调用前投递 | 不是 cancel；不是等整轮空闲 |
| **Queue** | `Delivery="queue"`：保持 pending，直到 **idle** 边界；idle 时仍先清 steers，再投 **一条** queue | 不是 Task 项目 FIFO；不是发送即新开一轮 |
| **Stop / Interrupt** | 停本地执行；**不删** pending inbox；`resume=true` 可续处理 pending steers/控制项 | 不是 Steer |
| **（Snow）Task FIFO** | OpenCode **不强调**；属跨 Agent 编排 | 勿与 session queue 混谈 |

### Schema 原文

`packages/schema/src/session-inbox.ts`：

> `steer delivers before the agent's next model call, even mid-work. queue waits until the agent finishes its current work, then delivers one queued item at a time. Sending defaults to steer.`

Inbox 条目类型：`user` | `synthetic` | `compaction` | `move`——后两者是控制项，投递时**不进** transcript（`specs/v2/session.md`）。

### Specs 投递规则（摘要）

- 准入先写 durable `session.inbox.enqueued`，投递前**不在**模型可见历史。
- Steer 默认；遇 compaction/move 形成边界，后续 steer 不穿越。
- Queue 在可继续时保持 pending；idle：steers 优先，否则一条 queue，再吸收投递中新到的 steers，然后重新评估是否继续。
- `resume` 只控制是否 `wake`，不控制是否持久化。
- Pending 变更：steer 成功后会 wake；queue/cancel **不**自行调度执行（`specs/v2/session.md`）。

### Core 实现注记

`packages/core/src/session/inbox.ts`：

> `Promotable`: `"steer"` promotes steers only (a step boundary mid-work); `"input"` also allows one queued input when no steers are waiting (the idle boundary).

### UI 暴露（chrome，但语义同源）

`cli/tui.mdx`：工作中 **Enter** = steer；**Ctrl+X** 再 **Enter** = queue。  
CHANGELOG：`v2.2.0` 起大量 steer/queue UX；`v2.3.0` Desktop `Alt+Enter` / `Mod+Enter` 调整队列与提升为 steer。

### 历史序列

| 阶段 | 时间 | 形态 |
| --- | --- | --- |
| 弱 queued messages | ≤2026-02（~`v1.1.53`） | 可排队；与 abort 有修 bug |
| V2 inbox 奠基 | 2026-06 | `session_input_inbox` 迁移 / `#30632` |
| **契约化 steer\|queue** | **2026-08-12** | `a7642737c` `#42109` |
| App 产品化 | 2026-08-25 | `a02a2f579` `#44683` |
| 体验纵深 | 2026-10–11 · v2.2–v2.3 | 后台化运行中工作、分组显示、Mod+Enter 提升 |

**定位**：交互控制是成熟编码 Agent 的一等轴，但**只是 A 节多轴之一**——不是唯一叙事中心。没有 A3–A6，Steer 无处可纠；没有 A7，长循环只能 Stop 或干等。

---

## E) OpenCode **不强调**、Snow 可诚实宣称的轴

| 轴 | OpenCode 实际 | Snow 可宣称 |
| --- | --- | --- |
| **多设备 Host 配对执行权** | `opencode pair` = 给 **同一 OpenCode server** 签发 Web/App 登录链（可选 OpenTunnel 暴露）；**不是**「另一台机器成为可委派执行主机 + IP/凭据双重校验的命令/任务通道」。Docs：`cli/web.mdx` / `cli/commands.mdx` `pair`。 | `host pair` / daemon 端口 / 凭据绑定 IP；跨设备只开放委派与任务，不开放任意 exec |
| **跨 Agent 委派 FIFO** | 有 **会话内** subagent/后台子会话与 automations；**没有**「把任务持久委派给 Codex/Claude/Cursor… 并按仓库分支串行排队」的产品主轴 | `delegate` + Task Daemon + 项目/分支 FIFO + coding/free 工作流 |
| **跨运行时编排** | 单 server 多客户端是主叙事；Router/额度感知式多 Agent 市场未作主轴 | 外部 Agent 适配器矩阵 + 统一 CLI/MCP 能力面 |

诚实写法建议：

> OpenCode 把成熟度堆在 **单运行时会话宇宙**（工具、权限、角色、Inbox、压缩、技能、MCP、Goal、Automations）。  
> Snow 的差异化主场是 **跨设备协同与跨 Agent 委派编排**；内置 Agent 应对齐 OpenCode 的会话宇宙轴，而不是复制 `opencode pair` 的「远程 UI 登录」语义去冒充 host 配对。

---

## F) 刻意非目标：全屏 TUI 是 chrome，不是能力

| 是 chrome（学习/克隆 UI 时勿当能力目标） | 是能力（应进路线图） |
| --- | --- |
| OpenTUI / 备用屏 / 自有滚动条 / 主题 /「New TUI Look」 | Session、Tools、Permissions、Agents、Inbox Delivery、Compaction |
| Tab 布局、footer 快捷键皮肤、Mini composer 视觉 | Steer/Queue/Interrupt 的**语义**（可用内联 UI 表达） |
| `v1.0.0`「complete rewrite of the TUI」 | 同 release 强调：**仍连接同一 server** |

证据：`v1.0.0` release body：

> The new TUI works like the old one since it connects to the same opencode server.

产品偏好（Project）：Snow 保持内联/非全屏对话面；**Fullscreen TUI layout is out of scope**。

---

## 方法与局限

| 步骤 | 做法 |
| --- | --- |
| Tip | `/tmp/opencode` `dc390b6` |
| 契约 | `session-inbox.ts`、`goal.ts`、`automation.ts`、`agent.ts`；`specs/v2/session.md`、`tools.md` |
| 实现 | `plugin/agent.ts`、`plugin/plan.ts`、`session/inbox.ts`、`tool/plugin/*` |
| 文档 | `services/site/src/docs/content/{agents,tools,permissions,compaction,skills,mcp-servers,snapshots,cli/tui,cli/web}.mdx` |
| 发布史 | `CHANGELOG.md`（V2）；`gh release view`；`git log`/`git tag` 钉首现 |

**局限**：未逐条人工读完全部主线 release；早期 body 极短时「首现」取「不晚于」；营销文案日期与 PR 日期可能差数日。若需把某轴钉到唯一 introduce commit，可对该符号再开 `git log -S`。

---

## 给读者的一句话

产品叙事与阶段以 [agent-product-blueprint.md](./agent-product-blueprint.md) 为准。本文 A 节依赖序与 E/F 辨析可作证据交叉；**勿**把本文当作新的主路线图或差距清单。
