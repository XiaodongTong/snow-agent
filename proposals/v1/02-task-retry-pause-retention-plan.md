# 任务有限重试、暂停恢复与历史归档实施方案

## 1. 代码事实与复现结论

- `src/snow_agent/core/task_store.py` 的 `TASK_STATES` 没有 `paused`；`ACTIVE_STATES`、`project_active_tasks()`、`claim_task()` 都把 `blocked/unknown` 纳入项目 FIFO 占位。前序任务只要停在这些状态，后续同项目任务就永远不能领取。
- `src/snow_agent/runtime/worker.py` 在 Agent 非零退出、启动异常及普通异常时直接调用 `set_blocked()`。现有 `MAX_MISSING_REPORTS=2` 只限制成功退出后的漏报续接，不重试登录、网络或启动失败。
- `src/snow_agent/runtime/daemon.py::_recover_dead_workers()` 只自动复查 `agent_processes_alive` 和 `worktree_not_clean` 两类 blocked。恢复网络或登录不会触发 `agent_failed` 的自动恢复。
- `src/snow_agent/core/delegation.py::verify_task()` 在 implement 阶段没有有效报告也没有 `session_id` 时返回 `no_session_to_resume`。首次启动失败的任务因此无法人工恢复。ZCode 直到轮次末尾才返回会话 ID，不能假设失败轮次一定存在可续接 ID。
- `cancel_task()` 只直接取消 queued；blocked/unknown 只写 `cancel_requested=1`，没有 Worker 消费时不会真正取消，也不释放队列。completed/cancelled 当前拒绝取消，running 当前支持停止进程，这些契约需要按本需求调整。
- `TaskStore.list_tasks()` 全量加载、按 `seq` 正序返回；CLI、services 和 HTTP RPC 没有分页。没有任务删除和历史归档。`seq` 目前取热库 `MAX(seq)+1`，引入删除后必须避免历史序号复用。
- 在独立临时 SQLite 库中复现：implement/agent_failed 且无 session 的任务经过 daemon 恢复仍为 blocked；resume 核实返回 no_session_to_resume；取消后仍为 blocked；前后两次后续任务 claim 均失败。创建 22 条 completed 后热库仍完整保留，列表无界。

## 2. 目标与确定的产品口径

1. 每个恢复周期最多尝试 **3 次，含首次执行，即最多自动重试 2 次**。持续失败后任务变成 `paused`，释放项目执行顺序，让后面的任务独立尝试。
2. `paused` 不自动重启；用户用 `snow-agent task resume TASK_ID` 主动恢复。恢复登录、网络后，无 session 的任务也有可执行的恢复路径。
3. **running 不允许取消或删除，其余状态均支持取消和删除**。取消、删除不依赖 daemon 存活，不回滚用户文件或既有提交。
4. 列表默认分页，默认每页 10 条，最多每页 20 条；历史与待处理任务都通过分页查看。
5. 按用户确认的口径，**每个执行端的整个任务库最多保留 20 条 completed/cancelled 历史**，跨项目合计。queued/running/paused 及尚未完成核实的 blocked/unknown 不计入历史上限，保留在热库。超出的最老历史先可靠归档到执行端 `logs`，再移出热库；20 条不是全部任务的总数上限。
6. 本机和已配对设备具有相同任务操作语义；命令帮助、JSON 结果和错误恢复指引同步交付。

## 3. 状态机、重试与调度

### 3.1 状态和队列权

| 状态 | 语义与调度行为 |
| --- | --- |
| queued | 等待执行；重试期间仍是 queued，用持久化 `not_before` 表达下次尝试时间 |
| running | Worker 或尚存活的本任务 Agent 正在执行，保持项目/仓库互斥 |
| paused | 自动尝试预算耗尽或遇到需要人工处理的问题，进程已停止，不占项目 FIFO |
| blocked / unknown | 兼容既有任务及尚不能确认写入已停止的恢复状态；不能成为普通失败的永久落点 |
| completed / cancelled | 不再调度，进入历史保留和归档范围 |

普通登录、网络、Agent 退出和启动异常统一进入有限恢复流程，不再直接永久 blocked。后台核实发现安全上不能继续的任务，在确认进程已停止后进入 paused；不得仅靠改一个状态就放行仍在写入的 Agent。

只用一套“是否持有队列执行权”的规则驱动 `claim_task()`、daemon 选择、`blocking_task()`、`queue_position()` 和 JSON 指引，避免 SQL 与 Python 判定分叉。paused 的 `queue_position`、`blocked_by` 为 null。

