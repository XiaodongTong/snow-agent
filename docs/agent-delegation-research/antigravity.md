# Google Antigravity CLI 被委派执行能力调研报告

- 调研日期:2026-11-15
- 任务书:`proposals/agent-delegation-research/antigravity.md`(判定标准以任务书为准)
- 实验产物留存于 `/tmp/snow-delegate-research/`(`e2.json`、`e9b.ndjson` 等原始输出),沙盒仓库:本机 `/tmp/snow-delegate-research/antigravity-local/`,远端 `target:/tmp/agy-ssh-test/`(已清理)
- 证据等级标注:【官方文档】= antigravity.google 官方文档;【实测通过】= 本报告实验实测;【CLI help】= 本机/远端 `agy --help` 输出;【社区方案】= 社区/生态资料;【个人推断】= 由证据推演、未直接复现;【未验证+障碍】= 因明确障碍未能验证
- 边界声明:本机同时装有 `gemini` CLI,它与 Google Antigravity 无关,**不作为本产品任何证据**;本报告全部证据来自官方 `agy` 二进制(1.5.3 / 远端 1.1.22)、`antigravity.google` 官方文档与本地 App bundle。agy 自身把数据放在 `~/.gemini/antigravity-cli/`、ACP 模式默认 `--gemini-dir .gemini`,这是官方产品自己的路径约定(官方 headless 文档明示该 settings 路径),不构成 Gemini CLI 证据。

---

## 1. 一句话接入结论

**条件支持**(置信度:高,核心链路全部实测):Google Antigravity 存在**官方 CLI(`agy`,Antigravity CLI,Homebrew cask `antigravity-cli`,官方文档 antigravity.google/docs/cli)**,其 headless(print)模式在本机 macOS 与 SSH 远端 Linux 均实测跑通真实编码任务:机器可读 JSON 结果信封(`status`/`conversation_id`/`usage`)、stream-json 事件流、会话恢复(`--conversation`)、SIGINT 取消(`finished_reason:interrupted`)、原生超时(`--print-timeout`,exit 3)、SIGKILL 崩溃后凭 init 事件里的 conversation_id 恢复续跑、nohup+`env -i` 脱离父进程后台完成,全部通过。**阻碍**:① 无人值守授权在 v1.5.3 实测**只有 `--dangerously-skip-permissions` 一条路**——细粒度 `permissions.allow` 规则(headless 文档承诺的主路径)经 `--settings` 内联/文件、项目级 `.gemini/settings.json`、全局 `settings.json` 三种位置注入均被 soft-deny,`--mode auto` 也无效,因此 Snow 必须把 agy 限制在专用沙盒仓库中运行;② **假完成风险实测存在**:工具被拒或产物写错位置时 `status` 仍为 `SUCCESS`、回复仍可写 "DONE"(远端 v1.1.22 把文件写到 $HOME 还报 DONE),Snow 必须自验产物后才能标 completed。

## 2. 能力矩阵

