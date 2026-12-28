# OpenCode CLI 被委派执行能力调研报告

- 研究对象:OpenCode CLI(opencode.ai,sst/opencode)
- 任务书:`proposals/agent-delegation-research/opencode.md`（原提案文档已移出仓库）
- 调研日期:2026-11-15(1.18.x);2026-12-14 在 2.5.1 上复测(E10),与 Snow 现行实现相关的结论以 E10 为准
- 报告人:外部 Agent 委派能力调研员(Snow Agent 委派)
- 证据等级标注:【官方文档】=官方文档/官方 CLI help;【实测通过】=本调研真实执行并记录;【社区方案】=社区经验,未实测;【个人推断】=由已有证据推演;【未验证+障碍】=未能执行,写明原因。

---

## 1. 一句话接入结论

**条件支持(置信度:高,核心路径全部实测)**:OpenCode 1.18.x 的 `opencode run`(CLI 模式)与 `opencode serve` + HTTP API(服务模式)都可在无人值守下真实启动 Agent、拿到 sessionID、事件流与结果文本,取消、断线恢复、SSH 非交互均已实测通过;2.5.1 上启动参数、NDJSON 事件流与 `-s` 续接不变(E10)。阻碍在于三点必须由 Snow 侧条件化处理——(1) CLI 退出码只代表"对话轮完成"不代表任务成功,完成判定必须由 Snow 产物校验(测试/git);(2) 无 `-m` 时默认模型自动选择且无凭据时会匿名兜底免费模型,必须显式传模型;(3) `permission: ask` 在非交互下自动拒绝工具调用(不挂起、不提示),无人值守必须预配 allow 白名单或 `--auto`,且 `opencode serve` 默认无认证需设 `OPENCODE_SERVER_PASSWORD`。满足以上条件后可升级为正式无人值守执行端。

---

## 2. 能力矩阵

| 维度 | 判定 | 证据 |
| --- | --- | --- |
| 产品与版本 | 已验证支持 | 官方仓库 sst/opencode、opencode.ai/docs;实测环境:macOS 26.4 arm64 + opencode 1.18.31(`~/.opencode/bin/opencode`)、Ubuntu 24.04.4 x86_64 + opencode 1.18.23(`/usr/bin/opencode`);单二进制安装脚本/`opencode upgrade`(E0) |
| 启动 Agent 任务 | 已验证支持 | `opencode run` 真实发起 Agent 并产生文件改动,非仅打开 UI(E1/R1);服务模式 `POST /session` + `/prompt_async` 同样真实执行(R2);无内置 `/goal` 目标循环命令或 Stop Hook 机制(E9) |
| 任务输入 | 已验证支持 | 位置参数、stdin 多行+特殊字符、`-f/--file` 附件、HTTP `prompt`/`prompt_async`;`--format json` 机器可读事件流(E2) |
| 项目路径 | 已验证支持 | `cd` 到项目目录运行即工作区边界,session 按 project(由 git 仓库派生 projectID)隔离;`--dir` 参数与 TUI 位置参数可指定项目(E1/E3);`--attach` 远端路径(E2 未实测,见【未验证+障碍】) |
| 非交互与授权 | 已验证支持(受限) | SSH BatchMode 无 TTY 完整跑通(R1);本机登录态直接复用(`auth list` 双机各 3 provider);`permission: ask` 非交互下 auto-reject,不挂起(E8);`--auto` 与 allow 配置可无人值守(E1 隐证 + help 文本);MFA/弹窗不存在(纯 CLI+API key/订阅 token,无系统弹窗,E1/E8 佐证) |
| 状态与结果 | 已验证支持(受限) | CLI:`--format json` NDJSON 事件(step_start/tool_use/step_finish/text)+ sessionID(E1);服务:`GET /session/status`(busy/idle)、`GET /session/{id}/message`、`GET /event` SSE(R2);退出码仅代表轮完成,任务成败必须产物校验(E4/E8 推断+实测) |
| 进程与生命周期 | 已验证支持 | 执行所有权在 server:attach 客户端被杀任务继续;`POST /session/{id}/abort` 真正停止写入(E5);plain run 单进程内嵌 server,进程退出即结束(E1);serve 前台常驻、SIGTERM 干净退出(E6) |
| 会话与恢复 | 已验证支持 | session 持久化(opencode.db + storage/),serve 重启后全部恢复可查(E6);`-c`/`-s` 续接实测(E3);`export`/`import` JSON 可搬运(E1);SSH 断线后任务继续且状态可查(R2/R3) |
| 错误与额度 | 需交互或受限 | 无效 session → 明确 "Session not found" EXIT=1;无效模型与 provider 鉴权失败 → 同一笼统 `UnknownError`,stderr 层不可区分(E4);无凭据不报错——匿名兜底 `opencode/big-pickle` 免费模型(E4),必须显式 `-m` 防错配;`opencode stats` 有 token/cost 汇总(E9);per-provider 余额查询未发现【未验证+障碍:CLI/API 均未暴露额度端点】 |
| 安全边界 | 需交互或受限 | permission 规则(allow/ask/deny,项目级覆盖全局)实测生效(E8);serve 无密码时明确警告且默认绑 127.0.0.1(E6);日志不泄漏 prompt 正文(E4 日志抽查);V2 权限文档明确"非交互客户端必须自行处理审批"【官方文档】 |

---

## 3. 实验记录

### E0 环境与登录态核实

