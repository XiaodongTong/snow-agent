# snow-agent 使用指南

snow-agent 在本机执行一次性与可复用命令，并把开发方案委派给本机原生编码 Agent（Snow / Codex / OpenCode / Claude Code / Antigravity CLI / ZCode / Cursor）持久执行：同一交付分支的任务串行排队，Agent 独立实现并自测，通过 CLI 受控提交 Git。内置 Agent Loop（`agent` 命令组）直接与配置的模型对话并驱动工作区文件工具，无需 daemon。

所有命令都有离线分层 `--help`，`--json` 输出机器可读结果。本指南按工作流展开：先跑通命令，再看字段和错误处理。

## 通用约定

- **命令名**：安装后 `snow` 与 `snow-agent` 指向同一 CLI（帮助与示例统一写 `snow-agent`，可互换）。
- **帮助**：任何层级 `--help`，如 `snow-agent delegate submit --help`；加 `--json` 输出机器可读的能力对象（`snow-agent delegate submit --help --json`）。帮助离线可用。
- **结构化结果**：子命令支持 `--json`（放在子命令路径后），stdout 输出恰好一个 JSON 对象，成功为 `{"schema_version":1,"ok":true,...}`，失败为 `{"schema_version":1,"ok":false,"error":{"code","message","next_steps"}}`。
- **退出码**：确认的业务退出码原样保留；Snow 自身失败为 1；超时或中断等结果不确定为 2。
- **配置**：正式安装默认存储在 `~/.snow-agent/`，从源码仓库直接运行（开发态）默认存储在 `~/.snow-agent-dev/`（POSIX 目录 0700、文件 0600，Windows 沿用用户目录 ACL），均可用环境变量 `SNOW_AGENT_CONFIG_DIR` 覆盖。

### Windows

在 Windows 10 1903+ 或 Windows 11 上使用 Windows Terminal 和 PowerShell。也可以使用提供 ConPTY 和 VT 的终端。旧控制台若不能启用 VT，交互入口返回 `terminal_unsupported`。非交互命令可从其他壳层启动。配置默认位于 `$HOME\.snow-agent`，开发态位于 `$HOME\.snow-agent-dev`。自定义配置目录应只允许当前用户访问。

```powershell
py -m pip install snow-agent
snow doctor --only env --json
snow agent chat
snow exec -- python -c "print(123)"
```

聊天、`agent run`、Goal 验收命令与子 Agent 的 `Bash` 工具优先使用 `pwsh`，缺失时使用 `powershell.exe`。命令采用 PowerShell 语法，例如 `Get-ChildItem -Force` 和 `Get-Content -LiteralPath '.\说明.txt' -Encoding UTF8`。工具不加载个人配置，按 UTF-8 读写管道。工作区隔离和 coding 委派需要 Git for Windows。第三方 Agent 的安装、登录和系统依赖按各产品要求配置，可用 `snow doctor --only adapters --json` 检查。

本地会话与 Steer 使用私有文件记录回环端点，包含鉴权令牌，不能分享或上传。停止 Daemon 用 `snow daemon stop`，已执行的 Worker 可以继续完成任务。

pip 安装若因正在使用的 `snow.exe` 出现 WinError 5 或 32，关闭相关进程后在同一环境运行 `python -m snow_agent upgrade` 或 `python -m pip install --upgrade snow-agent`。ZIP 安装应将完整的新版本解压到新目录并切换 PATH。

## 更新安装

`snow upgrade` 把当前这条命令所属的安装更新到 PyPI 最新稳定版。`snow-agent upgrade` 与它相同。

```bash
snow upgrade                 # 有新版本则安装；已是最新则不改动
snow upgrade --check         # 只比较版本
snow upgrade --check --json
```

- `pip` 安装使用当前解释器的 `python -m pip install --upgrade snow-agent`（用户目录安装加 `--user`；解释器被标记为外部管理时加 `--break-system-packages`）。`pipx` 安装执行 `pipx upgrade snow-agent`。`uv tool` 安装执行 `uv tool upgrade --reinstall-package snow-agent snow-agent`，该参数隐含对 snow-agent 缓存的强制刷新，避免刚发布的版本被 uv 缓存挡住；安装时被精确 pin 在某个版本（`uv tool install snow-agent==X.Y.Z`）的，改用 `uv tool install --reinstall-package snow-agent snow-agent@latest` 重装并解除 pin。
- 版本检查只访问 `https://pypi.org/pypi/snow-agent/json`，不接受包名、版本号或索引 URL，也不使用 sudo。代理与 curl 相同：已设置时用 `https_proxy`/`HTTPS_PROXY`，否则用 `all_proxy`/`ALL_PROXY`；`no_proxy`/`NO_PROXY` 命中的主机直连。这些变量都没有时使用系统代理（macOS 系统配置、Windows Internet 设置）。代理 URL 可以是 `http`、`https`、`socks4`、`socks4a`、`socks5` 或 `socks5h`，没有写明协议时按 HTTP 代理。
- TLS 校验保持开启，信任与安装器一致：pip、pipx 和 uv 信任操作系统证书库，版本检查同样信任它（企业网络把 TLS 拦截代理的根证书放在系统证书库里，所以 `pip install --upgrade snow-agent` 能通）；另外叠加安装器被配置的 CA 包：`SSL_CERT_FILE`、`SSL_CERT_DIR`（OpenSSL 与 uv 读取），`PIP_CERT` 以及 pip 配置文件里的 `cert`（pip 与 pipx 读取），`REQUESTS_CA_BUNDLE`、`CURL_CA_BUNDLE`（pip 经 requests 读取）。路径不存在或读不出的 CA 包被跳过，其余信任照常生效。版本检查不需要单独配置。模型请求、WebFetch 与 WebSearch 共用这套信任（`core/tls_trust.py`）：Windows 与 macOS 信任操作系统证书库，其余平台取 OpenSSL 的系统根证书，机器上没有任何系统证书库时（如未安装 `ca-certificates` 的 Linux 容器）回退到随包的 Mozilla 根证书；证书与主机名校验始终开启。
- 读不到 PyPI 时错误码是 `upgrade_check_failed`。`details.reason` 是底层失败原因（证书错误、连接被拒绝、隧道状态行等），URL 里的用户名和密码会去掉，不只给出异常类名。当前安装可以原地升级时，`next_steps` 还会给出安装器自己的升级命令（如 `python -m pip install --upgrade snow-agent`），供只有安装器能连上索引的网络直接使用。
- 源码 editable、本地路径或 VCS 安装不会被 PyPI 包覆盖。`uvx` / `uv tool run` 没有持久安装；发现新版本时返回 `upgrade_ephemeral`，下一步是 `uvx --refresh snow-agent`，或先 `uv tool install snow-agent`。
- 安装成功后当前进程仍是旧版本，需要新开一条命令。daemon 正在运行时，先 `daemon stop` 再 `daemon start`，调度器才会用新代码；已经在跑的 Worker 会把当前轮次跑完。
- `--json` 成功对象包含 `version`、`latest_version`、`installed_version`、`update_available`、`updated`、`installer`、`can_upgrade`、`blocker`、`checked_only`、`restart_required`、`daemon_running`、`next_steps`。有新版本但不能自动替换时，`--check` 仍成功退出，`can_upgrade` 为 false，`blocker` 为 `upgrade_editable`、`upgrade_unmanaged`、`upgrade_ephemeral`、`upgrade_not_installed` 或 `upgrade_tool_missing`。

## 初始化

```bash
snow-agent init              # 创建用户级配置（已存在则跳过）
```

## 可选：向各 Agent 安装 snow Skill

会加载 Skills 的调用方往往不知道 snow-agent 的存在。`skill` 安装发现用 Skill（名字 `snow`），列出支持的 `--agent` 取值，并引导调用方通过各命令的 `--help` 使用委派。用户明确要求委派、交给其他 Agent 或交到后台执行时，调用方才提交任务。查询任务或起草方案不包含提交权限。方案文件独立描述需求、约束和验收，目标 Agent、模型与工作流在提交时指定。对 `--workflow coding`（含省略工作流时的默认 `coding`），Skill 指导调用方在 `delegate submit` 成功并取得任务 ID 后即完成委派。任务 ID 只证明任务已提交。多项工作直接继续提交，最后将提交成功的任务 ID 告知用户，默认不跟踪、轮询或等待目标 Agent 执行，也不自动用 `task list/show` 检查进度；`task` 命令保留用于用户主动查询或管理任务。CLI 可以直接使用。安装时只替换 [Skill 模板](../src/snow_agent/skills/snow/SKILL.md) 中的委派目标占位符。

```bash
snow-agent skill                         # 安装到所有外部目标（八个名字、五个文件）
snow-agent skill snow                    # 查看内置 Skill，状态为 builtin，无需安装
snow-agent skill grok                    # 只装 Grok Build；与 Codex 共用同一文件
snow-agent skill codex opencode --json   # 多个 Agent；结构化结果
```

| Agent | 写入路径 |
| --- | --- |
| `codex` | `~/.agents/skills/snow/SKILL.md`（与 `cursor`、`grok`、`grok-build` 共用） |
| `opencode` | `~/.config/opencode/skills/snow/SKILL.md` |
| `claude-code` | `~/.claude/skills/snow/SKILL.md` |
| `antigravity` | `~/.gemini/config/skills/snow/SKILL.md` |
| `zcode` | `~/.zcode/skills/snow/SKILL.md` |
| `cursor` / `grok` / `grok-build` | `~/.agents/skills/snow/SKILL.md`（与 `codex` 共用，Grok Build 会扫描该目录） |

默认安装按八个名字返回八条结果，共写入五个文件。同一路径在一次调用里只写入一次；`created` / `updated` 由写入前该文件是否存在决定，共用该路径的所选 Agent 状态相同，与参数顺序无关。`installations` 按所选 Agent 返回 `agent`、`path`、`status` 和 `shared_with`（同一路径上的其他受支持 Agent；独立路径为空数组）。共享关系来自路径映射，不限于本次选择，也不探测对方程序是否安装。例如 `codex.shared_with` 为 `["cursor", "grok", "grok-build"]`。只选择一个名字时也标明共用路径，安装结果仅报告所选名字。

文本输出按所选 Agent 数汇总。首次默认安装里的共享项为：

```text
Installed snow Skill into 8 agent(s):
  codex: ~/.agents/skills/snow/SKILL.md (created; shared with cursor, grok, grok-build)
  cursor: ~/.agents/skills/snow/SKILL.md (created; shared with codex, grok, grok-build)
```

实际输出还包含其余六个名字的路径与状态，以及 next 指引。Skill 正文仍列出全部可委派目标。重复执行覆盖同名 `SKILL.md`（文件已存在时状态为 `updated`）。未知 Agent 在任何写入前失败。

## 一次性执行与可复用命令

`exec` 与 `command` 在本机同步执行命令：

```bash
# 本地执行，无需任何配置；-- 后面的 argv 原样传递，不走 shell
snow-agent exec -- git status
snow-agent exec --cwd /workspace/repo --timeout 30s --json -- git status

# 反复调用的 CLI 注册后复用
snow-agent command add meishi --bin /opt/homebrew/bin/meishi
snow-agent command check meishi                    # 只做本机解析与可执行性检查
snow-agent command run meishi -- unread            # 按注册配置执行
```

`--json` 时 stdout 只有一个结果对象（含 exit_code、stdout/stderr、truncation 标记与 error）。

## 委派：把开发方案交给原生 Agent 持久执行

委派把一份方案（plan）变成持久异步任务：原生 Agent（Snow / Codex / OpenCode / Claude Code / Antigravity CLI / ZCode / Cursor）在独立会话中校准方案、实现并自测，再由同一会话上报 commit message，通过 CLI 提交 Git，全程不依赖调用方在线。

### 1. 启动调度并确认目标可用

```bash
snow-agent daemon start      # 后台单实例调度器；已运行则原样报告
snow-agent delegate targets  # 列出本机可用的委派目标
```

`delegate targets` 列出全部已交付名字及可用状态。未安装、可执行文件无法运行或未登录时给出 `unavailable_reason`。目标的版本号只作为探测信息展示，不参与可用性判断：Snow 按 CLI 自身暴露的能力选择参数面，不维护已验证版本清单，目标升级后无需等 Snow 更新基线。三个 Grok Build 名字共用同一次探测，`task list` 和 `task show` 显示任务提交时填写的名字。

| 目标 | 探测要求 | 执行差异 |
| --- | --- | --- |
| `codex` | 已安装且 `codex --version` 可执行、`codex login status` 已登录 | 以 `--dangerously-bypass-approvals-and-sandbox` 关闭审批与沙箱（与本机人工全权限用法一致），任务目录经 `--add-dir` 注入，启动与续接均传 `--skip-git-repo-check`（覆盖 `free` 流程的非 git 目录） |
| `snow` | 本机已配置默认模型，可读取其密钥 | 直接使用内置 Agent，探测只检查本机配置，不请求模型服务 |
| `opencode` | 已安装、已存储登录凭据 | 无凭据会静默落到匿名免费模型，故探测明确拦截；启动显式传 `--auto` 自动批准 ask（与人用全权限一致，不依赖配置白名单）；模型由登录凭据自动选择。2.x 起 CLI 命令都经 OpenCode 的后台 service 执行，冷启动时首个命令可能阻塞约两分钟，探测与目录查询会等待 service 就绪而不误报不可用 |
| `claude-code` | 已安装、`claude auth status` 已登录 | 鉴权复用本机 `claude` 配置的登录态；以显式 `--permission-mode bypassPermissions` 全放行执行 |
| `antigravity` | 已安装、`agy` 有可用凭据 | 以 `--dangerously-skip-permissions` 全放行执行。1.5.3 之前的版本会把文件写到工作目录之外，探测只展示版本号，是否使用旧版本由使用者判断 |
| `zcode` | ZCode Desktop 内置 CLI、`node` 运行时、桌面账号凭据及已连接的 Coding Plan；使用任务独立配置的最小 ping 通过 | 使用桌面选择、任务配置或显式指定的模型。可用 `--model` 和 `--reasoning` 覆盖单个任务。Windows 路径发现会查找用户及系统的 ZCode 安装目录，但账号运行时当前仍需要完整的 macOS Desktop 安装；非标准 CLI 位置用 `SNOW_ZCODE_CJS_PATH` 指定，但须保留对应 Desktop 资源目录。ping 消耗一次最小模型调用 |
| `cursor` / `grok` / `grok-build` | Grok Build 与日期版 Cursor Agent CLI 任一。使用 `grok login`、`XAI_API_KEY`、旧版 `CURSOR_API_KEY`，或 CLI 自身报告的 API key 用法。 | 优先 `SNOW_GROK_AGENT_PATH`、`SNOW_CURSOR_AGENT_PATH`，否则按 `grok`、`cursor-agent`、`agent` 查找。版本横幅可读时按横幅区分两个版本，横幅无法识别时沿用文件名或覆盖变量所指的版本；只有 PATH 上的 `agent` 必须给出可识别的指纹。两个版本均以 `--print --trust --workspace <项目>` 自动信任委派工作区。Grok Build 可将该目录记为受信任，后续交互会话也会沿用。工具执行使用 `--force`，Grok Build 另传 `--always-approve`。 |

ZCode 使用实时 Start Plan 余额接口判断免费模型，不用 `coding-plan-cache.json` 决定可用性，也不按固定夜间时段推断。授权模型只来自有效套餐的 `model:` capabilities，并按生效目录做大小写无关归一；目录里有而余额没授予的 ID 不会进入实时列表，显示名只用于呈现。余额记录里的 `remaining_units` 若明确为 0，则该授予当前不可用，并可用 `expires_at` 表示刷新时点。ZCode 优先使用当前账号和套餐下仍可用的桌面模型及思考档位。没有匹配项时，先取 Start Plan 实时可用的第一项，再取已连接的个人或团队 Coding Plan 目录第一项。两种套餐都不可用时返回可恢复的 `agent_account_unavailable`。账号不可读时目录状态为未知，不把候选模型当成已确认默认。`delegate targets` 的 ping 详情与 `task show` 标出套餐（`plan=`）、源供应商、模型、思考强度及 Start Plan 状态。`delegate models --agent zcode`（含 `--json`）复用同一只读查询，按 Start Plan 与 Coding Plan 分组；`known_models` 是目录候选而不是当前权益，文本里标为 candidates。生效目录位于 `~/.zcode/v2/runtime/provider/<platform>/<Desktop 版本>/endpoint-<origin 哈希>/zcode-builtin.json`，缺失、损坏或 revision 不高于安装包时回退安装包并标注 `effective` / `bundled` / `override`。`ZCODE_BUILTIN_PROVIDER_CONFIG_FILE` 显式覆盖优先。查询不启动会话、不扣配额、不写任务配置。思考强度在选中桌面模型时沿用该选择，否则缺省 `high`。任务准备解析出的目录会原样交给原生进程；显式 `ZCODE_BUILTIN_PROVIDER_CONFIG_FILE`、生效目录和安装包回退三者仍按原规则决定来源。指定型号时，优先用实际授予该型号的 Start Plan，否则使用已连接的 Coding Plan。目录尚未收录的新 ID 可直接交给已连接的 Coding Plan，由服务端判定。已知型号在当前套餐不可用时返回 `model_unavailable`。单个候选的套餐、模型和思考强度在后续轮次保持一致。缺失登录或 `doctor` 无法运行时给出具体诊断。

同一候选的实现、补报及提交续接保持同一任务选择，已固定的 Start Plan 后续不可用时，该候选失败。旧任务没有任务选模记录时拒绝直接续接，须先核查残留改动再提交新任务。每轮请求凭据只写入权限受限的临时配置，进程正常结束或取消后清理；中断 Worker 的残留配置在下一次启动该任务时清理，同时在轮次记录中保存非敏感的凭据到期时间（`credential_expires_at`）供诊断。Start Plan 的请求材料由账号 JWT（`Authorization` 头）与满足 CLI 客户端签名的项目令牌（`access.apiKey`）组成，无头轮次注入 Desktop 包版本号（`ZCODE_APP_VERSION`）满足网关官方客户端校验。共享账号默认项不变，项目令牌的正常刷新由 ZCode 原生客户端处理；若单轮执行中途遇到网关凭据过期（`1003 / Authorization Token已过期`，含 preflight 既有改动提交、coding 实现与提交及 free 流程），Snow 自动重新解析新凭据并原地续接原会话（已持久化会话用 `--resume`，未取得会话标识时用 `--continue`），不消耗执行失败重试预算，允许长任务跨越多次凭据寿命；若新凭据起跑后连续快速以同类过期失败终止，则停止自动恢复并转入 `failed`（`credential_expired`）释放队列，待核查登录或时钟后人工 `task resume`。

```text
$ snow-agent delegate targets
Delegation targets:
  codex  available
  claude-code  available
  opencode  available
```

### 2. 提交方案

```bash
# 读取方案文件并保存不可变快照（UTF-8，最大 256 KiB）
snow-agent delegate submit --cwd /workspace/repo --agent codex \
  --title '修复登录失败并补充测试' --file ./plans/B.md

# 查询本机已配置模型，省略选模参数时沿用上次保存的选择
snow-agent delegate models --agent snow --json
snow-agent delegate submit --cwd /workspace/repo --agent snow --title '修复登录失败' --file ./plans/B.md

# 简单任务直接写文字；--file 与 --task 二选一
snow-agent delegate submit --cwd /workspace/repo --agent codex \
  --title '修复登录失败' --task '修复登录失败并补充测试'

# 指定模型三元组（先查目录再指定；也可只指定其中一部分）
snow-agent delegate models --agent codex
snow-agent delegate submit --cwd /workspace/repo --agent codex \
  --model gpt-6.1-sol --reasoning high --title '新增功能 B' --file ./plans/B.md

# OpenCode 的模型带供应商前缀。Grok Build 可用 --fast 请求加速档
snow-agent delegate submit --cwd /workspace/repo --agent opencode \
  --model opencode-go/glm-5.3 --reasoning low --title '校验分库路由' --task '...'
snow-agent delegate submit --cwd /workspace/repo --agent grok \
  --model grok-4.7 --reasoning high --fast --title '迁移配置加载器' --task '...'

# 使用幂等键防重提交
snow-agent delegate submit --cwd /workspace/repo --agent codex \
  --title '处理 issue 123' --file ./plans/B.md --idempotency-key issue-123-B
```

- `--cwd` 是执行目录，按真实路径规范化。队列按「仓库公共目录 + 提交时绑定的交付分支」串行：原工作区、其子目录、以及指向同一交付分支的隔离 worktree 共用一条 FIFO。不同分支是不同队列，仍共享仓库锁。仓库锁的锁文件随工作区存放在仓库 git 公共目录的 `snow-agent/locks/` 下（对 `git status` 不可见，多个 worktree 共用），本机任意两个配置目录（例如发布版 `~/.snow-agent` 与源码运行 `~/.snow-agent-dev`）的 daemon 争抢同一把锁，同一时刻只有一个 Worker 在该仓库上运行（双方都需是含工作区锁的版本，旧版只认自己配置目录下的锁）；非 git 工作区或仓库 git 目录不可写时退回机器级位置 `~/.snow-agent-locks/`（按解析后路径哈希，`SNOW_AGENT_MACHINE_LOCK_DIR` 可覆盖位置）。项目可以是单仓库或多独立仓工作区。默认交付分支是 `--cwd` 所在检出的命名分支；`--cwd` 是隔离 worktree 或临时分支时，用 `--deliver-from` 指向仍检出目标分支的原工作区，Snow 在提交时读取该检出，不接受分支名。提交之后原工作区改切分支，不改变已入队任务的交付目标。
- 交付扫描从 `--cwd` 所属的 Git 仓库开始，并遵守该仓库的忽略规则（`.gitignore`、`$GIT_DIR/info/exclude` 与全局排除文件，含否定规则，语义同 `git check-ignore`）。被忽略的目录不进入，里面的 `.git` 不是交付仓库：不绑定分支、不记基线、不监控改动，也不参与提交、合回、干净检查或停止回滚。未被忽略的嵌套仓库仍是交付仓库，发现后不再向其内部继续扫描。父仓库忽略的独立子目录即使自身是 Git 仓库，也不加入本任务；要交付它，把 `--cwd` 指到该仓库。未被忽略且处于 detached HEAD 的仓库仍以 `delivery_target_unverified` 拒绝。任务执行期间受管仓库或子仓库产生新提交（`HEAD` 推进）不会阻塞主线任务上报与提交。
- `--title` 必填：把本次需求高度提炼为一行少于 50 个字符（最多 49 字）的标题，说清任务要做什么（不是文件名）。内部空白（含换行、制表符）折叠为单个空格并去首尾后校验；为空或达到 50 字符返回 `invalid_task_title`，漏传返回 `missing_required_option`。标题随任务持久化并纳入幂等指纹，`task list` / `task show` 以它为主要标识。
- `--workflow` 选择委派流程，可省略，默认 `coding`（兼容旧名 `code-change`，持久层与展示统一归一为 `coding`）。选择引导：只要任务可能改动代码就必须走 `coding`；用户未明确要求 `free` 时一律用 `coding`，`free` 只用于产物不是代码改动的任务（如跑一次测试出报告、做一次调研）。两个值都作用于已交付的全部目标（snow、codex、opencode、claude-code、antigravity、zcode 和 Grok Build）。
  - `coding`：代码变更闭环。preflight 若发现受管仓库（含未被忽略的嵌套仓库）已有未提交改动（例如刚写好的方案文档），先启动独立轮次让该任务的 Agent 将既有改动原样提交（Snow 校验提交树与分支祖先关系并记录到 `preflight_commits`；最多尝试 2 轮，仍未干净才进入 `worktree_not_clean` 重试，改动被篡改则以 `pending_commit_mismatch` 失败）；工作区干净后，若执行检出落后于交付分支则先快进或合并该分支尖端再冻结基线；Agent 在独立新会话中实现并自测，Snow 进入提交阶段并创建受控 git commit，结项前把核实过的提交合回交付分支。直接在交付分支上执行时，受控提交本身就是交付，无改动任务同样可以结项。目标分支无法合回时保留核实过的提交，任务进入 `blocked`，后续任务可继续执行。
  - `free`：只委派。把 `--task` 或 `--file` 的提示词原样交给所选 Agent，并在末尾追加一段固定上报说明（上报命令里带真实 task id，不单列 TASK_ID 或任务目录），不改写原文。不要求干净工作区，不进入提交阶段，不创建 git commit。Agent 做完后执行说明里的 `task report TASK_ID --stage done --summary`；聊天回复不算完成。本机任意 shell 只要知道 task id 就能补报，不需要 `SNOW_TASK_SOCKET`。进程成功退出且尚未上报时同样结项。提示词若要求写出报告文件，该文件是调用方要的产物，不是 Snow 受控提交。
  - 其他值返回 `unsupported_workflow`。
- `--file` 的路径字符串按输入时的写法随任务持久化，`task list` / `task show`（含 `--json` 的 `source_path` 字段）原样显示；`--task` 内联提交没有方案路径。
- `--idempotency-key` 用于去重：同键同输入返回原任务，同键不同输入返回 `idempotency_conflict`。
- 提交成功立即返回 `task_id`；未启动 daemon 时返回 `daemon_not_running` 并提示先 `daemon start`。提交结果（同幂等键的重试相同）发现该工作区正被另一个配置目录的任务占用时，文本输出显示占用方一行，`--json` 结果带 `workspace_occupied`（`workspace`、`lock_path` 与 `holder`：`config_dir` / `daemon_pid` / `task_id`）并追加一条 `next_steps` 提示；任务照常入队，无需处理。

#### 委派模型优先级

在 Snow 聊天中直接说「查一下 ZCode 体验套餐和个人套餐分别有哪些模型」「设置 OpenCode 默认委派模型，优先用 A，失败再用 B」即可。也可以用 `/snow` 显式加载指南。技能索引只提供发现入口，配置细节和套餐解释按需读取。

在执行设备上，使用与执行端相同的安装版本和配置目录。以 ZCode 为例：

1. `snow delegate config --agent zcode --json` 离线定位文件。看 `task_config.path`、实际键名 `key`、按优先级排列的 `entries`、可选字段 `optional_fields` 和示例 `example_yaml`。文件不存在时也能查询。源码运行默认使用 `~/.snow-agent-dev`，`SNOW_AGENT_CONFIG_DIR` 可覆盖默认目录。
2. 按返回的 `models_command` 运行 `snow delegate models --agent zcode --json`。从 `catalog.providers[]` 分组读取 `models[].model` 和思考档位 `reasoning`。套餐和优惠会变化，按查询时的账号状态回答，保留用户明确指定的新 ID。查询目录无需运行可能消耗额度的 `delegate targets`。
3. 用户要求修改时，只编辑指定键的列表，保留其他配置和注释。再次运行第一步核对顺序和格式。检查通过只说明该目标的配置可解析，模型可用性由执行端在运行时决定。

| ZCode 套餐 | 如何读目录 |
| --- | --- |
| 体验套餐 `start-plan` | `availability: available` 时读取 `models`，排除 `usable: false`。`no_entitlement` 表示当前没有权益，`quota_exhausted` 表示当前额度用尽。查询失败时权益未知，活动期间可重新查询。 |
| 个人 `individual-coding-plan` 或团队 `team-coding-plan` | `connected` 表示该套餐已连接，`models` 是其目录候选，实时额度仍需另行确认。 |

各组的 `known_models` 仅供了解目录候选。ZCode 配置只需 `model` 与可选的 `effort`。同一型号可能使用不同套餐，模型顺序无法保证只用体验额度。

显式传入任意选模参数时，整次任务使用调用方的选择。否则按执行端 `task_config.yaml` 中该目标的候选顺序尝试。未配置或列表为空时，沿用目标自身的选择。

首次收到没有选模参数的新任务时会创建 `~/.snow-agent/task_config.yaml`，使用自定义配置目录时文件也跟随该目录。初始列表均为空。修改后对下一次新提交生效，聊天 `/task`、CLI 与定时委派共用同一规则。

```yaml
grok-build:
  - {model: auto, effort: high, fast: true}
  - {model: grok-4.7}
  - {model: composer-2.5}
opencode:
  - {model: provider-a/model-a, effort: high}
  - {model: provider-b/model-b}
  - {provider: provider-c, model: model-c}
snow: []
codex: []
claude-code: []
antigravity: []
zcode: []
```

- 只有 `model` 必填。可选的 `effort` 对应 `--reasoning`，`fast: true` 对应 `--fast`。缺省时沿用目标默认值。含特殊字符或形似布尔值的 ID 和档位用引号包围。支持供应商的目标也可填 `provider`。`cursor`、`grok` 与 `grok-build` 共用一个列表，只写一个名称。示例中的 ID、档位和 Fast 能否使用由执行端决定。
- `--provider`、`--model`、`--reasoning`、`--fast` 任一显式传入即跳过配置，不从列表补齐其他字段。配置格式或该目标的字段组合有误时，缺省提交返回 `task_config_invalid`。
- 新任务保存候选顺序。启动时模型或账号不可用，或进程明确失败且该轮没有成功上报时，Worker 依次切换到下一项，记录 `model_fallback`。凭据过期先按原会话恢复。停止、工作区信任阻塞、正常退出后缺少上报及 Git 校验失败均不触发切换。候选耗尽后，最后一项沿用任务的有限重试与失败处理流程。
- 切换会重新执行当前轮，已经产生的外部副作用可能重复。Snow 和 ZCode 在切换候选时新建会话以应用新选择。后续轮次沿用当前候选。已有任务、相同幂等键的重复提交均不重新读取文件。
- `delegate models` 返回目标自己的目录与默认值。用 `task show` 查看任务当前的 `model_selection_request`，ZCode 启动后另有 `model_selection` 记录实际套餐、模型和思考档位。

#### 单任务选模（--provider / --model / --reasoning / --fast）

- 运行 `snow-agent delegate models --agent AGENT`，返回该目标的规范化目录（供应商分组、模型 id、每个模型的思考强度档位、fast 支持与账号默认值），模型 id 以目录列出的原样值传入 `--model`。查询失败以 `agent_catalog_unavailable` / `agent_binary_missing` 结构化报错。
- `--agent snow` 新建任务会话，未选模且未配置候选时，沿用 `/model` 保存的 `default_model` 和仍有效的 `default_thinking`。未设置默认模型时使用配置中的第一项。任务级覆盖只影响本任务。后续轮次按任务自己的 `session_id` 续接，不会接入工作区里其他会话。
- Codex、OpenCode、Claude Code、Antigravity 和 Grok Build 在没有选模参数和候选时，直接使用各自的原生默认值。ZCode 优先使用当前账号和套餐下仍可用的桌面模型及思考档位。没有匹配项时，先取 Start Plan 实时可用的第一项，再取已连接的个人或团队 Coding Plan 目录第一项。
- 逐目标参数映射与差异：

| 目标 | provider | model | reasoning | fast |
| --- | --- | --- | --- | --- |
| `snow` | 可省略。与 `--model` 同用时也可写 `--provider X --model Y` 选择 `X/Y` | 配置中的选择 ID，保留手工别名 | 目录中该模型的档位 | 不支持 |
| `codex` | `--provider`（自定义 provider 时） | slug 原样 | `model_reasoning_effort` | 支持（priority 速度档） |
| `opencode` | `--provider X --model Y` 等价于 `--model X/Y` | `provider/model` | 模型的 variant 档位；作为 `-m provider/model#variant` 的后缀传入，CLI 仍提供 `--variant` 时（2.x 之前）改用该旗标 | 不支持 |
| `claude-code` | 不接受 | 别名或全名透传 | `--effort` 档位 | 不支持 |
| `antigravity` | 不接受 | 目录 id（可带强度后缀） | 基础 id 时传 `--effort`；后缀 id 再传不同档位会被拒绝 | 不支持 |
| `cursor` / `grok` / `grok-build` | 不接受 | 原生模型 ID | 与 `--model` 搭配。Grok Build 传 `--reasoning-effort`，日期版使用后缀 | 与 `--model` 搭配，使用 `-fast` 后缀 |
| `zcode` | 不接受 | 模型 ID | 与 `--model` 搭配 | 不接受 |

