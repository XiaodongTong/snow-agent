# Snow-agent 相对 OpenCode 的能力差距与内置 Agent 路线图

> **历史文档（已废黜为权威）**  
> 主蓝图请读 [`agent-product-blueprint.md`](../agent-product-blueprint.md)；证据附录 [`opencode-capability-evolution.md`](../opencode-capability-evolution.md)；薄索引 [`snow-agent-product-roadmap.md`](../snow-agent-product-roadmap.md)。  
> 本文仅作早期「Must/Should 差距表」考古快照，**不是**产品线蓝图。

- 对照基线：本机 `XiaodongTong/snow-agent` 最新 `origin/main`（`1ba925c`，2026-11-26 已 fast-forward）
- 主参考：OpenCode（sst/opencode / opencode.ai）的**能力面与产品演进**，非终端 UI chrome
- 产品硬约束（晓冬 佟）：**不**把 OpenCode 全屏 TUI 布局纳入路线图；Snow 保持内联 / 非全屏对话面
- 工程约束：遵循现行 `AGENTS.md`（能力默认可用、不引入默认关闭的功能开关；改动同步文档与测试；生产文件字节预算等）

---

## 1. OpenCode 已成熟成什么（只谈能力轴）

OpenCode 已从「能跑一轮对话」长成完整的编码 Agent 运行时：工作区读写与定向编辑、Shell（含后台）、Web 拉取/搜索、技能与自定义 Agent/Subagent、MCP 扩展工具、按动作/资源的 allow·ask·deny 权限、跨进程持久会话（续接/导出导入/多会话）、临近上下文上限时的压缩、以及对话与文件变更可回退的快照。机读 `run`、可选 serve API、插件与 worktree 等把同一套能力接到无人值守与编排场景。**参考的是这套能力面，不是它的全屏 TUI。**

---

## 2. snow-agent 现在在哪（白话）

Snow 已经有两条腿：

1. **协同与委派（差异化主场）**：本机 `command`/`exec`；设备 `host` 配对与凭据+IP 校验；`daemon` + 持久 `task`；对 Codex / OpenCode / Claude Code / Antigravity / ZCode / Cursor 的 `coding`（preflight 既有改动提交 → 实现 → 自测校验 → 受控提交）与 `free`（只跑提示词、不提交）委派闭环，跨设备经配对 HTTP 转发委派/任务操作。
2. **内置 Agent Loop（可用但尚未「能独立编码闭环」）**：`models.yaml` + models.dev 目录驱动的供应商向导与 `agent providers` / `setup` / `models`；OpenAI/Anthropic 协议中立会话历史；Skills（项目/全局/内置）与 Skill / SkillCreate / Snow 能力工具；工作区 Glob / Grep（字面量）/ Read / **仅新建** Write；`agent chat` 内联滚动缓冲对话与 `agent run` 单轮。

换言之：Snow 擅长「调度别的成熟 Agent + 跨设备任务」；内置 Agent 已能读仓、写新文件、发现技能并触发委派，但还不能像 OpenCode 那样在自身循环里改旧文件、跑命令、扛长会话与扩展工具生态。

---

## 3. 差距清单（相对成熟 Agent CLI；排除全屏 TUI）

### Must（内置 Agent 要成为可用编码面）

| 名称 | 为何重要 | 何谓够好 |
| --- | --- | --- |
| **定向编辑既有文件** | 现 Write 只新建；真实改 bug/改接口必须改旧文件 | 提供精确替换（及必要时整文件覆盖），路径仍锁在工作区且敏感路径不可写 |
| **Shell / 本机命令工具** | 无命令则无法跑测试、构建、git 诊断；编码闭环断在自测 | Agent 可在工作区执行受控命令，输出可截断回灌，超时与取消可预期 |
| **危险工具权限模型** | Shell/编辑一上线即高权限；成熟 CLI 用 allow/ask/deny 约束 | 按动作+资源可配置允许/询问/拒绝；交互内联可审批，`agent run` 有明确无人值守策略（与委派「全放行」语义分开文档化） |
| **会话持久化与续接** | 现会话主要活在进程内；重启即丢，无法对照 OpenCode 的 session 生命周期 | 会话落盘、可 list/show/continue，跨 `chat`/`run` 复用同一历史与工具产物索引 |
| **上下文压缩** | 长任务必撞窗口；无压缩则只能 `/clear` 或靠外层委派 | 近上限自动（或显式）摘要旧轮次，保留近端细节与关键文件锚点，行为默认可直接用 |
| **MCP 客户端** | 成熟 Agent CLI 用 MCP 接外部工具/资源；Snow 文档亦将 MCP 列为后续入口 | 项目/全局声明 MCP server，工具进入同一 Agent 循环与帮助/错误信封 |
| **检索与只读外联补齐** | Grep 仅字面量、无 Web 拉取，调研与精确定位弱于参考面 | Grep 支持正则（保留 literal）；至少具备 WebFetch 一类只读拉取 |

