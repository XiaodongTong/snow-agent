# 需求 15：Edit 与 Bash 工具

来源：PRD 04（内置 Agent 体验缺口清单）G11，2026-11-20 多轮实测与代码走查。

## 现状与问题

- 工具 schema 仅 Glob/Grep/Read/Write 四件套（`core/agent_tools.py:120-241`）；Write 拒绝已存在目标（`core/agent_tools.py:957-962`），没有任何修改已有文件或执行命令的工具。
- 实测：第 3 轮要求"在 summary.md 末尾追加一行"，模型只能回答"我无法直接修改现有文件"，无替代路径；第 4 轮要求跑 `python3 -V` 同样被拒。
- 对照：Claude Code / Codex 均有 Edit + shell；缺这两件时只能算"不能改代码的编码 Agent"。

## 需求

1. 新增 Edit 工具：`path` + `old_string` + `new_string` 字符串替换；`old_string` 在文件中不唯一时返回错误并提示扩大上下文片段，或显式传 `replace_all=true` 全量替换。
2. Edit 结果返回替换次数与替换后文件行数；`old_string` 未命中时返回可读错误并提示先 Read 确认当前内容。
3. 新增 Bash 工具：在工作区内执行命令，返回 exit code、stdout、stderr；输出沿用循环层 64KiB 截断语义并标注 `truncated`。
4. Bash 带固定超时，超时终止进程并在结果中注明 `timeout`；工具描述写明超时值与非零退出码的返回方式。
5. 关联：需求 07（`already_exists` 错误出路文本同步指向 Edit，形成"新建用 Write、改已有用 Edit"的闭环）。

## 验收

- Write 创建文件后，Edit 对该文件完成一次字符串替换，结果含替换次数 1 与替换后行数。
- `old_string` 出现两次且未设 `replace_all` 时返回明确错误；设 `replace_all=true` 时全部替换并注明次数。
- `Bash command="echo ok"` 返回 exit code 0 与 stdout `ok`；睡眠超限的命令被终止且结果注明 `timeout`。
- `agent chat` 中给出"在 summary.md 末尾追加一行"任务，模型能自主选择 Edit 完成，不再回复无法修改。

## 非目标

- 不引入权限审批、命令白名单或沙箱机制。
- 不支持交互式命令与后台常驻进程（无持续 stdin 会话）。