- 目的:确认双机版本、登录 provider、默认配置(全部脱敏,不读 token 内容)。
- 环境:A=本机 macOS 26.4 (Build 25E246) arm64;B=SSH `target`(108.62.160.181)Ubuntu 24.04.4 x86_64。
- 命令与脱敏输出:

```text
opencode --version          → 1.18.31(A)/ 1.18.23(B)
opencode auth list          → A:3 credentials(MiniMax Token Plan / SenseNova (China) / OpenCode Go,均 api 类型)
                              B:3 credentials(OpenCode Go / Zhipu AI Coding Plan / crzidea,均 api 类型)
opencode debug paths        → data=~/.local/share/opencode(config=~/.config/opencode)
~/.config/opencode/opencode.json(A)→ {"permission":"allow","provider":{glm,minimax,sensenova},"mcp":{MiniMax MCP enabled}}(apiKey 已脱敏,未输出)
~/.config/opencode/opencode.jsonc(B)→ {"permission":"allow","provider":{crzidea:gpt-6-astra,gpt-5.6-*}}(apiKey 已脱敏,未输出)
opencode session list(在无 session 的仓库)→ 空输出,exit 0(证明 session 列表按当前 project 过滤)
```

- 结论:双机均已有登录态,无需登录流程;用户全局配置都是 `permission: "allow"`,这本身是无人值守友好的前提,但也意味着"默认就能全权执行 shell"。【实测通过】

### E1 成功任务(本机,CLI 模式)

- 目的:验证无头启动、产物、session ID、退出码、进程形态;同时验证"无 `-m` 的默认模型行为"。
- 环境:A 本机,沙盒 `/tmp/snow-delegate-research/opencode-local/`(git 仓库,初始 commit `454b1c3`),本机 `python3` 自带 pytest 9.2.0。
- 步骤:任务文本(含换行、单双引号、反斜杠、`\t` 等特殊字符)经 **stdin** 传入:

```bash
cd /tmp/snow-delegate-research/opencode-local
printf '%s' "$(cat task-standard.txt)" | gtimeout 600 opencode run --format json
```

- 关键脱敏输出:

```text
EXIT=0
事件流(NDJSON):step_start ×9 / tool_use ×8 / step_finish ×9 / text ×1
  → {"type":"tool_use","sessionID":"ses_e249...","part":{"type":"tool","tool":"bash","state":{"status":"completed","input":{"command":"ls -la && python3 --version && python3 -m pytest --version"},...}}}
最终 text:"已完成,只新增两个文件……python3 -m pytest -q 结果:4 passed"
sessionID:ses_e249babfcffeeLwiOQ8hfyj52Z(每个事件都携带,无需解析最后一行)
自动选择的模型:minimax-cn-coding-plan / MiniMax-M3(export 会话 JSON 查得;config 未指定默认模型)
```

- 文件与 git:`fib.py`、`test_fib.py` 新增,`python3 -m pytest -q` → `4 passed`;`git status` 仅 untracked(遵守"不要 git commit"指令);`__pycache__/` 由 pytest 生成。
- 进程:运行期间仅一个 `opencode run` 进程(内嵌 server),结束后无残留进程。
- 结论:`opencode run` 是真实 Agent 执行入口;stdin 多行特殊字符输入可靠;`--format json` 是稳定机器可读流;sessionID 可从任一事件直接取。**无 `-m` 时会自动选默认模型**(本机选出 auth 里的 MiniMax 订阅模型),行为可用但不可预测,Snow 应显式 `-m`。【实测通过】

### E2 任务输入与机器可读输出

- 目的:参数 vs stdin、特殊字符/多行、机器可读格式、HTTP API。
- 证据:
  - stdin 多行+特殊字符 → E1,模型在测试代码中回写了 `quote'and"double" \backslash\tab_test` 并验证转义未破坏,输入保真。【实测通过】
  - 位置参数多行长文本 → E3-L2 与 R1 用单行参数传入中文长指令,均正常执行。【实测通过】
  - `--format json`:NDJSON,一行一事件,`type` ∈ step_start/tool_use/step_finish/text(本调研观测);含 `timestamp`、`sessionID`、`part`(tool 调用含 `input.command`、`state.status`、`output`)。【实测通过】
  - 默认 format:人类可读文本(如 `> build · big-pickle` + 最终答复),适合人看不适合机器解析。【实测通过】
  - `opencode serve` 暴露 OpenAPI 3.1 于 `/doc`,共 **162 个端点**;对 Snow 关键的:
    - 会话:`POST /session`、`GET /session`、`GET /session/status`、`GET /session/{id}`、`DELETE /session/{id}`、`POST /session/{id}/fork`
    - 提交:`POST /session/{id}/prompt`(同步)、`POST /session/{id}/prompt_async`(返回 204)【实测通过,R2】、`POST /session/{id}/command`、`POST /session/{id}/shell`
    - 观测:`GET /event`(全局 SSE)、`GET /global/event`、`GET /session/{id}/event`(会话 SSE)、`GET /session/{id}/message`、`GET /session/{id}/wait`
    - 取消:`POST /session/{id}/abort`、`POST /session/{id}/interrupt`(E5 实测 abort)
    - 审批:`GET /permission`(pending 列表)、`POST /permission/{requestID}/reply`、会话级 `POST /session/{id}/permission/{requestID}/reply`(端点存在;审批全流程未实测)
  - 【官方文档】(opencode.ai/docs/server/):`--port` 默认 4096、`--hostname` 默认 127.0.0.1、basic auth 由 `OPENCODE_SERVER_PASSWORD`/`OPENCODE_SERVER_USERNAME` 启用;`prompt_async` 返回 204;`GET /event` 首事件 `server.connected`。
  - 【未验证+障碍】`run --attach <url>` 的 `--dir` 远端路径语义:端点与 help 已确认存在,但本调研未在双 server 间实测 attach 场景(预算限制,优先级让位于取消/断线实验)。
