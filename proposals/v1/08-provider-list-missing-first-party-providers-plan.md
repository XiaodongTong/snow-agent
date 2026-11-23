# 修复模型配置供应商列表缺失 OpenAI 等第一方供应商

## 背景

**现象**（当前代码，2026-11-23 实测）：`agent chat` 首跑向导与会话内 `/connect` 向导的供应商列表里没有 OpenAI；`snow agent providers --filter openai --json` 返回 `count: 0`；`snow agent setup --provider openai --api-key-stdin` 报 `provider_not_found`——"Provider 'openai' is not in the provider catalog and no --base-url was given"，而它提示的下一步「运行 `agent providers` 查看供应商」得到的列表里同样没有 OpenAI。Anthropic、Google、xAI、Groq、Mistral 等 25 家第一方供应商情况相同。

**根因**：三个入口共用 `src/snow_agent/core/provider_catalog.py` 的目录解析。`_parse_catalog_provider()`（191–261 行）在 207–209 行取 `info.get("api")`，结果为 `None`（键缺失或值为 null）时直接 `return None`——把记录当作「非 API 供应商」丢弃，不留任何日志。调用点：

- 向导：`src/snow_agent/entrypoints/agent_tui/provider_setup.py:294` 的 `catalog.providers()`，首跑与 `/connect` 是同一个组件；
- `agent providers`：`src/snow_agent/core/services.py:449` 的 `agent_list_providers`；
- `agent setup`：`services.py:482` 的 `agent_setup_provider`，615 行 `catalog.provider(provider_id)` 为 `None`，618 行抛 `provider_not_found`。

**models.dev 的契约与这条假设相反**。上游仓库 `anomalyco/models.dev`（默认分支 `dev`）的 README 把 `api` 定义为可选的 "OpenAI-compatible API endpoint"，仅当供应商走通用 `@ai-sdk/openai-compatible` 包时必填；其 schema（`packages/core/src/schema.ts`）的校验信息原文是：

> 'api' is required for openai-compatible, openrouter, and Merge Gateway; optional for anthropic, openai, and kiro; forbidden otherwise

即自带专属 SDK 包的第一方供应商按规则不带 `api`，base URL 固化在各自的 SDK 包里。线上 `api.json`（2026-11-23）共 326 家：301 家带 `api`（其中 285 家是 openai-compatible），25 家不带，且这 25 家全部是第一方供应商：

`aihubmix` `amazon-bedrock` `anthropic` `azure` `azure-cognitive-services` `cerebras` `cloudflare-ai-gateway` `cohere` `deepinfra` `gitlab` `google` `google-vertex` `google-vertex-anthropic` `groq` `mistral` `openai` `perplexity` `qvac` `salad-cloud` `sap-ai-core` `togetherai` `venice` `vercel` `watsonx` `xai`

自目录接入的那次提交（`b53df44`，2026-11-21）起就是如此，不是近期回归。

**测试没拦住，是因为四层夹具里没有「第一方供应商」形状的样本**，全是手写的、带 `api` 的记录：

| 层 | 夹具 | 内容 |
| --- | --- | --- |
| 单元 | `tests/test_provider_catalog.py` 的 `FAKE_DOC` | `zhipu`、`minimax-anthropic` 带 `api`；唯一不带的是非 API 占位 `noapi` |
| TUI 组件 | `tests/test_agent_tui_provider_setup.py` 的 `_mini_catalog()` | `minimax-cn`、`zhipu`，均带 `api` |
| CLI | `tests/test_agent_cli.py` 的 `test_non_interactive_provider_setup_and_run_flow` 等 | 假目录只有 `zhipu` |
| 真实链路 | `tests/test_agent_first_run_e2e.py` 的 `LocalEndpoints.catalog_document()` | `minimax-cn`、`zhipu`，均带 `api` |

**连带缺陷，必须同批修**：向导的 `_add_provider_options()`（`provider_setup.py:345–359`）在 351 行 `shown >= 300` 即 `break`，截断时界面没有任何提示。线上目录解析后正好 300 家，已经顶到上限；只修解析后是 316 家，按显示名排序的第 301 家起被隐藏。实测被隐藏的 16 家：xAI、Xiaomi（4 条）、Xpersona、xxapi、Z.AI、Z.AI Coding Plan、Zeldoc、Zenifra、ZenMux、ZeroGPU、Zhipu AI、Zhipu AI Coding Plan、Zro——新恢复的 xAI 排在第 301 位，智谱排在其后。也就是修好 OpenAI 的同时，智谱会从列表里消失。

