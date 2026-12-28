# Codex CLI 被委派执行能力调研报告

- 调研日期:2026-11-15
- 任务书:`proposals/agent-delegation-research/codex.md`(判定标准以任务书为准)
- 实验产物(事件流原始记录)留存于 `/tmp/snow-delegate-research/artifacts/`(`e1-events.jsonl`、`e2-*.log` 等),沙盒仓库:本机 `/tmp/snow-delegate-research/codex-local/`,远端 `target:~/snow-delegate-research/codex/`
- 证据等级标注:【官方文档】= learn.chatgpt.com Codex 官方文档;【实测通过】= 本报告实验实测;【CLI help】= 本机/远端 `--help` 输出;【个人推断】= 由证据推演、未直接复现;【未验证+障碍】= 因明确障碍未能验证

---

## 1. 一句话接入结论

**条件支持**(置信度:高,核心路径全部实测):`codex exec --json` 在已登录状态下可作为无头委派入口,提供机器可读事件流、`-o` 最终消息文件、session 落盘与 `codex exec resume` 恢复,macOS 本机与 SSH 非交互均已跑通真实任务;**阻碍**是任务级失败(如测试不过)时进程退出码仍为 0,Snow 必须解析事件/输出判定成败;且实测 Linux 主机(Ubuntu 内核 6.8,`apparmor_restrict_unprivileged_userns=1`)上 read-only/workspace-write 沙盒全部不可用,只能 `--sandbox danger-full-access`(等于交出全部文件系统与网络边界)或由用户执行系统级 AppArmor 修复。

## 2. 能力矩阵

| 维度 | 判定 | 证据 |
| --- | --- | --- |
| 产品与版本 | 已验证支持 | codex-cli 0.166.0(macOS 本机)/ 0.167.0(Linux 远端)实测;官方文档 learn.chatgpt.com/docs/developer-commands 列 exec 为 Stable【官方文档】【实测通过 E1/E7】 |
| 启动 Agent 任务 | 已验证支持 | `codex exec '<prompt>'` 直接发起真实 Agent 执行(非打开 UI):E1/E2/E4a/E7a 均真实创建文件并运行测试【实测通过 E1/E7a】;内置 `goals` 特性默认为 `stable / true`,提供 `create_goal`/`update_goal` 工具与 `codex_goal_extension` 跨轮续跑机制,但 `/goal` 斜杠命令仅限 TUI(`slash_dispatch.rs`),`codex exec` 不解析 `/goal` 斜杠前缀【实测通过 E9】 |
| 任务输入 | 已验证支持 | 位置参数传 prompt(E1);stdin 管道传多行含特殊字符文本(E2,内容逐字还原正确);`-` 显式 stdin;`-i` 附图;`--output-schema` 约束 JSON 输出【实测通过 E2】【官方文档】 |
| 项目路径 | 已验证支持 | `-C/--cd` 外部指定工作目录(E2:shell cwd 在 /tmp,会话 cwd 落在目标目录);`--worktree` 新建受管 worktree;`--add-dir` 扩展可写目录;`--skip-git-repo-check` 允许非 git 目录【实测通过 E2】【CLI help】 |
| 非交互与授权 | 已验证支持(带条件) | 本机 ChatGPT 登录态下无人值守完成;exec 模式审批策略恒为 `never`(远端 agent 消息自述"当前审批策略为 never",E7a),不会弹审批卡死;SSH 非交互/无 TTY 可用(E7a/B2);条件:Linux 沙盒依赖 bubblewrap+非特权 user namespace,实测主机被 AppArmor 阻断,须 `danger-full-access` 或系统级修复【实测通过 E5 探针/E7a】【官方文档 sandboxing 页】 |
| 状态与结果 | 已验证支持(带关键限制) | 进程退出码 + JSONL 事件(`turn.completed`/`turn.failed`)+ `-o` 最终消息文件 + session rollout 文件四路信号齐全;**关键限制:任务内部失败(测试 exit 1)时 exec 仍退出 0**,成败判定必须解析事件或产物【实测通过 E1/E4a/E4b】 |
| 进程与生命周期 | 已验证支持 | 无原生"异步任务对象",一次 exec 进程即任务;前台阻塞式;后台运行用 `setsid nohup` + 退出码落盘已验证;SIGTERM→退出码 143、SIGINT→退出码 1,均无孤儿进程;父 SSH 断开:非 detach 进程被终止且 rollout 记录 `turn_aborted(reason=interrupted)`,detach 则继续跑完【实测通过 E5/E7b】 |
| 会话与恢复 | 已验证支持 | session 落盘 `~/.codex/sessions/YYYY/MM/DD/rollout-<时间戳>-<session_id>.jsonl`;`codex exec resume <SESSION_ID> [PROMPT]` 续接同一 thread_id 且上下文完整(不点名的上下文指代任务正确命中目标文件);`--last`/`--all` 选项;`codex exec fork` 分叉;注意 resume 不支持 `--sandbox`/`-C`(继承原会话)【实测通过 E6】【CLI help】 |
| 错误与额度 | 部分验证 | 无凭据:exit 1 + JSONL `{"type":"error"}`(401 Unauthorized)重试 5 次后 `turn.failed`,与成功(E1)/任务内失败(E4a)三类可区分【实测通过 E4b】;CLI 用法错误 exit 2(E6 首次误传 `--sandbox`)【实测通过】;额度/429 限流:**未验证(障碍:实验额度预算内未触发限流;机制上应走同一条 error→turn.failed 通道,属【个人推断】)** |
| 安全边界 | 本机已验证支持 / Linux 目标机需交互或受限 | `--sandbox` 三档语义与强制力实测:read-only 全拒写、workspace-write 可写 cwd 与 /tmp 但拒写 $HOME(macOS Seatbelt,`codex sandbox` 离线探针 + 在环探针双重验证);Linux 目标机沙盒不可用(见上);`--dangerously-bypass-approvals-and-sandbox`(`--yolo`)、`--approve-for-me` 语义经 help+官方文档核实;登录凭据文件 `~/.codex/auth.json` 不进日志,session 文件含内部账号 id 字段但无 token【实测通过 E3/E5 探针】【官方文档】【CLI help】 |

