# 产品与架构

面向人和 Agent 的接口设计原则见 [AI Native 与统一能力接口](ai-native-capabilities.md)。

## 目标

在本地连接不同的 Agent，让一个 Agent 能向另一个 Agent 委派工作、获取执行结果，并继续统筹后续任务。任何具备适当调用能力的 Agent 都可以发起委派，不预设某个产品始终担任主 Agent。

执行方优先考虑具备非交互接口的 CLI Agent，复用各自正常的登录与权限机制。项目不限定于某一家 Agent 或模型服务。

## 核心流程

1. 发起方提交任务、目标 Agent 和工作上下文。
2. 系统创建任务并尽快返回标识，由独立执行过程运行任务。
3. `--workflow coding`（默认，兼容旧名 `code-change`）时，若启动前工作区已有未提交改动（如方案文档），preflight 先调用目标 Agent 在独立轮次中原样提交并由 Snow 校验提交树与祖先关系（记录到 `preflight_commits`），随后冻结基线；执行方在新的任务会话中审视当前代码、实现并自测后，通过 CLI 上报实现结论；CLI 当场校验并记录 Git 快照，直接进入提交阶段。执行方在同一会话上报 commit message，CLI 当场核对快照并提交，系统核对 Git 与进程状态后，把已核实提交（含 preflight 提交）合回提交时绑定的交付分支，只有合回完成后才结项并释放该分支队列。目标分支被外部推进、分叉、缺失或其检出工作区不干净时保留双方并阻塞，不移动该分支。交付扫描从 `--cwd` 所属仓库起，按该仓库的 `git check-ignore` 规则（`.gitignore`、`info/exclude`、全局排除文件，含否定）进行：被忽略目录不进入，其中的 Git 仓库不绑定、不记基线、不监控改动，也不参与提交、合回、干净检查或停止回滚；未被忽略的嵌套仓库仍是交付仓库，发现后不再向内继续扫描。父仓库忽略的独立子仓库不加入本任务，调用方把 `--cwd` 指到该仓库才交付它。未被忽略的 detached HEAD 仍因 `delivery_target_unverified` 不能开工。任务执行期间受管仓库产生的新提交（`HEAD` 推进）不阻塞主线任务上报与提交。
4. `--workflow free` 时，系统把调用方提示词交给所选已交付 Agent（Codex / OpenCode / Claude Code / Antigravity / ZCode / Cursor）并运行，并在原文后追加固定上报说明。不要求干净工作区，不进入提交阶段，不创建 git commit。`task report TASK_ID --stage done --summary` 被接受后立即结项并释放队列；进程成功退出且尚未上报时同样结项。提示词要求写出的报告文件是调用方产物，不是 Snow 受控提交。
5. 发起方通过任务查询获取阶段、自测结论、提交哈希和原生会话引用，按需取消或处理阻塞后恢复。`free` 的 `commits` 为空。

任务执行时间不应依赖一次长时间阻塞的工具调用。`coding` 下原生 Agent 一轮结束不等于业务完成；Snow 必须校验完成上报、自测结论和 Git 提交，才能把任务标记 completed 并启动下一个方案。`free` 不以提交核验为完成条件。接受 `done` 上报或进程成功退出即结项。发起方仍可基于这些证据做进一步验收。

## 架构方向

```text
发起方 Agent / 用户
        │
  CLI（delegate / task）
        │  本地调用 / HTTP 配对转发（daemon --port 的 /v1/rpc）
        ▼
 Task Daemon（单实例调度；SQLite Task Store 是唯一状态真相）
        │ 按队列领取
        ▼
 任务 Worker（独立进程；持有项目/仓库锁与 Agent 进程组）
   │                      │
 Agent Adapter         阶段核验 / 受控 Git
 （已交付七个目标）           ▲
   │                      │
 目标 Agent ── task report（本机 task id，指定了轮次端点的证据文件走 IPC）──┘
```

