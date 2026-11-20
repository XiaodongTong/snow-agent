# Snow v1 内置 Agent 实施方案

## 现状与交付目标

- `src/snow_agent/entrypoints/cli.py` 已将无参数调用转给 `entrypoints/tui.py`，后者目前只调用 `run_cli([])` 显示帮助。`core/capabilities.py` 把 `agent` 列在 `PLANNED_COMMANDS`，CLI 解析与帮助都返回 `not_available`。
- `core/config.py` 的 `ConfigStore` 已定义用户配置目录，现有 `config.json` 只承载 host 和 command。`core/execution.py` 当前提供本地和 SSH 进程执行，`core/services.py` 提供现有 CLI 的业务入口，两者都没有模型调用或受限的工作区文件工具。现有 `delegate` 依赖目标端原生 Agent，内置 Agent 需要自己的模型适配与工具循环。
- 用户配置模型后，可以在终端提交自然语言任务。Snow 直接请求选中的模型，由模型选择工具，Snow 执行并回传结果，模型根据结果继续调用工具或流式给出结论。首期交付本地资料检索、归纳和创建交付文件的闭环，并支持在同一 TUI 进程切换供应商。

| 首期工具 | 行为 |
| --- | --- |
| `Glob(pattern)` | 按工作区相对 glob 列出匹配的普通文件路径，支持递归匹配。 |
| `Grep(query, pattern)` | 在指定 glob 匹配的 UTF-8 文本中搜索字面文本，返回相对路径、行号和匹配行。 |
| `Read(path, start_line?, line_count?)` | 读取指定 UTF-8 文本文件，以从 1 开始的行号和可选行数支持分段读取。 |
| `Write(path, content)` | 在已有目录中创建新 UTF-8 文件并返回相对路径和字节数。目标已存在时返回失败，保留原文件。 |

后续扩展包括 Bash、Edit、WebFetch、WebSearch、TodoWrite，以及会话持久化、后台运行和远程工作区。

## 1. 模型配置与入口

在 Core 新增独立的模型配置加载器。读取用户显式传入的 `--config PATH`，缺省使用 `SNOW_AGENT_CONFIG_DIR` 所指目录下的 `models.yaml`，目录变量未设时使用 `~/.snow-agent/models.yaml`。复用 `ConfigStore` 的目录解析规则，避免改动 `config.json` 和委派任务数据库。从仓库运行时传 `--config ./llm/models.yaml`，模型路由由该文件的数据驱动。

- 沿用配置顶层的 `models` 列表。条目包含配置 ID `id`、供应商 `provider`、协议 `protocol`、接口基址 `base_url`、上游模型 ID `model` 和密钥引用 `api_key_file`。区分用于选择的 `id` 与请求中的 `model`，精确保留大小写。校验字段类型、唯一 ID、支持的协议和有效的 HTTPS 基址，重复或无效条目给出定位和修复提示。
- 选择优先级为显式 `--model ID`、可选顶层 `default_model`、列表第一项。未知 ID 返回可选 ID 和修复方式。切换模型同时更新整组供应商、协议、基址、模型 ID 和密钥引用。
- `api_key_file` 的相对路径以 YAML 所在目录为基准。当前两个 `*.env` 文件各存一个纯 Key 字符串。仅在请求时读取所选条目的密钥并去掉首尾空白，拒绝缺失、空白或仍含换行的内容。按调用传入密钥，不将文件当 Shell 脚本执行，也不改进程环境变量。
- 只在使用 Agent 功能时加载相应实现。正常安装即提供首期能力，`--help` 和结构化帮助无需配置、凭据、网络或 Daemon。

| 入口 | 行为 |
| --- | --- |
| `snow` / `snow-agent` | 交互终端启动 TUI，使用用户级模型配置，工作区默认为启动目录。非交互终端显示顶层帮助。缺少配置时给出配置路径和下一步。 |
| `snow agent models [--config PATH] [--json]` | 离线列出模型配置 ID、供应商、协议、上游模型 ID 和默认项。只读取配置元数据。 |
| `snow agent chat [--config PATH] [--model ID] [--cwd PATH]` | 以指定配置、模型和工作区启动同一个 TUI。需要交互终端，收到非交互调用时提示使用 `agent run`。 |
| `snow agent run --task TEXT [--config PATH] [--model ID] [--cwd PATH] [--json]` | 运行一个前台任务并返回最终答复。JSON 成功结果包含模型配置 ID、供应商、上游模型 ID、答复和本轮实际创建的相对文件路径。沿用现有成功与错误信封，stdout 只写一个 JSON 对象。 |

在 `core/capabilities.py` 声明子命令、示例、结果、副作用和恢复提示并接入 `cli/app.py`。`snow agent --help`、各子命令帮助和 JSON 能力描述同源。`--cwd` 未传时用当前目录，先确认工作区目录有效，再发模型请求。`agent chat --no-input` 和 `agent chat --json` 在进入 TUI 前返回结构化错误并提示使用 `agent run`。

## 2. 依赖和模型适配