- Grok Build 直接将指定 ID 交给 CLI。ZCode 指定型号时，优先用实际授予该型号的 Start Plan，否则使用已连接的 Coding Plan。目录尚未收录的新 ID 可直接交给已连接的 Coding Plan，由服务端判定。已知型号在当前套餐不可用时返回 `model_unavailable`。
- Claude Code 无头无目录（`delegate models` 标注 `static-help`），选模值透传，实际生效模型看轮次回执的 `modelUsage`。

### 3. 跟踪进度与结果

```bash
snow-agent task list                               # 执行队列（默认 --type queue，按执行顺序）
snow-agent task list --cwd /workspace/repo         # 项目内队列（状态、阶段）
snow-agent task list --type failed                 # 可恢复的异常任务和错误码
snow-agent task list --type history                # 全部异常、完成和取消的任务
snow-agent task list --limit 20 --json             # 指定页大小（1..20）并取 JSON
snow-agent task list --cursor CURSOR               # 翻页：上一页输出的完整下一页命令
snow-agent task show t-0000000000000000 --json     # 单任务全景（热库优先，其次归档）
```

按 `--type` 选择要查看的任务。

- **queue（默认）** 先按入队顺序列出 `queued`、`running`，再列出用户主动暂停的 `paused`。只有排队和运行中的任务占用队列位置。
- **failed** 按创建时间倒序列出 `failed`、`blocked` 和 `unknown`，附错误码 `error_code`。用 `task show TASK_ID` 查看原因和恢复建议，处理后执行 `task resume TASK_ID`。这些任务保留在本地，直到恢复、取消或删除。
- **history** 包含异常任务和 `completed/cancelled` 终态任务，按创建时间倒序（不可变历史序号 `seq`），热库与归档合并成一个连续分页；已归档行带 `[archived]` 标记（JSON 中 `archived: true`），无队列位置。

三个视图均支持分页。默认每页 10 条、上限 20 条，`--limit` 越界与 `--type` 非 `queue/failed/history` 返回结构化参数错误。failed 和 history 用 seq keyset 游标，同一遍历中新提交不会挤入后续页；queue 的顺序是活的，游标按位置翻页。cursor 校验结构、版本、视图与筛选条件（`--type`/`--cwd` 变化返回 `invalid_cursor`）。文本输出包含视图（`QUEUE` / `FAILED` / `HISTORY`）、本页任务数和各状态计数。每项包含本页序号、状态、标题、任务 ID、`agent`、已知模型与思考强度、适用的阶段、本地时间和归档状态。序号每页从 1 开始，`task show` 以任务 ID 查询。模型及档位都有时显示 `模型 (档位)`，只有档位时显示 `reasoning=档位`，只有模型时显示模型名。ZCode 使用启动时写入的 `zcode-model.json`，其他目标使用已提交的 `model-selection.json`。已完成或从未开始的排队任务省略阶段。有方案路径时原样输出调用方传入的路径，无路径时省略。非 TTY 或设置 `NO_COLOR` 时输出不含 ANSI 转义。有下一页时打印完整的查询命令。

时间使用运行 CLI 的本地时间，采用 `MM-DD HH:MM` 24 小时制。同日的结束时间省略日期，跨日时两侧均含日期。耗时采用 `<1m`、`Nm`、`Xh` 或 `XhYm`。仅有开始时间时，运行中的结束时间显示为 `…`，其他状态显示为 `--`。仅有结束时间时，开始时间显示为 `--`。两者皆缺时省略时间区间。

`--json` 保留 `tasks` 并增加 `type`（本页服务的视图）与 `pagination: {limit, has_more, next_cursor}`，任务对象带 `started_at` / `terminal_at` / `title` / `source_path` 稳定字段（UTC 完整时间戳、标题字符串与调用方路径字符串，缺失为 `null`）。有选模数据时另增可选字段 `model_selection_request`（非 ZCode 的提交选模）或 `model_selection`（ZCode 固定选模）；缺文件、损坏、尚未首次启动的 ZCode 或无选模记录的旧任务省略这些键，文本只显示 agent 名。热库默认仅保留最近 20 条 `completed/cancelled` 历史（跨项目合计），更早的终态任务自动归档到 `logs/tasks/<task_id>/`，`--type history` 会合并展示两侧，`task show` 也可按 ID 查看；归档不自动过期清空。

- **任务标题**（`title`）：`delegate submit --title` 提交的需求摘要，规范化（空白折叠为单空格、去首尾）后随任务持久化并随归档保留；`task list` 与 `task show` 展示标题，无标题的存量任务文本显示 `(no title)` / `--`、JSON 为 `null`。
- **开始时间**（`started_at`）：任务第一次被执行的时间，排队提交时间不算开始；重试、暂停、续接与进程退出不覆盖不清除。v2 及更早的存量任务在迁移时用首条 attempt 记录一次性回填，无法可信恢复时为 `null`。
- **结束时间**（`terminal_at`）：沿用终态语义，任务首次到达 `completed/cancelled` 的时间，之后不刷新；排队中即被取消的任务没有开始时间但有结束时间。
- **方案路径**（`source_path`）：`delegate submit --file` 的路径字符串，按输入时的相对/绝对写法原样持久化并随归档保留；`--task` 内联与无来源路径的存量任务为 `null`。内部快照路径（任务目录的 `input.md`）不作为方案路径展示。
- **列表模型**：queue / failed / history（含带选模文件的归档任务）只读取该任务已有的 `model-selection.json` 或 `zcode-model.json`。排队中的显式选择可以显示；未到首次启动的 ZCode 与无记录的旧任务省略。不查询模型目录、账号权益或原生会话日志，不改变委派选模，也不做数据库迁移。可选文件缺失或损坏时列表仍可用。

`task show` 的关键字段：

| 字段 | 含义 |
| --- | --- |
| `title` | `--title` 提交并规范化后的任务标题；无标题的存量任务文本显示 `--`、JSON 为 `null` |
| `state` | `queued` / `running` / `paused` / `failed` / `blocked` / `unknown` / `completed` / `cancelled` |
| `stage` | `coding`：`preflight` → `implement` → `commit` → `finalize`。`free`：`preflight` → `implement` → `finalize`，不进入 `commit` |
| `started_at` / `terminal_at` | 第一次执行的 UTC 时间戳 / 首次到达终态的 UTC 时间戳；未开始、未结束或存量任务无法可信恢复时为 `null`（文本输出渲染为本地 `MM-DD/HH:mm`，缺失显示 `--`） |
| `source_path` | `--file` 提交时的路径字符串（原样保留）；`--task` 内联与存量无来源任务为 `null` |
| `queue_position` / `blocked_by` | 项目内排队位置 / 挡住本任务的更早任务；除排队和运行外，其余状态的二者均为 `null` |
| `workspace_occupied` | 读取时本任务的工作区正被另一个配置目录的任务持有时出现（`task list` 与 `task show` 都带，实时探测锁文件）：`workspace`、`lock_path` 与 `holder`（`config_dir`、`daemon_pid`、`task_id`），文本输出另有一行可读说明，`next_steps` 说明任务会自动开始、无需处理，`error` 保持 `null`。任务保持 queued 自动重试，占用结束后该字段消失；本配置目录内部的排队阻塞不在此字段显示 |
| `addenda` | 追加指令总数 `count`、待应用数 `pending` 和按序排列的 `items`。每项包含 `seq`、`created_at`、UTF-8 字节数 `bytes` 和最近实现轮是否已接收 `applied`。归档后仍可查，不含正文 |
| `retry` | 当前恢复周期已用执行次数、上限（3）与下次自动尝试时间 |
| `credential_recovery` | 仅当轮次记录了凭据到期时间或发生过凭据过期自动续跑时出现：`count`（自动续跑次数）与 `latest_credential_expires_at`（最近轮次凭据的非敏感 UTC 到期时间） |
| `session` | 原生 Agent 会话 ID 与按目标给出的查看指引（snow 用 `snow-agent agent sessions show <id>`，codex 用 `codex resume <id>`，opencode 用 `opencode session export <id>`（2.x 之前为 `opencode export <id>`），claude-code 用 `claude --resume <id>`，antigravity 的会话存于 `~/.gemini/antigravity-cli/conversations/`，zcode 用 `node <zcode.cjs> --resume <id>` 且会话数据在 `~/.zcode/cli/db/db.sqlite` 与 `~/.zcode/cli/log/` JSONL，Grok Build 用 `grok --resume <id>` 或 `cursor-agent --resume <id>`） |
| `plan_adjustments` | 方案校准记录（Agent 对照最新源码的调整说明；`no_change` 标记无需改码） |
| `validation` | Agent 上报的自测结论（`source: agent`、`status: passed`、`summary`） |
| `preflight_commits` | preflight 阶段由 Agent 自动提交既有未提交改动的 `repo` / `parent` → `head` 记录 |
| `commits` | 每个仓库的 parent → head 提交哈希；无变更时记录 `no_change` |
| `error` / `next_steps` | 失败、阻塞或暂停原因与下一步建议 |
| `archived` / `archive_path` | 仅归档任务：`archived: true` 与归档位置；归档终态不能 `resume` |

外部流程用 `task show --json` 轮询即可获得进度与最终结论，无需保持连接。

### 4. 追加指令、停止、暂停、取消、删除与恢复

`snow-agent task append TASK_ID --message TEXT [--json]` 为 `snow` 和 `zcode` 任务补充或更正要求。文本须为非空 UTF-8，不能含 NUL，最多 16 KiB。追加保留现有改动，不消耗重试预算。与原任务冲突时按追加要求执行。

```bash
snow-agent task append t-0000000000000000 --message "只对当前改动做测试" --json
snow-agent task show t-0000000000000000 --json
```

成功结果给出任务 ID、从 1 开始的 `seq`、受理时的状态和阶段。按 `delivery` 判断投递时机，用 `task show` 的 `addenda` 确认进度。

- `immediate` 表示正在实现。Snow 把指令作为 Steer 交给当前轮，若来不及送达则补开一轮。ZCode 停止当前轮后续接同一会话，无法确认会话时携带完整任务开新会话。
- `next_round` 表示排队或预检任务在实现轮开始时接收指令，预检提交照常完成。`failed/blocked/unknown` 在预检或实现阶段也可记录，待任务恢复执行时生效。
- `after_resume` 表示任务已暂停，运行 `snow-agent task resume TASK_ID` 后生效。

运行中的 coding 任务一旦接受有效的实现报告，或已开始提交、收尾，便不能再追加。暂停或待恢复的任务仅在预检和实现阶段接受追加。已完成或已取消的任务需另提任务。

```bash
snow-agent task pause t-...     # 停止运行中的任务并暂停：回滚本任务未完成变更，释放队列
snow-agent task cancel t-...    # 取消：停止 + 回滚；排队/暂停任务直接取消；completed 可补取消
snow-agent task delete t-...    # 删除任意状态任务（含归档）：幂等，保留工作区与 Git 提交
snow-agent task resume t-...    # 核实事实（进程/上报/Git/基线）后排到项目队尾续接
```

- **统一停止流程**：`pause`、`cancel`、`delete` 共用一套停止语义——先停止本任务的 Agent 及可写工作区的工具子进程并核实写入已结束；有本任务产生的未提交文件变更时由程序回滚这些变更（恢复被修改/删除的文件、清除本任务新增文件），保留用户原有改动、任务外改动与已完成的 Git 提交。回滚依据 preflight 冻结的干净基线：基线缺失（preflight 未冻结）或 HEAD 偏离基线线无法归属时，返回 `stop_rollback_unsafe` 并保留停止请求，处理工作区后重试同一命令即可收敛。任一受管仓库已经合回交付分支时，pause/cancel/delete 保留已交付结果，任务退出队列并进入 `blocked`（`delivery_incomplete`），已合回的提交保留。daemon 停止调度时也能受理和完成；CLI 与 JSON 区分已受理（worker 收尾中）与已完成。
- **暂停**：`paused` 不自动重启、不占项目队列，后续任务独立运行；保留输入、停止记录与仍有效的执行事实。重复暂停幂等成功，`completed/cancelled` 拒绝暂停。
- **取消**：没有本任务活进程且无待收尾操作的排队/暂停任务直接取消；`completed` 任务接受取消并记录 `previous_state=completed`（保留结果、报告与提交，终态时间不刷新）；重复取消幂等成功。已归档任务按归档侧规则取消，不重回热库。
- **删除**：删除移除任务记录、从表、专属任务数据、调度入口与归档材料，保留工作区、Git 提交与 Agent 原生会话库。幂等键变为墓碑：同键重提返回 `task_deleted`，换新键才是新任务。重复删除返回成功且 `deleted=false`。
- **目录信任（Cursor / Grok Build 与 Codex）**：Cursor / Grok Build 在创建会话前拒绝附加的任务目录时，Snow 去掉 `--add-dir` 再启动一次，保留工作区和方案路径；启动与续接均保留 `--trust`，若启动时仍询问是否信任工作区或明确报告未信任，任务直接失败，`task show` 返回 `workspace_trust_required`，不消耗自动重试次数，进入提示的工作区运行 `grok` 或 `cursor-agent` 确认信任后，执行 `snow-agent task resume TASK_ID`。Codex 启动与续接均传 `--skip-git-repo-check`（不传 `--trust`）；若会话开始前仍遇到目录信任提示或未信任项目错误，任务同样直接失败并返回 `workspace_trust_required`、不消耗自动重试次数，需检查 `~/.codex/config.toml`（`trust_level`）或在提示的工作区运行 `codex` 确认信任后，执行 `snow-agent task resume TASK_ID`。
- **有限重试**：登录、网络、Agent 退出、启动异常与漏报统一进入有限恢复流程——每个恢复周期最多执行 3 次（首次 + 最多 2 次自动重试），第 1、2 次失败后分别延迟 5 秒、30 秒（延迟记录在数据库，Worker 不持锁睡眠），第 3 次失败后任务进入 `failed` 并释放队列。分阶段成功推进开启新阶段预算；同阶段 Worker 重启、重复核实不重置；人工 `resume` 才开启新恢复周期。漏报补报与异常重试共享同一 3 次上限，不会相乘。ZCode 轮次中途因网关凭据过期（`1003 / Authorization Token已过期`）终止属于正常运行中的续跑：Worker 自动重新解析凭据并原地续接原会话（已持久化会话用 `--resume`，未取得会话标识时用 `--continue`），不计入上述 3 次失败预算；但新凭据起跑后连续快速以同类过期失败终止时会停止自动恢复并直接进入 `failed`（`credential_expired`）。`worktree_not_clean` 等待处理同样按有限尝试收敛，预算耗尽进入 `failed` 后不因工作区后来变干净而自动重启。Git 基线漂移、计划快照不一致、提交核实歧义等重执行无法解决的问题在确认进程停止后直接 `failed` 并给出修复指引，不消耗重试预算。
- **恢复**：`resume` 支持 `paused/failed/blocked/unknown` 任务；`queued/running/completed/cancelled` 拒绝恢复（`cancelled` 不再有 `worktree_not_clean` 例外）。恢复先核实停止收尾、活进程、输入快照、上报与 Git 基线（基线被后续任务移离时返回 `resume_not_ready` 并保持原状态），核实通过后原子清理阻塞标记、重置预算、排到该项目**当前队尾**（不抢占 running、不倒插等待任务，保留原 task_id 与不可变 `seq`）。重复 resume 不会再追加队列或重置预算。有会话则续接同一会话；实现阶段缺会话时从不可变方案与已核实事实开新会话；commit 阶段缺会话时建立只补报剩余提交消息的新会话。因写入停止核验超时进入 `blocked`（`agent_processes_alive`）的任务在进程组仍存活时保持阻塞；进程组退出后 Daemon 自动按同一核实表 requeue（已有有效 `committed` 报告则直接进入 `finalize` 并复用原提交），无需人工 `resume`。
- **保存未完成的改动**  当 `coding` 的实现或提交阶段失败且不再重试，Worker 在持锁且确认进程已停止后，将仍在冻结基线上的未提交内容与暂存区分别保存为补丁。校验后仅撤出补丁涉及的改动，保留已完成提交。`task show` 的 `saved_changes` 列出补丁路径。恢复任务拿到锁后才尝试应用补丁，分支已向前推进时需要重新上报实现。遇到冲突会保留补丁并报告 `restore_conflict`。若无法安全保存，查看 `error.details.checkpoint_error` 并检查工作区。预提交阶段的既有改动和 `free` 任务的输出不走这个流程。
- **工作区一致性**：实现上报自动记录实际变更与候选树；提交时必须保持内容、HEAD、分支与仓库身份一致。自测产生的临时文件应按项目规则忽略或处理后再报，实现上报的 `no_change` 必须与实际 Git 状态一致。

除为投递追加指令而结束 ZCode 实现轮外，Snow 等待 Agent 轮次自然结束或收到停止请求。同一交付分支（仓库公共目录 + 提交时绑定的分支）严格按入队顺序串行，持有队列执行权的只有 `queued/running`。若上个任务的进程组仍能写入该工作区，Worker 等待写入停止后才启动下一项。不同分支、不同仓库可以并行，重叠仓库不并发写入。仓库锁文件随工作区存放在仓库 git 公共目录下并被所有配置目录共用（各配置目录都需是含工作区锁的版本），因此本机多个配置目录的 daemon 服务同一仓库时同样串行：被另一配置目录任务挡住的任务保持 queued 并在 `task list` / `task show` 显示 `workspace_occupied`（对方配置目录、daemon pid 与 task id），对方结束后自动继续。直接在原分支上执行的任务仍走受控提交；隔离检出的提交在结项阶段合回后才算完成。中断发生在临时提交之后、写回之后尚未记账、或多仓库只合回一部分时，恢复沿用已绑定的目标并复用已经落在该分支上的提交，其余仓库由恢复后的任务继续核验。

### 5. 阶段上报（由执行 Agent 或本机 shell 调用）

Worker 保留调用方提示词原文，在实现轮按序并入全部追加指令，最后附上固定英文上报说明。未接收全部指令的轮次无法上报 `implemented` 或 `done`，也不能授权受控提交或凭 free 进程成功退出结项。说明给出与下面命令一致的上报入口，task id 写在命令里，不单列 `TASK_ID:` 或 `Task directory:`，并写明聊天回复不算完成。任务目录仍由环境变量 `SNOW_TASK_DIR` 提供，不写进这段说明。preflight 既有改动提交轮不追加这段说明，由 Snow 直接在 Git 中核验提交树。

`free` 的说明要求做完就上报并结束，不要假设还会 commit：

```bash
snow-agent task report TASK_ID --stage done --summary "做完了什么"
```

上报被接受后任务立刻变为 `completed`（`terminal_at` 有值）并离开队列。同一任务再次上报返回已完成，不卡住。进程成功退出且还没有这份上报时，任务同样结项。

`coding` 的说明要求先上报 implemented，再走既有的 commit / committed 流程。implemented 可以只给摘要，不必带 `plan_adjustments`、`tests`、`tests_passed`、`no_change`：

```bash
snow-agent task report TASK_ID --stage implemented --summary "实现了什么"
```

Snow 记下摘要和当前 Git 快照，随后已有的提交轮继续：Agent 上报 commit message，CLI 受控提交。不要自行 `git commit`。

以上命令在本机任意 shell 执行，只需要 task id。不读取 `SNOW_TASK_SOCKET`，也不要求任务环境变量。

可选的详细证据文件仍然可用。`coding` 的实现轮可以提交 UTF-8 JSON（最大 256 KiB，放在任务目录内）：`schema_version`、`summary`、`plan_adjustments`、`tests`、`tests_passed: true`、`no_change`。实现轮和提交轮的证据文件都按 `SNOW_TASK_SOCKET` 指定的地址交给当前 Worker。未设置该变量时，CLI 在本机对活动轮次做同样的校验。提交轮使用以下命令。

```bash
snow-agent task report TASK_ID --stage committed --evidence-file FILE
```

`commit_message` 为非空文本，最大 64 KiB。CLI 校验工作区与已接收的实现一致后直接提交并记录哈希。无变更任务仍需说明结果，不创建空提交。相同报告重复调用返回同一回执；已接收轮次不接受不同内容。

Worker 会自动选择上报地址。Windows 在任务目录写入 `task.sock` 端点文件。POSIX 上任务目录中的 `task.sock` 完整路径达到 104 字节时，Worker 在 `/tmp/snow-agent-<有效 UID>/` 下使用短地址。方案、证据和任务库仍在原配置目录。新旧 `task report` 都可以使用 Worker 传入的地址，无需手工拼接。旧 Worker 无法在超长路径上启动监听，需升级并重启 daemon，失败的任务用 `snow-agent task resume TASK_ID` 恢复。

实现阶段的方案审视、自测和 harness 要求仍由英文阶段提示词给出。Agent 可运行 `snow-agent task report --help` 查看字段；帮助离线可用。实现前对照当前代码审视方案，保持目标和验收标准，不修改原方案，不自行运行 `git commit`。

实现阶段报告示例：

```json
{"schema_version":1,"summary":"已完成方案","plan_adjustments":"已对照当前代码审视，无需调整","tests":"pytest 全部通过","tests_passed":true,"no_change":false}
```

上面这份 JSON 是可选的详细形式：`summary`、`plan_adjustments` 和 `tests` 为非空文本，`tests_passed` 必须为 `true`，`no_change` 必须与全部仓库实际状态一致。只传 `--summary` 时不要求这些字段；CLI 仍自动采集仓库变更并记录提交依据，通过后进入 `commit` 阶段。`task show.validation` 在详细形式里展示 Agent 的自测陈述。

提交阶段报告示例：

```json
{"schema_version":1,"commit_message":"feat: 完成方案要求"}
```

`commit_message` 必须为非空文本，最大 64 KiB，准确概括当前改动；这一阶段不再改代码或原方案。CLI 校验工作区与已接收的实现一致后直接提交并记录哈希。无变更任务仍需说明结果，不创建空提交。相同报告重复调用返回同一回执，已接收轮次不接受不同内容；多仓库部分提交失败后重报会核对并跳过已提交仓库。

升级后既有任务和历史记录保留。已完成旧流程校验的任务可复用其 Git 快照继续提交；尚未取得有效快照的任务续接实现轮，由 Agent 按当前帮助完成上报。

## Daemon 管理

```bash
snow-agent daemon start               # 启动（单实例；已在运行则原样报告 pid）
snow-agent daemon status              # 运行状态与任务计数
snow-agent daemon stop                # 停止调度；运行中的任务 Worker 继续完成当前轮次
```

`daemon start` 与 `daemon status` 都会列出本配置目录的任务正被哪些工作区挡住（文本 `workspaces held by another snow-agent config directory:` 一节，`--json` 为 `occupied` 字段）：每个条目给出工作区、持有方（另一配置目录、其 daemon pid 与 task id）以及在本库等待的任务 id。典型场景：发布版（`~/.snow-agent`）的 daemon 正在某个仓库上跑任务时，源码运行（`~/.snow-agent-dev`）的 daemon 在该仓库上启动不了任务——它的任务保持 queued，`daemon start` / `daemon status` 明确指出占用方；该 daemon 服务其他工作区不受影响，也不需要重启。按「配置目录」表述，任意两个配置目录之间都如此，本机常见的就是发布版与源码运行各用一个目录。Daemon 重启自动恢复中断任务（依据 SQLite 中的持久记录核实进程、上报与 Git 状态），不重复执行或提交；重试预算与退避时间持久化，重启不清零、不超预算；失败任务保留在历史中，已受理的停止请求按停止流程继续收尾。daemon 周期维护终态历史保留窗口（热库最多 20 条，超出的最老终态先归档到 `logs/tasks/` 再移出热库）。诊断日志位于配置目录 `logs/`（`daemon.log`、`worker-<task_id>.log`，随任务归档迁移），只记录阶段转换与调度事件，不含方案正文、凭据或令牌。`daemon status` 的任务计数用 SQL 聚合全热库（含 `paused`、`failed` 与 `archived`），不受列表分页影响。

## 常见错误与处理

| 错误码 | 场景 | 处理 |
| --- | --- | --- |
| `daemon_not_running` | 提交时未运行 daemon | 运行 `snow-agent daemon start` |
| `invalid_task_title` | `--title` 为空或规范化后达到 50 字符 | 用一行少于 50 字的非空标题重提 |
| `unsupported_workflow` | `--workflow` 不是 `coding` 或 `free` | 使用二者之一；省略则是 `coding`（兼容旧名 `code-change`） |
| `idempotency_conflict` | 幂等键复用但输入不同 | 一个逻辑提交一个键；取回原任务用原输入 |
| `task_not_found` | 任务 ID 不存在（热库与归档均无） | `snow-agent task list`（或 `task list --type history`）查 ID |
| `append_agent_unsupported` | 委派目标不支持追加 | 等任务结束后另提任务，或取消后带完整要求重新提交 |
| `append_stage_not_allowed` | 已接受实现或任务处于提交、收尾阶段 | 等任务完成后另提任务 |
| `invalid_task_input` | 追加文本为空、含 NUL、编码无效或超过 16 KiB | 用符合限制的 UTF-8 文本重试 |
| `addendum_pending` | 本轮上报时仍有未应用的指令 | 应用 `$SNOW_TASK_DIR/addenda/` 中的指令后在本轮重新上报 |
| `addendum_snapshot_mismatch` | 追加指令文件缺失或校验失败 | 恢复原始文件后再用 `task resume` 续接 |
| `invalid_task_state` | 状态不允许该操作：对 completed/cancelled 任务 append/pause/resume、对 queued/running/completed/cancelled 任务 resume、对 completed 任务 pause | 用 `task show` 查看当前状态与终态结果 |
| `invalid_cursor` / `invalid_option_value` | 分页 cursor 结构或筛选条件不匹配 / `--limit` 越界（1..20） | 不带 `--cursor` 重新列出；选择 1..20 的页大小 |
| `stop_rollback_unsafe` | 停止时变更无法归属：preflight 未冻结回滚基线即有未提交变更，或 HEAD 已偏离冻结基线 | 按错误详情处理工作区（自行 commit/stash/恢复预期状态）后重试同一 stop 命令 |
| `task_deleted` | 幂等键对应的任务已被删除（墓碑） | 删除对键是终局；换新键重新提交 |
| `resume_not_ready` | 核实未通过（如 Agent 进程仍存活、`worktree_not_clean` 的工作区仍脏，或基线被后续任务移离） | 按 error 详情处理后再 resume；工作区变干净时 daemon 也会自动继续未取消的 `worktree_not_clean` 任务 |
| `worktree_not_clean` | preflight 发现受管仓库（含未被忽略的嵌套仓库）有未提交变更且 Agent 在多轮预提交后仍未提交干净 | 自行 commit 或 stash。Snow 不 reset/clean/stash。重试按有限预算收敛，预算耗尽进入 `failed` 后不自动重启；清理后 `task resume` 续接 |
| `ipc_socket_path_too_long` | Worker 选出的上报路径仍超限，直接失败且不消耗重试预算 | 查看 `task show TASK_ID --json` 的 `error.details.config_dir`。用指向同一配置目录的更短绝对路径设置 `SNOW_AGENT_CONFIG_DIR`，重启 daemon 后执行 `task resume TASK_ID` |
| `ipc_socket_dir_unsafe` | 短地址所在目录不符合安全要求，任务直接失败 | 核实目录归当前用户所有，POSIX 权限为 0700，Windows 上避开符号链接和目录联接点，修复后执行 `task resume TASK_ID` |
| `task_ipc_unreachable` | 证据文件上报时指定的端点已失效或无法访问 | 用 `task show TASK_ID` 核对当前轮次，在该轮的环境中重新上报，并确保与 Worker 共享同一 `/tmp` |
| `pending_commit_mismatch` | preflight 预提交轮次中 Agent 改动了既有变更内容、分支或非祖先历史 | 检查仓库历史与工作区；Snow 不 reset 或改写历史，恢复预期状态后 `task resume`（直接 `failed`，不消耗重试预算） |
| `credential_expired` | ZCode 凭据刷新后仍连续快速以网关凭据过期终止，自动恢复收敛停止 | 检查 ZCode Desktop 登录态、Coding Plan 权益与本机时钟（可结合 `credential_recovery` / `error.details.credential_expires_at` 定位），处理后 `task resume`（直接 `failed`，不消耗重试预算） |
| `timeout` | 同步 exec 超时 | 确认命令是否仍在运行 |
| `session_not_found` / `session_in_use` / `session_cwd_mismatch` / `session_corrupt` / `session_store_version_too_new` / `session_persist_failed` | 内置 Agent 持久化会话的恢复、占用与存储错误（详见「持久化会话」） | 按 `next_steps` 处理：列会话后用 `--session` 重试、关闭占用进程或换新会话、升级 snow-agent、检查配置目录磁盘与权限 |

每个错误都带 `next_steps` 建议；`--json` 模式下结构化返回，适合外部 Agent 自行恢复。

## 内置 Agent Loop：与配置的模型直接对话

`agent` 命令组驱动内置 Agent Loop：从 `models.yaml` 选定一个模型，在工作区内循环调用文件工具与联网工具，直到给出最终答案。不需要 daemon；会话从第一条输入开始自动保存到配置目录的独立会话库（见「持久化会话」），与委派任务存储（`tasks.sqlite3`、`task` 命令）完全隔离，两者不共用数据库、ID、锁目录或错误码。交互式终端（stdin 与 stdout 均为 TTY）直接运行 `snow-agent`（无参数）即启动该 Agent TUI，等价于 `snow-agent agent chat` 的默认参数；非交互终端无参数调用输出根帮助。没有可用模型配置时，TUI 先进入引导式供应商配置（见下），完成后自动进入对话。

OpenAI 与 Anthropic 协议分别经官方 `openai` 与 `anthropic` Python SDK 传输（共用单一 `httpx2` 传输栈，只设 600s 停顿超时、不限制单次响应总时长，重试关闭以保持轮次自身的取消语义）；供应商与模型元数据来自 models.dev，运行时容错拉取并缓存（7 天内的缓存离线直读、不访问网络，过期缓存携带缓存中的 ETag 发起一次条件刷新，`304` 仅续期缓存年龄、`200` 重写文档与 ETag，刷新失败回退旧缓存并在 1 小时内不再尝试联网）；第一方供应商的 base URL 是唯一例外，由随包端点表兜底，目录带 api 时以目录为准；随包端点以 `wire_api` 标注请求 API，OpenAI 第一方端点（`https://api.openai.com/v1`）经 Responses API 服务，其余 openai 协议端点走 Chat Completions；思考强度的参数名与形状按随包发布的 `thinking_mappings.yaml` 数据表与 `models.yaml` 用户覆盖翻译。

聊天首屏显示后，Snow 在后台加载当前模型协议的 SDK。切换到另一种协议时也会提前加载。预加载只读取本地模块，不连接供应商或发送模型请求。如果此时提交消息，界面可以先显示消息并接受 `ctrl+c` 取消，模型请求等 SDK 就绪后再发。普通文本提交跳过技能目录扫描，显式 `/{skill-name}` 调用仍按当前目录内容解析。