- **入口**：`delegate submit/targets/models` 与 `task list/show/cancel/pause/delete/resume/report` 已交付。调用按 `--host` 路由：本地直接读写执行核心；跨设备经局域网 HTTP 配对通道转发到执行端 daemon 的 `/v1/rpc`（一次一个 JSON 请求与响应，重试复用同一 request id，由执行端按幂等键去重）。配对通道同时校验调用凭据与来源 IP（任一不满足即拒绝；未配对请求得到统一 404，不暴露信息），且只开放委派与任务操作 `submit/targets/list/show/cancel/pause/delete/resume`（list 全程透传 limit/cursor/type 分页对象）——`models` 只在本机查询，`exec`/`command` 没有跨设备路径。MCP 接入后续交付。
- **配对监听（Pairing Listener）**：`daemon start --port <port>` 时随调度器启动的局域网 HTTP 监听（`runtime/pairing_server.py`）。配对码一次性、10 分钟有效，确认只能在被调用方本机浏览器完成（loopback 来源 + 自定义配对头，阻止其他设备与网页静默触发；Host 头必须是 IP 字面量或 localhost，阻断 DNS rebinding）。确认后签发与调用方 IP 绑定的长期凭据：调用方明文保存于其配置文件（0600），被调用方只保存凭据哈希（`pairings.json`）。`host paired/unpair` 即时生效；daemon 重启后配对保持。本期明文 HTTP、仅 IPv4 局域网。
- **Task Daemon**：单用户单实例调度器。任务真相只在 SQLite Task Store；daemon 每个周期先完成没有活 Worker 的持久停止请求（pause/cancel/delete 的统一收尾），再恢复 worker 已死的任务，并重审两类需核实的阻塞：`agent_processes_alive`（进程组仍存活则保持 blocked；进程组退出后走同一恢复决策表自动 requeue，例如已有有效 `committed` 报告则进入 `finalize`，无需人工 `task resume`）与存量 `worktree_not_clean`（任一受管仓库，含未被忽略的嵌套仓库，仍有未提交变更则保持 blocked，且不 reset/clean/stash；全部工作区变干净后自动 requeue 回 preflight，继续同一任务）。没有活 Worker/Agent 的既有普通失败任务进入新的有限恢复周期；`paused` 任务从不被调度、不占项目队列。daemon 每周期做幂等的终态历史维护：热库只保留最近 20 条 completed/cancelled（跨项目合计），更老的先原子归档到 `logs/tasks/<task_id>/`（版本化 manifest + 行快照 + 受保护任务材料，排除凭据、report token 与 socket），再从事务中移除热库行并回收任务目录；`logs/tasks/index.jsonl` 维护可重建的最小索引支持归档分页、按 task_id 与原幂等键查找；seq 用持久单调计数，归档/删空热库不复用。`daemon stop` 只停止调度：运行中的 Worker 保留项目锁并完成当前轮次。
- **Worker**：每个活动任务一个独立进程，先取得项目/仓库文件锁再经 SQLite 比较更新领取任务（锁竞争时任务保持 queued 由 Daemon 重试），持有 Agent 进程组、任务 IPC（本地 socket 与轮次 token），经同一 Core 事务写执行端 SQLite。仓库锁键为该仓库 `git rev-parse --git-common-dir` 的绝对路径（相对结果相对仓库目录解析，不依赖 Worker 进程 cwd），因此独立仓库互不阻塞，同一仓库的主工作区与 linked worktree 共用一把锁；锁文件随工作区存放在该 git 公共目录的 `snow-agent/locks/` 下（项目锁放在所属仓库的同一位置，键仍为 project_key），所以任意两个配置目录（不同 `SNOW_AGENT_CONFIG_DIR`，如发布版与源码运行）的 daemon 对同一仓库争抢同一文件，任一时刻只有一个 Worker 在该仓库运行；非 git 工作区或仓库 git 目录不可写时，退回机器级位置 `~/.snow-agent-locks/`（按解析后路径哈希命名，`SNOW_AGENT_MACHINE_LOCK_DIR` 可覆盖位置）；锁位与退路都不可用时取锁失败（Worker 进入有限重试），不会只凭下文的旧版锁位放行。互斥以两侧解析出同一锁位为前提：一侧的 git 不可用而另一侧可用时，项目锁会分别落在退路位置与 git 公共目录，只靠项目锁的 free 任务此时不互斥（coding 任务离了 git 本就无法执行）。锁的定位、加锁与持有者探测统一在 `core/task_locks.py`。持有者在取得锁后把身份（配置目录、daemon pid、任务 id）写入锁文件。竞争失败的 Worker 读取对方身份：来自另一配置目录时，在仍由 Snow 调度（queued，或即将被自己重新入队）的任务上记录被抢占的锁，不消耗重试预算，领取成功即清除；期间已被暂停或取消的任务不被改写。任务视图（`task list` / `task show`）读取这条记录时实时探测该锁，只在它仍被另一配置目录持有时给出 `workspace_occupied`（工作区、锁文件与持有方），`next_steps` 说明任务会自动开始、无需处理，`error` 保持为空；`daemon status` / `daemon start` 的 `occupied` 与 `delegate submit` 的 `workspace_occupied` 同样实时探测并指明占用者。本配置目录内部的排队阻塞仍由本地队列视图表达。升级兼容：没有工作区锁的旧版把锁放在各自配置目录的 `locks/` 下，新代码在取工作区锁之外照取本配置目录旧位置的锁，因此同一配置目录内尚未退出的旧版 Worker（或停止流程）与新代码仍互斥；另一配置目录上的旧版不认识工作区锁，跨配置目录串行要求两侧都是含工作区锁的版本。恢复时若存量任务记录里的 `common_dir` 仍是旧版相对 cwd 误解析的值（例如 `/.git`），Worker/上报核验会在 `git_dir` 未漂移时就地改写为正确绝对路径后再加锁。Worker 死亡后的处理走统一恢复决策表：依据持久记录判定 hold（worker 仍存活）、requeue（从核实阶段续接，含提交意图与 Git 实际提交的唯一匹配回收；部分仓库完成后继续提交阶段补齐上报）、blocked（需人工核实）或 pause（恢复预算已耗尽，转入 paused 等待人工 resume）。轮次结束后若任务进程组在写入停止核验窗口内仍存活，Worker 以 `agent_processes_alive` 阻塞并记录 `pgid`；进程组退出后由 Daemon 自动重审，已持久化的提交报告在 `finalize` 中幂等复用，不二次提交。
- **证据上报通道**。`TaskStore.socket_path` 通过 `core/task_socket.py` 推导地址。`<配置目录>/tasks/<task_id>/task.sock` 的绝对路径按文件系统编码小于 104 字节时原样使用，给 macOS 的路径终止符留出空间。达到该边界时，使用 `/tmp/snow-agent-<有效 UID>/<摘要>.sock`。摘要是对解析后的 `tasks` 目录与任务 ID 组成的路径计算的 SHA-256。这样不同配置目录互不占用，路径长度固定，已有队列和接管进程无需保存或查询地址映射。固定使用 `/tmp` 可避开同样很长或随进程变化的 `TMPDIR`，要求执行双方能访问同一临时目录。Worker 检查短路径目录是当前用户所有的 0700 实目录，socket 权限为 0600。
- **轮次与回收**。Worker 把绑定的地址原样写入 `SNOW_TASK_SOCKET`。新旧上报端都使用该值，地址失效时返回 `task_ipc_unreachable`，避免绕过轮次令牌校验。旧 Worker 只支持任务目录路径，长路径部署需要升级执行端。Worker 退出、停止任务及删除或归档任务目录时清理 socket。Daemon 确认 Worker 已死后在恢复前回收遗留端点，接管者持锁重绑同一地址时也可清除残留。路径仍超限时以 `ipc_socket_path_too_long` 直接暂停，不扣重试预算。
- **Loop**：Worker 等待 Agent 轮次结束或收到停止请求（pause/cancel/delete 共用）。轮次结束而无上报与真实失败一样计入**有限恢复周期**：每周期最多 3 次执行，失败后由 Task Store 以数据库延迟（5s、30s）排回队列，Worker 不持锁睡眠；第 3 次失败进入 `paused` 释放队列。漏报补报与异常重试共享该上限；确定性错误（基线漂移、提交核实歧义、连续快速凭据过期等）确认进程停止后直接 `paused`。分阶段推进或人工 `resume` 开启新预算。对于 ZCode 轮次中途因网关凭据过期（`1003 / Authorization Token已过期`）终止的情形，Worker 在持锁原地重新解析凭据并续接原会话（已持久化会话用 `--resume`，未取得会话标识时用 `--continue`）继续当前阶段（覆盖 preflight 既有改动提交、coding 实现与提交、free 轮次），不消耗执行失败重试预算；若新凭据起跑后连续快速以同类过期失败终止，则停止自动恢复并转入 `paused`（`credential_expired`）释放队列。停止流程：停止 Agent 进程组并核实写入结束，按冻结基线程序回滚本任务未提交变更（无法归属返回 `stop_rollback_unsafe` 并保留请求）。已有仓库合回交付分支时不释放队列：停止请求改为 `blocked`（`delivery_incomplete`），已合回的提交保留，其余仓库核验完成前后续任务继续等待。没有任何合回时按请求转入 paused/cancelled 或删除。
- **Router**：未实现。目标由调用方在 `delegate submit --agent` 显式选择；自动路由策略待确定。
- **Agent Adapter**：每个目标一个 Adapter 模块（probe 启动前探测、catalog 模型目录查询、start 新会话、resume 续接、轮次事件观察与受控停止；catalog 与选模校验的目录结论见 [docs/agent-provider-models/](agent-provider-models/README.md)），已交付 Snow / Codex / OpenCode / Claude Code / Antigravity / ZCode / Grok Build；注册表只登记已交付且通过接入验收的目标，业务完成判定留在 Core 工作流。各目标已验证的启动/续接/取消契约与探测门槛：

  | 目标 | 启动（新会话） | 续接 | 取消阶梯 | 探测门槛 |
  | --- | --- | --- | --- | --- |
  | `snow` | Worker 的 Python 解释器运行 `-m snow_agent agent run --cwd <项目> --json`，从标准输入读取提示词 | 显式 `--session ID`，待恢复请求直接续接，不重复发送任务 | SIGINT→SIGKILL | 本地默认模型配置和密钥可读 |
  | `codex` | `codex exec --json --dangerously-bypass-approvals-and-sandbox --skip-git-repo-check -C <项目> --add-dir <任务目录> -`，提示词走 stdin | `codex exec resume <session-id> --json --skip-git-repo-check -`（拒绝 `-C`/沙盒旗标，继承原会话策略） | SIGTERM→SIGKILL | `codex login status` 已登录 |
  | `opencode` | `opencode run --format json --auto`，提示词走 stdin | `run -s <session-id> --format json --auto` | SIGTERM→SIGKILL，随后经 `opencode api session.interrupt` 中断原生会话 | 有存储凭据（`--auto` 自动批准 ask，不依赖配置白名单） |
  | `claude-code` | `claude -p --output-format stream-json --verbose --permission-mode bypassPermissions`，提示词走 stdin | `-p --resume <session-id>`（沿用同一会话） | SIGTERM→SIGKILL | `claude auth status` loggedIn |
  | `antigravity` | `agy --dangerously-skip-permissions --output-format stream-json -p <提示词>`，提示词走 argv | `--conversation <id>` | SIGINT→SIGTERM→SIGKILL | `agy models` 有可用凭据 |
  | `zcode` | `node <zcode.cjs> --cwd <项目> --mode yolo --json --attach <方案快照> --prompt <提示词>`，提示词走 argv，方案快照经 `--attach` 注入（续接轮不重附） | `--resume <session-id>`（须完整 id）；中途凭据过期且未取得 session id 时用 `--continue` 续接当前目录最新会话 | SIGTERM→SIGKILL | `doctor` 可运行；`node` 运行时可用；`~/.zcode/v2/credentials.json` 存在；完整 macOS Desktop 的账号运行时可用；已登录并连接 Coding Plan；通过任务独立账号配置的最小 ping |
  | `cursor` / `grok` / `grok-build` | `grok --print --output-format stream-json --force --trust --always-approve --model <目录 id> --workspace <项目> <提示词>` | `--resume <session-id>` | SIGTERM→SIGKILL | 按 `grok`、`cursor-agent`、经指纹校验的 `agent` 查找，支持 `SNOW_GROK_AGENT_PATH` 和 `SNOW_CURSOR_AGENT_PATH`；接受登录态、`XAI_API_KEY`、`CURSOR_API_KEY` 或 CLI 报告正在使用 API key |

  Grok Build 的三个名字路由到一个 Adapter，任务保留原名。新会话给不重叠的任务目录传 `--add-dir`；在会话启动前明确拒绝该目录时去掉参数重试一次。续接恢复会话目录。启动与续接均通过 `--trust` 信任委派工作区。启动监督进程在原生会话开始前识别目录信任提示与错误，向 Worker 传递固定的 `workspace_trust_required` 诊断。日期版 Cursor 使用原有参数集，且支持续接时传 `--add-dir`。两个版本由版本横幅区分；横幅无法识别时沿用文件名或覆盖变量所指的版本，只有 PATH 上同名的 `agent` 必须给出可识别的指纹。

  Codex 启动与续接均传 `--skip-git-repo-check`（覆盖 `free` 流程的非 git 目录），且刻意不传 `--trust`，避免改写 `~/.codex/config.toml` 或在显式标记为 untrusted 的条目上直接失败。原生会话开始前若出现目录信任提示或未信任错误，Adapter 同样向 Worker 传递固定的 `workspace_trust_required` 诊断直接暂停。

  探测只报告目标的版本号，不拿版本号决定可用性：Snow 不维护已验证版本清单，参数面按 CLI 自身暴露的能力选择，目标升级后无需等待 Snow 更新基线。版本命令本身无法执行属于安装损坏，仍判为不可用。

  OpenCode 自 2.x 起把轮次放在后台 service 中执行，CLI 命令都是它的客户端。`run` 客户端收到 SIGTERM 后向 service 发出中断、确认后退出；客户端未经处理信号而死（如 SIGKILL 升级或被外部硬杀）时会话仍在后台运行，因此 Snow 停止任务时在进程组消失后对任务会话再调用一次 `opencode api session.interrupt`（幂等，2.x 之前的 CLI 没有该命令、轮次本就属于进程组，调用失败即忽略）。仍在调度中的任务（running / queued，例如客户端被硬杀后回到队列等待重试）即使没有进程组可发信号也做这一步；已暂停或阻塞且没有进程组在跑的任务不做：它的会话可能已被人工接管。对仍在运行的会话续接时，OpenCode 让新提示等当前轮次结束后再执行，不并发。后台 service 冷启动时首个命令可能阻塞约两分钟，OpenCode 的 service 依赖调用使用较长超时，读不到凭据时报 service 未就绪而不是误报未登录。

  各目标的实测依据、无人值守风险与凭据形态见 [外部 Agent 委派能力调研](agent-delegation-research/README.md)。

