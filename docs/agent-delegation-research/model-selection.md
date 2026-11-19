# ZCode 供应商、模型与任务选模

验证环境：2026-11-19，macOS arm64，ZCode Desktop 3.18.2，内置 CLI 0.17.1。本次范围仅含 ZCode；对应研究要求见 `proposals/v1/09-agent-model-selection-research-plan.md`。

## 查询来源

| 内容 | 权威来源 | 可确认范围 |
| --- | --- | --- |
| 个人供应商 | `~/.zcode/v2/provider_config.json` 的 `config.providerConfigRules` | 用户配置声明，包含 OpenAI、MiniMax 等；存在配置不保证配额可用 |
| 原生账号供应商与模型规则 | Desktop `Resources/config/provider/zcode-builtin.json` 及活动目录缓存 | `account:bigmodel-*`、`account:zai-*`；模型需结合个人规则和账号实时权益 |
| 当前账号连接 | `setting.json` 的 `providerFamilyDomain`、`providerFamilyConnectionSelections` | 区分 Individual 与 Team Coding Plan；不能固定假设为个人套餐 |
| Start Plan 可用模型 | `/api/v1/zcode-plan/billing/balance` | 结合活动套餐、到期时间、余额中的 `model:` capabilities；不按日历推断，不用旧权益缓存替代 |
| 思考强度 | 内置模型规则和原生 `session/create` 回执的 `settings.model.available[].reasoning` | GLM-5.3-Flash 的 `high` 已由真实调用和原生会话元数据核实 |

余额接口必须携带原生来源请求头，包含已有的 `X-Device-Mid`。仅传 JWT 与版本时，本机返回 HTTP 400 / `3001 parameter error`；补齐原生请求头后返回 HTTP 200 / code 0，当前活动套餐与余额列表为空。该结果只表示查询时没有可用 Start Plan。

## 单任务指定能力

| 入口 | 供应商与模型 | 思考强度 | 续接语义 |
| --- | --- | --- | --- |
| `--prompt` / `--resume` | 无 `--model` 参数；`ZCODE_PERSONAL_PROVIDER_CONFIG_FILE` 可提供独立配置 | `config.defaultModelSelection.options.reasoningLevel` | 原生会话持久化选模；Snow 各轮重建同一任务配置并刷新请求凭据 |
| `app-server` | `session/create.model`、`session/setModel` 支持结构化选择 | 模型选项与 `thoughtLevel` | 需处理服务端账号权益同步、鉴权请求和运行时偏好请求，不能直接视为独立无头账号入口 |

原生 CLI 的 `resolveStandaloneLoginProviders` 只包含 `access.mode === "individual-coding-plan"`，Start Plan 与 Team Coding Plan 不在其中。配置中的默认模型不可选时，`resolveInitialModelSelection` 会回退到目录首个可选模型。因此“桌面已登录”“套餐缓存有 available 条目”及“ping 成功”都不能证明使用了期望套餐。

Snow 的无头桥接复用 Desktop 导出的 `createCredentialService` 与 `ProjectAccessTokenClient`，由原生实现解密账号材料、解析并刷新项目令牌；不自行实现密钥解密，不修改共享默认模型。请求材料注入私有临时配置，用任务专属供应商名隔离原生账号目录的不完整覆盖。请求端点沿用所选原生账号供应商的 API 定义，避免落入普通 API 通道。个人供应商不进入任务目录，未选模型在配置中明确禁用，禁止原生目录顺序造成意外回退。

`zcode-model.json` 只保存账号族、套餐、源供应商、执行供应商、模型、思考强度和 Start Plan 查询状态，不保存令牌。首次选择优先实时可用 Start Plan，否则使用当前连接的 Coding Plan；后续轮次固定选择。账号族变化或固定套餐不可用时报错；缺少选模记录的旧会话不能直接续接。

## 实测与边界

- 真实 Coding Plan 请求的原生用户消息与 assistant 元数据均为任务专属供应商、`GLM-5.3-Flash`、`high`，信封响应为 `ping`。这与只检查退出码或回答内容不同。
- 安装后 CLI 的完整委派任务 `t-4288848f2493126a` 已完成实现、自测、同一会话提交轮和受控提交。原生会话 `sess_7bf9770b-06fb-4819-82db-4b82ffd4de89` 各轮保持 `snow-bigmodel-individual-coding-plan / GLM-5.3-Flash`，思考强度 `high`；独立复跑 3 项 unittest 通过，任务结束后私有请求配置已清理，Git 工作区干净。
- 当前 Start Plan 权益为空，未声称完成真实免费模型请求。离线边界测试覆盖活动/过期/空权益、查询失败、任务固定选择以及未授权回退拦截。
- Team Coding Plan 请求材料走原生项目令牌客户端并保留组织/项目连接；当前设备连接为 Individual，Team 真实调用待具备对应连接时验证。
- 新代码依赖 macOS Desktop 包内账号服务；其他平台的账号桥接未验证。原生 bundle 内部导出随 Desktop 更新可能变化，能力探针失败时须报告具体账号准备问题，不能退回个人供应商。
- 运行中配额失败保留工作区和已上报证据，不自动跨供应商重做代码；没有原生会话句柄的失败轮次仍受现有 `no_session_to_resume` 约束。