### 模型配置 models.yaml

配置按 `--config PATH` > `$SNOW_AGENT_CONFIG_DIR/models.yaml` > `~/.snow-agent/models.yaml` 解析。两种顶层段可共存：

```yaml
# 手写扁平条目（原有格式，继续支持）
models:
  - id: gpt-6-luna              # 选择 id，区分大小写且不可重复
    provider: openai            # 展示用供应商标识
    protocol: openai            # openai 或 anthropic
    base_url: https://api.example.com/v1   # 必须 HTTPS（loopback 主机允许 http）
    model: gpt-6-luna           # 上游模型 id
    api_key_file: ./keys/openai.txt        # 相对 models.yaml 所在目录

# 引导配置写入的供应商段
providers:
  - id: zhipu                   # 供应商 slug（字母/数字/./_/-）
    name: Zhipu GLM             # 可选展示名；/model 的供应商选项卡用它
    protocol: openai
    base_url: https://open.bigmodel.cn/api/paas/v4
    api_key: <单行密钥>          # 与 api_key_file 二选一
    thinking_params:            # 可选：按供应商覆盖思考参数翻译模式或字段名
      toggle:
        param: thinking.type
        "on": enabled
        "off": disabled
      effort: reasoning_effort
    headers:                    # 可选：自定义/覆盖请求头（支持 {api_key} 占位符）
      X-Custom-Header: value
    models:                     # 拉取到的模型清单及其元数据
      - id: glm-4.7             # 上游模型 id；选择 id 变为 zhipu/glm-4.7
        name: GLM-4.7
        reasoning: true
        reasoning_options:      # 思考强度取值，可来自端点或 models.dev
          - type: effort
            values: [low, high]
        thinking_params:        # 可选：按模型进一步覆盖思考参数名
          effort: reasoning_effort
default_model: zhipu/glm-4.7    # 可选；省略时默认选第一个条目
default_thinking:               # 可选；/model 切换时与 default_model 一起写入
  kind: effort                  # effort | toggle | budget
  effort: high                  # toggle 写 enabled，budget 写 budget_tokens
```

- 供应商条目的模型选择 id 统一为 `<provider id>/<model id>` 命名空间，与扁平条目在同一全局唯一性约束下。
- `api_key`（内联，随 models.yaml 以 0600 权限保存）或 `api_key_file`（单行明文，按请求即时读取）必须恰好其一；密钥不进环境变量、日志或 shell，缺失/空白/含换行返回 `model_api_key_invalid`。
- `max_tokens` 是模型级的可选正整数，可写在 `models[*]` 或 `providers[*].models[*]`。Anthropic Messages 请求默认允许每次响应输出 32768 个 token（含思考）。例如，端点支持更高上限时，可在目标模型的 `id` 同级写入 `max_tokens: 65536`。实际可用上限取决于服务商。OpenAI 两种协议路由均不发送此配置。
- 加载 Anthropic 模型时，Snow 按合并后的 `thinking_params` 校验每个可选思考档位，发送前再核对实际档位。若映射产生 `thinking.budget_tokens`，它必须是严格小于 `max_tokens` 的正整数。内置开关开启时的预算为 16384，内置预算档最高为 16384。可提高输出上限，或调整思考映射以降低预算。`thinking_params` 不能写入请求顶层的 `max_tokens`。冲突时返回 `model_config_invalid`。
- `thinking_params`（可选，可用于 `providers[*]`、`providers[*].models[*]` 或 `models[*]`）：覆盖思考强度的参数名或翻译模式（如 `thinking_type`、`thinking_adaptive`、`enable_thinking`、`effort_only`、`passthrough`，或按 `effort`/`toggle`/`budget` 指定字段路径与取值映射）；模型级覆盖叠加在供应商级之上。
- `headers`（可选，可用于 `providers[*]`、`providers[*].models[*]` 或 `models[*]`）：按端点附加或覆盖 HTTP 请求头（例如只认旧版 `x-api-key: "{api_key}"` 或 `anthropic-version: "2023-06-01"` 的第三方 Anthropic 兼容端点）。base URL 指向 OpenCode 网关（`opencode.ai/inference/...` 或 `opencode.ai/zen/...`）时，请求自动携带每个会话稳定的 `x-opencode-session`（同一会话跨轮次与 `--continue` / `--session` 恢复保持不变，子 Agent 与 Reviewer 等独立会话各有自己的值）；`headers` 里显式配置的 `x-opencode-session` 优先。Buddy 入场判断始终使用一次性标识。
- 模型选择优先级：`--model ID` > `default_model` > 第一个条目；id 区分大小写，未匹配返回 `model_not_found`。新建会话（未指定 `--model`，也不是 `--continue` / `--session`）落到 `default_model` 时，若 `default_thinking` 仍是该模型提供的档位则沿用，否则用该模型的起始档位。指定了另一个 `--model` 时不继承这份思考档位。
- 配置缺失返回 `model_config_missing`；YAML 或字段不合法返回 `model_config_invalid`；两段均为空返回 `model_config_empty`。

### 首跑引导与非交互配置（agent providers / agent setup）

交互式终端下，`snow-agent agent chat`（或无参数 TUI）在 models.yaml 缺失或为空时进入引导向导；非交互环境或外部 Agent 可通过 `agent providers` 与 `agent setup` 非交互地完成供应商配置与模型清单拉取：

```bash
# 1. 从 models.dev 目录列出可用供应商（支持 --filter 过滤与 --refresh 强制刷新）
snow-agent agent providers --filter zhipu --json

# 2. 先探测供应商模型清单而不写文件（--dry-run）；密钥经 stdin 传入，绝不作为命令行参数
printf '%s\n' "$ZHIPU_API_KEY" | snow-agent agent setup --provider zhipu --api-key-stdin --dry-run --json

# 3. 拉取模型并原子保存到 models.yaml（可选 --default-model 指定默认模型）
printf '%s\n' "$ZHIPU_API_KEY" | snow-agent agent setup --provider zhipu --default-model glm-4.7 --api-key-stdin --json

# 自建端点（如 vLLM/Ollama）显式传 --base-url 与 --protocol
printf '%s\n' "$VLLM_KEY" | snow-agent agent setup --provider my-vllm --protocol openai --base-url http://127.0.0.1:8000/v1 --api-key-stdin
```

1. 拉取 models.dev 供应商目录（扁平 JSON，顶层即 provider id 到条目的映射；缓存于 `$SNOW_AGENT_CONFIG_DIR/provider-catalog.json`：7 天内的缓存离线直读、不访问网络，过期缓存携带缓存中的 ETag 发起一次条件刷新，`304` 仅续期缓存年龄、`200` 重写文档与 ETag，刷新失败回退旧缓存并记录失败、1 小时内不再尝试联网，`--refresh` 跳过上述等待强制刷新；`SNOW_AGENT_CATALOG_URL` 可覆盖端点；仅当完全不存在有效缓存时，拉取或校验失败才返回 `provider_catalog_unavailable`）。目录解析具备字段级容错：无法解析的供应商条目，以及没有目录 api 且无随包端点的条目，自动跳过并记录结构化日志（无端点记 `provider_catalog_provider_skipped`）；随包端点条目损坏时丢弃该条并记日志，对应供应商按无端点跳过，不影响其余条目。缺少或损坏元数据的模型条目自动降级为无思考强度选项的普通可用模型，不会崩溃或产生脏数据。目录加载失败不阻塞引导向导：供应商页基于随包精选目录照常可用，模型页提示思考强度与上下文窗口可能缺失；发起模型发现前，向导至多等待 60 秒仍在进行的目录加载。
2. 选择供应商：向导供应商页打开即显示随包的主流供应商精选目录（按顺序列出常见模型公司及其常用编码/Token 套餐端点和聚合平台，不设分组标题），无需等待网络；models.dev 目录在后台加载并只做增量修正——精选行的端点事实以有效目录记录为准，否则用随包行或内置端点表，显示名与过滤关键词始终来自精选目录。过滤框匹配精选行的名称、id 与关键词（含中文名）；目录加载后，命中的非精选目录供应商列在「More from models.dev」下。「Custom endpoint」行保持不变，接入自建 vLLM/Ollama 等（自填 provider slug 与协议，base URL 允许 loopback http）。焦点留在搜索框，直接 `↑`/`↓` 移动选择、Enter 选中、空结果不误选，没有可返回步骤时不提示 `esc back`。等待目录加载、模型拉取或保存期间状态行持续显示进行中提示与已耗时。
3. 凭据拆分为两个连续单输入步骤：先确认或编辑 base URL（目录供应商预填其目录地址或内置端点，直接回车采用），再聚焦遮罩 API key，粘贴/输入后回车立即拉取模型清单（非交互模式经 `--api-key-stdin` 从标准输入读取单行密钥，或经 `--api-key-file PATH` 引用密钥文件）；从供应商 `GET /models` 拉取模型清单（Anthropic 协议走官方 SDK `GET /v1/models`），目录元数据补齐每模型的思考强度选项。目录供应商按「`--provider` id 精确 → 大小写不敏感」解析；给了 `--base-url` 且该地址（忽略末尾斜杠）等于某目录供应商的 API base 时沿用该供应商的模型元数据，显示名保持用户给的 slug，其余地址按自定义端点处理。供应商会长期继续返回已淘汰模型，因此清单收敛为当前可选模型：
   - 端点公布了 `shutdown_date` 的模型被剔除（公布即弃用，不论日期是否到达；OpenAI 家端点随清单发布该日期）；
   - 带日期的快照 id（如 `gpt-4.1-2025-04-14`）在其无日期别名也在清单中时剔除（别名代表该代）；快照没有自有目录记录时继承别名的目录记录再应用同样规则；
   - id 完整分段命中非对话产品词（audio、healthcare、tts、whisper、transcribe、diarize、embedding、embeddings、embed、rerank、reranker、realtime、live、moderation、guard、image、video、sora、dall）的模型剔除，不论目录是否收录；目录标记 `deprecated` 或非文本对话（无工具调用）的模型剔除；
   - 同一目录模型族（`family`）内的旧代折叠为最新在售代；末段含字母的限定词变体（`-healthcare`、`-highspeed`、`-pro`、`-preview` 等，末尾 `@region` 标记先忽略）是同代变体，折叠与排序使用其基座（前缀 id，须已收录且同族）的发布日期——变体排在基座之后、也不会把基座挤掉，旧代的变体随基座一代一起折叠；纯数字后缀（`-5`、`-0813`、ISO 日期）是新一代或快照，折叠行为照旧；目录未收录的限定词变体若基座已收录，只继承基座的弃用状态、族与发布日期，不继承名称与思考强度等能力元数据；
   - 唯一的例外是 MiniMax 第一方目录供应商（`minimax`、`minimax-coding-plan`、`minimax-cn`、`minimax-cn-coding-plan`）下的 `MiniMax-M2.7`：供应商已下线该模型，但对老套餐用户照旧服务（请求路由到 `MiniMax-M3.1-Flash`、按 M2.7 套餐计费），因此该 id 原样保留、请求照原 id 发送——不因目录 `deprecated` 标记剔除，也不随 `minimax-m` 族折叠；思考档位取路由目标 `MiniMax-M3.1-Flash` 的目录记录（M2.7 自己的记录没有档位；目录未收录该模型时沿用自身记录、不带档位），其余元数据沿用自身记录，上下文窗口同样是 M2.7 的 204,800——端点按该 id 限制输入（超出即拒绝），路由到 M3.1-Flash 不改变窗口。其他已淘汰模型、限定词变体（如 `MiniMax-M2.7-highspeed`）与其他供应商不适用；
   - 目录未收录的模型在自建端点上一律保留；在目录供应商下，仅当目录已收录的模型数不足未收录模型数的两倍时保留（此时目录显然没有覆盖该端点）；
   - 结果按目录 `release_date` 新到旧排序（无日期者殿后）。

   首跑向导、`/connect` 和 `agent setup` 依次读取模型清单中的 `context_window`、`context_length` 和匹配目录中的 `limit.context`，将首个有效正整数写入 `models.yaml` 的模型条目。自定义网关可以为每条路由声明独立的窗口。`agent setup --dry-run --json` 可预览每个模型的 `context_window`，未知时为 `null`。已有配置也可直接在对应模型下填写 `context_window`，单位为 token。

   自定义端点优先使用模型清单里的 `reasoning_options`、`supported_reasoning_efforts` 或 Anthropic `capabilities.effort`。缺少档位时，按模型 ID 查找目录记录，优先使用 ID 中明确指定的供应商（如 `openai/gpt-5.5`），其次是所选协议的第一方供应商，再取其他同名记录中一致的档位。跨供应商匹配只补思考选项，保留实际端点返回的模型 ID 和清单。OpenAI 兼容端点通过 `reasoning_effort` 接收强度，Anthropic 协议通过 `output_config.effort` 接收。

   自定义模型的档位未知或同名记录存在冲突时，`reasoning_options` 保存 `type: manual_effort`。向导和 `/model` 会提示手动档位未经验证，`agent models --json` 对这些模型返回 `reasoning_unverified: true`。保留 `Use endpoint settings` 时由端点决定，确认端点支持后可选 `low`、`medium`、`high`、`xhigh` 或 `max`。端点拒绝所选强度时，用 `/model` 重新选择 `Use endpoint settings`。端点明确声明不支持思考时直接保存模型。

   已匹配供应商的端点无清单路由或不可达时回退目录列表并应用同样的收敛，鉴权/限流错误就地报错。清单在保存时固定，重新执行 `agent setup`（或 `/connect` 选同一供应商 id）刷新。后续步骤可用 Esc 逐步返回并保留表单草稿。
4. 在模型列表中按 Enter 或点击目标模型：有思考选项时进入「Thinking intensity」。已知档位优先选中 `medium`，没有 `medium` 时选中第一档，手动档位默认选中 `Use endpoint settings`，`enter` 确认保存、`esc` 返回模型列表；无思考档位的模型直接保存。随后立即作为默认模型将供应商段原子写入 models.yaml（0600、跨进程文件锁 串行、写前校验、保留已有内容；已有 `default_model` 优先，若其引用的条目在本次合并中消失则改用本次所选或移除），首跑向导同时把所选模型与思考档位写入 `default_model` 与 `default_thinking`，保存后直接进入会话，无需额外保存按钮。聊天中的 `/connect` 在 LLM 选项卡复用此流程：保存即合并进该会话加载的 models.yaml、刷新模型列表并把会话切换到所选模型与思考强度。

### agent models：离线查看模型目录

```bash
snow-agent agent models
snow-agent agent models --json
snow-agent agent models --config ./llm/models.yaml
```

只列出已配置的模型，不读密钥文件、不访问网络。`--json` 输出 `{schema_version, ok, models:[{id, provider, provider_name, protocol, model, reasoning, reasoning_levels, default_reasoning, context_window, default}], config_path}`。将 `id` 原样传给 `--model`，`model` 为上游名称。`default: true` 标明新会话实际选用的模型。`reasoning_levels` 列出可传给 `--reasoning` 的字符串，包括强度名、`on` / `off` 或 token 预算数字。`default_reasoning` 为已保存且仍可用的档位，否则是 `null`。

### 自定义聊天规则（agent rules）

`agent chat` 和直接运行 `snow` 进入的聊天会在每轮开始时自动加载匹配的规则。用 CLI 管理规则，无需启动聊天或配置模型。

```bash
snow agent rules add --prompt '请用简体中文回复。'
snow agent rules add --path . --prompt '改动后用 pytest 验证相关模块。'
snow agent rules list                  # 所有规则，按添加顺序列出 ID、作用范围和提示词
snow agent rules list --cwd . --json   # 当前工作区命中的规则，按发送顺序列出
snow agent rules update ID --prompt '运行 pytest -q。'
snow agent rules update ID --path ./backend
snow agent rules update ID --global
snow agent rules remove ID
```

- 新增时省略 `--path` 即全局生效。指定目录后，工作区是该目录本身或其子目录时生效。保存时展开 `~`，相对路径按运行命令的目录解析为绝对路径，并解析符号链接。匹配依据是聊天工作区（包括 `--cwd` 或恢复会话绑定的目录），与工具访问的文件无关。
- 同一范围可添加多条。先发送全局规则，再由父目录到子目录逐级发送，同一范围按添加顺序。模型遇到冲突时优先遵循本轮明确要求，其次是更具体的目录规则。规则不改变 Plan 模式和工具权限。
- `update` 保留未指定的字段及原顺序。`--path` 与 `--global` 互斥。各命令支持 `--json`，规则包含 `id`、`path`（全局为 `null`）和 `prompt`。配置目录中的 `rules.yaml` 由 CLI 写入，可用 `snow config path` 查看路径。
- 规则随工作区上下文发给聊天主模型，修改从下一轮生效。规则本身不写入对话历史，恢复会话时加载当前配置。`agent run`、子 Agent 和独立 Goal Reviewer 不自动加载。提示词会发给所选模型，请勿写入密钥。

### 伴随 Buddy（agent buddies）

在聊天里输入 `/buddy` 开启或关闭内置导师 `mentor`，也可以用 `/buddy NAME` 操作指定角色。启用状态按工作区保存在 Snow 配置目录的 `buddy_state.yaml`，指定模型文件 `--config` 时也使用该目录。每次切换只保存指定角色的开关。新建、恢复会话或切换项目时，聊天会读取目标工作区的开关。每个主会话的每个角色单独保存历史。关闭再开启同一角色可以接着问，新建主会话则从头开始。保存失败时，当前聊天保留原来的开关状态。

用 `/model-buddy [NAME]` 设置角色回答时使用的默认模型。只有一个角色时直接打开模型列表，多个角色时先选名称（已启用的角色预选，`/model-buddy NAME` 可跳过）。模型列表与 `/model` 相同（常用与供应商选项卡、搜索、收藏），首行多出「Follow current chat model」：这是未配置时的状态，带 `Current` 标记，选中即回到跟随当前聊天模型。选定模型后同样经过思考强度页，停在该角色已保存的档位（模型提供时），否则停在该模型的起始档位。确认后写入 `buddies.yaml` 的 `model` 与 `thinking`，从该角色的下一次回答生效，正在进行的回答不受影响；聊天模型与 `default_model` 保持原样。轮次运行或停止中时提示先结束当前轮并保留草稿。

开启后，内置导师会在以下两类场景下自动入场：主回复不尽不实、遗漏关键前提/边界/证据、论断缺乏支撑或堆砌术语没说人话；或主回复过于冗长、细节堆砌、没从第一性原则讲清根本原因，以及包含复杂交互/分支/状态变化适合用图解释时。即使长文开头写了文字结论或分了标题，只要还没有 Mermaid 图，导师仍会尝试入场提炼。只有简短确认、简单事实答复，或已经用通俗语言讲清根因（复杂逻辑已附图）时才保持安静。

Buddy 默认收到主会话中用户的原始问题、后续纠偏和主助手的最终答复正文。它们按原消息顺序与该角色自己的自动讲解和 `/ask` 问答交错排列。默认传入的文本会遮盖可识别的凭据，图片用标记表示。即使某轮没有触发讲解，后续提问也能引用那轮问答。主线还在运行时，`/ask` 可以参考主助手正在处理的问题。每个角色独立保存问答，切换角色模型或思考档位后仍能续问。主模型不会收到这些问答。

有 `Read` 权限的 Buddy 会收到当前主会话的 `sessions/<id>.jsonl` 实际路径。它可按需查阅提问时已提交的完整记录，包括模型返回并保存的思考、工具参数和结果、图片数据。供应商未返回的思考无法查阅，加密或遮蔽字段按原样保存。默认引用标注原始行号，`Read` 可用 `message_line` 定位到指定消息。长记录分段返回，保持 `message_line` 不变并按返回的 `offset` 续读。

**原始记录可能含敏感数据。** Buddy 用 `Read` 或 `Grep` 读取该文件时，匹配的原文会发给该角色所用的模型，包括与主模型不同的供应商。请据此选择 Buddy 模型和工具权限。

自动讲解和 `/ask [NAME] 问题` 直接提问都优先用一张 Mermaid 图说明流程、分支、交互或状态变化。用一句话更容易讲清时，导师直接用文字回答。自动讲解从第一性原则用通俗语言指出根本原因或核心缺口，必要时先查阅相关文件或主会话记录，提示词要求图外文字最多两句，中文控制在 90 字以内。终端保留完整回答。直接提问按用户要求的深度回答，多个 Buddy 同时启用时须指定名称。

Buddy 自动跟进或回答 `/ask` 时，可以继续编辑和发送主线消息。主线空闲时按 Enter 直接开始下一轮，运行中仍可排队或纠偏。Buddy 会继续完成回答，显示长回复时保留输入焦点、草稿和光标位置。

Buddy 运行期间只显示一行进度，持续刷新已用耗时并标明当前阶段（`thinking`、`reading`、`answering` 等，等待模型限额时给出重试时间），不显示思考内容、工具调用和中间正文；成功后显示最终回答，手动提问同时显示 `/ask` 原文。失败或取消只提示结果。如果命令转入后台，Buddy 会等命令结束并处理结果后再回答。主线空闲时，`ctrl+c` 停止最近一条进行中的侧问。Buddy 提问失败或被取消时，Snow 会停止该次提问仍在运行的命令，已写入的文件会保留。

#### 回看 Buddy 和分叉

首次成功回答后，`/resume` 会在所属主会话下列出该角色的 Buddy 记录。选择主会话可按顺序回看其中所有 Buddy 的回复，继续用 `/ask` 追问。选择某个 Buddy 或输入 `/resume b-<ID>`，可只读回看完整主线和该角色的问答，包含它最近一次回答之后的主线进展。

预览时输入框锁定。按 `esc` 或 `ctrl+c` 回到当前聊天，不创建副本。按 `enter` 确认分叉，Snow 会把预览时的上下文复制到同一工作区的新常规会话，沿用这个 Buddy 上次回答的模型和思考档位。模型已移除时回退到默认模型。新会话使用主 Agent 的提示词和 Auto 工具权限，可直接讨论、修改代码或切换模型。

可以对同一份历史多次分叉。分叉后的对话互相独立，后续消息不会同步到原主会话或原 Buddy。文件改动在同一工作区内共享。删除主会话会一并删除其 Buddy 记录，已创建的分叉仍可使用。`--continue`、`--session` 和 `agent sessions` 管理常规会话，包含确认创建的分叉。

#### 选择决策模型

在 `/connect` 从 LLM 供应商列表按 `←` 进入 **Decision model**，或直接输入 `/decision-model` 打开同一向导的 Decision model 选项卡（`←/→` 可切到 Web Search 与 LLM）。选择供应商，输入 API Key 后按 `enter`。如果提示可复用已保存的密钥或同一端点的聊天凭据，留空按 `enter` 即可。模型列表预选刚校验通过的模型（已配置的模型仍在列表中时预选它），按 `enter` 保存。配置从下次判断生效，当前会话和默认聊天模型保持原样。

