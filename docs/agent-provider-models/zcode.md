# ZCode：供应商、模型与思考强度

实测环境 2026-11-19：macOS arm64，ZCode Desktop 3.18.2，内置 CLI 0.17.1。完整调研与选模契约在 [供应商与模型调研](../agent-delegation-research/model-selection.md)（同日交付，本文只做六目标对照的摘要）。

## 查询目录

无稳定的无头目录入口：

- CLI 无 `--model` 参数；`/model` 是交互式会话命令（`zcode.cjs --help` 实查）。
- 供应商/模型规则的权威来源在 Desktop 侧：`~/.zcode/v2/provider_config.json`（个人供应商声明）、bundle 内 `Resources/config/provider/zcode-builtin.json`（账号目录规则）、`~/.zcode/v2/setting.json`（当前账号族连接）。三者是配置声明与规则，不是账号可用目录。
- 思考强度的权威来源：原生 `session/create` 回执 `settings.model.available[].reasoning`（GLM-5.3-Flash 的 `high` 已由真实调用与会话元数据核实）。
- Start Plan 可用模型来自 `/api/v1/zcode-plan/billing/balance`，需原生请求头；余额 `capabilities` 为小写（如 `model:glm-5.3-flash`），Snow 按内置目录模型 ID 做大小写无关归一并兼容 `show_name`（如 `GLM-5.3-Flash`）。

Snow 的 `delegate models --agent zcode` 如实返回 `source: unavailable` 与上述说明，不合成目录。

## 单任务指定

不接受任务级 provider/model/reasoning/fast 指定（提交即结构化拒绝，`model_selection_unsupported`）。ZCode 的选模由 Snow 适配器按账号套餐逐任务固定：Start Plan 优先，其次当前连接的 Coding Plan，无个人供应商回退；选择记录在任务目录 `zcode-model.json`，各轮（含续接）一致。这是已交付的默认逻辑，本次调研不改变它。

各轮实际生效值由原生会话元数据核实（任务专属供应商 + 模型 + 思考强度），证据链见选模调研的「实测与边界」。