- 结论:输入通道(参数/stdin/文件附件/HTTP)齐全;机器可读以 `--format json` 与 serve HTTP API 两条路都可用,优先 `--format json`(零常驻依赖)或 serve(需要取消/并发时)。

### E3 cwd 与会话隔离、续接

- 证据:
  - 项目隔离:session 归属于 project(projectID = git 仓库 commit 哈希,见 E4 日志),`opencode session list` 在 A 机 snow-agent 仓库下为空、在沙盒下只列沙盒 session(E0/E5)。`cd` 到沙盒运行即在该工作区读写(E1 文件落在沙盒)。【实测通过】
  - 会话隔离:L1、E5、E8 各产生独立 sessionID,互不影响。【实测通过】
  - 续接:`opencode run -c --format json "<跟进任务>"` 复用同一 sessionID `ses_e249babf...`,Agent 记得此前创建的 `test_fib.py` 并在其上追加断言;`session list` 仍只有一条。【实测通过】
  - `-s <sessionID>`:指定会话续接;无效 ID → `Error: Session not found`,EXIT=1(E4)。【实测通过】
  - `--fork`:help 存在("fork the session when continuing")【官方文档】;未实测(预算限制)。
- 结论:cwd 即工作区边界,会话按项目隔离;续接以 sessionID 为锚点,稳定可用。

### E4 失败与错误区分

- 目的:验证可区分性:无效会话/无效模型/无凭据/鉴权失败/权限阻塞/任务失败。
- 实测(全部在 A 机,免费探测,不消耗模型额度):

| 场景 | stderr 输出(脱敏) | 退出码 | 可区分性 |
| --- | --- | --- | --- |
| `-s ses_bogus123456` | `Error: Session not found` | 1 | 清晰 |
| `-m nonexistent-provider/nonexistent-model` | `Error: {"name":"UnknownError","data":{"message":"Unexpected server error. Check server logs for details.","ref":"err_…"}}` | 1 | **笼统**,与鉴权失败不可从 stderr 区分 |
| 空 `XDG_DATA_HOME`+`XDG_CONFIG_HOME`(无 auth.json) | 正常执行,自动用匿名免费模型 `opencode/big-pickle` 回答 "OK" | 0 | **无凭据不报错**——官方网关对 `opencode/*` 免费模型匿名可用 |
| 空 XDG + `-m minimax-cn-coding-plan/MiniMax-M3`(provider 存在但无 key) | 同上笼统 `UnknownError` | 1 | 与无效模型同形 |

- 日志佐证(data 目录 log):正常 run 记录 `created id=ses_… slug=… projectID=454b1c3… directory=…`、`stream providerID=… modelID=…`;抽查未见 prompt 正文与凭据。【实测通过】
- 权限阻塞与任务失败:E8 场景(见下)中工具被拒后 Agent 仍正常结束对话轮(turn 完成),文件未创建。结合 E1/L2/R1/R3 全部"turn 完成 → EXIT=0",推断:**退出码语义 = 对话轮完成,≠ 任务成功**。【实测通过+个人推断】
- 结论:基础设施级错误(session)清晰;模型/provider 层错误在 CLI stderr 层是同一个 `UnknownError`,细分需查 server log;任务级失败不体现在退出码——Snow 必须以产物(测试通过/git diff)为准,不得把 EXIT=0 当 completed 的充分条件。**无凭据不会失败而是匿名兜底免费模型**,preflight 必须显式指定并校验模型。【实测通过】

### E5 取消(服务模式,与 E6 合并实验)

- 目的:取消是否真正停止写入;客户端死亡对服务端任务的影响。
- 步骤(A 机):
  1. `opencode serve --port 4999` 后台常驻(PID 61728,PPID 1)。
  2. `opencode run --attach http://127.0.0.1:4999 --format json "用 bash 每 1 秒追加 1 行到 slowlines.txt,共 40 行"`(后台,客户端 PID 62971)。
  3. 对客户端先 `kill -INT` 再 `kill -TERM`,观察服务端;最后调 API abort。
- 脱敏输出:

```text
SIGINT 客户端 → 客户端未退出(STAT SN),session 仍 busy,文件继续增长(16 行)
SIGTERM 客户端 → 客户端退出;GET /session/status → {"ses_…":{"type":"busy"}},文件 25→30 行继续增长
POST /session/{id}/abort → 返回 true;status → {};文件停在 35 行,无 ALLDONE,6 秒后仍 35 行(bash 子进程一并终止)
进程残留:仅 serve 一个进程
```

- 结论:**执行所有权在 server**。attach 客户端只是观察窗,杀客户端(连 SIGTERM)不会取消任务;真正取消必须 `POST /session/{id}/abort`(或 `/interrupt`),实测能立即停止模型与 shell 写入。对 plain `opencode run`(无 attach):进程树是单进程内嵌 server,kill 进程即终止执行【个人推断,由 E1 进程形态推演;未单独实测】。【实测通过(attach 路径)】

