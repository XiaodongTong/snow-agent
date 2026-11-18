# Agent 产品委派能力调研

此目录收纳 Snow Agent 对外部 Agent 产品的**被委派执行端能力**调研。目标不是比较模型智力，而是确认 Snow 能否在指定主机与项目路径，使用用户已有订阅启动一个真实的原生 Agent、让它无人值守完成工作，并可靠取得结果、失败、会话与取消状态。

## 接入判定标准

每个产品单独研究其官方或稳定受支持的调用入口，区分 `已验证支持`、`需用户交互/受限`、`无法支持`、`尚未验证`。必须提供版本与系统环境、可复现命令或实际 UI 自动化步骤、脱敏输出、对 Snow Adapter 的接口建议以及能否接入项目串行工作流的最终结论。既要验证本机，也要验证通过 SSH 在项目所在主力机执行时的真实行为。

## 调研边界

- Codex、OpenCode、Antigravity、Claude Code：只研究 CLI 调用和 CLI 能力；如果没有符合要求的 CLI，记录明确结论，不以桌面 GUI 替代。

- Zcode：只研究桌面应用可控制与可观测的受支持入口，不假设存在 CLI，也不以未验证的 UI 操作声称可无人值守。

- 订阅复用必须符合官方产品约束。不得从应用私有数据中窃取登录态或绕过授权。

- 任务书作为给研究型 Agent 的可执行工作说明；实测数据与最终接入结论由研究者回填，不以猜测作为证据。

## 结果如何进入 Snow

调研完成后，将每个产品的 `启动任务 / 传递项目路径与指令 / 观察事件或完成状态 / 获取结果 / 取消 / 恢复 / 身份与订阅限制` 映射到能力矩阵。只有通过无人值守提交与可靠完成识别的执行端，才能启用 `snow-agent delegate submit --agent <name>`；不足能力须明确标注和降级，不能让 Project Queue 错把进程退出或连接断开当作任务完成。

## 产品调研任务书

- [Zcode 桌面应用被委派执行能力调研任务书](zcode.md)
- [Claude Code CLI 被委派执行能力调研任务书](claude-code.md)
- [Antigravity CLI 被委派执行能力调研任务书](antigravity.md)
- [OpenCode CLI 被委派执行能力调研任务书](opencode.md)
- [Codex CLI 被委派执行能力调研任务书](codex.md)

## 调研结果(实测回填)

Zcode 以外的四份任务书已完成实测回填,报告与横向汇总见 [docs/agent-delegation-research/](../../docs/agent-delegation-research/):四产品(Claude Code / Codex / OpenCode / Antigravity CLI)均为**条件支持**,主链路(无头启动、机器可读结果、取消、会话恢复、SSH 非交互)双机实测通过;共性硬规则是退出码/结果信封均不反映任务业务成败,completed 判定必须由 Snow Validate 产物给出。各产品硬条件与阻碍见汇总文档。
