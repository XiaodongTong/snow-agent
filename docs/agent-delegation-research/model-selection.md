# ZCode 供应商、模型与任务选模

验证环境为 2026-11-19 的 macOS arm64，使用 ZCode Desktop 3.18.2 与内置 CLI 0.17.1。本次范围仅含 ZCode。

## 查询来源

| 内容 | 权威来源 | 可确认范围 |
| --- | --- | --- |
| 个人供应商 | `~/.zcode/v2/provider_config.json` 的 `config.providerConfigRules` | 用户配置声明，包含 OpenAI、MiniMax 等；存在配置不保证配额可用 |
| 原生账号供应商与模型规则 | 当前 Desktop 版本的生效目录，缺失时回退安装包 `zcode-builtin.json` | `account:bigmodel-*`、`account:zai-*`；规则是候选，逐模型可用性还要账号连接或实时权益 |
| 当前账号连接 | `setting.json` 的 `providerFamilyDomain`、`providerFamilyConnectionSelections` | 区分 Individual 与 Team Coding Plan；不能固定假设为个人套餐 |
| Start Plan 可用模型 | `/api/v1/zcode-plan/billing/balance` | 只认有效套餐上的 `model:` capabilities；`show_name` 不授权；`remaining_units` 区分是否仍可用 |
| 思考强度 | 内置模型规则和原生 `session/create` 回执的 `settings.model.available[].reasoning` | GLM-5.3-Flash 的 `high` 已由真实调用和原生会话元数据核实 |

余额接口必须携带原生来源请求头，包含已有的 `X-Device-Mid`。仅传 JWT 与版本时，本机返回 HTTP 400 / `3001 parameter error`；补齐原生请求头后返回 HTTP 200 / code 0。真实权益记录里的 `capabilities` 可以是小写 `model:glm-5.3-flash`，生效目录中的模型 ID 是大小写混排；解析时与目录 ID 做大小写无关对齐。目录没有的授予 ID 原样保留。`show_name` 只帮助呈现，不能据此增加模型。

## 单任务指定能力

| 入口 | 供应商与模型 | 思考强度 | 续接语义 |
| --- | --- | --- | --- |
| `--prompt` / `--resume` | 无 `--model` 参数；`ZCODE_PERSONAL_PROVIDER_CONFIG_FILE` 可提供独立配置 | `config.defaultModelSelection.options.reasoningLevel` | 原生会话持久化选模；Snow 各轮重建同一任务配置并刷新请求凭据 |
| `app-server` | `session/create.model`、`session/setModel` 支持结构化选择 | 模型选项与 `thoughtLevel` | 需处理服务端账号权益同步、鉴权请求和运行时偏好请求，不能直接视为独立无头账号入口 |

原生 CLI 的 `resolveStandaloneLoginProviders` 只包含 `access.mode === "individual-coding-plan"`，Start Plan 与 Team Coding Plan 不在其中。配置中的默认模型不可选时，`resolveInitialModelSelection` 会回退到目录首个可选模型。因此“桌面已登录”“套餐缓存有 available 条目”及“ping 成功”都不能证明使用了期望套餐。

Snow 的无头桥接复用 Desktop 导出的 `createCredentialService` 与 `ProjectAccessTokenClient`，由原生实现解密账号材料、解析并刷新项目令牌；不自行实现密钥解密，不修改共享默认模型。请求材料注入私有临时配置，用任务专属供应商名隔离原生账号目录的不完整覆盖。请求端点沿用所选原生账号供应商的 API 定义，避免落入普通 API 通道。个人供应商不进入任务目录，未选模型在配置中明确禁用，禁止原生目录顺序造成意外回退。

无头 CLI 对 z.ai 域名的 `api-key` 供应商强制客户端请求签名，签名凭据解析只接受两段式 `<id>.<secret>` 或 `token_use=project_access` 的 JWT；账号 JWT 直接作 `access.apiKey` 会在发起请求前被拒绝（`invalid-config`）。因此 Start Plan 的任务配置携带两个凭据材料：`access.apiKey` 存原生项目令牌（只满足签名握手），账号 JWT 放在 `api.headers.Authorization`（CLI 不覆盖已存在的 Authorization 头），网关按账号 JWT 计费鉴权。两类材料都只写入 0600 私有临时配置；无头轮次还须注入 Desktop 包版本号 `ZCODE_APP_VERSION`（取 Info.plist 的 `CFBundleShortVersionString`），否则 `User-Agent` 退化为 `ZCode/unknown` 且缺少 `X-ZCode-App-Version`，会被 Start Plan 网关以官方客户端校验拒绝。

