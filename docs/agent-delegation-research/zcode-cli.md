# ZCode 内置 CLI 无头委派实测报告

- 调研日期：2026-11-15
- 任务书：`proposals/agent-delegation-research/zcode.md`（判定标准以任务书为准）
- 与 [zcode.md](zcode.md) 的关系：**互补报告，不替代**。zcode.md 覆盖 ZCode 桌面应用形态（无头/远控双路径、BigModel 与 Z.ai 账号体系、Start Plan 与 Coding Plan 套餐对比、模型与思考强度语法、Web Remote Control 机制），本报告专注**内置 CLI 无头委派链路的本机实测**与 Snow 稳定委派方案；对 zcode.md 中被本报告实测推翻的个别描述（无头会话是否写入 `tasks-index.sqlite` 等）在 3.9 节给出修正。
- 实测环境：macOS 26.4 (25E246) arm64，ZCode.app 3.18.2（内含 `zcode` CLI 0.17.1，Node 运行时 v22.22.2）；实测全程桌面应用与本报告所属 Agent 会话同时在运行
- 现行契约以 [design.md](../design.md) 为准：探针只展示 CLI 版本号、不设版本基线，任务级 `--model` 由 Snow 校验后写入任务配置。下文记录 2026-11-15 对 0.17.1 的实测，其中的版本基线描述属于该次测量。
- 证据等级标注：【官方文档】= ZCode 官方文档；【实测通过】= 本机实验实测（实验编号 E1–E9，命令/退出码/产物可复现）；【CLI help】= 命令行 `--help` 输出；【代码/二进制静态核实】= 对 `zcode.cjs` bundle 与本地 SQLite/配置的核验；【个人推断】= 由证据推演、未直接复现；【未验证+障碍】= 因明确障碍未能验证

---

## 1. 一句话接入结论

**条件支持（无头委派主链路已完整实测跑通，是五个调研对象中机制最完整的一条链路）**（置信度：高）：

1. **ZCode 桌面应用内置的 `zcode` CLI（0.17.1）本身就是一个可编程执行端**，不依赖桌面 GUI 参与执行：
   - `--prompt` 无头单轮 + `--json` 机器可读结果信封（sessionId / response / usage / projection）【实测通过 E1/E2】；
   - `--resume <sessionId>` 跨进程恢复会话，取消后的会话也能续接【实测通过 E3/E6】；
   - `--target` 原生目标循环（`/goal` 的无头等价物）：GoalState 状态机 + 独立 GoalVerification 模型核验 + token/时间预算字段【实测通过 E4 + 静态核实】；
   - SIGINT/SIGTERM 干净取消：进程数秒内退出、无孤儿子进程、会话状态落盘 `interrupted`【实测通过 E5】；
   - `--attach <file>` 方案文件作为任务输入，真实编码任务端到端落盘并通过 pytest【实测通过 E1/E7】。
2. **硬条件与限制**：
   - 官方唯一分发载体是桌面应用安装包（macOS/Windows/Linux），无独立 CLI 安装渠道【官方文档】；CLI 运行时位于 app bundle 内（macOS：`/Applications/ZCode.app/Contents/Resources/glm/zcode.cjs`），App 更新会替换该路径下的产物 → Snow Preflight 必须做路径发现与 `doctor`/版本探测；
   - 登录态为 `~/.zcode` 下的账号凭据（账号体系与套餐划分见 [zcode.md](zcode.md) 第 3.2/3.3 节），无头进程直接复用；无头运行不做登录流程，凭据失效时报错退出【CLI help + 个人推断】。登录过期未实测；MiniMax 执行中额度耗尽已观察到 HTTP 429 / `2056`，见选模调研；
   - CLI 无 `--model` 旗标【CLI help】；单任务可通过独立供应商配置覆盖默认选择，需补齐桌面账号运行时，见 [选模调研](model-selection.md)；
   - `tasks-index.sqlite` 是桌面 GUI 的任务索引，无头会话不写入其中；桌面端能否在历史列表中看到无头会话未做可视化确认【未验证+障碍】。Snow 的观察通道是 CLI 自己的 `~/.zcode/cli/`（db.sqlite + 日志 JSONL），与桌面 GUI 无关。