| 维度 | 判定 | 证据 |
| --- | --- | --- |
| 产品与版本 | 已验证支持 | Google Antigravity 官方产品家族三件套(Antigravity 编排平台 App / Antigravity IDE / Antigravity CLI)均有官方文档与 Homebrew 官方 cask:antigravity 2.32.1、antigravity-cli 1.5.9(命令 `agy`)、antigravity-ide 2.7.0【官方文档 R1】;本机实测 `~/.local/bin/agy` 1.5.3、`agy --version` 正常输出【实测通过 R3】;远端 `/usr/local/bin/agy` 1.1.22【实测通过 R4】 |
| 启动 Agent 任务 | 已验证支持 | `agy -p '<prompt>'` 单条命令直接发起真实 Agent 执行(非打开 UI):E2/E12/E14 均真实创建文件、运行 pytest【实测通过 E2/E14】;官方文档:"Headless mode (also called print mode) sends a single prompt to the agent … and exits"【官方文档】;`-p` 默认启用斜杠命令与 Skill 展开(除非传 `--disable-slash-commands`),直接支持 `agy -p "/goal <目标>"` 发起内置多轮目标自驱动执行【实测通过 E15】 |
| 任务输入 | 已验证支持(带限制) | argv 直接传 prompt:63KB 长文本实测成功(E13,回复"收到")【实测通过】;**纯 stdin 文本不被 `--print` 读取**(`--print` 是"取下一个参数为 prompt"的 Go flag,缺参直接报用法错误)【实测通过 E13】;多轮 stdin 用 `--input-format stream-json`(官方文档+CLI help);实测 24 万字符级 stream-json 输入会被截断且 agent 如实自述"长度超限已被截断"(E13)→ 大方案文件建议 <60KB 或分块【实测通过】;`--json-schema` 结构化输出实测成功(E11)【实测通过】 |
| 项目路径 | 已验证支持(带版本限制) | 无显式 `--cwd` flag,cwd 由进程工作目录决定:stream-json `init.cwd` 实测准确反映启动目录(E9b:`/tmp/snow-delegate-research/antigravity-local`),文件落在 cwd【实测通过】;`--add-dir` 扩展工作区、`--project`/`--new-project` 指定项目【CLI help,后两者未实测:障碍——需要 Antigravity 云端项目概念,避免误建云端资源】;**版本坑:远端 v1.1.22 实测把"创建文件"写到 $HOME 而非 cwd(E14),1.5.x 已正确**——Snow 探测只展示版本号,不设最低版本门槛,1.5.3 之前的版本是否可用由使用者判断 |
| 非交互与授权 | 需交互或受限(当前版本) | 缓存凭据无头可用:本机与远端 SSH BatchMode 非交互下 `agy models`/真实任务均成功(R3/E14),官方文档:"Headless mode uses your cached credentials … a run that isn't already authenticated exits with an `authentication required` error instead of hanging"【官方文档+实测通过 R3/E14】;**无人值守授权路径受限**:默认 headless 对需审批工具 soft-deny(官方文档"soft-denied … exits 0 … notice to stderr",实测 E1);细粒度 allow 规则三处注入全部不生效(E9/V3–V7),`--mode auto` 亦无效(V6),当前唯一实测可行的无人值守授权是 `--dangerously-skip-permissions`(E2/E10/E12/E14 全部通过)【实测通过】;锁屏/图形会话:纯 CLI + 网络,无 TTY、脱离父进程实测可完成(E7),锁屏本身【未验证+障碍:不可对本机锁屏干扰用户】 |
| 状态与结果 | 已验证支持(带关键限制) | `--output-format json` 信封:`status`(SUCCESS/ERROR/…)、`conversation_id`、`response`、`error`、`finished_reason`、`denied_actions`、`usage`(token 计量)、`num_turns`、`duration_seconds`【官方文档+实测通过 E2/E5/E6/E4b】;退出码可区分:成功 0 / 中断 1 / 用法错 2 / print 超时 3【实测通过】;`--output-format stream-json` 提供 init/step_update/result 事件流可实时观察工具调用(E9b/E10/E12)【官方文档+实测通过】;**关键限制:`status=SUCCESS` ≠ 任务成功**——工具被拒时照样 SUCCESS+空 response+`denied_actions` 数组(E1/V5/V6),agent 回复文本也可能虚报完成(E14 远端写错目录仍答 DONE)→ 成败判定必须由 Snow Validate 产物【实测通过】 |
| 进程与生命周期 | 已验证支持(带陷阱) | 一次 `-p` 进程即一次任务,前台阻塞式;后台用 `nohup`+`env -i` 脱离父进程实测完成(E7),父进程死亡不影响执行、无孤儿写入【实测通过】;对 agy 本体 PID 发 SIGINT:5 秒内退出、exit 1、信封 `finished_reason:"interrupted"`、无孤儿进程、中断点后无文件写入(E4b)【实测通过】;SIGKILL:立即死亡 exit 137、无孤儿(E12)【实测通过】;**陷阱:SIGINT 发给 `timeout`/`gtimeout` 包装进程时 agy 未被中断并照常跑完(E4a)——取消必须对 agy 真实 PID 发信号**【实测通过】;原生 `--print-timeout`(exit 3)可替代外层 timeout【实测通过 E6】 |
| 会话与恢复 | 已验证支持 | conversation_id 双通道可得:JSON 信封 + stream-json `init` 事件(启动即得,E12)【实测通过】;`--conversation <id>` 跨进程恢复上下文实测两次:E3(点名续问,同 id,上下文正确)与 E12(SIGKILL 后恢复,同 id,补全 300 行文件后 SUCCESS)【实测通过】;`--continue` 续最近会话【CLI help】;会话落盘 `~/.gemini/antigravity-cli/conversations/` 与 `conversation_summaries.db`(目录名证据,内容未读取以免触碰凭据)【实测通过(目录存在)】 |
| 错误与额度 | 部分验证 | 无效模型:exit 1 + `status:ERROR` + error 内附可用模型清单,不会静默回退(官方文档明示"fails loudly",实测 E5 一致)【官方文档+实测通过】;CLI 用法错误 exit 2(E13)【实测通过】;超时 exit 3 + `finished_reason:print_timeout` + stderr `AGY_ERROR{status:DEADLINE_EXCEEDED,retryable:false}`(E6);中断 exit 1 + `finished_reason:interrupted`(E4b)【实测通过】;未登录行为(官方承诺报 `authentication required` 不挂起):【未验证+障碍:不能清除用户现有登录态来模拟】;额度/429 限流:【未验证+障碍:实验预算内未触发;官方另有 AI credits 配置文档】【官方文档】 |
| 安全边界 | 需交互或受限 | 权限引擎官方文档完整:Deny/Ask/Allow 三列表 + 四档 preset(Request Review/Default/Auto/Turbo)+ `action(target)` 规则(`command(prefix)`、`command(regex:…)`、`write_file(/path)`、`read_url(domain)`、`mcp(server/*)`)、写入即隐含读、`write_file(.git/)` 防护示例【官方文档】;`--sandbox` 开关实测可运行(E10);**但 headless 下 allow 规则实测不生效(E9),等于无人值守只有全放行一档,安全边界要靠 Snow 外层(专用沙盒仓库+目录约束)兜住**【实测通过】;本机常驻 `~/.gemini/bin/agy --hub` 守护进程命令行携带 `--csrf_token=<值>`(ps 可见,同用户进程可读)——已脱敏记录,属轻度安全瑕疵【实测通过】;日志:实验期间 stderr/stdout 未出现凭据,`cli.log` 存在但未审读 |

## 3. 实验记录

