# 多供应商接入层技术债清偿方案

## 背景

多供应商接入已交付：openai SDK 承载 OpenAI 协议、models.dev 目录提供供应商与模型元数据、models.yaml 支持多供应商 `providers` 段、TUI 首跑向导与 `/model` 分组选模型与思考强度。该实现留下六处债，其中一处已构成现行缺陷：

1. **思考参数映射硬编码且已错发**。适配器把"toggle 型思考开关"硬编码为 zhipu/zai 发 `thinking.type`、其余供应商一律发 `enable_thinking`。按 2026-11 各家官方文档核对：
   - zhipu GLM：`thinking:{type}`，GLM-5.2+ 另支持 `reasoning_effort`；
   - alibaba Qwen：`enable_thinking` + `thinking_budget`；
   - deepseek：`thinking:{type}` + `reasoning_effort`；
   - minimax：`thinking:{type:adaptive|disabled}` + `reasoning_effort`；
   - moonshot kimi：推理常开，仅 `reasoning_effort`。

   即 deepseek/minimax/kimi 当前收到的是它们不认识的 `enable_thinking`，思考开关实际不生效。
2. **Anthropic 协议整体手写**（httpx 直连 + 自研 SSE 块装配），协议演进需自行跟踪；现行实现未回放 `redacted_thinking` 块，属协议正确性缺陷（官方要求该类块原样回传）。
3. **会话历史是协议原生格式**，切换模型即丢弃整个对话；`/model` 交互越顺手该限制越刺眼。
4. **双 HTTP 栈并存**：httpx（手写 Anthropic 传输）与 httpx2（openai SDK）同时是运行时依赖，两套超时/测试注入形态。
5. **models.dev 目录是无 schema 承诺的社区单点**：近三个月约 200 条 schema 相关提交、无字段级版本化承诺，字段变化会导致崩溃或静默错误数据。
6. **配置引导只在交互式 TUI 中**，外部 Agent 无非交互等价物，与 AI Native 原则有缺口。

调研结论（2026-11，支撑后续需求取舍）：

- **思考参数名没有权威机器可读数据源**。models.dev 的 `reasoning_options` 只描述取值（effort 档 / toggle / budget_tokens），参数名只存在于其仓库 TOML 注释中，api.json 不输出；litellm 的映射在 Python 代码里；OpenRouter 经服务端统一 `reasoning` 参数抹平差异，但仅对经 OpenRouter 发出的请求成立。
- **anthropic 官方 SDK（2.x）与 openai SDK 同为 httpx2 栈**，依赖闭包高度重叠，实测安装增量约 34.5 MB；官方 SDK 无端点白名单，MiniMax 官方文档明确支持改 base_url 使用官方 SDK；其 v2 将鉴权头改为 Bearer、协议版本头更新为 2026-10-21，对只认旧头形态的第三方端点需保留覆盖手段。
- **中立会话历史有成熟先例**（pydantic-ai 的部件化消息模型）；推理上下文（thinking signature、加密推理项）业界一致按"不透明载荷原样保留、由目标 API 丢弃或降级"处理，Anthropic 官方明确"切换模型时不要剥离 thinking 块"。
- **非交互配置的业界主流**是 secret 走 stdin（gh `--with-token`、codex `--with-api-key`），不作为命令行参数。

## 目标

供应商接入层的协议细节与各家参数差异不再以项目内手写分支的形式维护；已证实的参数错发被修正且同类错误不再可能发生；切换模型不再丢弃对话；配置引导对非交互调用方完整可用；运行时依赖收敛为单一 HTTP 栈，安装体积仍远低于被剔除的 litellm 基线。

## 需求

### 1. 思考参数映射数据化

- 思考强度的**取值目录**继续来自 models.dev，不写死；**参数名与取值形状的翻译以数据形式维护**，代码只按数据执行翻译，不再包含针对具体供应商的分支。
- 翻译数据分两层：随 snow-agent 发布的内置映射（按"翻译模式"粒度组织，覆盖背景所列各家的 2026-11 现状），以及 models.yaml 中按供应商/模型的用户覆盖（供私有端点、参数名变更、未收录供应商使用；内置映射保证开箱可用，用户覆盖不需要等发版）。经 OpenRouter 类统一入口的供应商在映射中表达为直通（零翻译）。
- 内置映射必须先修正现行错发：deepseek/minimax 的 toggle 走 `thinking:{type}`，kimi 无开关仅有 `reasoning_effort`，alibaba 保持 `enable_thinking` 与 `thinking_budget`。
- 调研确认无权威数据源，内置映射由本项目维护：映射变更须与各供应商官方文档核对同批进行，并固化进验收。