---

## 2. 能力矩阵

| 维度 | 判定 | 证据 |
| --- | --- | --- |
| **产品与版本** | 已验证支持 | ZCode.app 3.18.2 内置 `zcode` CLI 0.17.1（`zcode doctor`：`process: zcode-cli`，`node v22.22.2`）；官方仅提供桌面安装包分发【实测通过 E1】【官方文档】 |
| **启动 Agent 任务** | 已验证支持 | `node zcode.cjs --cwd <dir> --mode yolo --prompt "<指令>"` 无头发起真实 Agent 任务，21 秒完成 fib.py + pytest 编码任务并落盘【实测通过 E1】 |
| **任务输入** | 已验证支持 | `--prompt` 直接传长中文指令；`--attach <file>` 可重复传入方案文件，Agent 严格按附件方案执行（greet.py 方案文件 → 产物落盘 → 4 passed）【实测通过 E7】【CLI help】 |
| **项目路径** | 已验证支持 | `--cwd` 指定任意目录即可，**无头运行无工作区信任弹窗、无需预先在桌面注册**（首次调用即成功写入全新 /tmp 目录）【实测通过 E1】 |
| **非交互与授权** | 已验证支持（带关键限制） | `--mode` 支持 build/edit/plan/yolo/guarded，`--prompt` 默认 yolo【CLI help】；凭据复用 `~/.zcode` 登录态，无头不做登录；登录过期未实测；额度失败与目标供应商相关，见选模调研 |
| **状态与结果** | 已验证支持 | `--json` 输出结构化信封（sessionId/traceId/turnId/response/usage/projection）；退出码仅区分进程成败；会话级结果落盘 `~/.zcode/cli/db/db.sqlite`（`session.last_outcome`：completed/interrupted）【实测通过 E2/E5】 |
| **进程与生命周期** | 已验证支持 | SIGINT/SIGTERM 均数秒内干净退出，stderr 输出 `Error: Turn was cancelled. (traceId: …)`，无孤儿子进程残留【实测通过 E5】 |
| **会话与恢复** | 已验证支持 | `--resume <sess_…>` 跨进程恢复上下文（能准确回忆上轮内容）；取消后的 interrupted 会话可继续【实测通过 E3/E6】；`-c/--continue` 恢复当前目录最近会话【CLI help】 |
| **目标循环** | 已验证支持 | `--target "<目标>"` 无头可用：执行 + 自主验证后终止，goal 记录落盘 `session_target`（status=complete、tokens_used 可查）【实测通过 E4】；GoalState 状态机（active/paused/complete）+ 独立 GoalVerification 模型核验 + iterationCount/tokenBudget/timeUsedSeconds 字段【代码/二进制静态核实】 |
| **错误与额度** | 部分验证 | 非法 session id 报 `Error: Session not found: …` 且 exit 1、stderr 单行错误【实测通过 E6】；Start Plan 需实时查询权益；已观察到 MiniMax HTTP 429 / `2056` 额度失败，登录过期 mid-run 行为未实测 |
| **安全边界** | 已验证支持 | 凭据存 `~/.zcode/v2/credentials.json`（桌面端配合 Keychain）；CLI 日志为结构化事件（event/sessionId/traceId），抽查无消息正文与凭据【实测通过 E1 日志抽查】；`--disallowed-tools` 可移除指定工具【CLI help】 |

---

## 3. 机制剖析与实验记录

### 3.1 运行时形态与调用入口

- ZCode 桌面应用把完整 CLI 打包在 bundle 内：`/Applications/ZCode.app/Contents/Resources/glm/zcode.cjs` + `glm/node-runtime/`。`zcode doctor` 自检输出 `version: 0.17.1 / process: zcode-cli / sea: no (optional) / default artifact: node-bundle`，说明官方有单文件可执行（SEA）的可选打包形态，但当前默认分发为 node-bundle，且**无独立安装渠道**【实测通过 + 官方文档】。
- 桌面应用常驻多个 `zcode-cli` worker 进程；无头 one-shot 进程与其**共享** `~/.zcode/cli/db/db.sqlite` 会话库，但桌面 GUI 的任务索引 `~/.zcode/v2/tasks-index.sqlite` 不记录无头会话（实测查询无行）【实测通过】。
- 实测并发 3 个无头 one-shot 进程同时执行全部成功，`--prompt` 模式无 SQLite 竞争问题【实测通过 E8】。`app-server` 长驻 stdio 服务模式则出现过 `SQLite migration initialization failed`（见 3.8），一次性进程是当前稳定形态。

