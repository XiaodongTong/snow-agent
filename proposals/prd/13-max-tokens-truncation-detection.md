# 需求 13：max_tokens 截断识别与续写

来源：PRD 04（内置 Agent 体验缺口清单）G09，2026-11-20 多轮实测与代码走查。

## 现状与问题

- OpenAI 不区分 `finish_reason=length`（`core/model_adapter.py:361-363`），Anthropic 忽略 `stop_reason`；`max_tokens` 固定 32768（`core/model_adapter.py:51`）。
- 截断回复以 `TurnFinished` 正常结束，用户把半截答案当完整结论，长代码生成被无声截断。
- 对照：Claude Code 识别截断并可自动续写。

## 需求

1. 解析 OpenAI `finish_reason` 与 Anthropic `stop_reason`，命中长度类取值（`length`/`max_tokens`）时产生截断标记，不以静默 `TurnFinished` 收尾。
2. 截断在用户侧可见：TUI 提示"回复因长度上限截断"；`agent run` 文本输出尾部提示行，`--json` 增加 truncated 标记。
3. 自动续写：检测到截断后携带已生成部分自动发起续写请求，直至完成或达到续写次数上限（如 3 次），续写计入轮次请求预算。
4. 达到续写上限仍截断时，按可见的告警/失败结束并保留已生成内容，不制造完整假象。
5. 关联：需求 14（max_tokens 可配置后可调大上限缓解截断频率）、需求 11（续写轮次并入 usage 统计）。

## 验收

- mock provider 返回 `finish_reason=length`：TUI 出现截断提示，自动续写后最终回复拼接完整，`--json` 中 truncated 标记与续写次数如实反映。
- 续写次数用尽仍截断时，输出保留已生成内容并带明确告警，不以 `TurnFinished` 静默结束。
- 正常结束（`stop`/`end_turn`）的轮次无截断提示，行为与现状一致。

## 非目标

- 不处理 content filter 等其他 stop_reason，本期只认长度类。
- 不做截断内容的摘要替代续写。
