# 需求 38：agent run --json 元信息

来源：PRD 04（内置 Agent 体验缺口清单）G34，2026-11-20 多轮实测与代码走查。

## 现状与问题

- 实测：`agent run --json` 成功结果仅有 `{schema_version, ok, model, reply, files}`（`core/services.py:377-381`），无耗时、模型请求次数、工具调用次数、token 用量与会话标识。
- 调用方无法在不解析自然语言回复的情况下统计成本、判断轮次规模或做监控告警。
- 对照：Claude Code 的 stream-json 输出含 usage、cost、session id、num_turns 等元信息。

## 需求

1. 成功信封新增 `duration_ms`（本轮墙钟耗时）、`model_requests`（本轮模型请求次数）、`tool_calls`（本轮工具调用次数）三个字段。
2. 新增 `usage` 字段透出 token 用量（输入/输出），数据取自需求 11 的全链路 usage 统计；provider 未返回时该字段为 `null`，不缺键。
3. 失败信封同样携带 `duration_ms` 与 `model_requests`（值为已完成部分），脚本可对失败路径做统一统计。
4. 新增字段纳入现有 `schema_version` 管理并登记版本说明；既有字段名与语义不变，消费端向后兼容。
5. 关联：需求 11（token 用量统计是 `usage` 字段的数据来源）。

## 验收

- `snow-agent agent run --json --task "…"` 成功输出包含 `duration_ms`、`model_requests`、`tool_calls`、`usage` 四个键。
- 构造失败场景（错误 key）后 JSON 信封仍含上述元信息键，`ok` 为 `false`。
- provider 无 usage 返回时 `usage` 为 `null` 而非缺键；schema 校验测试覆盖新增字段与向后兼容。

## 非目标

- 不在 `--json` 中输出流式事件序列（保持单对象输出）。
- 不做 cost/费用换算，只透出 provider 原始 usage。
