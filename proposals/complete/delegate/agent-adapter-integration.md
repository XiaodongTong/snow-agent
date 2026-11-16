# OpenCode / Claude Code / Antigravity 接入实施方案

## 1. 需求与授权

在已交付的委派骨架（通用任务核心 + Codex 本机闭环）基础上，接入 OpenCode、Claude Code、Antigravity（`agy`）三个执行目标，各自跑通本机真实闭环。本文即 [delegate-project-queue-implementation.md](delegate-project-queue-implementation.md) 所述「其他 Agent 的接入需要独立需求与实施方案」中的实施方案；三个目标按序独立交付，每个先冒烟再接入，验收通过一个交付一个。

边界（与主方案一致）：

- ZCode 不接；SSH 不做真实验证（仅既有模拟测试）。
- 通用骨架（task_store/delegation/task_git/task_contract/task_ipc/task_transport/runtime worker+daemon）语义不变，只允许为接入做必要扩展。
- `delegate targets` 只列已交付且当前设备探测通过的目标；某目标验收存在未解决阻碍时不注册该目标，阻碍如实记录。
- Claude Code 的鉴权按本机现有登录态验收（当前为第三方中转 API 令牌），不宣称官方订阅已验证。

## 2. 调研依据与差异要点

各目标的差异以实测调研报告为准：[opencode.md](../docs/agent-delegation-research/opencode.md)、[claude-code.md](../docs/agent-delegation-research/claude-code.md)、[antigravity.md](../docs/agent-delegation-research/antigravity.md)。接入前的本机冒烟（2026-11-15）补充了版本漂移事实：

| 项 | OpenCode（本机 1.19.5，调研基线 1.18.x） | Claude Code（本机 2.1.204，与调研一致） | Antigravity（本机 1.5.9，调研实测 1.5.3） |
| --- | --- | --- | --- |
| 启动 | `run --format json`，prompt 走 stdin，执行所有权在 run 进程（不使用 serve/attach） | `-p --output-format stream-json --verbose --permission-mode bypassPermissions`，prompt 走 stdin | `--dangerously-skip-permissions --output-format stream-json -p <prompt>`，prompt 走 argv（`--print` 不读 stdin） |
| 会话 ID | 每行 NDJSON 事件带 `sessionID` | 首个 `system/init` 事件带 `session_id`，result 复用 | `init` 事件**顶层** `conversation_id`（1.5.9 不再在 `init.init` 内层提供） |
| 续接 | `run -s <id>` | `-p --resume <id>`（复用原 id） | `--conversation <id>` |
| 终态语义 | 进程退出即轮次终态；exit 1 + stderr `Error:` 为基础设施失败 | `result` 事件 + exit 0 仅为轮完成；信封 success 不代表业务成功 | `result` 事件 + exit 0 仅为轮完成；soft-deny 时 status 仍为 SUCCESS |
| 取消 | 对进程组 SIGTERM → SIGKILL（单进程内嵌 server） | 对进程组 SIGTERM（实测 3 秒内干净退出）→ SIGKILL | 对真实 PID/进程组 **SIGINT**（`finished_reason: interrupted`）→ SIGTERM → SIGKILL；信号不得经 timeout 包装转发 |
| 无人值守授权 | 用户级 `permission: allow`（含 ask 规则时 headless 会自动拒绝，probe 拦截） | 显式 `--permission-mode bypassPermissions` | 当前版本唯一实测可行路径 `--dangerously-skip-permissions`；任务必须限定专用沙盒仓库（运营边界，写入使用文档，不做代码开关） |
| 登录探针 | `auth list` 凭据数 > 0（无凭据会匿名兜底免费模型，必须拦截） | `auth status` JSON `loggedIn` | `agy models` 探针（缓存凭据可用性） |
| 版本门槛 | 1.18.x / 1.19.x（1.19.5 本机冒烟实测） | 2.1.204 / 2.1.269（精确基线，升级需回归） | ≥ 1.5.3（1.1.x 写错 cwd；1.5.9 本机冒烟实测） |

OpenCode 不显式传 `-m`：凭据存在时 CLI 从已登录凭据中选模型；probe 的凭据检查正是拦截匿名兜底的条件。模型不可显式配置属于产品现状，不新增配置面。

## 3. 实现方案

