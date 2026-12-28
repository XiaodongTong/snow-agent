# Claude Code CLI 被委派执行能力调研报告

- 调研日期:2026-11-15
- 任务书:`proposals/agent-delegation-research/claude-code.md`（原提案文档已移出仓库）
- 证据等级标注:【官方文档】= 官方文档佐证;【实测通过】= 本报告实验实测;【个人推断】= 由实测/文档推理,未单独验证;【未验证+障碍】= 未能实测并写明障碍。

## 1. 一句话接入结论

**条件支持(可纳入 delegate targets,置信依据为下述实测覆盖面)**:`claude -p` 在本机与 SSH 非 TTY 环境均可真实启动 Agent 并无人值守完成代码任务(E1/R1),取消干净(E5)、断线存活与恢复机制可用(E6/E8/E9);核心条件有三:(a) 任务业务成败**不能**用退出码/`is_error`/`subtype` 判定——故意失败与授权被拒时信封均为 `success`/exit 0(L2/R3),Snow 必须自行验证产物;(b) 实测鉴权来自两机 `~/.claude/settings.json` 的 `env` 块(`ANTHROPIC_AUTH_TOKEN`+`ANTHROPIC_BASE_URL` 第三方中转,后端模型为 glm/MiniMax 系列)而非 Anthropic OAuth 订阅,额度/限流行为未验证;(c) 必须显式传 `--permission-mode bypassPermissions` 并配合工具白名单约束,否则新版本 `-p` 默认拒绝需审批的操作(【官方文档】v2.1.302+ 默认 manual;R3 实测 manual 下确定性拒绝)。

## 2. 调研环境与版本

| 项目 | 环境A(本机,macOS) | 环境B(SSH 主机,target = 108.62.160.181) |
| --- | --- | --- |
| 系统 | macOS 26.4 (25E246) arm64 | Linux x86_64,kernel 6.8.0-124(Ubuntu 系) |
| Claude Code | 2.1.204,`/Users/russell/.local/bin/claude`(native 安装,symlink 到 `~/.local/share/claude/versions/2.1.204`) | 2.1.269,`/usr/bin/claude` |
| OAuth 登录态 | 无(`~/.claude/.credentials.json` 不存在、Keychain 无 `Claude Code-credentials`、`~/.claude.json` 无 oauthAccount) | 无(`~/.claude/.credentials.json` 不存在,`~/.claude.json` 无 oauthAccount) |
| 实际鉴权 | `~/.claude/settings.json` `env` 块:`ANTHROPIC_AUTH_TOKEN` + `ANTHROPIC_BASE_URL`(值未读取,仅确认键存在)【实测通过】 | 同左;另在项目级同路径生效(见 E4 注意事项) |
| init 事件回报 | `apiKeySource: "none"`,model `MiniMax-M3` | `apiKeySource: "none"`,model `glm-5.3-flash[1m]` |
| `permissions.defaultMode` | `bypassPermissions`(user settings) | `bypassPermissions`(user settings) |
| 超时工具 | 无 `timeout`,用 `/opt/homebrew/bin/gtimeout` | GNU `timeout` 9.4 |

- `env` 块注入环境变量是官方设置机制:【官方文档】https://code.claude.com/docs/en/settings ("The `env` block is an ordinary key…values like `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`")。
- `claude auth status` 两机均返回 JSON `{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty", ...}`(无任何令牌值)【实测通过】。该命令可用于 Snow 的能力探测。
- 后端为第三方中转(模型名 glm/MiniMax),非官方订阅直连;这对"订阅使用范围/协议限制"维度的结论有直接影响,见风险清单。

## 3. 能力矩阵(任务书 10 维度)