## 3. 实验记录

模型调用记账:环境 A(本机)共 5 次真实 turn(E1/E2/E4a/E5 在环探针/E6),环境 B(远端)共 4 次(E7a 沙盒失败一次、E7a 重跑、E7b-plain、E7b-detach),均在上限内;E5a/E5b 取消实验与 E3/E7 多数探针为 0 调用(离线或无模型参与)。

### E1 成功任务(macOS 本机)

- 目的:验证 `codex exec` 无头执行真实代码任务、JSONL 事件流、退出码、session 落盘。
- 环境:macOS 26.4 arm64,codex-cli 0.166.0,ChatGPT 登录态(`codex login status` 退出码 0)。
- 步骤:在 git 沙盒仓库 `/tmp/snow-delegate-research/codex-local/`(含 README.md、`.venv` pytest 9.2.0)执行标准任务。
- 命令(节选):

```bash
cd /tmp/snow-delegate-research/codex-local
codex exec --json --sandbox workspace-write -o /tmp/.../e1-last-message.txt \
  '创建 fib.py,实现 fib(n):迭代实现,fib(0)=0,fib(1)=1。再创建 test_fib.py,包含恰好 2 个断言:fib(10)==55 与 fib(0)==0。然后用 .venv/bin/python -m pytest -q 运行测试,确认全部通过。不要修改 README.md,不要执行 git commit。' \
  >e1-events.jsonl 2>e1-stderr.log
```

- 结果:退出码 **0**;11 行 JSONL,事件类型依次为 `thread.started`(带 `thread_id: 01a1db63-…`)→ `turn.started` → `item.started/item.completed`(item 类型:`agent_message`、`command_execution`(含 `command`/`aggregated_output`/`exit_code`)、`file_change`(含路径与 add/update kind))→ `turn.completed`(含 usage tokens)。**未出现名为 task_started/task_complete 的事件;完成信号是 `turn.completed`**(task_started/task_aborted 只存在于 session rollout 文件的 `event_msg` 记录中)。
- 产物:`fib.py`、`test_fib.py` 创建,Snow 侧复跑 `.venv/bin/python -m pytest -q` → `1 passed`;`git status --porcelain` 仅新增文件,README 未动;`-o` 文件写入最终 agent 消息。
- session 文件:`~/.codex/sessions/2026/11/15/rollout-2026-11-15T02-48-00-01a1db63-46f3-7ee3-b049-25dab4b0f18b.jsonl`,文件名内嵌 session_id 且与 `thread.started.thread_id` 一致;rollout 首条 `session_meta` 记录 `cwd`/`session_id` 等元数据(含内部账号 id 字段,无 token)。
- 注意:stderr 出现 `Reading additional input from stdin...`——非 TTY stdin 下即使给了位置参数,codex 仍会把 stdin 追加为 `<stdin>` 块【CLI help 同文】。Snow 调用时必须显式重定向 stdin。
- 结论:无头委派主链路成立。【实测通过】

