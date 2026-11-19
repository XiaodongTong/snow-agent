# 修复 snow skill 的 Cursor 安装结果与共享路径展示

## 背景

- `src/snow_agent/core/skills.py` 的 `_AGENT_SKILL_RELATIVE` 仅包含五个 Agent；`skill_install_agents()` 按该表过滤注册目标，默认安装遗漏 `cursor`。显式执行 `snow skill cursor` 时，`skill_dir_for()` 返回 `skill_target_unsupported`。当前问题是 Cursor 未纳入安装目标，并非路径去重导致漏报。
- Codex 当前安装路径为 `~/.agents/skills/snow/SKILL.md`。[Cursor 官方 Skill 文档](https://cursor.com/docs/skills)已确认 Cursor 支持用户级 `~/.agents/skills/`，因此可以与 Codex 共用该文件。这里的安装范围是执行安装命令设备上的用户级 Skill。
- `install_snow_skill()` 当前逐 Agent 写文件，并立即根据文件是否存在计算 `created` / `updated`；若只增加 Cursor 的相同路径映射，会重复写同一个文件，并将同次安装中后处理的 Agent 误报为 `updated`。
- `src/snow_agent/cli/app.py` 的 `_cmd_skill()` 直接按 `installations` 数量显示已安装 Agent 数，再逐条输出 `agent`、`path`、`status`；当前结果没有共享关系字段。
- `tests/test_skill.py` 明确要求 Cursor 安装失败，且用 `claude-code` 与 `cursor` 的混合列表验证写入前校验；默认安装测试又从生产路径表推导预期，无法独立发现 Cursor 漏项。帮助能力定义和使用文档也保留了 Cursor 不支持安装的规则。

## 目标

1. `snow skill` 默认覆盖六个已交付 Agent，输出明确列出 Cursor 已安装，并说明其与 Codex 共用路径。
2. `snow skill cursor`、`snow skill codex cursor` 及反向顺序均成功；相同目的文件每次调用仅写入一次，结果仍保留每个所选 Agent。
3. 文本和 JSON 均表达安装状态与共享关系；重复执行维持现有覆盖更新语义。

## 实现要求

### 安装与结果

- 将 Cursor 的安装路径确定为 `~/.agents/skills/snow/SKILL.md`，与 Codex 共用。沿用其余五个 Agent 的现有路径及注册顺序。
- 保留现有参数语义：无参数安装全部目标；指定参数只返回所选 Agent；重复 Agent 参数只保留一条；未知 Agent 在任何写入前报错。
- 所有目标校验通过后，按实际安装路径合并写入，对每个不同路径只创建目录、写入正文一次。共享路径的 `created` / `updated` 由本次写入前文件是否存在决定，并应用到该路径对应的所有结果，不能让结果取决于参数先后顺序。
- 保持 `installations` 为逐 Agent 列表，保留 `agent`、`path`、`status` 字段及现有状态值。增加 `shared_with` 字符串数组，表示同一安装路径的其他受支持 Agent；独立路径返回空数组。共享关系从路径映射确定，不限于本次选择的 Agent，也不需要探测对方程序是否安装。
- 默认结果中 `codex.shared_with` 为 `["cursor"]`，`cursor.shared_with` 为 `["codex"]`；单独安装 Cursor 时仍标注与 Codex 共用，但不额外返回一条未选择的 Codex 安装记录。默认安装应有六条结果、五个不同文件。
- Skill 正文继续由现有模板生成，并列出全部已交付委派目标；本次只修正安装目标与结果表达。

### 文本与帮助

- `_cmd_skill()` 的总数按所选 Agent 数计算，默认显示 `6 agent(s)`。Codex、Cursor 各有一行路径、成功状态和共享标记，例如首次默认安装的相关输出为：

  ```text
  Installed snow Skill into 6 agent(s):
    codex: <home>/.agents/skills/snow/SKILL.md (created; shared with cursor)
    cursor: <home>/.agents/skills/snow/SKILL.md (created; shared with codex)
  ```

  此处仅展示共享项；实际默认输出仍包含其余四个 Agent，并保留现有 next 指引。
- 同步 `src/snow_agent/core/capabilities.py` 的 Skill 能力定义：六目标列表、参数说明、路径、副作用及 JSON 字段说明必须与实现一致，文本帮助和 JSON 帮助同源生效。
- 同步使用指南的安装表与说明，以及 Cursor 调研文档中 Skill 安装契约。清除与本次修复冲突的“不支持 Cursor 安装”描述和代码注释；不保留删除经过，也不改动与 Skill 安装无关的委派能力结论。

## 验证与验收

- 在临时 HOME 内测试，不能写入开发者真实 Skill 目录。
- 默认安装：独立断言六个目标集合包含 `cursor`，六条 JSON 结果对应五个文件；Codex 与 Cursor 的路径、状态一致，`shared_with` 相互标明对方；所有正文等于模板渲染结果。
- 选择安装：覆盖仅 Cursor、Codex 与 Cursor 的两种顺序、重复参数及已有的独立目标组合。共享路径写入次数每次调用为一次；所选结果顺序沿用现有语义，返回条目不因路径合并而丢失。
- 幂等更新：共享文件初次不存在时两个目标均为 `created`；文件已存在时均为 `updated`；修改为旧正文后重装可恢复当前正文，参数顺序不改变状态。
- 替换现有“Cursor 安装失败”的断言为成功契约；原混合列表测试改用真实未知 Agent，继续验证失败前无部分写入，不丢失原有保护意图。
- 文本输出覆盖默认六目标、共享标记、单独 Cursor 的成功状态及独立目标原有输出。JSON 与帮助检查新增字段、六目标与共享路径说明；搜索并核查其他维护旧行为的断言或基线。
- 执行 `python -m pytest tests/test_skill.py tests/test_help_driven.py`，核查 `snow-agent skill --help` 与 `snow-agent skill --help --json`。检查文档中的路径和结果示例与实际契约一致；仅在发现其他受影响测试时追加相应验证。

**同步审视测试与文档 harness**：调研当前测试 harness 和文档 harness 是否包含会维持、校验或重新生成与本次需求相违背内容的规则、断言或基线；如有冲突，方案必须把相应调整纳入需求和验收范围，不能只要求修改业务实现。未发现冲突时不虚构额外工作，且仍遵守本方案不预设具体文件和改法的边界。
