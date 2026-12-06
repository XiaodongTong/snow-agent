# Grok Build 模型目录与选模

`snow-agent delegate models --agent grok` 查询执行设备上的账号目录。`cursor`、`grok` 和 `grok-build` 共用一份目录与委派模型策略，返回的 `agent` 是查询时填写的名字。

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

Snow 从 `Default model:` 或 `(default)` 读取 `native_default`。日期版 Cursor 的 `id - label` 行和 `(current)` 标记继续可读。目录没有供应商维度；实机目录没有 `auto` 或 fast 档，也没有以 `-low`、`-high` 等后缀区分的思考档位。

## 策略与启动

- `providers[].models[]` 保留原生 id，并用 `policy` 和 `allowed` 表示委派策略。Composer 2.5 与 Grok 4.7 的标准档允许；Composer 2.5 Fast、Grok 4.5、Grok 4.6、动态路由和未批准 id 拒绝。Grok 4.7 的 fast 只有在任务显式请求、账号目录含可用 fast id 时获准。
- `default` 表示实际启动模型。若未指定 `--model`，Snow 保留已获准的原生标准档，从原生 fast 档选择同型号标准档，或依策略顺序从目录选 Composer 2.5、Grok 4.7 的标准档。选中的 id 固定在该任务中，之后每轮重新核对账号目录和政策。
- Grok Build 按 `--model grok-4.7 --reasoning-effort high` 传递模型和思考强度；不会将思考强度拼成一个新 id。日期版 Cursor 继续使用目录支持的档位后缀，例如 `grok-4.7-high`。指定 `--reasoning` 或 `--fast` 时同时传入 `--model`；当前账号目录没有 fast id 时，启动以 `agent_model_invalid` 说明没有 fast 档。
- 启动和续接只传递实时目录里存在且获准的 id。目录读不到时返回 `agent_catalog_unavailable`，原有固定值仍保留；id 已消失时返回 `agent_model_invalid`，并给出选模指引。

二进制、鉴权与会话参数见 [Grok Build 委派适配](../agent-delegation-research/cursor.md)。