### 3.2 尝试预算

- 第 1 次失败后延迟 5 秒再试，第 2 次失败后延迟 30 秒再试，第 3 次失败后 paused。延迟通过数据库时间表达，不让 Worker 持锁睡眠。退避中的 queued 仍保持当前项目队首；达到上限后让出。
- 在失败被确认、进程停止后，原子记录本次失败、预算、下次执行时间或 paused 状态。数据库持久化预算与恢复周期，daemon 重启、Worker 重启、重复 tick 都不得清零或重复扣减。
- preflight 失败、尚未创建 attempt 的 Adapter 启动失败也计数，不能只统计 attempts 行数。锁竞争和收养仍存活的同一轮不算新的失败执行。
- 分阶段成功推进可开启新的阶段预算；同阶段重启 Worker、重复核实、变换错误码不能开启新预算。人工 resume 成功才开启该阶段的新恢复周期，并保留旧周期事实。
- 现有漏报自动续接仍最多 2 次；漏报轮属于同一阶段恢复周期，和异常重试共享最多 3 次执行的上限，不能形成两层相乘的重试。阶段截止时间在自动恢复中不无限延长；人工 resume 可以创建新的阶段时间窗口。
- 外部 CLI/SDK 自有的网络重试不计为 Snow 新轮次；Snow 的每次调用仍受现有阶段截止时间约束。
- 登录不可用、网络失败、`agent_failed`、启动异常、漏报、阶段超时可以重试。Git 基线/分支漂移、计划快照不一致、提交核实歧义等不能通过重新执行解决的问题，确认进程停止后直接 paused 并给出具体修复指引。未知内部错误最多走有限预算，保留错误类型，不无限循环。
- `worktree_not_clean` 按本次有限尝试处理；预算耗尽后不因工作区后来变干净而自动重启 paused。后续任务仍独立检查工作区，不能自动 stash/reset/clean 以强行推进。
- `free` 与 `code-change` 都支持有限尝试；重试必须确认旧轮次已结束，不能因观察通道故障并发启动两轮。free 的外部业务动作没有通用“恰好一次”保证，保留每轮执行事实，成功退出且已经持久化完成的轮次不能因恢复重复执行。

### 3.3 既有任务与活进程

daemon 启动及周期恢复要覆盖既有 blocked/unknown，而非只检查两种原因。没有活 Worker/Agent 的既有普通失败任务进入新有限恢复周期；需要人工核实的错误进入 paused。旧 `cancel_requested` 优先收尾为 cancelled，不继续业务执行。

对于仍活着的 Worker/Agent 或不能确认已停止的进程组，继续观察或收养，并保留项目/仓库互斥；不能 paused 后让下一任务写同一仓库。状态及 next_steps 要解释真实占用；核实停止后才能让出队列。复用进程启动时间校验，不能把被复用的 PID 当作原进程。跨设备请求超时只是调用方通信失败，不得擅自改变执行端任务状态。

## 4. 主动恢复

`snow-agent task resume TASK_ID [--host HOST] [--json]` 支持 paused 和既有 blocked/unknown；queued/running/completed/cancelled 拒绝恢复，cancelled 不再因 `worktree_not_clean` 例外复活。

1. 先核实活进程、输入快照、冻结仓库、已有上报和受控提交记录。
2. 有会话 ID 则优先续接同一原生会话；已有有效 implemented/committed 报告或已落地的提交则跳过已完成部分，不能重做或重复提交。
3. **没有会话 ID不能成为永久死路**：preflight 可以重试；implement 尚未形成有效报告且旧进程已确认停止时，从不可变方案、当前阶段及已有执行事实构造新会话继续实现。保留已冻结 Git 基线，不把已有改动当成需要清掉的新任务，也不无条件回到干净工作区 preflight。
4. commit 阶段无会话时先检查报告、commit intent 和实际 Git；可核实则继续未完成部分，确需 Agent 时建立只执行剩余提交报告的新会话。匹配不唯一或基线已漂移则保持 paused，报告具体原因；禁止猜测已有提交或把别的任务修改混入本任务。
5. paused 期间后续任务可能修改项目，恢复必须再次检查基线、分支、已接受快照；不兼容时返回 `resume_not_ready`，保留 paused 及预算，提示用户处理。
6. 只有核实通过后才原子清理旧阻塞标记、重置当前阶段预算、更新截止时间并回到 queued。恢复失败不消耗新预算，不把任务改成半恢复状态。
7. 人工恢复排到该项目**当前队尾**，不抢占 running，也不倒插正在等待的任务。保留原 task_id 和不可变历史 seq；增加独立入队顺序或等效持久化机制，三处队列判定一致。重复 resume 不能再追加队列或重置预算。