**端点只能由 snow 自己提供**：

- 等上游补 `api` 不可能：schema 对第一方供应商禁止该字段。
- 运行时改读 v2 接口不可取：`https://models.dev/experimental/v2.0/api.json` 确实发布了各家的 `base_url`，但标注 experimental、约 12.5 MB（v1 约 6.9 MB）、结构完全不同（挂在模型级的 `api.<protocol>` 下）。本方案只把它当作内置数据的取值来源，不改运行时目录源。
- 不内置、让用户手填 base URL 不可取：向导多一步，且附录 B 的 9 家会被列成可选项却无法靠「地址 + 密钥」使用。

## 目标

第一方供应商在首跑向导、`/connect`、`agent providers`、`agent setup` 四处可见、可配置，用户只需粘贴密钥；供应商列表不再静默丢项；目录记录被丢弃时能从日志直接定位。

## 需求

### 1. 第一方供应商的端点兜底

- 新增随包数据 `src/snow_agent/core/provider_endpoints.yaml`，按供应商 id 记录 `base_url` 与 `protocol`，内容为附录 A 的 16 条。加载方式仿照 `thinking_mappings.yaml`（`yaml.safe_load`、模块级缓存、可传入路径供测试注入损坏数据）。打包不用改：`pyproject.toml` 的 `core/*.yaml` 已覆盖，预算检查与分发检查会自动纳入。
- 目录解析按以下优先级确定端点，`CatalogProvider` 的字段形状不变：
  1. 记录带合法 `api`：沿用目录值，协议判定（路径含 `/anthropic` 即 anthropic）与现有行为完全一致；
  2. 记录不带 `api`（缺键或 null）且 id 在内置表：取内置的 `base_url` 与 `protocol`。协议必须显式给出，不能走路径判定——`https://api.anthropic.com/v1` 的路径里没有 `/anthropic`；
  3. 两者皆无：跳过，并记 `provider_catalog_provider_skipped`，`reason` 用一个区别于现有取值、含义为「无端点」的值。
- 内置表条目逐条校验：id 是合法 slug、`protocol` 属于 `{openai, anthropic}`、`base_url` 通过现有 `_base_url_problem()`。损坏的条目丢弃并记结构化日志，对应供应商落到第 3 种情况；不影响其余条目，不让进程崩溃。
- 用户覆盖的优先级不变：向导的 base URL 步骤仍可编辑，`agent setup --base-url` / `--protocol` 优先于目录值与内置值。
- 不需要让目录缓存失效：缓存保存的是原始目录文档，解析发生在读取时，修复对现有缓存立即生效。

### 2. 供应商列表不再静默截断

- 去掉向导供应商列表的 300 条上限，状态行的 `N options` 反映真实数量。

### 3. 文档表述原位更新

以下现行表述在新行为下不成立，按引号内文字检索后原位改写：

- 「供应商与模型元数据不在项目内写死」与「供应商与模型元数据（base URL、思考强度取值选项等）不内置在项目里」→ 供应商与模型元数据来自 models.dev；第一方供应商的 base URL 是唯一例外，由随包端点表兜底，目录带 `api` 时以目录为准。
- `provider_catalog.py` 模块文档串里的 "Nothing is bundled inside"（跨行字符串，后半行是 snow-agent）→ 同步修正，并在容错说明里补上「无端点跳过」与「内置条目损坏降级」。
- 首跑向导步骤说明里的「目录供应商预填其目录默认地址」→ 预填目录地址或内置端点。
- `AGENTS.md` 中描述内置 Agent 的那句（已有「思考强度参数按内置映射数据…翻译」）补上端点兜底这一事实。

`agent providers` 与 `agent setup` 的帮助文本（"lists every provider that exposes an API base URL"、"Looks up --provider ID in the models.dev catalog to prefill base_url, protocol and display name"；源码里是跨行拼接的字符串）修复后语义仍然成立——列出的每家都有 base URL，预填值经目录解析得到——不用改。

