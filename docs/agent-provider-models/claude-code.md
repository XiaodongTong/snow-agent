# Claude Code：供应商、模型与思考强度

实测 2026-11-19，claude 2.1.204，本机 macOS arm64。本机鉴权来自 `~/.claude/settings.json` env 块的第三方中转（`ANTHROPIC_BASE_URL`/`ANTHROPIC_AUTH_TOKEN`，非 Anthropic OAuth），并通过 `ANTHROPIC_DEFAULT_SONNET_MODEL` 等键做别名映射。Snow Adapter 入口为 `claude -p` / `--resume`（见 `src/snow_agent/adapters/claude_code.py`）。

## 查询目录

无头模式没有模型目录：`claude --help` 与 `claude auth status` 都不含模型清单，也没有 `models` 子命令；`/model` 是交互式命令。能确认的只有 `--help` 静态面：

```
--model <model>   Provide an alias for the latest model (e.g. 'fable', 'opus', or
                  'sonnet') or a model's full name (e.g. 'claude-fable-5').
--effort <level>  (low, medium, high, xhigh, max)
```

`delegate models --agent claude-code` 因此返回 `source: static-help`：四个别名 + 固定 `--effort` 档位，`default` 读 settings env 的 `ANTHROPIC_MODEL`（若设）。哪些模型对账号可用由登录/中转后端决定，程序化不可枚举——报告不假装完整。

- 供应商维度：无。直连 Anthropic 登录或第三方中转都由设备配置决定，CLI 不接受 provider 参数。
- fast：无 CLI 入口。回执 `usage` 里有 `service_tier`/`speed` 字段（实测 `standard`），但没有发起 fast 请求的旗标。

## 单任务指定

```sh
claude -p 'ping' --model sonnet --effort low --output-format json
```

生效证据：`--output-format json` 回执的 `modelUsage` 记录实际计费模型。实测 `--model sonnet` 经中转映射后：

```json
{"modelUsage": {"MiniMax-M3.1-flash[1M]": {"inputTokens": 26838, "outputTokens": 3, ...}}}
```

别名 → 实际模型的映射由 `ANTHROPIC_DEFAULT_SONNET_MODEL` 等键决定，传全名则原样透传。`--effort` 被正常接受；但中转侧如何处理 effort 无法从回执区分，实际档位效果标为不可验证（直连 Anthropic 账号时可对照 thinking 输出核实）。

未知模型：透传给后端，由回执报错（中转形态各异）。Snow 对 claude-code 不做目录校验（无目录可校验），选模值原样传给 CLI；`modelUsage` 是唯一生效证据，与"文本生成成功≠模型生效"的口径一致。

## 边界与补测

- `--resume` 轮附加 `--model/--effort`：与 `-p` 共用同一旗标表（help 层面成立），真实续接轮未复测。补测：`claude -p --resume <session-id> --model <别名> --effort low --output-format json 'ping'`，核对 `modelUsage`。
- 本机为中转鉴权，直连 Anthropic 订阅下的别名集与 effort 行为可能不同，未验证。
