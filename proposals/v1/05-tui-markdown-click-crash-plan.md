# 修复 agent chat 点击流式 Markdown 段落导致 TUI 崩溃

## 背景

用户在 `agent chat` 中用鼠标点击对话区域时，整个 TUI 崩溃为 traceback 界面，错误为
`AttributeError: 'NoneType' object has no attribute 'region'`，崩溃点在 textual 8.2.8
`Screen._forward_event` 的文本选择起始路径（`MouseDown` → `SelectStart`）。

根因链路（已逐一验证）：

1. TUI 在流式回答期间对每条增量调用 Markdown 组件的 `update()`
   （`src/snow_agent/entrypoints/tui.py` 的流式回复处理；回答结束或转入工具调用时也会再整篇更新一次）。
2. textual 8.2.8 的 `Markdown.update()` 每次都先摘除全部旧段落块再挂载新块；在下一次
   compositor 刷新之前，compositor 的空间映射仍会返回这些已脱离 DOM 的 `MarkdownParagraph`
   （其 `parent` 已为 `None`）。
3. 该窗口内发生的 `MouseDown` 命中已脱离段落时，textual 的选择起始逻辑取
   `content_widget.parent` 作为 container，随后直接解引用 `container.region.offset`，
   抛出 `AttributeError`。

上游情况：该缺陷已在 Textualize/textual#6643 报告（2026-07 开至今仍 Open），关联修复 PR
#6645 未合入；PyPI 上 textual 最新发布版即 8.2.8（本仓库 uv tool 安装环境与 `.venv` 均为此版本），
不存在包含修复的发布版。因此规避必须在 snow-agent 本地完成，且不能依赖尚未发布的上游代码。

影响：只要流式回答尚未结束（或刚结束的一帧内）点击 Markdown 区域就可能触发；点击是聊天 TUI
的常规操作，一旦触发应用即崩溃，当前会话不可恢复。

## 目标

在当前使用的 textual 8.2.8 上，消除"流式更新 Markdown 期间鼠标点击对话内容导致 TUI 崩溃"的问题。

## 需求

- agent chat TUI 在流式回答期间及结束后，点击对话内容区域不再抛出上述 `AttributeError`，应用保持正常可用。
- "组件已脱离 DOM 但仍留在 compositor 映射中"窗口内的点击不得导致崩溃或错误界面；该次点击本身不产生任何效果是可接受的。
- 修复不得移除或降级现有的文本选择与复制能力。
- 修复不依赖尚未发布的 textual 版本。

## 验收标准

- 新增自动化回归测试：构造"组件已脱离 DOM、compositor 映射仍可命中"的场景并派发 `MouseDown`，修复前该测试复现崩溃，修复后通过。
- 现有文本选择相关测试全部通过，无回归。
- 既有快速测试无回归，不引入新的环境性失败。

同步审视测试与文档 harness：调研当前测试 harness 和文档 harness 是否包含会维持、校验或重新生成与本次需求相违背内容的规则、断言或基线；如有冲突，方案必须把相应调整纳入需求和验收范围，不能只要求修改业务实现。未发现冲突时不虚构额外工作，且仍遵守本方案不预设具体文件和改法的边界。
