# 委派目标的供应商、模型与思考强度目录

六个委派目标（Codex、OpenCode、Claude Code、Antigravity、ZCode、Cursor）的模型目录查询能力与单任务指定能力实测结论。调研任务书见 `proposals/v1/09-agent-model-selection-research-plan.md`；调研日期 2026-11-19，实测环境为本机 macOS arm64（各目标版本见分篇），ZCode 部分沿用同日已交付的选模调研（[model-selection](../agent-delegation-research/model-selection.md)）。

Snow 已按本结论交付对应产品能力：`snow-agent delegate models --agent AGENT` 返回下表规范化目录；`delegate submit` 接受 `--provider/--model/--reasoning/--fast`，未指定时保持目标 Agent 自己的当前模型（ZCode 始终由账号套餐固定选模，任务级指定选项不接受）。现行命令契约见 [CLI 使用指南](../cli-usage.md)。

## 查询表：能查到哪些可用组合

| 目标 | 供应商 | 模型 | 思考强度 | fast 层 | 账号可用性 | 默认值 |
| --- | --- | --- | --- | --- | --- | --- |
| Codex | config `[model_providers.*]`，账号目录无需指定（[codex](codex.md)） | `codex debug models` JSON，12 个 slug（2 个 hide） | 每个 slug 的 `supported_reasoning_levels[].effort` | 每个模型带 `additional_speed_tiers:["fast"]`（`service_tier="priority"`，实际生效待验证） | 目录即账号视角 | config `model` / `model_reasoning_effort`（TUI 上次选择） |
| OpenCode | `opencode models --verbose` 的 `providerID`，按 provider 分组 | 同命令，`provider/model` 复合 id | 每个模型的 `variants` 键即 `--variant` 取值 | 不支持 | models.dev 目录 + 凭据/自定义 provider 混合，随设备配置变化 | config `model`（本机未设，取已认证默认） |
| Claude Code | 无供应商维度，由设备登录/中转配置决定 | 无头无目录；`--model` 收别名（fable/opus/sonnet/haiku）或全名透传 | `--effort` 固定档位 low/medium/high/xhigh/max（help 静态面） | 不支持（usage 里有 `speed` 字段，无 CLI 入口） | 不可枚举，实际生效模型由回执 `modelUsage` 记录 | settings env `ANTHROPIC_MODEL`（若设）或 CLI 当前选择 |
| Antigravity | 无供应商维度（Google 登录） | `agy models` 全量 id 列表，思考强度内嵌在 id 后缀 | id 后缀（-low/-medium/-high/-xhigh/-max），或裸 `--effort` 与基础 id 原生组合 | 不支持 | `agy models` 即账号可用项 | 账号模型选择器，程序不可读 |
| ZCode | 按 Start Plan / Coding Plan（Individual 或 Team）分组；账号族由登录决定（[zcode](zcode.md)） | Start Plan 取实时余额权益（按内置目录归一）；Coding Plan 取内置规则（`GLM-5.3` / `GLM-5.3-Flash`） | `high`（原生 `session/create` 回执实证） | 不支持 | Start Plan 实时权益与已知内置目录分别表达；登录/连接缺失仍可显示已知目录 | 与任务启动规则一致（Start Plan 优先 `GLM-5.3-Flash`，不可用回退已连接 Coding Plan；权益未知时标注推荐默认与状态） |
| Cursor | 无供应商维度（账号侧路由） | `agent models` 全量扁平 id（284 个，含 auto） | id 后缀（low/medium/high/xhigh/max/none） | `-fast` 后缀 id；括号参数形式 `[fast=...]` 实测被本账号拒绝 | 列表即账号可用项 | `(current)` 标记的 id（查询时点可见，易变） |

## 指定表：能按任务指定哪些值