### Should（体验与可编排性）

| 名称 | 为何重要 | 何谓够好 |
| --- | --- | --- |
| **附件 / 多模态输入** | 截图、PDF、指定文件是常见输入 | `run`/对话可附文件；图片等按模型能力进入请求 |
| **命名 Agent / Subagent** | OpenCode 用 build/plan/explore 等切职责；Snow 内置仍是单一循环 | Markdown/配置定义主 Agent 与只读/调研子 Agent，父会话可后台委派子会话 |
| **会话导出导入与用量可见** | 便于迁移、审计与成本感知 | export/import JSON；粗粒度 token/费用汇总（不泄 prompt 正文） |
| **变更快照与可回退** | 误改可退是成熟编码 Agent 标配 | 轮次级文件快照，支持对话+工作区联合回退（Git 仍是权威备份） |
| **stdio MCP 服务端（Snow 能力外露）** | 外部 Agent 除 CLI 外需要标准工具面；架构文档 P2 已点名 | 与 CLI 同源 Core 暴露委派/任务/主机等只读与安全写操作 |

### Later（增强，不挡「能编码」）

| 名称 | 为何重要 | 何谓够好 |
| --- | --- | --- |
| 插件 / 事件钩子 | 扩展生命周期逻辑 | 包或本地目录钩子，默认可装即可用 |
| Worktree / 并行会话隔离工具 | 同仓并行实验 | 会话可创建/迁入 worktree（与委派分支队列语义对齐、不打架） |
| 结构化提问（Question） | 关键决策需人点选 | 内联呈现选项，不引入全屏表单向导（首跑供应商向导除外） |
| WebSearch、后台长进程、浏览器、图像生成、Code Mode | 参考面有，非最短路径 | 按真实需求逐项验收，避免为对齐而堆功能 |

**明确不做 / 不做进本路线图：** 复制 OpenCode 全屏 TUI、备用屏独占滚动条、以全屏 chrome 为中心的交互重构。内联 transcript + 终端原生 scrollback 继续是聊天表面的产品选择。

---

## 4. 分阶段路线图（内置 Agent + 保持 Snow 差异化）

### 阶段 A — 编码最小闭环（Must 前三项）

交付 Edit（精确替换）+ Shell + 权限规则，使 `agent chat` / `agent run` 能在本机完成「改代码 → 跑测试 → 读失败 → 再改」。权限随工具默认生效，无「先开 flag」；文档与 `cli-usage` / 架构文同步。  
**差异化：** 复杂/跨设备/需原生强 Agent 的任务继续走 `delegate`；内置 Agent 经既有 Snow 工具把任务丢给 daemon，而不是在内置循环里重造六家 Adapter。

### 阶段 B — 长会话可运营（Must：持久化 + 压缩）

会话存储、续接、list/show；上下文压缩。内联 UI 只增加会话选择/续跑所需的最小命令，不改全屏布局。  
**差异化：** 内置会话 ≠ 委派 `task`；task 仍是跨 Agent/跨设备的权威执行实例，内置会话服务本机对话与单轮自动化。

### 阶段 C — 扩展面与发现力（Must：MCP 客户端 + Grep/WebFetch）

MCP 客户端接入；Grep 正则；WebFetch。Skills 继续作为「说明书」层，MCP 作为「可执行工具」层，避免两套发现互相覆盖却无优先级说明。  
**差异化：** Snow 的 AI Native CLI/帮助仍是外部 Agent 的主发现路径；MCP 是补充入口，不取代 `--help` 契约。

### 阶段 D — 内置多角色 × 外置多 Agent（Should 前几项）

命名 Agent/Subagent、附件、会话导出与用量；可选 stdio MCP 服务端把 host/delegate/task 能力标准外露。  
**差异化守住：** OpenCode 式 Subagent 解决「一个产品内的角色分裂」；Snow 的 host 配对、项目 FIFO、coding/free 工作流、六目标 Adapter 解决「多个产品与多台设备上的执行」。二者叠加，不互相替代。

### 阶段 E — 安全回退与生态（Should 快照 + Later 择优）

文件/对话快照回退；按需插件、worktree、WebSearch 等。`job` / `config` / `doctor` 等资源面按原架构规划推进，但不绑死在「对齐 OpenCode」叙事上。

---

## 5. 执行时注意（防跑偏）

- 对照 OpenCode 学**工具完备度、会话生命周期、权限、MCP、压缩**；聊天表面继续内联。
- 不引入默认关闭的功能门控；部署参数（密钥、MCP URL、权限规则）与功能开关分开。
- 每阶段同步 `docs/`、测试分层（默认快测；共享委派运行时才加重型矩阵）与源码字节预算。
- 内置 Agent 变强后，委派仍是一等能力：Snow 的产品故事是「可委派的协同编排 + 可选内置循环」，不是「第二个 OpenCode 克隆」。
