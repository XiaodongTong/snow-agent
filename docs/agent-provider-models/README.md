# 委派目标的供应商、模型与思考强度目录

实测环境为本机 macOS arm64，各 CLI 版本和验证日期见分篇。

Snow 已按本结论交付对应产品能力：`snow-agent delegate models --agent AGENT` 返回下表规范化目录；`delegate submit` 接受 `--provider/--model/--reasoning/--fast`。Codex、OpenCode、Claude Code 与 Antigravity 在未指定时保持目标自己的当前模型。Grok Build 与 ZCode 用版本化策略 `src/snow_agent/core/delegation_model_policy.json` 在执行端账号的可见型号里选择，不把原生当前值或新出现的目录项自动当成允许项。ZCode 接受任务级 `--model`，不接受 `--provider`、`--reasoning` 和 `--fast`。现行命令契约见 [CLI 使用指南](../cli-usage.md)。

## 查询表：能查到哪些可用组合

| 目标 | 供应商 | 模型 | 思考强度 | fast 层 | 账号可用性 | 默认值 |
| --- | --- | --- | --- | --- | --- | --- |
| Snow | 执行设备 `models.yaml` 中的 provider | `agent models --json` 的 `id` | `reasoning_levels` | 不支持 | 离线列出已配置模型 | 上次保存的 `default_model`、`default_thinking`，未设默认模型时选第一项 |
| Codex | config `[model_providers.*]`，账号目录无需指定（[codex](codex.md)） | `codex debug models` JSON，12 个 slug（2 个 hide） | 每个 slug 的 `supported_reasoning_levels[].effort` | 每个模型带 `additional_speed_tiers:["fast"]`（`service_tier="priority"`，实际生效待验证） | 目录即账号视角 | config `model` / `model_reasoning_effort`（TUI 上次选择） |
| OpenCode | `opencode models` 的 `provider/model`，按 `/` 前的 provider 分组（[opencode](opencode.md)） | 同命令，`provider/model` 复合 id | 每个模型的 variant 键：2.x 取自 `opencode api model.list`，2.x 之前取自 `models --verbose` | 不支持 | models.dev 目录 + 凭据/自定义 provider 混合，随设备配置变化 | 2.x 为 `opencode api model.default`（`run` 不带 `-m` 时的选择），2.x 之前为 config `model` |
| Claude Code | 无供应商维度，由设备登录/中转配置决定 | 无头无目录；`--model` 收别名（fable/opus/sonnet/haiku）或全名透传 | `--effort` 固定档位 low/medium/high/xhigh/max（help 静态面） | 不支持（usage 里有 `speed` 字段，无 CLI 入口） | 不可枚举，实际生效模型由回执 `modelUsage` 记录 | settings env `ANTHROPIC_MODEL`（若设）或 CLI 当前选择 |
| Antigravity | 无供应商维度（Google 登录） | `agy models` 全量 id 列表，思考强度内嵌在 id 后缀 | id 后缀（-low/-medium/-high/-xhigh/-max），或裸 `--effort` 与基础 id 原生组合 | 不支持 | `agy models` 即账号可用项 | 账号模型选择器，程序不可读 |
| ZCode | 按 Start Plan / Coding Plan（Individual 或 Team）分组；账号族由登录决定（[zcode](zcode.md)） | Start Plan 只取实时 `model:` 授予并按生效目录归一；Coding Plan 取已连接套餐在生效目录中的规则，缺少规则时不用 API 模板 | `high`（原生 `session/create` 回执实证；选中桌面模型时沿用其档位） | 不支持 | 实时权益、套餐连接和目录候选分开；`known_models` 不是当前权益。`native_models` 是账号可见项，`allowed_models` 是策略允许项 | 与任务启动一致：免费权益按策略顺序在当期授予中取 GLM-5.4、GLM-5.3-Flash；个人 Coding Plan 优先 GLM-5.4，否则 Flash；团队在去掉 GLM-5.3 后沿用桌面同套餐选择或目录顺序 |
| Grok Build | 无供应商维度 | `grok models` 项目符号 id，兼容旧版 `id - label`。每行标注政策与可用状态 | Grok Build 使用独立参数，日期版以 id 后缀表示 | 需目录存在 fast id，且策略允许 | 账号可见项经委派策略筛选 | `native_default` 保留原生默认，`default` 为实际启动的策略标准档 |

## 指定表：能按任务指定哪些值

