# Antigravity（agy）：供应商、模型与思考强度

实测 2026-11-19，agy 1.5.12，本机 macOS arm64，Google 账号登录。Snow Adapter 入口为 `agy -p` / `--conversation`（见 `src/snow_agent/adapters/antigravity.py`；登录探针本来就调用 `agy models`）。

## 查询目录

最短命令：

```sh
agy models    # 首行 "Fetching available models..."，随后每行 "id<TAB>显示名"
```

输出样例（截取）：

```
gemini-4-neon-high	Gemini 4 Neon (High)
gemini-4-neon-xhigh	Gemini 4 Neon (XHigh)
gemini-3.8-flash-low	Gemini 3.8 Flash (Low)
claude-opus-5-5-low	Claude Opus 5.5 (Low)
gemini-pro-orchestrator-neon	Orchestrator (Neon)
```

- 查询时点 24 条。id 即 `--model` 的取值；思考强度直接内嵌在 id 后缀（`-low/-medium/-high/-xhigh/-max`，如 `gemini-4-neon-high`）。少数条目无后缀（Orchestrator 系）。列表即账号可用项。
- 供应商维度：无（Google 登录决定后端家族，模型 id 横跨 gemini/claude/gpt 等家族）。
- fast：无。
- 默认值：账号模型选择器决定，无程序化读取入口；`agy models` 输出不含当前项。

## 单任务指定

```sh
agy --dangerously-skip-permissions --output-format json \
  --model gemini-3.8-flash --effort low -p 'ping'
```

生效证据：会话库 `~/.gemini/antigravity-cli/conversations/<conversation_id>.db` 的 `trajectory_metadata_blob`/`gen_metadata` blob 记录实际模型串。实测两次：

- `--model gemini-3.8-flash-low` → blob 记录 `gemini-3.8-flash-low`（id 原样）。
- `--model gemini-3.8-flash --effort low` → blob 记录 `gemini-3.8-flash-low`（原生把 base id 与 `--effort` 组合成带后缀 id）。

`--effort` 的合法档位为 help 所列 `low|medium|high|xhigh|max`。Snow 的选模规则：传后缀 id 原样使用；传基础 id + `--reasoning` 时以 `--effort` 传入；后缀 id 与不同的 `--reasoning` 同时出现被 Snow 拒绝（原生优先级未验证，不猜）；`--reasoning` 超出五档在启动前拒绝；id 不在 `agy models` 目录时启动前拒绝（`agent_model_invalid`）。续接轮（`--conversation <id>`）附加同一组参数，help 同构，未单独复测。

## 边界

- 会话库为私有 SQLite/protobuf blob，格式随版本漂移，只建议做证据核对，不做机器契约。
- `agy models` 首行提示文案无 tab，解析器按 `id<TAB>label` 形状过滤。