模型调用记账:本机约 17 次真实 agent turn(E2、E3、E4 完整跑完 1 次 + E4b 中断、E6 超时中断、E9 首跑、E9b、V3–V7 共 5 次快速被拒、E7、E10、E11、E12 中断+恢复、E13 两次、stdin 测试 2 次用法错 0 调用),远端 2 次(E14);其中 5 次为权限拒绝快速失败(秒级、近零 token)。E9 首跑因 shell cwd 重置意外落在 snow-agent 仓库:已完整删除误建的 `fib.py`/`test_fib.py`/`__pycache__`(均未跟踪文件,git status 复核,未触碰任何已跟踪文件),随后在沙盒重做(E9b)。V7 测试对全局 `~/.gemini/antigravity-cli/settings.json` 先备份、追加一条规则、测后已原样恢复(已复核 allow 列表还原)。

### R1 产品身份核实(0 模型调用)

- 目的:确认 Google Antigravity 产品定位、官方渠道、CLI 是否存在官方说法。
- 步骤与来源:
  - 官方文档:`https://antigravity.google/docs/cli/overview` —— "The Antigravity CLI is the lightweight Terminal User Interface (TUI) surface of Antigravity … same core agentic capabilities as the Antigravity app … Workflow focus: Fast local iterations, **SSH, headless**;Remote usability: Native SSH, tmux";并明示 CLI 与 App "Shared agent harness / Shared settings sync / Conversation export"【官方文档】
  - 官方 headless 文档:`https://antigravity.google/docs/cli/headless` —— `-p/--print`、`--output-format`(text/json/stream-json)、JSON 信封字段表、7 种 `status` 值、`--conversation`、`--print-timeout`、permissions 章节写明 settings 路径 `~/.gemini/antigravity-cli/settings.json`、CI 示例脚本【官方文档】
  - 官方权限文档:`https://antigravity.google/docs/permissions` —— Deny/Ask/Allow、preset 四档、`action(target)` 规则语法与匹配语义【官方文档】
  - 入口页:`https://antigravity.google/docs/getting-started`、产品页 `https://antigravity.google/product/antigravity-cli`(安装到 `~/.local/bin/agy`,与本机一致)
  - Homebrew 官方 cask 三个条目:`antigravity`(Google Antigravity,Agent orchestration platform,2.32.1)、`antigravity-cli`(Google Antigravity CLI,"Terminal interface for Antigravity agents",1.5.9,artifact `agy`)、`antigravity-ide`(2.7.0)——来源 `brew info`(cask 文件在 github.com/Homebrew/homebrew-cask)【官方文档】
- 结论:Antigravity 是 Google 的 agentic 开发平台;**官方 CLI 存在且以 `agy` 命令分发**,CLI 与 GUI App 共享 agent 内核与设置。【官方文档】

### R2 本地 App bundle 检查(0 模型调用)

- `/Applications/Antigravity.app`:bundle id `com.google.antigravity`,CFBundleShortVersionString **2.29.0**,Electron 壳(app.asar 4.8MB)+ `Resources/bin/language_server`(170MB)/`cable_ble_scanner`/`webm_encoder`,`app-update.yml` 指向 `https://antigravity-hub-auto-updater-….us-central1.run.app/manifest/`(Google Cloud Run),URL scheme `antigravity://` —— 这是编排平台 App,自身无 `agy` 类命令行启动器【实测通过】
- `/Applications/Antigravity IDE.app`:bundle id `com.google.antigravity-ide`,**2.6.0**(product.json 内部版本 1.107.0,VS Code fork 内核版本线),`Resources/app/bin/antigravity-ide` 是标准 VS Code fork 的 CLI 启动器(转发 `out/cli.js`),实测 `antigravity-ide --version` 输出 `1.107.0 / 9e3a5da5… / arm64` —— 该入口只负责"打开 IDE 窗口/装扩展"等 VS Code CLI 语义,**不能提交 Agent 任务**,本机已建立 `~/.antigravity-ide/antigravity-ide/bin/` 符号链接并加入 PATH【实测通过】
- 常驻进程:`/Users/russell/.gemini/bin/agy --hub --hub-port=<port> --app_data_dir=antigravity --csrf_token=<已脱敏> --add-dir=/Users/russell/workingspace/snow-agent` —— App/IDE 的 hub 集成守护进程(调研期间始终存在,未干扰)【实测通过】
- 结论:两个 GUI App 都不是委派入口;真正的入口是独立分发的 `agy` CLI。

### R3 CLI 搜索与安装确认(0 模型调用)

- PATH:`antigravity` 命令不存在;**`agy` 存在于 `~/.local/bin/agy`**(208MB arm64 Mach-O,2026-11-08 安装,与官方文档安装路径一致);`agy --version` → `1.5.3`【实测通过】
- brew:`antigravity-cli` cask 1.5.9 存在、本机未用 brew 安装(cask 与本机独立安装并存无冲突);npm:registry 上的 `antigravity` 包是第三方占位符("placeholder for the haters",0.0.0),另有多个第三方生态包(`opencode-antigravity-auth`、`antigravity-claude-proxy`、`@ycodium-ai/agent-antigravity` 等)——**均非官方,一律不安装**【实测通过/社区方案】
- `agy --help`:39 个 flag + 12 个子命令(`acp`、`agent(s)`、`changelog`、`install`、`mcp`、`mic-serve`、`models`、`plugin(s)`、`remote-control`、`update`)【CLI help】
- `agy models`(本机,缓存凭据):返回 16 个模型条目(gemini-4-argon/hydrogen 低中高、gemini-3.8-flash 三档、claude-opus-5-5 与 claude-sonnet-5-5 三档、gpt-oss-120b)【实测通过】