### 3.2 无头调用与 `--json` 结果信封（E2）

```bash
node /Applications/ZCode.app/Contents/Resources/glm/zcode.cjs \
  --cwd /tmp/zcode-delegate-test/sandbox-repo \
  --mode yolo --json \
  --prompt "只回复一个词：pong。不要做任何其他事。"
```

- 3 秒返回，exit 0，stderr 为空，stdout 为单一 JSON 对象【实测通过】：

```json
{
  "sessionId": "sess_165a0859-e0cc-4f7d-bb41-006419a6bcac",
  "traceId": "6fe1acf4-2326-4939-b155-489e0494b51d",
  "turnId": "turn_bbb705e8-5df6-48df-8677-356ad111e927",
  "response": "pong",
  "usage": { "source": "provider", "modelRequestCount": 1, "inputTokens": 20411,
             "outputTokens": 3, "totalTokens": 20414, "cacheReadTokens": 640, "…": "…" },
  "eventCount": 11,
  "projection": { "status": "idle", "turnCount": 1, "totalTokenCount": 20414, "contextUsed": 20414, "contextWindow": 200000 }
}
```

- 信封要点：`sessionId` 是恢复句柄；`response` 是最终 assistant 文本；`usage` 提供模型请求次数与 token 计量（额度感知输入）；`projection.status`/`contextUsed` 提供会话投影。**信封没有业务成败字段**——与四家 CLI 一致，退出码 0 只代表"Agent 轮次正常结束"，Snow 必须以自身 Validate（复跑测试 + git diff）判定业务成败【实测通过 + 与其他报告横向一致】。

### 3.3 真实编码任务 E2E（E1）与方案文件委派（E7）

- **E1**：`--mode yolo --prompt "<中文长指令：创建 fib.py + test_fib.py，pytest 覆盖，不要 commit>"` → 21 秒，exit 0，stderr 0 字节；仓库内 `fib.py`/`test_fib.py` 落盘，`python3 -m pytest` 复跑 15 passed，git 状态仅两个未跟踪新文件（未越权 commit），`.pytest_cache`/`__pycache__` 被 Agent 主动清理【实测通过】。
- **E7**：方案写入 `plan-file.md`，`--attach /path/plan-file.md --prompt "严格执行附件文件中的方案。"` → Agent 严格按方案创建 `greet.py`/`test_greet.py`，pytest 4 passed，`usage.modelRequestCount=5`【实测通过】。这就是 Snow `delegate submit --workflow code-change --file <方案>` 的直接映射：**方案文件走 `--attach`，指令只说"严格执行附件方案"**。

### 3.4 会话恢复（E3/E6）

- **E3**：新进程 `--resume sess_165a0859-… --prompt "我上一条消息让你回复的那个词是什么？"` → 准确回答 `pong`，证明跨进程上下文完整【实测通过】。
- **E6**：对被 SIGINT 取消的会话（`session.last_outcome='interrupted'`）执行 `--resume` → 回复 `recovered`，exit 0【实测通过】。
- 传截断/不存在的 session id → stderr 单行 `Error: Session not found: sess_…`，exit 1，无 stdout【实测通过 E6 对照】。Snow 恢复前应先从信封或 `db.sqlite` 取完整 id。

### 3.5 原生目标循环 `--target`（E4）

```bash
node …/zcode.cjs --cwd <repo> --mode yolo --json \
  --target "目标：在当前目录创建 goal-proof.txt，内容恰为一行 ok；然后运行 python3 -c \"assert open('goal-proof.txt').read().strip()=='ok'\" 验证通过，才算完成。"
```