## 5. 取消与删除

### 5.1 取消

`snow-agent task cancel TASK_ID [--host HOST] [--json]`：

- running 返回结构化 `task_running`，不给它写取消意图，不发停止信号。
- queued/paused/blocked/unknown 在没有本任务活进程时，命令自身原子转为 cancelled，清除调度/重试意图并释放 FIFO；不等待 Worker，也不要求工作区干净。
- completed 也接受取消并转 cancelled，保留原完成事实、报告、提交记录，在操作步骤中记录 previous_state=completed；这项操作不撤销已产生的结果或 Git 提交。cancelled 再次取消幂等成功。
- 残留未提交变更作为结果提示保留，不再把“取消已成功但工作区脏”改回 blocked；不读取用户消息正文到通用日志。
- 对状态滞后、实际仍有本任务进程运行的记录先核实执行事实，按实际 running 拒绝变更；不能删除或取消一个仍在写入的任务。已死 Worker 的 PID 不得导致永久拒绝。

### 5.2 删除

新增 `snow-agent task delete TASK_ID [--host HOST] [--json]`：

- running 返回 `task_running`；其余状态均允许删除，包括 queued/paused/blocked/unknown/completed/cancelled。
- 删除意味着从任务记录中移除并停止未来调度，删除其从表和专属任务数据；不删除项目工作区，不回滚提交，不删除 Agent 自身的原生会话库。
- 已自动归档的记录也可按 ID 删除其归档和索引。删除不是把任务藏到另一个列表；不得在另一份归档中继续保留该任务完整记录。
- 队列 claim、resume、cancel、delete、archive 必须有互斥和条件更新。若 queued 已被 claim，删除/取消不能继续返回成功；若删除赢得竞争，稍后才启动的 Worker 要正常发现任务不存在并退出，不创建新文件、不写回孤儿记录。
- 文件系统清理失败要返回可重试的结构化结果；先保证任务不会再调度，再完成幂等清理。重复删除返回成功且 `deleted=false`，方便 HTTP 丢响应重试。
- 原提交幂等键不能因删除变成“再次执行”的入口。可以保留不含正文、证据和凭据的最小删除标记与请求指纹；同键重提明确返回 `task_deleted`，换新键才是新任务。

## 6. 分页契约

`snow-agent task list [--host HOST] [--cwd PATH] [--limit N] [--cursor CURSOR] [--archived] [--json]`：

- 默认 `limit=10`，范围 1..20；非法数值返回结构化参数错误。默认仅列热库；`--archived` 列归档。两种列表都支持 cwd 过滤，均在执行端查询。
- 默认按不可变历史 seq 倒序，最新任务在前；不以会被 resume 更新的入队顺序分页。首屏确定最大 seq 快照，后续 cursor 携带快照上界、末尾 seq 和筛选条件，不暴露路径正文或凭据。
- 使用 SQL keyset 分页，至多查询 `limit+1` 行；不能先全量加载再 Python 切片。归档列表也使用有索引的有界查询，不能每页扫描全部归档文件。
- JSON 保留 `tasks`，增加 `pagination: {limit, has_more, next_cursor}`。文本输出当前页并给出完整下一页命令，续页保留 host/cwd/archived 条件；空页不误报“系统没有任务”。无下一页时 next_cursor 为 null。
- cursor 必须校验结构、长度、版本与筛选条件；错误返回 `invalid_cursor`。同一遍历中新提交不挤入后续页；删除和归档可能让热库遍历少看到已移出的记录，但不能重复条目、死循环或跳过仍在当前数据集的后续记录。
- `services`、local dispatch、HTTP RPC 全程透传分页对象，不能在中间丢弃 metadata；paired 白名单增加 delete，归档 list/show 仍属任务操作，不增加任意文件访问能力。
- daemon 内部调度/恢复和状态统计不应误用“默认第一页”；使用专门查询。daemon status 用 SQL 聚合全热库，含 paused 与历史数量；列表不能按行反复扫描整个项目导致随历史增长退化。

## 7. 历史保留与归档

### 7.1 归档范围与内容