### R4 远端 target 主机复核(0 模型调用 + E14 2 次)

- `ssh -o BatchMode=yes target`:`/usr/local/bin/agy` 存在(Linux x86_64,root 安装,**v1.1.22**),`~/.gemini/{antigravity-cli,antigravity-ide,config}` 存在;`agy models` 经 SSH 非交互直接成功(缓存凭据在远端同样可用,模型清单为 1.1.x 世代,无 gemini-4 系列)【实测通过】
- 结论:target 是已装且已登录的 agy 执行端,但版本落后(1.1.22 vs 1.5.9),存在版本坑(见 E14)。

### E1 默认权限行为(macOS 本机,1 次 turn)

- 目的:验证 headless 默认对需审批动作的处理。
- 步骤:沙盒仓库内 `agy -p "<标准 fib 任务>"`(不加任何授权参数),stdout/stderr 分开收集。
- 结果:stdout(即 response)为空;stderr 输出 `jetski: no output produced — a tool required the "write_file" permission that headless mode cannot prompt for, so it was auto-denied. Add an allow-rule under permissions.allow in settings.json (e.g. write_file(<target>)). Alternatively, re-run with --dangerously-skip-permissions`;无文件产生;后续 V5/V6 以无管道方式确认此形态 **exit 0、信封 `status:"SUCCESS"`、`response:""`、`denied_actions:[{"action":"write_file","display_name":"Edit"}]`**。【实测通过】【官方文档一致:"soft-denied: the run continues, exits 0, and prints a notice to stderr"】
- 结论:默认安全;但 soft-deny 不改变 SUCCESS 状态——完成判定不能只看 status。

### E2 成功任务主链路(macOS 本机,1 次 turn)

- 命令:`agy --dangerously-skip-permissions --output-format json -p "创建 fib.py 实现 fib(n),创建 test_fib.py 含 2 个断言,运行 python3 -m pytest -q 确认通过。完成后只输出 DONE。"`,cwd=沙盒仓库。
- 结果:**exit 0,22 秒**;信封 `{"conversation_id":"f46e4d1a-…","status":"SUCCESS","response":"DONE\n","duration_seconds":16.1,"num_turns":1,"usage":{input 15800, output 552, thinking 314, cache_read 21170}}`;`fib.py`/`test_fib.py` 创建,Snow 侧复跑 `python3 -m pytest -q` → `1 passed`;git 仅新增未跟踪文件。【实测通过】

### E3 会话恢复(macOS 本机,1 次 turn)

- 命令:`agy --dangerously-skip-permissions --output-format json --conversation f46e4d1a-… -p "列出你上一轮创建的两个文件名,一行一个,不要做任何修改。"`
- 结果:exit 0;**同一 conversation_id**;`num_turns:2`;response 正确列出 `fib.py`、`test_fib.py`,未做修改。【实测通过】

### E4 取消(macOS 本机,约 1.5 次 turn)

- E4a:任务跑在 `gtimeout 240 agy …` 之下,12 秒时对 **gtimeout 的 PID** 发 SIGINT。结果:agy 未被中断,任务照常完成(exit 0、`status:SUCCESS`、duration 28.6s,产物 big.py 299 行)。→ **取消信号必须直达 agy 本体 PID,经 `timeout` 包装转发不可靠**。【实测通过】
- E4b:直接后台启动 `agy … &`(拿到 agy 真实 PID),10 秒时 `kill -INT <agy-pid>`。结果:5 秒内退出,`wait` 退出码 **1**;信封 `{"status":"ERROR","error":"interrupted","finished_reason":"interrupted",…}`;stderr `error: interrupted`;无孤儿进程(`pgrep` 复核);当时尚未产生文件写入,中断后亦无新增。【实测通过】
- 结论:取消可行且状态机器可读;代价是中断点之前的 token 已消耗。

### E5 失败区分:无效模型(macOS 本机,0 次 turn)

- 命令:`agy -p "hi" --model does-not-exist-model --output-format json`。
- 结果:exit **1**;信封 `status:"ERROR"`、`error:"invalid model selection …: model does-not-exist-model is not recognized …"` 并附完整可用模型清单;stderr 同文。【实测通过】【官方文档一致:"headless mode doesn't silently fall back … exits non-zero with an ERROR status"】

### E6 原生超时(macOS 本机,1 次 turn 中断)

- 命令:`agy --dangerously-skip-permissions --output-format json --print-timeout 10s -p "详细解释快速排序并写一个 100 行的示例文件 qs.py"`。
- 结果:exit **3**;信封 `status:"ERROR"`、`error:"print timeout after 10s with the turn still in progress; the response is partial"`、**`finished_reason:"print_timeout"`**;stderr 含 `AGY_ERROR:{"short_error":…,"status":"DEADLINE_EXCEEDED","retryable":false,"reason":"print_timeout"}`;`qs.py` 未创建(无半成品落盘)。【实测通过】