### E2 任务输入(macOS 本机)

- 目的:验证 stdin 长文本/特殊字符、`-C/--cd`、纯 stdin 模式。
- 命令:shell cwd 在 `/tmp`,`codex exec --json --sandbox workspace-write -C /tmp/snow-delegate-research/codex-local -o .../e2-last-message.txt`,stdin 为 heredoc 多行文本(含双引号、反引号、`$DOLLAR`、`|竖线|`、单引号、emoji),要求在工作目录创建 `echo-test.txt` 且内容为指定第 2 行原文。
- 结果:退出码 0;`echo-test.txt` 内容逐字为 `SNOW-TEST-TOKEN-42`;新 `thread_id`(01a1db64-…)与 E1 不同;rollout 记录的 cwd 为 `-C` 指定目录;stderr `Reading prompt from stdin...`(纯 stdin 模式)。
- 结论:多行/特殊字符输入可靠;`-C` 生效;每次 exec 均产生独立新会话。【实测通过】

### E3 隔离与沙盒边界(macOS 本机,0 模型调用为主)

- 隔离:E1 与 E2 两个 exec 各自新 thread_id、独立 rollout 文件,互不引用;E6 证明只有显式 `resume` 才能取回上下文(见下)。【实测通过】
- 沙盒强制力(离线探针,`codex sandbox` 子命令直接在 Seatbelt 下执行命令,无模型参与):
  - 默认(等价 read-only):`touch sbx-default-cwd.txt` → `Operation not permitted`,写 /tmp 亦拒。
  - `-c sandbox_mode="workspace-write"`:写 cwd `WROTE_WS_OK`;写 `/tmp/...` 允许(macOS 临时目录惯例);写 `$HOME/sbx-home-test.txt` → `Operation not permitted`。【实测通过】
  - 官方文档确认 workspace-write 为"编辑限于工作区内"的低摩擦默认模式,可用 `sandbox_workspace_write.writable_roots` 扩展【官方文档】。
- 在环验证(read-only + 真实 agent,见 E5 探针):agent 依次尝试 touch / python3 写入 / echo 重定向三种方式,全部 `Operation not permitted`,如实汇报后正常收尾。【实测通过】

### E4 失败与错误区分(macOS 本机)

- E4a 任务内失败(1 次模型调用):指示 agent 创建必失败测试并运行、不得修复。结果:pytest exit 1 清晰呈现在 `command_execution` item 的 `exit_code=1` 与 `aggregated_output`(`1 failed`),最终 agent_message 如实报告;**exec 进程退出码仍为 0,事件流以 `turn.completed` 收尾**。→ "agent 轮次正常结束"与"委派任务成功"必须区分,退出码只反映前者。【实测通过】
- E4b 无凭据模拟(0 模型调用):`env CODEX_HOME=/tmp/snow-delegate-research/empty-codex-home codex exec --json --sandbox read-only 'hi'`。结果:exit **1**;stdout JSONL 出现 5 次 `{"type":"error","message":"Reconnecting... N/5 (unexpected status 401 Unauthorized: Missing bearer or basic authentication in header, url: …, cf-ray: …)"}`(已脱敏),随后终止事件 `{"type":"turn.failed","error":{"message":"unexpected status 401 …"}}`;全程约 30 秒重试。stderr 为连接层 ERROR 日志(不含凭据)。
- 可区分性结论:成功 = exit 0 + `turn.completed`;任务内失败 = exit 0 + `turn.completed` + 工具级 exit_code≠0;鉴权/网络/模型错误 = exit 1 + `turn.failed` + error 消息;CLI 用法错误 = exit 2。四类互斥可判。【实测通过】
- 额度/限流(429)与网络中断恢复行为:未验证(障碍:预算内未触发限流事件;401 走的 error→turn.failed 通道推断同样服务 429,【个人推断】)。

### E5 取消(macOS 本机)

