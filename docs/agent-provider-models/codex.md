# Codex：供应商、模型与思考强度

实测 2026-11-19，codex-cli 0.166.0，本机 macOS arm64，ChatGPT 订阅登录。Snow Adapter 入口为 `codex exec` / `codex exec resume`（见 `src/snow_agent/adapters/codex.py`）。

## 查询目录

最短命令：

```sh
codex debug models          # 输出一个 JSON 对象 {"models": [...]}
```

每个条目的关键字段（脱敏样例）：

```json
{
  "slug": "gpt-6.2-sol",
  "display_name": "GPT-6.2-Sol",
  "default_reasoning_level": "medium",
  "supported_reasoning_levels": [
    {"effort": "low"}, {"effort": "medium"}, {"effort": "high"},
    {"effort": "xhigh"}, {"effort": "max"}, {"effort": "ultra"}
  ],
  "additional_speed_tiers": ["fast"],
  "service_tiers": [{"id": "priority", "name": "Fast"}],
  "visibility": "list"
}
```

- 查询时点共 12 个 slug，其中 `gpt-reserve`、`codex-auto-review` 的 `visibility` 为 `hide`（选择器不可见，Snow 的规范化目录过滤掉）。`supported_reasoning_levels[].effort` 即 `-c model_reasoning_effort` 的合法值，逐模型不同（部分只有 low…max，无 ultra）。
- 供应商维度：账号目录即内置 OpenAI 目录，无需 provider。自定义 provider 在 `~/.codex/config.toml` 的 `[model_providers.<id>]` 声明后，用 `-c model_provider='<id>'` 引用；本机 config 无自定义 provider。目录本身不含 provider 清单。
- fast 层：每个模型都声明 `additional_speed_tiers: ["fast"]` 与 `service_tiers: [{"id": "priority", "name": "Fast"}]`；`codex exec --help` 没有对应旗标，配置键 `service_tier` 经 `--strict-config` 验证为已识别键（未知键如 `model_service_tier`、`speed_tier` 均被 strict-config 拒绝），但实际是否获得 priority 通道受账号计费能力约束，未验证提速效果。
- 默认值：`~/.codex/config.toml` 的 `model` 与 `model_reasoning_effort` 就是 TUI 上次 `/model` 选择的结果，省略 `-m`/`-c` 时 CLI 使用它们。本机为 `gpt-6.1-sol` + `high`。`codex debug models` 不含这个默认，Snow 侧用解析后的 config（只取 model 三个键，不触凭据）补齐 `default` 块。

## 单任务指定

首次启动与续接同一组参数（`exec resume` 的 help 同样列出 `-m`、`-c`、`--strict-config`）：

```sh
codex exec --json -m gpt-5.6-luna -c model_reasoning_effort='"low"' \
  -c model_provider='"<id>"' -c service_tier='"priority"' \
  --dangerously-bypass-approvals-and-sandbox -C <project> -
```

生效证据（原生会话元数据，非回答内容）：会话 rollout `~/.codex/sessions/<日期>/rollout-*.jsonl` 的 `turn_context` 事件记录实际值。实测传入 `-m gpt-5.6-luna -c model_reasoning_effort='"low"'` 后：

```json
{"type": "turn_context", "payload": {"model": "gpt-5.6-luna", "effort": "low", "summary": "none", "cwd": "/private/tmp/..."}}
```

未知值行为：`-c model_provider='"no-such-provider"'` 启动即报 `Model provider 'no-such-provider' not found`（不烧模型轮）；未知模型 slug 由服务端报错。Snow 在目录可读时于启动前拦截并给出 `agent_model_invalid` + `delegate models` 指引（见适配器 `validate_selection`）；目录不可读（脚本化环境、老版本）时透传，由原生报错兜底。

## 待验证与补测

- `service_tier="priority"` 的实际生效：需要支持 priority processing 的账号。最小复测：`codex exec --json -c service_tier='"priority"' -m <slug> 'ping'`，对比回执延迟/账单维度；rollout `turn_context` 未记录该键。
- `exec resume` 携带 `-m/-c` 的实际生效：resume 轮的 rollout 会新建 `turn_context`，可按上法核对；help 已列出旗标，风险低。