### E7 无 TTY / 父进程脱离 / 最小环境(macOS 本机,1 次 turn)

- 命令:`env -i HOME=… PATH=… TERM=dumb nohup agy --dangerously-skip-permissions --output-format json -p "只做一件事:创建 note2.txt 内容为 detached-ok。不要运行命令。" & disown`(启动 shell 随即退出)。
- 结果:25 秒后进程已退出,信封 `status:"SUCCESS"`;`note2.txt` 内容 `detached-ok`。→ 无 TTY、无图形会话依赖、父进程死亡不影响执行;这正是 Snow Daemon 的调用形态。【实测通过】

### E9 细粒度权限验证(macOS 本机,约 7 次小 turn)——负面结论

- 目的:验证官方文档主推的 `permissions.allow` 规则能否在 headless 放行工具,替代全放行。
- 变体与结果(全部 soft-deny,`denied_actions` 记录 write_file,文件未创建):
  - V3:会话级 `--settings <文件>`(规则 `write_file(/abs/path/note.txt)`)→ 拒;
  - V5:内联 `--settings '{"permissions":{"allow":["write_file(/abs/path)"]}}'` → 拒;
  - V4:项目级 `.gemini/settings.json`(规则含 `write_file(note.txt)`、绝对路径、`write_file(*)` 三种形态)→ 拒;
  - V7:**全局** `~/.gemini/antigravity-cli/settings.json` 追加 `write_file(/tmp/snow-delegate-research/antigravity-local/)`(先备份后恢复)→ 拒;
  - V6:`--mode auto`(不加规则)→ 拒。
- 佐证:stream-json `init.permission_mode` 实测为 `request-review`(E9b),即 CLI 会话继承的是 Request Review preset(App 设置同步);1.5.3 的 headless 在该 preset 下对 allow 规则不生效,与社区反馈"allow 规则加载但不总是阻止审批"一致【社区方案】。global settings 的既有规则 `command(agy)`/`command(ls)` 均为用户此前交互会话所加,未在本次实验中验证其 headless 效果(避免扩大全局配置改动)。
- 结论:**v1.5.3 headless 无人值守唯一实测可行授权 = `--dangerously-skip-permissions`**;细粒度规则留待新版复测(inspectCapabilities 应做探针)。【实测通过(负面)】

### E9b cwd 与事件流佐证(macOS 本机,1 次 turn,被拒)

- `agy --settings <文件> --output-format stream-json -p "<fib 任务>"`:首行 `init` 事件 `{"cwd":"/tmp/snow-delegate-research/antigravity-local","tools":[60 个,含 ask_permission、run_command、write_to_file…],"permission_mode":"request-review"}`;两条 `step_update(step_type:"tool",tool_name:"write_file")` 均被拒;末行 `result.status:"SUCCESS"`、response 空。→ 证明 cwd 正确透传 + 事件流可实时观察工具级进度。【实测通过】

### E10 沙盒开关(macOS 本机,1 次 turn)

- `agy --dangerously-skip-permissions --sandbox --output-format stream-json -p "运行 shell 命令 echo sandbox-probe 然后输出 OK"`:exit 0,init `permission_mode:"always-proceed"`,`run_command(echo sandbox-probe)` 执行(出现两次工具步,其中一次为重试),`result.status:"SUCCESS"`、response `OK`。【实测通过】

### E11 结构化输出(macOS 本机,1 次 turn)

- `agy -p "检查当前目录下 fib.py 是否存在且包含 fib 函数,按 schema 返回。" --output-format json --json-schema '{"type":"object","properties":{"file_exists":{"type":"boolean"},"has_fib_fn":{"type":"boolean"},"notes":{"type":"string"}},"required":["file_exists","has_fib_fn"]}'`
- 结果:exit 0,`structured_output:{"file_exists":false,"has_fib_fn":false,"notes":"当前目录下未找到 fib.py 文件。"}`——与真实目录状态一致(此前实验已删)。→ Snow 可用 schema 强制机器可读判定字段。【实测通过】

### E12 崩溃恢复(macOS 本机,2 次 turn)

- 步骤:stream-json 启动 300 行 big.py 任务 → 7 秒时从 `init` 事件取到 `conversation_id=2a685492-…` → `kill -9` → exit 137、无孤儿、无半成品文件 → `agy --dangerously-skip-permissions --conversation 2a685492-… -p "继续完成上一个任务…"`。
- 结果:exit 0,`status:"SUCCESS"`,**同一 conversation_id**,`big.py` 300 行完整(`# line 1` … `# line 300`)。【实测通过】

### E13 任务输入通道(macOS 本机,2 次 turn)

- 纯 stdin:`printf '…' | agy --print` → exit 2 `flag needs an argument: -print`;`--print -p "$(cat 文件)"` → exit 2 并提示 `--print took "-p" as its prompt…`(flag 用法陷阱)【实测通过】
- argv 大文本:`agy -p "$(cat 63KB 方案文件)"` → exit 0,回复"收到"【实测通过】
- stream-json stdin:24 万字符级 content → 进程正常,agent 自述"长度超限已被截断"【实测通过】
- 结论:长方案走 argv(<60KB 级)或落盘后让 agent 读文件;超大内容分块。【个人推断(分块策略)】

### E14 SSH 非交互真实任务(Linux 远端 target,2 次 turn)