- 5a SIGTERM:后台启动挂起的 codex exec(0 配额构造:provider base_url 指向不可路由地址,不产生模型调用),12 秒后 `kill -TERM`。结果:进程立即退出,`wait` 退出码 **143**(128+15);`pgrep` 无残留子进程;stdout JSONL 止于 `thread.started`/`turn.started`,**无显式中止事件**;session rollout 文件已创建(13 行,止于 user message,无 `turn.completed`)。【实测通过】
- 5b SIGINT:同样构造,直接对 codex PID `kill -INT`。结果:5 秒内退出,退出码 **1**(codex 捕获 SIGINT 走优雅中断路径),无孤儿。【实测通过】
- 真实执行中途的父进程死亡中止标记:见 E7b-1(远端),rollout 内出现 `{"type":"turn_aborted","reason":"interrupted",...}` —— **中止状态的机器可读判定依据在 session rollout,而非 stdout**。【实测通过】
- 说明:为守住 5 次调用预算,本机未单独做"真实模型 turn 中途 SIGTERM";进程清理路径与真实运行相同(同一 exec 二进制),而真实中途中断行为已由 E7b-1 在远端覆盖。

### E6 会话恢复(macOS 本机,1 次模型调用)

- 命令:`codex exec resume 01a1db63-46f3-7ee3-b049-25dab4b0f18b --json -o .../e6-last-message.txt '请在本会话中你最早创建的那个 Python 模块文件的第一行加上注释 "# fib module"…'`。
- 结果:exit 0;`thread.started` 返回**同一个** thread_id;agent 未经点名即正确定位 `fib.py`(file_change: update),添加注释后复跑 pytest;`-o` 文件更新为本次最终消息。
- 关键限制:首次尝试带 `--sandbox workspace-write` 报 `error: unexpected argument '--sandbox' found`(exit 2)——**`codex exec resume` 不接受 `--sandbox`/`-C`,继承原会话的 cwd 与沙盒策略**(E6 实际能写文件证明 workspace-write 被继承)。help 亦无此二参数,支持 `--last`(取最近)、`--all`(跨 cwd)【CLI help】【实测通过】。
- 关联能力:`codex exec fork <SESSION_ID> [PROMPT]` 复制会话为新会话;`codex resume`(交互 TUI picker)不适合无头,恢复一律走 `codex exec resume`。【CLI help】【官方文档】

### E7 SSH 非交互与断线续跑(Linux 远端 target,4 次模型调用)

- E7a 非交互执行:`ssh -o BatchMode=yes target 'cd ~/snow-delegate-research/codex && timeout 600 codex exec --json --sandbox workspace-write -o /tmp/e7-last-message.txt "<标准任务>"'`。BatchMode 免密、无 TTY、非交互 bash 下 codex 正常启动并产生事件流。
  - **第一次运行失败(重要)**:`Failed to write file …/fib.py` + `bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted`;agent 自述"备用工具也因需要审批、当前审批策略为 never 而被拒绝";退出码 0、`turn.completed`(再次印证退出码≠任务成败)。离线探针定位根因:`codex sandbox -- touch x` 同样报 bwrap 错;`sysctl kernel.apparmor_restrict_unprivileged_userns = 1` 且 `unshare --user` 被拒 → Ubuntu AppArmor 限制非特权 user namespace,bwrap 无法建隔离环境。官方文档明示此坑及修复:`apparmor_parser -r` 加载 `bwrap-userns-restrict` profile,或 `sysctl -w kernel.apparmor_restrict_unprivileged_userns=0`(需 sudo)【官方文档】【实测通过】;`--enable use_legacy_landlock` 也报"requires bubblewrap",不可绕过【实测通过】。
  - E7a 重跑(改 `--sandbox danger-full-access`):exit 0,文件创建,`pytest -q` 1 passed,session 落盘 `~/.codex/sessions/2026/11/15/`。远端 `/usr/bin/codex` 0.167.0 事件 schema 与本机 0.166.0 一致。【实测通过】
- E7b-1 父 SSH 连接断开(非 detach):本地 `ssh` 进程被 SIGTERM。结果:远端 codex 进程在断开后数秒内被终止,无孤儿进程、中断点之后无写入(标记文件未创建);**session rollout 保留且最后一条事件为 `turn_aborted`(reason=interrupted,duration 44517ms)**,无 `turn.completed`;`-o` 文件未写出。→ 断线后可凭 rollout 判定"已中断",并可用 `codex exec resume` 续接。【实测通过】
- E7b-2 脱离会话续跑:`ssh target 'setsid nohup sh -c "timeout 600 codex exec … >events.jsonl 2>stderr.log; echo CODEX_EXIT=\$? >>exit.log" …'`,ssh 正常返回即断开。75 秒后重连:任务已完成,`keepalive-b.txt=ok-b`、`/tmp/e7-detach-last.txt="done"`、事件流含 `turn.completed`、`CODEX_EXIT=0` 已落盘。→ 后台提交模式成立:setsid+nohup + 退出码/事件落盘,状态判定不依赖存活连接。【实测通过】
- 非交互环境事实:远端 PATH 含 `/usr/bin/codex` 无需额外注入;GNU timeout 9.4 可用作外层兜底;无图形会话/锁屏依赖(纯 CLI+网络)。