- 实测：Agent 创建文件、自行执行断言验证后终止，exit 0，response 中明确报告验证通过，`goal-proof.txt` 内容正确【实测通过】。
- goal 状态落盘 `~/.zcode/cli/db/db.sqlite` 的 `session_target` 表：`status=complete`、`objective` 全文、`tokens_used=63157` 可查【实测通过】。字段还包括 `token_budget`/`time_used_seconds`/`active_run_last_seen_at`，可支撑 Snow 的进度观察与预算控制【代码/二进制静态核实】。
- 状态机【代码/二进制静态核实】：`active` →（每轮结束触发独立 **GoalVerification** 模型核验）→ 未达成则 `goal_iteration` 续跑，达成则 `complete`；另有 `paused`（`/goal` 暂停或 plan 模式互斥："Plan and Goal cannot be active at the same time"）。事件 `goal_state_change`/`goal_continuation_completed`/`goal_continuation_failed` 进 CLI 日志。
- **与其他四家的对比**：ZCode 是继 Antigravity、Claude Code 之后第三个原生支持无头目标循环的产品，且其核验是独立模型调用（非仅靠模型自评标记），可观察性（sqlite 表 + 事件）最好。但模型核验仍不等于工程验收——Snow Validate 依旧是完成契约的最终判据。

### 3.6 取消与中断（E5）

- 对运行中的无头进程分别发 SIGINT、SIGTERM：均 ≤4 秒退出；stderr 单行 `Error: Turn was cancelled. (traceId: …)`；stdout 无 JSON 信封（Snow 不得假设取消时仍有信封）；无 `sleep` 孤儿子进程残留【实测通过】。
- `session.last_outcome` 相应记为 `interrupted`（正常结束为 `completed`），可作为事后状态对账字段【实测通过】。
- 结论：Snow 的 cancelTask = 直接对进程发 SIGTERM 并等待退出 + 以 `last_outcome`/进程存活双确认。无需（也没有）服务端 abort API——执行所有权完全在本地进程，与 OpenCode 的 server 所有权模型不同。

### 3.7 观察通道（E1 抽查）

无头会话的可观察数据全部在 `~/.zcode/cli/` 下，不依赖桌面 GUI：

| 通道 | 内容 | 用途 |
| --- | --- | --- |
| `--json` stdout 信封 | sessionId/response/usage/projection | 主结果通道（成功路径） |
| `~/.zcode/cli/db/db.sqlite` | `session`（last_outcome）、`session_target`（goal 状态）、`turn_usage`/`model_usage`、`permission` | 事后状态对账、goal 观察、用量统计 |
| `~/.zcode/cli/log/zcode-<date>.jsonl` | 结构化事件流（E1 会话 174 条：bootstrap → tool.call.started/completed → …，含 sessionId/traceId） | 执行中进度观察与故障定位 |
| `~/.zcode/v2/coding-plan-cache.json` | 旧套餐权益缓存 | 不用于当前选模可用性判定 |

### 3.8 `app-server` stdio 协议（E9，不采用）

`zcode app-server` 启动 "ZCode Protocol stdio app server"，stdout 立即输出 JSON-RPC 风格消息（`{"method":"startup/storageState","params":{…}}`），说明桌面端与 CLI worker 之间的长驻协议可以复用【实测通过】。但探测中在 stdin 立即关闭的场景出现 `Error: SQLite migration initialization failed for …/db.sqlite`【实测通过】；协议本身无公开文档，方法集需逆向。**结论：一次性 `--prompt` 进程已满足串行委派需求，app-server 列为后续演进方向（并行会话复用、低延迟多轮），首期不采用。**

### 3.9 与桌面 GUI 的边界（对 zcode.md 报告的修正）