### E6 服务/客户端模式与恢复

- 证据:
  - `opencode serve` 前台常驻进程;启动即警告 `Warning: OPENCODE_SERVER_PASSWORD is not set; server is unsecured.`;SIGTERM 退出干净、无残留。【实测通过】
  - 进程关系:run = 单进程内嵌 server(E1 ps 证据);run `--attach` = 纯客户端(E5);TUI = server+client,官方文档明确"running `opencode` normally starts both a TUI and a server"【官方文档】;1.18.x 实测 run 不再有独立 server 子进程。
  - 持久化:`~/.local/share/opencode/` 下 `opencode.db`(SQLite)+ `storage/session_diff/*.json` + `snapshot/` + `tool-output/`;serve 被杀后 `opencode session list` 仍可列出全部会话;serve 重启后 `GET /session` 4 条会话全部恢复,被 abort 的会话消息可完整读取。【实测通过】
  - 会话导出:`opencode export <sessionID>` 输出结构化 JSON(info+messages,含 modelID/providerID)。【实测通过】
- 结论:serve 是为常驻设计的无头服务;session 存储独立于进程生命周期,Daemon 崩溃/重启不丢任务状态,恢复语义 = 按 sessionID 重连查询 + 续接 prompt。

### E7 SSH 非交互与断线(远端 B 机)

- R1 标准任务:

```bash
ssh -o BatchMode=yes target 'cd ~/snow-delegate-research/opencode && timeout 600 opencode run --format json "<标准任务,pytest 用 .venv/bin/python -m pytest -q(远端 pytest 装在沙盒 .venv,与标准文本的偏差已记录)>"; echo "R1_EXIT=$?"'
```

```text
R1_EXIT=0;sessionID=ses_e24948b63ffesttm2gXGrNdUZZ;fib.py/test_fib.py 创建;3 passed
自动模型:zhipuai-coding-plan/glm-5.3-flash
```

  BatchMode(无 TTY、无密码交互)完整跑通;HOME 正常继承、auth 读取正常。【实测通过】
- R2 服务模式断线:
  1. `ssh target 'nohup opencode serve --port 4789 …'` → **注意坑:nohup 后台进程持有 ssh stdin,ssh 会挂起不返回**,必须 `</dev/null`(实测踩坑)。
  2. 新连接 `POST /session` 建会话 + `POST /session/{id}/prompt_async` 提交慢任务(25 行每秒 1 行)→ 204,status busy。
  3. 断开所有 ssh;20 秒后重连:serve 存活(PPID 1),文件 21/25 行仍在增长;最终 status 回 `{}`,26 行含 `R2DONE`,消息可查。【实测通过】
- R3 nohup plain run 断线:

```bash
ssh target 'nohup sh -c "timeout 300 opencode run --format json \"创建 R3.txt…\" > /tmp/R3-stdout.json 2>&1; echo EXIT=\$? > /tmp/R3-exit.txt" >/dev/null 2>&1 </dev/null &'
```

```text
ssh 立即返回;35 秒后重连:/tmp/R3-exit.txt = EXIT=0,R3.txt 内容正确(R3-START/date 输出/R3-END),最终 text 报告完成
```

  【实测通过】
- 结论:SSH 非交互完全可用,无 TTY/图形会话需求;提交方断线不杀任务(无论 serve 还是 nohup run);状态判定靠退出码文件 + session 存储/API。SSH 提交规范:`nohup … </dev/null` 或直接常驻 serve。

### E8 权限与安全

- 证据:
  - 双机用户全局配置都是 `permission: "allow"` → E1/R1/R3 的 bash 执行全程无需批准。【实测通过】
  - 项目级覆盖:沙盒内放 `opencode.json` `{"permission":{"bash":"ask"}}`,`opencode debug config` 显示生效为 `{"*":"allow","bash":"ask"}`(项目键覆盖全局通配)。【实测通过】
  - **非交互 ask 行为**:`opencode run`(无 `--auto`)遇到 ask 权限:

```text
stderr(黄色警告):permission requested: bash (echo PERM_PROBE_OK > perm.txt, cat perm.txt); auto-rejecting
事件流:tool_use bash → state.status=error,error="The user rejected permission to use this specific tool call."
之后 Agent 正常结束 turn,客户端自行退出;perm.txt 未创建;4998 端口内嵌 server 随之消失,/permission 无 pending
```

    **不挂起、不弹窗、自动拒绝**——无人值守下 `ask` 等于"快速失败"而非"等待人工"。【实测通过】
  - `--auto`:help 原文 "auto-approve permissions that are not explicitly denied (dangerous!)"【官方文档】;未单独实测(模型调用预算已满),其等价行为(全放行)已由 E1 的 allow 配置隐证。
  - 官方权限模型【官方文档】:allow/ask/deny 规则、last-match-wins、默认 ask;`ask` 需客户端回复 once/always/reject;"Non-interactive clients must decide how to handle approval requests";reject 拒绝该会话所有 pending。注意文档已描述 **V2 字段改名**(`permission`→`permissions`、`bash`→`shell`),1.18.x 实测仍用旧字段。
  - 可编程审批端点存在(`GET /permission`、`POST /permission/{requestID}/reply`),即"serve 模式下无人值守 + 程序化批准"在 API 层可行【官方文档+端点实测存在】,完整审批流程【未验证+障碍:模型调用预算限制,未走到 ask→API reply 的闭环】。