- 自动保留执行端最近 20 条终态任务，按进入 completed/cancelled 的时间及稳定 seq 作同时间排序；再次取消 cancelled 不刷新时间、不能阻止老任务归档。
- 新任务结束、取消后以及 daemon 启动/周期维护时触发幂等检查。已有超过 20 条历史也按同规则归档，待处理记录不受影响。
- 路径采用 `<config_dir>/logs/tasks/<task_id>/`；权限沿用私有任务目录（目录 0700、文件 0600）。归档包含版本化 manifest、完整任务/attempts/reports/repos/steps/requests 快照，以及恢复查看所需的证据和产品文件；保存稳定的归档相对路径，不能留下指向已删热目录的 evidence/input 引用。
- 日志归档只保留查看任务所需的材料。方案正文作为受保护的专用 input 快照保存，不展开到通用运行日志；凭据、report token、临时账号配置、socket 不得归档，原有日志有敏感材料时要脱敏。保留用于判断幂等请求的最小指纹，不把认证材料当历史。
- 将该任务从热库 tasks、attempts、reports、repos、steps、requests 移除，同时回收热目录；不能只删 tasks 留下无限增长的从表、孤儿目录或 worker 日志。与本任务独占文件对应的日志应随归档迁移；共享 daemon 日志不混入单任务包。
- `task show TASK_ID` 优先热库，找不到再查归档，结果有 `archived=true` 和有效归档位置；归档终态不能 resume。`task cancel` 对归档任务遵循相同规则，在归档侧原子更新取消事实，不重新塞入热库。`task delete` 清除归档材料。
- 历史归档不自动过期清空；本次限制的是热任务库和默认列表，不承诺整个 logs 磁盘永远小于某个容量。

### 7.2 一致性与幂等

- 归档、删除和提交请求需要可恢复的持久化操作状态与互斥。先写同文件系统暂存目录，校验 manifest 与文件完整性、flush 后原子发布；归档可靠落盘且条件复查仍为终态后，才事务移除热库。失败时原数据仍可读，重启可幂等继续。
- 文件发布与 SQLite 删除不属于同一事务，要覆盖“归档已发布但热行尚在”“热行已移除但热目录尚在”等中断点。热/冷重复期间 show 只选一个有效版本；维护不能误清未完成的归档。
- logs 下维护可重建的最小有界查询索引，支持归档分页、按 task_id 和原幂等键查找；全量正文/明细保存在归档文件中，不搬到另一张无限增长的热 tasks 表。索引和实际归档的更新顺序必须允许崩溃恢复。
- 原 idempotency-key 重提已归档任务，仍返回原任务结果，不能新建执行；同键不同指纹仍冲突。删除标记与归档索引区分。
- 历史 seq 和入队顺序使用持久单调计数；删空热库、归档全部旧记录后仍不复用 seq。首次初始化计数要同时考虑现有热库及归档最大值，分配在事务中完成。

## 8. 数据兼容与落地顺序

现有 schema_version=1，状态是 TEXT，未加状态 CHECK；优先采用增量字段/小型辅助表支持恢复周期、计数、队列顺序、终态时间及归档操作。不要删除、重命名或改型现有字段；既有报告、session、Git 基线继续可读。历史终态时间缺失时以现有 updated_at 作为一次性的兼容排序依据，不能因每次维护重新变新。

确需提升 schema 时，提供明确的 v1→新版本事务迁移，迁移前备份 SQLite 的一致快照；在执行任何新 DDL 或数据写入前检查版本。旧版本遇到新 schema 必须拒绝读写，不能一边旧调度规则、一边新 paused/归档规则运行。使用现有 daemon/worker 生命周期边界协调升级，不能停掉调度后假设旧 Worker 已退出。开发测试只用隔离配置库，不在实现过程中直接迁移、清理或归档用户真实任务库；产品正常升级后的自动归档按本方案运行。

建议按以下依赖顺序完成，每步保持可验证：

1. Store 状态、单调顺序、迁移、条件更新与内部查询；建立统一队列规则。
2. Worker 失败收敛、预算、延迟重试、daemon 兼容恢复、无 session 恢复。
3. cancel/delete 原子操作及文件清理；归档协议、保留维护与幂等索引。
4. 分页查询及 services/CLI/RPC/帮助同源契约；文本和 JSON 的恢复操作指引。
5. 更新现行文档与冲突测试，完成隔离回归；交付修改文件、测试结果和剩余限制。

## 9. 验收与测试设施

复用现有真实 daemon + Worker + SQLite + IPC + 脚本化 Agent 的隔离 harness；不以用户真实账号和网络故障作为自动测试前提，不对真实用户任务执行 cancel/delete/迁移。通过注入时间/短测试退避验证时序，不在生产添加功能开关。

必须覆盖：

