# 需求 41：run 路径轮次日志与关联 ID

来源：PRD 04（内置 Agent 体验缺口清单）G37，2026-11-20 多轮实测与代码走查。

## 现状与问题

- TUI 路径记录 turn 开始/结束日志（`entrypoints/tui.py:346,380-403`），`agent run` 路径全程无任何 turn 日志（`core/services.py:304-381`），两种模式可观测性不一致。
- 模型请求与工具执行的日志没有轮次关联 id（`core/model_adapter.py:336-338`、`core/agent_tools.py:561-565`），多轮运行时无法把日志归属到具体轮次。
- 对照：成熟实现用 correlation id 把一轮内的请求与工具调用串成可过滤的事件链。

## 需求

1. turn 开始/结束日志下沉到 services/agent_loop 层统一记录，`agent run` 与 `agent chat` 口径一致；TUI 层原有记录移除或去重，不出现双份。
2. 每轮生成 `turn_id`（uuid），本轮内的模型请求与工具调用日志均携带该字段。
3. turn 结束日志带结果概要：ok/错误码、耗时、模型请求次数、工具调用次数；TUI 层已有的等价信息以 loop 层为准。
4. 日志字段结构化输出（`turn_id` 等独立键值），不拼进消息正文，便于 grep 与日志采集。
5. 关联：需求 40（`--verbose` 与 `--log-file` 是查看 turn 日志的入口）。

## 验收

- `snow-agent agent run --verbose --log-file /tmp/snow.log --task "…"` 的日志文件中，同一轮的请求与工具调用记录可按同一 `turn_id` 过滤到。
- 轮次开始与结束日志的 `turn_id` 一致，相邻两轮不同；结束日志含概要字段。
- `agent chat` 一轮的日志中不出现 TUI 层与 loop 层重复的开始/结束记录。

## 非目标

- 不接入外部追踪或日志采集系统，仅本地结构化日志。
- 不把 `turn_id` 加入 `--json` 信封输出。