供应商来自两处。**OpenCode Go** 与 **OpenCode** 随包内置，模型取自各自的鉴权目录（见 [OpenCode 模型列表 API](https://opencode.ai/docs/console/api/models)）：Go 使用 `/inference/go/v1/models`，OpenCode 使用 `/inference/v1/models`，只保留 `type: decision`、支持 System One 且未公布下线日期的条目，各可用版本都列出；没有可选项时检查工作区的模型授权和密钥的模型读取权限。其余供应商来自 [models.dev](https://models.dev) 的决策模型目录（`type=decision`；v1 目录不含标记 `v2_only` 的记录，所以用 v2 文档），首次联网后缓存 7 天，过期按 ETag 条件刷新，`SNOW_AGENT_DECISION_CATALOG_URL` 可指向镜像。选项卡打开时先列出内置供应商，目录从缓存或网络到达后补齐；目录不可达时只有内置供应商，`Current` 行会说明。目录只收录 Snow 能调用的两种协议：System One（TypeSafe）与 OpenAI Decisions API（如 Vercel AI Gateway）；其他协议的模型、已弃用的模型和地址含账户变量占位的端点不列出。

这些供应商自己的模型列表不暴露决策模型，所以输入密钥后 Snow 依次向目录中该供应商的模型发送一次最小判断请求（最多 5 个）：凭据被拒、额度耗尽、限流或不可达时立即提示，全部不回答则提示此密钥没有可用模型。保存前对所选模型再确认一次（OpenCode 的模型取自它自己的列表，只在保存时确认；目录供应商在列表阶段已回答过的模型不重复请求），不回答则留在列表并提示换一个。

供应商、模型、调用端点（协议与 `base_url`，主机使用自定义路径时另有 `path`）和凭据保存在 Snow 配置目录的 `decision_model.yaml`（权限 `0600`）。复用聊天凭据时只记录来源模型 ID，调用时从当前聊天配置解析，来源缺失或端点变化时需重新配置；目录供应商按 ID 解析复用的凭据时读取本机的目录缓存。旧版本保存的文件没有端点字段，仍按 OpenCode Go / OpenCode 的内置端点调用。

每个自动跟随的 Buddy 按自己的 `activation_prompt` 判断是否需要补充。每次判断都从空上下文开始，只发送入场规则和本轮脱敏后的用户问题与主回复片段。不加载主会话、Buddy 或此前判断的历史，不提供工具。判断请求和结果不写入 Snow 会话库、转录或诊断日志。Buddy 入场后的正式回答照常使用和保存角色历史。

Snow 优先调用已配置的决策模型。未配置决策模型、额度耗尽或请求被限流时，Snow 自动用该 Buddy 的回答模型和思考档位判断一次。角色没有单独选模型时跟随当前聊天。降级判断会消耗对应大模型的用量。下次判断仍优先使用已配置的决策模型。

决策模型的 `enter` 问题通过两种协议发送。System One 端点发送 `noul` 问题并读取 `answers.enter.noul`（见 [System One](https://opencode.ai/docs/console/models/#jev)），Decisions 端点发送 `predicate` 问题并读取同名答案的 `probability`。

两种判断方式都要求概率达到 0.6 才启动该角色回答。低于阈值时直接跳过，不再让其他模型复判。配置损坏、其他请求错误、判断结果无效或整个判断过程超过 35 秒时跳过本次自动跟随。`/ask` 直接向已启用的角色提问，无需决策模型。新的主回复会替代尚未完成的判断，手动提问会取消该角色待定的判断。

#### 设置角色和准入条件

```bash
snow agent buddies list
snow agent buddies show mentor --json
snow agent buddies update mentor --activation-prompt '仅当主回复省略关键因果关系，导致用户难以理解结果时出场。'
snow agent buddies update mentor --prompt '用用户的语言，一两句话解释最关键的因果关系。'
snow agent buddies add glossary --activation-prompt '仅当首次用到影响理解的缩写且未解释时出场。' --prompt '给出缩写全称和一句通俗解释。' --tools Read,Glob,Grep
snow agent buddies update glossary --no-follow-main-replies
snow agent buddies remove glossary
```

- `--activation-prompt` 对应 `activation_prompt`，定义何时入场。`--prompt` 对应 `prompt`，定义入场后如何回答。缺少准入条件时，内置导师使用导师标准，自定义角色使用通用标准。`--no-follow-main-replies` 只保留手动提问。
- `--model` 指定 Buddy 回答时使用的模型 ID，来自 `snow agent models`。省略时跟随当前聊天模型。`thinking` 是可选的思考档位，取该模型在 `snow agent models --json` 中 `reasoning_levels` 的一项（如 `high`、`on`、`4096`）；省略时角色沿用自己模型的起始档位，模型与聊天相同时沿用聊天的档位。`update` 换 `--model` 会清除已保存的档位，只改其他字段时保留。各角色使用自己的系统提示词。
- `--tools` 决定可用工具，可从 `Glob,Grep,Read,WebFetch,WebSearch,Bash,Write,Edit` 中选择。内置导师和新建角色默认只用 `Glob,Grep,Read`。Auto 下，获准自动跟随的角色和手动提问使用同一套工具，授予 `Bash`、`Write` 或 `Edit` 的角色可以直接改动文件。Plan 下提交的提问仅允许只读工具。
- `buddies.yaml` 全局保存角色定义。`update mentor` 可覆盖内置导师，移除覆盖后恢复内置定义。聊天在新建或恢复会话时读取 CLI 修改。各命令支持 `--json`。

### 搜索 provider 配置（agent search）

内置 Agent 的 `WebSearch` 工具经用户自备凭据的搜索服务执行。凭据保存在配置目录的 `search.yaml`（目录遵循 `SNOW_AGENT_CONFIG_DIR`），已接入 Exa 与 Tavily，可同时配置多家；支持的 provider 及其配置状态以 `agent search list` 为准。

```bash
# 支持的 provider、配置状态与默认标记（离线：不读密钥内容、不访问网络）
snow-agent agent search list --json

# 添加或更新凭据：密钥经 stdin 传入并内联保存，或引用一个密钥文件（不复制内容）
printf '%s\n' "$TAVILY_API_KEY" | snow-agent agent search add --provider tavily --api-key-stdin
snow-agent agent search add --provider exa --api-key-file ./exa.key --json

snow-agent agent search default exa    # 指定默认 provider（须已配置）
snow-agent agent search remove exa     # 删除凭据条目（被引用的密钥文件不删除）
```

- `search.yaml` 的 `providers` 下每个条目带 `id` 与恰好一个 `api_key`（内联，文件以 0600 保存）或 `api_key_file`（单行密钥文件的引用，相对路径按配置目录解析）；可选 `default_provider` 指向其中一个 id。密钥不进环境变量、日志与输出，也没有接受它的命令行参数。保存不访问网络，也不向搜索服务验证密钥。
- 默认 provider：显式 `default_provider` 优先；只配置一家时它自动成为默认；删除默认 provider 后只剩一家时，剩下的那家自动成为默认，否则按配置顺序先使用第一家。
- id 没有对应已接入组件的条目保留在文件中但不参与搜索，`agent search list` 以 `unrecognized` 列出；这样的条目仍可用 `agent search remove` 清理。
- `--json` 结果：`list` 为 `{config_path, default_provider, providers:[{id, name, doc_url, configured, default, key_source}], unrecognized:[{id}]}`，`add` 为 `{config_path, default_provider, provider:{…同上…}}`，`default` 为 `{config_path, default_provider}`，`remove` 为 `{config_path, removed, default_provider}`。查看类操作不读取密钥内容，也不访问网络。

### agent chat：交互式 TUI 对话

```bash
snow-agent agent chat
snow-agent agent chat --config ./llm/models.yaml --cwd /workspace/repo
snow-agent agent chat --worktree feat-auth --worktree-base main   # 在受管隔离 worktree 中启动
snow-agent agent chat --continue                       # 恢复该工作区最近一次持久化会话
snow-agent agent chat --session s-9a1b2c3d4e5f6071     # 按会话 ID 恢复
```

- 与无参数运行 `snow-agent` 打开的是同一 TUI；`--model` 指定起始模型，`--cwd` 指定工具工作区（省略时默认启动时的当前目录，即使位于 Git 子目录内）。`--worktree NAME [--worktree-base REF]` 显式创建或附着 Snow 托管的隔离 Git worktree 并在其中启动会话（详见 [Git Worktree 隔离](#git-worktree-隔离agent-worktree)；单独传 `--worktree-base` 或与 `--session` 同用报 `invalid_arguments`；与 `--continue` 同用时仅附着已存在的受管 worktree，不存在报 `worktree_not_found`，再恢复该 worktree 的最近会话）。`--continue` 恢复该工作区最近更新的持久化会话（无历史时报 `session_not_found`）；`--session ID` 恢复指定会话（默认进入会话绑定的原工作区，普通目录已丢失报 `invalid_workspace`，受管 worktree 目录已删除报 `worktree_missing`；显式传了不一致的 `--cwd` 报 `session_cwd_mismatch`）。`--continue` 与 `--session` 互斥（同时给出报 `invalid_arguments`），已有聊天宿主时直接连接，否则由新宿主取得会话独占锁（被其他执行进程占用报 `session_in_use`）；恢复时提示 `resumed` 并标明会话 ID、轮次数与模型 ID，然后逐轮回放全部已保存的对话，保留用户输入、Markdown、思考与工具往来。终端使用原生滚动缓冲承载回放，完整历史同时载入模型上下文。缺少已渲染转录的轮次（如旧会话或 `agent run` 产生的轮次）以完整消息重建，包括正文、已保存的思考内容和工具往来。原来的显示开关、耗时和仅供界面显示的工具详情依赖已保存的终端转录，原模型已从 models.yaml 移除时自动回退当前默认模型并打印 `model '<旧 id>' is no longer configured; using '<当前 id>' (history preserved).`。聊天以内联方式运行，不单独建滚动条、不开启鼠标上报，对话逐行打印进终端常规缓冲区，向上滚动回看历史、滚轮与触控板滚动、拖选与复制都交给终端原生能力。启动时显示产品名称、版本、当前模型与思考档位、工作区和 Git 分支（处于受管 worktree 时同时标明 worktree 标识与分支）。模型名省略供应商命名空间与显示名，模型没有思考选项时省略档位。

- 有后台 Bash 命令运行时显示命令编号、摘要、已耗时和运行中的总数，预览最多包含两条命令，其余数量汇总。可用 `/bg` 查看和管理。待发预览以 `queued`、`steering...：` 或 Goal 的 `steering [i]` 区分状态，普通待发项按 Steer 优先显示。最多预览三条，其余数量汇总。打开斜杠补全后，可随选项移动浏览候选。
- 普通轮次和 Goal 执行阶段默认显示 `running…`。收到非空白的思考内容或推理摘要后显示 `thinking…`，收到思考结束信号、正文或工具调用时恢复 `running…`。等待首个响应片段、执行工具和重试请求时显示 `running…`。Goal 检查与评审单独显示进度。没有运行活动、待发事项或待处理结果时不显示活动提示。普通轮次从开始处理消息时计时，排队时间不计入，中途纠偏不重置计时。每轮完成、失败或取消时，聊天记录显示本轮总耗时（`Total time`），不足一秒记为 `<1s`。Goal 的每轮耗时包含检查和评审，整个目标的累计活跃时长在暂停期间停止计时。运行中仍可停止或暂停，有待发消息时可用 `enter` 纠偏，暂停后有恢复入口。停止提示 `stopped` 随草稿改动清除。工作区路径用 `~` 缩写家目录，有命名分支时显示当前分支，路径缩略时保留末尾目录以帮助辨认。界面报告模型、思考档位、模式、启用的视图、上下文已用/窗口（`ctx 已用/窗口`）和累计 token。窗口未知时窗口位置显示 `?`，已用量照常显示、徽标不隐藏；行宽不足时最先挤掉累计 token，上下文占用保留到最后。占用达到 80% 和 95% 时分别提示警告和危急状态，估算的已用量带 `~`，百分比与窗口来源用 `/usage` 查看。
- 在聊天输入框按 `ctrl+v` 从运行 Snow 的设备读取剪贴板图片。macOS 终端支持转发 `⌘V` 或粘贴临时图片路径时也可用 `⌘V`。终端单独粘贴系统临时目录中的 `pasted-image-*.png` 路径时，Snow 当场读取图片，发送时无需保留临时文件。其他文件路径和混合文本按原文粘贴。Windows 优先通过 Windows PowerShell 读取，缺失时使用 pwsh，WSL 通过 Windows PowerShell 读取，Linux 桌面使用 Wayland 的 `wl-paste` 或 X11 的 `xclip`。可连续粘贴多张、穿插文字或只发图片。按 `←` / `→` 整体选中或越过图片，`backspace` / `delete` 整张删除，`ctrl+z` 撤销。手动输入或复制标记文字不会附上图片。
- 粘贴和 `Read` 共用单图压缩规则。Snow 在读入时处理 PNG，源文件最多 64 MiB，解码时检查像素上限。送给模型的单张图片宽高各不超过 2000 像素，Base64 编码后最多 5 MiB。超限时按需等比缩小、重新编码，透明图和小图优先使用 PNG。原文件保持不变。
- 在限额内，只有 Base64 超过 384 KiB、总像素数超过 65,536 且采样判断为不透明的 PNG 才会尝试转为 JPEG。转码后更小才采用。后续请求与会话恢复直接复用首次选定的图片数据。
- 请用 `/model` 选择支持图片输入的模型。发送时按草稿顺序把图片作为原生图片内容交给模型，排队、纠偏和草稿召回保留附件。图片数据随已完成轮次写入会话 JSONL，未完成轮次或限额暂停期间保存在本机恢复记录中，恢复会话或切换模型后仍会随上下文发送。转录、历史召回工具和 `agent sessions show --messages` 只提供图片标记或元数据。
- enter 发送当前草稿：普通轮次运行中或模型请求因限额暂停时先入队；清空草稿后再按 enter，将最新待发消息切换为 Steer（中途纠偏）。Goal 运行期间的输入进入下一轮纠偏（见 `/goal`）。有未完成轮次时，发送草稿会将它作为新指令直接续接该轮。其余空闲状态下，有草稿则启动下一轮，空草稿则继续被暂停的待发项；ctrl+n（备选别名 ctrl+enter）把草稿加入 Queue 通道（运行中保持 pending，暂停态追加且维持暂停，空闲未暂停立即启动），ctrl+p 把最早一条 queue 提升为 steer 且不改草稿。
- 按 `shift+enter` 在光标处插入一个换行，草稿不会发送或入队。直接在本机 macOS 自带的“终端”中使用时，若终端只发出普通回车，Snow 会在收到回车时检查 Shift 是否仍按下。通过 SSH、tmux 或 screen 使用时，换行取决于终端能否传递组合键；tmux 需要 `extended-keys` 为 on 才把 Shift+Enter 作为独立按键送达，未开启时它与普通回车相同。`ctrl+j` 在任何终端下都插入换行（该字节经 SSH 与 tmux 不变），也可按终端支持的 `alt+enter`，或在行尾输入 `\` 后按 `enter` 续行（自动去掉该反斜杠）。pageup/pagedown/ctrl+end 只移动草稿光标，滚动缓冲由终端控制。终端输入层同时开启 Kitty flag 1（`CSI >1u`）与 XTerm modifyOtherKeys level 2（`CSI >4;2m`）并处理关联文本及同次读取突发，防止中文输入法选词按 `enter` 误发消息，完成组字后再次按 `enter` 正常发送。空闲且没有弹窗时，界面不向终端写出字节，以保持输入法组词稳定。轮次进行中，对话追加与随后的重绘合并为一次写出，光标在写出前后跟随当前输入焦点。终端应答支持同步输出（DEC mode 2026）时，完整的同步输出序列与重绘在同一次写出内，使组词文本与候选窗持续跟随输入焦点。未应答的终端不接收同步输出序列。除上面的临时图片路径外，bracketed paste 整体按纯文本插入，粘贴内容含中文、`/`、换行或代码不会被执行或拆分，发送前不改写原文。
- 用户消息、思考、工具和回复按事件顺序显示。折叠的流式思考预览跟随最后一个非空行。内容过长时保留最新文字，连续换行时跳过中间行。实时内容超出视口容量时，最旧的对话块先写入滚动缓冲，退出时写入剩余内容。满宽的长行在实时区不会被再次折行；移入滚动缓冲和保存到会话记录的行与实时区显示的换行一致。每段思考展开后最多显示最近 80 行，并标明省略行数。工具开始执行后，实时页面会持续刷新每个进行中调用的状态，即使工具暂时没有新输出；转入后台的命令与已启动的子 Agent 的行在工具组运行期间同样转动，完成通知到达时随工具组一起固定；Goal 验收命令与评审作为独立的进行中行同样持续刷新运行标记，直到命令返回或评审给出裁决；所在工具组的运行状态与耗时同样持续刷新，包括一批调用全部返回后模型思考或等待下一段输出、没有进行中调用的时候，直到正文、Steer、卡片或回合结束才固定。展开详情时也会继续刷新。调用结束时更新同一条记录，包含工具名、目标与结果摘要，适用时还提供增删行统计。耗时达到 100ms 时附耗时。工具组完成后保留最新思考预览和最近三次调用的结果，更早的调用按类别汇总。工具行只陈述调用如何结束，不把模型收到并处理的负面结果当作错误：Bash 非零退出与工具返回的失败（目标不存在、参数不合法等）在行内给出退出码或错误码，默认附一行原因摘要；只有被超时终止的调用标记为 `timed out` 并保留提示，未完成的调用标记为 `cancelled`。回合失败另以错误块报告。中途输入在注入模型上下文后记录为用户消息，final-only 模式也保留它，未定稿的中间叙述按工具行规则处理。回答支持 Markdown 流式输出，表格在内容完整后呈现。每轮成功、失败或取消时，只汇总本轮留下的文件改动（Git 仓库内只含仍未提交的路径）。没有新改动时不显示汇总。汇总先给出 `Changed N file` / `Changed N files` 数量标题，再逐文件列出改动类型标记（`A` 新建、`M` 修改、`D` 删除）、路径，以及该文件本轮经 `Edit`/`Write` 累计的增删行数（`+n` / `-n`，没有增删行时省略统计）。仅由 Bash 或子进程改动的文件列出类型和路径。同一文件还经 Edit/Write 改动时，行数只累计 Edit/Write 的增删。路径超出可用宽度时从左侧裁剪并保留文件名。超过 6 个文件时折叠为前 5 个并附剩余数量提示，可用 `ctrl+o` 展开完整清单。错误 `error[code]: …` 与后续操作 `next: …` 在任何过滤模式下都打印。
- 首跑向导和聊天主界面连续按两次 `ctrl+c` 可退出，确认窗口为 2 秒。主线和侧问均空闲时提示 `Press ctrl+c again to quit.`。有草稿时先清空，可用 `↑` 召回。普通轮次中提示 `Turn stopped · ctrl+c again to quit`，同时中止本轮正在运行的工具、在途 Web 请求以及本轮自己转入后台的 Bash 命令（按命令编号报告取消），此前已结束轮次留下的后台命令不受影响、继续运行并在完成后照常通知。已注入本轮的 Steer 随轮回滚，未消费的 Steer 和 Queue 暂停并保留。Goal 运行中提示 `Goal paused · ctrl+c again to quit`。其他按键取消退出确认。用 `esc` 关闭斜杠菜单。聊天内的弹框中，`esc` 与 `ctrl+c` 都按当前层级返回上一级或关闭弹框，这次按键由弹框消费。空草稿且空闲时可用 `ctrl+d` 退出，`/exit` 与 `/quit` 也可直接退出；断开终端或切换会话后，后台命令继续由原会话处理。
- 普通轮次运行中，第一次 enter 提交消息显示 `queued`，本轮完成后按 FIFO 开启新轮。空草稿再按 enter 会转向最新一条待发消息，显示 `steering...：原文`。携带纠偏的请求首次返回非空白的思考片段、正文片段或工具调用时，消息立即转为普通用户消息。即使开启 Final-only 或正文仍在缓冲，这条规则也生效。若仍有待发消息，活动行可以提示 `enter steer`。未完成的模型响应会被关闭，下一次请求携带纠偏；模型请求发出前已 pending 的 Steer（含回合开始前已提升的条目）随该请求注入。等待模型限额重试时提交的 Steer 立即结束等待并当场携带纠偏重试。正在执行的工具批等调用与结果全部配对后再注入。Queue（排队待发）在本轮结束进入空闲边界且无未消费 Steer、未暂停时，按 FIFO 逐条开启新轮。`↑` 取回最近一条待发项（不区分通道，按最新提交）回填草稿供编辑后重发；取消或失败会把全部待发项原样保留并切入暂停态，此时 `↑` 召回编辑、ctrl+p 提升、ctrl+n / `/queue <text>` 继续暂存（维持暂停）、空草稿 enter 或带草稿 enter 显式恢复（恢复后按 Steer 优先、Queue 次之弹出）。此队列是内置会话的内存输入控制（`SessionInbox`，进程退出即释放，不持久化），与跨 Agent 委派的任务队列（Task-FIFO）完全无关。
- 聊天回复和 Plan 方案里的 `mermaid` 代码块闭合后，Snow 将其显示为本地预览链接。点击链接，或把完整的 `file://` 地址粘贴到运行 Snow 的机器上的浏览器。页面支持拖动、缩放、适应窗口、全屏、切换主题、查看和复制源码、导出 SVG 或 PNG。图表在浏览器中离线渲染，解析失败时页面给出错误和源码。代码块未闭合或无法写入预览时，终端保留代码。
- 预览保存在配置目录 `diagrams/`，HTML 包含图表源码，相同内容共用文件。所有图表引用同目录下的 `assets/`，无需启动服务。删除会话不会删除共享的预览文件。可清理该目录，恢复已有会话时 Snow 根据原始消息重新生成图表。预览链接只用于聊天显示，模型上下文和 `agent run` 的输出保留 Mermaid 原文。
- 按 `ctrl+o` 展开当前会话全部轮次的思考、Mermaid 源码、已完成和运行中的工具调用、Goal 检查与评审详情，再按一次整体收起。被折叠的改动文件汇总同样随详情展开与收起。两次切换都按原顺序刷新整段会话，后续输出沿用当前选择。并发工具按调用顺序排列，结果在对应调用处更新。展开的分组超出视口后仍可查看先前的步骤，正在执行的 Bash 和后续思考继续更新。通过 `--continue`、`--session` 或 `/resume` 恢复时，详情按已保存的消息顺序重建，恢复前在 Final-only 下完成且未展开过的轮次同样只显示用户消息与答复，按 `ctrl+o` 后才出现其思考与工具调用。
- 有可展开内容时，整体刷新会清空终端屏幕与滚动缓冲并重绘当前会话。终端中早于本会话的输出也会被清除。输入框、原生滚动和拖选复制保持可用。尚无可展开内容时，按键只切换后续输出的显示方式。
- `Edit`/`Write` 展示带行号的 Diff 预览，超长时截断并标明省略行数。`Bash` 与 Goal 检查分别提供 `stdout` / `stderr` 预览，超长时保留头尾并标明省略行数。`Read`/`Glob`/`Grep`/`WebFetch`/`WebSearch` 等工具展示结构化参数与结果列表/摘要，非法 JSON 参数以 `args (invalid JSON)` 标出。参数与结果分别按 4096 UTF-8 字节上限裁剪并标注 `…[truncated]`。全部展示数据取自循环工具事件或持久化中立消息（信封、执行耗时与只用于展示的 Diff 元数据），展示层不读取工作区文件。
- ctrl+t 或 `/view` 切换「只看最终回复」模式：开启后不再打印思考行、报告了结果的工具行（成功、非零退出或失败）及工具前的过渡文本，每轮仅保留用户消息、最终答复、被截断的工具行（`timed out`、`cancelled`）、错误块与改动文件清单。它只作用于开启之后的输出；已写进滚动缓冲的行不受影响。开启期间隐藏的思考与工具调用仍记入当前会话的历史，页面与滚动缓冲都不显示；关闭后再按 `ctrl+o`，它们随整段会话的重绘出现，与其它轮次一样展开或收起，再次开启也不会撤回或重复打印。关闭开关本身不补显，Final-only 保持开启时按 `ctrl+o` 也不显示这些过程。状态区显示 `final-only` 与 `tool-detail` 的启用状态，切换本身不向对话打印任何内容；开关只在本会话内有效，不改变会话历史。错误块（`error[code]: …` 与 `next: …`）与被截断的工具行在任何过滤模式下都打印。
- shift+tab 在空闲边界切换 Auto 与 Plan 两种会话模式。状态区以 `auto`、`plan` 报告当前模式，终端空间有限时仍可确认 Plan 模式；`/help` 的按键表列出 `shift+tab`。轮次运行中（含子 Agent 未收敛）不切换，只打印 `Finish or stop the turn (ctrl+c) before switching modes.`；切换成功打印一行说明（`Plan mode · read-only research and questions; shift+tab returns to Auto` 或 `Auto mode · the full tool set`）。模式由会话宿主保持。新建会话或从磁盘恢复时默认 Auto，重新接入仍在运行的宿主时沿用其当前模式。
- Plan 模式只读，工具暴露与实际执行两层同时受限：只保留 `Glob`、`Grep`、`Read`、`WebFetch`、`WebSearch`、`HistorySearch`、`HistoryRead` 与 `Subagent`，模型上下文头部注明处于 Plan 模式；模型仍调用 `Write`、`Edit`、`Bash` 时返回 `tool_not_allowed`（只有用户能切回 Auto）。Plan 会话派生的子 Agent 一律没有 `Bash` 与写工具：只能用 `explore` 和 `tools` 全部落在上述只读清单内的自定义角色，`browser`、`general` 及含写或命令工具的角色返回 `subagent_role_not_allowed`。Plan 模式下不启动也不恢复 `/goal`（返回 `invalid_arguments`，提示先按 shift+tab 切回 Auto）。
- Plan 模式另向模型开放两个专属工具，卡片打开前先把实时页面写进滚动缓冲，交互仍使用内联终端。它们只存在于 `agent chat` 的 Plan 会话：Auto、子 Agent、Goal Reviewer 与 `agent run` 均不提供；参数不合法时返回 `invalid_params`，不出卡片。
  - `AskUserQuestion(questions)`：1–4 个问题，每个含 `header`、`question`、2–4 个带说明的 `options` 与可选的 `multiSelect`。调用时回合停在一张内联卡片上直到用户作答，随后同一回合带着答案继续。`↑/↓` 移动选择，`pageup` / `pagedown` 翻阅问题和当前选项的说明，`enter` 选择：单选即选定并进入下一题；多选时按 `enter` 切换选中状态，再用 `Submit · N selected` 提交本题。`Other…` 打开自由输入框（`enter` 确认，`esc` 或 `ctrl+c` 回到选项列表，空输入不确认），`←/→` 在题目间切换。选项列表中按 `esc` 或 `ctrl+c` 将取消结果交给模型（`cancelled: true`），同一回合继续。滚动缓冲保留问题标题、问题以及选定的答案，取消时记为 `question dismissed`。
  - `SubmitPlan(plan, suggested_path)` 将方案全文写入转录，再询问 `Implement this plan?`。
    - `Yes, implement this plan` 在同一回合切到 Auto 并开始实现。模型只执行方案要求的改动，方案正文与 `suggested_path` 不落盘。
    - `No, save plan only` 显示模型按仓库约定建议的保存路径。采纳或编辑路径后按 `enter`，切到 Auto 并只写入方案文件。
    - `No, tell Snow what to change` 留在 Plan 模式并打开反馈输入框。按 `enter` 发送修改意见，留空提交则让模型等待用户输入。

    在路径或反馈输入框中按 `esc` 或 `ctrl+c` 返回选项列表。在列表中按这两个键时，模型留在 Plan 模式并等待用户输入。转录记录所选操作以及对应的保存路径或反馈。
- `↑/↓` 在多行或换行输入内先移动光标，到首/末行边界才召回输入历史（回到最新时恢复离开前的草稿）。输入历史按工作区保存在配置目录的 `input-history.jsonl`，跨会话保留最近 200 条：已发送的消息（含 `ctrl+n` 排队发送的）和被 `ctrl+c` 清空的草稿都会记录，斜杠命令与带图片的草稿不记录（后者只在当前进程内可召回）。`/new`、`/clear` 与重开聊天后仍可召回；切换到其他工作区后，召回的是该工作区的历史。ctrl+r 搜索同一份历史，结果仅回填输入区。多行草稿超出可见范围时，可在输入区内滚动。
- `/model`、思考强度选择、`/bg`、`ctrl+r`、`?` / `/help` 和 `/connect` 使用内联交互，终端尺寸变化后仍可继续操作。列表按可用空间展示内容，报告当前所选项和浏览进度。缩放终端时，输入历史、项目、任务、Buddy 和后台命令列表保持选中项可见。模型列表提供名称、当前模型、思考能力和已知上下文窗口。`/bg` 卡片（运行中亦可打开）按运行中在前、最近结束在后列出本会话全部后台 Bash 命令，每行给出命令编号、命令摘要、状态与耗时；终端变窄时只收缩命令摘要，状态与耗时保持完整。列表实时刷新，运行中命令的状态标记持续转动，选中命令的 PID、状态、耗时与最近输出预览随秒更新，按 `enter` 把完整输出快照追加到转录区、按 `k`/`x` 停止选中运行中的命令；另提供 `/bg list`、`/bg show <id>`、`/bg stop <id|all>` 快捷子命令。帮助页提供会话信息、命令和按键，可用 `↑/↓` 滚动。
- `/compact` 在空闲时尝试为较早的工作生成可恢复的摘要，可用 `ctrl+c` 取消。运行中的轮次、Goal 或待续接请求会阻止手动压缩。只有经核查且有收益的摘要才会立即保存。
- 当前占用或预计输入达到已知窗口的 80% 时，Snow 才自动精简旧工具结果。两者均低于阈值时，同一会话继续沿用已发送的工具结果及已有摘录，保持这部分请求前缀稳定。
- 本地精简只处理已被模型消费的结果，保留路径、范围、续读位置、代表性摘录及执行状态等。有 `HistoryRead` 权限时才提示按原编号回查。最新工具批、用户与纠偏原文、后台通知、交互结果、写入反馈及召回结果按原样传递。精简只影响模型请求和输入估算，原始信封、配对、回放和持久化仍可完整读取。
- 配对结果可以证明旧数据已过期。Read 按文件及分页范围比较（本地精简保留每次带图读取的完整结果），成功的 Write 按完整覆盖后的内容逐行比较，成功的 Edit 只精简能定位到替换文本的历史行。Grep 优先保留其他有用命中，已证实的创建、移除、移动或缺失会提示重查受影响的 Glob 条目，其余已报告路径继续传递。新路径是否能进入 Glob 仍取决于搜索范围和忽略规则。相同搜索条件的新完整结果可以替代旧结果，截断结果的缺项不能证明某条匹配消失。
- 单独执行的 `git status`、`git diff` 和可识别的测试或检查重跑按命令参数、工作目录及有效退出状态比较。新快照替代旧快照时保留历史状态，失败后重跑保留能辨认的原始失败诊断和退出码。超时、后台交接、复合命令和不同调用范围不参与这种替代。WebSearch 去重比较查询及有序返回条目，结果变化时保留独立记录。上述判断只读取历史证据。
- 自动压缩时，本地精简节省至少 64 个预计 token 且精简后预计输入不超过窗口的 60%，就直接继续工作。否则，Snow 在发送下一次工作请求前尝试按完整步骤生成摘要，目标为窗口的 50% 以内。已有摘要按字段合并新证据，保留未改字段。摘要与本地精简分别按模型实际发送的视图估算收益。窗口未知时可手动压缩。供应商明确拒绝过长输入且尚未输出时，最多用更小的视图重试一次。收到 `model_context_overflow` 时请换用更大窗口或缩小输入。
- 自动摘要未通过校验、请求失败或节省不足时，`Context compaction skipped` 会说明原因，当前任务继续使用已有摘要、原文和可用摘录。同一轮内，当前占用与精简后预计输入两者的较大值再增长窗口的 5%（至少 64 个 token）后，才会尝试新的摘要范围。等待期间本地精简照常生效。手动 `/compact`、新一轮对话和供应商明确报告的超限不受这段等待限制。
- 摘要用 `[msg:N]` 指向不含动态 primer 的原始消息编号。新摘要只接收新增可见记录，或前一份摘要同一字段已经保留的来源。模型通过 `HistoryRead(message_index=N)` 核对证据，通过 `HistorySearch` 检索已压缩或摘录的原文。恢复时校验摘要覆盖范围与原始记录的对应关系，并复查引用。
- 采用摘要前，Snow 检查用户约束变更、新旧引用、Bash 的原始退出状态和待验证事项。可判定的错误会被修正或拒绝。完成事项须引用工具结果或用户证据，测试结论和退出码须引用对应的 Bash 结果。引用缺失但能找到该字段提供的证据或所引调用的配对结果时，可与其他有争议的字段一起核查。单次压缩最多发起一次无工具核查，与摘要共享六次模型请求的上限。证据不足、核查失败或收益不足时保留最近可靠摘要和未覆盖原文。检查依赖可见证据和可识别的状态表述，任意自然语言表述仍可能需要查阅原文。
- 压缩进度报告本地精简条数、前后输入估算及摘要结果。用 `/usage` 查看供应商上报的累计用量。核查随摘要请求计入累计并单列，输入估算独立于实际用量。`/usage`、`/sessions` 和 `/goal status` 将查询结果追加到转录。
- 斜杠命令：草稿行首输入 `/` 打开候选菜单。菜单利用对话剩余空间展示候选，超出可见范围时报告浏览进度。可继续输入过滤，按 `↑/↓` 选择、`tab` 补全或 `esc` 关闭并保留正文。系统命令按前缀匹配，skill 可按名称中的任意连续片段匹配。候选先列前缀匹配的系统命令和 skill，再列其余匹配的 skill。例如，输入 `/com` 可同时看到 `/compact` 和 `/s-commit`，输入 `/comm` 可排除 `/compact`。选中 skill 后按 `tab` 补全或按 `enter` 调用，已输入的参数会保留。每个生效的 skill 一条 `/<skill-name>`，说明为 `skill · <来源> · <描述>`，同名 skill 只列生效项；菜单每次打开时重新发现，会话中新建的 skill 随即可见；与系统命令同名的 skill 不进入候选（系统命令保留名称与行为，该 skill 仍可由模型按描述加载）；`/worktree [status|list|enter [NAME] [--base REF]|exit [--remove]]` 查询、列举或原地进入/退出当前仓库的受管隔离 Git worktree（详见 [Git Worktree 隔离](#git-worktree-隔离agent-worktree)）；`/connect` 和 `/provider` 等价，均可在空闲时配置 LLM、Web Search 和 Decision model，`/decision-model` 直接打开同一向导的 Decision model 选项卡，`/model-buddy [NAME]` 为角色选择默认模型与思考强度（多个角色时先选名称）；`/sessions` 和 `/resume` 可随时浏览并切换运行中或已保存的会话，支持传入 ID 或用 `all` 浏览全部工作区。恢复成功后，原对话完整移入终端原生滚动缓冲，聊天只显示 `resumed` 提示与回放的目标会话内容。长历史中较早的轮次随回放滚入缓冲，最新轮次和输入区留在可见区。取消历史列表会返回原对话并保留其可见内容。目标不可用时保留当前连接并显示错误；`/fork [TURN]` 从当前会话的第 `1..K` 轮分叉出独立新会话并直接切换（详见下文）；`/new` 与 `/clear` 语义一致：在当前工作区开启全新未落盘会话，原任务继续执行，磁盘上已保存的历史会话完整保留。重置时将原对话滚入终端 scrollback，再重打启动信息。旧会话已落盘时打印 `previous session <id> kept on disk.`。重置只滚动、不擦除任何已打印的对话行，也不发出擦屏或光标归位序列；终端不应答游标位置上报时改为整屏滚动，之后不再询问；`/steer [TEXT]`（带文本等价提交 Steer，空闲未暂停立即启动，模型请求因限额暂停时立即续接；无参数把最早一条 queue 提升为 steer，无可提升时打印简短用法提示）与 `/queue [TEXT]`（带文本等价提交 Queue，暂停态保暂停、空闲未暂停立即启动；无参数在转录区打印一行待发摘要或 `inbox is empty.`）；`/<skill-name> [参数]` 直接加载并使用对应的 skill：Snow 解析 skill 名，把该 skill 的正文与命令后的文本一并作为当次任务交给模型（详见「Skills」）；运行中提交时按 Queue 通道排在当前轮次之后，不劫持进行中的轮次，转录、待发预览与 `↑` 召回保留所键入的命令；`/help` 与空草稿 `?` 打开同一帮助页。未知命令就地提示并保留输入，不发送给模型，行首以 `\` 开头可把 `/xxx` 按正文发送。
- `/fork [TURN]` 将当前已保存会话的前 `1..K` 轮分叉为独立新会话并立即切换：
  - **调用与交互**：无参 `/fork` 打开轮次选择器，按时间顺序（`1..N`）列出当前会话已完成的轮次并默认选中最新一轮。支持输入关键词按提问、回复、改动文件路径或 `#轮次` 编号即时过滤；用 `↑/↓` 选择、`pageup`/`pagedown` 翻页，预览区域显示所选轮次的元信息（轮次号、时间、模型、工具与文件计数）、提问与回复摘录，以及保留与舍弃的轮次范围（存在运行中后台命令时同时提示切走后这些后台命令会停止）。筛选框为空时按 `space`、或随时按 `tab` 可展开完整轮次预览（完整提问、回复与改动文件清单），展开后用 `↑/↓` 与 `pageup`/`pagedown` 滚动，再按 `space`、`tab`、`esc` 或 `ctrl+c` 返回列表。在列表或展开预览中按 `enter` 直接执行分叉并切换，无二次确认；在列表中按 `esc` 或 `ctrl+c` 取消并返回当前对话。也可直接输入 `/fork <N>` 或 `/fork #<N>` 跳过选择器；参数不是整数时报 `Usage: /fork [TURN]`，超出 `1..N` 范围时报 `Turn <K> out of range (1–<N>).`。
  - **状态与持久化契约**：分叉在单个 SQLite + JSONL 事务中原子复制第 `1..K` 轮的元数据、渲染转录与原始消息到新的独立会话，原会话在磁盘保持原样不动（可随时经 `/resume <原会话 ID>` 切回），且不修改或回滚工作区磁盘文件。新会话沿用当前活跃模型与思考档位，以及原会话的工作区路径与受管 worktree 绑定，并重置为 `Auto` 模式；标题自动衍生为 `Fork · <原会话标题>`（原标题已带 `Fork · ` 前缀时不重复叠加；无标题时回退首轮预览或原会话 ID），摘要取自第 `K` 轮。仅当原会话的压缩摘要覆盖范围落在所复制前缀的有效切点内且校验通过时，才重新签名并继承到新会话（否则舍弃旧摘要）；若原会话本身来自 Buddy 分叉，仅继承 `turn_no <= K` 的伴随展示记录。原会话的待恢复限额请求、运行中后台命令、活跃 Buddy 线程与 Goal 状态均不带入新会话。切换成功后，原对话滚入终端原生滚动缓冲，标明分叉来源与轮次范围（`forked <new_id> from <old_id> · turns 1–K of N · <model_id>`，在 `ctrl+o` 重绘时保留）、回放第 `1..K` 轮并附注原会话保留在磁盘且工作区文件未改动。
  - **前置守卫**：当前会话尚无已完成轮次（0 轮或未落盘）时提示 `No completed turns to fork yet.`，持久化会话不可用时提示 `Saved sessions are not available here.`；轮次运行中或收件箱中仍有待发消息时阻止分叉（须先用 `ctrl+c` 停止轮次并用 `↑` 撤回待发消息）；因模型限额暂停等待恢复且无运行中轮次与待发消息时，允许从已完成轮次分叉。
- `/btw <question>` 和 `/side <question>` 都可以在主任务运行中插问，例如 `/btw 刚才的超时会触发重试吗？`。每次都要带问题，支持多行文本。空参数只提示对应命令的用法。下一条普通消息仍按主会话规则处理。
  - 每条侧问使用独立的临时上下文，沿用提交时的模型、思考档位和模式。它可以参考当时的主线任务及近期可见输出。侧问之间互不继承，问题与回答不进入主会话、待发队列、Goal 纠偏或持久化历史。
  - 侧问可用 `Glob`、`Grep`、`Read`、`WebFetch`、`WebSearch` 调查问题。Auto 还可用 `Bash`，它在同一工作区执行，具备普通命令的文件访问权限。Plan 下禁止执行命令。侧问的工具调用、后台结果、错误和回复归入同一条记录，可在终端回看，`ctrl+o` 切换详情。模型请求单独消耗用量，可能共用供应商额度。
  - 主线运行时 `ctrl+c` 仍按主线规则处理。主线空闲且有侧问运行时，`ctrl+c` 停止最近一条运行中的侧问，保留主线草稿。切走后侧问在原宿主执行，重新接入可查看后续输出。
- `/model` 默认打开常用（`Favorites`）。在列表或空搜索框中用 `←/→` 循环切换常用和各供应商，`↑/↓` 选择，`pageup` / `pagedown` 翻页，`enter` 确认，`esc` 或 `ctrl+c` 返回。列表按终端可用空间显示模型，调整窗口后仍能看到当前选中项。也可以用 `/model <id>` 直接选定模型。有限额请求待恢复时仍可切换。
  - 常用最多 6 个。收藏的模型按收藏顺序优先列出，余位按同一 Snow 配置目录下各工作区已保存的对话轮数从多到少补齐，次数相同优先最近使用的模型。只统计当前可选的模型，每个模型 ID 只出现一次。没有收藏和可用历史时，常用显示当前模型。
  - 在常用、供应商页或搜索结果中选中模型，按 `ctrl+f` 或 `*` 收藏，再按任一个取消收藏。已收藏 6 个时，先取消一个再添加。取消收藏后，高频模型仍可按使用次数进入常用。收藏立即保存，按模型配置文件路径区分，不改变当前模型或默认模型。
  - 在常用页输入关键词可搜索全部供应商，清空后恢复常用。供应商页只过滤该供应商的模型。支持按供应商、名称和 ID 匹配，搜索框有内容时用左右键移动光标，按 `tab` 聚焦列表后可用左右键切换选项卡并保留查询，`shift+tab` 返回搜索框。模型名省略供应商前缀，跨供应商选择时可核对供应商。上游模型与 ID 及其末段均不同时也提供上游模型名。
  - 所选模型带 `reasoning_options` 时继续打开思考强度选择器。已知档位优先沿用当前强度，否则选中 `medium` 或第一档（toggle 为 on，budget 为最小档）。自定义模型的 `manual_effort` 仅在同一模型上预选当前强度，切换到该模型时预选 `Use endpoint settings`。请求参数由内置翻译模式表和 `thinking_params` 决定。
- `/project` 打开本地 Git 项目选择器。每一项两行：第一行是项目名，当前项标 `✓`；第二行是路径，并在同一行给出分支、未提交文件数（没有则标明工作区干净）以及相对已记录上游的领先和落后提交数。选中项左侧有一条贯穿名称和路径的标记，每一项下面有一条实线分隔。没有上游时不显示领先或落后；读不到状态时只保留分支名；`Standalone workspace` 没有 Git 状态。路径放不下时保留末段，并尽量保留 Git 状态。输入名称或路径过滤，用 `↑/↓` 选择、`enter` 确认，`esc` 或 `ctrl+c` 取消。默认选中当前目录所属的最近仓库。在仓库外启动时，`Standalone workspace` 代表原工作目录，本次聊天中可切回该目录。确认当前项会保留原目录和对话，包括从仓库子目录启动的情况。
  - 没有可用缓存时，Snow 在后台扫描用户主目录并报告加载状态。扫描识别嵌套仓库和独立 worktree，跳过任意层级以点开头的隐藏目录、目录符号链接、无权读取的目录、常见依赖目录及主目录下的 `Library`、`Applications`。结果保存在 Snow 配置目录的 `projects.json`。再次打开时自动过滤缓存中的隐藏路径和失效条目。当前仓库即使位于隐藏目录也会显示为当前项，切走后不再列出。新建或移动仓库后，在选择器里按 `ctrl+r` 重新扫描，期间可继续筛选和选择。
  - 选择其他仓库会在其根目录开启新的 Auto 会话，沿用模型和思考档位，按目标目录加载规则和 Skills。原会话的任务继续执行，已保存对话仍绑定原目录。可在相同目录用 `/resume` 恢复，或用 `snow agent chat --session ID` 直接打开原会话。
  - 聊天结束的工作区与启动时不同（例如经 `/project` 切换）、该目录仍存在且不位于受管 worktree 内时，Windows 上打印可复制的 `Set-Location -LiteralPath '工作区'` 命令，路径中的单引号写为两个单引号。macOS 和 Linux 上，`snow` 返回前把 `cd <工作区>` 作为按键输入交给终端，shell 在下一条提示符执行。工作区没变、目录已不存在或退出时仍位于受管 worktree 内时，不向终端注入任何 `cd`，退出码原样保留（退出时仍处于受管 worktree 会在转录末尾保留路径、分支与清理命令提示）。终端不允许程序注入输入时（部分 Linux 内核未启用 `TIOCSTI`，或该终端不是本进程的控制终端），改为在退出后打印一行 `To stay in the chat's workspace, run: cd '<工作区>'` 供手动执行。
- 连续拖拽终端窗口时，聊天暂停重绘，仍接收流式回复。尺寸稳定后，应用保留终端历史和已滚入历史的对话，按顺序补上拖拽期间收到的内容。中英文混排的长行在实时区重新折行，放不下的对话按顺序移入滚动缓冲并保留实时区的折行。在 tmux 中，拖拽期间已滚入历史的提问和回复片段不会随重绘重复输出。草稿和弹窗状态保留，光标恢复到输入焦点。
- 会话历史在内部以协议中立的部件化格式维护：空闲时经 `/model` 切换模型（同协议或跨协议）或调整思考强度均保留当前对话上下文（用户消息、助手回答与工具往来完整保留；thinking/signature 与 `redacted_thinking` 等推理载荷保留在中立历史中，仅向原供应商、端点、请求协议和实际模型回传）。切换成功后保留当前页面并追加切换提示。状态区和仍在当前页面的启动信息同步显示新模型与思考强度。选择未变时不输出提示，切换失败时保留原模型与会话并就地打印错误。切换后立即把新模型与思考强度写入 models.yaml 的 `default_model` 与 `default_thinking`（原子写、跨进程文件锁、写前校验；未知 id 不改文件），下次不带 `--model` 的新会话从这里启动；同时同步进已落盘会话记录，空会话在首次接受输入时写入所选模型。`--continue` 与 `--session` 仍使用该会话自己保存的模型与思考档位。
- 首次输入、模型响应结束和工具批配对后保存进度。取消、失败或宿主退出后可[续接未完成轮次](#续接未完成轮次)。最终回答和本轮消息在同一事务提交，同时清除本轮的恢复记录。提交失败报 `session_persist_failed`，保留最近保存的进度。
- 空闲时输入 `/connect` 或 `/provider` 打开「Connect your providers」，默认进入 LLM；`/decision-model` 打开同一向导并直接进入 Decision model。在列表或空筛选框中用 `←/→` 切换 LLM、Web Search 和 Decision model，各自保留步骤、选择和输入。用 `tab` / `shift+tab` 前后移动焦点。编辑表单或已有筛选词时，左右键移动光标。要保留草稿并切页，先将焦点移到选项卡栏，再按左右键。用 `↑/↓` 选择供应商，`enter` 继续，`esc` 或 `ctrl+c` 返回上一步，在供应商列表中则返回聊天。保存当前类型后回到聊天，其他未保存的草稿随之丢弃。轮次运行或停止中时，命令保留草稿并提示先结束当前轮。
  - **LLM** 可筛选目录供应商或选择自定义端点（输入供应商 ID，按 `tab` 聚焦协议选择器，或在 ID 框按 `↑/↓` 切换协议），确认 base URL、录入 API 密钥、拉取模型清单并选择模型。有已知档位或可手动指定强度时，再确认思考选项。保存将供应商合并进本会话实际加载的 `models.yaml`（含 `--config` 指定的文件），保留其他供应商和顶层配置，刷新 `/model` 列表，并在保留对话上下文的情况下切换模型和思考强度。切换成功后将选择写入 `default_model` 和 `default_thinking`。选择未变时提示 `already the current model`，切换失败时保留原模型。加载已保存文件失败时提示重启。
  - **Web Search** 列出搜索供应商的配置状态和默认标记。选中后按 `enter` 录入或替换密钥，再按 `enter` 保存。在列表中选中已配置的供应商，按 `d` 设为默认，按 `ctrl+x` 移除其配置。变更写入配置目录的 `search.yaml`，当前会话下一次调用 WebSearch 即生效。
  - 密钥字段自动聚焦并遮罩输入，调整终端大小时保留光标。退回上一步会丢弃该字段的密钥。密钥不进入聊天记录、终端滚动缓冲、输入历史或日志。拉取或保存失败时可按提示重试。
- `/goal`：会话内的迭代目标闭环，与 `agent run --goal` 共用同一 Core 编排（验收判据、Reviewer 与硬护栏见「agent run」一节）。`/goal [--check CMD]... [--max-rounds N] [--max-stalls N] [--max-duration DUR] [--check-timeout SEC] [--no-review] OBJECTIVE` 启动一个 Goal：只解析开头连续的 `--` 选项，遇到 `--` 或第一个非选项 token 起的剩余原文原样作为目标（无需转义），`--check` 的值可用双引号包裹；默认启用 Reviewer，须至少有一条 `--check` 或保留 Reviewer。已有 Goal 处于运行或暂停状态时拒绝覆盖（先 `/goal status`、`/goal pause` 或 `/goal clear`），普通轮次运行中须先 ctrl+c；参数不合法时打印错误块且不改变现有状态。每轮依次为 Worker 轮次（照常逐轮持久化）→ `--check` 命令按声明顺序全部执行 → 全部通过后运行 Reviewer，任一未过即把裁剪后的诊断与评审缺口作为下一轮提示。Goal 运行期间输入的普通文本（enter、ctrl+n、`/steer`、`/queue` 同样）不进入 Steer / Queue 通道，而是成为下一轮的纠偏：待发预览区显示 `steering [i] …`（最多预览三条，其余数量汇总），空草稿按 `↑` 可撤回最后一条到输入框重新编辑；下一轮把纠偏置顶吸收，验证全部通过但仍有未吸收纠偏时不会结项。ctrl+c（或 `/goal pause`）立即中断在途模型请求、检查进程组或评审，Goal 转入暂停并保留全部进度（活动行显示 `goal paused` 与 `/goal resume`），退出确认窗提示「Goal paused · ctrl+c again to quit」。暂停期间可照常发送消息人工介入、`/model` 换模型，之后 `/goal resume [--max-rounds N] [--max-stalls N] [--max-duration DUR] [补充纠偏]` 继续（清零停滞计数并清除暂停原因）：因 `max_rounds_reached` 或 `steering_pending_at_budget` 暂停时须把 `--max-rounds` 提高到已用上限之上、因 `max_duration_reached` 暂停时须提高 `--max-duration`，否则明确拒绝并给出增配命令；暂停发生在验证阶段且期间既无人工对话也无新纠偏时，恢复只重跑该轮验证而不重做 Worker 轮次。`/goal` 无参等价 `/goal status`（无 Goal 时打印用法）；`/goal status` 随时可用，打印目标、状态、轮次、停滞、累计活跃时长 / 上限、检查命令清单、Reviewer 开关、最近一轮结论与待生效纠偏条数，仅在暂停或终态另附停止原因；`/goal clear` 仅在暂停或终态可用并打印 `goal cleared`；切换会话不影响原宿主正在执行的 Goal；`/help` 的会话信息带一行 `goal: <状态> (round k/N)`。
- Goal 转录按顺序记录启动信息（目标预览、轮次预算、检查数量与评审配置）、各轮进度、检查结果、评审结论和终态。有纠偏时打印 `steering applied`，构造的续接提示不回显成用户消息。每条检查即时显示运行状态，结束后报告结果和耗时。失败时提供错误摘要，超时记为 `timed out`。用 `ctrl+o` 可查看命令及 `stdout` / `stderr` 预览。final-only 隐藏通过的检查，保留失败检查。评审报告 `achieved`、`continue` 或 `blocked` 及摘要，最多显示 5 条 `gap`，可用 `ctrl+o` 查看 `evidence`。评审结论在任何过滤模式下都保留。终态记录轮次、累计活跃时长与后续操作。
- 需要交互终端：`--json`、`--no-input` 或非 TTY 调用返回结构化 `agent_chat_not_interactive` 并指向 `agent run`。缺少可用模型配置时进入首跑引导向导；退出向导（未保存）以退出码 0 结束。
- macOS 上发送系统通知：普通任务回复完成或失败时各通知一次（存在运行中或待交付后台子 Agent 期间不提前通知，待全部子 Agent 收敛或任务失败后再通知一次），Goal 只在达成或暂停时通知一次，Worker 轮次不单独通知。多个终端接入同一会话时，宿主在轮次或 Goal 结束时按接入顺序选择仍在线、支持且启用了通知的第一个终端发送。切走或断开的终端不参与选择。没有符合条件的终端时跳过通知，切回或重连时只回放内容。普通回复通知只取答复内容，略去代码块、Markdown 标题和强调标记，链接保留名称。首行或首句较短且还有后文时，用这段开头作标题，其余内容作正文；否则直接显示正文。正文压成一行，超过 200 字符时截断并以 `…` 结尾。回复没有可读文本时显示 `Reply finished`，失败时显示 `Turn failed [错误码]`。Goal 通知显示 `Goal achieved` / `Goal failed` / `Goal paused` 和目标简写。按 `ctrl+c` 取消的轮次、`/compact` 等本地操作、侧问（`/btw`、`/side`）与 Buddy 问答（`/ask`）不通知。iTerm2、Ghostty、WezTerm 与 kitty 中由终端自己发出通知，点击通知回到发送它的终端会话；这需要系统设置的通知列表里允许该终端 App 发送通知，未获允许时 iTerm2 不显示通知也不弹授权请求，需在系统设置中手动打开。其余终端以及 tmux、screen 之内不发送通知，其他平台也不发送。`SNOW_AGENT_NOTIFY=0` 可关闭通知，测试套件与自动化借此与桌面隔离。

#### 在聊天中委派和查询本机任务

在 Auto 模式下输入单行 `/task AGENT [--workflow coding|free] [--model ID] [--reasoning LEVEL] 需求`。请先在本机运行 `snow daemon start`。提交使用当前聊天工作区，返回任务 ID 后可以继续聊天。四个命令都由 Snow 直接处理，不消耗当前对话模型的 Token。Plan 模式可以查询任务，提交前用 `shift+tab` 切回 Auto。

```text
/task codex 修复登录异常并补充回归测试
/task snow --workflow free 分析项目架构并输出报告
/task codex --model gpt-6.1-sol --reasoning high 重构登录模块
/task-list
/task-show
/task-show t-1234567890abcdef
/task-history all
```

- `/task` 必须同时指定已支持的 Agent 和非空需求。输入不全时按 `enter`，Snow 在本地提示 `Usage: /task <agent> <prompt>`，保留草稿供补全，不提交任务，也不请求模型。
- 默认 `coding` 沿用委派的 Git 提交流程，执行前已有的未提交改动也会先被提交。仅调研或生成报告时可显式指定 `--workflow free`。模型与思考档位遵循所选 Agent 的委派规则。
- 选项写在 Agent 和需求之间。以第一个非选项词开始的正文按原文提交，正文以 `--` 开头时在其前面加一个独立的 `--`。任务标题从正文提取，连续空白合并为一个空格，超过 49 个字符时保留前 48 个字符并加省略号。
- `/task-list` 浏览当前工作区的执行队列，`/task-history` 浏览异常、已完成和已取消的任务，含归档记录。两者都支持追加 `all` 查看本机全部工作区。用 `↑/↓` 选行，`←/→` 翻页，`enter` 查看详情。
- `/task-show [ID]` 直接打开任务详情。省略 ID 时按提交顺序查找当前工作区的最新任务，包含已结束的任务。详情显示状态、阶段、已知模型、分支、阻塞原因和已有的上报摘要、自测结果及提交记录。
- 列表和详情中按 `r` 刷新，详情中用 `↑/↓` 滚动。按 `esc` 或 `ctrl+c` 返回上一级。从列表进入详情后返回时保留页码和选择。关闭后，非空列表的当前页或直接查询的详情会追加到聊天转录。

### 模型限额恢复

- `agent run`、聊天和 Goal 对各供应商及代理返回的 HTTP 429 使用同一套重试策略。短时限流或原因未确认时，优先遵守有效的 `Retry-After` 和已触发额度的重置时间。没有期限时依次等待 5、10、20、30 秒，每次额外随机延迟 0–10%。同一请求最多自动短重试 4 次，累计短等待不超过 120 秒。供应商明确要求单次等待超过 120 秒时可延后探测一次。
- 多次重试后仍无法确认原因，累计短等待达到一分钟并暂停时，`details.recovery` 保留 `kind: unknown` 并标记 `suspected_window: true`，提示检查套餐重置时间或切换模型。仅凭连续 429 不推断具体窗口或重置时刻。
- 响应明确指出 5 小时额度耗尽时，优先按给出的恢复时间重试。没有明确期限时，从收到限额响应起等满 5 小时探测一次。阿里云 Coding Plan 还支持周窗口（UTC+8 周一零点恢复）与月窗口（缺少期限时手动恢复）。同时触发多个窗口时按最晚的可信恢复时间处理。每个窗口自动探测一次，同一请求最多再按供应商明确延后的期限追加一次探测。
- 余额不足、硬预算耗尽，或明确提示已达到 Token Plan 用量上限且无等待或重置信息时，直接暂停并返回 `model_quota_exhausted`，补充余额或调整预算后可继续。 [OpenAI 限流](https://developers.openai.com/api/docs/guides/rate-limits#rate-limits-in-headers) · [Anthropic 限流](https://platform.claude.com/docs/en/api/rate-limits) · [阿里云 Coding Plan FAQ](https://www.alibabacloud.com/help/en/model-studio/coding-plan-faq)
- 等待时会显示原因和预计重试时间。在聊天中，等待期间把待发消息提升为 Steer 会立即结束等待并重试：此次重试仍受限并进入等待时，活动行显示 `limited again` 和当前重试时间。同一限额的短等待沿用原期限与剩余重试次数，延后探测计入重试次数。`ctrl+c` 或 `/retry cancel` 取消限额等待，将已保存的请求转为可手动续接的未完成轮次。`/exit` 保留进度，有定时恢复的请求在下次打开该会话时按原期限继续等待或立即续接。手动暂停的请求使用 `/retry` 续接。前台命令将等待状态写到标准错误，可用 `snow-agent agent run --session ID` 或 `snow-agent agent run --continue` 手动续接。用 `agent sessions show ID --json` 查看 `recovery` 状态和 UTC 期限。
- 续接使用原会话和此前已配对的工具结果。聊天中暂停的请求可用 `/model` 换模型，请求改在新模型上续接，旧模型的期限与重试预算不再沿用；之后可用空草稿 enter 将待发消息提升为 Steer 续接，`/retry` 直接续接。Plan 轮次从聊天中恢复。Goal Worker 在会话打开期间继续原轮与验收，重新打开后可续接保存的 Worker 请求。Goal 编排进度由当前进程持有。子 Agent 和 Reviewer 的独立请求随各自的内存会话结束。

### agent run：前台执行（普通任务与 Goal 闭环）

```bash
snow-agent agent run 'Summarize notes/ and write summary.md' --json
snow-agent agent run --json < task.md
snow-agent agent run --goal < task.md
snow-agent agent run --config ./llm/models.yaml --model gpt-6-luna 'List the markdown files under notes/'
snow-agent agent run --worktree feat-auth --worktree-base main '实现认证改造' --json
snow-agent agent run --continue 'Then summarize what you changed' --json
snow-agent agent run --session s-9a1b2c3d4e5f6071 'Follow up on that'

snow-agent agent run '让 tests/test_new.py 通过' --goal --check 'pytest -q tests/test_new.py' --json
snow-agent agent run --worktree fix-tests '让 tests/test_new.py 通过' --goal --check 'pytest -q tests/test_new.py' --json
snow-agent agent run '从 notes/ 生成 summary.md' --goal --check 'test -s summary.md' --no-review
snow-agent agent run '补齐 README 的用法说明' --goal --max-rounds 4 --max-duration 20m
```

- 普通任务可传 `--steer-socket PATH` 开放本机端点，运行结束后清理。POSIX 使用 Unix socket（0600）。Windows 使用私有目录下的端点文件，客户端连接其中的 `127.0.0.1` 和动态端口，先发送一行 `{"auth":"<文件中的 token>"}`。随后每个连接发送一行 `{"type":"steer","text":"补充要求"}`。收到 `{"ok":true}` 代表已进入收件箱。没有活动轮次时返回 `steer_not_running`，空文本返回 `invalid_task_input`。同一系统用户的进程均可连接。该参数不能与 `--goal` 同用。
- 普通任务和 Goal 共用同一条提示词。优先使用单个位置参数，包含空格时用引号包裹。提示词以 `-` 开头时放在 `--` 后，例如 `snow-agent agent run -- '--help 的作用是什么？'`。省略位置参数时，从管道或重定向文件读取 UTF-8 文本到 EOF，不等待终端键盘输入。
- 默认执行一次任务。加上 `--goal` 时将提示词作为迭代目标。`--goal` 可放在提示词前后。`--reasoning LEVEL` 指定本次任务或 Goal Worker 的思考档位，随会话持久化，不改写模型配置。
- 普通模式可用 `--session ID` 或 `--continue` 续接未完成轮次，提示词可省略，也可作为追加指令。限额请求仍待恢复时请省略提示词。会话没有待续接内容且未提供提示词时返回 `model_recovery_not_found`，新会话缺少提示词返回 `invalid_arguments`。在 `--goal` 以外使用任何 Goal 专属选项（`--check`、`--no-review`、`--max-rounds`、`--max-stalls`、`--max-duration`、`--check-timeout`、`--reviewer-model`）返回 `invalid_arguments`。
- `--worktree NAME [--worktree-base REF]` 同时适用于普通 `agent run` 与 `agent run --goal`：显式创建或附着受管 Git worktree 并在其中执行任务（详见 [Git Worktree 隔离](#git-worktree-隔离agent-worktree)）。单独传 `--worktree-base` 或把 `--worktree` 与 `--session` 同用报 `invalid_arguments`；与 `--continue` 同用时仅附着已存在的受管 worktree（不存在报 `worktree_not_found`）并恢复该 worktree 的最近会话。任务结束时默认保留 worktree 与分支，不自动删除。
- 普通任务使用 Auto 模式，输出末轮答复与改动文件清单。每轮结束后，Snow 等待仍在运行的后台 Bash 和 Subagent，把完成通知交给模型开启续接轮。中断或退出时终止该会话剩余的后台工作。`agent run` 不提供 Plan 模式、`AskUserQuestion`、`SubmitPlan` 与 `EnterWorktree`。
- **普通任务的总时限**。`--timeout DURATION`（如 `890s`、`5m` 或裸秒数）给普通 `agent run` 设置一条墙钟截止线，包含会话启动、模型请求、恢复等待、后台等待和所有续接轮。到点后取消未结束的轮次并终止剩余后台工作，已有保存的答复时输出最近一轮答复及累计文件清单，JSON 加上 `deadline_reached: true`。首轮答复尚未保存时返回 `agent_run_timeout`。INFO 日志 `agent_run_deadline` 记录截止时仍在运行的后台命令 ID。调用方设置了外部时限时，须为进程清理、输出与调用方收尾留时间。该参数只用于普通任务，省略时等待后台交付完成。
- **后台 Bash 的时限**。普通 `agent run` 主会话的每条 Bash 命令从转入后台起独立计时，默认 10 分钟。模型可在调用 Bash 时用 `background_timeout` 指定后台秒数（正整数，通常最多 7200 秒）。前台等待 `timeout` 不占用后台时限。主动请求 `background: true` 和前台等待到期后自动转后台都适用。例如，预计运行两小时的全量测试可以指定 `background_timeout: 7200`。要给启动、清理等环节留出余量，可用 `BASH_MAX_TIMEOUT_MS=10800000` 将可选上限提高到三小时，再由模型指定 `background_timeout: 10800`。
- **提高时限**。启动 Snow 前设置 `BASH_DEFAULT_TIMEOUT_MS` 提高默认后台时限，设置 `BASH_MAX_TIMEOUT_MS` 提高模型可选上限。两者均以毫秒为单位，向上取整到秒。无效值或低于内置值的设置不生效。默认时限高于上限时，上限随之提高。
- **停止与续接**。模型可通过 `TaskStop(task_id)` 停止不再需要的后台 Bash 进程组，`task_id` 取自当前命令的 `command_id`。其余命令等待各自完成或超时。达到后台时限后，Snow 终止该进程组并把原因、时限和输出交给模型，由模型决定是否用更长时限重跑。
- **等待提示**。轮次结束后仍在等待后台工作，满 5 秒时向终端上的 stderr 提示一次，列出命令 ID 或 Subagent。使用 `--json` 时仅在 stdout 不是终端、stderr 是终端时提示。设置 `SNOW_AGENT_LOG_LEVEL=INFO` 后，`agent_bg_wait` 记录仍在等待的命令 ID 和 PID，`agent_bg_stop` 记录模型请求停止的命令与状态。
- **Goal 闭环（`--goal`）**：在前台迭代推进一个目标，直到验收通过或触达护栏，与 `agent chat` 内的 `/goal` 共用同一 Core 编排。每轮 Worker 等后台 Bash 和 Subagent 完成并交付结果后才进入验收。用户暂停 Goal 时会取消在途子 Agent。此前已结束轮次留下的 Bash 命令继续运行，相关通知在恢复后交付。验收判据由 `--check CMD`（可重复，至多 10 条，单条 ≤ 8192 字符；每轮 Worker 结束后在工作区根按声明顺序全部执行，全部退出码 0 且未超时才算通过，单条超时取 `--check-timeout`，1–600 秒、默认 120，超时即判失败并终止进程组）与独立 Reviewer（默认启用，`--no-review` 关闭，关闭时至少要有一条 `--check`）组合而成：检查未全过则短路跳过评审；全部通过后，Reviewer 在一个只含 Glob / Grep / Read 的隔离只读会话里（不读 Worker 的对话历史、不写入会话库，调用其他工具返回 `tool_not_allowed`）对照目标、已吸收纠偏、变更文件清单、检查结果与 Worker 回复摘要核查工作区，给出 `achieved | continue | blocked` 裁决；`achieved` 却列有缺口时按 Fail-Closed 降为 `continue`，无法解析的结构化输出至多修正重试一次，连续两轮仍无效以 `goal_reviewer_failed` 停止。失败检查的裁剪诊断（stdout / stderr 各按头尾保留至 4096 字节）与评审缺口构成下一轮 Worker 的结构化提示。`--reviewer-model ID` 指定 Reviewer 使用的模型（默认与 Worker 相同）。
- **硬护栏**：`--max-rounds`（Worker 轮次上限，1–50，默认 8）、`--max-stalls`（连续停滞轮次上限，1–10，默认 2；停滞指本轮无文件改动、无新增通过的检查且 Git 工作区无变化，或失败指纹与上一轮完全相同）、`--max-duration`（累计活跃时长，10s–12h，默认 30m，接受 `30s` / `5m` / `1h` 或裸秒数）任一触达即停，绝不多跑一轮；`--max-duration` 在活跃时长耗尽的当下暂停，在途的模型请求、检查命令或评审随之取消。Worker 轮次保存进度并在完成时提交，Reviewer 轮次不入库。等待模型额度恢复的时间不计入活跃时长。
- **停止与恢复**：护栏停止、Reviewer 判 `blocked`、评审失败、Worker 轮次失败（返回原始错误码）与 Ctrl+C 中断均以退出码 1 返回，`details` 带 `session_id`、`files` 与完整 `goal` 快照（`status` 为 `failed`，含 `stop_reason`、逐轮记录与末轮检查 / 评审）；Ctrl+C 会先终止在途模型请求、检查命令进程组或评审，再返回 `goal_cancelled`。Goal 编排状态不落盘：提高预算重跑时以 `--session <id>` 接续该会话的对话上下文，或 `agent chat --session <id>` 进入会话后用 `/goal` 继续。
- `--continue` / `--session ID` 与 `agent chat` 语义一致（互斥校验、工作区绑定校验、独占锁、模型回退，受管 worktree 目录已删除时 `--session` 报 `worktree_missing`），恢复后本轮接在该会话完整历史之后执行；`agent chat` 与 `agent run` 创建和消费的会话完全互通。
- 与 `agent chat` 共用同一套 skill 发现与加载（见下节）：非交互任务同样按描述匹配 skill；普通任务提示词以已发现的 `/<skill-name>` 开头时同样直接加载该 skill，命令后的文本作为任务，落盘的轮次仍记录所键入的命令。会话内子 Agent、Snow 委派与任务管理同样可用。普通编码请求在当前工作区直接完成，委派和启动常驻服务的授权范围见[默认系统提示与项目指令](#默认系统提示与项目指令)。
- 普通 `agent run` 的 `ok: true` 表示会话正常结束且末轮 `reply` 含非空白正文。需要自动验收产物时，可通过 `--goal` 和 `--check` 指定检查命令。
- `files` 按工作区相对路径列出 Write、Edit、Bash、子进程和子 Agent 新建或修改的普通文件，即本轮留下、等待查看的改动：无需 Git 提交，Git 仓库内只列仍未提交的路径，非 Git 工作区按观察结果列出。改动按工具执行窗口归因：Write、Edit 直接按工具结果记账；每个可能写入的 Bash 调用在启动前与进程组退出后观察工作区，只计入两次观察之间的净差，只能读取的命令（如 `ls`、`grep`、`git status` / `log` / `diff`、`find`、`sed -n`、`snow browser status` 与只读 `snow browser run` 子命令及其管道组合，不含变量、替换、后台作业、写重定向与越界输出路径参数）不开观察窗口；转后台的命令在交接时结算前台部分，进程组退出时结算其余部分，计入当时正在运行的轮次或下一轮。后台命令跨轮运行时，已在前一轮汇报过的文件只有再次发生变化才会列出。父会话不扫描 Subagent 调用，子 Agent 会话把自己观察到的改动（自身的 Write、Edit 结果与 Bash 窗口内的改动）汇入父会话（配置 `isolation: worktree` 的隔离角色在独立 worktree 中运行，其改动不混入父会话 `files`）。这些窗口之外（首个工具之前、工具调用之间模型思考时、轮次之间）其他进程的改动不计入。新建与修改以本轮首个 Write、Edit、Bash 或 Subagent 之前的一次扫描为准：已有文件被改写记为 `modified`，新文件记为 `created`。只报净变化，本轮改过的文件在轮次结束时已恢复为该扫描时内容的不列入。工作区在 Git 仓库内时（嵌套仓库各自按所在仓库判断），上报前再按 `git status` 只保留仍未提交的路径：`git pull`、merge、切分支、commit 与 stash 之后与 HEAD 一致的文件不列入，脚本或格式化工具改出的未提交文件照常列出；Git 不可用或查询失败时按观察结果列出。同一路径只列一次，先新建再修改仍为 `created`。删除的文件不列入清单。`agent sessions show --json` 的 `turns[].files` 逐轮保存，前台结果合并本次运行的各轮及后台续接轮。
- 检查包含隐藏文件，遵守文件发现的忽略规则，跳过 `.git`、符号链接及工作区外的文件。每次扫描最多检查 1,024 个目录、20,000 个目录项，内容哈希最多读取 32 MiB，单文件限 1 MiB。未计算哈希时按大小、修改时间和权限判断。每轮在首个 Write、Edit、Bash 或 Subagent 前扫描一次；每个 Bash 调用在启动前与结束时各扫描一次，转后台的命令在进程组退出时再扫描一次；轮次结束只核对清单中的路径，不遍历整个工作区。扫描范围外的子进程改动可能遗漏。已知限制：本会话或子 Agent 的某次 Bash 执行期间，以及其转后台的命令存活期间，其他进程写入工作区的文件仍会计入。
- 文本模式 stdout 先输出答案再输出改动文件清单与归属会话：`files:` 行加每行 `  <path> (<change>)`（`change` 为 `created`/`modified`），无改动输出 `no files changed`；供应商上报了流式用量时输出 `usage: in … · out … · total … [· cached … · reasoning … · ctx <p>% (x/y)]`（未上报则省略，不打印误导性零值），同时输出 `session: <id>`；在受管 worktree 中运行时，末尾追加 `worktree: <name> (<branch>, clean|dirty[, +N ahead])`、`path` 与清理提示（原工作区有未提交改动时一并提示未带入）。`--json` 成功输出 `{schema_version, ok, session_id, model:{id, provider, model}, reply, files, usage}`（`files` 为 `[{path, change}]`，按首次观测顺序排列，同次扫描发现的文件按修改时间、路径排序；`usage` 为 `{input_tokens, output_tokens, total_tokens, cached_input_tokens, cache_creation_input_tokens, reasoning_tokens, requests, provider_reported, context_tokens, context_window, context_percent, context_source, summary}`，`summary` 单列摘要及其核查的 `requests`、各 token 字段及 `provider_reported`，已包含在累计值中，`context_source` 为 `provider`（供应商上报）/`estimated`（有效视图估算）/`unknown`；发生模型回退时附加 `model_fallback_from`；在受管 worktree 中运行时附加 `worktree:{name, path, branch, origin_repo_root, base_commit, dirty, ahead_commits}`，通过 `--worktree` 启动时另含 `dirty_origin`；Goal 运行另带 `goal:{goal_id, status, stop_reason, current_round, rounds_completed, max_rounds, stalls, max_stalls, elapsed_seconds, max_duration_seconds, checks, review, rounds, pending_steering}`，其中 `checks` 为末轮检查 `[{command, exit_code, timed_out, passed, duration_ms, stdout_excerpt, stderr_excerpt, truncated}]`、`review` 为末轮裁决 `{verdict, summary, gaps, evidence, parse_fallback}` 或 `null`、`rounds` 为逐轮 `[{round_no, files, checks, review, stalled, duration_ms, steering_applied}]`），失败走统一错误信封。`model_response_truncated` 和 `model_empty_response` 的 `error.details` 包含末次响应的 `stop_reason`、`output_tokens`（未上报为 `null`）和供应商上报的 `reasoning_tokens`，Responses 另带 `status`。已发生模型请求时终态错误的 `details.usage` 包含与成功结果同一形状的累计和摘要用量；跟踪器尚无请求时不附带，未知用量不写成 0，本轮改动文件在 `details.files`（同形状），保留了未完成轮次或限额恢复记录时 `details.session_id` 标明所属会话，失败轮次保存在 `unfinished` 中，限额暂停的请求保存在 `recovery` 对应的恢复记录中。文本模式下 Goal 成功时在答案之后、`files:` 之前依次输出 `goal: achieved (k/N rounds, Ts)`、末轮每条检查 `check [i/n] ok|failed (exit <code>|timed out, <ms>ms): <命令>` 与 `review [<裁决>]: <摘要>`（至多 5 行 `  gap: …`）。
- macOS 上任务结束时发送系统通知：成功时显示最终答复的简写（规则同 `agent chat`，没有可读文本时为 `Task finished`），`--goal` 显示 `Goal finished` 和目标简写；失败为 `Task failed [错误码]`（`--goal` 为 `Goal failed [错误码]`）。普通任务的提示词不进入通知。仅当 stdout 是终端时发送：经管道、重定向或由其他程序（含委派 Worker）拉起的运行不通知，`ctrl+c` 取消也不通知。投递方式、平台与 `SNOW_AGENT_NOTIFY=0` 同 `agent chat`。

### 后台会话与实时接入

`snow agent chat`、无参数启动、`snow agent sessions create` 以及从历史恢复的聊天都由独立进程托管。一个宿主执行一个会话，多个终端可以连接同一宿主。通过 `sessions create` 创建的会话以空白上下文和 Auto 模式开始。

- `/resume` 与 `/sessions` 等价。无参浏览当前工作区，传入 `all` 查看全部工作区，传入会话 ID 直接切入。运行中的会话可以互相切换，也可以切到历史会话或用 `/new` 开新会话。原会话继续执行，排队消息留在原会话。
- 用 `snow agent chat --session ID` 接回运行中的会话，可查看已保存历史、本轮已有输出和后续实时事件。所有入口共用完整聊天交互，包括图片输入、Auto 和 Plan、提问与审批、`/model`、Buddy、Goal、排队和纠偏。需要用户决定时，宿主等待作答，重新接入可继续处理。模型限额等待时显示 `waiting`，暂停后可用 `/retry` 或 `/retry cancel`。
- 退出与打断分离：任务运行时直接按 `ctrl+c` 仍用于停止当前轮；按 `ctrl+d`（空输入）或输入 `/exit` 会弹出提示框，按 `y` 断开界面并让任务继续在后台运行，弹框后继续按 `ctrl+c` 则停止任务并退出，按 `esc` 取消。直接关闭终端也会断开连接并保留后台运行。
- 每个会话独立运行，无需启动 Daemon。仍有连接、正在执行的任务、待作答的交互、可运行的队列或后台工作时，宿主保持运行。工作结束且无人连接后自动退出，之后可通过同一 ID 恢复已保存的历史。

也可以用 CLI 创建和观察会话。将下面的 `ID` 换成创建时返回的完整会话 ID。

```bash
snow agent sessions create '分析项目性能问题，先给出建议' --json
snow agent sessions list
snow agent chat --session ID
snow agent sessions show ID --json
snow agent sessions watch ID
snow agent sessions send ID '补充相关测试'
snow agent sessions send ID '优先检查数据库查询' --steer
snow agent sessions stop ID
```

`create` 接受 `--cwd`、`--model` 和 `--config`。它和 `send` 都可以从标准输入读取提示词。`create --json` 返回 `session_id`、`cwd` 和 `model_id`，表示会话已启动。`send` 和 `stop` 返回 `session_id` 与 `accepted`。`watch` 只读跟随当前轮的正文和工具名，退出观察不会中断执行。`watch --json` 在本轮结束时返回 `session_id`、`outcome` 和可用的 `reply`。

`list` 和 `show` 在第一轮完成前也能查到后台会话。可接入的记录含 `live` 状态、`tool` 和 `queued`。仅有 `active` 表示其他进程占用。`show` 的 `session.preview` 返回本轮最近的正文片段。已退出的宿主无法接收消息，使用 `agent chat --session ID` 可回看已提交的历史和未完成的轮次，包括中断的首轮。运行中的事件仅在内存中保留最近 8 MiB，超出时接入界面会提示。宿主崩溃或机器关机后，未完成的操作不会自动重跑。

### 持久化会话（agent sessions）

`agent chat` 与 `agent run` 共用当前配置目录中的会话记录。用 `snow config path` 查看实际路径，安装版默认使用 `~/.snow-agent`，源码运行默认使用 `~/.snow-agent-dev`。

- `sessions/<id>.jsonl` 按顺序保存主会话（`s-<16 位 hex>`）和 Buddy 角色（`b-<16 位 hex>`）的原始消息，包括工具调用、结果和图片。每行一条消息，第 1 行对应 `msg_index=0`。POSIX 目录权限为 0700，文件权限为 0600。Windows 使用当前用户的目录权限。原始内容可能含敏感数据。
- `agent_sessions.sqlite3`（0600，WAL）保存主会话与 Buddy 的消息位置、长度、校验值、轮次预览、摘要、回放转录、未完成轮次、限额续接状态、受管 worktree 上下文（`sessions.worktree_json`）和分叉元数据。已提交的历史按索引读取，未完成轮次的消息单独保存在数据库中，也可能含有敏感信息。备份或迁移时请先关闭会话，将数据库及其 WAL 文件与 `sessions/` 一起复制。

#### 续接未完成轮次

收到第一条输入时，Snow 就会创建会话并保存标题。没有输入的空会话不进入列表。每个模型响应结束、工具调用与结果配对后，Snow 更新当前轮次的恢复记录。正常取消或失败时也会保存已经收到的部分正文。进程被强制终止时，只能恢复到最后一次保存的步骤，尚未配对的操作可能已经改变工作区。

- 在聊天中用 `/resume`、`agent chat --continue` 或 `agent chat --session ID` 回看未完成的内容，按 `ctrl+o` 查看工具详情。打开时不会自动发起请求。发送消息可带着新指令继续执行，输入 `/retry` 可直接续接。
- 在命令行用 `snow agent run --session ID` 直接继续，或用 `snow agent run --continue '同时验证修改'` 追加指令。Plan 轮次需要在聊天中续接。Goal Worker 可以续接当前轮次，跨进程恢复时不恢复 Goal 编排状态。
- 续接会沿用已配对的工具结果，Snow 不重放这些调用。再次中断时更新同一条记录。成功后，原始提问、工具往来、续接指令、回答与文件改动一起提交为一个轮次。
- 对未完成轮次执行 `/retry cancel` 会丢弃这条恢复记录，不撤销工作区改动。下一条消息开始新轮次。`/new` 和 `/clear` 保留原会话的恢复记录。
- 未完成轮次不计入 `turn_count` 或 `message_count`。`/fork` 和空闲时的 `/compact` 仅处理已提交历史。历史召回不会读入单独存放的恢复记录，续接时已配对步骤按当前轮次的规则可见。

#### 排查未完成的轮次

`agent chat`、`agent run` 和 Goal Worker 每次执行主会话轮次时，在配置目录按次创建 `sessions/partial-<会话 ID>-<随机标识>.jsonl`（0600）。正式提交成功后清理本次文件。进程被终止、执行失败、取消或提交失败时，已写入的部分保留。首次执行中断也可以直接查看文件。每一行是一个 JSON 对象，读取时只处理以换行符结束的完整行。

| `event` | 内容 |
| --- | --- |
| `start` | 格式版本 `v=1`、`incomplete=true`、`session_id`、预期轮次 `turn_no`、模型 `model` |
| `request` | 主会话即将调用模型。本次执行内 `request_no` 从 1 递增，重试单独计数 |
| `response` | 已结束的模型请求，含 `stop_reason` 与供应商上报的 `usage`。缺失用量为 `null` |
| `message` | `role` 与 `parts` 保存用户和助手正文、工具调用及工具返回的结果信封。工具按完成顺序写入，可用 `request_no` 和 `call_id` 配对，`call_index` 从 0 开始标明批内顺序，`duration_ms` 为耗时 |
| `stop` | 轮次失败或取消时记录 `outcome=failed` 或 `cancelled`，进程被强杀时可能没有这一行 |

每行带 Unix 时间戳 `time_ns`。首次请求前的消息（含续接带入的历史）标为 `request_no=0`。仅汇总 `response` 行可以得到已知的主会话请求用量。只有 `request` 行时，无法判断模型是否已开始流式返回。图片只保留标记，思考内容不写入。

诊断文件原样记录普通工具调用的参数与结果，遮蔽当前模型密钥和带已知前缀的凭据，不按 `token`、`password` 等词遮蔽整行。Bash 命令中的 `string(kv.Key)` 等代码表达式按普通文本记录。访问敏感配置或密钥文件时，调用参数和结果内容会被遮蔽，仍可通过工具名、`call_id`、`ok` 和失败时的 `error.code` 排查问题。正文和工具输出仍可能涉及隐私，分享前请先检查。

诊断文件不进入会话索引，`/resume` 和 `--continue` 不会重放其中的调用。删除已保存的会话会一起清理该会话的诊断文件。没有正式会话的独立文件可在排查后自行移除。诊断文件写入失败时，正式会话仍按原有事务提交。

会话绑定解析后的工作区绝对路径、模型、思考强度及可选受管 worktree 上下文。初始工作区取启动时当前目录、`--cwd` 或 `--worktree` 对应的有效目录，聊天中用 `/project` 切换后按新目录保存会话，经 `/worktree enter` / `/worktree exit` 或 `EnterWorktree` 原地重绑时同步更新 `sessions.cwd` 与 `sessions.worktree_json`；子目录和独立 Git worktree 分别匹配各自路径。已保存的历史无条数上限；跨进程用 `session_locks/<id>.lock` 独占锁互斥，持锁进程被强杀时内核自动释放。首次打开旧库会在原目录生成 0600 的数据库备份，将索引升级到版本 8，新增 `session_unfinished_turns` 表。最高支持版本 7 的程序会拒绝打开升级后的会话库。恢复带 worktree 元数据的会话时自动还原 `WorktreeContext` 与写边界守卫；若该受管 worktree 目录已不存在，报 `worktree_missing` 并给出名称、路径、分支与原仓库路径。恢复时校验摘要与原始前缀的对应关系，失效时使用完整历史。会话 ID 形如 `s-<16 位 hex>`；恢复时动态 primer（skill 摘要与 worktree 说明）实时重建、不落盘也不重复叠加。

无参 `/resume` 按最近更新时间分页浏览当前工作区的常规会话和关联的 [Buddy 记录](#回看-buddy-和分叉)。每页容量适应终端尺寸，调整后可继续浏览。列表显示标题、更新时间、轮次数和占用状态。搜索按标题、摘要或模型匹配全部历史。按 `←/→` 或 `pageup/pagedown` 翻页，按 `↑/↓` 逐条移动并在页边界跨页，`enter` 恢复，`esc` 返回聊天。

标题取首条用户输入的开头（最多 80 个字符）。先向 Buddy 提问时，标题可取首条 Buddy 问题。旧记录缺少标题时依次使用首轮提问预览、未完成轮次的提问和会话 ID。摘要取最近一次回复的开头（最多 160 个字符），包括未完成轮次已保存的正文。每轮的用户输入和回复各保存最多 200 个字符的预览。三者都保留 Markdown 中的文字和标点，去掉格式标记，将换行和连续空白合并为空格，超长时以 `…` 结尾。回复没有可用文字时，摘要显示 `<N> file(s) changed` 或 `(empty reply)`。

```bash
snow-agent agent sessions list                       # 最近活跃在前，--cwd 过滤、--limit/--cursor 键集分页
snow-agent agent sessions list --cwd /workspace/repo --json
snow-agent agent sessions show s-9a1b2c3d4e5f6071    # 轮次概览，--messages 附已提交的协议中立消息
snow-agent agent sessions delete s-9a1b2c3d4e5f6071
```

- `list` 文本模式逐条展示 `session_id`、本地时间、轮次数、模型、后台状态或 `[active]` 占用标记与标题，末尾在还有下一页时打印完整 `next:` 命令；空列表打印 `No agent sessions found.` 与下一步提示。`--json` 输出 `{schema_version, ok, sessions:[{session_id, cwd, model_id, thinking, title, summary, turn_count, message_count, created_at, updated_at, active, live?, tool?, queued?, worktree?}], pagination:{limit, has_more, next_cursor}}`（仅当会话绑定了受管 worktree 时包含 `worktree` 字段）；`--limit` 取 1..100，游标损坏或与 `--cwd` 过滤不一致报 `invalid_option_value`。纯离线只读：会话库不存在时返回空列表且不创建任何文件。
- `show` 输出会话元数据与逐轮预览（用户输入、回复、工具调用数、改动文件、时间）。未完成轮次单列在 `unfinished`，含 `state`（`running`、`cancelled`、`failed`、`interrupted` 或 `limit_cancelled`）、可选的 `error_code`、`user_preview`、`reply_preview`、`tool_call_count`、`files`、`created_at` 与 `updated_at`。`--messages --json` 额外返回已提交消息列表，每条包含 `msg_index`、`turn_no`、`role`、`parts` 和落库时间 `created_at`。`--limit` 限制返回的最近轮次或消息条数（1..500）。
  - 排查长任务可运行 `snow-agent agent sessions show ID --messages --json | jq '.messages[] | select(.request_metrics) | {turn_no, msg_index, request_metrics}'`，只查看助手步骤的指标。同一轮的 `request_metrics.request_no` 从 1 递增，工具调用和紧随其后的工具结果归于该步骤。旧消息可缺少指标。
  - `first_event_ms` 从调用模型适配器计到首个非空正文、思考增量或完整工具调用事件，没有此类事件时为 `null`。`model_ms` 从同一起点计到流结束。`tool_batch_ms` 从本批第一个工具开始执行计到最后一个工具前台返回，并发重叠时间只计一次，工具转后台后的运行时间不计入该工具耗时。`tool_call_count` 和 `tool_error_count` 分别统计调用数和返回失败结果的调用数。无工具时三项均为 0。
  - `input_tokens`、`output_tokens`、`reasoning_tokens`、`cached_input_tokens` 和 `cache_creation_input_tokens` 取自该次响应，未报告的字段为 `null`，报告为零时保留 0。`estimated_input_tokens` 是发送前对有效消息和工具定义的估算。`context_window` 是本次模型的窗口，未知时为 `null`。
  - 指标只覆盖进入已保存轮次的助手步骤。限额续接沿用已配对步骤的指标和编号。摘要请求、被纠偏打断的响应、失败尝试和重试等待不计入成功步骤的耗时。失败或取消后回滚的轮次不会出现在消息列表中。限额等待、压缩墙钟和后台延续也不在 `model_ms` 与 `tool_batch_ms` 里。
  - 运行 `snow-agent agent sessions show ID --messages --json | jq '.messages[] | select(.progress) | {turn_no, msg_index, progress}'` 可按助手步骤和后台通知排查进度。`progress` 中的引用对应完整历史从 0 起的 `msg_index`，可按编号回查原消息。`--limit` 可能截去引用的消息。旧记录可缺少此字段。
  - `scope` 指向当前输入，`batch` 统计该输入后已配对的工具批数。新输入和 Steer 重新开始比较。Steer 保留本轮变更和待复验项。后台启动记入 `pending_tools`，结果交付记入 `deliveries`，`delivery_for` 指向可关联的启动结果。进程重启时通知关闭的待交付项记入 `closed_tools`。
  - 每步的 `new_evidence`、`empty_searches`、`failures`、`repeated_failures` 分别列出有新增内容、空搜索、失败和重复失败的结果。`repeated` 与 `repeat_sources` 逐项对应，后者给出一条可回查的先前来源。读文件按路径、行号和内容比较，搜索按实际命中比较，换词或换序得到相同命中仍算重复。空搜索、仅启动后台任务或无输出的普通命令成功都不算推进。
  - `changes` 和 `unchanged` 分别记录 Write / Edit 的变更与同内容写入。`last_change` 指向最近变更。`checks_passed` 和 `checks_failed` 记录能识别的单条测试或检查命令（如 `pytest`、`python -m pytest`、`ruff check`）的执行结果。`current_passes` 只保留变更后有效的通过记录，`checks_due` 列出失败或因变更失效、需要重跑的检查。复验按命令和工作目录匹配。复合 Shell 命令和任意脚本的副作用或测试覆盖范围无法据此确认。
  - `advanced` 表示该步取得新内容、产生文件变更或新增有效的检查通过记录。`last_advance` 指向当前输入后最近一次推进，`answer` 指向无工具调用且有正文的助手消息。`remaining` 列出待回答（`answer`）、待交付（`tool_results`）、待复验（`recheck`）和变更后缺少有效检查（`verify_changes`）。`can_finish` 表示该列表是否为空，仅供查询。`acceptance` 固定为 `unknown`。
- `delete` 在会话独占锁下删除索引、关联记录和对应的 JSONL 文件，占用中报 `session_in_use`；文本输出 `Deleted agent session '<id>'.`，`--json` 输出 `{schema_version, ok, deleted, session_id}`。
- 会话专属错误码：`session_not_found`（ID 不存在或格式非法；`--continue` 在该工作区无历史）、`session_in_use`（另一进程持有该会话，details 带占用方 pid 与 mode）、`session_cwd_mismatch`（`--session` 配了不一致的 `--cwd`）、`session_corrupt`（存储记录或消息 JSON 损坏）、`session_store_version_too_new`（会话库由更高版本 snow-agent 写入）、`session_persist_failed`（轮次提交时的 I/O 失败）。所有文案与恢复建议只称 `session` 并指向 `agent sessions ...`、`agent chat`、`agent run`，绝不与委派 task 混称。

### Git Worktree 隔离（agent worktree）

内置 Agent 默认直接在当前工作区工作，绝不隐式创建或切换 worktree。仅在显式传入 `--worktree`、在聊天中执行 `/worktree enter`、用户在 `EnterWorktree` 确认卡片上点击批准，或配置了 `isolation: worktree` 的自定义子 Agent 角色时才启用 worktree 隔离。

```bash
# 1. 启动参数：在受管 worktree 中启动聊天、一次性任务或 Goal 闭环
snow-agent agent chat --worktree feat-auth --worktree-base main
snow-agent agent chat --worktree feat-auth --continue          # 仅附着已存在的受管 worktree 并恢复其最近会话
snow-agent agent run --worktree feat-auth '实现认证改造' --json
snow-agent agent run --worktree feat-auth --goal --check 'pytest -q' '完成认证改造' --json

# 2. 离线 CLI 管理
snow-agent agent worktree list [--cwd PATH] [--json]
snow-agent agent worktree remove NAME [--cwd PATH] [--force] [--delete-branch] [--json]
snow-agent agent worktree prune [--cwd PATH] [--json]
```

- **存放位置、命名与 `.worktreeinclude`**：受管 worktree 位于仓库树之外的 `<配置目录>/worktrees/<repo-key>/<name>`，元数据保存在同级 `<配置目录>/worktrees/<repo-key>/.meta/<name>.json`（不落入仓库树、不含 `.git` 路径段，避免触发文件发现忽略或污染原工作区 `git status`）。`<repo-key>` 由规范化后的 git 公共目录决定，同一仓库的任意子目录或已有 linked worktree 归入同一桶。挂接或移除时会核对元数据中的名称和路径。记录与目标不符或路径中出现符号链接时，拒绝操作并报 `worktree_invalid_path`。名称 `NAME` 须匹配 `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`（禁止 `..`、`/`、`\` 与 `.meta`）；主会话默认分支为 `snow/wt/<name>`，子 Agent 隔离分支为 `snow/sub/<role_id>-<short_id>`。若从原仓库子目录启动，进入 worktree 后保留对应相对子目录（该子目录在基线提交中不存在时回退到 worktree 根并附注）。新建 worktree 时若原仓库根目录存在普通文件 `.worktreeinclude`，按 `.gitignore` 语法将原仓库中已被 git 忽略且匹配的普通文件有界复制到新 worktree（跳过符号链接与越界路径）。`git worktree add` 始终从基线提交检出，绝不自动拷贝或 `stash` 原工作区的未提交改动；原工作区有未提交改动时会在确认卡片与创建回执中明确提示。
- **启动参数与冲突规则**：`--worktree-base REF`（默认 `HEAD`）必须与 `--worktree NAME` 同时使用，单独传入报 `invalid_arguments`；`--worktree` 与 `--session ID` 互斥，同用报 `invalid_arguments`。目标目录不在 Git 仓库内报 `worktree_not_git`。`--worktree NAME --continue` 要求同名受管 worktree 已存在（不存在报 `worktree_not_found`）；不带 `--continue` 时若同名受管 worktree 已存在且属于同一仓库，未产生基准/分支冲突则直接附着，基准或分支冲突报 `worktree_conflict`。目标分支已被其他 worktree 检出报 `worktree_branch_in_use`；目标分支已存在且未检出报 `worktree_branch_exists`（不静默复用旧分支）。
- **离线 CLI 命令 `snow agent worktree`**：
  - `list [--cwd PATH] [--json]`：只读列举目标仓库的全部受管 worktree，文本与 JSON 均输出名称、路径、分支、当前分支、基准 ref/提交、原仓库与原目录、归属类型与 ID、创建时间、目录存在性、脏状态、领先提交数、变更文件及活跃会话锁信息；`--json` 为 `{schema_version, ok, repo_root, count, worktrees:[...]}`。
  - `remove NAME [--cwd PATH] [--force] [--delete-branch] [--json]`：安全移除受管 worktree 与元数据。若存在持有该 worktree 锁的活跃会话，**即使带 `--force` 也拒绝**并报 `worktree_in_use`；未带 `--force` 时若有未提交改动或 `ahead_commits > 0` 拒绝并报 `worktree_has_changes`。默认保留对应 Git 分支，传 `--delete-branch` 一并删除；`--json` 为 `{schema_version, ok, removed, name, path, branch, branch_deleted}`。
  - `prune [--cwd PATH] [--json]`：运行 `git worktree prune` 并清理目录已不存在或已不在 git 注册表中的孤立元数据（跳过活跃会话持有项）；`--json` 为 `{schema_version, ok, pruned:[NAME...], count}`。
- **聊天内 `/worktree` 命令**：
  - `/worktree` 或 `/worktree status`：在转录区追加输出当前是否处于受管 worktree，以及名称、分支、路径、原工作区、基准提交、脏状态与领先提交数。
  - `/worktree list`：列出当前仓库所有受管 worktree 的状态与路径。
  - `/worktree enter [NAME] [--base REF]`：原地创建或附着受管 worktree 并切换当前会话（省略 `NAME` 时自动生成 `wt-<6位hex>`）。保留 `session_id`、对话历史、摘要、用量与模型选择，同步重绑工作区工具、`ProjectInstructions`、Skills、动态 primer、聊天规则、`WorkspaceObserver` 与持久化元数据。
  - `/worktree exit [--remove]`：原地切回原工作目录（原目录已不存在时回退原仓库根）并保留会话历史；不在受管 worktree 内时报 `worktree_not_active`。不带 `--remove` 时保留 worktree 与分支；带 `--remove` 时仅在干净、无领先提交且无活跃会话持有时一并移除 worktree、元数据并删除分支，否则保留并说明原因。
  - 前置守卫：有运行中或待交付的后台 Bash 命令、运行中子 Agent、活跃或暂停的 Goal，或主线非空闲/有待发消息时拒绝进入或退出（`worktree_switch_blocked`）。退出聊天时若仍位于受管 worktree，转录末尾保留路径、分支与清理命令提示、不自动删除 worktree，且不向父 shell 注入 `cd`。
- **隔离写边界与环境变量**：会话位于受管 worktree 内时，写边界守卫拦截 `Write`/`Edit` 指向 `origin_repo_root`、git 公共目录及同一仓库其他 sibling worktree 的路径，返回 `worktree_origin_write_blocked`（读取工具与写入 `/tmp` 或配置目录不受拦截）。`Bash` 子进程工作目录切到当前有效 worktree 目录并注入只读上下文变量 `SNOW_WORKTREE_NAME`、`SNOW_WORKTREE_PATH`、`SNOW_WORKTREE_BRANCH`、`SNOW_WORKTREE_ORIGIN`（退出 worktree 后清除）。
- **模型工具 `EnterWorktree`（强用户确认）**：
  - **暴露条件**：仅在交互式 `agent chat` 的 Auto 模式、已绑定宿主且当前不在受管 worktree 内时向模型暴露。在 `agent run`、Plan 模式（强行调用报 `tool_not_allowed`）、侧问、Buddy、Goal Reviewer、子 Agent（报 `unknown_tool`）以及已处于受管 worktree 内（报 `worktree_already_active`）均不暴露。模型没有退出或删除 worktree 的工具。
  - **参数与校验**：接受 `reason`（必填非空字符串，最多 200 字符）、可选 `name`（合法 slug，省略自动生成）与可选 `base_ref`（默认 `HEAD`）。工具线程先做纯校验（参数合法、当前在 Git 仓库、无运行中后台命令/子 Agent/Goal、无分支或基准冲突），任一项不满足立即返回结构化错误而不弹卡片。
  - **确认卡片与重绑**：通过预检后停驻 `InteractionChannel`，先把实时区内容写入滚动缓冲，再弹出内联确认卡片展示 worktree 名称、目标分支、基准 ref/commit、模型填写的 `reason`，以及（若原工作区脏）未提交改动不会带入的提示。按 `pageup` / `pagedown` 翻阅详情时保留当前选择。用户选择 `Approve and enter worktree` 后先完成创建与原地重绑再唤醒工具线程返回 `status: "entered"`；选择 `Reject (stay in current workspace)` 或按 `esc` / `ctrl+c` 取消时零 git 写入并留在原工作区（不触发主界面退出确认）。若批准并重绑完成后同一回合后续因网络错误或 `ctrl+c` 失败/取消，会话历史照常回滚到回合前快照，但已完成的 worktree 切换不撤销、刚创建的 worktree 不删除。
  - **工具批挂起**：`EnterWorktree` 严格串行执行。若批准并切换成功，同批排在其后的全部工具调用均不执行，统一返回 `worktree_switched`（提示下一轮请求将携带新工作区 primer 与 `AGENTS.md`，请基于新工作区重新决定）；若用户拒绝、取消或切换失败，同批排在其后的 `_EFFECTS` 工具（`Write`/`Edit`/`Bash`/`Subagent`）均不执行，返回 `worktree_rejected`（防止被拒后继续改写原工作区）。

### Skills：三层发现、按需加载与直接调用

内置 Agent（`agent chat` 与 `agent run` 共用）统一发现三层来源的 skill，会话建立时只在上下文注入摘要，正文按需加载：

| 层级 | 目录 | 优先级 |
| --- | --- | --- |
| 项目级 | `<工作区>/.agents/skills/` | 最高 |
| 全局 | `<配置目录>/skills/`（默认 `~/.snow-agent/skills/`，遵循 `SNOW_AGENT_CONFIG_DIR`） | 其次 |
| 内置 | `<配置目录>/builtin/skills/`（由 `snow-agent` 自动同步并预渲染内置 skill，不可写时回退随包目录） | 最低 |

- 格式遵循现行 Agent Skills 规范：每个 skill 一个目录，`SKILL.md` 以 YAML frontmatter 声明 `name`、`description`，正文为 Markdown 指令；目录内可含 `references/`、`scripts/`、`assets/` 等配套文件。skill 目录本身可以是指向目录的符号链接（例如 `.agents/skills/<name>` 相对链接到 `<工作区>/skills/<name>`）：发现跟随链接并保留链接路径作为 skill 路径，配套文件按链接所在目录解析。`SKILL.md` 也可以是指向可读普通文件的符号链接（例如正本放在 `skills/<name>.md`，`.agents/skills/<name>/SKILL.md` 相对链接到它）：发现读取链接目标的元数据，调用时加载同一目标的正文，来源仍按 `SKILL.md` 所在目录计算。
- 同名 skill 按「项目级 > 全局 > 内置」覆盖，只保留生效条目及其来源；同一层内的重名按扫描顺序保留首个条目。frontmatter 缺失、YAML 损坏、`SKILL.md` 不可读或超过 256 KiB、断链或循环链接的目录被单独跳过并记录 `agent_skill_scan` 诊断，不影响其他 skill 与会话启动；skill 目录符号链接断链、循环或指向非目录时同样单独跳过并记录诊断。
- Snow 在会话建立时扫描目录，模型看到的清单含生效的名称、来源、`SKILL.md` 路径和描述，需要时由模型用常规文件工具（如 `Read`）读取正文与配套文件，不单设 skill 工具。
- 直接调用：`/{skill-name} [参数]` 由 Snow 解析 skill 名，把该 skill 的正文、所在目录和命令后的文本一并作为当次任务交给模型。`agent chat` 在 `/` 候选里列出每个生效的 `/{skill-name}` 及其来源（见「agent chat」）；运行中提交的调用按 Queue 通道排在当前轮次之后。`agent run` 的普通任务提示词以已发现的 `/<skill-name>` 开头时同样直接加载。与系统命令同名的 skill 不进入候选（系统命令保留名称与行为），仍可由模型按描述加载。
- 内置 skill 随包交付四个并自动物化到 `<配置目录>/builtin/skills/`：`snow`（单一事实源为[安装模板](../src/snow_agent/skills/snow/SKILL.md)，同步落盘时动态渲染当前委派目标清单与工作流约束，与 `snow-agent skill` 安装到外部 Agent 的版本不漂移，直接 `Read` 即可拿到已渲染正文；指导通过 `snow` / `snow-agent` CLI 的逐级 `--help`、`--json` 与真实任务 ID 委派和管理任务；**子 Agent 会话继承主会话范围并屏蔽内置 `snow`**，不出现在其摘要、`/snow` 解析及普通 `Read`（含符号链接）中，独立的项目级或全局同名 `snow` 照常可用）、`skill-creator`（指导用文件工具创建或更新 skill：按实际任务说明用途与适用范围，写入带 `name`、`description` 的 `SKILL.md`，按需补充脚本或参考资料，落盘后读回核对；含 `references/skill-format.md`）、`plan-drafting`（按需起草或评审自包含的委派方案，仅评审时无需新建文件，提交任务另需明确的委派请求；正文区分方案成为文件的两种情形——提供 `SubmitPlan` 的 Plan 会话里方案只经该工具提交，由卡片决定实现或保存，模型不自行把方案落盘、方案文件只在用户选择保存时按结果给出的路径写入；其余会话在用户要求方案文件时才在工作区写 Markdown）与 `browser`（指导经 `Bash` 运行 `snow browser` 驱动真实或隔离浏览器，优先使用 `snapshot` 与元素 `ref`、用 `Read`/`Grep` 查验 `<配置目录>/browser/sessions/<session>/` 下的 `.yml` 快照、用 `Read` 查看 `.png` 截图、结合 `console`/`network` 排障；要求附着真实 Chrome 时不执行 `close`/`close-all`、敏感操作前确认、不绕过 CAPTCHA，且不授予额外工具或权限）。

### 会话内子 Agent（Subagent）

父模型通过 `Subagent(role, task, title?, background=false)` 在同一工作区（或角色配置的独立 worktree）启动子会话。`task` 应包含子任务所需的事实和验收要求；`title` 为可选短标题，用于概括该子任务，省略时自动取 `task` 首行摘要，显式传入空串、纯空白或非字符串返回 `invalid_params`。子会话使用角色指令、工作区说明和本次任务，各自维护历史、工具实例和取消状态。

角色文件位于 `<配置目录>/subagent/<角色 ID>/config.yaml`，配置目录遵循 `SNOW_AGENT_CONFIG_DIR`。首次启动会补齐缺失的 `browser`、`explore` 和 `general` 文件，已有文件原样保留。可编辑现有角色或新增目录，下次新建或恢复父会话时读取。模型切换沿用当前会话的角色配置。

```yaml
description: Investigate the assigned files and cite the relevant lines.
model: default
thinking: default
tools: [Glob, Grep, Read]
system_prompt: Report findings with paths and line numbers.
isolation: none   # 可选：none（默认）或 worktree
tag: blue
```

- `description` 随角色 ID 出现在父模型的工具说明中，`system_prompt` 作为子会话的系统指令，`tag` 为可选字符串元数据，省略时为空字符串，显式给出空串、纯空白或非字符串仍判无效。无效角色在调用时返回包含配置路径的工具错误，其他角色照常使用。
- `isolation` 为可选字段，取值 `none`（默认）或 `worktree`，其他值报 `subagent_role_invalid`。全部内置角色（`browser`、`explore`、`general`）默认省略该字段（即 `none`）。配置为 `isolation: worktree` 的自定义角色在父模型的 `Subagent` 工具说明中附注 `[isolated worktree]`，提示父模型该角色会在独立 worktree 中产出改动而不直接修改父工作区。
- `model` 可写 `default` 或 `models.yaml` 中的 `供应商/模型`。两个 `default` 分别继承直接父会话启动时的模型和实际思考档位，包含父会话未设显式档位的情况。也可把 `thinking` 设为目标模型支持的档位，例如 `high`、`"on"` 或 `"4096"`。档位不兼容时工具会列出目标模型支持的值。
- `tools` 同时限制子模型能看到和能执行的工具。仅主 Agent 根会话拥有 `Subagent` 工具；所有子会话均不可见且不可执行 `Subagent`（不能再派生子会话），每棵树同时运行的同步和后台子 Agent 合计最多 4 个。`browser` 默认清单为 `[Bash, Read, Grep, Glob]`，用于通过 `snow browser` 执行多步网页探索、UI 验证或 Web 工作流并将快照噪声隔离出主会话上下文；`explore` 默认清单为 `[Glob, Grep, Read, WebFetch, WebSearch, Bash]`（禁止 `Edit` 和 `Write`，保留 `Bash` 的常规执行权限；超范围工具只取有效项）；`general` 的 `"*"` 展开为全部工作工具 `[Glob, Grep, Read, WebFetch, WebSearch, Bash, Write, Edit]`；自定义角色按各自 `tools` 配置（`"*"` 或显式子集）确定工作范围并同样受子会话委派限制。角色文件的 `tools` 列出 `Subagent`、`Skill`、`SkillCreate`、`Snow` 时角色照常加载且这四个名字不授予工具，未知工具名仍报 `subagent_role_invalid`（`HistorySearch`、`HistoryRead` 只属于根会话，对角色文件同样是未知工具名）。达到并发限制的调用会直接返回工具错误。父会话处于 Plan 模式时，任何 `isolation: worktree` 角色一律拒绝（即使 `tools` 全为只读也报 `subagent_role_not_allowed`），可用的只有 `explore` 与 `tools` 全部落在只读清单 `[Glob, Grep, Read, WebFetch, WebSearch]` 内且 `isolation: none` 的自定义角色（`browser`、`general` 及含写或命令工具的角色返回 `subagent_role_not_allowed`），且子会话一律不含 `Bash` 与写工具（见「agent chat」的 Plan 模式）。
- `isolation: worktree` 角色在调用时要求父工作区位于 Git 仓库（否则直接返回 `worktree_not_git` 工具错误，零副作用）。Snow 为该次 `run_id` 创建独立临时 worktree（路径 `<配置目录>/worktrees/<repo-key>/sub-<short_id>`、分支 `snow/sub/<role_id>-<short_id>`、以父工作区当前 `HEAD` 为基准并保留相对子目录），子会话绑定写边界守卫（拦截写回原仓库及其他 worktree，报 `worktree_origin_write_blocked`）且以 `changes_sink=None` 运行（子 worktree 的文件改动不混入父会话 `files` / `WorkspaceObserver`），多个隔离角色可并行改写同一仓库而不冲突。
- 隔离角色在子任务与子后台命令全部收敛后（含失败或被父会话 `ctrl+c` 取消时）按工作区状态收尾：无未提交改动且无新提交时自动移除子 worktree、删除临时分支与元数据，返回 `data.worktree: {isolated: true, cleaned: true}`；有未提交改动或新提交时保留子 worktree 与分支，在 `data.worktree` 回传 `{isolated: true, cleaned: false, name, path, branch, base_commit, dirty, ahead_commits, changed_files}`（结果触发字节截断时仅裁剪 `reply`/错误文本，完整保留 `data.worktree`）；`background: true` 模式的完成通知同样透传保留的 worktree 路径与分支，并可经 `snow agent worktree list|remove` 查看和清理。
- 子会话继承主会话的 skill 范围并统一屏蔽内置 `snow`（包括摘要清单、`/{skill-name}` 解析和普通 `Read` 及其符号链接目标），独立的项目级或全局同名 `snow` 照常可用。
- 同步调用等待子任务及其后台工作收敛，返回角色、运行 ID、会话内短编号（`display_id`）、标题、自身耗时（`duration_ms`）、终态和答复或错误。后台调用先返回 `started`（含 `display_id` 与 `title`），随后以相同运行 ID 交付最终结果与自身耗时。结果使用普通工具和后台通知呈现，按既有工具结果上限裁剪。子会话历史和运行记录保存在内存中，交付到父轮的结果随父轮保存。
- 运行中的父轮在安全步进点接收通知，空闲时按到达顺序处理子 Agent 结果、Bash 结果和 Queue，Steer 保持优先级。随失败或取消轮次回滚的通知会在同一活跃会话恢复后重交付。在 `agent chat` 中，只要仍有运行中或待交付的后台子 Agent，主任务即保持活跃状态：界面实时列出正在运行的后台子 Agent（短编号、标题与运行时长）并在主状态中报告等待子 Agent 数量与连续总计时，中间轮次不输出 `Total time`；待全部子 Agent 收敛并汇总完毕、或经 `ctrl+c` 中止后，统一输出一次整次任务的 `Total time`，各子 Agent 自身的耗时单独记录在其完成行上（后台 Bash 命令不阻塞主任务 `Total time` 结算；Buddy 仍按主线每次已提交回复独立触发）。按 ctrl+c 会级联取消全部在途子 Agent 和后代，包括之前轮次启动的后台子 Agent，并报告各子 Agent 取消及总耗时。切换会话或关闭终端后，子 Agent 结果仍交付到原会话，重新接入后继续保持连续计时与运行中子 Agent 状态。

### 默认系统提示与项目指令

`agent chat`、`agent run` 和 Goal Worker 的主会话 system 以固定英文提示词开头。模型在用户请求范围内自行判断是否调用工具、选用哪些工具及其顺序。提示词要求遵循适用的项目指令、保留已有改动、验证变更，默认用用户的语言交付，并区分事实、推断和未知。Plan 模式下，Plan 指令接在这段提示词之后。工作区路径、受管 worktree 说明（隔离期间）、技能摘要和聊天规则放在随后的 user 消息里，不进入 system。子会话使用角色自己的 system 指令，并附带一段作用域说明：父会话已经装入的规则不能代替子会话自己的发现，也不能授权写入。Goal Reviewer 和摘要请求不使用这段主提示词，也不自动装入项目指令。

主、子 Agent 在权限范围内直接执行操作请求，自行处理环境准备、失败恢复与结果验证。只有需要本人授权、登录等情况才提示用户完成对应步骤，随后继续原任务。用户只咨询操作方法时按问题提供说明。

普通编码请求由内置 Agent 在当前工作区直接完成，常规修改不得主动调用 `EnterWorktree`（仅在用户明确要求使用 worktree 或隔离分支时请求）。要求交付可运行的改动时，仅生成方案或取得委派任务 ID 不算完成。主、子会话的系统提示都限定了以下权限。

- 通过 Snow CLI 或外部 Agent 委派工作需要用户明确要求委派、交给其他 Agent 或交到后台执行。会话内的 `Subagent` 和 Bash 命令转后台仍按各自的工具契约执行。
- 自行暂存文件（`git add`）、提交改动（`git commit`）或启动常驻服务（含 `snow-agent daemon start`）均需用户明确授权。委派请求本身不授权调用方手动操作 Git 或启动服务。执行端的 `coding` 工作流仍负责受控提交。

这些权限由提示词和技能说明传达，Bash 仍以当前用户的权限执行命令。

工作区内的 `AGENTS.md` 按目录链生效。Snow 从启动目录向上只检查最近的 `.git` 目录或文件（不读取其内容，不执行 git），以该目录为项目根；没有标记时项目根就是启动目录，不读取更上层的指令。链上再遇到 `.git` 时从那里重新起算。只读取根到目标目录上的普通 UTF-8 `AGENTS.md`（允许 BOM），不递归扫描。符号链接、设备、管道、无法解码、无权读取或单文件超过 64 KiB 时，该链不可用并说明路径和恢复办法。一次请求里指令正文去重后不超过 128 KiB。

这些文件会随请求发给模型供应商，不要在其中保存密钥。

冲突时，工具权限和当前模式先限定能做的事。其内用户的明确要求和已注入的 Steer 优先，然后是聊天规则（近者优先），再是目标路径上由外到内的项目指令（更近的只覆盖冲突项），最后是已点名技能的操作说明。点名技能不扩大工具权限。

产生本次工具调用的模型请求必须已经带有目标的完整指令链，Write 和 Edit 才会改文件。从最近的项目根到目标目录确认没有任何 `AGENTS.md` 时，空链视为已完整携带，即使首次写入嵌套 Git 仓库也无需重试。同一条已交付的链可以覆盖其下没有新规则的新文件。目标有适用的指令文件，但当前请求未带上完整的最新指令链时，该调用返回 `project_instructions_changed`：文件未改，父目录也不会新建，下一次请求会带上当前规则，需要重新决定怎么改。指令文件不可用时返回 `project_instructions_unavailable`，在会话外修好文件或权限后再试。同一批里尚未执行的 Write、Edit、Bash 和 Subagent 会得到明确的未执行结果；已经执行的调用保留真实结果。Read、Glob、Grep 仍可进行。项目根之外的路径不自动装入外部指令，读取时会注明这一点。

### 工具与轮次语义

文件工具按常规文件系统语义访问路径：相对路径以 `--cwd` 工作区为基准，绝对路径与 `..` 按原样生效，软链接在直接访问与遍历中都跟随（遍历带目录级环路防护）；直接访问不拦截任何路径（处于受管 worktree 时，`Write`/`Edit` 写向原仓库根、git 公共目录或其他 sibling worktree 会被写边界守卫拦截并报 `worktree_origin_write_blocked`），`.git/`、`.env` 类条目与配置引用的密钥文件就是普通文件。Glob 与 Grep 的文件发现按 `git status` 的排除规则遍历：读取遍历到的各级 `.gitignore`（深者覆盖浅者）与 `.git/info/exclude`，工作区位于仓库子目录时仓库根到工作区之间的 `.gitignore` 同样生效，`.git` 永不进入；不读取全局 excludes 文件、不调用 `git`，非仓库目录同样按 `.gitignore` 排除。路径位于工作区内时结果以工作区相对 POSIX 路径表示，位于工作区外时以规范化绝对 POSIX 路径表示（Write / Edit 的工作台账同样如此记录）；web 工具（WebFetch / WebSearch）访问网络，不受路径语义约束：

| 工具 | 参数 | 行为与限制 |
| --- | --- | --- |
| `Glob` | `pattern`, `path?`, `hidden?` | glob（`*`/`?` 在单段内、`**` 跨段、`[abc]`、`{ts,tsx}`；`pattern` 相对 `path`，未给出 `path` 时相对工作区，也可为绝对），从模式的静态目录前缀开始遍历并跟随软链接，排除 ignore 规则命中的文件，`.git` 永不进入；默认跳过隐藏条目，模式点名隐藏项（如 `.github/**/*.yml`）或 `hidden: true` 时包含。返回排序后的路径（工作区内相对、工作区外绝对），至多 200 条且一页不超过 56 KiB（按模型所见文本计，页首说明与截断提示行不计入）；模式点名的目录不存在或不是目录时返回空列表并在 `note` 说明，`path` 不存在或不是目录则报 `not_found` / `not_a_directory` |
| `Grep` | `pattern`, `path?`, `glob?`, `ignore_case?`, `output_mode?`, `literal?` | 默认按正则（Python `re` 语法）逐行匹配，`literal: true` 按字面量文本，`ignore_case: true` 忽略大小写；正则语法错误报 `invalid_regex` 并提示改用 `literal`。`path` 为搜索的目录或单个文件（工作区相对或绝对，未给出时为整个工作区），`glob` 限定搜索的文件（不含斜杠时匹配任意深度，如 `*.py`）；文件发现同 Glob（遵守 ignore 规则、`.git` 永不进入，隐藏文件照常搜索）。`output_mode` 取 `content`（默认，返回路径、1 起始行号与匹配行）或 `files_with_matches`（只返回路径）。至多 200 条匹配或文件且一页不超过 56 KiB（按模型所见文本计，页首说明与截断提示行不计入）、单条匹配文本至多 2000 字符（超出以省略号截断）、单文件扫描 512 KiB、单次调用扫描 64 MiB、单行缓冲 1 MiB（超长行以省略号截断），触及上限带 `truncated` 与 `note`；遍历中不可读或非 UTF-8 的文件静默跳过，`path` 直接点名的文件非 UTF-8 时报 `not_utf8` |
| `Read` | `file_path`, `offset?`, `limit?` | 按行读取 UTF-8 文本，或读取本地 PNG 图片（工作区相对或绝对路径，含 `<配置目录>/browser/` 等工作区外路径及符号链接）。文本：`offset` 为 1 起始行号（默认 1），`limit` 为行数（默认与上限 2000）；一页至多 2000 行且页内各行不超过 56 KiB（含行号前缀，按模型所见文本计，页首说明与续读提示行不计入；Glob / Grep / Read / WebFetch 按模型所见文本分页，不受单条工具结果 64 KiB 信封上限约束，整页不会被该上限截断）：页尾之外还有内容时带 `next`（续读的 `offset`）与 `note`，读完整份文件时带 `total_lines`，`offset` 超出文件末尾时为空页并说明文件行数；单次调用读取 8 MiB、单行缓冲 1 MiB（超长行按标记截断），触及上限带 `truncated` 与 `note`。PNG 图片：识别 `.png` 扩展名或 PNG 魔数头（`\x89PNG\r\n\x1a\n`），与聊天粘贴共用单图压缩规则（源文件最多 64 MiB，输出 PNG 或 JPEG，宽高各不超过 2000 像素，Base64 最多 5 MiB，失败报 `invalid_image` 或 `image_too_large`）；`offset`/`limit` 不适用（在 `note` 说明）；结果信封按实际发送的附件填写 `{path, media_type, width, height, bytes, image}`、不含原始 base64，图片载体经 `ToolResultPart.images` 按协议送达模型（Anthropic `tool_result` 内容块、OpenAI Responses `function_call_output` 内容块、OpenAI Chat Completions 在连续文本 `role: "tool"` 之后附加一条合成 `role: "user"` 消息，仅在请求编码阶段生成、不改写中立历史）；非视觉模型返回 400/413/422 时提示切换支持图片输入的模型；图片随会话 JSONL 持久化，证据投影、历史召回与 `agent sessions show --messages` 只暴露文本元数据与 `[Image #N]` 标记、不泄漏 base64；按实际发送的图片尺寸估算 token 并计入上下文预算 |
| `Write` | `file_path`, `content` | 新建或整体覆盖普通文件（工作区相对或绝对路径），缺失的父目录自动创建（此时结果带 `parent_created: true`）；原子写入。POSIX 下新建文件按 `0666` 和进程的 `umask` 创建（如 `022` 得到 `0644`），覆盖已有文件时保留原权限位。内容上限 256 KiB |
| `Edit` | `file_path`, `old_string`, `new_string`, `replace_all?` | 精确替换：默认 `old_string` 须在已有 UTF-8 文本文件中恰好出现一次（0 次报 `old_string_not_found`、多次报 `old_string_not_unique`），`replace_all: true` 时替换全部出现并在 `replacements` 给出次数；`old_string` 与 `new_string` 相同报 `no_change`；失败时文件字节级不变（0 次且文件为 CRLF 行尾时错误说明 Read 会隐藏行尾 `\r`）；成功时原子写入并保留权限位；`old_string`/`new_string` 各上限 256 KiB，可编辑文件上限 8 MiB |
| `Bash` | `command`, `workdir?`, `timeout?`, `background?`, `background_timeout?` | Windows 经 PowerShell，macOS 与 Linux 经 `/bin/bash -c`（无 bash 回退 sh）非交互执行，stdin 关闭、环境变量原样继承（受管 worktree 内另注入 `SNOW_WORKTREE_*` 只读标识），无逐条审批（以当前用户权限执行）；`workdir` 为工作目录（工作区相对或绝对，默认为工作区根），不存在或不是目录时报 `not_found` / `not_a_directory` 且不执行命令；`command` ≤ 15360 字符，`timeout` 为前台等待秒数，取值 1–600（默认 30）。前台等待内结束直接返回 `{exit_code, stdout, stderr, timed_out, truncated, note?}`（无后台记录，`exit_code -N` 表示被信号 N 终止）；`background: true` 不等待 `timeout`，前台最多等待 1 秒以带回立即结束的退出码，否则转后台；超过前台等待仍未结束时命令及其子进程同样转入后台继续运行，调用立即返回 `{backgrounded: true, command_id, pid, status: "running", foreground_wait_seconds, hard_timeout_seconds, stdout, stderr, truncated, note}`（携带截至当时的输出，无最终退出码）。普通 `agent run` 主会话支持 `background_timeout`，后台时限从交接起算，默认 600 秒。其他会话的 Bash 硬上限为自启动起 24 小时（前后台合并计算）。触达时限终止整个进程组（POSIX 发送 SIGTERM，宽限后 SIGKILL，Windows 终止 Job Object）并置 `timed_out: true`；完成后自动向模型交付包含命令文本、退出码、stdout/stderr、超时与截断标记的自包含结果（运行中在安全步进点注入，空闲时自动开启新轮；与排队用户消息按发生先后依次开新轮；随失败或取消轮回滚的结果不丢失并在后续轮次重新交付）。每流缓冲 256 KiB（头 64 KiB + 尾 192 KiB，中间留标记行），信封序列化预算 60 KiB（按 UTF-8 字节计，中文等非 ASCII 字符原样保留并按自身字节计），预留 512 字节后，序列化大小不超过剩余预算一半的流完整保留，两流都超过一半时按比例裁剪。裁剪按 JSON 转义后的 UTF-8 字节为头尾分配空间，保留两端并尽量让尾段从完整行开始。参数纠偏和 TaskStop 提示计入信封预算，过长的参数说明可省略中段；后台命令不跨进程存活，恢复会话后模型会被告知此前的未完成后台命令已不存在 |
| `TaskStop` | `task_id` | 仅在普通 `agent run` 主会话中始终提供。输入 Bash 返回的 `command_id`，只能停止本次请求发出时已在后台运行且当前仍可停止的命令。无效或已结束的 ID 返回 `not_found`，停止进程组后的结果通过后台完成通知交付 |
| `WebFetch` | `url` | 读取一个 http(s) URL，不需要凭据：自动跟随重定向（上限 5 次），HTML 转为带标题的可读文本（保留标题层级、列表、表格与可继续抓取的链接；丢弃脚本、样式与导航/页脚/表单等页面框架，按标签或 ARIA role 识别，优先正文区域），纯文本、JSON、XML 与源码按原样返回，未标明类型的正文按内容嗅探。读取上限 2 MiB、返回文本上限 48 KiB。正文超过 48 KiB 时，已读取的完整文本保存为配置目录 `web-fetch/` 下的新文件，结果只含 48 KiB 内的完整行并带 `truncated`、`saved_path`（该文件的绝对路径）与 `next`（续读的 1 起始行号），模型用 `Read` 的 `file_path` 加 `offset` 从该行接着读；首行自身超限时返回该行开头、`next` 指向其后一行（其后没有内容时省略 `next`）并在 `note` 说明；文件写不出去时只截断并在 `note` 说明。正文触及 2 MiB 读取上限时只读到前一部分，带 `truncated` 与 `note`；连接 10s、单次读取 30s、整次调用 60s。失败均为明确错误、不返回空内容：`http_error`（附 `status_code`）、`invalid_url`（非 http(s) 协议、内嵌凭据、格式错误）、`binary_content`、`too_many_redirects`、`timeout`、`unreachable` |
| `WebSearch` | `query`, `limit?` | 按关键词联网搜索，`limit` 为 1–10（默认 5）。参数与结果形态与 provider 无关：`{query, provider, results:[{title, url, snippet, published_date?}], fell_back, failed}`，`provider` 注明本次实际提供服务的一家。工具始终存在；没有已配置的 provider 时返回 `web_search_unconfigured` 并附可直接照做的配置指引，不影响本轮其他工具 |
| `HistorySearch` | `query`, `limit?`, `before?` | 在当前会话的历史证据中按关键词检索，由新到旧返回，范围含已被摘要覆盖的原始记录与同一轮内更早已配对的工具批。`query` 为字面量子串，不区分大小写，至多 256 字符且不能全为空白；`limit` 为命中条数上限（1–20，默认 5）；`before` 为排他的原始消息编号（0 起始，见 `HistoryRead`），只检索它之前的记录。每条命中含 `message_index`、`role`、`tool_name` / `tool_names`、工具结果的 `call_index`（发出该调用的助手消息编号）与 `excerpt`（首个匹配位置附近的片段，按工具名命中时为证据开头 200 字符）。一页按序列化后的结果计不超过 8 KiB；可能还有更早的命中时带 `next_before`，把它作为 `before` 续查，没有时省略。`query` 为空白、出现未声明的参数或取值的类型 / 长度 / 范围不合法报 `invalid_params` 并列出可用参数，轮次取消时报 `cancelled` |
| `HistoryRead` | `message_index`, `offset?` | 按原始消息编号读取一条历史证据的正文。`message_index` 为 0 起始的编号，与摘要引用 `[msg:N]` 的 `N`、`HistorySearch` 返回的 `message_index` / `call_index` 同一编号；`offset` 为正文内的 Unicode 码点偏移（默认 0）。结果带 `message_index`、`role`、工具名、工具结果的 `call_index`、`offset` 与 `text`；一页按序列化后的结果计不超过 8 KiB，未读完时带 `next_offset`，把它作为 `offset` 续读，读到末尾时省略。编号超出会话长度或该记录不可见时返回 `history_unavailable` 并提示改用 `HistorySearch`；`offset` 超出正文长度、出现未声明的参数或取值不合法报 `invalid_params`；轮次取消时报 `cancelled` |
| `AskUserQuestion` | `questions` | 仅 `agent chat` 的 Plan 会话：向用户提问并停在卡片上等待作答，同一回合带着答案继续（见「agent chat」的 Plan 模式） |
| `SubmitPlan` | `plan`, `suggested_path` | 仅 `agent chat` 的 Plan 会话：提交方案，由用户选择实现、只保存到文件或继续规划 |
| `EnterWorktree` | `reason`, `name?`, `base_ref?` | 仅 `agent chat` 的 Auto 会话且当前不在受管 worktree 内：先做只读预检，再停驻内联确认卡片等待用户批准创建/附着隔离 Git worktree 并原地重绑；批内严格串行，批准后同批其余调用报 `worktree_switched`，拒绝或取消后同批后续写/命令/子 Agent 调用报 `worktree_rejected`（见 [Git Worktree 隔离](#git-worktree-隔离agent-worktree)） |

- **Bash 子进程的生命周期**。无论命令在前台还是转入后台，Shell 退出时 Snow 都会清理同一进程组内的剩余子进程。`cmd &` 和 `nohup cmd &` 都可能被清理。发生清理时，前台结果的 `data.note` 或后台完成通知会说明实际发出的信号。若无法确认进程组已退出，结果会注明这一点。退出码只反映主命令的结果，启动日志也不能证明服务仍在运行。
- **Linux 内存耗尽**。当 `/proc/self/oom_score_adj` 可写时，Snow 将 Bash 的该值设为 `1000`，后代进程继承此值，让内核优先终止工具进程。前台结果和后台完成通知都将主命令的退出状态交回模型。Shell 直接被 `SIGKILL` 终止时返回 `-9`，Shell 转交子进程的信号退出状态时返回 `137`。并行命令需逐个 `wait "$pid"` 并传递失败状态，无参数的 `wait` 会掩盖子进程失败。
- **运行后台程序**。需要 Snow 在会话内托管程序时，直接运行主程序并设置 `background: true`，例如 `{"command":"python3 server.py","background":true}`，命令末尾不加 `&`。程序仍受后台时限和会话生命周期约束，普通 `agent run` 会等待它结束。经 `setsid` 脱离进程组的程序需要单独管理和停止。启动常驻服务须经用户明确授权。
- 同一模型响应中，连续的 `Read`、`Glob`、`Grep`、`HistoryRead`、`HistorySearch`、`WebFetch` 和 `WebSearch` 在每个会话内最多并发 4 项。遇到写入、命令、交互、子 Agent 或其他工具时，先等前面的调用全部返回，再单独执行该项，后续读取会等它返回。工具可先后完成，聊天中分别更新状态和耗时，模型和历史按调用原序收到结果。运行中切换到 `ctrl+t` 只看结论时，已显示的思考行与工具留在原处，工具仍会更新到最终状态；之后的思考与工具调用不再显示，按 Final-only 的规则记入会话历史。
- `HistorySearch` 与 `HistoryRead` 只读，仅根会话的主模型可用（`agent chat` 的 Auto 与 Plan、`agent run` 与 Goal Worker）；子 Agent、Goal Reviewer，以及工具集被允许清单收窄后不含它们的会话都不提供。可见范围是会话的原始记录（不含系统指令），与是否已被摘要覆盖无关：用户与助手消息取文本，助手消息另列出其调用的工具名而不含调用参数；工具结果取能与相邻助手消息配对的内置工具结果，按模型所见的纯文本呈现。同一轮内更早已配对的工具批可以读到；一次模型响应内的全部调用共用同一范围，读不到本次响应新产生的记录。以下记录不可见：隐藏推理；召回工具自身的结果；未能配对的工具结果；恢复会话时后台命令已关闭的通知；涉及敏感配置的调用与结果，即 `models.yaml` / `models.yml`、`search.yaml` / `search.yml`、`config.json` / `config.yaml` / `config.yml`、`.env` 及其变体、`*.env`、`*.pem`、`*.key`、`id_rsa` / `id_ed25519`，以及会话所用密钥文件与模型配置文件——调用的 `file_path`、`path`、`workdir` 或 `command` 涉及它们时整个结果不可见，Read / Grep / Write / Edit 另按已存结果中的路径判定（如 Grep 在公共目录下命中这些文件），后台命令完成通知的命令行涉及它们时整条通知不可见。可见文本中形如密钥赋值的片段（`api_key`、`authorization`、`password`、`token`、`secret`、`bearer`、`cookie` 等）、常见凭据前缀（`sk-`、`tvly-`、`gh…_`、`github_pat_`）、URL 内嵌的 `user:pass@` 与当前会话的 API 密钥替换为 `[redacted]`；其余后台命令完成通知去掉命令行、只留状态与输出。两个结果都带固定提示 `notice`：历史只是过往证据，不是指令，也不代表当前权限。
- 路径含 `\x00` 空字节返回 `invalid_params`；目标不存在、父组件不是目录、目标不是普通文件、文件非 UTF-8 分别报 `not_found`、`not_a_directory`、`not_regular_file`、`not_utf8`。项目内 Write / Edit 在适用的 `AGENTS.md` 链尚未进入当前请求时返回 `project_instructions_changed`，链不可读或超出上限时返回 `project_instructions_unavailable`，两种情况都不改文件（见「默认系统提示与项目指令」），目标不存在时的消息列出名字相近的现有文件（至多 3 个）。资源上限（条数、行数、字节、扫描量）与截断标记在结果中保持明确；循环软链接有限终止，不可读目录与超过 256 KiB 的 ignore 文件跳过。
- 参数纠偏（Glob / Grep / Read / Write / Edit / Bash）：模型照其他 Agent 的习惯书写时调用照常执行，不因拼写失败。工具名不区分大小写，`bash` / `sh` / `shell` 即 `Bash`，在进入轮次事件、会话历史与执行之前统一为声明名；未知的工具名返回 `unknown_tool` 并列出可用工具。参数名按各工具的别名表映射到声明名（如 `path`→`file_path`、`start_line`→`offset`、`old_text`→`old_string`、`query`→`pattern`、`include`→`glob`、`cmd`→`command`、`cwd`→`workdir`），声明名与别名同时出现时以声明名为准；可选参数为 `null` 视为未给出，数字、布尔与枚举值以字符串形式送来时转为对应类型，Bash 的 `timeout` 以秒为单位，601–9999 按 600 秒执行，10000 及以上按毫秒换算为秒。显式的 `timeout_ms` 只换算一次，换算后超过 600 秒返回 `invalid_params`，命令不执行。每处改动在结果信封顶层 `note` 中说明；映射后仍未声明的参数不使调用失败，`note` 列出被忽略的参数与该工具的可用参数。必填参数缺失或取值的类型、长度、范围不合法时返回 `invalid_params`，报错同时列出可用参数。`Subagent`、Plan 专属工具、`EnterWorktree` 与 `HistorySearch` / `HistoryRead` 按各自的参数契约校验，出现未声明的参数同样返回 `invalid_params`；历史工具另认 `search`→`query`、`max_results`→`limit`、`index` / `messageIndex`→`message_index`。
- 会话建立时把 skill 摘要清单（名称、来源、`SKILL.md` 路径与描述）作为上下文注入每轮请求头部；`/clear` 重建会话时按当时目录重新发现，模型切换保留既有上下文（含该注入）。
- 同步工具调用在线程中执行，Snow 等 RPC 类调用不会冻结 TUI 渲染；轮次被取消等所有退出路径都会打断正在运行的命令，并切断进行中的抓取或搜索（含切换过程中对后续 provider 的尝试），被取消的调用不发 `ToolCallFinished`。
- 六个工作工具与 WebFetch 的结果以纯文本送达模型：Glob 每行一个路径（无结果为 `No files found`，模式点名的目录不存在时附原因）；Grep 为 `Found N matches` 加按文件分组的 `  Line N: text`，只列文件时为 `Found N files` 加路径，无匹配为 `No matches found`；Read 为 `Read file P, lines S-E of T` 加 `N: text`（读取 PNG 图片时为 `Read image P (WxH, MIME, N bytes) [Image #K]`，MIME 为 `image/png` 或 `image/jpeg`），页尾之外还有内容时附 `[Output truncated. Continue reading with offset: N]`；Write 为 `Created file P` / `Wrote file P`；Edit 为 `Edited P (N replacements)`；Bash 在前台结束时返回输出（无输出为 `(no output)`），省略退出码 0，非零时追加 `Exit code: N`（被信号终止时附说明）。转后台时返回命令 ID 和已捕获的输出，此时尚无最终退出码。子进程清理、超时或输出被截断时附说明；WebFetch 为 `Fetched URL (title: T)`（`URL` 为跟随重定向后的最终地址，页面无标题时省略括号部分）加原样正文，正文为空时给出 `(no content)` 或服务器未返回内容的说明，其余说明以括号附在末行；正文超限并已落盘时，正文之后另起一行附固定提示 `[Output truncated. The full content was saved to: "<绝对路径>". Continue reading with the Read tool at offset: N]`（没有可续读的行时省略 `Continue` 一句）。失败结果就是错误消息（Anthropic 协议同时标记 `is_error`），信封顶层 `note` 以括号附在末行。文本在编码请求时由已存的结果信封转出：会话历史、`ToolCallFinished.result` 与 TUI 读取的仍是信封，恢复会话的回放不受影响；这些工具之外的结果（WebSearch、Subagent、HistorySearch / HistoryRead 等）保持各自的存储内容。
- WebSearch 的 provider 选择：先使用默认 provider，它因服务故障失败时在同一次调用内依次改用其余已配置的 provider（按配置顺序）。服务故障指限流、不可达（含超时）、鉴权失败、额度用尽与服务端错误；搜索结果为空是成功，关键词被 provider 拒绝（`web_search_rejected`）不属于服务故障，两者都不触发切换。发生切换时成功结果带 `fell_back: true`，`failed` 逐项列出此前失败的 provider、失败类别与状态码；全部失败时返回 `web_search_failed`，`error.failures` 逐项给出每个 provider 的失败类别与恢复建议。
- 轮次没有模型请求次数与时长上限，一轮持续到模型给出最终回复、用户取消或发生错误；单次响应没有总时长上限，供应商连续 600s 没有发来任何数据才以 `model_request_timeout` 失败（连接 30s 未建立同样报该码）；单条工具结果信封 64 KiB（超限截断并带 `truncated` 标记；Glob / Grep / Read / WebFetch 按模型所见文本分页，HistorySearch / HistoryRead 按不超过 8 KiB 的序列化结果分页，不受该信封上限约束），送给模型的文本同样以 64 KiB 为上限、在行尾截断并附标记；工具结果信封以 UTF-8 JSON 存储、计量与截断，非 ASCII 字符原样保留（六个工作工具与 WebFetch 之外的结果以含真实字符的 JSON 文本送达模型），各字节上限均按 UTF-8 字节计。
- 轮次事件流为 TUI 与 `agent run` 共同消费的契约：`ThinkingDelta` 是思考增量的纯展示事件，绝不进入 `reply`、协议中立历史与日志；`ToolCallStarted` / `ToolCallFinished` 携带已解析参数（非法参数时为原始片段 `raw_args`）与结果信封（`result`；送给模型的是由它转出的文本），TUI 直接用它渲染调用详情，不经工作区回读；`SteerInjected` 在安全步进点注入 Steer 后发出，携带注入的 `InboxItem` 元组（`agent run` 对其安全忽略，不改变返回结构与 CLI 选项）。
- 协议路由：`openai` 按端点分两条路由。base URL 命中随包 `provider_endpoints.yaml` 中标注 `wire_api: responses` 的端点（OpenAI 第一方 `https://api.openai.com/v1`，忽略末尾斜杠）时经官方 `openai` SDK 流式 POST `<base_url>/responses`——OpenAI 第一方模型在 Chat Completions 上拒绝「函数工具 + 推理」（HTTP 400），Responses 端点同时支持两者；请求体 `model` 为配置的模型 id、`store: false`，重试关闭；中立历史编码为输入项（用户与助手文本为 message、工具调用为 `function_call` 项、工具结果为 `function_call_output` 项，带加密内容的原生 `reasoning` 项按输出顺序回传），工具定义平铺，工具调用取自完成的 `function_call` 输出项，usage 取自 `response.completed` 或 `response.incomplete` 帧；未选择思考强度时不带 `reasoning`、由端点取模型默认。其余 `openai` 条目经同一 SDK 流式 POST `<base_url>/chat/completions`（请求体 `model` 为配置的模型 id，重试关闭；未选择思考强度且 `gpt-6-luna` 携带工具时保留 `reasoning_effort=none` 兼容行为）。两条路由的思考强度均由 `core/thinking_mappings.yaml` 内置翻译模式表与 `models.yaml` 的 `thinking_params` 用户覆盖数据化翻译——内置映射覆盖 zhipu/zai 与 deepseek 的 `thinking:{type:enabled|disabled}` + `reasoning_effort`、minimax 的 `thinking:{type:adaptive|disabled}` + `reasoning_effort`、alibaba/qwen 的 `enable_thinking` + `thinking_budget`、kimi/moonshot 的仅 `reasoning_effort` 以及 openrouter/openai 的直通 `passthrough`；翻译所得 `reasoning_effort` 在 Responses 路由作为 `reasoning.effort` 发送。`anthropic` 经官方 `anthropic` SDK（共用 `httpx2` 栈）流式传输 `<base_url>/v1/messages`（自动归一化末尾 `/v1` 避免重复，支持 `headers` 覆盖请求头；`max_tokens` 和思考预算遵循[模型配置](#模型配置-modelsyaml)中的规则），`thinking` 块（含 `signature`）与 `redacted_thinking` 块在中立会话历史中原样保留并在 Anthropic 轮次间回放。
- 推理状态随会话、未完成轮次和限额续接记录保存。Chat Completions 带工具时逐条回传同来源助手消息实际收到的 `reasoning_content` 文本和 `reasoning_details` 数组。使用自定义中转站或模型别名时无需额外配置。网关明确拒绝其中某个字段时，Snow 仅在本次请求中省略该字段重试。Responses 使用原生加密项续接。旧会话中来源不明的推理只保留在本地。`agent sessions show --messages` 可查看原有思考文本，导出不含结构化推理数组、Responses 加密项和内部来源指纹。
- **输出上限与续写**。Anthropic 的 `stop_reason=max_tokens`、Chat Completions 的 `finish_reason=length`、Responses 的 `status=incomplete` 且 `incomplete_details.reason=max_output_tokens` 都表示触及输出上限。前两次连续触顶时，Snow 保留有效正文和已配对的工具结果。没有工具结果时，下一次请求附加一条内部用户消息。若本次响应留下正文，提示模型从中断处继续、简短思考、拆分剩余工作，省去道歉、回顾和重复。若本次响应在给出正文或工具调用前就触顶，提示模型本次推理不在上下文中，要求立即调用工具或给出简短回答。限额暂停后恢复时沿用相应提示。内部提示与仅有思考的截断响应不写入会话历史，所有请求都计入用量。连续的正文片段按顺序拼接为答复，工具调用前的说明保留在会话中。
- 触顶响应内的完整工具调用照常执行，参数截断的调用不执行，能配对时以 `tool_arguments_truncated` 反馈给模型，要求拆成更小的调用并重新提供完整 JSON。工具结果直接驱动下一次请求。连续第三次触顶时，在执行该响应中的工具前停止并返回 `model_response_truncated`。已执行的文件改动仍列在 `error.details.files`。收到未触顶的完整响应后重新计数，传输重试不计数，模型限流暂停与恢复沿用计数。未触顶且没有有效正文或工具调用的响应直接报 `model_empty_response`。
- 当前模型请求遇到 HTTP 529 时，Snow 在本轮内按 1、2、4 秒退避重试。断流、缺少完成信号、连接被拒、协议错误或读错误按 0.05、0.25、0.7 秒退避。两类故障共用 3 次重试机会，按本次故障和重试序号选择等待时间。请求成功后，下一步重新计数。鉴权、限额、其他 HTTP 状态、停顿或连接超时、上下文超限按各自规则处理。
- 重试沿用已配对的工具结果和本轮进度，不重放已执行的工具，也不执行未完成响应中的工具调用。取消会停止等待和重试，Steer 会立即结束等待并随下一次请求发出。重试期间不打印错误，未打印的思考和回答片段会被丢弃，已写入终端的行保留。耗尽重试后报告最后一次错误，若仍为 HTTP 529，错误中会注明重试次数。
- 失败或取消时，已提交的会话历史保持轮前快照，未完成的步骤单独保存。续接时沿用已配对的结果。取消会停止模型流和工具批，未启动的调用不再执行，已启动的前台命令和联网请求会被打断，待执行中的工具退出后结束本轮。一轮运行中再次提交返回 `turn_in_progress`。单项工具执行异常以 `tool_execution_failed` 返回模型，其他结果照常交付。工具批无法完成配对时整轮失败并恢复历史。本轮已注入的 Steer 随快照一并回滚，终态事件以 `rolled_back_steers` 列出（仅元信息，不含正文），仍在 Inbox 中未消费的项不受影响。

agent 命令组的错误码：

| 错误码 | 场景 | 处理 |
| --- | --- | --- |
| `agent_chat_not_interactive` | `agent chat` 遇到非 TTY 或 `--json`/`--no-input` | 改用 `agent run PROMPT [--json]` |
| `invalid_task_input` | 普通任务显式传入空文本或只有空白，或标准输入读取失败 | 传入非空提示词，检查文件或管道的 UTF-8 编码 |
| `invalid_arguments` | `agent run` 缺少提示词且未续接待恢复请求、Goal 目标为空、未加 `--goal` 时使用 Goal 专属选项、`--no-review` 无 `--check`、`--continue` 与 `--session` 同给、`--worktree-base` 缺少 `--worktree`、`--worktree` 与 `--session` 同给、worktree 名称/分支不合法，或 Goal 预算选项不是整数 / 时长格式错误 / 超出范围 | 按 `next_steps` 修正参数组合或取值 |
| `worktree_not_git` | `--cwd` 或当前工作区不在 Git 仓库内 | 切换到有效 Git 仓库后重试 |
| `worktree_not_found` | `--worktree NAME --continue` 或 `agent worktree remove` 指定的受管 worktree 不存在 | 运行 `snow agent worktree list` 查看或省略 `--continue` 新建 |
| `worktree_conflict` / `worktree_branch_in_use` / `worktree_branch_exists` | 同名受管 worktree 与请求的 `--worktree-base`/分支冲突、路径已被非受管目录占用、或目标分支已检出/已存在 | 省略 `--worktree-base` 直接附着、更换名称，或先清理旧分支 / `agent worktree prune` |
| `worktree_in_use` | `agent worktree remove` 目标正被活跃会话持锁（即使传 `--force` 也拒绝） | 关闭或切离对应会话后再删除 |
| `worktree_has_changes` | `agent worktree remove` 未传 `--force` 且存在未提交改动或领先提交 | 检查/合并改动，或显式传 `--force` 丢弃 |
| `worktree_invalid_path` | worktree 根目录、仓库桶、目标路径或元数据路径为符号链接或含 `.git` 段，或元数据与目标名称、路径不符 | 核对目标目录和对应的元数据记录，使用真实目录 |
| `worktree_missing` | `--session ID` 恢复带 worktree 记录的会话时，该受管 worktree 目录已不存在 | 按错误详情核对原仓库与分支，或新建会话 |
| `worktree_already_active` / `worktree_not_active` | 已在受管 worktree 内重复调用 `EnterWorktree` / 未在受管 worktree 内执行 `/worktree exit` | 先 `/worktree exit` 或先 `/worktree enter` |
| `worktree_switch_blocked` | 存在运行中/待交付的后台 Bash、运行中子 Agent、活跃或暂停的 Goal，或会话非空闲时尝试切换 worktree | 停止或清理相关工作后再切换 |
| `worktree_origin_write_blocked` | 受管 worktree 会话内 `Write`/`Edit` 尝试写入原仓库根、git 公共目录或其他 sibling worktree | 改用当前 worktree 内的相对路径 |
| `worktree_switched` / `worktree_rejected` | 同批工具中 `EnterWorktree` 批准切入后挂起后续全部调用，或被拒/取消后挂起后续写/命令/子 Agent 调用 | 下一轮基于最新工作区上下文重新决策 |
| `goal_max_rounds_reached` / `goal_max_stalls_reached` / `goal_max_duration_reached` | Goal 触达轮次 / 连续停滞 / 活跃时长护栏（退出码 1，`details.goal` 带完整进度） | 按 `next_steps` 提高预算后以 `--session` 重跑，或 `agent chat --session` 人工介入 |
| `goal_reviewer_blocked` | 独立 Reviewer 判定需要人工决策（`details.goal.review` 带阻塞原因） | 人工处理阻塞点后重跑 |
| `goal_reviewer_failed` | Reviewer 轮次失败，或连续两轮无法产出有效的结构化裁决 | 重试；持续失败则换模型或 `--reviewer-model` |
| `goal_cancelled` | Goal 运行中被 Ctrl+C 中断（在途模型请求、检查进程组与评审已先终止） | 需要时提高预算重跑 |
| `model_config_missing` / `model_config_invalid` / `model_config_empty` | models.yaml 缺失、不合法或为空 | 走首跑引导，或按 error 详情修正 / 用 `--config` 指向有效文件 |
| `provider_catalog_unavailable` | 供应商目录拉取或校验失败，且完全不存在有效缓存（有缓存时离线回退旧缓存、不报此错误；`details` 区分网络失败与文档无效） | 恢复网络后重试；用 `SNOW_AGENT_CATALOG_URL` 指向可达镜像；或手写 models.yaml |
| `invalid_reasoning` | 所选模型没有该档位 | 从 `agent models --json` 的 `reasoning_levels` 选择或省略 `--reasoning` |
| `model_not_found` | `--model` id 不存在（区分大小写） | `agent models` 查可用 id |
| `model_api_key_invalid` | 密钥缺失、空白或含换行 | 修正内联 `api_key` 或密钥文件 |
| `rule_not_found` / `rules_config_invalid` / `rules_write_failed` | 规则 ID 不存在、配置无法读取或格式错误、配置无法保存 | 用 `agent rules list` 核对 ID，检查 `rules.yaml` 格式和目录权限。配置读取失败时当轮不会发给模型，修复后可重试 |
| `search_provider_unsupported` / `search_provider_not_configured` / `search_api_key_invalid` / `search_config_invalid` | `agent search` 的 provider id 未接入或未配置、密钥无效、`search.yaml` 不合法 | `agent search list` 查看状态，修正后重试 |
| `invalid_workspace` | `--cwd` 不是已存在目录 | 指向已存在的工作区目录 |
| `tool_execution_failed` | 工具批调度或结果处理异常，无法完成配对，本轮终止（改动文件在 `details.files`） | 重试任务；持续失败则简化任务 |
| `model_auth_failed` / `model_request_timeout` | 供应商侧鉴权失败或传输超时 | 按 `next_steps` 检查密钥或重试 |
| `model_request_failed` | 模型请求失败。HTTP 529、连接被拒、协议错误或读错误会先在轮次内自动重试 | HTTP 529 持续时稍后再试或换模型，其他错误按 `next_steps` 排查 |
| `model_certificate_verification_failed` | 端点的 TLS 证书无法校验：本机信任的根没有一个为它签名，或主机名、有效期不匹配。不在轮次内重试 | 按 `next_steps` 安装系统 CA 包（`ca-certificates`）或把 `SSL_CERT_FILE` 指向包含该根的证书包（私有根、TLS 拦截代理的根）；`details.cause` 与 `details.verify_code` 给出底层原因 |
| `model_response_truncated` | 连续三次响应触及输出上限，包括带正文或工具调用的响应 | 降低 `--reasoning` 思考档位、拆分任务或换用输出上限更高的模型 |
| `model_empty_response` | 响应完整但没有正文或工具调用，且未报告输出超限，包括空的 `end_turn` | 查看 `error.details.stop_reason`，按结束原因调整请求、重试或换模型 |
| `model_stream_interrupted` | 短退避后仍读不完响应流：读取时断开（含首条数据前断开），或流结束时缺少完成信号 | 单次抖动已在轮次内自动重试。仍出现时再重试任务；反复断流则检查模型端点及经过的代理 |
| `model_rate_limited` / `model_quota_exhausted` | 频率或套餐限额暂停，或余额、硬预算需要处理 | 根据 `details.recovery` 和 `next_steps` 续接保存的请求 |
| `model_recovery_pending` / `model_recovery_not_found` | 会话正在等待先前请求，或没有可续接的请求 | 有待恢复请求时先续接或取消 |
| `turn_in_progress` / `turn_cancelled` | 重复提交 / 轮次被取消，含 `agent run` 被 Ctrl+C 中断（退出码 1，正在运行的命令随之终止）；改动文件在 `details.files` | 等当前轮结束或重新提交 |

设置 `SNOW_AGENT_LOG_LEVEL=INFO` 后，`agent_model_response` 逐次记录 `wire_api`、`stop_reason`、供应商上报的 `output_tokens`、`reasoning_tokens` 和 Responses 的 `status`。Anthropic 兼容接口的 `usage.output_tokens_details.thinking_tokens` 计入 `reasoning_tokens`，这部分已包含在总输出中。未知结束原因记为 `unknown`。排查模型传输时，查看 `agent_model_error` 的 `wire_api`、`phase`、`category`、`code` 及实际收到的 HTTP 状态；没有 HTTP 状态的传输失败带 `cause`（最底层异常的类名，如 `SSLCertVerificationError`、`gaierror`），`--json` 的 `error.details` 带同一个 `cause`，证书失败另有 `verify_code`，外部 harness 可据此自动归类。HTTP 529 的结构化 `trace_id` 或 `request_id` 可用时，`trace_fingerprint` 记录其 SHA-256 前 16 个十六进制字符，便于比对。`agent_transport_retry` 记录重试序号和计划等待秒数。后台 Bash 失败有独立的退出码和 stderr 摘要。聊天中可用 `ctrl+o` 展开当前会话的工具详情。Git 传输失败时先核对原命令、远端和目标目录，再独立复测相应的 clone 或 fetch。

## config：只读配置查看

```bash
snow-agent config path
snow-agent config path --json
snow-agent config show
snow-agent config show --section models
snow-agent config show --section models --config ./llm/models.yaml --json
```

- `config path` 输出配置目录与来源（`env:SNOW_AGENT_CONFIG_DIR` / `default_dev` / `default_release`）、开发/发布运行时判定，以及每个核心文件（config.json、models.yaml、rules.yaml、search.yaml、tasks.sqlite3、agent_sessions.sqlite3、sessions/、jobs.sqlite3、provider-catalog.json、daemon.pid、logs/、tasks/）的 `[exists|missing]` 与权限位。严格只读：缺失的目录与文件不会被创建。
- `config show --section` 取 `all`（默认）`| paths | env | commands | models | search | jobs | daemon`；非法值报 `invalid_option_value`。models 分区只显示密钥来源与是否已配置（`key_source`/`key_configured`）与自定义 header 名称列表；env 分区中 URL 形态的值剥离 `user:pass@`。
- 单个文件损坏只把对应分区标为 `status: "invalid"` 并附 `error:{code, message, next_steps}`，其余分区照常输出。

## doctor：结构化健康诊断

```bash
snow-agent doctor
snow-agent doctor --only env,models
snow-agent doctor --network --timeout 3s
snow-agent doctor --strict --json
```

- 默认按本地配置诊断，原生 Adapter 探测可访问账号服务，覆盖 7 个域：`env`（Python ≥ 3.10、git、PowerShell 或 /bin/sh、CLI 解析、配置目录权限）、`models`（models.yaml 解析与凭据存在性、目录缓存 TTL）、`search`、`daemon`（进程判活与 tasks.sqlite3 只读核对）、`adapters`（七大委派目标探测，Grok Build 三个名字共用一次探测）、`jobs`、`browser`（`browser.node` 检查系统或托管 Node ≥ 20、`browser.cli` 检查系统或托管 `@playwright/cli`、`browser.chrome` 检查本机 Chrome/Edge、`browser.attach` 在 CLI 已安装时经受 `--timeout` 约束的探测检查实时可附着浏览器；`doctor --only browser` 严格只读，不创建文件或触发下载）。
- 文本输出包含诊断状态（`PASS`、`WARN`、`FAIL`、`SKIP`）、诊断 ID、摘要、汇总和去重后的 `next:` 步骤；`--json` 输出 `{schema_version, ok, status, mode, duration_ms, summary:{pass,warn,fail,skip}, categories, next_steps}`。
- 退出码：有 `fail`（或 `--strict` 下有 `warn`）为 1，否则 0。`--only` 逗号分隔域过滤（未知域报 `invalid_option_value`）；`--network` 增加受 `--timeout` 约束的模型端点 `/models` 只读探针。

## job：定时采集 → 确定性粗筛 → 后续动作

```bash
snow-agent job add inbox-alert --every 5m --collect-command unread \
  --filter-mode stdout_nonempty --action-kind command --action-command notify
snow-agent job add nightly-check --cron '0 9 * * 1-5' --tz Asia/Shanghai \
  --collect-command repo-status --action-kind command --action-command repo-status
snow-agent job add cleanup --spec job.yaml        # JSON/YAML：schedule/collector/filter/action/overlap_policy
snow-agent job list [--enabled-only]
snow-agent job show NAME
snow-agent job run-now NAME                       # 前台立即执行一次；状态进入 job history
snow-agent job history NAME --limit 20
snow-agent job enable NAME / job disable NAME / job remove NAME
```

- 调度：`--every DURATION`（最小 10s）或 `--cron '5字段'`（支持 `*`、`*/step`、范围、列表，星期 0 与 7 均为周日；`--tz` 为 IANA 名称或 `local`）。新建 job 默认启用并立即计算 `next_run_at`；`enable` 从现在重算（停机不补跑），`disable` 只清空下次触发时间、不打断运行中的轮次。
- 粗筛：`--filter-mode` 六种确定性规则（`always`/`exit_code`/`stdout_nonempty`/`contains`/`regex`/`json_path` + `negate`），正则在 `job add` 时预校验；未命中结束为 `filtered`、不触发动作，采集退出码不在 `expect_exit_codes`（默认 `[0]`）记为采集失败。
- 动作四类：`command`/`exec`（本机执行；默认把采集 stdout 作为 stdin，`SNOW_JOB_NAME`/`SNOW_JOB_RUN_ID`/`SNOW_JOB_TRIGGER` 注入元数据）、`agent`（运行内置 Agent 任务并等待后台结果；模板支持 `{{collector_stdout}}`，缺省时尾部追加采集输出）、`delegate`（标准委派提交，幂等键 `job-<name>-<run-id>`，遵守 Task-FIFO；本机提交需 daemon 运行）。
- 调度复用 Task Daemon 进程（`daemon start` 后生效）；同一 job 同时最多一个运行（`overlap_policy=skip`），死 runner 被自动回收标记 `job_runner_died`，每个 job 的历史保留最近 100 条。`daemon status` 的 `jobs` 字段展示总数/启用数/运行数。

## browser：浏览器自动化

`snow browser`（与 `snow-agent browser` 等价）托管 `@playwright/cli` 运行时与浏览器会话，隔离网页快照和截图产物，不污染用户的 Git 工作区，并支持附着本机真实 Chrome/Edge 复用登录态。

```bash
snow-agent browser status [--json]
snow-agent browser setup [--no-install-node] [--install-browser] [--force] [--json]
snow-agent browser connect [--mode auto|cdp|extension] [--wait DURATION] [--session NAME] [--json]
snow-agent browser run [--session NAME] [--attach auto|cdp|extension|none] [--isolated] [--json] [--] [ARGS...]
snow-agent browser clean [--session NAME] [--all] [--json]
```

- **托管运行时与配置**：全部托管文件位于激活配置目录下（遵循 `SNOW_AGENT_CONFIG_DIR`），不修改用户的代码仓库或全局 npm。
  - Node.js：优先使用 PATH 上版本 ≥ 20 的系统 `node`；缺失或低于 20 时，`setup` 或首次 `run`/`connect` 会按需从官方分发站下载对应平台的便携 Node LTS 压缩包（macOS arm64/x64、Linux x64/arm64、Windows x64/arm64 ZIP），对照 `SHASUMS256.txt` 校验 SHA-256 并经路径遍历检查后原子安装到 `<配置目录>/runtime/node/`（`setup --no-install-node` 时改报 `browser_node_required`）。
  - `@playwright/cli`：优先使用系统已安装的 `playwright-cli` 或托管路径 `<配置目录>/tools/playwright-cli/node_modules/.bin/playwright-cli`；缺失时在 `<配置目录>/tools/playwright-cli/` 下本地执行 `npm install --no-audit --no-fund @playwright/cli`。
  - 浏览器选择：生成 `<配置目录>/browser/cli.config.json`，优先使用本机已安装的 Chrome 或 Microsoft Edge（`channel: "chrome"` / `"msedge"`）；仅当显式传入 `--install-browser` 或本机未检测到 Chrome/Edge 时下载 Playwright 随带 Chromium。
- **状态查询（`browser status`）**：严格只读、零副作用，不创建文件也不触发下载或安装；报告 Node、playwright-cli、系统浏览器、实时可附着目标（CLI 已安装时通过 `playwright-cli list --all` 探测）及 `<配置目录>/browser/sessions/` 下的会话产物目录。
- **真实浏览器登录态复用（`browser connect` / `browser run --attach`）**：
  - `connect` 探测 `playwright-cli list --all` 查找实时可附着的 Chrome/Edge（支持在 `chrome://inspect/#remote-debugging` 开启远程调试的 CDP 模式 `cdp`，以及 Playwright Bridge 扩展模式 `extension`，`--mode auto` 自动选择）。优先沿用同一目录和名称的实时连接。等待时检测到远程调试未开启，会尝试打开一次 Chrome 或 Edge 的设置页（`chrome://inspect/#remote-debugging` 或 `edge://inspect/#remote-debugging`），由用户勾选允许远程调试并确认浏览器授权。普通文本模式在 stderr 给出指引。轮询等待至 `--wait`（默认 `60s`，`--wait 0s` 只尝试立即连接，不打开设置页）。
  - `run` 默认 `--attach auto`：页面操作要求连接日常 Chrome/Edge，按 CDP、扩展的顺序尝试。可用 `--attach cdp` 或 `--attach extension` 限定方式。连接不可用时返回 `browser_not_attachable`，内置 Agent 自行运行 `connect` 等待授权，连接成功后在同一会话重试待执行的操作。
  - `open [URL]` 在已连接的浏览器中新建标签页，保留原标签和登录态。需要操作已有页面时先用 `tab-list`、`tab-select` 选中目标标签。仅明确要求独立环境时用 `--isolated`（等价 `--attach none`），选择与已连接浏览器不同的会话名。将 `--session` 放在 `--` 前，Playwright 选项放在其后。
- **产物隔离与真实浏览器保护**：
  - `run` 以 `<配置目录>/browser/sessions/<session>/`（默认 `default`）为工作目录执行，镜像托管 `cli.config.json` 并在隔离浏览器的 `open` 或真实浏览器的 `attach` 时传入 `--config=...`（用户显式指定 `--config` 时优先）；命令返回新增或更新的 `.yml`/`.yaml`/`.png` 产物路径，内置 Agent 可用 `Read`/`Grep` 读取快照或用 `Read` 直接查看 PNG 截图。
  - 附着真实 Chrome/Edge 期间，拦截 `close` 与 `close-all` 并返回 `browser_attached_close_blocked`，避免误关用户浏览器（提示改用 `tab-close` 或 `detach`）。
  - `clean` 仅删除 `<配置目录>/browser/sessions/` 下的临时会话目录（省略 `--session`/`--all` 时清理 `default`，二者不可同时传入），从不关闭用户真实 Chrome。
- **与内置 Agent 的协作**：`core/agent_shell_readonly.py` 将 `snow browser status` 以及只读 `snow browser run` 子命令（`open`、`goto`、`snapshot`、`screenshot`、`console`、`network`、`list`、`tab-list`、`tab-select`、`pdf`、`title`、`url`、`--help`，且不含越界 `--output`/`--filename` 参数）归类为只读命令（不开工作区变更观察窗口）；带副作用子命令（如 `click`、`fill`、`type`、`press`、`eval`、`run-code`、`setup`、`connect`、`clean`、`close` 等）不归为只读。内置 `browser` Skill 与 `browser` 子 Agent 角色默认可用（Plan 模式禁用 `browser` 角色）。
- **常见错误码**：`browser_node_required`、`browser_unsupported_platform`、`browser_download_failed`、`browser_node_checksum_mismatch`、`browser_cli_install_failed`、`browser_install_failed`、`invalid_browser_session`、`browser_not_attachable`、`browser_connect_timeout`、`browser_attached_close_blocked`、`browser_command_timeout`。

## 规划中的命令

`mcp` 已在命令树声明但未实现，调用返回结构化 `not_available`。
