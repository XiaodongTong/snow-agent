# 需求 11：token 用量统计与展示

来源：PRD 04（内置 Agent 体验缺口清单）G07，2026-11-20 多轮实测与代码走查。

## 现状与问题

- OpenAI 流式循环丢弃 `chunk.usage`，且未设 `stream_options.include_usage`（`core/model_adapter.py:351-367`）；Anthropic 不处理 `message_delta` 中的 usage。
- 事件体系（`core/agent_loop.py:60-117`）与 `agent run --json`（`core/services.py:377-381`）均无 usage 字段，用户与脚本都无法得知消耗。
- 对照：Claude Code 状态栏显示 context 剩余与每轮 token。

## 需求

1. OpenAI 流式请求设置 `stream_options.include_usage` 并解析最终 usage；Anthropic 解析 `message_delta` 的输入/输出 token。
2. 事件体系增加轮次级 usage 载荷（input/output token，按协议字段如实映射），随 `TurnFinished` 透出。
3. `agent run --json` 结果增加 usage 字段，供脚本统计。
4. TUI 展示：轮次结束显示本轮消耗，状态区显示当前会话累计。
5. 关联：需求 12（窗口预算以 usage 作为体积依据）、需求 13（续写轮次的用量并入轮次统计）。

## 验收

- mock provider 返回固定 usage：单测断言 `TurnFinished` 与 `--json` 中的数值与 provider 返回一致。
- TUI 实测一轮后可见本轮 token 数与会话累计值。
- 端点不返回 usage 时字段缺省，会话其余行为不变、不报错。

## 非目标

- 不做费用/价格换算与成本报表。
- 不做跨会话的用量汇总。