- 桌面 GUI 的任务列表/回显（含 Web 远控 `https://zcode.z.ai/remote/v4?sid=…` 桥接，机制详见 [zcode.md](zcode.md) 第 3.4/3.5 节）是**人类在环的展示层**话题；无头委派完全不需要它参与，也不受其焦点/锁屏影响。
- **修正 zcode.md 的两处描述**【实测通过】：
  - zcode.md 称无头执行"执行完毕后会将记录写入 `tasks-index.sqlite`"，实测无头会话**不写入**该表（按 workspace 查询无行）；无头会话数据在 `~/.zcode/cli/db/db.sqlite`；
  - zcode.md 风险清单中"新项目信任弹窗阻塞"仅适用于桌面 GUI 派活路径；无头 CLI `--cwd` 指向全新目录时无信任弹窗、无需预注册（E1 即在全新 /tmp 目录首次调用成功）。
- 无头会话数据在共享的 `db.sqlite` 中，桌面端历史列表是否展示未做可视化确认【未验证+障碍】；可以确定的是它**不会**作为任务出现在 GUI 任务索引（tasks-index.sqlite）中【实测通过】。
- 桌面 App 未运行时无头 CLI 是否可独立工作：机制上为独立 Node 进程 + `~/.zcode` 凭据，预期可独立运行【个人推断】；本次实测全程桌面 App 在运行，未能关闭验证【未验证+障碍：本会话即运行于该 App 内】。Snow 上线前应补一次"退出桌面 App 后无头跑通"的验证。

### 3.10 目录信任复测（0.18.4，独立 HOME / ZCODE_DATA_BASE_DIR）

- 在隔离的 `HOME` / `ZCODE_DATA_BASE_DIR` 环境下复测 ZCode 内置 CLI 0.18.4：无头 `--prompt --mode yolo --json` 在全新 git 与非 git 目录上的 `start`、`--resume` 与 `--continue` 均无目录信任提示，可通过 `--attach` 与 `Read` 访问工作区外的 `task_dir`；未受信任仓库中的 `.zcode/settings.json` 工作区钩子会被跳过而不阻塞执行【实测通过】。

---

## 4. 最小可复现 Demo：方案文件 → 无头执行 → 验收 → 串行下一步

```bash
#!/usr/bin/env bash
# zcode_delegate.sh —— Snow 委派 ZCode 的固定工作流骨架（与 E1/E4/E7 同构）
set -euo pipefail

ZCODE_CJS="/Applications/ZCode.app/Contents/Resources/glm/zcode.cjs"   # Preflight 应动态发现并校验
REPO="$1"            # 目标项目
PLAN_FILE="$2"       # 方案文件（Snow 生成）
ACCEPTANCE="$3"      # 验收条件文本（喂给 --target，与 Validate 双保险）

# 1) 提交：方案文件走 --attach，验收条件走 --target（原生目标循环），结果走 --json
ENVELOPE="$(node "$ZCODE_CJS" \
  --cwd "$REPO" --mode yolo --json \
  --attach "$PLAN_FILE" \
  --target "目标：严格执行附件方案文件中的全部内容，且满足以下验收条件：${ACCEPTANCE}" \
  --prompt "严格执行附件文件中的方案。")"

# 2) 解析信封：sessionId 是后续补报/续接句柄
SESSION_ID="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["sessionId"])' <<<"$ENVELOPE")"
RESPONSE="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["response"])' <<<"$ENVELOPE")"

# 3) 完成契约：信封与退出码不作数，Snow 自己 Validate（示例：复跑 pytest + git diff 核对）
( cd "$REPO" && python3 -m pytest -q )
git -C "$REPO" diff --stat
# Validate 通过 → git commit → 释放项目队列，进入下一方案；失败/未知 → 挂起队列并保留 SESSION_ID 供续接

# 4) 需要续接时（漏报/补报/追加修复）：
# node "$ZCODE_CJS" --cwd "$REPO" --mode yolo --json --resume "$SESSION_ID" --prompt "<补报要求>"
# 5) 需要取消时：对进程发 SIGTERM，等待退出后核对 session.last_outcome == interrupted
```

---

## 5. Snow 稳定委派方案（首期接入设计）

### 5.1 调用契约

