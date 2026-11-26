# 成熟编码 Agent 产品线蓝图（Snow 投影）

> **目录入口**：本 `README.md` 与同目录 [`agent-product-blueprint.md`](./agent-product-blueprint.md) 内容一致，均为产品线主蓝图。同目录另有证据附录、薄索引与非权威补充；已废黜的差距清单在 [`archive/`](./archive/)。

- **文档地位**：本文件是产品线级**主蓝图**（愿景 · 能力宇宙 · 成熟度 · 分阶段蓝图 · Snow 叠加 · 刻意非目标）。晓冬打开的第一份权威叙述应是本文件，不是差距清单。
- **证据附录**：[opencode-capability-evolution.md](./opencode-capability-evolution.md)（OpenCode 发布史 → 能力轴 → 时序）。
- **薄索引**：[snow-agent-product-roadmap.md](./snow-agent-product-roadmap.md)（阶段入口与提案挂钩；叙事以本蓝图为准）。
- **投影目标**：`XiaodongTong/snow-agent` `origin/main` tip **`1ba925c`**（2026-11-26 09:15 +08）。
- **行业信号源**：`anomalyco/opencode` tip **`dc390b6`**；主线里程碑至 **v2.4.2**（2026-11-26）；GitHub Releases ≈ **904** 条；公开文档 [opencode.ai/docs](https://opencode.ai/docs/)。
- **学习方法**：用 OpenCode **已发货表面 + 发布演进**拆解「成熟编码 Agent 产品线包含什么」，再投影到 Snow（含其独有的多 Agent / host / daemon 编排腿）。全屏 TUI 布局**不在**能力宇宙内。
- **读法**：先读 §1–§3 建立宇宙与时序，再读 §4 看 Snow 落点，§5–§7 是可执行蓝图，§8–§11 回答 Modes / 交互控制 / 非目标等必答题。

---

## 1. 愿景：什么叫「成熟的编码 Agent 产品线」

### 1.1 一句话

成熟编码 Agent 产品线，是一套**可换脑、可行动、可约束、可运营、可纠偏、可扩展、可编排**的能力系统：人与外部 Agent 用同一语义入口驱动它，在真实仓库上完成「理解 → 规划或实现 → 验证 → 交付」，并在长任务中保持可控。

它不是「一个会聊天的 IDE 插件」，也不是「一个会调 LLM 的脚本」。OpenCode 用约一年半（2025-05 → 2026-11）把后者长成前者；Snow 的差异化是在此之上叠加**跨运行时、跨设备的委派与任务编排**。

### 1.2 产品线要同时服务的三类用户

| 用户 | 需要什么 | 失败形态 |
| --- | --- | --- |
| **人类开发者** | 在终端里边看边指导；敢让 Agent 改代码；跑偏可纠、失控可停；长任务可续 | 只能停死重说；或不敢给工具 |
| **外部 Agent / 自动化** | 仅凭分层 `--help` 与结构化结果完成配置、提交、查询、恢复 | 依赖私有 Prompt 或隐藏状态 |
| **编排者（Snow 主场）** | 把方案交给任意原生 Agent，同仓同分支串行，跨设备转发，结项可核验 | 人肉当调度器与防冲突接力棒 |

### 1.3 产品线的两条腿（Snow 必须诚实并排）

```text
┌─────────────────────────────────────────────────────────────┐
│ 腿 A · 内置 Agent Runtime                                   │
│   providers → loop → tools → permissions → sessions → …     │
│   （OpenCode 主场；Snow 已有雏形并按本蓝图成熟）              │
├─────────────────────────────────────────────────────────────┤
│ 腿 B · 编排 Runtime（Snow-unique）                          │
│   host pair → daemon → task store → adapters → coding/free  │
│   （OpenCode 几乎不覆盖；Snow 已交付主闭环）                 │
└─────────────────────────────────────────────────────────────┘
         ▲ 同一 AI Native 能力接口与帮助契约
```

蓝图目标：**腿 A 长到能独立完成轻中型本机编码闭环**；**腿 B 继续变厚**（更多目标、Router、MCP serve、Job）；两条腿共享权限/会话/工具语义观，但对象模型不混名（session ≠ task；会话 inbox ≠ 项目 Task-FIFO）。

### 1.4 成功画面（3–5 年后的产品形态，不是本期里程碑）

1. 用户在内联 `agent chat` 中用 Plan 剖面摸清改动面，一切换 Build 即受控实现，中途 Steer 纠偏，长会话自动压缩。
2. 同一方案可一键 `delegate submit` 给 Codex / Claude / OpenCode / …，daemon 按分支队列串行交付；人离开后仍可 `task show`。
3. 局域网另一台机器经配对承接算力或特定 Agent 登录态，不开放任意远程 shell。
4. 外部 Agent 只读 help JSON 就能完成配对、委派、查障；`doctor` 把环境问题从「猜」变成结构化诊断。
5. MCP / Skills / 自定义 Agent 剖面扩展行动面，而不迫使 fork 核心。

---

## 2. 能力宇宙（Capability Universe）

下列轴构成「成熟编码 Agent 产品线」的**能力宇宙**。枚举原则：

1. OpenCode **已发货**的主表面（docs + schema + tool plugins + 发布史）必须有对应轴，禁止因 Snow 已有「相邻物」而静默删除。
2. Snow 的 **host / daemon / delegate / task** 作为第 14 轴诚实单列，不假装 OpenCode 也有同等编排。
3. **全屏 TUI / OpenTUI / Desktop chrome** 不是能力轴（见 §11）。
4. **交互控制（Steer / Queue / Stop）** 是第 7 轴，与权限、Modes、编排并列——重要，但不是整份蓝图的中心论点。

### 2.1 分层总图

```text
┌──────────────────────────────────────────────────────────────────┐
│ 15 Ops：config / doctor / 用量 / 归档 / 可观测                     │
├──────────────────────────────────────────────────────────────────┤
│ 14 Orchestration：跨 Agent · 跨设备 · 项目 Task-FIFO（Snow 主场）  │
├──────────────────────────────────────────────────────────────────┤
│ 13 Automation surfaces：chat / run / API / MCP serve / job / pair │
├──────────────────────────────────────────────────────────────────┤
│ 12 Snapshots / Undo / Worktree / 隔离执行                        │
├──────────────────────────────────────────────────────────────────┤
│ 11 MCP Client·Server / Plugins / Hooks / Commands                 │
├──────────────────────────────────────────────────────────────────┤
│ 10 Subagents（会话内角色分裂；可后台）                             │
├──────────────────────────────────────────────────────────────────┤
│  9 Skills（按需说明书；与 MCP/插件共存）                           │
├──────────────────────────────────────────────────────────────────┤
│  8 Compaction / Instructions / Context 策略                       │
├──────────────────────────────────────────────────────────────────┤
│  7 Interaction Control：Steer · Queue · Stop/Interrupt（会话内）  │
├──────────────────────────────────────────────────────────────────┤
│  6 Sessions（持久对话对象；list/continue/事件）                    │
├──────────────────────────────────────────────────────────────────┤
│  5 Agents / Modes：Plan · Build · Explore · 自定义剖面            │
├──────────────────────────────────────────────────────────────────┤
│  4 Permissions / Policies / Approvals                             │
├──────────────────────────────────────────────────────────────────┤
│  3 Workspace Tools：读·改·Shell·外联·Question·附件·Todo …         │
├──────────────────────────────────────────────────────────────────┤
│  2 Agent Loop（多步工具循环 + 取消边界）                           │
├──────────────────────────────────────────────────────────────────┤
│  1 Providers / Models / Thinking                                  │
└──────────────────────────────────────────────────────────────────┘
```

### 2.2 每轴：定义 · 为何存在 · OpenCode 锚 · 缺了怎样失败

#### #1 Providers / Models / Thinking

- **定义**：多供应商、多协议、可切换模型与思考强度；切换尽量保留会话上下文。
- **为何**：换脑不应换产品；思考强度是成本/质量旋钮。
- **OpenCode**：providers/models/connect；多入口共用模型解析。
- **缺了**：绑死一家模型，或切模型丢上下文。

#### #2 Agent Loop + Cancel

- **定义**：模型 ↔ 工具的多步循环；流式输出；在安全点响应取消。
- **为何**：编码是迭代，不是单次补全。
- **OpenCode**：run/chat 核心；Escape interrupt；`session.interrupt`。
- **缺了**：顾问式聊天，或失控烧钱无法停。

#### #3 Workspace Tools

- **定义**：发现（Glob/Grep/Read）→ 变更（Edit/Write/Patch）→ 验证（Shell）→ 外联（WebFetch/Search）→ 人机（Question/附件）→ 辅助（Todo/…）。
- **OpenCode 现行插件工具（tip）**：`read` `glob` `grep` `edit` `write` `patch` `shell` `webfetch` `websearch` `question` `skill` `subagent` `todo` `image-generate` `video-generate` `mcp-resource` `mcp-events` `session-interrupt` `session-search` `automation` …（见 `packages/core/src/tool/plugin/`）。
- **缺了**：停在「只能谈不能改」或「改了不能自测」。

#### #4 Permissions / Policies

- **定义**：有序规则 `(action, resource) → allow | ask | deny`；默认未匹配策略明确（OpenCode V2 默认 ask）。
- **为何**：Edit/Shell 等同开发者权限；无闸门则不敢给，或全放行出事。
- **OpenCode**：docs/permissions；自 v0.0.51 UI 演进到 V2 规则代数；bash/shell 可按命令模式。
- **缺了**：产品无法同时服务「大胆」与「安全」。

#### #5 Agents / Modes（含 Plan / Build / Explore）

- **定义**：命名剖面 = system 提示 + 模型偏好 + **权限剖面** + 可选工具集；primary 可切换，subagent 可拉起。
- **OpenCode 内置（docs/agents）**：

  | Agent | Mode | 用途 |
  | --- | --- | --- |
  | **Build** (`build`) | primary | 默认编码；工作区外访问默许，敏感 env 读需批 |
  | **Plan** (`plan`) | primary | 探索与规划；**不编辑普通项目文件**；可写 plan 文件；shell 仍受权限约束 |
  | **General** | subagent | 研究/多步；不可再拉 subagent |
  | **Explore** | subagent | 只读检索代码/网页 |

- **为何**：规划误改与实现噪声是两类失败；「请先别改代码」的 prompt **不等于** Plan。
- **缺了**：每次靠口头约束；一给 Edit 就立刻失效。
- **专题答句见 §8**。

#### #6 Sessions

- **定义**：可命名、可列举、可续跑的对话对象；准入与执行分离；跨进程恢复。
- **OpenCode**：贯穿全史；V2 `specs/v2/session.md`：inbox 准入先于执行、durable events、claim/recovery。
- **缺了**：重启失忆；chat 与 run 两套脑。

#### #7 Interaction Control（Steer / Queue / Stop）

- **定义**（必须分列，禁止混名）：

  | 概念 | 语义 | 解决什么 |
  | --- | --- | --- |
  | **Steer** | Agent 仍在工作时，跟进提示在**下一安全步进边界**进入模型可见历史（OpenCode 默认） | 跑偏而不想整轮作废 |
  | **Queue** | 提示在 inbox 等待，**会话空闲边界**一次投递一条 | 边看边写后续，但不打断当前批 |
  | **Stop / Interrupt** | 停止本地执行；pending 是否保留、是否 resume 由契约决定 | 失控循环、错工具、烧钱 |
  | **Task-FIFO** | **另一产品对象**：项目/分支上的委派任务串行 | 多方案防冲突（Snow 主场） |

- **OpenCode 契约原文**（`packages/schema/src/session-inbox.ts`）：

  > steer delivers before the agent's next model call, even mid-work. queue waits until the agent finishes its current work, then delivers one queued item at a time. Sending defaults to steer.

- **为何单列**：OpenCode 用约一年（弱排队 → Session Inbox）把它做成工业抽象；但本蓝图中它只是 15 轴之一（详见演进附录 §0、§3）。
- **缺了**：只能 Stop→重说，或干等本轮结束。

#### #8 Compaction / Instructions / Context

- **定义**：自动/手动摘要压缩；指令文件与上下文策略；在安全点运行且与 pending 输入协调。
- **OpenCode**：0.0.45 即 auto-compact；docs/compaction；V2 背景 compaction。
- **缺了**：长重构半途因窗口爆掉而废弃。

#### #9 Skills

- **定义**：按需加载的流程说明书（项目/全局/内置层）；不塞满每轮 system。
- **OpenCode**：v1.0.186「Added Agent Skills support」；docs/skills。
- **缺了**：每次重讲流程，或 system 膨胀。

#### #10 Subagents

- **定义**：会话内角色分裂；独立权限/工具；可同步或后台回报父会话。
- **OpenCode**：早期 task tool → agent/@subagent；v2.3「Background Subagents by Default」。
- **缺了**：主上下文被检索噪声淹没；或无限嵌套。
- **与 #14 区别**：subagent 仍在**同一产品运行时**；委派是跨产品进程。

#### #11 MCP / Plugins / Hooks / Commands

- **定义**：标准协议扩展工具；插件生命周期；钩子与斜杠命令。
- **OpenCode**：MCP 自 2025-06；plugins/hooks/commands 文档齐全；v2.4 附近 MCP events / protocol probe。
- **缺了**：集成只能 fork；组织策略无法代码化。

#### #12 Snapshots / Undo / Worktree

- **定义**：文件级快照与对话联合回退；worktree/隔离工作区。
- **OpenCode**：snapshot 自 v0.1.173；`/undo` `/redo`；worktree 后续。
- **缺了**：用户不敢让 Agent 大胆改。

#### #13 Automation surfaces

- **定义**：同一 Core 的多入口——交互 chat、单次 run、HTTP/API、MCP serve、定时/事件 job、设备 pair、Desktop/Mobile 等。
- **OpenCode**：run、server、desktop、automations（v2.4）、营销面的 mobile steer。
- **缺了**：人机与无人值守语义撕裂。

#### #14 Orchestration（跨运行时）— Snow-unique 轴

- **定义**：把任务交给**外部原生编码 Agent**；持久 Task Store；项目/分支 FIFO；Adapter 探针与续接；coding（受控提交闭环）与 free（只跑提示）；跨设备 HTTP 配对 RPC。
- **OpenCode**：单运行时为主，编排弱——这是 Snow 的产品缝隙。
- **缺了**（对 Snow 用户）：人肉窗口横跳与防冲突盯哨。

#### #15 Ops

- **定义**：config、doctor、用量、归档、诊断与发布可观测。
- **为何**：真实失败在环境与成本，不在「会不会写代码」。
- **缺了**：只能作者本机直觉排障。

### 2.3 宇宙之外（故意不进轴）

- 全屏 TUI 框架选型、滚动条归属、主题皮肤、Desktop 窗体布局。
- 营销口号与品牌站。
- 某一家模型供应商的独家协议细节（应沉到 #1 适配层）。

---

## 3. 能力如何长出来：OpenCode 演进摘要

> 完整编年、release 锚点、Steer/Queue 专章与方法局限见 **[opencode-capability-evolution.md](./opencode-capability-evolution.md)**。本节只保留**排序论证**所需的时代骨架。

| 时代 | 大致版本 / 时间 | 长出的主轴 | 对蓝图排序的含义 |
| --- | --- | --- | --- |
| **A 内核** | 0.0.45–v0.0.51 · 2025-05 | Session + auto-compact、LSP、权限窗、非交互工具限制 | 第一天就不是纯聊天：#2+#6+#8+#4 雏形同期 |
| **B 手眼回退** | v0.1–v0.3 · 2025-06–07 | MCP、Snapshot、Task/Subagent UI、Interrupt、Plan（已存在） | 工具面、回退、中断、规划角色几乎同期——不是「先堆 UI」 |
| **C 角色与权限硬化** | v0.4–v0.10 · 2025-08–09 | mode→agent；Plan/Build 权限拉锯；bash 按命令；custom tools | **Plan = 权限剖面**，不是文案；#5 依赖 #4 |
| **D 1.0 表面** | v1.0.0 · 2025-10 | OpenTUI 重写但仍连同一 server；其后 Skills | chrome 可换，**server 能力轴不归零**；Skills 属 #9 |
| **E 人机控件** | v1.1.x · 2026-01–02 | Question；Plan enter/exit tools；queued messages | 生成中已能排队——#7 弱形态 |
| **F Inbox 契约** | 2026-06–08 | Session Inbox；`Delivery=steer\|queue` | #7 工业化；依赖已有 Loop+Session |
| **G 纵深** | v2.2–v2.4 · 2026-10–11 | Steer 体验、Goal、后台 Subagent、Browser/Automations/Video、MCP events | 交互控制稳定后才大规模长生态（#10+#11+#13） |

**抽出来的依赖序（历史证明，不是审美）：**

```text
Edit/Shell(#3) ──需要──► Permissions(#4) ──使能──► Plan/Build(#5)
Loop(#2)+Session(#6) ──使能──► Steer/Queue(#7)
Session(#6) ──使能──► Compaction(#8) 的可运营形态
Tools+Permissions ──使能──► MCP tools(#11)
Permissions+Session ──使能──► Subagents(#10)
Edit 存在后 ──强烈需要──► Snapshots(#12)
Steer/Queue 产品化 ──通常晚于──► 基础工具与会话
编排(#14) 可与内置腿并行生长（Snow 事实）
```

---

## 4. Snow 今天映射到能力宇宙

**基线**：`origin/main` @ `1ba925c`。评级：已交付 / 雏形 / 缺失 / 规划中（文档已点名未实现）。

| # | 轴 | 状态 | 落点摘要（证据） |
| --- | --- | --- | --- |
| 1 | Providers/Models | **已交付** | `models.yaml`、providers 向导、`agent providers/setup/models`、openai/anthropic SDK、思考映射 |
| 2 | Agent Loop + Stop | **已交付** | `core/agent_loop.py`；`ChatSession.request_stop` → `session.cancel` |
| 3 | Workspace Tools | **雏形** | Glob/Grep/Read/Write(**仅新建**)；无 Edit/Shell/WebFetch/Question；能力工具 Skill/SkillCreate/Snow |
| 4 | Permissions | **雏形** | 工作区路径沙箱 + 敏感路径拒绝；无 allow/ask/deny 规则引擎 |
| 5 | Agents/Modes | **缺失** | 无 plan/build/explore 剖面；弱替代：内置 `plan-drafting` skill、委派 plan 文件 |
| 6 | Sessions（内置） | **雏形** | 进程内中立历史；无持久 list/continue；委派侧原生 session_id 另计 |
| 7a | Steer | **缺失** | 无 mid-turn 投递、无 Delivery 模式 |
| 7b | Queue（会话） | **雏形** | `entrypoints/agent_tui/session.py` 内存 `deque`；**仅 turn 结束后** `popleft`；不持久；取消后 `queue_paused` |
| 7c | Stop | **已交付** | 见 #2 |
| 7d | Task-FIFO | **已交付** | daemon + `task_store` 项目/分支队列——**勿与 7b 混名** |
| 8 | Compaction | **缺失** | 无 auto/manual compact |
| 9 | Skills | **已交付** | 项目/全局/内置三层；Skill/SkillCreate；`plan-drafting`/`skill-creator`/`snow` |
| 10 | Subagents | **缺失** | 无会话内子代理（有跨产品委派） |
| 11 | MCP/Plugins | **缺失** | 架构文档点名 MCP；未实现 client/server |
| 12 | Snapshots/Worktree | **缺失/雏形** | 失败 turn 回滚对话历史；无文件快照；委派 worktree/合回属 #14 |
| 13 | Automation surfaces | **部分** | `agent chat/run`、daemon、host pair；`job`/`config`/`doctor`/`mcp` 规划中（`not_available`） |
| 14 | Orchestration | **已交付** | 六目标 Adapter；coding/free；跨设备 `/v1/rpc`；有限重试→paused；热库归档 |
| 15 | Ops | **雏形** | 测试分层、task 归档；无通用 config/doctor |

### 4.1 今天的两条成功路径

```text
内置腿：读仓 / 写新文件 / skill → 轻任务，或 → Snow 工具触发委派
编排腿：delegate submit → daemon Task-FIFO → 外置原生 Agent → task show
```

蓝图不要求「取消编排、只做内置」；要求内置腿补齐编码闭环后，与编排腿形成**可互换的完成手段**（轻任务内置、重任务或异质 Agent 委派）。

### 4.2 CLI 能力树（已交付 vs 规划）

已交付：`help` `init` `skill` `upgrade` `host` `command` `exec` `delegate` `task` `daemon` `agent`。  
规划中（调用即 `not_available`）：`job` `config` `doctor` `mcp`。

---

## 5. 成熟度模型

用四个档位描述「产品线在该轴上的完成度」，避免「有/无」二元掩盖阶段感。

| 档位 | 含义 | 示例（Snow） |
| --- | --- | --- |
| **M0 概念** | 文档或口头存在，运行时无对象 | Plan 剖面；MCP serve |
| **M1 最小可用** | 主路径可跑，边界粗糙 | 当前 Write-only 工具；内存消息 FIFO |
| **M2 可运营** | 持久、可查询、可恢复、有结构化错误 | 委派 Task Store；models.yaml |
| **M3 产品化** | 默认手感正确、轴与轴正交、测试与帮助闭环 | OpenCode Session Inbox；Snow 目标：Steer/Queue 与 Stop 正交 |

**产品线整体成熟度**不是各轴平均分，而是：

1. **编排腿**已近 M2–M3（主闭环已交付，Router/Job/MCP 仍低）。
2. **内置腿**整体处在 M1：脑与循环够用，手脚与闸门未齐，会话未可运营。
3. 本蓝图的阶段就是把内置腿按历史依赖序推到 M2，并在关键轴冲击 M3，同时让编排腿补齐自动化与 Ops。

---

## 6. 分阶段蓝图

### 6.0 总览

```text
S0 基线加固（编排腿质量）     ─ 与内置腿并行，不阻塞 S1
S1 本机编码闭环 + 权限         #3+#4
S2 可运营会话 + 压缩           #6+#8
S3 交互控制产品化              #7（会话内 Steer/Queue 与 Stop 正交）
S4 可扩展运行时                #11 Client + 外联工具
S5 多角色 × 多 Agent           #5+#10 + #14 接力 + MCP Server
S6 自动化与 Ops                #13 Job + #15
S7 回退与生态纵深              #12 + Plugins/Goal 类闭环（按需）
```

每一阶段给出：**结果画面**、**退出标准**、**工作包**（粒度够以后开 `proposals/`，此处不写实现预设）。

---

### S0 — 编排腿基线加固（可与 S1 并行）

**结果画面**：六目标真实编码闭环与跨网配对的已知缺口被收口；Router 仍可未做，但「已交付」承诺与实测矩阵对齐。

**退出标准**：

- 文档「待验证」项有明确关闭或降级声明；
- Adapter 版本基线与探测错误对外部 Agent 友好；
- 崩溃恢复 / `agent_processes_alive` 等路径有回归钉。

**工作包**：

| 包 | 内容 |
| --- | --- |
| S0.1 | 逐目标真实 coding 闭环补测与契约钉 |
| S0.2 | 跨网络（非纯局域网）配对策略结论 |
| S0.3 | 委派选模/凭据过期恢复的可观测性 |
| S0.4 | 归档与 `task list --type history` 操作手册化 |

---

### S1 — 本机编码闭环 + 权限（#3+#4）

**结果画面**：不委派也能完成「读旧文件 → 改旧文件 → 跑测试 → 再改」；危险动作可配置 allow/ask/deny。

**退出标准**：

- Edit（或等价精确改写）+ Shell 默认可运行；
- Grep 正则等发现力不低于「能找引用」的日常阈值；
- 权限引擎：有序规则、默认策略明确、非交互路径不挂死；
- `agent run` 无人值守策略与委派「全放行」语义分清；
- 为 Plan 剖面预留「按 agent 覆盖权限」的配置形（即使 UI 尚未切换）。

**工作包**：

| 包 | 内容 |
| --- | --- |
| S1.1 | Edit/Write 语义升级（覆盖已有文件的安全模型） |
| S1.2 | Shell 工具与输出预算 |
| S1.3 | 权限规则引擎与敏感默认 |
| S1.4 | 发现工具增强（正则 Grep 等） |
| S1.5 | 帮助/错误码/测试：非交互 ask 行为 |

**依赖**：无强前序；与 S0 并行。**为何先做**：OpenCode 史实与常识均显示——没有改写与执行，Modes/快照/MCP 都缺少作用对象。

---

### S2 — 可运营会话 + 压缩（#6+#8）

**结果画面**：重启后续跑同一会话；长任务靠 compact 而非清屏；session 与 task 在帮助里严格分列。

**退出标准**：

- 持久会话 list/show/continue（或等价）；
- auto 与显式 compact；压缩与进行中 turn 的边界有定义；
- 文档与测试强制：`session ≠ task`。

**工作包**：

| 包 | 内容 |
| --- | --- |
| S2.1 | 会话存储 schema 与迁移策略 |
| S2.2 | continue / 跨进程恢复 |
| S2.3 | Compaction 策略与安全点 |
| S2.4 | Instructions/项目上下文加载规则 |

**依赖**：S1 的 Loop 稳定；压缩对「会改文件」的会话更有价值。

---

### S3 — 交互控制产品化（#7）

**结果画面**：生成中可 Steer 纠偏、可 Queue 预约下一指令、可 Stop；三者正交；帮助禁止与 Task-FIFO 混名。

**退出标准**：

- 显式 Delivery（steer|queue），哪怕先做内存 + 内联键位 + `agent run` 字段；
- 自动化测试：steer 不丢、queue 顺序、stop 后 pending 行为；
- 理想态对齐 OpenCode：持久 inbox + 安全步进边界；最小态也不得把「仅 turn 后 FIFO」宣称为 Steer。

**工作包**：

| 包 | 内容 |
| --- | --- |
| S3.1 | 投递模式数据模型与步进边界定义 |
| S3.2 | Steer 路径（中途注入下一模型步） |
| S3.3 | Queue 路径与 Stop/暂停正交 |
| S3.4 | 帮助、错误码、与 Task-FIFO 分列测试 |

**依赖**：OpenCode 证明 #7 建立在 Loop+#6 之上；Snow 可先增强内存语义，但验收单列。**为何不把已有 Task-FIFO 算进本阶段**：对象不同（见 §2.2 #7）。

---

### S4 — 可扩展运行时（#11 Client + 外联）

**结果画面**：本地 MCP server 工具进入同一权限与会话；WebFetch 等外联受规则约束；Skills 与 MCP 优先级清晰。

**退出标准**：

- MCP Client 一轮真实工具调用跑通；
- WebFetch（或等价）+ 权限；
- 无「默认总开关」式灰发；能力随部署可用。

**工作包**：

| 包 | 内容 |
| --- | --- |
| S4.1 | MCP Client 生命周期与工具投影 |
| S4.2 | 外联工具与 SSRF/权限默认 |
| S4.3 | Skills ↔ MCP 发现优先级 |
| S4.4 | 插件/hooks 最小钩子（若证明有调用方） |

---

### S5 — 多角色 × 多 Agent（#5+#10+#14 接力）

**结果画面**：内置 Plan/Build（及只读 Explore）可切换；会话内 subagent 可起；编排腿可把「内置产出的方案」与「外置执行」顺滑接力；MCP Server 对外暴露 Snow 能力。

**退出标准**：

- `plan` 剖面：默认否认普通项目 edit；可写方案文件；
- `build` 剖面：编码默认；
- 内联切换（不必全屏）；
- subagent 有权限天花板与嵌套上限；
- `mcp serve`（stdio）暴露已交付能力子集。

**工作包**：

| 包 | 内容 |
| --- | --- |
| S5.1 | Agent 剖面模型（提示+权限+模型偏好） |
| S5.2 | Plan/Build/Explore 内置剖面 |
| S5.3 | Subagent 工具与后台策略 |
| S5.4 | 内置→委派接力（plan 文件/上下文交接） |
| S5.5 | MCP Server |

**依赖**：S1 权限引擎；S2 会话；S4 的 MCP 经验反哺 Server。

---

### S6 — 自动化与 Ops（#13 Job + #15）

**结果画面**：Job 用同一 Core 触发收集/过滤/动作（可调用 delegate）；`config`/`doctor` 让外部 Agent 自助排障。

**退出标准**：

- `job schema` 权威；Job 不得另建一套开发队列；
- doctor 覆盖环境、配对、Adapter 探针、模型配置；
- config 可查询路径与关键键。

**工作包**：

| 包 | 内容 |
| --- | --- |
| S6.1 | Job 资源与调度器 |
| S6.2 | config 命令面 |
| S6.3 | doctor 诊断树 |
| S6.4 | 用量/成本可观测（若模型侧可提供） |

---

### S7 — 回退与生态纵深（#12 + 选配）

**结果画面**：误改可 undo；需要时 worktree 隔离；Goal 类「做到评审通过为止」按需引入；Plugins 纵深跟随真实调用方。

**退出标准**：快照与对话联合回退有主路径；不强制 Desktop Browser/Video 等与 Snow 定位无关的表面。

**工作包**：S7.1 Snapshots/Undo；S7.2 Worktree 策略与委派隔离对齐；S7.3 Goal/评审环（可选）；S7.4 Plugin 生态（可选）。

---

## 7. 依赖与「为何这个顺序」

1. **先手脚与闸门（S1），再角色（S5）**  
   OpenCode 在 v0.3–v0.4 把 Plan 和权限磨在一起；Snow 若在无 Edit 时做 Plan，只会得到「偶然只读」。

2. **先可运营会话（S2），再 Steer/Queue 产品化（S3）**  
   演进史：弱排队（2026-02）→ Inbox 契约（2026-08）。持久 pending 与步进边界建立在 Session 上。允许 S3 最小态与 S2 部分并行，但退出标准不合并。

3. **交互控制不是第一优先，也不是最后点缀**  
   它排在编码闭环与会话之后、生态大扩展之前——与 OpenCode Era E→F→G 一致。

4. **MCP Client（S4）先于 MCP Server（S5）**  
   先当消费者验证工具投影与权限，再当提供者对外暴露。

5. **编排腿（S0/S6）与内置腿并行**  
   Snow 已在 #14 领先；不必等内置腿 M3 才强化委派。Job/doctor 挂在自动化阶段，避免早期另起调度语义。

6. **Snapshots（S7）在 Edit 之后**  
   没有危险写能力，快照是空转；有了 Edit，回退成为勇气的前提。

```text
S1 ──► S2 ──► S3
 │       │
 │       └──► S5（Modes/Subagent 还需 S1 权限）
 ├──► S4 ──► S5（MCP Server）
 └──► S7（Snapshots）
S0 ∥ S1…    S6 可在 S4 后或与 S5 部分重叠
```

---

## 8. 专题：Plan mode 与其它 Modes

| 问题 | 答案 |
| --- | --- |
| OpenCode 有没有 Plan？ | **有**，且是一等 primary agent：默认不编辑普通项目文件；与 Build Tab 切换；权限+提示共同约束；另有 Explore 只读 subagent。 |
| 它重要吗？ | **重要**。属 #5，深度依赖 #4。把「先想清楚」做成**可强制的剖面**，而不是礼貌请求。 |
| Snow 今天有吗？ | **没有** OpenCode 式 Plan/Build。 |
| 为何还没有？ | 内置腿尚无 Edit/Shell；在只读+仅新建 Write 的世界里，「Plan」与「默认行为」差异不足。不是因为规划分离不重要。 |
| 弱替代 | `plan-drafting` skill；`delegate submit --file`；外置 Agent 自身的 plan/permission-mode。 |
| 何时做？ | **S5**，前提 **S1 权限引擎**就绪；交付内联切换，不交付全屏模式皮肤。 |
| Build / Explore？ | Build = 默认编码剖面；Explore = 只读 subagent 或等价只读剖面；与 Plan 同期设计，避免只有「开/关 plan」布尔。 |
| 与委派关系 | Plan 产出的方案文件应能无缝进入 #14；不要求 Plan 取代 delegate。 |

---

## 9. 专题：交互控制只是轴之一

本蓝图**承认** Steer/Queue/Stop 是成熟产品的一等能力（OpenCode schema/specs/TUI 文档与 2026 下半年大量 PR 为证），并在 S3 给出退出标准。

本蓝图**拒绝**把整份产品叙事写成「补上 Queue/Steer 的差距备忘录」。理由：

- 能力宇宙有 15 轴；OpenCode 先长工具、权限、Modes、会话，才契约化 Inbox；
- Snow 的差异化叙事在 #14 编排腿；
- 用户学习目标是「产品线有哪些轴、何种顺序」，不是「跟 OpenCode 抠三个键位」。

四列分名表（会话 Steer / 会话 Queue / Stop / Task-FIFO）见 §2.2 #7；细节与 Snow 对照见演进附录。

---

## 10. Snow Overlay：编排如何与内置会合

### 10.1 定位句

> **Snow = 跨 Agent / 跨设备编排运行时 + 逐渐成熟的可选内置 Agent。**  
> 学 OpenCode 的**能力语义与演进顺序**，不学全屏外壳；不放弃委派去「只做另一个 OpenCode」。

### 10.2 会合模式（蓝图期许）

| 模式 | 说明 |
| --- | --- |
| **内置闭环** | 轻中型改动：Plan→Build→自测，全在腿 A |
| **内置策划 + 外置执行** | 腿 A 写方案文件 → `delegate submit` → 腿 B 交付 |
| **纯外置** | 人/外部 Agent 直接 delegate（今天主路径） |
| **跨设备** | 配对后 `--host` 转发委派/任务；不转发任意 exec |

### 10.3 语义对齐清单（防混名）

| 对象 | 腿 | 持久否 | 串行维度 |
| --- | --- | --- | --- |
| 内置 Session | A | S2 后应是 | 单会话执行 |
| 会话 Inbox 项 | A | S3 理想态是 | Steer/Queue 投递 |
| Task | B | 是 | 项目/分支 FIFO |
| Host pairing | B | 是 | 设备信任 |

---

## 11. 刻意非目标

| 非目标 | 理由 |
| --- | --- |
| **复制全屏 TUI / OpenTUI** | AGENTS.md 已定内联对话；chrome ≠ 能力 |
| **克隆 OpenCode Desktop/Browser/Video 表面** | 与 Snow 编排定位无关；学语义不学产品皮 |
| **把 `opencode pair` 当成 host 配对来学** | 前者是同 server 的 Web/App 登录链；Snow `host pair` 是跨机委派执行权 |
| **用内置 Agent 取代委派** | 否定产品存在理由；六目标异质能力不可被单一 runtime 吃掉 |
| **跨设备任意远程 shell** | 已刻意移除；只开放委派与任务 RPC |
| **默认关闭的功能旗标 / 灰度门** | 工程约束：功能随部署可用；凭据≠开关 |
| **把 Task-FIFO 宣称为 Steer/Queue** | 对象模型谎言，破坏 AI Native 可发现性 |
| **本期蓝图绑定具体 UI 键位美学** | 键位可后定；先定 Delivery 语义与退出标准 |

---

## 12. 如何用这份蓝图

1. **开提案**：从某阶段工作包（如 S1.1）切入 `proposals/`，不从「Must gaps」短名单倒推。
2. **做取舍**：新增能力先问落在哪一轴、处于哪一成熟度档、依赖是否满足。
3. **写帮助**：对外叙事保持轴名稳定；session/task/steer/queue 分列。
4. **对照行业**：大版本能力疑问先查演进附录，再查 OpenCode tip/docs。
5. **更新规则**：能力宇宙或阶段边界变化时，**原位改本蓝图**；附录补证据；薄路线图只改索引。

---

## 13. 文档集权威关系

| 文件 | 角色 |
| --- | --- |
| **本文件** `agent-product-blueprint.md` | **唯一主蓝图** |
| `opencode-capability-evolution.md` | 证据附录（发布史→轴） |
| `snow-agent-product-roadmap.md` | 薄索引 → 本蓝图阶段 |
| `opencode-capability-universe.md` | OpenCode 细粒度补充笔记；**非**主蓝图，冲突时以本文件为准 |
| `opencode-gap-roadmap.md` | **历史差距清单，已废黜为权威**；仅作考古 |

调研 tip：OpenCode `dc390b6`；Snow `1ba925c`；撰写日以仓库 fetch 时为准（2026-11-26）。