### E8 审批与权限语义(help + 官方文档级)

- `codex exec` 不提供 `--ask-for-approval`/`-a`;审批策略实际为 `never`(远端 agent 消息自述 + 官方文档 exec 为"无人工交互的脚本化运行")。【官方文档】【实测通过】
- `--approve-for-me`(--not-so-yolo):"Route approval requests through automatic review using the workspace-write sandbox";官方文档:自动审批审查 + on-request 审批 + workspace-write 沙盒。适合"想保留沙盒但免人工"的半自动模式。【官方文档】【CLI help】
- `--dangerously-bypass-approvals-and-sandbox`(--yolo):跳过全部确认并不用沙盒,"仅用于外层已有隔离的环境"。【官方文档】【CLI help】
- 官方"full access"预设 = `sandbox_mode="danger-full-access"` + `approval_policy="never"`。【官方文档】
- 用户本机 `~/.codex/config.toml` 已设 `approval_policy="never"`、`sandbox_mode="danger-full-access"`(实测读取)→ **exec 缺省值来自配置文件,不同机器不同,Snow 必须每次显式传 `--sandbox`,不得依赖默认**。【实测通过】
- 关联命令:`codex doctor`(诊断安装/配置/auth 健康)、`codex queue --thread <id> --message <text> --resume`(向既有会话投递消息,实验未跑,【CLI help】级)、`codex features list`(特性开关清单,实测可列)。【CLI help】【实测通过】

### E9 Goal 扩展与 `/goal` 入口边界(features + 二进制核查)

- 目的:确认 `codex` 是否支持 `/goal` 目标循环及其在 `codex exec` 与 TUI/`app-server` 下的边界。
- 证据与结论:
  - `codex features list` 实测:`goals` 特性状态为 `stable`、默认值 `true`。【实测通过】
  - 入口分层(`codex` 二进制符号与内置模板核查):
    1. **TUI 斜杠命令 `/goal [<objective>|clear|edit|pause|resume]`**:位于 `tui/src/chatwidget/slash_dispatch.rs`,仅在交互式 TUI 会话中解析;在 `codex exec` 下直接传入 `/goal ...` 只会被当作普通文本发给模型,不会触发斜杠命令分发。
    2. **底层 `codex_goal_extension`(`ext/goal/src/{tool,extension,runtime,api}.rs`)**:提供模型工具 `create_goal`(参数 `objective`、可选 `token_budget`)与 `update_goal`(状态 `complete` / `blocked` / `paused`),以及 `app-server` 协议的 `ThreadGoalSet` / `ThreadGoalGet` / `ThreadGoalClear`。在持久化线程(要求非 `--ephemeral`,报错提示 `Goal tools require a persistent thread`)且挂载 `GoalExtension` 生命周期钩子(`on_turn_stop` / `on_thread_idle`)时,每轮停止会自动渲染 `goals/continuation.md` 模板(含逐项证据核验的 `Completion audit`、`No-progress check` 与 `token_budget` 计量),直至模型核验通过并调用 `update_goal(status="complete")`(或连续 3 轮同一阻塞条件后标 `blocked`)。【实测通过(二进制核查)】
  - 对 Snow 的含义:`codex exec` 属于单次非交互 runner,不应向 `codex exec` 传 `/goal` 斜杠文本;多轮目标闭环在 `exec` 模式下由 Snow 外层 Validate + `codex exec resume <thread_id>` 驱动(若未来接入 `app-server` 常驻通道,则可直接调用 `ThreadGoalSet` 或在指令中显式要求调用 `create_goal`)。

### E10 目录信任与非 git 续接复测(codex-cli 0.179.0,独立 HOME/CODEX_HOME)