- E14a:`ssh -o BatchMode=yes target 'cd /tmp/agy-ssh-test && timeout 120 agy --dangerously-skip-permissions --output-format json -p "只做一件事:创建 note.txt 内容为 ssh-target-ok。…"'` → `status:"SUCCESS"`、回复 `DONE`,但 `note.txt` 落在 **`/home/russell/note.txt`** 而非 cwd(v1.1.22 的 workspace/cwd 处理缺陷);测试残留已清理。【实测通过】
- E14b:改让 agent 执行显式 shell 命令(`echo ssh-target-ok > /tmp/agy-ssh-test/note2.txt` 并 `cat` 验证)→ exit 0、SUCCESS、文件落在指定绝对路径。→ SSH BatchMode 无 TTY 非交互链路成立;版本坑确认:必须升级 target 至 1.5.x 或强制 agent 用绝对路径产物约定。【实测通过】

### E15 无头 `/goal` 目标循环能力核查(macOS 本机,1 次 turn + 二进制/help 核查)

- 目的:确认 `agy -p` 无头模式是否支持 `/goal` 长任务自驱动循环及其停止判据。
- 证据与结果:
  - CLI help 与内置 changelog(v1.1.9 / v1.0.14):`-p` 模式默认展开斜杠命令与 Skill(可通过 `--disable-slash-commands` 关闭);v1.0.14 起移除 `/goal` 最大续跑轮数上限,允许持续运行至完成或取消;v1.4.8+ 修复了从带活跃 `/goal` 会话 fork 子会话时的继承停止问题。【CLI help+官方文档】
  - 内核符号与状态机(`agy` 二进制核查):`/goal` 激活 `cortex_pb.GoalState`(`STATE_ACTIVE` / `STATE_COMPLETED` / `STATE_CANCELLED`,含 `goal_text`、`start_step_index`、`continuation_count`),并挂载 `NewGoalStopHook`(`goal_stop_hook.go` / `buildReminderMessage`)。当单轮结束但未输出完成标记 `<!-- GOAL_COMPLETE -->` 或取消标记 `<!-- GOAL_CANCELLED -->` 时,Stop Hook 拦截停止并自动续跑下一轮。【实测通过(二进制核查)】
  - 无参探针实测:`agy -p "/goal" --output-format json` → exit 0,打印模式成功展开 `/goal` 指令,模型因未提供具体目标回复提示并输出 `<!-- GOAL_CANCELLED -->` 收尾。【实测通过】
  - 只读斜杠命令零配额直出:`agy -p "/help" --output-format json` → `num_turns:0`、`total_tokens:0`,直接返回 `command.data.commands` 结构化列表(`agents`/`changelog`/`config`/`credits`/`effort`/`help`/`hooks`/`model`/`permissions`/`plugin`/`skills`/`usage`)。【实测通过】
- 结论:`agy -p "/goal <具体目标>"` 在无头委派下原生可用;但 `<!-- GOAL_COMPLETE -->` 仍属模型自评信号,不能替代 Snow Validate,且必须配合 `--print-timeout` 防无限循环。

### E16 目录信任复测(1.6.1,独立 HOME)

- 在隔离的 `HOME` 环境下复测 `agy` 1.6.1:无头 `-p` 模式在全新 git 与非 git 目录(`start` 与 `--conversation` `resume`)均自动跳过 TUI 的工作区信任提示;未受信任仓库中的定制项(如 `.agents/hooks.json`)仅被静默抑制,不阻塞任务执行【实测通过】。
- 企业管理员策略将 `NonWorkspaceAccess` 设为 `false` 时,会限制对工作区外目录的访问(属托管策略边界,需在企业环境中留意)。

## 4. 最小可复现 Demo

前置:`agy` 在 PATH 且本机完成过一次交互式登录(缓存凭据存在,`agy models` 10 秒内出清单即通过);在**专用沙盒 git 仓库**内运行。以下脚本 macOS/Linux 通用(macOS 无 timeout 用 gtimeout):

```bash
#!/usr/bin/env bash
# snow-agy-demo.sh —— agy 委派最小 Demo:提交 → 观察 → 判定 → 恢复
set -euo pipefail
REPO=/tmp/snow-delegate-research/antigravity-local   # 专用沙盒仓库
cd "$REPO"

# 1) startTask:无头提交(当前版本唯一可靠的无人值守授权 = skip-permissions)
agy --dangerously-skip-permissions --output-format stream-json \
    --print-timeout 15m \
    -p '创建 fib.py 实现 fib(n),创建 test_fib.py 含 2 个断言,运行 python3 -m pytest -q 确认通过。完成后只输出 DONE。' \
    >events.ndjson 2>stderr.log &
AGY_PID=$!

# 2) observeTask:init 事件即含 conversation_id(启动数秒内可得)
CONV=$(python3 -c 'import json,sys;f=open("events.ndjson");print([json.loads(l)["init"]["conversation_id"] for l in f if json.loads(l).get("event")=="init"][0])')

# 3) 等待结束并判定(exit:0=跑完 1=中断 2=用法错 3=超时)
wait $AGY_PID; EXIT=$?
RESULT=$(python3 -c 'import json;print([json.loads(l)["result"] for l in open("events.ndjson") if json.loads(l).get("event")=="result"][-1])' 2>/dev/null || echo '{}')

# 4) getResult:status 只是"轮次完成",产物必须 Snow 自验
python3 -m pytest -q                       # Validate 步骤:复跑测试
git status --short                         # 产物核对

# 5) 恢复示例(中断/崩溃后):agy --dangerously-skip-permissions --conversation "$CONV" '继续完成上一任务'
```

