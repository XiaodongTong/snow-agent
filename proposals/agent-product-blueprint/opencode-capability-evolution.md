# OpenCode 能力演进证据附录

- **角色**：支撑主蓝图 [agent-product-blueprint.md](./agent-product-blueprint.md) 的**证据附录**——回答「这些能力轴从哪次发货长出来、何种顺序」。不是差距备忘录，也不以 Queue/Steer 为全文中心。
- **仓库**：`anomalyco/opencode`（历史 `sst/opencode` 同仓）；首页 [opencode.ai](https://opencode.ai)，文档 [opencode.ai/docs](https://opencode.ai/docs/)。
- **调研 tip**：本地克隆 tip **`dc390b6`**（2026-11-26）；GitHub Releases **904** 条；主线里程碑至 **v2.4.2**（2026-11-26）。CHANGELOG.md 声明为 OpenCode **V2** 发行说明（约自 v2.0.26 / 2026-10 起）。
- **主证据源**：
  1. `gh api --paginate repos/anomalyco/opencode/releases`（全文 body 扫描）
  2. 仓内 `CHANGELOG.md`（约 2018 行，覆盖 v2.0.26→v2.4.x）
  3. 文档 MDX：`services/site/src/docs/content/*.mdx` 与公开 docs
  4. 源码：`packages/schema/src/session-inbox.ts`、`packages/core/src/session/inbox.ts`、`specs/v2/session.md`、`packages/core/src/tool/plugin/*`、`packages/core/src/agent.ts`
- **诚实边界**：早期 v0.x 多数 release body 极短；「首次出现」以 **release 正文首次可检索提及** 或 **带语义的 git 提交/迁移** 为准。营销「steer your sessions」与协议 `Delivery=steer|queue` 区分标注。日期均为 UTC 发布日或提交日，除非另注。

---

## 0. 四类「队列 / 控制」必须分列

成熟 Agent 产品里至少有四类不同对象，**禁止混名**（主蓝图 #7 / #14 引用本表）：

| 概念 | OpenCode 语义（现行） | 解决什么失败 | 不是什么 |
| --- | --- | --- | --- |
| **Steer** | `Session.Inbox.Delivery = "steer"`（默认）：Agent **仍在工作**时，跟进提示排到**下一安全步进边界**再进入模型可见历史 | 跑偏但不想整轮作废 | 不是取消；不是等本轮完全结束 |
| **Queue** | `Delivery = "queue"`：inbox 中等待，**会话空闲边界**一次投递一条；idle 时仍优先 pending steers | 边看边写后续，但不插入当前工具批 | 不是 Task 项目 FIFO；不是「发送即新开一轮」 |
| **Stop / Interrupt** | `POST /api/session/:id/interrupt` 等；`resume=true` 时中断后可续 pending steers/控制项，queued 仍等 | 失控循环、错工具、烧钱 | 不是 Steer |
| **Task / 项目 FIFO** | OpenCode 单运行时**弱**；Snow 委派 task 队列是另一产品轴 | 同仓同分支串行交付 | 不是会话 prompt inbox |

契约原文（schema，调研 tip）：

> `steer delivers before the agent's next model call, even mid-work. queue waits until the agent finishes its current work, then delivers one queued item at a time. Sending defaults to steer.`  
> — `packages/schema/src/session-inbox.ts` `Delivery`

公开 TUI 操作（能力语义暴露，非全屏目标）：

> While OpenCode is working, **Enter** steers the active session; press **Ctrl+X**, then **Enter** to queue the prompt for later.  
> — [opencode.ai/docs/cli/tui/](https://opencode.ai/docs/cli/tui/) / `services/site/src/docs/content/cli/tui.mdx`

---

## 1. 能力轴总表（按证据首次落点）

| 能力轴 | 首次可证落点 | 证据类型 | 备注 |
| --- | --- | --- | --- |
| 持久 Session + 自动 Compaction | **0.0.45** 2025-05-14 | release | 「auto-compact/summarize for indefinite sessions」 |
| LSP 自动发现 | 0.0.45 | release | 与 compact 同批 |
| Permissions UI / 非交互限制 | **v0.0.51** 2025-05-17 | release | permission window；tool restriction flags |
| 可配置 Shell | v0.0.51 | release | shell via config |
| 图片粘贴 | v0.0.51 | release | ctrl+v paste images |
| Task / Subagent 工具渲染 | **v0.1.99** 2025-06-19 | release | task tool rendering；后曾 disable 再 restore |
| MCP Client（早期） | **v0.1.121** 2025-06-23 | release | 「more graceful mcp failures」→ 已有 MCP |
| Interrupt（Escape） | **v0.1.127** 2025-06-24 | release | escape key interrupt debounce |
| Snapshot（文件级） | **v0.1.173** 2025-07-01 | release | 「snapshot functionality」 |
| Plan mode（早期） | **v0.3.13** 2025-07-16 | release | 「enable bash tool in plan mode」→ plan 已存在 |
| Agent/Mode 合并为 Agent | **v0.4.0** 2025-08-08 | release | Merge agent and mode；Tab 切换；@ subagent |
| Worktree 支持修补 | **v0.5.29** 2025-08-30 | release | isomorphic-git → git diff for worktree |
| Bash 权限按命令模式 | **v0.9.0** 2025-09-15 | release | bash permissions key off of command pattern |
| Custom tools / Plugin tools | **v0.10.0** 2025-09-18 | release | support custom tools |
| TUI 1.0 重写（OpenTUI） | **v1.0.0** 2025-10-31 | release | **chrome 变更，非新能力轴**；仍连同一 server |
| Explore 内置 subagent | **v1.0.120** ~2025-11-28 | release/git | 「Added explore agent…」；`813d287a09` |
| Skills | **v1.0.186** 2025-12-22 | release | 「Added Agent Skills support」；commit `8fe0715928` |
| Question 工具 | **v1.1.7** 2026-01-08 | release | interactive question tool |
| Plan enter/exit 工具 | **v1.1.19** 2026-01-14 | release | 「Add plan mode with enter and exit tools」 |
| Queued messages（早期形态） | **不晚于 v1.1.53** 2026-02-05 | release | 「aborting with queued messages」 |
| Session Inbox + `Delivery=steer\|queue` | **2026-08-12** `a7642737c` / `#42109` | git | migration `20260812181746_session_inbox.ts`；前身 `20260603…session_input_inbox` |
| App：queue and steer follow-ups | **2026-08-25** `#44683` | git | 产品化跟进投递 |
| Steer 时后台化运行中工作 | 合入 **v2.2.0** 窗口（`#57142`，2026-10-19） | release/PR | 「Move running work to the background when you steer」 |
| `/goal` 循环 | **v2.2.1** 2026-10-29 | release | 直到 reviewer 确认 |
| Mod+Enter 提升 queue→steer | **2026-11-10** `#63111`；亮相 **v2.3.0** | git/release | 交互精炼 |
| 后台 Subagent 默认 | **v2.3.0** 2026-11-13 | release | Background Subagents by Default |
| Desktop Browser / Automations / Video | **v2.4.0** 2026-11-23 | release | 扩展面纵深 |
| MCP Events / 协议协商 | **v2.4.0** 附近 | changelog | MCP protocol probe；events beta |
| Plan 规则写入 system prompt | **v2.4.2** 2026-11-26 | release | Plan mode's rules are in the system prompt |

**未知 / 未钉死**

- Plan **第一次**以完整产品形态引入的确切 tag：早于 v0.3.13；更早 body 未写「introduce plan」。
- 「Queued messages」在 2026-02 前是否有未发布实现：release 未提。
- V1→V2 对外 tag：主线未见 `v2.0.0`；CHANGELOG 约自 **v2.0.26（2026-10-08）** 按 V2 书写。
- GitHub `/releases/latest` 可能仍指向 v1.x 线（调研时见 `v1.19.6`）；能力锚点以 **tag 正文 + tip 源码** 为准，不以 `latest` 别名单独定论。

---

## 2. 编年史：按时代归纳

### Era A — 可跑的编码 Agent 内核（2025-05，v0.0.x）

**代表**：`0.0.45`、`v0.0.51`。

- 多步会话 + **自动压缩**（「无限会话」）
- LSP
- 权限窗与非交互工具限制
- 可配置 shell、图片粘贴

含义：从第一天起就是 **会话 + 工具 + 权限雏形 + 压缩**，不是纯聊天。

### Era B — 手、眼、扩展与回退（2025-06 → 2025-07，v0.1–v0.3）

| 月份 | 能力 | 证据 |
| --- | --- | --- |
| 2025-06 | MCP 容错 | v0.1.121 |
| 2025-06 | Task tool UI | v0.1.99 |
| 2025-06 | Escape interrupt | v0.1.127 |
| 2025-07 | Snapshot + file watcher | v0.1.173 |
| 2025-07 | Plan mode 调 bash | v0.3.13 |

含义：工具面、回退、子代理、中断、规划角色在公开史上几乎同期——成熟度不是「先堆 UI」。

### Era C — 角色一等公民与权限硬化（2025-08 → 2025-09，v0.4–v0.10）

- `v0.4.0`：mode 废弃，统一 agent；primary Tab 循环；`@` subagent。
- Plan/Build 反复修（plan bash 不得改仓、切 build 通知 agent、去掉 plan edit 等）。
- `v0.9.0`：bash 权限按命令模式。
- `v0.10.0`：custom tools；compaction 后 synthetic user prompt。

含义：**Plan 不是文案**，是与权限/工具白名单一起磨出的闸门。

### Era D — 产品化与 1.0 表面（2025-10 → 2025-12）

- `v1.0.0`：TUI 全量重写为 OpenTUI；**仍连同一 server**。
- `v1.0.120`：内置 **Explore** 只读 subagent。
- `v1.0.186`：Skills。

含义：1.0 主要是交互表面现代化；学习时应拆开「OpenTUI / 全屏」与「server 能力」。Explore 属 #5/#10，不是 chrome。

### Era E — 人机交互控件成形（2026-01 → 2026-02，v1.1.x）

| 能力 | 证据 |
| --- | --- |
| Question 工具 | v1.1.7 |
| Plan enter/exit 工具 | v1.1.19 |
| 会话内 queued messages | v1.1.53 / v1.1.54 |

含义：生成进行中已能排队——后来 `queue` delivery 的产品前身；当时尚未写成 steer/queue 二元契约。

### Era F — V2 Session Inbox：Steer/Queue 契约化（2026-06 → 2026-08）

| 日期 | 事件 | 证据 |
| --- | --- | --- |
| 2026-06-03 | V2 session runtime；`session_input_inbox` | `#30632`；migration `20260603141458_session_input_inbox.ts` |
| 2026-08-12 | Generic Session Inbox；`Delivery` `steer`\|`queue` | `#42109`；`session-inbox.ts` |
| 2026-08-25 | App：queue and steer follow-up prompts | `#44683` |

`specs/v2/session.md` 固化要点：

- Prompt 准入先写 durable `session.inbox.enqueued`；投递前不在模型可见历史。
- `steer` 默认；Safe Step Boundary 按入队序投递；compaction/move 控制项形成边界。
- `queue` 在可继续时保持 pending；idle 先清 steers，再投一条 queue。
- Interrupt 停本地执行但不删除 pending；`resume=true` 续 steers/控制项，queued 仍等。

含义：「边跑边指导」的工业级抽象。

### Era G — 体验纵深与生态扩展（2026-09 → 2026-11，v2.2–v2.4）

| 能力 | 证据 |
| --- | --- |
| 排队预览/可编辑 queued | `#48091`、`#57569`；v2.2.0 |
| Steer 时后台化运行中工作 | `#57142`；v2.2.0 |
| 分组显示 queued vs steered | `#57561`；v2.2.0 |
| Mod+Enter 提升 queue→steer | `#63111`；v2.3.0 |
| 后台 Subagent 默认 | v2.3.0 |
| `/goal` | v2.2.1 |
| Desktop Browser、Automations、Video、MCP 协议/事件 | v2.4.0 + CHANGELOG |
| Plan 规则写入 system prompt | v2.4.2 |

含义：交互控制从契约走向默认手感后，才大规模长 Browser/Automation/Media/MCP events——对应主蓝图「S3 之后才是生态纵深」的排序依据。

---

## 3. 交互控制轴：工作方式（现行）

1. **准入**：`Session.prompt`（或等价）写入 inbox 行 + durable event；`resume` 控制是否立刻 wake。
2. **投递**：runner 在步进边界 `promote`：  
   - 范围 `"steer"`：只提升 steers；  
   - 范围 `"input"`：无 steer 时才允许一条 queue。  
   见 `packages/core/src/session/inbox.ts`。
3. **可见性**：投递时原子变成用户/synthetic 消息；compaction/move 控制项被消费但不进 transcript。
4. **UI**：工作中 Enter→steer；显式组合键→queue；可将 queue 项改 delivery 为 steer。

### 与 Snow 已有对象的对照（供主蓝图 §4 引用）

| | OpenCode Queue | OpenCode Steer | Snow TUI FIFO | Snow Task FIFO |
| --- | --- | --- | --- | --- |
| 对象 | 会话 prompt inbox | 同左，不同 delivery | 进程内 `deque[str]` | 持久委派 task |
| 何时投递 | 会话空闲边界 | 下一安全步进（可中途） | **仅当前 turn 结束后** | 项目槽位空闲且 claim 成功 |
| 中途纠偏 | 否 | **是** | **否** | 否（pause/cancel） |
| 跨进程 | 是 | 是 | **否** | 是 |

结论：Snow 有 **Queue 的弱同类** 与 **不同的 Task FIFO**；**没有 Steer**。不得写成「已有队列≈已对齐 OpenCode」。

---

## 4. 其它主轴证据摘录

### 4.1 Tools

现行内置插件目录见 `packages/core/src/tool/plugin/`（tip 约 26 个 `.ts` 工具模块）。  
文档分组：[tools](https://opencode.ai/docs/tools/) — Files / Commands / Web / Images / Interaction / Automation / Browser / Extensions。

### 4.2 Permissions

[permissions](https://opencode.ai/docs/permissions/) — 有序 `(action, resource) → allow|ask|deny`；默认未匹配为 ask；V2 字段 `permissions` / `shell` / `subagent`。  
早期：v0.0.51；命令模式：v0.9.0。

### 4.3 Agents / Plan / Build / Explore / Subagent

- v0.4.0：mode→agent。  
- 内置（docs/agents）：`build`（primary 默认，`packages/core/src/agent.ts` `defaultID`）、`plan`（primary，不编辑普通项目文件）、`general` / `explore`（subagent）。  
- Plan：2025-07 起持续硬化；2026-01 enter/exit tools；2026-11 system prompt 写入规则。

### 4.4 Compaction

- 0.0.45 即有。  
- [compaction](https://opencode.ai/docs/compaction/) — `auto`、`keep.tokens`、手动 API、安全点、排在等待 prompts 之前。  
- V2：背景 compaction。

### 4.5 Sessions

贯穿全史；V2：`specs/v2/session.md`（inbox、durable events、claim/recovery）。

### 4.6 MCP / Plugins / Skills / Snapshots / Worktree / Automations

| 轴 | 文档 | 首次/关键证据 |
| --- | --- | --- |
| MCP | [mcp-servers](https://opencode.ai/docs/mcp-servers/) | v0.1.121+；V2 protocol probe、events |
| Plugins | [plugins](https://opencode.ai/docs/plugins/) | 贯穿 v0.x；V2 GUI plugins |
| Skills | [skills](https://opencode.ai/docs/skills/) | v1.0.186 |
| Snapshots | [snapshots](https://opencode.ai/docs/snapshots/) | v0.1.173；`/undo` `/redo` |
| Worktree | tools/docs + releases | v0.5.29+ |
| Automations | v2.4.0 | cron / timer / MCP event |

### 4.7 入口面

`opencode` TUI、`opencode run`、server/API、Desktop、Mobile、ACP、插件 SDK。  
**学习要点**：入口多样，**能力语义一份**。

### 4.8 OpenCode 弱覆盖（Snow 可诚实宣称的缝隙）

- 跨设备 host 配对与 IP 绑定凭据
- 跨产品 Agent Adapter 矩阵 + 项目 Task-FIFO + 受控 Git 合回
- AI Native 单一 CLI 同时编排异质原生 Agent

**易混名**：OpenCode 的 `opencode pair`（docs `cli/web.mdx`）是给**同一 OpenCode server** 签发 Web/App 登录链（可选隧道暴露），**不是** Snow 的 `host pair`（另一台机器成为委派执行端 + 凭据与来源 IP 双重校验、只开放任务 RPC）。

这些构成主蓝图 **#14 Orchestration**，不是 OpenCode 发布史的主线。细粒度 A–F 穷尽笔记见非权威补充稿 [`opencode-capability-universe.md`](./opencode-capability-universe.md)。

---

## 5. 从演进史抽出的能力地图（依赖序）

```text
1  Providers/Models
2  Agent Loop + Cancel
3  Workspace Tools
4  Permissions/Policies
5  Agents/Modes (Plan/Build/Explore)
6  Sessions
7  Interaction Control（Steer / Queue / Interrupt）
8  Compaction/Instructions
9  Skills
10 Subagents
11 MCP / Plugins / Hooks
12 Snapshots / Worktree
13 Automation surfaces
14 Orchestration（跨运行时）— OpenCode 弱；Snow 主场
15 Ops
```

完整产品叙事、成熟度与阶段蓝图见 [agent-product-blueprint.md](./agent-product-blueprint.md)。

---

## 6. 方法附录

| 步骤 | 做法 |
| --- | --- |
| Release 枚举 | `gh api --paginate` → 904 条；keyword 扫描 body；里程碑 tag 全文摘录 |
| 克隆 | tip `dc390b6`；`CHANGELOG.md`；sparse/部分 checkout 读 schema/specs/docs |
| 源码 | ripgrep `steer`/`queue`/`inbox`/`permission`/`compact`/`mcp` |
| 文档 | `services/site/src/docs/content/`；公开 sitemap |
| 交叉 | Steer/Queue 用 migration 时间戳 + commit 日期交叉验证 |

**局限**：未逐条人工阅读全部主线 release；未回溯历史文档存档页。单轴「精确第一 commit」可再开 `git log -S` 深挖。