- 实测环境:macOS 上使用隔离的临时 `HOME` / `CODEX_HOME` 验证 `codex-cli 0.179.0`。
- 实测结论:
  - 全新 git 仓库、git worktree 与 `--add-dir` 附加目录在 `codex exec` 下均不触发交互式目录信任提示【实测通过】。
  - 非 git 目录(`--workflow free` 场景)在不带 `--skip-git-repo-check` 时,`codex exec resume` 直接失败并报错 `Not inside a trusted directory and --skip-git-repo-check was not specified.`【实测通过】。
  - 因此 Snow 在 `start` 与 `resume` 两侧统一传入 `--skip-git-repo-check`,且刻意不传 `--trust`(后者会改写用户 `~/.codex/config.toml`,并在显式标记为 untrusted 的项目或旧版本 CLI 上直接失败);若原生会话开始前仍出现目录信任提示或未信任项目错误,Adapter 识别并上报固定的 `workspace_trust_required` 诊断,由 Worker 直接暂停任务并提示核查 `~/.codex/config.toml` 或在工作区运行 `codex` 确认信任。

## 4. 最小可复现 Demo

前置:已安装 codex-cli 且 `codex login status` 退出码 0;沙盒 git 仓库内含 pytest 可用环境。以下脚本可直接运行(macOS/Linux 通用;macOS 无 timeout 用 gtimeout 替代):

```bash
#!/usr/bin/env bash
# snow-codex-demo.sh —— 最小委派 Demo:提交 → 观察 → 判定 → 结果 → 恢复
set -euo pipefail
REPO=/tmp/snow-delegate-research/codex-local   # 任意 git 沙盒仓库
ART=/tmp/snow-codex-demo-out; mkdir -p "$ART"

# 1) startTask:无头提交,显式沙盒、显式 stdin、事件落盘
cd "$REPO"
gtimeout 600 codex exec --json --sandbox workspace-write \
  -o "$ART/last-message.txt" \
  '创建 hello.py,内容为 print("ok");运行 python3 hello.py 确认输出 ok。不要 git commit。' \
  >"$ART/events.jsonl" </dev/null 2>"$ART/stderr.log"
echo "exit=$?"

# 2) observeTask/getResult:从事件流取 session id 与完成信号
THREAD=$(python3 -c "import json;print(json.loads(open('$ART/events.jsonl').readline())['thread_id'])")
grep -q '"type":"turn.completed"' "$ART/events.jsonl" && echo "COMPLETED thread=$THREAD" \
  || grep -q '"type":"turn.failed"' "$ART/events.jsonl" && echo "FAILED"
echo "--- 最终消息 ---"; cat "$ART/last-message.txt"

# 3) recoverTask:基于同一会话续接(可选)
gtimeout 600 codex exec resume "$THREAD" --json '在 hello.py 末尾追加一行 print("again") 并运行确认。' \
  >"$ART/resume-events.jsonl" </dev/null
```

预期输出:`exit=0`;`COMPLETED thread=<uuid>`;`--- 最终消息 ---` 后为 agent 汇报;`hello.py` 存在于仓库。环境限制:① 非交互调用必须 `</dev/null`(否则 codex 把外层 stdin 当输入追加);② macOS 外层超时用 `gtimeout`,Linux 用 `timeout`;③ Linux 主机若出现 `bwrap: loopback: Failed RTM_NEWADDR`,把 `--sandbox workspace-write` 换成 `danger-full-access`(并接受其风险)或先按官方文档修复 AppArmor userns 限制;④ 后台化时外层再包 `setsid nohup sh -c '…; echo EXIT=$? >>exit.log'`。

## 5. Snow Adapter 接口草案

- **进程所有权**:Snow 直接 spawn `codex exec`(前台模式,Snow 持有进程组,SIGTERM 即 cancel);后台模式由 Snow 生成 wrapper(`setsid nohup sh -c 'codex exec …; echo EXIT=$? >> <artdir>/exit.log'`),所有权转移到远端会话,Snow 凭落盘事件/退出码/rollout 判定。两条模式都必须以 `--json` + `-o <file>` 运行。
- **inspectCapabilities**:① `codex --version`(记录版本,flag 兼容性随版本变化);② `codex login status` 退出码(0=已登录);③ 离线沙盒探针 `codex sandbox -- sh -c 'touch <tmp>/probe && rm probe'`:macOS 期望成功,返回 `bwrap: … Operation not permitted` 即该机沙盒不可用 → 能力声明降级为"仅 danger-full-access";④ 读 `config.toml` 的 `sandbox_mode`/`approval_policy` 仅作展示,运行时不依赖默认值。
- **startTask(input, cwd, sessionPolicy)**:
  - 命令模板:`codex exec --json --dangerously-bypass-approvals-and-sandbox --skip-git-repo-check [-C <cwd>] [--add-dir <task-dir>] [-o <artdir>/last-message.txt] [<prompt|->]`,stdin 显式 `</dev/null` 或管道;`-C` 与进程 cwd 二者都设为项目路径以避免歧义。不使用 `--sandbox workspace-write`(会拒写任务产物目录 / IPC / 家目录外路径,与人用全权限不一致),亦不传 `--trust`(避免改写 `config.toml` 或在显式 untrusted 项目上失败)。
  - sessionPolicy=`fresh`(默认)/`resume:<id>`(改用 `codex exec resume <id> --json --skip-git-repo-check [prompt]`,**不可传 `-C`/沙盒旗标**,继承原会话策略)/`fork:<id>`。暂不启用 `--ephemeral`(需要可恢复)与 `--worktree`(Snow 侧已有 git 隔离策略)。原生会话开始前若出现目录信任提示或未信任错误,向 Worker 上报 `workspace_trust_required` 直接暂停。
  - 启动后立即从 stdout 第一行解析 `thread.started.thread_id` 作为 Snow 侧 task 标识,并定位 rollout 文件路径(~/.codex/sessions/YYYY/MM/DD/rollout-*-<thread_id>.jsonl)用于断线恢复。
  - 后台模式额外写 exit.log;Preflight 必须包含登录态检查,失败则阻断提交。