| # | 维度 | 判定 | 证据 |
| --- | --- | --- | --- |
| 1 | 产品与版本 | **已验证支持**(原生 CLI,native installer,双平台) | E0;[cli-reference](https://code.claude.com/docs/en/cli-reference) |
| 2 | 启动 Agent 任务 | **已验证支持**(`claude -p "<任务>"` 一条命令真实执行写文件+跑命令,非仅打开 UI;且内置 `goalNonInteractive`,支持 `claude -p "/goal <完成条件>"` 触发会话级 Stop Hook 循环自检直至条件达成) | E1、E8/R1、E10 |
| 3 | 任务输入 | **已验证支持**(`-p` 参数与 stdin 管道均可用,特殊字符/多行/中文无损;stdin 上限 10MB 为文档值) | E2;【官方文档】headless |
| 4 | 项目路径 | **已验证支持,受限**(cwd 即工作区与 session 归属;文件写入限定 cwd 内;但 agent 可执行影响环境的命令,如向系统 Python 安装包——cwd 之外的副作用,需 Snow 侧约束) | E1、E3 |
| 5 | 非交互与授权 | **已验证支持,受限**(SSH 无 TTY 可运行;无凭据时明确报错 exit 1;`manual` 模式下无头授权阻塞确定性发生且可机读;`bypassPermissions` 可无人值守放行;登录 MFA/弹窗不适用于当前 env-token 鉴权方式) | E0、E4、E7、E8 |
| 6 | 状态与结果 | **需交互或受限(可工作但业务级需外部验证)**:`json`/`stream-json` 结构完整、含 `session_id`/`usage`/`permission_denials`/`terminal_reason`(E1/E2);但退出码与 `is_error` 不反映任务业务成败(E4/E7),必须 Snow 自验产物 | E1、E2、E4、E7 |
| 7 | 进程与生命周期 | **已验证支持**(SIGTERM → 3 秒内退出、子孙进程零残留、不再写文件;断线/父 shell 退出任务可继续;另有原生 `--bg` 后台会话机制未实测) | E5、E9;【官方文档】headless(SIGTERM→143、Bash 进程树被杀) |
| 8 | 会话与恢复 | **已验证支持**(session id、磁盘 transcript、`--resume <id>` 续接被杀会话复用原 id;`--continue`/`--fork-session`/`--no-session-persistence` 在 help 中确认;无 `claude sessions list` 子命令,会话清单=transcript 目录+交互式 `-r` 选择器) | E6、E5;help 实测 |
| 9 | 错误与额度 | **需交互或受限**:无凭据(明确报错+exit 1)、授权阻塞(`permission_denials`)已实测;额度/限流、模型后端错误**未验证**(障碍见 E4);`system/api_retry` 事件与 `--max-budget-usd`/`--fallback-model` 为文档级能力 | E0、E4;【官方文档】headless |
| 10 | 安全边界 | **已验证支持,受限**(`--allowedTools`/`--disallowed-tools`/`--tools`、`--permission-mode` 六种、`--bare` 最小模式、settings 五级优先级均为 help/文档确认;实测发现"cwd=`$HOME` 时 `~/.claude/settings.json` 被当项目设置读取并注入鉴权 env"的风险点) | E7、E4;【官方文档】settings |

## 4. 实验记录

实验编号 E0–E9。所有真实任务在沙盒 git 仓库执行:本机 `/tmp/snow-delegate-research/claude-local/`,远端 `~/snow-delegate-research/claude/`(均为 init 提交后的空仓库)。真实模型调用次数:本机 3 次(E0 决定性检查 + E1 + E2/E4 合并 + E5),远端 3 次(E0 决定性检查 + R1 + R2 + R3);无凭据模拟调用在鉴权层即失败,不消耗模型调用。

### E0 决定性登录态检查与鉴权来源

- 目的:确认两机能否完成真实模型调用;任务书预期"两机均无登录态"需要被证实或推翻。
- 环境:双机。
- 步骤与命令:
  ```bash
  # 本机
  gtimeout 120 claude -p "reply with exactly OK"
  # 远端
  ssh -o BatchMode=yes target 'timeout 120 claude -p "reply with exactly OK"'
  ```
- 脱敏输出:两机均输出 `OK`,退出码 0。远端额外输出一行告警 `[claude-code:unrecognized_model] {"model":"glm-5.3-flash[1m]","query_source":"generate_session_title"}`(标题生成走了另一个模型,不影响结果)。
- 鉴权来源核查(只看键名,未读取任何值):两机 `~/.claude/settings.json` 均含 `env.ANTHROPIC_AUTH_TOKEN`、`env.ANTHROPIC_BASE_URL` 及 `ANTHROPIC_DEFAULT_*_MODEL` 系列键;无 OAuth 凭据文件。`claude auth status` 返回 `loggedIn:true`。
- 结论:任务书"本机无登录态"对 OAuth 成立,但**不影响可用性**——鉴权由 settings `env` 块的 API 令牌 + 自定义 Base URL 提供,两机配置等价,SSH 场景无额外登录要求。【实测通过】
- 附:`env -i HOME=<隔离目录>` 清空环境后,`claude auth status` 返回 `loggedIn:false`(双机一致)【实测通过】。

### E1 成功任务(本机,沙盒)

- 目的:验证无头模式能否真实完成多文件代码任务,并采集 JSON 最终结果结构、退出码、文件/git 状态、会话 id。
- 环境:环境A,claude 2.1.204,沙盒 `/tmp/snow-delegate-research/claude-local`。
- 命令:
  ```bash
  cd /tmp/snow-delegate-research/claude-local && gtimeout 600 claude -p '创建 fib.py 实现 fib(n)(迭代实现,支持 fib(0)==0)。创建 test_fib.py,恰好包含 2 个断言:fib(10)==55 和 fib(1)==1。然后运行 python3 -m pytest -q 确认全部通过。' --output-format json
  ```
- 脱敏输出(stdout 单行 JSON,关键节选):
  ```json
  {"type":"result","subtype":"success","is_error":false,"api_error_status":null,
   "duration_ms":11204,"num_turns":8,
   "result":"完成,全部通过。…(含代码与测试摘要)…",
   "stop_reason":"end_turn",
   "session_id":"a70e751d-3f13-4c28-845c-6de7895cc760",
   "total_cost_usd":0.2498,"usage":{...},"modelUsage":{...},
   "permission_denials":[],"terminal_reason":"completed"}
  ```
  退出码 0;stderr 为空。
- 文件与 git 状态:`fib.py`、`test_fib.py` 新建(untracked),`__pycache__/`、`.pytest_cache/` 生成;沙盒内 `python3 -m pytest -q` 复验 `1 passed`。
- 会话记录:`~/.claude/projects/-private-tmp-snow-delegate-research-claude-local/a70e751d-….jsonl`,JSONL 行类型 `queue-operation|user|attachment|ai-title|assistant|last-prompt`(macOS 下 `/tmp` 转义为 `-private-tmp-…`)。
- 结论:`claude -p` 一条命令即真实完成"写文件+跑测试"的 Agent 任务;JSON 信封含判定所需全部进程级字段。【实测通过】
- 副作用记录(重要):环境中无 pytest,agent 自行执行 `python3 -m pip install pytest` 装入**系统** Python(`/opt/homebrew/lib/python3.12/site-packages`)并在最终文本中主动说明。文件写入未越出 cwd,但命令副作用可影响系统环境,见 E3 与风险清单。

### E2 任务输入方式与机器可读输出

- 目的:比较 `-p` 参数与 stdin 管道(含特殊字符);验证 `--output-format json` 与 `stream-json --verbose` 的事件结构。
- 环境:环境A。`-p` 参数方式已在 E1 使用;stdin 方式如下。
- 命令:
  ```bash
  cat L2-prompt.txt | gtimeout 600 claude -p --output-format stream-json --verbose > L2-stream.jsonl 2> L2-stderr.txt
  ```
  提示词文件含:`"双引号"'单引号`反引号`$VAR$(cmd)|管道;分号%百分号\t制表` 及中文、转义序列 `\n`。
- 输出结构(实测解析):
  - 事件类型统计:`{'system': 78, 'assistant': 7, 'user': 2, 'result': 1}`。
  - 首事件 `system/init` 字段:`session_id、model、permissionMode、cwd、tools[]、mcp_servers、skills、slash_commands、agents、plugins、apiKeySource、claude_code_version` 等——是天然的能力探测快照。
  - 中间事件:assistant 消息含 `tool_use`,user 消息含 `tool_result`。
  - 末事件 `result`:与 E1 JSON 相同结构。
  - 退出码 0;特殊字符被精确保存到文件(逐字符核对成立)。
- 结论:`-p` 与 stdin 均可用,推荐 Snow 用 stdin 传长方案(避免 shell 转义);`stream-json --verbose` 提供可逐事件观测的机器可读流。【实测通过】
- 文档对照:stdin 上限 10MB;`--include-partial-messages` 提供逐 token 流;`system/api_retry` 事件承载重试信息。【官方文档】https://code.claude.com/docs/en/headless

### E3 cwd 隔离

- 目的:确认任务只写沙盒目录。
- 步骤:E1/E2 均以 `cd <沙盒> && claude -p …` 运行;事后检查:`git status --short` 仅沙盒内新文件;真实仓库 `/Users/russell/workingspace/snow-agent` 无任何变化(本报告即在该仓库仅新增本文件);`~/.claude/projects/` 下只新增沙盒 cwd 转义目录。
- 结论:**文件写入**限定在 cwd 内(cwd 同时决定 session transcript 归属目录);但 agent 可通过命令产生 cwd 外副作用(E1 的系统 pip 安装)。Snow 侧应配合 `--disallowed-tools`/容器/venv 约束,不能只依赖 cwd。【实测通过】
- 相关旗标(help 实测):`--add-dir <dirs…>` 追加可访问目录;`-w/--worktree` 在 git worktree 中开会话;`--setting-sources user,project,local` 可裁剪设置加载。

### E4 失败与错误区分

三个子实验:

1. **任务故意失败**(本机,E2 同一次调用):提示词要求创建 `assert 1 == 2` 的测试并**不许修复**。实测:agent 照做,`test_fail.py` 落盘,pytest 失败;最终信封 `subtype=success、is_error=false、terminal_reason=completed`,退出码 **0**;失败事实只存在于 `result` 文本("pytest 退出码:1")与磁盘文件中。
   → **判定:进程级成功与业务级失败在信封上不可区分,Snow 必须自行运行验证(如 pytest)或用 `--json-schema` 强制结构化结论。**【实测通过】
2. **无凭据**(双机,不消耗模型调用):
   - 本机:`env -i HOME=/tmp/iso-claude PATH=… claude -p "reply with exactly OK"` → `Not logged in · Please run /login`,退出码 **1**。【实测通过】
   - 远端:同一命令在 `~` 下运行却返回 OK——排查发现 ssh 登录 cwd 为 `/home/russell`,`~/.claude/settings.json` 同时被当作**项目级** `.claude/settings.json` 读取并注入鉴权 env(项目级与用户级路径重合);改在无 `.claude` 的 cwd(如 `/tmp/iso-claude`)下运行 → `Not logged in · Please run /login`,退出码 1。【实测通过】
   - 注意事项:这证明"cwd 指向何处"会改变生效的设置(官方五级优先级:managed > CLI `--settings` > 项目 local > 项目 shared > user)。【官方文档】Snow 不应以 `$HOME` 作为任务 cwd。
3. **授权阻塞**(远端 R3,见 E7):`--permission-mode manual` 下 Write 被拒,`permission_denials` 数组有完整记录,但退出码仍 0、`subtype=success`。
   → 同样不能靠退出码判定,需检查 `permission_denials`。【实测通过】

未验证项:**额度/限流触发与恢复、模型后端错误(4xx/5xx)、运行中登录过期**。障碍:真实触发需消耗大量调用或等待不可控事件,超出 3 次/环境预算;替代证据:`system/api_retry` 事件(含 `max_retries/retry_delay_ms/error_status`)、`--fallback-model`、`--max-budget-usd`(print 模式)为官方文档能力,可作为 Adapter 的观测点。【未验证+障碍】【官方文档】

### E5 主动取消(本机)

- 目的:无人值守中途 SIGTERM,验证进程、子进程、文件写入、会话记录的终止状态。
- 环境:环境A。本地第 3 次真实调用。
- 步骤:
  ```bash
  # 1) 后台启动(nohup,stdin 接 /dev/null,输出重定向)
  nohup claude -p '必须用 Bash 工具运行命令 sleep 180…结束后创建 done.txt 内容为 finished' \
    --output-format stream-json --verbose > L3-stream.jsonl 2> L3-stderr.txt < /dev/null &
  # PID=52798;t+50s 观察进程树
  # 2) kill -TERM 52798;t+3s 检查
  ```
- t+50s 状态:`claude`(PID 52798,PPID=1)→ `node`/`zsh` → `sleep 180`;`done.txt` 不存在;stream 已写 77KB,无 result 事件。
- SIGTERM 后 t+3s:claude 进程消失;**全部子孙进程(node/zsh/sleep)零残留**;`done.txt` 未创建;stream 共 344 事件,最后一事件为 `user`(工具调用后),**无 `result` 事件**;session id `f2994e60-…` 从 init 事件取得。
- 结论:SIGTERM 是干净的取消原语——进程树整体终止、写入立即停止;被取消运行的判定特征 = "进程死 + stream 无 result 事件"。文档补充:SIGTERM 退出码 143,进行中的 turn 不记录结果,`CLAUDE_CODE_RESUME_INTERRUPTED_TURN=1` 可让 resume 续跑被中断的 turn。【实测通过】+【官方文档】
- 对照:文档指出 SIGINT/SDK `interrupt()` 是"结束当前 turn"而非终止进程,行为不同,不要混用。【官方文档】

### E6 会话与恢复(远端为主)

- 会话存储(实测):`~/.claude/projects/<cwd 转义>/<session-id>.jsonl`,双机一致;`--no-session-persistence` 可关闭(help 实测存在)。
- `claude sessions list`:**不存在该子命令**(2.1.204/2.1.269 help 均无)。会话清单的实际途径:transcript 目录扫描、交互式 `-r` 选择器(不可脚本化)、后台会话用 `claude agents --json`(2.1.204 返回 `[]`,exit 0,可脚本化)。【实测通过】
- **resume 被杀会话**(远端 R3,真实调用):对 R2 中因断线被"遗弃"(后正常完成)的会话执行:
  ```bash
  claude -p --resume 733c4577-5081-4f00-940e-1441e1c35979 "请创建 r3_blocked.txt…" --permission-mode manual --output-format json
  ```
  结果:exit 0,返回 `session_id` **复用原 id**,`num_turns:2`,新 turn 正常执行(内容为权限拒绝,见 E7)。→ `--resume` 对"提交连接已死亡、进程已退出"的会话可用。【实测通过】
- help 实测补充:`-c/--continue` 续最近会话;`--fork-session` 恢复时生成新 id;`--session-id <uuid>` 可指定新会话 id;文档:`--resume` 也接受 transcript `.jsonl` 绝对路径,可跨项目查找。【官方文档】
- 未验证:远端 2.1.269 的 `claude agents attach/logs/respawn/stop|kill` 后台会话管理实际行为(障碍:需 `claude --bg` 发起真实后台会话,模型调用预算已用尽;`--bg` 与 `-p` 互斥为文档确认)。【未验证+障碍】【官方文档】

### E7 权限模式与工具白名单

- help 实测(双机一致):`--permission-mode` 取值 `acceptEdits|auto|bypassPermissions|manual|dontAsk|plan`;`--dangerously-skip-permissions` = bypassPermissions 别名;`--allowedTools/--disallowedTools`(逗号或空格分隔,支持 `Bash(git *)` 形式);`--tools` 限定内置工具集;`--permission-prompt-tool` 把审批转发给 MCP 工具;`--allow-dangerously-skip-permissions`。两机 user settings 均 `defaultMode: bypassPermissions`。
- **无头授权阻塞实测**(远端 R3,真实调用):`--permission-mode manual` 显式覆盖全局 bypass 后,请求创建文件的 `Write` 调用被权限系统拒绝:
  ```json
  "permission_denials":[{"tool_name":"Write","tool_use_id":"call_2b3b…",
    "tool_input":{"file_path":"…/r3_blocked.txt","content":"hello"}}]
  ```
  模型最终文本如实说明"Write 工具调用被权限系统拒绝…我不会改用 Bash 等其他方式绕过";`r3_blocked.txt` 未创建;退出码 0、`subtype=success`。→ 无头模式下授权不足是**确定性、机读、且模型不会自行绕过**的;同时再次证明信封不反映业务失败。【实测通过】
- 文档要点:无头模式下需审批的操作默认被拒;`dontAsk` 专为 CI(一切需审批即拒);v2.1.302+ 起 `-p` 默认 manual;`--permission-prompts none` 跳过审批宿主,拒绝以 `permission_denied` 系统消息与 `permission_denials` 字段呈现;`permissions.defaultMode` 的 `auto`/`bypassPermissions` 自 v2.1.257 起不再从项目级设置生效(仅 user/managed/CLI)。【官方文档】
- 对 Snow 的含义:无人值守应显式传 `--permission-mode bypassPermissions`(不依赖 settings),并用 `--allowedTools`/`--disallowed-tools` 收紧爆炸半径;需要"只读侦察"任务时用 `plan` 或 `dontAsk`。

### E8 SSH 非交互(远端)

- **成功路径**(远端 R1,真实调用):`ssh -o BatchMode=yes target 'cd ~/snow-delegate-research/claude && timeout 600 claude -p "<标准 fib 任务+先 sleep 40>" --output-format stream-json --verbose > … 2> … < /dev/null'`。无 TTY 下正常运行:exit 0,transcript 完整,文件落盘,最终文本自述 `2 passed`(远端无系统 pytest/无 pip/ensurepip 禁用,agent 自行创建 `/tmp/fib-venv` 虚拟环境安装 pytest 后运行——自适应能力强,同时说明它会在沙盒外创建东西)。【实测通过】
  - 注意:远端中转的 Bash 沙箱**策略性拦截了前台 `sleep 40`**(模型自述"被 Bash 沙箱拦截…没有偷偷绕过"),且未严格遵守"先 sleep 再建文件"的顺序(文件先建)。指令遵循度有限,详见风险清单。
- **断线路径**(远端 R2,真实调用):`ssh -f` 启动长任务(内含 `python3 -c "import time; time.sleep(90)"`),确认运行中后 `kill -9` 本地 ssh 客户端。结果:**远端 claude 进程链完整存活**(bash/timeout/claude PPID 变为 1),任务继续执行并正常完成(`r2_done.txt` 创建,stream 文件出现 `result` 事件 `subtype=success`),只是提交方再也拿不到退出码。【实测通过】
- **pty 对照**(免费,无 claude):`ssh -tt target 'sleep 50'` 后杀本地客户端 → 远端 `sleep 50` 立即消失(HUP 送达);无 pty 的命令模式则存活。→ 断线存活取决于**有无 pty**:命令模式(无 pty)+ 输出重定向 = 断线耐受;`ssh -tt` 交互模式 = 断线即死。【实测通过】
- **无凭据复现**:见 E4(远端 `Not logged in`、exit 1,与本地一致)。【实测通过】
- 结论:SSH 非交互提交完全可行;Snow 应统一用 `ssh -o BatchMode=yes target 'cd <dir> && timeout <n> claude -p … > out 2> err < /dev/null'`,禁用 `-tt`。

### E9 进程分离与后台运行

- 本机(E5 同型):`nohup claude -p … &` 后,发起命令的 shell 立即退出,claude 进程 PPID=1 继续运行,跨多次独立 shell 调用存活,最终被 SIGTERM 前始终推进任务。【实测通过】
- 远端(E8/R2):提交连接死亡后任务继续直至完成。【实测通过】
- 原生后台机制(结构级):`claude --bg/--background` 启动后台 agent 并立即返回,由 `claude agents` 管理;2.1.269 有 `attach/logs <id>/respawn/stop|kill <id>/rm <id>` 与 `--json`(脚本化枚举);`--bg` 不能与 `-p` 同用。【官方文档】+help 实测;实际行为【未验证+障碍:预算用尽】。
- 判定:Snow 可以不依赖 `--bg`,用自身进程管理(setsid/_start_new_session + 输出重定向 + SIGTERM)覆盖全部生命周期;`--bg`+`claude agents` 可作为 2.1.257+ 上的增强路径,启用前需单独标定。

### E10 无头 `/goal` 目标循环能力核查(二进制与 `system/init` 核查)

- 目的:确认 `claude -p` 无头模式下能否使用 `/goal` 实现持续迭代直至条件达成。
- 证据与机制:
  - `system/init` 事件实测(E2 `L2-stream.jsonl`):`slash_commands` 清单包含内置 `"goal"`。【实测通过】
  - 非交互专用注册(`claude` 内置 bundle 核查):除交互式 `local-jsx` 版 `/goal` 外,专门注册了 `goalNonInteractive`(`type: "local"`, `name: "goal"`, `supportsNonInteractive: true`, `isEnabled: () => !isInteractive || workspace === "remote"`),且在 `-p` 非交互模式下自动跳过交互式的 `trust_gate` 弹窗检查。【实测通过(二进制核查)】
  - 执行机制:传入 `claude -p "/goal <condition>"` 时,向当前会话 `sessionHooksRegistry` 注册一条 `Stop` 类型的 prompt hook(`{type: "prompt", prompt: <condition>}`),并把任务指令重写为要求模型立即朝 `<condition>` 推进;每次模型准备结束响应时,Stop hook 会校验 `<condition>` 是否成立,未成立则阻止停止并继续下一轮,成立后自动移除 hook。【实测通过(二进制核查)】
  - 硬约束:① `<condition>` 长度上限硬编码为 **4000 字符**(`Goal condition is limited to 4000 characters`),长方案不可直接塞入 `/goal` 参数,须落盘为文件后以 `/goal 完成 <方案文件路径> 的要求并通过 pytest` 触发;② 禁止传 `--disable-slash-commands`,且 settings 中不得开启 `disableAllHooks` 或 `allowManagedHooksOnly`(否则报 `/goal can't run while hooks are restricted`)。【实测通过(二进制核查)】
- 结论:`claude -p "/goal <条件>"` 可作为单次委派进程内的自驱动闭环增强,但 Stop hook 仍属模型自评,不能替代 Snow 侧的 Validate 产物核验。

### E11 目录信任复测(2.1.204,独立 HOME/CLAUDE_CONFIG_DIR)

- 在隔离的 `HOME` / `CLAUDE_CONFIG_DIR` 环境下复测 Claude Code 2.1.204:
  - 全新 git 与非 git 目录上的 `claude -p`(含 `start` 与 `--resume`)均自动跳过工作区信任对话框,无需交互确认【实测通过】。
  - 在 `--permission-mode bypassPermissions` 下可直接访问工作区外的 `task_dir`,无需传 `--add-dir`【实测通过】。
  - 未受信任仓库包含 `.claude/settings.json` 时,仅在 stderr 输出非阻塞告警(`this workspace has not been trusted`),任务继续正常执行;该告警不得判定为目录信任失败【实测通过】。

## 5. 最小可复现 Demo

macOS/Linux 通用(差异处已注释)。假定 `claude` 已在 PATH 且已配置鉴权。

```bash
#!/usr/bin/env bash
set -euo pipefail
SB=/tmp/snow-delegate-demo
rm -rf "$SB" && mkdir -p "$SB" && cd "$SB"
git init -q && git -c user.email=demo@invalid -c user.name=demo commit -qm init --allow-empty

PROMPT='创建 fib.py 实现 fib(n)。创建 test_fib.py 含断言 fib(10)==55 与 fib(1)==1。运行 python3 -m pytest -q 确认通过。'

# 无头提交:显式权限模式 + json 信封(远端把 claude 换成 ssh target 'cd … && timeout 600 claude …')
claude -p "$PROMPT" --output-format json --permission-mode bypassPermissions > result.json
# CLI 退出码只说明进程级结果:
echo "cli_exit=$?"

python3 - <<'PY'
import json
d = json.load(open("result.json"))
assert d["type"] == "result"
print("session_id :", d["session_id"])
print("num_turns  :", d["num_turns"])
print("terminal   :", d.get("terminal_reason"), "| is_error:", d["is_error"])
print("denials    :", d["permission_denials"])   # 非空 => 授权阻塞,队列必须暂停
print("text       :", (d["result"] or "")[:120])
PY

# 业务成败必须 Snow 自验(信封不可信):
python3 -m pytest -q          # 期望:1 passed
git status --short            # 期望:?? fib.py ?? test_fib.py(及缓存目录)
```

预期输出:`session_id` 为 UUID;`terminal_reason: completed`;`denials: []`;pytest 通过;git 显示两个新文件。取消 Demo:运行中另开终端 `pkill -TERM -f "claude -p 创建 fib.py"` → 进程 3 秒内消失、无残留子进程、stream 无 result 事件。恢复 Demo:`claude -p --resume <session_id> "在 test_fib.py 追加断言 fib(0)==0 并重跑 pytest" --permission-mode bypassPermissions --output-format json`。环境限制:需要预先存在可用的鉴权配置(settings env 或 OAuth);远端 Linux 需将 `gtimeout` 换成 `timeout`;远端中转的 Bash 沙箱可能拦截前台 `sleep`。

## 6. Snow Adapter 接口草案(agent: claude-code)

进程所有权:Snow Daemon 用 `start_new_session=True`(POSIX setsid)spawn claude,持有进程组;记录 argv(不含任何令牌)、cwd、启动时间、stream 文件路径;日志不落任何凭据。

### inspectCapabilities() → capabilities

| 检查 | 命令 | 判定 |
| --- | --- | --- |
| 可执行与版本 | `claude --version` | 解析 `2.1.x`;低于 2.1.257 提示功能差异 |
| 鉴权 | `claude auth status` | JSON `loggedIn==true`,否则 `AUTH_REQUIRED` 阻断 |
| 会话持久化目录 | `~/.claude/projects/` 存在且可写 | transcript 恢复可用 |
| 后台会话(可选) | `claude agents --json` | exit 0 即可脚本化(2.1.204 已支持) |
| 权限基线 | 读 user settings `permissions.defaultMode` + help 旗标存在性 | 决定 startTask 是否必须显式传模式 |

init 事件(`stream-json` 首行)提供运行时能力快照(model/tools/mcp/skills),可作为任务级二次确认。

### startTask(input, cwd, sessionPolicy) → task

- argv:`claude -p --output-format stream-json --verbose --permission-mode bypassPermissions [--allowedTools …] [--disallowed-tools …] [--max-turns N] [--max-budget-usd X] [--json-schema <schema>]`。
- 输入传递:方案文本一律走 **stdin**(避免 shell 转义与长度限制);`cwd` = 项目目录(**禁止 `$HOME`**,防项目级 settings 注入)。若启用 `/goal` 自驱动循环,可将输入构造为 `/goal <简短验收条件 + 落盘方案文件路径>`(条件文本须 ≤ 4000 字符,此时不可传 `--disable-slash-commands` 或 `--bare`,且必须配 `--max-turns` / `--max-budget-usd` 与外层 `timeout` 防无限续跑)。
- sessionPolicy:`fresh`(默认)/ `resume <sid>`(`--resume`)/ `continue`(`-c`)/ `fork`(`--resume --fork-session`)/ `ephemeral`(`--no-session-persistence`)。
- 环境加固(建议):`--setting-sources user` 或在受控目录运行,防止项目级 `.claude/settings.json` 意外注入;必要时 `--strict-mcp-config` + `--bare`。
- 启动后读 stream 首个 `system/init` → 记录 `session_id`、`model`;超时未出现 init → `LAUNCH_FAILED`。

### observeTask(task) → status

1. 进程级:`kill -0` 探活 + 退出码回收(waitpid)。
2. 流级:tail stream 文件——`result` 事件出现即终态;`system/api_retry` 连续出现 → `MODEL_DEGRADED`(限流信号,文档字段:`error_status/retry_delay_ms`)。
3. 产物级:`result` 后 Snow 自行运行验证命令(如 pytest)、`git status`/`git diff`。
4. 状态机:`running → (completed | failed | authorization_blocked | interrupted | cancelled)`;**`subtype==success` ≠ completed**,必须产物验证通过才置 `completed` 并允许队列放行 B→C。

### getResult(task)

来源:stream `result` 事件(`result` 文本、`session_id`、`usage`、`total_cost_usd`、`permission_denials`、`api_error_status`、`modelUsage`)+ Snow 自验输出 + `git status`。`--json-schema` 可让 agent 直接产出 `structured_output` 字段(文档级,未实测)供机器读取任务自评。

### cancelTask(task)

向**进程组**发 SIGTERM(实测 3 秒内退出、子孙零残留、写入停止;文档退出码 143);5 秒未退再 SIGKILL 进程组兜底。后台 `--bg` 会话用 `claude agents stop|kill <id>`(未实测)。取消后 stream 必无 result 事件——以此与"自行退出"区分。

### recoverTask(task)

Daemon 重启/断线后:stream 文件无 `result` 且 transcript 存在 → 以 `--resume <session_id>`(或 transcript 路径)重建任务,继续 observe;文档支持 `CLAUDE_CODE_RESUME_INTERRUPTED_TURN=1` 让 resume 续跑被 SIGTERM 打断的 turn(未实测)。SSH 场景:重连后按同一 cwd 找 transcript;**提交方退出码不可恢复**,一切以 stream/transcript/产物为准。

### 错误映射

| 观测 | 分类 | 队列动作 |
| --- | --- | --- |
| `claude --version` 失败 / ENOENT | AGENT_MISSING | 目标下线 |
| `Not logged in · Please run /login`,exit 1 | AUTH_REQUIRED | 阻断,提示用户处理凭据 |
| 无 init 事件且进程退出 | LAUNCH_FAILED | 重试一次后阻断 |
| `permission_denials` 非空 | AUTHORIZATION_BLOCKED | 暂停项目队列(任务书要求) |
| result 出现但自验失败 | TASK_FAILED | 进 Router 失败分类 |
| `api_retry` 密集/`api_error_status` 非空 | MODEL_DEGRADED/MODEL_ERROR | 退避;`--fallback-model` 可选 |
| 进程死 + 无 result | INTERRUPTED | recoverTask |
| 超过 `--max-turns`/`--max-budget-usd` | RESOURCE_LIMIT | 按 result subtype 判定(具体枚举值需在目标版本标定) |

### 缺失项(如实)

无原生"任务 id → 状态查询"接口(除 `--bg` 的 `claude agents --json`);无官方完成事件 webhook,完成只能靠 stream result/轮询;额度余量无查询接口;`--max-budget-usd` 在中转计费下的口径未验证。

## 7. 跨设备适配结论(主力机 Daemon + 备用机 SSH 提交)

> **历史调研快照**：Snow 已移除跨设备配对链路，当前委派仅在本机执行；本节仅保留早先调研记录。

**可行,已实测**(R1–R3 全部经 `ssh -o BatchMode=yes` 完成于备用机发起、主力机执行)。条件与要点:

- 不需要图形登录会话、不需要 TTY、不需要额外守护进程;唯一前提是主力机上 claude 已配置可用鉴权(当前为 settings env 中转令牌)且备用机免密 SSH 可达。
- 提交模板:`ssh -o BatchMode=yes target 'cd <project> && timeout <seconds> claude -p --output-format stream-json --verbose --permission-mode bypassPermissions > <taskdir>/stream.jsonl 2> <taskdir>/stderr.txt < /dev/null'`;**禁止 `-tt`**(pty 会使断线变成 HUP 杀进程,E8 对照实验);`--bg` 与 `-p` 互斥,SSH 后台建议由 Snow 自己管理 detached 进程或用 `ssh -f`。
- 断线语义:无 pty 时连接死亡任务照常完成(R2 实测),提交方丢失退出码 → Snow 的任务状态必须落在**主力机磁盘**(stream/transcript/产物),备用机只是触发器。
- 版本对齐:主力机 2.1.269 与备用机不必同版本,但 Snow 的旗标集应以主力机版本 help 为准做 Preflight;v2.1.302+ 的 `-p` 默认 manual 行为变化必须纳入版本检查。【官方文档】
- 本机与远端实测各有一次中转路由差异(模型名 MiniMax vs glm),同一配置两机行为一致性问题不大,但额度统计与限流策略归中转服务所有,Snow 无法从 CLI 读取余额。

## 8. 无人值守风险清单

| # | 风险 | 实测/文档依据 | 最低成本缓解 |
| --- | --- | --- | --- |
| 1 | **完成误判**:`subtype=success`+exit 0 同时覆盖"真完成""任务失败""授权被拒" | E2、R3【实测通过】 | result 后强制自验(pytest/build);`--json-schema` 强制结构化结论;`permission_denials` 非空即暂停队列 |
| 2 | **后端非官方订阅**:中转令牌,模型名漂移(MiniMax/glm),限流与额度策略不透明;`generate_session_title`/`sdk` 等旁路调用走不同模型 | E0、init 事件【实测通过】 | 启动时 `claude auth status` + init 事件记录 model;`--max-turns`/`--max-budget-usd` 设上限;限流依赖 `api_retry` 事件退避 |
| 3 | **指令遵循度有限**:不按顺序执行、在沙盒外建 venv/装系统包 | E1(pip 进系统 Python)、R1(顺序不符) | 容器/venv 隔离执行;`--disallowed-tools` 禁危险命令;产物以文件系统为准而非自述 |
| 4 | **远端中转 Bash 沙箱有未知策略**:前台 `sleep` 被拦截 | R1【实测通过】 | 任务书避免依赖 sleep/等待类指令;超时由外层 `timeout` 控制 |
| 5 | **cwd 选择改变鉴权/设置**:cwd=`$HOME` 时 `~/.claude/settings.json` 被当项目设置读取(env 注入) | E4【实测通过】 | Preflight 校验 cwd 非 `$HOME` 且无意外 `.claude/settings.json`;或 `--setting-sources`/`--bare` |
| 6 | **登录/令牌过期**:启动期明确报错可检测;运行中过期行为未验证 | E0/E4【实测通过】;mid-run【未验证+障碍】 | init 事件为鉴权通过的确认点;运行中失败归 INTERRUPTED→recover |
| 7 | **挂起风险**:后台工作使 `-p` 最长空闲等待 10 分钟(可调) | 【官方文档】 | 外层 `timeout`;stream 心跳超时检测 |
| 8 | **取消语义混淆**:SIGTERM=终止进程(143),SIGINT=仅结束当前 turn | 【官方文档】+E5 | Adapter 只用 SIGTERM(进程组) |
| 9 | **版本漂移**:2.1.302+ `-p` 默认 manual;2.1.257 起 defaultMode 项目级失效;agents 子命令集只在较新版本 | 【官方文档】+help 实测 | Preflight 固定/检查版本;旗标存在性探测 |
| 10 | **stdin/转义**:`-p` 参数长文本受 shell 转义影响 | E2【实测通过】 | 统一 stdin;`--output-format json` 必配文件重定向 |
| 11 | 会话记录含完整任务对话明文(含代码)于 `~/.claude/projects/` | E1/E6【实测通过】 | 敏感项目评估磁盘合规;`--no-session-persistence` 牺牲恢复能力换隐私 |

## 9. 最终建议

1. **纳入 `delegate targets` 可用列表**(标注 `claude-code`,条件支持):启动、无头执行、机器可读结果、取消、恢复、SSH 委派均有实测证据;阻碍项均有可落地缓解。
2. **启用前置条件(Preflight)**:`claude auth status` loggedIn;`--permission-mode`/`--allowedTools` 旗标存在;版本只作展示、不设基线;cwd 非 `$HOME`;外层 `timeout` 存在。
3. **半自动模式边界**:
   - 允许(无人值守):在沙盒/受信任项目以 `--permission-mode bypassPermissions` + `--allowedTools`/`--disallowed-tools` 白名单执行 coding 工作流;`--max-turns`、`--max-budget-usd` 硬上限;结果 = stream result 事件 + Snow 自验双确认后才置 completed。
   - 禁止(不得自动承诺):仅凭退出码/`is_error`/`subtype` 判定任务完成并放行 B→C 队列;以 `$HOME` 为 cwd;在未验证额度行为的当前中转后端上做无限重试或并行大任务;使用 `--dangerously-skip-permissions` 而不配工具白名单;依赖 `sleep`/时序类指令。
   - 待补验证后再启用:额度/限流真实行为、`--bg`+`claude agents` 全生命周期、`CLAUDE_CODE_RESUME_INTERRUPTED_TURN=1`、`--json-schema` 结构化输出(各需 1–2 次真实调用即可补齐)。

## 附:本报告产出物与未动文件声明

- 实验沙盒:本机 `/tmp/snow-delegate-research/claude-local/`(E1–E5 产物与 stream 文件保留于 `/tmp/snow-delegate-research/`),远端 `~/snow-delegate-research/claude/`(R1–R3 产物与 `r1/r2/r3` 输出文件保留)。
- 真实模型调用计数:本机 3 次任务实验(E0 检查另计),远端 3 次(E0 检查另计),符合预算;无凭据模拟调用在鉴权层失败,未消耗模型调用。
- 本报告未修改 `/Users/russell/workingspace/snow-agent` 下任何其他文件,未执行 git commit。
