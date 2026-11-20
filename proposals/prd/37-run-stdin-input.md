# 需求 37：agent run 支持 stdin 管道输入

来源：PRD 04（内置 Agent 体验缺口清单）G33，2026-11-20 多轮实测与代码走查。

## 现状与问题

- `agent run` 的 `--task` 为必填参数（`core/capabilities.py:1302`），没有 `-` 或 stdin 约定；多行或程序生成的任务只能拼进 shell 参数，转义易错且长度受限。
- 对照：`claude -p` 的管道输入是脚本化调用标准用法，`codex exec` 同样支持 stdin。

## 需求

1. `agent run --task -` 从 stdin 读取任务文本（读到 EOF），管道与 `<` 重定向两种方式均支持。
2. 未给 `--task` 且 stdin 非 TTY 时默认读 stdin；stdin 是 TTY 且无 `--task` 时报参数错误，并给出 `--task` / `--task -` 用法提示。
3. stdin 读入内容做首尾空白规整；规整后为空按参数错误处理（提示任务为空），不发起模型请求。
4. stdin 仅作为任务文本来源，不改变 `--json`、模型选择等既有选项的语义与组合行为。

## 验收

- `echo "列出工作区的 md 文件" | snow-agent agent run --task -` 正常执行，任务内容与管道文本一致。
- `snow-agent agent run < task.txt`（无 `--task`）等价执行。
- 无 `--task` 且在 TTY 下执行：退出码非 0，错误信息包含用法提示。
- 空管道（`true | snow-agent agent run --task -`）：报任务为空错误，日志无模型请求记录。

## 非目标

- 不支持一次 stdin 拆分为多轮或多条任务执行。
- 不改 `--task` 非 `-` 取值的语义（仍为字面任务文本）。