- **执行命令**：`node <zcode.cjs> --cwd <project> --mode yolo --json (--attach <plan.md>) (--target "<验收条件>") --prompt "<指令>"`。`--mode yolo` 显式传（虽为默认值，防未来默认漂移——与 Codex 显式 `--sandbox` 同款教训）。
- **进程模型**：一次性进程；Snow Daemon 持有进程句柄，负责超时与 SIGTERM 取消。不依赖桌面 App 存活（上线前补测确认）。
- **结果通道**：stdout `--json` 信封为主；`session.last_outcome` 与 `session_target` 表为对账通道；CLI 日志 JSONL 为观察通道。
- **超时**：CLI 无超时旗标，超时由 Daemon 进程层控制（超时 → SIGTERM → `interrupted` → 可 resume 续跑）。

### 5.2 完成契约（硬规则）

1. exit 0 + JSON 信封存在 = "Agent 轮次结束"，**不是**任务成功；
2. Snow Validate（复跑测试 + `git diff` 核对方案边界）通过 → commit → 释放项目队列；
3. Validate 失败 → 用 `--resume <sessionId>` 续接补报（有限次）；
4. 无信封/exit≠0/进程被杀 → 按错误分类处理（见 5.4），不得释放队列。

### 5.3 串行工作流映射（用户核心场景：多方案自动化串行）

一个项目下 B → 验证 → Git Commit → C 的固定流水线，全部要素已实测齐备：

| 流水线环节 | ZCode 侧机制 | 实测 |
| --- | --- | --- |
| 方案输入 | `--attach plan.md`（Snow 把每个方案写成文件） | E7 ✓ |
| 目标循环防中途停摆 | `--target "<验收条件>"`（原生 GoalState + 独立核验） | E4 ✓ |
| 完成判定 | Snow Validate（信封不作数） | E1 ✓（pytest 复跑） |
| 结果回收 | `--json` 信封 response + git diff | E2 ✓ |
| 串行推进 | Validate 通过 → Snow commit → 下一个方案提交（one-shot 进程天然隔离上下文，方案间零串扰） | E1/E7 ✓ |
| 中断恢复 | `--resume`（含 interrupted 会话）+ `-c` | E3/E6 ✓ |
| 失败止损 | SIGTERM → `interrupted` → 队列挂起待人工/重试 | E5 ✓ |

串行而非并行执行多方案是 Snow 队列层职责；ZCode 侧已验证 3 路并发无竞争（E8），但产品串行策略不变。

### 5.4 Preflight 与错误分类

| 检查/错误 | 探测方式 | 处置 |
| --- | --- | --- |
| CLI 路径存在 | 探测 `<ZCode.app>/Contents/Resources/glm/zcode.cjs`（Linux/Windows 路径按安装形态发现） | 缺失 → 目标不可用 |
| 版本兼容 | `node zcode.cjs doctor` + `version`（当前基线 0.17.1） | 版本漂移 → 挂起并要求复验 |
| 登录态 | 桌面凭据、账号连接及任务独立配置的最小 ping | 失效 → 明确失败，检查桌面登录和 Coding Plan 连接 |
| 套餐与模型 | 实时 Start Plan 权益、当前 Coding Plan 连接及原生模型目录 | 默认免费优先；不可用时用已连接的 Coding Plan；个人供应商不作自动兜底 |
| 会话不存在 | stderr `Session not found` | resume 前从信封/db 取完整 id |
| 未知错误 | stderr 单行 `Error: …` + traceId | 归类 unknown → 挂起队列 |

### 5.5 Adapter 接口草案