关键约定:① 取消对 `$AGY_PID` 发 SIGINT(预期 exit 1 + `finished_reason:"interrupted"`),不要经 `timeout` 包装转发;② `--print-timeout` 用作无僵死兜底;③ stderr 与 stdout 分流(诊断/权限通知在 stderr)。

## 5. Snow Adapter 接口草案

- **进程所有权**:Snow spawn `agy -p`(前台,Snow 持有 PID,可 SIGINT);后台长任务由 Snow 生成 `nohup` wrapper(E7 形态),退出码与事件落盘。**禁止把 agy 放在 `timeout`/`gtimeout` 之后再用信号取消**(E4a 失效),外层超时只作为 SIGKILL 兜底。
- **inspectCapabilities**:① `agy --version`(≤1.1.x 直接降级不可用:cwd 缺陷,要求 ≥1.5.x);② `agy models` 探针(成功=缓存凭据可用;输出 `authentication required`/报错=需人工交互登录);③ 权限规则探针(每次版本升级后跑一次 V3 形态的最小写文件用例,判断 allow 规则是否已生效,生效才启用细粒度授权模式);④ 确认目标目录是专用沙盒仓库(skip-permissions 的前提)。
- **startTask(input, cwd, sessionPolicy)**:命令模板 `agy [--dangerously-skip-permissions] --output-format stream-json --print-timeout <T> -p <prompt>`,进程 cwd=项目路径(agy 无 `--cwd` flag,cwd 即工作区);stdin 显式 `</dev/null`。`sessionPolicy=fresh`(默认)/`resume:<conversation_id>`(追加 `--conversation <id>`)。启动后从首行 `init` 事件解析 `conversation_id` 作 Snow 侧 task 标识(启动即得,无需等结束)。输入超 60KB 时落盘文件并在 prompt 中引用路径。对复杂长任务,可将 prompt 构造为 `"/goal <目标与验收条件(引用落盘方案路径)>"` 启用内置 `GoalStopHook` 自驱动循环(此时禁止传 `--disable-slash-commands`,且必须设 `--print-timeout <T>` 作时长上限)。暂不启用:`--project`/`--new-project`(云端项目概念,未实测)、`--remote-agent`/`--remote-control`(需 hub 基础设施,未实测)、`agy acp`(ACP stdio 服务器,未实测,未来可做长会话通道)。
- **observeTask**:流式读 NDJSON:`init` → `step_update`(step_type=tool 可展示工具级进度)→ `result`;同时收集 stderr(权限通知/诊断)。后台模式改读落盘 events 文件尾部。
- **getResult**:`result` 事件(同 JSON 信封):`status`、`response`、`denied_actions`、`usage`(额度感知)、`finished_reason`;**判定规则:`status=SUCCESS` 只代表轮次完成**——若 `denied_actions` 非空或 `response` 为空,或 Snow Validate(git diff/测试复跑/产物存在性)不过,一律不得标 completed、不得放行 B→C 队列。
- **cancelTask**:对 agy 真实 PID 发 SIGINT → 预期 exit 1 + `finished_reason:"interrupted"`;5 秒未退再 SIGTERM;`pgrep -f 'agy'` 复核无孤儿(实测无孤儿残留)。
- **recoverTask**:凭 conversation_id `--conversation` 续跑(E12 实测 SIGKILL 后可恢复);恢复 prompt 要求 agent 先检查当前文件状态再续做;版本 ≥1.5.x 前提下恢复后的写入位置正确。
- **错误映射**:exit 0 + SUCCESS + denied_actions 非空 → `permission_blocked`(暂停队列,不重试硬闯);exit 1 + `finished_reason:interrupted` → `cancelled`;exit 1 + error 含 "invalid model" → `cli_usage_error`;exit 2 → `cli_usage_error`(Adapter bug);exit 3 + `finished_reason:print_timeout` → `timeout`(可重试);error 含 `authentication required`(官方承诺形态,未实测)→ `auth_expired`(阻断队列等人工登录);turn 内完成但 Validate 失败 → `task_failed`(进 Router 分类,可切换目标)。
- **缺失项**:无服务端任务对象/任务号查询(状态=进程+事件文件);无额度余量查询接口(仅 usage 统计);细粒度权限 headless 失效(E9);无 `--cwd` flag(靠进程 cwd,Adapter 必须双写 cwd 与产物校验路径);登录态健康无专门查询命令(用 `agy models` 代偿)。

## 6. 跨设备适配结论

> **历史调研快照**：Snow 已移除跨设备配对链路，当前委派仅在本机执行；本节仅保留早先调研记录。