**同步审视测试与文档 harness**：调研当前测试 harness 和文档 harness 是否包含会维持、校验或重新生成与本次需求相违背内容的规则、断言或基线；如有冲突，方案必须把相应调整纳入需求和验收范围，不能只要求修改业务实现。未发现冲突时不虚构额外工作，且仍遵守本方案不预设具体文件和改法的边界。

## 验收标准

1. **目录解析**（`tests/test_provider_catalog.py`）
   - `FAKE_DOC` 加入线上真实形状的 `openai` 与 `anthropic` 记录（有 `npm`、`env`、`doc`、`models`，没有 `api` 键；另加一条 `api` 显式为 null 的记录）：`providers()` 含这两家，`api_base` 为附录 A 的值，协议分别为 `openai` 与 `anthropic`；`models_for()` 照常返回模型。
   - `test_providers_list_only_api_backed_and_sorted`、`test_load_catalog_fetches_once_then_serves_cache`、`test_fetch_failure_with_stale_cache_serves_stale` 钉死了精确的 id 列表，随夹具一起更新。
   - 目录 `api` 优先：给内置表里的 id 写上 `api`，解析结果取目录值。
   - 不带 `api` 且不在内置表（`noapi`、`azure`）仍不列出，日志含 `provider_catalog_provider_skipped` 与「无端点」原因。
   - 内置表损坏（非法 URL、未知协议、条目不是映射、整个文件不是合法 YAML）：对应供应商回到「跳过」，其余条目与进程不受影响，且有日志。
   - 数据完整性（用例自带文档，不动 `FAKE_DOC`）：内置表每条都通过校验；文档里为这 16 个 id 各放一条不带 `api` 的最小记录，断言内置表的 id 集合不超过它——上游契约变化时这条先失败。
2. **向导**（`tests/test_agent_tui_provider_setup.py`）
   - 夹具含不带 `api` 的 `openai`：供应商列表出现 `OpenAI (openai)`；回车后 base URL 输入框预填内置地址，协议提示为 `openai`；把地址改掉后，模型发现收到的是改后的值。
   - 目录有 320 家时 `#provider-list` 共 321 个选项（含 Custom endpoint），状态行显示 `321 options`；按名称排序最后一家可以过滤并选中。
3. **CLI**（`tests/test_agent_cli.py`）
   - 假目录含不带 `api` 的 `openai` 时，`agent providers --json` 列出它及内置 `api_base`。
   - `agent setup --provider openai` 不带 `--base-url` 能完成，模型发现收到内置的 `base_url` / `protocol`；带 `--base-url` 时以传入值为准。
4. **真实链路**（`tests/test_agent_first_run_e2e.py`）
   - 本地目录服务加入不带 `api` 的 `openai` 记录，真实进程的首跑向导列表出现 OpenAI，选中后 base URL 步骤预填 `https://api.openai.com/v1`。断言到这一步为止：内置地址是真实端点，本地服务拦不到，不要提交密钥。
5. **真实目录冒烟**（手动；一律用 `.venv/bin/python -m snow_agent`，PATH 上的系统 python 与 `pytest` 解析到 site-packages 里的旧副本）
   - `agent providers --filter openai --json` 返回 1 条且 `api_base` 为 `https://api.openai.com/v1`；`--filter zhipu` 仍返回 `zhipuai`。
   - 在隔离的 `SNOW_AGENT_CONFIG_DIR` 下启动 `agent chat`：供应商列表含 OpenAI 与 Anthropic，状态行数量等于 `agent providers` 的 `count` 加 1，过滤 `zhip` 能选中 Zhipu AI。
   - 持有密钥时，用真实密钥各走完一次 OpenAI（有列表路由）与 Google（404 → 目录兜底），确认模型清单出现并能保存。附录 A 的端点目前都只做过不带凭据的探测。
6. **回归与同步**
   - 默认 `pytest` 全绿（本机已知的环境性失败除外）；`python3 script/check_source_budget.py` 通过；新数据文件进入 wheel 与 sdist。
   - 仓库里不再有第 3 节列出的失真表述。

