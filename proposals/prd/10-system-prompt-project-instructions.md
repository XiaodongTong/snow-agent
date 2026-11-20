# 需求 10：system prompt 与项目指令注入

来源：PRD 04（内置 Agent 体验缺口清单）G06，2026-11-20 多轮实测与代码走查。

## 现状与问题

- Anthropic 请求无 `system` 字段（`core/model_adapter.py:493,530-535`）；OpenAI 协议历史只有 user/assistant/tool 消息；两协议均不读 AGENTS.md/CLAUDE.md。
- 模型对工具使用约定（Write 拒绝已存在路径、结果截断语义、路径限制在工作区内）没有任何预先告知，只能靠失败报错试错。
- 对照：Claude Code 注入 CLAUDE.md、工具使用规范与输出风格约束，是模型行为质量的最大杠杆之一。

## 需求

1. 内置精简 system prompt：说明 Agent 角色、工作区语义与工具使用约定（含 Write 的 `already_exists` 行为、工具结果截断、每轮请求预算）。
2. 会话启动时读取工作区根目录 AGENTS.md（存在时）并入 system prompt；文件为空或不可读时降级为仅内置 prompt，不阻塞会话。
3. 两协议统一实现：Anthropic 填 `system` 字段；OpenAI 以 system 角色消息置于历史头部。
4. 注入内容可核查：提供日志或调试途径查看实际发送的 system prompt，便于排查"模型为何未遵守指令"。
5. 关联：需求 05（system prompt 元信息随会话持久化，resume 后保持一致）。

## 验收

- adapter 单测断言：Anthropic 请求含 `system` 字段；OpenAI 请求历史首条为 system 角色消息。
- 工作区放置含独特标记句的 AGENTS.md，询问模型项目指令内容，回复包含该标记；无 AGENTS.md 时仅注入内置 prompt 且会话正常。
- 无法读取的 AGENTS.md（如权限不足）不导致轮次失败。

## 非目标

- 不做 AGENTS.md 以外的指令文件（CLAUDE.md 等另行迭代）。
- 不做多级目录指令聚合，只读工作区根目录。
- 不做会话中途热加载指令文件变更，以会话启动快照为准。