`zcode-model.json` 只保存账号族、套餐、源供应商、执行供应商、模型、思考强度和 Start Plan 查询状态，不保存令牌。省略 `--model` 时，首次选择使用 `delegation_model_policy.json`：Start Plan 只在实时余额的合规授予里按 GLM-5.4、GLM-5.3-Flash 取值，目录候选本身不能成为选择。没有合规免费授予时，已连接的个人 Coding Plan 在通道实际支持 GLM-5.4 时用它，否则用 GLM-5.3-Flash；团队 Coding Plan 去掉精确禁用的 GLM-5.3 后，仍用同一套餐的桌面模型，否则按目录顺序。指定 `--model` 时不走这套自动顺序：该型号必须出现在实时可用的 Start Plan 授予或已连接 Coding Plan 的目录中，并且通过同一策略；Start Plan 实际授予该型号时仍优先使用 Start Plan，否则使用能提供该型号的已连接 Coding Plan。未知型号、当前套餐或权益不可用、以及策略拒绝都在模型请求前失败，不改选其他型号。任一套餐只剩 GLM-5.3 或其他不合规型号时返回 `no_compliant_model`，不写任务选模、不启动该型号。后续轮次固定首次成功的套餐、模型和思考强度；固定项被策略拒绝或不再可用时失败，不换到其他型号。账号族变化或固定套餐不可用时报错；缺少选模记录的旧会话不能直接续接。任务准备与原生启动使用同一份目录：显式覆盖优先，否则生效目录高于安装包时用生效目录，相同 revision 内容冲突或生效目录无效时用安装包。`delegate models --agent zcode` 复用同一只读生效目录、账号连接与余额查询，按 Start Plan、Coding Plan 分组输出原生可见项、允许项和策略默认，不启动会话也不写入任务配置。探针接受 0.17.x 与 0.18.x。

## 实测与边界

- 真实 Start Plan 权益（活动套餐 `zcode-v3-start-plan-wk-1120`）下已验证完整链路：余额接口返回小写 capability 并归一到目录模型 `GLM-5.3-Flash`，任务配置经签名握手与官方版本头校验后向 `https://zcode.z.ai/api/v1/zcode-plan/anthropic` 发起真实请求，`delegate targets` 的 zcode ping 显示 `account:bigmodel-start-plan/GLM-5.3-Flash`、`Start Plan: available` 并返回会话。
- 真实 Coding Plan 请求的原生用户消息与 assistant 元数据均为任务专属供应商、`GLM-5.3-Flash`、`high`，信封响应为 `ping`。这与只检查退出码或回答内容不同。
- 安装后 CLI 的完整委派任务 `t-4288848f2493126a` 已完成实现、自测、同一会话提交轮和受控提交。原生会话 `sess_7bf9770b-06fb-4819-82db-4b82ffd4de89` 各轮保持 `snow-bigmodel-individual-coding-plan / GLM-5.3-Flash`，思考强度 `high`；独立复跑 3 项 unittest 通过，任务结束后私有请求配置已清理，Git 工作区干净。
- 离线边界测试覆盖小写 capability 归一到生效目录 ID、显示名不增加模型、活动/过期/空权益、额度耗尽、查询失败、签名令牌缺失（固定任务明确失败不切换）、任务固定选择以及未授权回退拦截。
- Team Coding Plan 请求材料走原生项目令牌客户端并保留组织/项目连接；当前设备连接为 Individual，Team 真实调用待具备对应连接时验证。
- 新代码依赖 macOS Desktop 包内账号服务；其他平台的账号桥接未验证。原生 bundle 内部导出随 Desktop 更新可能变化，能力探针失败时须报告具体账号准备问题，不能退回个人供应商。
- 运行中配额失败保留工作区和已上报证据，不自动跨供应商重做代码；没有原生会话句柄的失败轮次按现行恢复规则从不可变方案开新会话继续（同预算约束）。