- TUI 使用 `textual`，用异步 Worker 运行 Core，通过 Markdown 流展示模型文本。模型 SDK 使用 `litellm-core`，导入名为 `litellm`。YAML 使用 PyYAML 安全加载。工具只用少量固定字段，以 JSON Schema 声明并在执行前检查参数，首期无需直接依赖 Pydantic。包依赖放进 `pyproject.toml`，在任一使用真实凭据的环境安装前核对 SDK 版本与发布产物来源。可先验证有 PyPI 来源证明且提供 CPython 3.10 macOS/Linux wheel 的 `litellm-core==1.110.0`，以两套模型的实际结果确定交付版本。 [Textual Markdown](https://textual.textualize.io/widgets/markdown/) · [litellm-core 发布产物](https://pypi.org/project/litellm-core/1.110.0/) · [LiteLLM 受影响产物公告](https://docs.litellm.ai/blog/security-incident-oct-21-2026)
- `protocol: openai` 通过 `litellm.acompletion(stream=True)` 调用 Chat Completions，OpenAI 路由使用 `openai/<model>`，请求使用条目的 `base_url` 和 API Key。对本期 `gpt-6-luna` 带工具的请求明确设置 `reasoning_effort="none"`，该模型的 Chat Completions 在此设置下才支持函数调用。聚合流式 `tool_calls`，保留 assistant 消息，用相应 `tool_call_id` 附加工具结果。 [GPT-6 Luna 模型契约](https://developers.openai.com/api/docs/models/gpt-6-luna)
- `protocol: anthropic` 对接配置的 MiniMax Anthropic Messages 端点。验证 `acompletion()` 能否完整回送 MiniMax 的内容块；若其流式转换丢失必要字段，适配器改用同一 SDK 的 `litellm.anthropic.messages.acreate()`，保留原生块。请求命中配置基址加 `/v1/messages`。完整组装 assistant 的 `thinking`（含签名等字段）、`text`、`tool_use` 等块，原样纳入当前模型的会话历史。工具返回通过 `tool_result.tool_use_id` 关联，保持对应次序。MiniMax M3.1 Flash 使用默认或 adaptive thinking，思考块只在该适配器的请求上下文中回传。 [MiniMax Anthropic Messages 契约](https://platform.minimax.cn/docs/api-reference/text-anthropic-api) · [LiteLLM SDK 端点](https://docs.litellm.ai/docs/supported_endpoints)

给 Core 循环提供统一的文本增量、完整工具调用、完成和失败事件。供应商路由、协议消息编码和流解码集中在模型适配器；TUI、CLI 与文件工具共用一份运行逻辑。协议差异用固定样例验证请求路径、模型 ID、认证和回传格式，尤其检查相同进程按配置切换后各供应商收到各自的认证。

## 3. Agent 循环和工作区工具

1. 接收用户任务并固定本轮模型及工作区，把当前对话和已注册工具的 Schema 发给模型。逐段输出面向用户的正文，按调用索引组装工具名称、调用 ID 和完整参数；只有收到完整有效的工具调用后才执行，禁止把正文中的代码块当调用。
2. 从同一注册表查找 Schema 和 Python handler。参数校验、路径校验和执行都在 Core，文件操作以直接的 Python 服务实现。逐个执行同批工具并回传各自结果，格式固定为 `{ok, data}` 或 `{ok, error: {code, message}}`。未知工具、参数错误、越界或文件已存在等工具失败作为结果回传，让模型可在同轮修正。
3. 带上 assistant 消息和全部配对的工具结果继续请求原模型，直到模型正常结束并给出最终答复。为单轮设有限的模型请求次数、工具输出大小和请求超时。达到上限、流意外结束或模型认证失败时返回明确失败及修复提示。取消时关闭模型流、停止发起工具调用，展示本轮已完成的文件变更。失败或取消后下一轮可正常运行，禁止重放已经执行的写入，也禁止把缺少配对结果的半截协议历史带入下一轮。

文件入口统一限定在本轮工作区：拒绝绝对路径、父级逃逸、链接逃逸及特殊文件；递归搜索和列举不跟随目录链接。所有工具跳过 `.git/`、`.env`、`*.env` 和当前配置引用的密钥文件，直接访问时返回清晰错误，包括通过链接访问同一密钥文件。搜索和读取限制扫描量、条目数与返回字节数，并标明截断；写入必须在允许的目标位置完整创建，发生失败时不得留下被当成成功产物的半文件。

日志仅记录模型配置 ID、协议、工具名、状态和错误类别等运行元数据。API Key、请求头、完整供应商错误、用户消息、工具输入输出和协议思考块不进入日志或验收证据。凭据只由配置加载和模型适配代码使用，模型可调用的文件工具也无法访问配置引用的密钥。

## 4. 终端交互

- 显示当前模型配置 ID、供应商和工作区，提供多行输入、可滚动对话、流式 Markdown，以及工具开始、成功或失败状态。运行中可滚动和取消，完成后输入框立即可用。每次只执行一个用户回合。
- 同一模型下保留进程内对话以支持追问。空闲时通过模型选单切换，更新当前模型并打开新对话，避免将旧供应商的请求历史转送给新供应商。切换失败时保留原选择；运行中须完成或取消本轮后再切换。切换对当前进程即时生效，启动默认值由 YAML 或显式参数决定。
- `agent run` 复用相同工具及事件消费逻辑，只渲染最终结果。CLI 错误进入 `SnowError` 的统一输出，已生成的文件路径放入错误的 `details`。TUI 在对话中显示错误和下一步。文件路径摘要来自成功的 `Write` 结果。

## 5. 验收

### 真实模型端到端验收

实施阶段直接调用用户提供的两套真实 API。按完整任务和修复所需次数发起请求，验收不设费用预算、成本确认或按费用跳过的条件。两家供应商均须通过真实调用，离线替身用于回归测试。

仓库根目录 `./llm/models.yaml` 当前包含以下配置，密钥文件已被 `.gitignore` 中的 `llm/*.env` 忽略。

| 配置 ID | 供应商 / 协议 | 已配置的基址 | 已配置的模型 ID | 密钥文件 |
| --- | --- | --- | --- | --- |
| `gpt-6-luna` | `openai` / `openai` | `https://api.openai.com/v1` | `gpt-6-luna` | `llm/gpt.env` |
| `MiniMax-M3.1-flash` | `minimax` / `anthropic` | `https://api.minimaxi.com/anthropic` | `MiniMax-M3.1-flash` | `llm/minimax.env` |

MiniMax 中国站文档使用 `MiniMax-M3.1-Flash` 和 `https://api.minimax.cn/anthropic`。优先以现有用户配置验收。若服务返回模型不存在，按供应商文档修正 YAML 的 `model` 字段，保留选择用的 `id`；若旧基址不可达，核对同一区域官方基址和凭据适用范围后修正 `base_url`。把实际使用值记录在脱敏结果中，保留按配置发起请求的行为。 [MiniMax 中国站模型与端点](https://platform.minimax.cn/docs/api-reference/text-anthropic-api)

1. 准备独立临时工作区。在 `notes/` 下放置两份带 `延期` 标记的 Markdown，例如 API 网关延至周五、文档审阅延至下周一，再放一份无关说明。正文日期和事项只存在于文件里。运行 `snow agent models --config ./llm/models.yaml --json`，确认列出两套配置及默认选项。
2. 从仓库根目录运行 `snow agent chat --config ./llm/models.yaml --model gpt-6-luna --cwd <临时工作区>`。输入「列出 notes 下的 Markdown，搜索延期记录，阅读匹配文件，把延期事项、日期和来源写进 release-openai.md，最后告诉我写入的位置」。观察真实流式答复和四种工具调用，检查文件内容与源文档一致，再追问一条源文档里的信息确认同模型记住上下文。
3. 保持同一 TUI 进程，用模型选单切到 `MiniMax-M3.1-flash`，将任务输出改为 `release-minimax.md` 后重做。检查供应商、协议、实际模型 ID 和工具执行均来自新配置，至少观察到一次工具结果回传后模型继续调用或生成最终文本。确认两份文件真实存在、事实一致，既有文件均保留。
4. 使用 `agent run --json` 从同一份配置显式选择模型，提交任务并验证单个 JSON 结果和实际文件。用脱敏证据记录两套模型各自的配置 ID、实际端点与模型 ID、调用结果、工具顺序和产物断言。缺少真实凭据、供应商拒绝或真实闭环失败时记录具体原因，验收保持未通过。

### 回归与交付

- 离线测试覆盖模型配置选择顺序、相对 Key 文件解析、不同协议和凭据隔离、文本及工具参数分片、多个调用 ID 的回传、MiniMax 思考块保留、无工具任务、工具失败后修正、模型错误和取消后再次提交。用假密钥检查 Help、JSON、错误和日志均无泄漏。
- 回归验证测试工作区越界与链接、跳过敏感文件、输出截断、新文件创建和拒绝覆盖。TUI 测试覆盖输入、流更新、取消、切换后新对话以及非交互回退。
- 更新 `tests/test_cli.py` 中无参数总返回帮助的旧断言，保留非交互场景的覆盖，新增有 TTY 时进入 TUI 的断言。`job` 的 `not_available` 断言继续验证规划命令行为。核查 `tests/test_help_driven.py` 的命令发现链与 `tests/test_packaging.py` 的入口契约，运行全量离线测试。在干净环境构建 wheel 和 sdist、验证 Python 3.10 安装与启动，检查发行包和提交内容均不含实测密钥文件。
- 实现完成后同步 `README.md`、`AGENTS.md`、CLI 使用指南、命令架构与 AI Native 说明中涉及 `agent` 的现行描述，覆盖默认启动方式、模型配置、工具读写行为与实际命令，清除已被替代的规划占位。

**同步审视测试与文档 harness**：调研当前测试 harness 和文档 harness 是否包含会维持、校验或重新生成与本次需求相违背内容的规则、断言或基线；如有冲突，方案必须把相应调整纳入需求和验收范围，不能只要求修改业务实现。未发现冲突时不虚构额外工作，且仍遵守本方案不预设具体文件和改法的边界。
