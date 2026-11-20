# 需求 14：模型参数可配置

来源：PRD 04（内置 Agent 体验缺口清单）G10，2026-11-20 多轮实测与代码走查。

## 现状与问题

- models.yaml 字段白名单仅 `id/provider/protocol/base_url/model/api_key_file`（`core/agent_models.py:30`），无 temperature/top_p/max_tokens/timeout 等请求参数。
- `gpt-6-luna` 追加 `reasoning_effort="none"` 是硬编码特例（`core/model_adapter.py:63-64,334-335`），新增同类模型须改代码。
- 对照：成熟 agent 均提供 per-model 参数配置。

## 需求

1. models.yaml entry 支持可选请求参数字段（至少 temperature、top_p、max_tokens、timeout），加载时校验类型与取值范围，非法值报明确错误并指出字段与合法范围。
2. 未配置的参数不随请求发送，保持 provider 默认，不注入隐藏默认值。
3. 用配置字段替换 `reasoning_effort` 硬编码特例；存量不迁移配置时行为保持不变（以内置默认或自动映射承接）。
4. `agent models` 列表/详情展示各 entry 当前生效参数，便于核对。
5. 关联：需求 12（窗口字段同属 entry 扩展）、需求 13（max_tokens 取值直接影响截断频率）。

## 验收

- 配置 temperature 后 adapter 单测断言请求体携带该值；删除该配置后请求体不含该字段。
- `gpt-6-luna` 在无硬编码分支的实现下 reasoning_effort 仍按原值发送（回归测试）。
- 配置非法值（如 `temperature: 7`）时加载即报错，错误信息包含字段名与合法范围。

## 非目标

- 不做会话内运行时动态调参（TUI 内即时修改）。
- 不做参数组合的自动寻优/试验。