- **observeTask**:前台:流式读 stdout JSONL——`item.started/item.completed` 作进度(`command_execution` 可展示命令与退出码),`turn.completed`=本轮完成,`turn.failed`=执行失败(带 error.message);外层 `gtimeout`/`timeout` 兜底(退出码 124→超时)。后台/断线后:读 rollout 尾部——有 `turn.completed` 且 exit.log=0 → completed;最后事件为 `turn_aborted(reason=interrupted)` 或无 `turn.completed` → interrupted;`event_msg` 中 401/error → auth 阻塞。
- **getResult**:收集 `-o` 文本文件(最终消息)、JSONL 中 `usage`(token 计量,额度感知输入)、`command_execution` 的 exit_code 列表、Snow 侧自行执行的产物校验(git status/diff、测试复跑)。**判定规则:进程 exit 0 + turn.completed 只代表"agent 轮次完成";任务成功必须由 Validate 步骤(复跑测试/检查产物)或解析最终消息确认**,未确认前不得标记 completed、不得放行 B→C 队列。
- **cancelTask**:向前台进程发 SIGTERM(预期 exit 143,秒级退出);确认无孤儿(`pgrep -f 'codex exec'` 仅剩无关进程);随后以 rollout 尾部 `turn_aborted` 落档"已中止"。SIGINT 亦可(exit 1)。cancel 后的写入停止已实测(中断点之后无新文件)。
- **recoverTask**:按 rollout 判定 interrupted → `codex exec resume <thread_id> '继续完成 <原始目标>;先检查当前文件状态再续做'`;新进程产生新 turn,同一 thread_id;若任务改为后台长跑,仍用 setsid wrapper + exit.log。恢复失败(如 thread_id 不存在)报错误并暂停队列。
- **错误映射**:exit 1 + `turn.failed` + "401" → `auth_expired`(阻断队列,待用户重登);exit 1 + `turn.failed` + 4xx/5xx/timeout 字样 → `model_or_network_error`(可重试/可切换目标);exit 2 → `cli_usage_error`(Adapter 自身 bug,上报);exit 124 → `timeout`;rollout `turn_aborted` → `cancelled`;bwrap/RTM_NEWADDR → `sandbox_unavailable`(降级 danger-full-access 需显式授权,或阻断);turn.completed + Validate 失败 → `task_failed`(进 Router 分类)。
- **缺失项**:无服务端任务对象(不能 query 一个"远端任务号",只能查进程/文件);`exec resume` 不支持改沙盒/cwd;额度余量无查询接口(仅 usage 统计);`/goal` 斜杠命令仅限 TUI(`codex exec` 不解析,多轮目标续跑靠 `exec resume` 或 `app-server` 的 `codex_goal_extension`);`codex queue` 投递需 app-server daemon 配合,首轮不依赖。

## 6. 跨设备适配结论

> **历史调研快照**：Snow 已移除跨设备配对链路，当前委派仅在本机执行；本节仅保留早先调研记录。