- **ZCode 供应商与模型**：执行端按 `delegation_model_policy.json` 使用实时权益。Start Plan 只在仍有合规可用授予时优先，顺序为 GLM-5.4、GLM-5.3-Flash，且该项必须出现在当期授予中。无合规授予、无权益、过期、额度耗尽或查询失败时，已登录且已连接的 Coding Plan 承接：个人套餐优先 GLM-5.4，否则 GLM-5.3-Flash；团队套餐去掉精确禁用的 GLM-5.3 后，用同一套餐的桌面模型，否则按目录顺序。只剩不合规型号时返回 `no_compliant_model`，不启动该型号。两种套餐都不可用或账号不可读时返回可恢复的 `agent_account_unavailable`。Start Plan 的授权模型只来自有效套餐上的 `model:` capabilities，并按生效目录做大小写无关归一；目录尚未收录的授予 ID 保留，显示名不增加模型。`known_models` 只是版本目录候选。目录按数据根、平台、Desktop 版本和端点读取 `~/.zcode/v2/runtime/provider/<platform>/<version>/endpoint-<hash>/zcode-builtin.json`；该文件缺失或无效时回退安装包目录并标注来源，同一 revision 内容冲突时采用安装包。`ZCODE_BUILTIN_PROVIDER_CONFIG_FILE` 优先于自动定位。`delegate models --agent zcode` 复用同一只读路径（不创建会话、不发送模型请求、不写任务配置）。缺失登录或 `doctor` 无法运行时给出具体诊断。目录查询、任务准备和原生启动使用同一份解析结果：显式覆盖优先，否则在生效目录通过校验时用生效目录，否则回退安装包。`--model` 由执行端按当前套餐、实时权益和委派策略校验，不可用或不合规则在模型请求前失败且不改选；省略时按自动规则选模。首次成功的套餐、模型和思考强度在各轮、续接和重试中保持不变，失效时报告阻塞原因。原生 CLI 的 standalone 账号适配仅处理 Individual Coding Plan，且对 z.ai 域名的 api-key 供应商强制客户端签名（只接受项目令牌类凭据），Snow 通过桌面包导出的凭据服务和项目令牌客户端取得请求材料：读取账号材料对齐 Desktop 4.0.0 语义（`bigmodel` 账号族优先使用 `oauth:linked_bigmodel` 中的 `accessToken` 与 `customerId`，兼容 `zai_cn` / 跨账号族关联登录）；当缓存的 BigModel 业务令牌过期被上游拒绝（如 `401 / 登录状态已过期`）或尚未关联时，以长期 `zcodejwttoken` 自动调用 `/api/v1/oauth/profile` 续签新令牌，校对 `user_id` 一致后按乐观锁（`oauth:active_provider` + `oauth:session_revision`）尽力回写 `oauth:linked_bigmodel` 并重试换取项目令牌，覆盖 Start Plan 签名与 Coding Plan 请求；账号 JWT 作为 `Authorization` 头承载网关鉴权，项目令牌写入 `access.apiKey` 满足签名握手，注入仅包含本任务所选供应商与模型的独立配置；不让原生默认模型回退到个人供应商，无头轮次注入 Desktop 包版本号满足网关官方客户端校验。任务选模元数据保存在 `zcode-model.json`，通过 `task show.model_selection` 与 `task list` 卡片展示，后续轮次固定仍合规的选择；该选择被策略拒绝或目录中已不存在时失败，不回退到禁用型号或原生默认。Cursor 使用同一策略文件：未指定模型时也启动明确的允许标准档，并把该选择写入 `model-selection.json`。请求凭据在每轮刷新并写入私有临时配置，结束/取消后清理，崩溃残留在下一次启动同任务时清理；每轮把解析到的非敏感凭据到期时间（`credential_expires_at`）记录在 `attempts` 表中供诊断（不保存密钥或令牌本身）。轮次中途因网关凭据过期（`1003 / Authorization Token已过期`）退出时，Worker 立即重新解析新凭据并以 `--resume <session-id>`（已持久化会话）或 `--continue`（未产生信封时续接当前目录最新会话）原地续跑，创建 `credential_recovery` 轮次与 `credential_expired_recovery` 步骤记录，不消耗执行失败重试预算；跨越多次 token 寿命的长任务可持续完成，但新凭据起跑后连续快速同类失败会收敛为 `paused`（`credential_expired`）并附人工处理指引。共享默认配置不变。当前平台依赖完整 macOS Desktop 安装；具体账号、目录及单任务覆盖证据见 [ZCode 选模调研](agent-delegation-research/model-selection.md)。