- 结论:无人值守的安全姿势 = 显式白名单 allow(或 `--auto`)限定在沙盒/受控目录;`ask` 不可用于无人值守(会静默拒绝);serve 必须设 `OPENCODE_SERVER_PASSWORD`(默认无认证,仅绑 127.0.0.1)。

### E9 其他观测(免费)

- `opencode stats`:输出会话数/消息数/总成本/平均 token 等汇总(本机 265 sessions / $2.64 累计),可作额度感知的粗粒度信号。【实测通过】
- `opencode models`、`opencode session list/delete`、`opencode export/import`、`opencode debug config/paths` 在 1.18.x 全部离线可用,不依赖 Daemon。【实测通过】2.x 起这些命令都是后台 service 的客户端(见 E10)。
- `/goal` 目标循环能力核查(二进制与 CLI help):内置斜杠命令仅含 `/help`、`/review`、`/rename`、`/permission`、`/question`、`/fmt` 等,**无内置 `/goal` 命令**,也无类似 `agy` / `claude` 的会话级 Stop Hook 循环防停机制。虽可通过 `.opencode/command/goal.md` 自定义命令配合 `opencode run --command goal` 使用,但本质仅为静态 Prompt 模板展开,无法在进程层阻止模型提前结束 turn;长任务目标闭环需由 Snow 外层通过 Validate + `-s <sessionID>` / `prompt_async` 续接驱动。【实测通过(二进制核查)】
- 版本漂移提示:官方文档(opencode.ai/docs)已在描述 **V2 形态**(共享后台 server、`opencode service` 命令、`opencode mini`、权限字段改名),与实测的 1.18.x CLI(`run`/`serve`/`session`)存在差异;2.5.1 的实测差异见 E10。【官方文档+实测对照】

### E10 2.5.1 复测(2026-12-14,本机 macOS arm64)

- 进程形态:CLI 命令都是后台 service(`opencode serve --service`,ppid 为 1,首个需要它的命令自动拉起)的客户端,`run` 不再内嵌 server;`auth list`、`models`、`debug config`、`api` 都依赖它。【实测通过】
- 冷启动:空配置环境下首条命令 24–40 秒返回,第二条约 71 秒,第三条约 5 秒,之后约 0.1 秒;`--version`、`run --help` 不依赖 service。service 端口被占用时所有命令报 "Managed service port … is already in use"。【实测通过】
- `--standalone`:首事件约 35 秒才出现,SIGTERM 后约 10 秒才退出,不适合逐轮启动。【实测通过】
- 启动与续接:`opencode run --format json --auto`(提示词走 stdin)与 `run -s <sessionID>` 不变,NDJSON 每行仍带 `sessionID`,`step_start` / `text` / `step_finish` 事件形态同前。【实测通过】
- 命令面变化:`models` 不再接受 `--verbose`(打印 help 并退出 1),输出仍为每行一个 `provider/model`;`run` 不再接受 `--variant`,思考强度改为 `-m provider/model#variant`;顶层 `export` 命令移到 `session export`;新增 `opencode api <operation>`(`model.list`、`model.default`、`session.interrupt` 等,OpenAPI 在 `/openapi.json`、路径前缀 `/api`)。`debug config` 改为输出配置来源列表。【实测通过】
- 取消:对 `run` 进程组发 SIGTERM,客户端向 service 发出中断并退出(退出码 143),会话 `outcome=interrupted`、工具子进程被回收;直接 SIGKILL 客户端时会话继续在 service 中执行到结束(实测 `sleep 40` 跑完后 `outcome=succeeded`);`opencode api session.interrupt --param sessionID=<id>` 返回 `{"interrupted":true}` 并终止该会话,对已结束的会话返回 `false`。对仍在运行的会话执行 `run -s`,新提示等当前轮次结束后才执行(实测阻塞约等于剩余时长),不并发。【实测通过】
- 登录态:`auth list` 改为集成表(每行以 `stored` 结尾),无凭据时输出 `No authenticated integrations` 且 `models` 只剩 `opencode/*-free` 匿名免费模型——无凭据探测阻断的理由不变。【实测通过】
- 目录与选模:`api model.list` 与 `models` 的 id 集合一致,`variants` 为数组;条目同时带 `settings.apiKey` 等供应商凭据。`#high` 生效由 `session export` 的 `info.model.variant` 证实,未知档位返回 `provider.no-route` 并退出 1。详见 [供应商与模型:OpenCode](../agent-provider-models/opencode.md)。【实测通过】
- 跨网络(非同一局域网)与 SSH 双机在 2.x 上未复测。

### E11 目录信任与外部目录权限复测(2.5.1,独立 HOME/XDG_*)

- 在隔离的 `HOME` / `XDG_*` 环境下复测 OpenCode 2.5.1:全新 git 与非 git 目录的 `start` 与 `-s` `resume` 均无目录信任拦截;`external_directory` 权限默认 `allow`,且传入 `--auto` 后可自动批准项目级与全局配置中的 `external_directory: ask`(覆盖 v1 与 v2 配置 schema),不会挂起或阻断执行【实测通过】。

**模型调用预算使用**:本机 5 次(L1 标准任务、L2 续接、空 XDG "say OK"、E5 慢任务、E8 权限探测),远端 3 次(R1/R2/R3),均在限额内。

---