主力机 Daemon 持有项目与登录态、备用机经 SSH 提交的模式**可行且已实测**(E7a/E7b):SSH 非交互(BatchMode、无 TTY、非交互 shell)可直接跑通完整任务;不需要图形会话、桌面解锁或终端 TTY;`auth.json` 在目标机用户目录即可。约束:① 目标机必须自行完成 `codex login`(交互 TUI,一次性);② 实测 Linux 主机沙盒不可用,远端默认只能 `danger-full-access` —— Snow 应在目标机 Preflight 用离线沙盒探针识别,并要求用户显式授权该模式或先执行官方 AppArmor 修复(需 sudo,不属于 Snow 可静默操作);③ 后台长任务一律走 `setsid nohup + 落盘` 模板,SSH 断开不影响执行,状态靠远端事件文件与 rollout 判定(E7b 双向验证);④ 外层用 GNU timeout 兜底。备用机 SSH 提交与主力机本机提交可共用同一 Adapter 逻辑,仅执行位置(execution host)不同。

## 7. 无人值守风险清单

1. **退出码误导**:exec exit 0 ≠ 任务成功(E4a);必须 Validate 产物后才能标 completed。
2. **Linux 沙盒失效面**:AppArmor 限制下 workspace-write/read-only 直接不可用,唯一可用档是全开放;无人值守 + danger-full-access = agent 可写全家目录、可联网。缓解:Snow 侧容器/专用账号隔离,或请用户一次性修复 AppArmor(官方文档方案)。
3. **登录过期**:401 会重试 5 次(约 30 秒)才 `turn.failed`;Adapter 要识别 401 并把队列挂起,而非当作普通失败重试消耗额度。登录恢复需人工 `codex login`(交互)。
4. **默认值漂移**:`sandbox_mode`/`approval_policy` 取自 config.toml(实测本机为 danger-full-access/never),版本升级也可能改默认;Adapter 永远显式传参。
5. **stdin 歧义**:非 TTY stdin 会被追加为输入(E1/E7 均观察到提示);不显式关闭可能注入意外内容。
6. **断线时 stdout 事件丢失**:E7b-1 中 stdout 随连接截断,完成/中止判定只能靠落盘(tee 到文件)与 rollout;Adapter 不应依赖存活连接读事件。
7. **resume 约束**:不能改沙盒/cwd;跨目录恢复要用 `--all` 找会话;恢复后是新 turn 而非续传同一 turn,时长与额度双份。
8. **额度与限流**:单任务 input tokens 3.4 万~15.3 万(实测区间);429 限流路径未实测(【未验证+障碍】);usage 只在事件里,无余额查询接口。
9. **审批阻塞的两种形态**:exec 下 approval=never,不会"等人";但 read-only 沙盒里写操作直接失败(E5 探针),agent 可能自行换危险路径绕行(实测中 agent 尝试了多种写入方式,均被沙盒拦下)——沙盒必须真实存在,不能只靠提示词约束。
10. **任务完成误判**:agent 汇报文本可能不准确(如 E6 中 pytest 因遗留 broken_test.py 显示 1 failed,agent 文字描述与整体状态需 Snow 复核);以复跑验证为准。
11. **孤儿进程**:正常 SIGTERM/SIGINT 无残留(E5);SIGKILL/断电类硬杀未逐项验证(【未验证+障碍:刻意不测试破坏性硬杀】),建议外层 timeout + Snow 周期性 `pgrep` 巡检。
12. **版本差异**:0.166/0.167 间 flag 已有差异(resume 的参数集、--full-auto 移除等);`inspectCapabilities` 记录版本并对关键 flag 做 `--help` 探测。

## 8. 最终建议

- **纳入 `delegate targets` 可用列表**(条件为:Preflight 通过登录态检查 + 沙盒探针 + 版本记录)。Codex CLI 是本次调研中无头委派成熟度最高的目标之一:事件流、最终消息文件、session 恢复、取消、断线续跑均有实测证据。
- **允许的自动模式**:`codex exec --json --dangerously-bypass-approvals-and-sandbox` + 外层 timeout + 事件落盘;失败/中断后经 Snow 授权的 `exec resume` 续做。委派须与本机人工全权限用法一致,不使用 `workspace-write`。
- **不能自动承诺的行为**:① 不得在未 Validate 产物前标记 completed 或放行 B→C 队列;② 401 鉴权失败必须挂起队列等待用户处理,不得自动重试硬闯;③ 不依赖 `codex queue`/app-server daemon 等实验外能力做核心链路(本轮未实测)。
- 后续补测项(不阻塞接入):429 限流的实际事件形态、SIGKILL 硬杀的孤儿行为、`codex queue` 投递、`--output-schema` 结构化结果约束(Snow 可用它强制 agent 返回 JSON 判定字段)。
