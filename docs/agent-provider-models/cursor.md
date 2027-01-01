# Grok Build 模型目录与选模

`snow-agent delegate models --agent grok` 查询执行设备上的账号目录。`cursor`、`grok` 和 `grok-build` 共用一份目录与任务配置，返回的 `agent` 是查询时填写的名字。

## 目录实测

2026-12-06 在 macOS arm64 的 Grok Build 2.0.13 上，`grok models` 返回如下条目格式（节选）：

```text
You are using XAI_API_KEY.

Default model: grok-4.7

Available models:
  - grok-4.20-0309-non-reasoning
  - grok-4.5
  - grok-4.6
  * grok-4.7 (default)
```

Snow 从 `Default model:` 或 `(default)` 读取 `default`。日期版 Cursor 的 `id - label` 行和 `(current)` 标记继续可读。目录没有供应商维度；实机目录没有 `auto` 或 fast 档，也没有以 `-low`、`-high` 等后缀区分的思考档位。

## 启动与续接

显式传入任意选模参数时，整次任务使用调用方的选择。否则按执行端 `config.yaml` 的 `task_config` 段中该目标的候选顺序尝试。未配置或列表为空时，沿用目标自身的选择。Grok Build 直接接收 `--model`，思考强度通过 `--reasoning-effort` 传递。日期版 Cursor 使用模型 ID 后缀表示强度。Fast 使用 `-fast` 后缀。没有选模时启动和续接都省略模型参数。

二进制、鉴权与会话参数见 [Grok Build 委派适配](../agent-delegation-research/cursor.md)。