## 4. 最小可复现 Demo

以下脚本在本机 A(macOS,`gtimeout`)与远端 B(Linux,`timeout`)均可运行;沙盒 `/tmp/snow-delegate-research/opencode-local/` 与 `~/snow-delegate-research/opencode/` 已保留。前置:已登录(`opencode auth list` 非空)、`python3 -m pytest` 可用(远端用沙盒 `.venv`)。

```bash
# === 1) CLI 模式:无头执行 + 机器可读结果 ===
mkdir -p /tmp/oc-demo && cd /tmp/oc-demo && git init -q
printf '%s' "创建 fib.py 实现 fib(n)(fib(0)=0,fib(1)=1);创建 test_fib.py 含 fib(10)==55 与 fib(1)==1 两个断言;运行 python3 -m pytest -q 确认通过。不要 git commit。" \
  | gtimeout 600 opencode run -m opencode-go/glm-5.3-flash --format json > events.ndjson 2> run.err
echo "exit=$?"    # 预期 0(代表对话轮完成)
# sessionID 与最终答复:
python3 - <<'PY'
import json
sid=None; text=""
for line in open("events.ndjson"):
    line=line.strip()
    if not line: continue
    o=json.loads(line)
    sid=sid or o.get("sessionID")
    if o.get("part",{}).get("type")=="text": text=o["part"]["text"]
print("session:",sid); print("final:",text[:120])
PY
python3 -m pytest -q   # 预期 2 passed ← Snow 的完成判定必须在此,而非 exit code
opencode session list  # 预期列出 1 条本项目 session

# === 2) 续接 ===
opencode run -c --format json "在 test_fib.py 追加断言 fib(2)==1 并重跑 python3 -m pytest -q" >/dev/null 2>&1
echo "exit=$?"    # 预期 0;session list 仍 1 条(复用同一会话)

# === 3) 服务模式:常驻 + 提交 + 取消(可断线) ===
OPENCODE_SERVER_PASSWORD=change-me opencode serve --port 4096 &      # 常驻,记得设密码
sleep 3
SID=$(curl -s -u opencode:change-me -X POST http://127.0.0.1:4096/session -H 'Content-Type: application/json' -d '{}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')
curl -s -u opencode:change-me -X POST http://127.0.0.1:4096/session/$SID/prompt_async \
  -H 'Content-Type: application/json' \
  -d '{"parts":[{"type":"text","text":"用 bash 每 2 秒追加 1 行到 slow.txt,共 20 行"}],"agent":"build"}' \
  -o /dev/null -w 'http=%{http_code}\n'   # 预期 204
curl -s -u opencode:change-me http://127.0.0.1:4096/session/status   # 预期 {"<SID>":{"type":"busy"}}
curl -s -u opencode:change-me -X POST http://127.0.0.1:4096/session/$SID/abort  # 预期 true,slow.txt 停止增长
```

预期结果:路径 1/2 退出码 0 且测试通过;路径 3 的 204/busy/true 依次出现,abort 后文件行数不再变化。注意:macOS 用 `gtimeout`,Linux 用 `timeout`;`-m` 的模型必须在 `opencode models` 列表且该 provider 已登录,否则得到笼统 `UnknownError`(EXIT=1)。

---

## 5. Snow Adapter 接口草案(OpenCodeDelegateAdapter)

建议**双模式**:Preflight/短任务走 CLI 模式(零常驻依赖);长任务、需要取消/并发/断线恢复走 Server 模式(serve 常驻 + HTTP API)。两模式 session 存储同源(opencode.db),sessionID 互通【个人推断:同 data 目录同 projectID,E6 中 CLI session list 与 serve API 列出同一批 session】。

### inspectCapabilities(host) → CapabilityReport

```text
检查项                          命令/API                              判定
binary 存在+版本               opencode --version                    版本只作信息展示,不设基线(1.18.x 与 2.5.1 均实测);命令无法执行才算安装损坏
登录态                         opencode auth list(非泄密)            credentials 非空;否则阻塞(无凭据会匿名兜底,不算失败但模型不可控);2.x 读不到结果时报 service 未就绪
模型可用性                     opencode models | grep <model>        目标 model 必须在列
权限基线                       Snow 启动显式 `--auto`               ask 由 `--auto` 自动批准;探测不再因 ask 配置阻断(deny 仍生效)
serve 健康(可选)             GET /global/health(带 basic auth)    server 模式可用性
额度粗信号                     opencode stats                        成本/token 汇总
```

### startTask(input, cwd, sessionPolicy) → TaskHandle

- CLI 模式:`cd <cwd> && <stdin:prompt> opencode run [--auto] [-s <sessionID>|-c] [-m <provider/model>] [--agent build] --format json [--title <task 标题>]`,后台启动,记录 PID。Snow 现行启动**必须**带 `--auto`,与人用全权限一致,不依赖配置白名单。带思考强度时 2.x 写作 `-m provider/model#variant`,2.x 之前写作 `-m provider/model --variant <key>`,按 `run --help` 是否列出 `--variant` 选择。
  - `sessionPolicy.isolation=new` → 不带 `-s/-c`;`resume` → `-s`;`fork` → `-s … --fork`【--fork 未实测】。
  - sessionID 从首个事件行提取(每行都带)。