```typescript
export interface ZCodeAdapter {
  inspectCapabilities(host: HostContext): Promise<{
    cliPath: string | null;            // zcode.cjs 发现结果
    cliVersion: string | null;         // doctor/version
    loggedIn: boolean;                 // credentials.json + ping 探针
    planStatus: "available" | "not_entitled" | "unknown";
    defaultModel: string | null;       // provider_config.json defaultModelSelection
  }>;

  startTask(input: { planFile?: string; instruction: string; acceptance?: string },
            cwd: string,
            opts: { timeoutMs?: number; resumeSessionId?: string }): Promise<{
    proc: ChildProcess;                // 所有权在 Snow Daemon
    sessionId$: AsyncIterable<string>; // 从 --json 信封解析
  }>;

  observeTask(sessionId: string): AsyncIterable<{ type: string; event: object }>;
  // 实现：tail ~/.zcode/cli/log/zcode-<date>.jsonl 过滤 sessionId + 查 session_target

  getResult(taskId: string): Promise<{
    outcome: "completed" | "interrupted" | "unknown";   // session.last_outcome + 信封
    response: string | null;                            // 信封 response
    usage: { modelRequestCount: number; totalTokens: number } | null;
  }>;

  cancelTask(taskId: string): Promise<boolean>;
  // SIGTERM → 等待退出 → 核对 last_outcome == interrupted

  recoverTask(sessionId: string, prompt: string, cwd: string): Promise<{ proc: ChildProcess }>;
  // --resume <sessionId>（完整 id；截断 id 报 Session not found）
}
```

---

## 6. 跨设备适配结论

> **历史调研快照**：Snow 已移除跨设备配对链路，当前委派仅在本机执行；本节仅保留早先调研记录。

- **主力机执行 + 备用机 SSH 提交**：无头 CLI 不需要 GUI 会话、焦点或屏幕，SSH `BatchMode` 环境预期完全可用【个人推断，机制同四家 CLI】；本次未做真实双机实测（本机已验证全链路，SSH 转发属 Snow 层通用设施）【未验证+障碍】。
- **后台长任务**：one-shot 进程配合 `nohup`/`setsid` 脱离会话即可（与其他报告同款约定：禁用 `ssh -tt`）。
- **桌面 App 存活性**：执行不依赖 GUI 回显链路；Web 远控（`zcode.z.ai` 中继）仅当需要人类在桌面端实时看到任务时启用，属可选增强，不进入无人值守主链路。

## 7. 无人值守风险清单

| 风险项 | 触发场景 | 表现与后果 | 最低成本应对 |
| --- | --- | --- | --- |
| **假完成风险** | 任务内测试失败/工具异常 | exit 0 + 正常信封，业务上未完成 | Snow Validate 硬验收，信封不作数（与其他四家同款硬规则） |
| **CLI 路径/版本漂移** | 桌面 App 升级 | zcode.cjs 被替换，接口行为可能变化 | Preflight 路径发现 + `doctor` 可运行性检查与最小 ping 探针；版本号只作展示 |
| **登录态失效** | Token 过期/异地踢出 | 无头报错退出（形态未实测） | Preflight ping 探针；失效挂起队列 + `zcode login --no-browser` 一次性人工 |
| **额度耗尽/429** | 运行中供应商额度用完 | 例如 MiniMax HTTP 429 / `2056` | 启动前查询实时权益，运行中失败保留任务现场，不自动换供应商重做 |
| **原生模型回退** | 默认模型不可选 | CLI 可退到目录首个可用模型，可能命中非预期供应商 | Snow 使用任务独立账号配置，只允许本任务选择的供应商和模型；见[选模调研](model-selection.md) |
| **无超时旗标** | 任务失控长跑 | 进程不退出 | Daemon 进程层超时 + SIGTERM → interrupted → 可续跑 |
| **goal 无限续跑** | `--target` 条件写得不可满足 | 反复迭代耗额度 | 验收条件必须可执行可判定；`session_target` 的 `token_budget`/`time_used_seconds` 设预算 |
| **桌面 App 未运行场景未验证** | 纯 SSH/无 GUI 主力机 | 机制上独立，未实测 | 上线前补测：退出 App 后无头跑通 |

## 8. 最终建议

1. **纳入 `delegate targets`**：条件支持，作为继 Codex 之后的候选执行端接入；`delegate targets` 输出受限说明：`zcode headless; Start Plan preferred, then connected Coding Plan; no personal fallback`。
2. **首期实现范围**：one-shot `--prompt/--json` + `--attach` + `--resume` + SIGTERM 取消 + Snow Validate 完成契约；`--target` 目标循环与 app-server 长驻协议列为二期增强。
3. **上线前必补验证**：(a) 退出桌面 App 后无头跑通；(b) 登录过期/429 真实报错形态；(c) SSH BatchMode 双机提交。
