# Cursor Agent CLI 委派执行目标接入实施方案

## 1. 需求与授权

在已交付的 Codex / OpenCode / Claude Code / Antigravity / ZCode 五目标本机闭环基础上，接入 Cursor 官方 CLI（命令 `agent` / `cursor-agent`）作为第六个委派执行目标。边界声明对齐 [agent-adapter-integration.md](agent-adapter-integration.md) 与 [zcode-adapter-integration.md](zcode-adapter-integration.md)。

边界：

- 首期范围：`--print --output-format stream-json --force --trust --workspace/--add-dir` + `--resume` + SIGTERM→SIGKILL；不调用 `create-chat`；不依赖原生 `/goal`。
- Snow 目标注册名固定为 `cursor`，与二进制名 `agent` 及规划中的 `snow-agent agent` 模块区分。
- 通用骨架语义不变；复用 `adapters/_process.py` 的 `JsonlProcess`。
- `delegate targets` 只列已交付且当前设备探测通过的目标。

## 2. 调研依据与差异要点

依据：[docs/agent-delegation-research/cursor.md](../docs/agent-delegation-research/cursor.md)（本机 2026.11.13-eacade1）。

| 项 | Cursor CLI |
| --- | --- |
| 启动 | `cursor-agent --print --output-format stream-json --force --trust --workspace <项目> --add-dir <任务目录> <prompt>`；prompt 为位置参数（`-p/--print` 是布尔开关，不同于 agy 的 `-p <prompt>`） |
| 会话 ID | `stream-json` 的 `system/init.session_id`（启动即得），终态 `result.session_id` 兜底 |
| 续接 | `--resume <chatId>` |
| 禁止 | `create-chat`（实测打印 id 后挂起） |
| 取消 | SIGTERM→SIGKILL 进程组 |
| 二进制发现 | `SNOW_CURSOR_AGENT_PATH` → `cursor-agent` → 通过 `about --format json`/`--version` 指纹的 `agent` |
| 登录探针 | `CURSOR_API_KEY` 非空，或 `agent status --format json` 的 `isAuthenticated` |
| 版本门槛 | 日期版本 `YYYY.MM.DD-<hash>`，最低 ≥2026.11.13（本机验证基线） |
| 终态语义 | exit 0 / `subtype=success` 仅表示轮次结束；Snow Validate 判定业务完成 |

## 3. 实现方案

### 3.1 Adapter

- 新增 `adapters/cursor.py`：`AGENT_NAME="cursor"` / `probe()` / `Adapter` / `STOP_SEQUENCE`
- 进程：`CursorProcess(JsonlProcess)`，事件处理对齐 claude-code（`system/init` + `result`）
- 注册：`core/agent_adapters.py` 的 `_ADAPTER_MODULES` 与 `native_viewer`

### 3.2 测试

- conftest：`PYFAKE_CURSOR_SHIM` + `fake_cursor_bin`（安装名为 `cursor-agent`，并可选同目录 `agent`）
- `_agent_matrix.py`：`RESUME_FLAG["cursor"]="--resume"`、argv 断言、prompt 走 argv
- `test_delegation_loop_cursor.py` 绑定共享 21 场景
- `test_agent_probe_units.py`：binary/fingerprint/version/login/`CURSOR_API_KEY`/override 分支

### 3.3 真实闭环

本 Cloud 环境无登录态，真实 fib+pytest / 取消 / resume 列为上线前补测（研究报告 R5）。假 CLI 矩阵与 probe 单测先行交付。

## 4. 交付标准

1. cursor 假 CLI 场景矩阵纳入 pytest，全仓不回归。
2. 文档同步：AGENTS.md、README.md、docs/cli-usage.md、docs/cli-command-architecture.md、docs/design.md、docs/agent-delegation-research/README.md、capabilities/help 文案。
3. 真实登录设备补测记录回填本方案第 5 节（可后续提交）。

## 5. 验收结果

- 2026-11-16（本环境）：CLI 安装与鉴权失败/create-chat 挂起/status JSON 探针实测通过；假 CLI 矩阵与 probe 单测随本变更交付；真实编码闭环待有 `agent login` 或 `CURSOR_API_KEY` 的设备补测。