### 2. Anthropic 协议迁官方 SDK

- Anthropic Messages 协议的传输、SSE 解析与内容块装配由官方 anthropic SDK 承载，项目内手写编解码实现移除。
- 迁移后现有 models.yaml 的 anthropic 协议条目（含 MiniMax 端点）**不经修改继续可用**；对第三方端点在鉴权头/协议版本头上的差异，保留按端点覆盖请求头的手段。
- 修复协议正确性缺陷：`redacted_thinking` 块在多轮回放中原样保留。
- 运行时 HTTP 栈收敛为单一线：httpx 从运行时依赖中移除。
- 体积约束：引入 anthropic SDK 后，运行时依赖闭包的安装体积不超过 120 MB（对照 litellm 基线约 206 MB）。

### 3. 中立会话历史

- Agent 会话内部维护单一中立历史表示，各协议适配负责中立格式与协议原生格式的双向序列化；对上层轮次事件流的行为不变。
- 同协议内切换模型：对话上下文（用户消息、助手回答、工具往来）完整保留，可继续对话。
- 跨协议切换模型：文本与工具往来保留；推理上下文（thinking/signature、加密推理项）作为不透明载荷保留在中立历史中，允许目标协议忽略或丢弃，但不得因切换而报错或中断会话。
- TUI 行为随之变化：`/model` 与模型菜单切换后不再清空对话、不再提示开启新对话。

### 4. 供应商目录容错

- models.dev 数据的字段缺失、类型异常或结构变化不得导致崩溃，也不得静默产生错误数据：无法解析的模型条目按"缺元数据"降级（仍可选用、无思考强度选项），无法解析的供应商条目跳过；解析异常可观察（结构化日志或错误信息）。

### 5. 非交互配置引导

- 首跑引导的全部能力（列供应商、配 base_url 与协议、配 key、拉取模型清单、保存）提供非交互 CLI 等价物，外部 Agent 凭分层 `--help` 即可发现并完成全流程。
- secret 经 stdin 读取，不作为命令行参数、不出现在日志与帮助示例中。

**同步审视测试与文档 harness**：调研当前测试 harness 和文档 harness 是否包含会维持、校验或重新生成与本次需求相违背内容的规则、断言或基线；如有冲突，方案必须把相应调整纳入需求和验收范围，不能只要求修改业务实现。未发现冲突时不虚构额外工作，且仍遵守本方案不预设具体文件和改法的边界。

## 验收标准

1. **参数映射**：针对 zhipu/alibaba/deepseek/minimax/kimi 各配置一个带 reasoning_options 的模型并选择思考强度，拦截发出的请求体，参数名与取值形状与各家官方文档一致（以背景所列现状为准）；在测试中仅靠新增映射数据、不改代码即可接入一家虚构的 `enable_thinking` 型供应商并被正确翻译；models.yaml 的用户覆盖能改变实际发出的参数名。
2. **Anthropic 迁移**：现有 anthropic 协议配置（含 MiniMax 端点）迁移前后行为一致（多轮、工具调用、思考强度）；含 `redacted_thinking` 块的流式回放不报错；运行时依赖闭包中不再出现 httpx；实测安装闭包体积不超过 120 MB。
3. **会话保留**：同一会话内经 `/model` 切换同协议模型后追问，模型能引用切换前的对话内容；跨协议切换后文本上下文保留且不报错；带 thinking 的会话切换后继续对话不报错。
4. **目录容错**：对目录样本注入缺字段、坏类型、未知结构后，向导与 `/model` 正常工作（降级可见）或返回结构化错误，进程不崩溃。
5. **非交互配置**：在无 TTY 环境用非交互命令完成"选供应商 → 配置 → 拉模型 → 保存"，随后 `agent run` 单轮成功；全程 key 仅经 stdin 传递，命令行参数、日志、shell 历史中不出现 key。
6. **回归与同步**：现有测试全量通过（本机已知的系统代理相关失败与慢用例偶发除外）；本次行为变化（切换保留会话、映射数据化等）伴随帮助文本、docs 的同步更新。