- Server 模式:`POST /session`(或复用 sessionID)→ `POST /session/{id}/prompt_async`(204);Handle = {serverBase, sessionID, auth}。执行所有权在 server,提交方退出不影响。
- 现行实现不传 `-m`(有凭据时由 CLI 选模型;无凭据探测阻断);不支持内置 `/goal` 循环(多轮目标闭环由 Snow 外层 Validate 失败后以 `-s <sessionID>` 或同会话 `prompt_async` 续接实现);不支持/未验证的输入项:`-f` 附件(未实测)、超长 prompt 上限(未验证)。

### observeTask(handle) → {state: started|running|completed|failed|cancelled|unknown, detail}

- CLI:解析 NDJSON 事件流:`step_start`→running;进程退出且 stderr 无 `Error:`→completed(turn 完成);stderr 出现 `Error: …`→failed;`state.status=error` 的 tool part(如 "The user rejected permission…")→failed(权限阻塞,stderr 含 `auto-rejecting`)。**completed 只代表轮完成,任务成败必须由 Workflow 产物校验**。
- Server:`GET /session/status` → `busy`=running、无该键/idle=completed(轮完成);失败/取消区分:`GET /session/{id}/message` 检查最后 tool part 的 error,或订阅 `GET /event` SSE。`GET /session/{id}/wait` 可阻塞等完成【端点存在,未实测】。

### getResult(handle) → {text, files, diff, sessionID}

- 最终答复文本:CLI json 流最后一个 `text` part;或 `GET /session/{id}/message` 最后 assistant text part。
- 结构化产物:`GET /session/{id}/diff`、`GET /vcs/status`、`GET /vcs/diff`【端点存在,未实测】;`opencode session export <sessionID>` 全量 JSON(含全部 tool input/output;2.x 之前为 `opencode export <sessionID>`)。
- **files/diff 以 Snow 自己执行 `git -C <cwd> status/diff` 与测试为准**——这是唯一可信的任务成功判据。

### cancelTask(handle)

- Server 模式:`POST /session/{id}/abort`(实测:立即停止模型与 shell 写入,文件停止增长)。备选 `POST /session/{id}/interrupt`;2.x 为 `opencode api session.interrupt --param sessionID=<id>`。
- CLI 模式:对 `opencode run` 进程组发 SIGTERM。1.x 的 run 单进程内嵌 server,进程死即执行结束;2.x 的 run 是后台 service 的客户端,SIGTERM 经客户端转为会话中断(会话 `outcome=interrupted`),客户端被直接 SIGKILL 时会话继续执行,因此 Snow 停止任务、进程组消失后再调用一次 `session.interrupt` 兜底(E10);仍在调度中的任务(running / queued)即使没有进程组可发信号也调用,已暂停或阻塞且没有进程组在跑的任务不调用,以免中断被人工接管的会话。注意:**绝不能用"杀 run --attach 客户端"当取消**——客户端死任务照跑(E5 实测)。

### recoverTask(handle)

- 进程/Daemon 崩溃重启:session 全部持久化(E6 实测:serve 被杀后 CLI `session list` 可查,重启后 API 全量恢复)。
- 恢复动作:`GET /session/status` 判 busy/idle → busy 则重挂观察(或 abort 重来);idle 则读 message/diff 定位进度;续接用 `-s <sessionID>`(CLI)或对同 sessionID 再 `prompt_async`(server)。
- SSH 断线:任务不受影响(R2/R3);重连后按上述语义继续。

### 错误映射

| 现象(脱敏) | 映射 | 处置建议 |
| --- | --- | --- |
| stderr `Error: Session not found`,EXIT=1 | session 失效 | 标记 failed(可恢复类),重建 session |
| stderr `Error: … UnknownError "Unexpected server error…ref"`,EXIT=1 | 模型/provider/网络层错误(不可从 stderr 细分) | 查 data 目录 log 后重试或换目标;preflight 校验 `-m` 可显著减少 |
| stderr `permission requested: …; auto-rejecting` + tool error | 权限阻塞(非交互 ask) | 停队列;修权限配置后重跑 |
| EXIT=0 但产物缺失/测试失败 | 任务失败(非基础设施) | Workflow 不进入 Validate/Commit |
| serve 启动警告 `server is unsecured` | 配置缺失 | 拒绝在无密码 serve 上提交任务 |

### 进程所有权

- CLI 模式:Snow Daemon 持有 `opencode run` 进程组的 PGID,进程退出即轮结束。1.x 的执行体就是该进程;2.x 的执行体是后台 service,Snow 停掉在跑的轮次后由 `session.interrupt` 确认原生会话不再运行。
- Server 模式:执行体 = 常驻 serve 进程;任务挂在其下,与提交方(SSH 会话/备用机/Daemon 重启)解耦。**推荐 Server 模式承载无人值守长任务**,serve 由 Snow Daemon 以 `OPENCODE_SERVER_PASSWORD` 托管启停。

---

## 6. 跨设备适配结论(主力机 Daemon + 备用机 SSH 提交)

> **历史调研快照**：Snow 已移除跨设备配对链路，当前委派仅在本机执行；本节仅保留早先调研记录。

