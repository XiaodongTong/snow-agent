# Cursor Agent CLI：供应商、模型与思考强度

实测 2026-11-19，agent / cursor-agent 2026.11.13-eacade1，本机 macOS arm64，已登录（`agent models` 返回真实账号目录）。Snow Adapter 入口为 `agent --print` / `--resume`（见 `src/snow_agent/adapters/cursor.py`）。

## 查询目录

最短命令：

```sh
agent models          # 或 agent --list-models；"Available models" + "id - 显示名" 行
```

输出样例（截取，查询时点 284 个 id）：

```
auto - Auto (default)
gpt-5.3-codex-low - Codex 5.3 Low
gpt-5.3-codex-low-fast - Codex 5.3 Low Fast
grok-4.7-low - Grok 4.7 Low
grok-4.7-low-fast - Grok 4.7 Low Fast
composer-2.5 - Composer 2.5 (current)
claude-4-sonnet-thinking - Claude Sonnet 4 Thinking
```

末行 Tip 原文：`Parameterized models also accept quoted overrides, e.g. --model 'claude-opus-4-8[context=1m,effort=high,fast=false]'`。

- 思考强度与 fast 都以 id 后缀表达：`-low/-medium/-high/-xhigh/-max`（个别 `none`）与 `-fast`；同一基础模型按组合逐条列出，任何一条都可原样传给 `--model`。
- fast 括号参数形式实测被拒：`--model 'grok-4.7-low[fast=false]'` 返回 `Cannot use this model: grok-4.7-low[fast=false].` 并附完整可用列表——该形式对本账号的 id 不生效（Tip 里的示例 id 也不在本账号目录），Snow 因此按"组合后缀 id"实现 fast/强度，不走括号参数。
- 供应商维度：无（服务端路由）；`auto` 为账号默认入口。
- 默认值：`(current)` 标记的 id 是账号原生当前值（查询时点可见，随使用漂移；`agent models` 输出之外无持久读取入口）。Snow 目录另给 `native_default` 与策略 `default`。策略默认才是委派实际启动的 id：合规标准档保持不变，允许型号的 fast 当前值降到同型号标准档，禁用、未知或 `auto` 时优先 `composer-2.5` 标准档，再 `grok-4.7` 标准档。Grok 4.5 与 4.6 的全部变体、Composer 2.5 Fast、`auto` 和其他未列入策略的型号不能启动。Grok 4.7 Fast 只在任务显式请求且账号目录有该 id 时使用。思考强度和 fast 分开判断，标准档可以使用 high。规则在 `src/snow_agent/core/delegation_model_policy.json`，改这份数据即可调整首选、档位授权和顺序；新型号进入目录不会自动解除禁用。

## 单任务指定

```sh
agent --print --output-format stream-json --force --trust --model cursor-grok-4.5-low 'ping'
agent ... --model 'grok-4.7-low-fast' '...'          # fast 经 id 后缀
```

生效证据：stream-json 首个 `system/init` 事件带 `model` 字段。实测 `--model gpt-5.3-codex-low`（init 记录 `"model": "Codex 5.3 Low"`，随后账号配额不足报 `ActionRequiredError: Codex 5.3 is not included in your weekly usage…`）与 `--model cursor-grok-4.5-low`（init `"model": "Grok 4.5 Low"`，回执 `result.subtype=success`）。init 的 `model` 是显示名而非 id，作为生效证据需对照目录标签；配额错误是账号态，不影响参数语义结论。

Snow 的组合规则：`--model grok-4.7 --reasoning high --fast` 组合为 `--model grok-4.7-high-fast`；组合 id 不在目录时启动前拒绝；已带后缀的 id 与冲突的 `--reasoning/--fast` 同传被 Snow 拒绝（不猜原生优先级）。续接轮（`--resume <chatId>`）附加同一 `--model`，help 同构，未单独复测。

## 边界

- 目录是账号作用域的扁平 id 列表，无 provider、无独立思考强度字段；`auto` 无后缀。
- 团队策略可禁用 headless 或 Run Everything；本机未受限，跨账号行为未验证。
