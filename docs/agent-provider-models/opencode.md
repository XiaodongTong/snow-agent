# OpenCode：供应商、模型与思考强度

实测 2026-11-19，opencode 1.19.5，本机 macOS arm64；凭据 3 条（MiniMax Token Plan、SenseNova、OpenCode Go）。Snow Adapter 入口为 `opencode run` / `run -s <sessionID>`（见 `src/snow_agent/adapters/opencode.py`）。

## 查询目录

最短命令：

```sh
opencode models              # 每行一个 "provider/model"
opencode models --verbose    # 每个 "provider/model" 头行跟一个多行 JSON 对象
```

verbose 块关键字段（脱敏样例）：

```json
{
  "id": "glm-5.3",
  "providerID": "opencode-go",
  "variants": {
    "low":  {"reasoningEffort": "low"},
    "high": {"reasoningEffort": "high"},
    "max":  {"reasoningEffort": "max"}
  }
}
```

- `providerID` 即供应商维度，`id` 在 provider 内唯一；`opencode run -m provider/model` 的复合 id 由此而来。查询时点 60 条（opencode 免费系、opencode-go、minimax(-cn-coding-plan)、sensenova 以及 config 自定义 provider 如 glm），内容随凭据与 `~/.config/opencode/opencode.json` 配置漂移。
- 思考强度：`variants` 对象的键就是 `opencode run --variant` 的取值。help 原文：`--variant  model variant (provider-specific reasoning effort, e.g., high, max, minimal)`。各模型差异很大：有的五档（none/minimal/low/medium/high/xhigh/max 的子集），有的仅 `{}`（无档位），MiniMax-M3 是 `none/thinking`。
- 默认值：config 顶层 `model` 键（本机未设，取已认证默认）；TUI `/models` 的持久化行为未验证。

解析注意：JSON 块的首行 `{` 不缩进，头行匹配 `provider/model` 形状；解析器按头行形状重置、按增量 raw_decode 收块（`src/snow_agent/core/model_catalog.py`）。

## 单任务指定

```sh
opencode run -m opencode-go/glm-5.3 --variant low --format json --auto 'ping'
opencode run -s <sessionID> -m zai/glm-5.3 --variant high --format json --auto '...'   # 续接
```

生效证据：server log（`~/.local/share/opencode/log/opencode.log`）每次选择都记录：

```
message="llm runtime selected" llm.runtime=ai-sdk llm.provider=opencode-go llm.model=glm-5.3
```

实测四种组合（免费/付费、带/不带 variant）log 均按传入值记录选择。真实生成回执未能复现：免费模型上游报 `Upstream request failed: Model is unavailable.`，OpenCode Go 凭据 401 过期（"This API key has expired…"），MiniMax/SenseNova 组合同样笼统 UnknownError——这些是账号态，不是参数问题；`-m/--variant` 的接收与应用已被 log 证实。补测：任一有效凭据（`opencode login`）后重跑上面的最小命令，观察 log 与 NDJSON 输出。

未知值行为：provider 不在目录时可能是 config 自定义 provider，Snow 透传不拦；provider 在目录时 Snow 校验 model 与 variant（原生错误同为笼统 `UnknownError`，拦截在启动前更有可操作性）。续接 `-s` 与 `-m/--variant` 的组合在 help 与参数表中同构，真实续接未复测。

## 与 Snow 的边界

- fast 不支持：目录与 help 均无速度档入口。
- 目录里 `zai` 等供应商来自凭据状态，换设备结果不同；`delegate models` 每次实时查询。
