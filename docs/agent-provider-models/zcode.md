# ZCode：供应商、模型与思考强度

CLI 委派验收基线仍是 macOS arm64 上的 ZCode Desktop 3.18.2 / 内置 CLI 0.17.1。Desktop 4.0.0 的生效模型目录已接入查询和任务准备；该版本捆绑 CLI 0.18.0，`delegate targets` 在完成 0.18.x 兼容验收前仍拒绝它。完整调研与选模契约在 [供应商与模型调研](../agent-delegation-research/model-selection.md)。

## 查询目录

`snow-agent delegate models --agent zcode`（含 `--json`）是只读路径。它读取当前数据根、平台、Desktop 版本和端点对应的生效目录 `~/.zcode/v2/runtime/provider/<platform>/<version>/endpoint-<hash>/zcode-builtin.json`（端点键是规范化 origin 的 SHA-256 前 32 位）。该文件缺失、损坏，或与安装包 revision 相同但内容不同、或 revision 更低时，回退安装包 `Resources/config/provider/zcode-builtin.json`。`ZCODE_BUILTIN_PROVIDER_CONFIG_FILE` 优先，且指向无效文件时失败而不是改读别的目录。来源记为 `effective`、`bundled` 或 `override`。查询同时读取账号族连接（`~/.zcode/v2/setting.json`）和 Start Plan 余额（`/api/v1/zcode-plan/billing/balance`）。不启动 ZCode 会话、不发送模型请求、不扣配额、不写任务配置，凭据不输出。

- **套餐分组**：按 **Start Plan** 与 **Coding Plan** 返回模型 ID、来源和可用状态。
  - **Start Plan**：授权模型只来自当前有效套餐关联的 `model:` capabilities。生效目录只做大小写无关的 ID 规范化；明确授予但目录尚未收录的 ID 保留。显示名不增加模型。`remaining_units` 为 0 时授予仍列出但标记不可用（`quota_exhausted`），`expires_at` 作为刷新时点。没有权益或已过期时模型列表为空。查询失败（`query_failed`）或账号不可读（`account_unavailable`）表示权益未知。`known_models` 是该版本目录里的候选，文本标为 candidates，不作为当前支持清单，也不参与确认默认。
  - **Coding Plan**：按当前账号族（`bigmodel` / `zai`）的 Individual 或 Team 连接读取对应规则。缺少该套餐规则时，不把普通 API 模板列成已授权模型。未连接时模型列表为空，候选留在 `known_models`。状态仍区分 `connected`、`account_unavailable`、`connection_missing`、`connection_incomplete`、`unsupported_connection`。
- **默认值对齐**：与任务启动使用同一份 `delegation_model_policy.json`。Start Plan 只有在实时授予里存在策略排名中的型号时才成为确认默认，按 GLM-5.4、GLM-5.3-Flash 的顺序，目录里多出来的型号不算授权。否则已登录且已连接的 Coding Plan 承接：个人套餐在通道实际有 GLM-5.4 时用它，否则用 GLM-5.3-Flash；团队套餐去掉精确匹配的 GLM-5.3 后，仍先用同一套餐的桌面模型，否则按目录顺序。只剩不合规型号时 `default.model` 为空，`availability` 为 `no_compliant_model`。账号不可读且任务无法启动时，默认状态为 `unknown`，不填候选模型。每条模型带 `policy` 与 `allowed`；`native_models` 是账号可见项，`allowed_models` 是 Snow 允许项。顶层 `source` 在实时余额可判定时为 `account-plan`，否则为 `builtin-catalog`。
- **思考强度**：选中桌面同一模型时沿用其档位，否则缺省 `high`。`high` 已由原生 `session/create` 回执核实。

## 单任务指定

不接受任务级 `--provider/--model/--reasoning/--fast` 指定（提交即结构化拒绝，`model_selection_unsupported`）。ZCode 的选模由 Snow 按上面的目录和权益规则逐任务固定，无个人供应商回退。两种套餐都不可用时返回可恢复的 `agent_account_unavailable`。选择记录在任务目录 `zcode-model.json`，各轮（含续接）保持一致，原固定选择失效时明确报错而不静默切换。

各轮实际生效值由原生会话元数据核实（任务专属供应商 + 模型 + 思考强度），证据链见选模调研的「实测与边界」。