修复要随版本发布并 `upgrade` 后才到达 PATH 上的 `snow`（当前是 uv tool 安装的 0.2.14，配置目录 `~/.snow-agent`）；开发态验证走 `.venv`（配置目录 `~/.snow-agent-dev`）。

## 附录 A：内置端点表（16 条）

取值来自 `https://models.dev/experimental/v2.0/api.json` 中该供应商模型的 `api["chat-completions"].base_url`（Anthropic 取 `api["messages"]`），2026-11-23 核对。入选条件：地址不含 `${…}` 占位符、没有非标准请求路径（即标准的 `{base_url}/chat/completions` 布局）、是公网托管端点。「探测」一列是当日不带凭据请求 `GET {base_url}/models` 的结果。

| 供应商 id | base_url | protocol | 探测 |
| --- | --- | --- | --- |
| `openai` | `https://api.openai.com/v1` | openai | 401 |
| `anthropic` | `https://api.anthropic.com/v1` | anthropic | 401 |
| `google` | `https://generativelanguage.googleapis.com/v1beta/openai` | openai | 404，走目录兜底 |
| `xai` | `https://api.x.ai/v1` | openai | 401 |
| `groq` | `https://api.groq.com/openai/v1` | openai | 401 |
| `mistral` | `https://api.mistral.ai/v1` | openai | 401 |
| `cerebras` | `https://api.cerebras.ai/v1` | openai | 403 |
| `deepinfra` | `https://api.deepinfra.com/v1/openai` | openai | 200，公开列表 |
| `togetherai` | `https://api.together.xyz/v1` | openai | 401 |
| `perplexity` | `https://api.perplexity.ai` | openai | 404，走目录兜底 |
| `cohere` | `https://api.cohere.ai/compatibility/v1` | openai | 401 |
| `gitlab` | `https://gitlab.com/api/v4` | openai | 404，走目录兜底 |
| `venice` | `https://api.venice.ai/api/v1` | openai | 200，公开列表 |
| `vercel` | `https://ai-gateway.vercel.sh/v1` | openai | 200，公开列表 |
| `aihubmix` | `https://aihubmix.com/v1` | openai | 200，公开列表 |
| `salad-cloud` | `https://ai.salad.cloud/v1` | openai | 200，公开列表 |

三家的 404 与密钥无关，是兼容层没有列表路由：Google 带假密钥仍然 404；Perplexity 与 GitLab 在同样不带密钥的情况下，`chat/completions` 返回 401、`/models` 返回 404。`discover_models` 已把 404 映射为 `model_list_unavailable` 并回退目录清单，向导可以正常走完。副作用是这三家在配置阶段识别不出错误密钥，首次对话才会暴露。

Anthropic 取 `messages`（上游对全部 18 个模型推荐该协议），对应 snow 的 `anthropic` 协议与官方 SDK；`_anthropic_base_url()` 会去掉末尾的 `/v1`，由 SDK 自行拼 `/v1/models` 与 `/v1/messages`。

## 附录 B：仍被跳过的 9 家

| id | 不入选的原因 |
| --- | --- |
| `amazon-bedrock` | 地址含 `${AWS_REGION}` |
| `azure`、`azure-cognitive-services` | 地址含 `${AZURE_RESOURCE_NAME}`；后者在 v2 中已无记录 |
| `google-vertex`、`google-vertex-anthropic` | 地址含项目、位置等占位符，鉴权走 GCP 凭据；后者在 v2 中已无记录 |
| `cloudflare-ai-gateway` | 地址含 `${CLOUDFLARE_ACCOUNT_ID}`、`${CLOUDFLARE_GATEWAY_ID}` |
| `sap-ai-core` | 地址为 `${AICORE_DEPLOYMENT_URL}` |
| `watsonx` | 地址含 `${WATSONX_REGION}` |
| `qvac` | 地址是本机回环 `http://127.0.0.1:11434/v1`，属于自建端点 |

这 9 家修复后与现在的表现一致（不出现在列表里），区别是会留下「无端点」日志。日后要支持其中按账号拼地址的几家，需要的是「用供应商 `env` 列表展开 `${VAR}` 模板」这项独立能力——目录里现成的例子是 `neon` 的 `${NEON_AI_GATEWAY_BASE_URL}/v1`，目前被判为非法 URL 跳过——不在本方案范围。