### 3.1 Adapter 与注册表

- 新增 `adapters/opencode.py`、`adapters/claude_code.py`、`adapters/antigravity.py`，每个模块导出 `AGENT_NAME` / `probe()` / `Adapter` / `STOP_SEQUENCE`。
- 新增 `adapters/_process.py`：共享的 JSONL 进程基类（`start_new_session` 进程组、stdout/stderr 读线程、按产品的停止信号阶梯、stdin 或 argv 两种 prompt 通道）。Codex 参考实现保持不变。
- `core/agent_adapters.py`：注册表表化（名字 → 模块的惰性导入分发），新增 `stop_sequence(agent)`（收养路径按产品取停止信号）与 `native_viewer(agent, session_id)`（`task show` 的原生查看指引按 agent 分发）。
- worker 侧必要修复（接入依赖，非语义变更）：
  - `AdoptedAgentProcess` 停止信号按任务 agent 分发（原硬编码 SIGTERM→SIGKILL）；
  - `_observe_round` 在轮次退出后补一次 session 持久化与事件 drain（覆盖「session_id 在退出前最后一刻才可得」与「退出码即终态且无事件」的产品形态）；
  - `agent_failed` 的 blocked_detail 附 stderr 尾部（≤400 字符，不含 prompt 正文），用于多产品排障。

### 3.2 测试设施

- 复用 PYFAKE_CODEX 模式：三个假 CLI（PATH 注入 + 项目键控配置 + 任务目录内持久化步骤队列 + variants），共享行为核心、各自 CLI 契约垫片。
- 每目标场景矩阵 pytest：正常闭环、B/C 串行、实现/提交漏报同会话补报、迟报、子进程存活、崩溃恢复、多仓部分失败、无变更结项、取消契约、退出码即终态、伪哈希上报拦截；probe 版本/登录/权限门槛用假二进制覆盖；委派链路泄密 marker 断言。

### 3.3 真实闭环验收（每目标，与 Codex 对等）

probe 通过（含沙盒与回报通道实测）；真实登录态下：单任务闭环、B/C 串行 + 方案校准、漏报补报同会话、无变更结项、查询/取消契约；阻碍如实记录，不以其他 Agent 代替验收，不为通过验收降低核验标准。

## 4. 交付标准

1. 三目标各自的假 CLI 场景矩阵纳入 pytest 且全仓测试（含 Codex 既有用例）不回归。
2. 三目标各自真实闭环验收通过；存在具体阻碍的目标不进入 `delegate targets` 注册表，阻碍与证据写入文档。
3. 文档同步：README、docs/cli-usage.md、docs/cli-command-architecture.md、docs/design.md、AGENTS.md 功能路由、test_help_driven 帮助断言。

## 5. 验收结果（2026-11-15，本机）

三目标真实闭环验收全部完成（证据：`/tmp/snow-delegate-accept/{opencode,claude-code,antigravity}/REPORT.md`）：

| 目标 | 结果 | 真实调用 | 备注 |
| --- | --- | --- | --- |
| OpenCode 1.19.5（MiniMax-M3.1-Flash） | 8/8 PASS | 9 会话 | 实现漏报经「验证任务框架」人为触发（r3），补报机制双阶段真实验证 |
| Claude Code 2.1.204（三方中转，MiniMax-M3） | 5/6 PASS | 16 次 `-p` | 实现阶段人为漏报两次不可诱导（模型服从注入契约压过任务书），记为模型行为结构性限制；补报链路由提交阶段真实触发（3 轮同会话、单 commit） |
| Antigravity 1.5.9（gemini-3.8-flash-medium） | 7/7 PASS | 15 轮 | 无假完成、文件均落 cwd、SIGINT 取消阶梯无孤儿进程 |

验收发现并已修复：`delegation.cli_invocation()` 回退链使用 PATH `python3` 导致注入的上报命令无法导入 snow_agent（Claude 验收中 agent 自行以 PYTHONPATH 绕过暴露）；已改为回退 `sys.executable`。已知摩擦（非缺陷，如实记录）：无变更结项场景中，agent 自验运行 pytest 产生的未跟踪 `__pycache__` 会以 `change_list_mismatch` 阻塞，按提示清理后 `task resume` 完成；建议项目仓库配置忽略规则。
