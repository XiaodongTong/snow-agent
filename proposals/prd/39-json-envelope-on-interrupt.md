# 需求 39：中断路径的 JSON 信封

来源：PRD 04（内置 Agent 体验缺口清单）G35，2026-11-20 多轮实测与代码走查。

## 现状与问题

- `run_cli` 捕获 `KeyboardInterrupt` 后只向 stderr 打一行文本并返回 2（`cli/app.py:45-47`），该分支不感知 `--json`：stdout 无任何信封输出。
- `--json` 调用方在 Ctrl+C 场景拿到空 stdout，无法区分中断与其他失败，已创建文件信息一并丢失。
- 对照：`--json` 模式的契约应是任何终止路径都输出合法 JSON。

## 需求

1. `--json` 模式下捕获 `KeyboardInterrupt` 时向 stdout 输出合法 JSON 信封：`ok` 为 `false`，错误码 `turn_cancelled`；退出码维持 2。
2. 信封携带 `files` 键，尽力带上中断前已创建/已写入的文件列表（取自取消路径现有信息）；无产出时为空数组，不缺键。
3. 非 `--json` 模式保持现状：stderr 文本提示、退出码 2、stdout 无输出。
4. 覆盖中断到达的各时机：首轮模型请求发出前、流式过程中、工具执行中，信封均合法且结构一致。

## 验收

- `--json` 运行中发送 SIGINT：stdout 输出可被 `json.loads` 解析的信封，错误码为 `turn_cancelled`，`files` 键存在。
- 中断发生在请求发出前：信封仍合法，`files` 为 `[]`。
- 不加 `--json` 时中断：stderr 文本、退出码 2、stdout 无输出，与现状一致。

## 非目标

- 不处理 SIGTERM/SIGQUIT 等其他信号的信封化。
- 不改中断后的历史回滚与工作区文件处理语义。
