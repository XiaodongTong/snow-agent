# ZCode：供应商、模型与思考强度

实测环境：macOS arm64，ZCode Desktop 3.18.2，内置 CLI 0.17.1。完整调研与选模契约在 [供应商与模型调研](../agent-delegation-research/model-selection.md)。

## 查询目录

`snow-agent delegate models --agent zcode`（含 `--json`）走只读查询路径，复用 Desktop 内置规则（`Resources/config/provider/zcode-builtin.json`）、当前账号族连接（`~/.zcode/v2/setting.json`）与 Start Plan 实时余额接口（`/api/v1/zcode-plan/billing/balance`），不启动 ZCode 会话、不发送模型请求、不扣模型配额、不写任务专属配置，凭据与请求头留在受保护的调用边界内不输出：

- **套餐分组**：按 **Start Plan** 与 **Coding Plan** 两组返回规范模型 ID、数据来源与可用状态。
  - **Start Plan**：从当前账号有效且未过期的活动套餐及对应余额权益解析模型，按内置目录对小写 `model:` capability 与 `show_name` 做大小写无关归一（活动只提供 Flash 时，该组仅列出 `GLM-5.3-Flash`；提供其他活动模型如 `GLM-5.2` / `GLM-5-Turbo` 时如实反映）。同时在 `known_models` 单独保留内置已知目录；查询失败（`query_failed`）、活动过期（`expired`）、无活动权益（`no_entitlement`）及账号或运行时不可用（`account_unavailable`）分别给出明确状态，不影响 Coding Plan 已知数据返回。
  - **Coding Plan**：按当前账号族（`bigmodel` / `zai`）的实际连接解析 Individual 或 Team Coding Plan，列出内置规则中的 `GLM-5.3` 与 `GLM-5.3-Flash`（来源 `builtin-catalog`，状态区分 `connected`、`account_unavailable`、`connection_missing`、`connection_incomplete`、`unsupported_connection`）。登录或连接缺失时仍展示已知内置目录，并与实时账号权益分别表达。
- **默认值对齐**：目录采用与任务启动一致的默认选模规则。Start Plan 可用时确认默认指向 Start Plan（优先 `GLM-5.3-Flash`，否则首个授予模型）；Start Plan 确认不可用且 Coding Plan 已连接时，默认回退到已连接的 Coding Plan；权益未知（查询失败或账号不可用）时以 `recommended` 标注推荐默认与实际可用状态，不把桌面端上次所选显示为 Snow 的确定默认。顶层 `source` 在实时余额可判定时为 `account-plan`，仅内置目录可读时为 `builtin-catalog`。
- **思考强度**：内置规则与原生 `session/create` 回执均支持 `high`（`GLM-5.3-Flash` 的 `high` 已由真实调用与会话元数据核实）。

## 单任务指定

不接受任务级 `--provider/--model/--reasoning/--fast` 指定（提交即结构化拒绝，`model_selection_unsupported`）。ZCode 的选模由 Snow 适配器按账号套餐逐任务自动固定：Start Plan 优先（优先 `GLM-5.3-Flash`，仅授予其他模型时沿用该套餐可用模型），不可用时回退已连接的 Individual 或 Team Coding Plan，无个人供应商回退；两种套餐均不可用时返回可恢复的 `agent_account_unavailable` 错误。选择记录在任务目录 `zcode-model.json`，各轮（含续接）保持一致，原固定选择失效时明确报错而不静默切换。

各轮实际生效值由原生会话元数据核实（任务专属供应商 + 模型 + 思考强度），证据链见选模调研的「实测与边界」。