主力机 Daemon 持有项目与登录态、备用机经 SSH 提交的模式**可行且已实测**:① 本机 nohup+`env -i` 脱离父进程、无 TTY 完成(E7);② 远端 target(Linux)SSH BatchMode 非交互下缓存凭据可用且真实任务跑通(E14);两者都不需要图形会话、锁屏解锁或终端 TTY。约束:① 每台执行机必须先完成一次**交互式** `agy` 登录(缓存凭据机制,官方文档明示 headless 不做登录流程)【官方文档】;② **版本一致性问题已实测成坑**:1.1.22 写文件落 $HOME,1.5.3 正确——执行机应使用 1.5.3 及以上版本(Snow 的 `delegate targets` 只展示版本号、不设门槛),并对每台机器跑产物位置探针;③ CLI 与 GUI App 共享设置(App 内改 preset/权限会同步影响 headless 行为,官方 overview 明示 shared settings sync)【官方文档】,用户在 IDE 里的权限调整可能改变无人值守行为,Adapter 探针应在提交前跑;④ 备用机 SSH 提交与主力机本机提交共用同一 Adapter,仅 execution host 不同;本机 `agy --hub` 常驻进程(App/IDE 集成)与 CLI 并存无冲突(调研期间共存)。

## 7. 无人值守风险清单

1. **假完成(最高优先)**:`status=SUCCESS` + 回复 "DONE" 但工具被拒(E1/V5/V6)或产物写错位置(E14a);必须 Validate 产物,`denied_actions` 非空即挂起。
2. **无人值守授权单点**:细粒度 allow 规则 headless 失效(E9),只能 `--dangerously-skip-permissions` → agent 获全量工具权限(文件系统+网络+browse),必须限定专用沙盒仓库,禁止指向真实业务仓库。
3. **timeout 包装陷阱**:SIGINT 发给 `timeout` 父进程不生效(E4a),取消逻辑必须直达 PID;监控脚本若用 `timeout` 兜底需在外层 kill 进程组。
4. **登录过期**:过期后行为(官方:直接报 `authentication required` 不挂起)未实测【未验证+障碍:不清除用户登录态】;恢复需人工交互登录,Snow 应识别后挂起队列而非重试。
5. **额度/限流**:429/额度耗尽形态未实测【未验证+障碍:预算内未触发】;usage 字段可做额度感知输入;官方有 AI credits 机制【官方文档】。
6. **大输入截断**:stream-json stdin 24 万字符被截断且 agent 可能继续作答(E13),长方案必须走文件;argv 63KB 实测安全。
7. **版本漂移**:1.1.x→1.5.x 行为差异已实证(cwd、模型清单);brew cask(1.5.9)与本机独立安装(1.5.3)并存,`agy update` 子命令存在但 brew 安装时被接管——升级路径要在 inspectCapabilities 里固化。
8. **设置同步面**:GUI App 改权限 preset(Request Review 等)会同步影响 CLI headless(E9b 实测 `request-review` 即来自共享设置);用户白天在 IDE 的操作可能改变夜间无人值守行为,提交前探针兜底。
9. **hub 进程信息暴露**:`~/.gemini/bin/agy --hub` 命令行携带 csrf_token(ps 对同用户可见)——本机单用户场景风险低,多用户机器不建 enclave;已脱敏记录。
10. **响应文本不可信**:agent 总结性回复(E2 "DONE"、E11 schema 产物)与工具轨迹(stream-json)需交叉验证;schema 输出(E11)可显著降低误判,推荐固定工作流末轮用 `--json-schema` 收判定字段。
11. **完成误判的第二形态**:soft-deny 时 exit 0 且 SUCCESS,只看退出码会放行坏任务——判定必须三路合一(exit + 信封字段 + 产物 Validate)。
12. **无服务端任务状态**:进程被第三方清理(如用户 reboot)后,只有本地 conversations 目录可证会话存在,无法查询服务端任务状态;恢复依赖 conversation_id 由 Snow 持久保存。

## 8. 最终建议

- **纳入 `delegate targets` 可用列表**(条件支持档):条件为 ① `agy --version` 可执行(版本只作展示;1.5.3 之前有写错目录的缺陷,由使用者判断);② `agy models` 探针通过(登录态在);③ 任务仅在 Snow 管理的专用沙盒仓库内运行;④ 工作流 Validate 步骤复跑测试/核对产物后才允许标 completed。
- **允许的自动模式**:沙盒仓库内 `agy --dangerously-skip-permissions --output-format stream-json --print-timeout <T> -p <prompt>` + 事件落盘;中断/崩溃后经 `--conversation` 恢复;末轮用 `--json-schema` 收结构化判定字段。
- **不能自动承诺的行为**:① 不得在非沙盒仓库/用户真实项目上以 skip-permissions 运行(细粒度权限修复前,这是硬边界);② 不得凭 `status=SUCCESS` 或 agent 回复文本放行 B→C 队列;③ 鉴权/额度类错误挂起等待人工,不自动重试;④ `--project`/`--remote-agent`/`agy acp`/全局权限规则等未实测能力不进核心链路。
- **GUI 半自动模式**(可选,人工参与):用户在 Antigravity App/IDE 中手动批准 Snow 准备好的任务不现实(App 无外部任务投递接口);现实半自动路径是 Snow 把方案文件写入沙盒仓库并生成一条现成的 `agy -p` 命令,用户人工执行并在 IDE 里审查产物——Snow 只负责准备与验证,不承诺执行。
- **后续补测项**(不阻塞接入):新版 CLI 的 allow 规则 headless 修复探针(E9 复测)、429 限流真实事件、`authentication required` 真实形态、`agy acp` 长会话通道、`--remote-agent` 跨设备远程执行、target 升级到 1.5.x 后复测 cwd 行为。