- 可靠成立【实测通过】:备用机 `ssh -o BatchMode=yes 主力机` 提交任务,三种姿势均验证——(1) 同步 `ssh … opencode run`(R1,EXIT=0);(2) 主力机常驻 serve + 备用机经 SSH 隧道/本地 curl 提交 `prompt_async`,SSH 断线任务照跑(R2);(3) `nohup … opencode run </dev/null` 后台化,SSH 立即返回,任务独立完成并留退出码(R3)。
- 无需图形登录会话、无 TTY 要求、无弹窗/MFA(纯 CLI + auth.json 订阅凭据);每台机器各自维护 `auth.json` 与订阅登录,跨机不共享也不需要共享。
- SSH 提交规范:远端后台化必须 `nohup … </dev/null &`(否则 ssh 会因 stdin 未关闭而挂起,R2 实测踩坑);同步跑加 `timeout 600`(远端 GNU timeout)防悬挂。
- 需要真实交互的唯一场景:登录/刷新订阅凭据(本调研未触发,未验证过期行为)。

---

## 7. 无人值守风险清单

| # | 风险 | 证据等级 | 缓解(最低成本可验证) |
| --- | --- | --- | --- |
| 1 | **退出码 0 ≠ 任务成功**,Agent 可"礼貌地汇报失败"并正常退出 | 实测+推断(E4/E8) | Snow 一律以 `pytest`/`git diff` 产物校验;exit code 仅作轮完成信号 |
| 2 | 无 `-m` 时默认模型不可预测;**无凭据时匿名兜底免费模型**(任务被悄悄路由到非订阅模型) | 实测(E1/E4) | startTask 强制 `-m`;preflight `opencode models` 校验 |
| 3 | 模型/provider/网络错误统一为笼统 `UnknownError`,stderr 不可细分 | 实测(E4) | 需要 `ref` + data 目录 log 才能细分;Router 若要"限流切目标"需解析 log【未验证细分规则】 |
| 4 | `permission: ask` 在 run 下**自动拒绝**(不挂起),任务半途失败;`--auto` 则全放行 | 实测(E8)+官方文档 | 无人值守 profile 用工具白名单 allow 限定 cwd;禁止对任意目录 `*` allow;或 serve 模式用 permission reply API 程序化审批(端点在,闭环未实测) |
| 5 | `opencode serve` 默认**无认证**(仅 127.0.0.1) | 实测(E6) | 必须 `OPENCODE_SERVER_PASSWORD`;跨机 API 暴露一律走 SSH 隧道 |
| 6 | abort/kill 后深层子进程残留未系统验证(单层 bash 已实测终止) | 部分 | 取消后复查进程表与文件句柄;必要时 `pkill -g` 进程组 |
| 7 | 登录过期/订阅额度耗尽的行为未实测 | 未验证+障碍(预算与凭据限制) | preflight 用一次极小 prompt 探活(消耗极小);失败按 UnknownError 处理 |
| 8 | 同项目并发 session 同时写工作区可能互踩 | 未验证(未测并发) | Snow 项目队列本身串行;adapter 限制同 cwd 并发=1 |
| 9 | 版本漂移:2.x 已改变命令面(后台 service、移除 `models --verbose` 与 `--variant`、`export` 移入 `session`),后续升级可能继续改变 | 官方文档+实测(E10) | adapter 不锁定版本基线:启动参数按 `run --help` 选能力,目录按 `api` 是否可用回退,探测只展示版本号;升级后跑本报告 Demo 作回归 |
| 10 | MCP/插件(user config 含 MiniMax MCP)拖慢每次启动、增加故障面 | 观测(config) | Snow 专用运行配置目录(`XDG_CONFIG_HOME` 指向精简 config)或 `--pure`【--pure 效果未实测】 |
| 11 | 超长 prompt/大方案文件的输入上限未验证 | 未验证+障碍 | 方案文件走 `-f` 附件或落盘后 prompt 引用路径;先以 ~KB 级验证 |
| 12 | `--attach`+`--dir` 跨 server 场景未实测 | 未验证+障碍(预算) | v1 adapter 不依赖 attach;Server 模式直连 serve API |

---

## 8. 最终建议

- **纳入 `delegate targets` 可用列表:是,标记为"条件支持"**。启用条件(全部可自动 preflight):
  1. `opencode --version` 可执行且 `opencode auth list` 非空(不比较版本号);
  2. startTask 显式 `-m <provider/model>` 且该模型在 `opencode models` 中;
  3. 目标项目权限配置为 allow/白名单(或显式 `--auto`),绝不在含 ask 且无审批通道时提交;
  4. Server 模式必须设 `OPENCODE_SERVER_PASSWORD`,API 只经 SSH 隧道暴露。
- **允许的无人值守模式**:CLI `run --format json`(短任务、同步等待);serve + `prompt_async` + status/message 轮询(长任务、可取消、断线恢复);`-s/-c` 会话续接做增量修复;SSH 提交按第 6 节规范。
- **不能自动承诺的行为**:
  1. 不得把 `EXIT=0`/`status idle` 当作任务 completed——完成判定必须由 Snow 的 Validate 步骤(测试通过+git diff 审查)给出,否则队列不得释放下一方案;
  2. 不得依赖 stderr 细分模型层错误(限流/额度/坏模型同形),Router 的"安全切换目标"在这些错误上只能保守(暂停+人工/日志核实);
  3. 不得在 `permission: ask` 下期待人工审批通道(会静默拒绝);
  4. 不得假设额度/限流可编程感知——`opencode stats` 只是本机粗汇总,无余额 API【未验证】。
- 半自动降级路径:若用户不愿给 allow 白名单,可走 serve 模式 + permission reply API 做"程序化审批台"(Snow UI 点确认)——端点已确认存在,闭环留待启用前用一次小任务补测。