- **内置 Snow 的文件清单**来自 Worker 会话按工具执行窗口归因的逐轮改动（Write / Edit 直接记账，Bash 与子进程的改动只计调用执行期间的净差，转后台的命令延续到进程组退出，子 Agent 汇入自己观察到的改动，窗口之外其他进程的改动不计入）。扫描范围与上限见 [CLI 使用指南](cli-usage.md#agent-run前台执行普通任务与-goal-闭环)。委派任务的提交与交付核验仍以 Git 工作区和提交记录为准。
- **轮次观察的事件形态兼容**：Codex 以 `turn.completed`/`turn.failed` 事件标记轮次结束；OpenCode / Claude Code / Antigravity / Grok Build 的事件流没有该信号，进程退出码即终态（Grok Build 从 `system/init` 和 `result` 提取 `session_id`）；Snow 在轮次结束时解析单个 JSON 结果，成功或保存限额请求时记录会话 ID。后续轮次使用该 ID，保留同一会话的模型和历史。zcode 的 stdout 是轮次结束时打印的单个 JSON 信封（无逐事件流），会话 ID 在轮次结束时才可知，被取消或中途异常退出的轮次不产生信封。Worker 观察循环统一处理：轮询期间持续持久化会话 ID 并持续读取轮次事件，进程退出后补写会话并排空尾部事件再判定；若收到目录信任阻塞，Worker 核实进程组停止后直接暂停，跳过补报与失败重试。其余轮次退出码非 0（或 Codex `turn.failed`）先判定是否为可恢复的凭据过期（zcode 网关 `1003 / Authorization Token已过期` 原地续跑、不计入失败预算），其余按 `agent_failed` 计入有限重试预算。`coding` 下退出码 0 不证明业务成功，仍按上报与 Git 状态判定。`free` 在提示词末尾注入上报说明；`task report --stage done --summary` 被接受后立即结项并释放队列，进程成功退出且尚未上报时同样结项，不进入提交阶段。运行中停止与 Worker 崩溃后的收养共用同一 `stop_sequence` 阶梯；轮次可能在进程组之外继续的目标，在 Snow 停掉在跑的轮次后再中断其原生会话（见 Agent Adapter 的 OpenCode 说明）；信封型目标在返回信封前因普通失败退出，或会话句柄随崩溃 Worker 的 stdout 管道丢失时，恢复从不可变方案开新会话继续实现，提交阶段建立只补报剩余提交消息的新会话。

Daemon 与 Worker 是独立进程；Loop 内嵌于 Worker，Adapter 接口与业务完成核验分离，CLI/MCP/Snow 内置 Agent 复用同一 Core。任务状态、轮次、回报、自测结论、提交意图与会话引用持久化在执行端 SQLite；日志不得包含凭据、令牌或用户消息正文。

## 设计重点

- **任务生命周期**：明确提交、运行、完成、失败和取消等状态，以及异常退出后的可观察结果。
- **结果回收**：区分执行状态、结果和验收结论；调用方离开后仍应能查询已保存的结果。
- **长任务**：等待操作应有界，等待结束不意味着任务终止；进度通知不应被当作所有客户端都能延长调用时限的保证。
- **工作区与权限**：并行修改同一项目时需要考虑隔离和冲突；执行应遵循目标 Agent 的权限机制。
- **会话与交接**：新建执行会话和接入已有会话是不同能力；完成通知也不等于自动恢复发起方的推理。

## 待验证和确定

- Codex 已用当前英文提示词与 CLI 上报契约完成真实产品的单任务与无变更闭环验收，包括按当前代码调整方案实施细节、同步测试与文档、自测上报及同会话提交。六个外部目标的单任务、同项目串行、漏报补报、无变更、查询/取消、崩溃恢复及当轮修正报告，通过脚本化替身驱动真实 daemon/Worker/SQLite/IPC 验证。Grok Build 2.0.13 已通过真实无头写文件与同会话续接，完整 coding 闭环由假 CLI 矩阵覆盖；OpenCode 2.5.1 已通过真实的启动、续接、`#variant` 生效、取消与会话中断，完整 coding 闭环同样由假 CLI 矩阵覆盖；各 Adapter 的原生调用实测见 [外部 Agent 委派能力调研](agent-delegation-research/README.md)。跨设备 HTTP 配对转发已经过本机回环双部署（真实监听、真实配对确认、真实委派闭环）与 CLI 双设备端到端验收；跨网络（非同一局域网）场景未验收。
- 目标 CLI 改变启动参数或事件形态后的适配，以及其他产品目标的接入验收。
- 能否向桌面应用已有会话派活并接收结果；不能假设 CLI 与桌面端共享会话。
- 崩溃恢复决策表（Worker/Agent 崩溃、漏报轮次、提交意图与 Git 实际提交的匹配回收）已实现并经单元与闭环测试验证；真实长时间运行与重叠工作区的恢复、互斥仍需实际验收。
- 后续 Router 如何选择目标，漏报补报之外的自主循环由谁驱动，以及完成后如何主动通知或恢复发起方。
- 后续 MCP 与新增 Adapter 对现有 Core 契约的复用与验收。

## 委派代码边界

任务投影和 live/archive 分页由 `core/task_queries.py` 负责，`core/delegation.py` 负责提交、恢复决策和重试状态。停止流程在 `core/task_stop.py` 中按锁、进程身份、停止验证、Git 回滚和状态结算的顺序处理。Worker 持锁并控制阶段顺序：`runtime/worker.py` 是阶段机本体，`runtime/worker_pending.py` 承载 preflight 把工作区既有未提交改动交给 Agent 提交的待提交轮次，`runtime/worker_signals.py` 是阶段抛出的停止 / 阻塞信号，`runtime/worker_process.py` 封装文件锁与接管进程组的观察。中断提交的意图匹配由 `core/task_git.py` 提供，IPC 和恢复共用同一校验。

`core/task_schema.py` 管理 SQLite 定义、版本校验、备份和连续迁移；`TaskStore` 持有连接与业务事务，队列领取、幂等键和序列计数仍在各自的同一事务内更新。