| 目标 | provider | model | reasoning | fast | 续接语义 | 关键限制 |
| --- | --- | --- | --- | --- | --- | --- |
| Snow | 可选，须与模型一起指定 | 配置 ID，可含供应商前缀 | `--reasoning LEVEL` | 不支持 | `agent run --session ID` | 任务覆盖不改写默认值 |
| Codex | `-c model_provider='<id>'`（键已验证识别；未知 provider 原生报错） | `exec -m <slug>`，rollout `turn_context.model` 实证 | `-c model_reasoning_effort='<level>'`，`turn_context.effort` 实证 | `-c service_tier='priority'`（键已验证识别，实际提速待验证） | `exec resume` 接受同一组 `-m/-c` | 目录可读时提交值先经 Snow 校验；不可读时透传由原生报错 |
| OpenCode | `-m provider/model` 复合（必须成组），server log `llm.runtime selected` 实证 | 同左 | 2.x 为 `-m provider/model#variant`，会话导出的 `model.variant` 实证；CLI 的 `run --help` 仍列出 `--variant` 时（2.x 之前）改用 `--variant <key>`，仅 help 与目录佐证 | 不支持 | `run -s <id>` 接受同一组 `-m` | provider 不在目录时透传（可能是 config 自定义 provider）；2.x 对不存在的档位返回 `provider.no-route` 并以退出码 1 结束 |
| Claude Code | 不接受 | `--model <别名或全名>`，回执 `modelUsage` 实证（别名经中转映射为实际模型） | `--effort <level>`，接受已验证，实际档位效果无法与账号侧区分 | 不接受 | `--resume` 轮同样附加（help 层面；真实续接未复测） | 目录不可枚举，值透传；`modelUsage` 是唯一生效证据 |
| Antigravity | 不接受 | `--model <id>`，会话库 blob 记录所传 id 实证 | `--effort <level>`，原生组合成 `gemini-3.8-flash-low` 落库实证 | 不接受 | `--conversation` 轮同样附加 | 内嵌后缀 id 与 `--effort` 冲突时 Snow 拒绝（原生优先级未验证） |
| ZCode | 不接受 | `--model <id>`，执行端按当前套餐、实时权益和策略校验；`task show` 的 `model_selection_request` 与 `model_selection` 可核对 | 不接受；沿用桌面同模型档位，否则 `high` | 不接受 | 任务自身 `zcode-model.json` 固定首次成功的套餐、模型和思考强度 | 未知、权益不可用或策略拒绝在模型请求前失败，不改选。固定项失效同样失败。见 [model-selection](../agent-delegation-research/model-selection.md) |
| Grok Build | 不接受 | `--model <目录 id>` | `--reasoning-effort`，日期版使用目录后缀 | 目录含获准 fast id 时可显式请求，否则返回 `agent_model_invalid` | `--resume` 使用已固定且仍合规的 id | `cursor`、`grok`、`grok-build` 共用策略和实时目录 |

## Snow 侧规范化目录

`delegate models` 把各目标的原生目录归一为 `{agent, source, source_command, provider_mode, fast_supported, providers:[{provider, models:[{model, reasoning, default_reasoning, fast, base?}]}], default, notes}`：

- `source` 取 `models.yaml`（Snow）、`cli-catalog`（Codex、OpenCode、Antigravity、Grok Build 的实时查询）、`static-help`（claude-code）或 `account-plan` / `builtin-catalog`（zcode，实时余额权益与内置套餐规则分组目录）。
- `provider_mode` 取 `none/optional/required`，与指定表的 provider 列一致。
- 查询失败以结构化 `agent_catalog_unavailable` / `agent_binary_missing` 报错；适配器在校验选模时读不到目录一律透传，由原生 CLI 报错。
- 思考强度统一记在 `reasoning`；日期版 Cursor / Antigravity 的扁平 id 同时保留 `base`/`fast`/逐条 id（任何一条都能原样传给目标 CLI）。

## 证据与复现

各目标分篇给出最短命令、脱敏输出与生效信号的对照：[codex](codex.md) · [opencode](opencode.md) · [claude-code](claude-code.md) · [antigravity](antigravity.md) · [zcode](zcode.md) · [Grok Build](cursor.md)。共同边界：

- 一次成功的文本生成不证明模型或强度生效；本报告逐目标指认原生会话元数据（rollout `turn_context`、server log、会话库 blob、stream-json init、回执 `modelUsage`）作为生效证据。
- 目录内容随账号、套餐与设备配置漂移，报告只记录查询时点的样例；`delegate models` 每次实时查询。
- 执行端版本差：低于本功能版本的 snow-agent daemon 会忽略任务级选模参数并照常建任务。客户端在提交回执缺少 `model_selection_request` 字段时报 `executor_model_selection_unsupported`（实测本机旧 daemon 复现：任务完成后 rollout 显示仍是 config 默认模型）；按报错指引取消任务、升级执行端并重启 daemon 后重提。运行中的 daemon 在重启前一直用旧代码调度，升级 CLI 不会自动生效。
- Codex fast 层与 Codex / Claude Code 的续接指定为待验证项，分篇写明补测办法；OpenCode 的档位与续接已在 2.5.1 上复测。