| 目标 | provider | model | reasoning | fast | 续接语义 | 关键限制 |
| --- | --- | --- | --- | --- | --- | --- |
| Codex | `-c model_provider='<id>'`（键已验证识别；未知 provider 原生报错） | `exec -m <slug>`，rollout `turn_context.model` 实证 | `-c model_reasoning_effort='<level>'`，`turn_context.effort` 实证 | `-c service_tier='priority'`（键已验证识别，实际提速待验证） | `exec resume` 接受同一组 `-m/-c` | 目录可读时提交值先经 Snow 校验；不可读时透传由原生报错 |
| OpenCode | `-m provider/model` 复合（必须成组），server log `llm.runtime selected` 实证 | 同左 | `--variant <key>`，仅 help 与目录佐证，本机凭据过期未复现真实生成 | 不支持 | `run -s <id>` 接受 `-m/--variant` | provider 不在目录时透传（可能是 config 自定义 provider）；原生错误形同为笼统 UnknownError |
| Claude Code | 不接受 | `--model <别名或全名>`，回执 `modelUsage` 实证（别名经中转映射为实际模型） | `--effort <level>`，接受已验证，实际档位效果无法与账号侧区分 | 不接受 | `--resume` 轮同样附加（help 层面；真实续接未复测） | 目录不可枚举，值透传；`modelUsage` 是唯一生效证据 |
| Antigravity | 不接受 | `--model <id>`，会话库 blob 记录所传 id 实证 | `--effort <level>`，原生组合成 `gemini-3.8-flash-low` 落库实证 | 不接受 | `--conversation` 轮同样附加 | 内嵌后缀 id 与 `--effort` 冲突时 Snow 拒绝（原生优先级未验证） |
| ZCode | 不接受（任务级指定整体拒绝） | 不接受；适配器按账号套餐固定 | 不接受 | 不接受 | 任务自身 `zcode-model.json` 固定选择，各轮一致 | 默认逻辑保持不变，见 [model-selection](../agent-delegation-research/model-selection.md) |
| Cursor | 不接受 | `--model <id>`，stream-json init 事件 `model` 字段实证 | 组合进 id 后缀（Snow 按 base+reasoning 组合并对目录校验） | `-fast` 后缀组合（Snow 组合）；`[fast=false]` 括号形式本账号拒绝 | `--resume` 轮同样附加 | 组合 id 不在目录时启动前拒绝；配额不足是账号态错误（非参数错误） |

## Snow 侧规范化目录

`delegate models` 把六个目标的原生目录归一为 `{agent, source, source_command, provider_mode, fast_supported, providers:[{provider, models:[{model, reasoning, default_reasoning, fast, base?}]}], default, notes}`：

- `source` 取 `cli-catalog`（codex/opencode/antigravity/cursor，实时查询）、`static-help`（claude-code）或 `account-plan` / `builtin-catalog`（zcode，实时余额权益与内置套餐规则分组目录）。
- `provider_mode` 取 `none/optional/required`，与指定表的 provider 列一致。
- 查询失败以结构化 `agent_catalog_unavailable` / `agent_binary_missing` 报错；适配器在校验选模时读不到目录一律透传，由原生 CLI 报错。
- 思考强度统一记在 `reasoning`；Cursor/Antigravity 的扁平 id 同时保留 `base`/`fast`/逐条 id（任何一条都能原样传给目标 CLI）。

## 证据与复现

各目标分篇给出最短命令、脱敏输出与生效信号的对照：[codex](codex.md) · [opencode](opencode.md) · [claude-code](claude-code.md) · [antigravity](antigravity.md) · [zcode](zcode.md) · [cursor](cursor.md)。共同边界：

- 一次成功的文本生成不证明模型或强度生效；本报告逐目标指认原生会话元数据（rollout `turn_context`、server log、会话库 blob、stream-json init、回执 `modelUsage`）作为生效证据。
- 目录内容随账号、套餐与设备配置漂移，报告只记录查询时点的样例；`delegate models` 每次实时查询。
- 执行端版本差：低于本功能版本的 snow-agent daemon 会忽略任务级选模参数并照常建任务。客户端在提交回执缺少 `model_selection_request` 字段时报 `executor_model_selection_unsupported`（实测本机旧 daemon 复现：任务完成后 rollout 显示仍是 config 默认模型）；按报错指引取消任务、升级执行端并重启 daemon 后重提。运行中的 daemon 在重启前一直用旧代码调度，升级 CLI 不会自动生效。
- OpenCode 本机凭据过期、Cursor 部分模型配额受限，对应项标注了最小复测命令；Codex fast 层与 OpenCode/Claude 续接指定为待验证项，分篇写明补测办法。