1. 首次失败、第二次失败后第三次成功；三次都失败进入 paused。daemon 在退避中重启仍保持次数和下一次时间，不超预算。preflight/Adapter 在 attempt 创建前失败也有限退出。
2. 同项目 A 连续失败后 paused，B 开始尝试；B 也失败则 paused，C 继续；另一项目不受阻。paused 不占位，但存活的 Agent/重叠仓库始终互斥。
3. 模拟登录失败且从未产生 session；恢复可用后人工 resume 能完成。已有 session 用 resume；有效报告和已提交仓库不重做；commit 歧义与基线漂移明确暂停。六 Adapter 使用共同契约，至少覆盖 Antigravity 早失败与 ZCode 末尾才有 session 的形态。
4. 漏报与异常交替仍不突破阶段预算；free 不进入提交或改动用户默认配置，已持久化成功轮次不因恢复重跑。
5. 状态矩阵：所有非 running 状态 cancel/delete 成功，cancelled 取消幂等，completed 取消保留既有结果；running 两操作拒绝且 Agent 不被停止。blocked 无 Worker、daemon 停止及脏工作区也可取消/删除。对活子进程、复用 PID、并发 claim/resume/delete 做竞争验收。
6. 用超过一页的热任务与归档覆盖默认 limit、上限、非法 cursor/cwd/filter 组合、空页、稳定排序、翻页期间新提交/删除/归档、文本下一页指引和 HTTP 全链路 metadata；daemon 统计、调度不受默认分页截断。
7. 19/20/21 条历史边界、多项目共用上限、大量待处理任务不归档；最老终态先归档。归档后 show/分页/cancel/delete 正确；原幂等键不重复执行，删空热库后 seq 不复用。
8. 归档写失败、空间不足、文件发布前后进程崩溃、DB 删除前后中断、重复维护、删除清理失败恢复；数据始终至少有一份完整可读，不留永久孤儿。归档不带临时账号配置、明文令牌或 IPC socket。
9. v1 数据库迁移、新库初始化、重复初始化、未来版本拒绝、旧代码拒绝新 schema；旧 blocked 的恢复及历史报告读取保持可用。

已发现需要更新的冲突基线：`tests/test_task_units.py::test_claim_respects_project_fifo`、取消/恢复状态断言；`tests/test_delegation_loop*.py` 与 `tests/test_delegation_recovery.py` 中“失败立即永久 blocked”“running 可以取消”“取消后脏工作区 blocked”“worktree_not_clean 自动无限恢复”“cancelled 特例可恢复”等断言。逐项按新契约重写并保留实质覆盖，不能删除用例换取通过。同步调整 `tests/conftest.py` 的脚本化失败/恢复设施及等待状态逻辑。

验证范围至少包括 task units/report、六目标 delegation loop、delegation recovery、transport RPC、pairing server/e2e、help-driven、result protocol、no-secret-leak；先运行受影响组，再运行完整离线测试与 Ruff。若遇现有无关失败，记录证据并区分本次引入的问题，不擅自削弱断言。

现行契约应同步到 `docs/cli-usage.md`、`docs/cli-command-architecture.md`、`docs/design.md`、`docs/testing.md`、必要的 `README.md`/`AGENTS.md` 当前状态段落，以及 `src/snow_agent/core/capabilities.py` 和发现用 Skill 中实际受影响的帮助。直接替换被本需求取代的规则，不保留删除经过或旧行为介绍；README/AGENTS 不链接本方案。

**同步审视测试与文档 harness**：调研当前测试 harness 和文档 harness 是否包含会维持、校验或重新生成与本次需求相违背内容的规则、断言或基线；如有冲突，方案必须把相应调整纳入需求和验收范围，不能只要求修改业务实现。未发现冲突时不虚构额外工作，且仍遵守本方案不预设具体文件和改法的边界。

## 10. 本次委派执行要求

执行项目为 `/Users/russell/workingspace/snow-agent`，目标 Agent 为 ZCode。使用 Snow 的 `free` 工作流实施并自测，不执行 git commit/push、发版或操作真实用户任务库。原因是项目当前已有并行开发留下的未提交修改；开始实施时重新核查代码与 Git 状态，保留既有修改，只完成本方案覆盖的工作，不能以要求干净工作区为由停住。

本次没有授权额外改变持久化字段的含义、删除/改名字段或大批量重写用户数据；所需新增结构和按上述口径归档由实现及迁移测试覆盖。完成后在最终输出中列出实现结果、实际运行的测试和失败原因；方案原文保持不变。
