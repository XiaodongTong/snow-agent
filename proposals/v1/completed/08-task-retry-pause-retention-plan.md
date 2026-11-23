# 任务有限重试、暂停恢复与历史归档实施方案

## 1. 代码事实与复现结论

- `src/snow_agent/core/task_store.py` 的 `TASK_STATES` 没有 `paused`；`ACTIVE_STATES`、`project_active_tasks()`、`claim_task()` 都把 `blocked/unknown` 纳入项目 FIFO 占位。前序任务只要停在这些状态，后续同项目任务就永远不能领取。
- `src/snow_agent/runtime/worker.py` 在 Agent 非零退出、启动异常及普通异常时直接调用 `set_blocked()`。现有 `MAX_MISSING_REPORTS=2` 只限制成功退出后的漏报续接，不重试登录、网络或启动失败。
- `src/snow_agent/runtime/daemon.py::_recover_dead_workers()` 只自动复查 `agent_processes_alive` 和 `worktree_not_clean` 两类 blocked。恢复网络或登录不会触发 `agent_failed` 的自动恢复。
- `src/snow_agent/core/delegation.py::verify_task()` 在 implement 阶段没有有效报告也没有 `session_id` 时返回 `no_session_to_resume`。首次启动失败的任务因此无法人工恢复。ZCode 直到轮次末尾才返回会话 ID，不能假设失败轮次一定存在可续接 ID。
- `cancel_task()` 直接取消 queued。running 由 Worker 停止进程，残留变更会使任务进入 blocked。没有 Worker 的 blocked/unknown 只留下取消请求，无法完成取消或释放队列。当前没有主动暂停命令。
- `TaskStore.list_tasks()` 全量加载、按 `seq` 正序返回；CLI、services 和 HTTP RPC 没有分页。没有任务删除和历史归档。`seq` 目前取热库 `MAX(seq)+1`，引入删除后必须避免历史序号复用。
- 在独立临时 SQLite 库中复现：implement/agent_failed 且无 session 的任务经过 daemon 恢复仍为 blocked；resume 核实返回 no_session_to_resume；取消后仍为 blocked；前后两次后续任务 claim 均失败。创建 22 条 completed 后热库仍完整保留，列表无界。

## 2. 目标与确定的产品口径

1. 每个恢复周期最多尝试 **3 次，含首次执行，即最多自动重试 2 次**。持续失败后任务变成 `paused`，释放项目执行顺序，让后面的任务独立尝试。
2. `paused` 不自动重启；用户用 `snow-agent task resume TASK_ID` 主动恢复。恢复登录、网络后，无 session 的任务也有可执行的恢复路径。
3. **运行中的任务支持暂停、取消和删除**。先停止本任务及其工具进程并核实写入已结束。有本任务产生的未完成文件变更时，由程序回滚这些变更，保留其他改动和已完成提交。没有任务变更时直接完成操作。操作由执行端处理，daemon 停止调度时仍可受理和完成。
4. 列表默认分页，默认每页 10 条，最多每页 20 条；历史与待处理任务都通过分页查看。
5. **每个执行端的整个任务库最多保留 20 条 completed/cancelled 历史**，跨项目合计。queued/running/paused 及尚未完成核实的 blocked/unknown 保留在热库。超出的最老历史先可靠归档到执行端 `logs`，再移出热库。
6. 本机和已配对设备具有相同任务操作语义；命令帮助、JSON 结果和错误恢复指引同步交付。

## 3. 状态机、重试与调度

### 3.1 状态和队列权

| 状态 | 语义与调度行为 |
| --- | --- |
| queued | 等待执行；重试期间仍是 queued，用持久化 `not_before` 表达下次尝试时间 |
| running | Worker 或本任务的 Agent、工具正在执行，或已受理停止请求并在收尾，保持项目和仓库互斥 |
| paused | 用户主动暂停、自动尝试预算耗尽或遇到需要人工处理的问题，停止和必要的回滚已完成，释放项目 FIFO |
| blocked / unknown | 兼容既有任务，也用于需要核实进程、回滚范围或收尾结果的恢复状态 |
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
- `free` 与 `coding` 都支持有限尝试。确认旧轮次已结束后才启动重试。`free` 的外部业务动作没有通用“恰好一次”保证，保留每轮执行事实，成功退出且已经持久化完成的轮次不能因恢复重复执行。

### 3.3 既有任务与活进程

daemon 启动及周期恢复要覆盖既有 blocked/unknown。没有活 Worker/Agent 的既有普通失败任务进入新有限恢复周期，需要人工核实的错误按核实结果处理。已受理的停止操作优先按第 5 节继续收尾，兼容旧 `cancel_requested` 请求。

对于仍活着的 Worker/Agent 或不能确认已停止的进程组，继续观察或收养，并保留项目/仓库互斥；不能 paused 后让下一任务写同一仓库。状态及 next_steps 要解释真实占用；核实停止后才能让出队列。复用进程启动时间校验，不能把被复用的 PID 当作原进程。跨设备请求超时只是调用方通信失败，不得擅自改变执行端任务状态。

## 4. 主动恢复

`snow-agent task resume TASK_ID [--host HOST] [--json]` 支持 paused 和既有 blocked/unknown；queued/running/completed/cancelled 拒绝恢复，cancelled 不再因 `worktree_not_clean` 例外复活。

1. 先核实停止操作已收尾，再核实活进程、输入快照、冻结仓库、已有上报和受控提交记录。
2. 核实会话和上报对应的工作区内容仍有效，再续接原生会话并跳过已完成项。主动暂停回滚了阶段产物时，使依赖这些产物的报告、待提交快照及会话续接依据失效，从已核实的阶段重新执行。保留已有提交和对应的有效记录。
3. 缺少会话 ID 时，preflight 可以重试。implement 尚未形成有效报告且旧进程已确认停止时，从不可变方案、当前阶段和已核实的执行事实创建新会话。恢复沿用已冻结的 Git 基线和仍有效的工作成果。
4. commit 阶段无会话时先检查报告、commit intent 和实际 Git；可核实则继续未完成部分，确需 Agent 时建立只执行剩余提交报告的新会话。匹配不唯一或基线已漂移则保持 paused，报告具体原因；禁止猜测已有提交或把别的任务修改混入本任务。
5. paused 期间后续任务可能修改项目，恢复必须再次检查基线、分支、已接受快照；不兼容时返回 `resume_not_ready`，保留 paused 及预算，提示用户处理。
6. 只有核实通过后才原子清理旧阻塞标记、重置当前阶段预算、更新截止时间并回到 queued。恢复失败不消耗新预算，不把任务改成半恢复状态。
7. 人工恢复排到该项目**当前队尾**，不抢占 running，也不倒插正在等待的任务。保留原 task_id 和不可变历史 seq；增加独立入队顺序或等效持久化机制，三处队列判定一致。重复 resume 不能再追加队列或重置预算。

## 5. 停止、暂停、取消与删除

### 5.1 停止运行中的任务

- `pause`、`cancel`、`delete` 共用停止流程。执行端持久化请求，停止启动新轮次和重试，并终止本任务的 Agent 及可能写入工作区的工具子进程。校验进程身份和存活状态，必要时在有界等待后强制终止。当前没有文件差异时仍须核实写入进程已经停止。
- 核实停止与回滚在项目及仓库互斥下处理。允许任务开始写入前，持久化可验证的回滚基线和写入范围。确认没有本任务造成的文件变更时，直接完成所请求的操作。有未完成变更时，由程序恢复任务修改或删除的文件及暂存内容，并清除本任务新增的文件。回滚保留用户原有改动、任务外改动和已完成的 Git 提交。非 Git 工作区、未跟踪文件和被忽略文件同样按可核实的变更归属处理。
- 基线缺失、任务与外部变更无法区分、进程身份无法核实或回滚失败时，仍停止可确认的任务进程，保存未完成的收尾请求和已有数据，返回具体原因与可重试指引。收尾完成前保留必要的项目和仓库互斥。禁止清空工作区、覆盖无法归属的改动或改写提交历史。
- Worker 存活时可处理已持久化的请求。没有可用 Worker 时由执行端接管收尾，daemon 停止调度也能发出停止请求和完成可核实的操作。按实际进程状态处理记录滞后。CLI 和 JSON 区分已受理、收尾失败与已完成。命令重试、进程中断、重复请求与队列 claim 竞争都应收敛，同一任务同时只执行一次收尾。

### 5.2 主动暂停

新增 `snow-agent task pause TASK_ID [--host HOST] [--json]`。

- running 完成停止和必要的回滚后进入 paused。尚未启动或经核实没有活进程且无待收尾操作的 queued/blocked/unknown 直接进入 paused。重复暂停幂等成功，completed/cancelled 拒绝暂停。
- 暂停完成后释放项目 FIFO，保留任务输入、停止记录及仍有效的执行事实。用户通过 `resume` 恢复。自动尝试预算耗尽时，保留供恢复使用的工作成果。

### 5.3 取消

`snow-agent task cancel TASK_ID [--host HOST] [--json]`：

- running 完成停止和必要的回滚后进入 cancelled。没有本任务活进程且无待收尾操作的 queued/paused/blocked/unknown 直接进入 cancelled，清除调度与重试意图并释放 FIFO。
- completed 接受取消并转为 cancelled，保留已完成的结果、报告和 Git 提交，在操作步骤中记录 `previous_state=completed`。cancelled 再次取消幂等成功。

### 5.4 删除

新增 `snow-agent task delete TASK_ID [--host HOST] [--json]`：

- running 完成停止和必要的回滚后删除；其余状态也支持删除。删除移除任务记录、从表、专属任务数据和调度入口，保留工作区、Git 提交及 Agent 自身的原生会话库。
- 已自动归档的记录也可按 ID 删除其归档和索引。删除不是把任务藏到另一个列表；不得在另一份归档中继续保留该任务完整记录。
- 队列 claim、resume、pause、cancel、delete、archive 使用互斥和条件更新。若 Worker 先领取，则进入运行中停止流程。若删除先取得任务，稍后启动的 Worker 发现任务不存在时直接退出。
- 文件系统清理失败要返回可重试的结构化结果；先保证任务不会再调度，再完成幂等清理。重复删除返回成功且 `deleted=false`，方便 HTTP 丢响应重试。
- 原提交幂等键不能因删除变成“再次执行”的入口。可以保留不含正文、证据和凭据的最小删除标记与请求指纹；同键重提明确返回 `task_deleted`，换新键才是新任务。

## 6. 分页契约

`snow-agent task list [--host HOST] [--cwd PATH] [--limit N] [--cursor CURSOR] [--archived] [--json]`：

- 默认 `limit=10`，范围 1..20；非法数值返回结构化参数错误。默认仅列热库；`--archived` 列归档。两种列表都支持 cwd 过滤，均在执行端查询。
- 默认按不可变历史 seq 倒序，最新任务在前；不以会被 resume 更新的入队顺序分页。首屏确定最大 seq 快照，后续 cursor 携带快照上界、末尾 seq 和筛选条件，不暴露路径正文或凭据。
- 使用 SQL keyset 分页，至多查询 `limit+1` 行；不能先全量加载再 Python 切片。归档列表也使用有索引的有界查询，不能每页扫描全部归档文件。
- JSON 保留 `tasks`，增加 `pagination: {limit, has_more, next_cursor}`。文本输出当前页并给出完整下一页命令，续页保留 host/cwd/archived 条件；空页不误报“系统没有任务”。无下一页时 next_cursor 为 null。
- cursor 必须校验结构、长度、版本与筛选条件；错误返回 `invalid_cursor`。同一遍历中新提交不挤入后续页；删除和归档可能让热库遍历少看到已移出的记录，但不能重复条目、死循环或跳过仍在当前数据集的后续记录。
- `services`、local dispatch、HTTP RPC 全程透传分页对象。已配对设备允许 `pause`、`delete` 及归档 `list`/`show` 等任务操作，保留现行文件访问边界。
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
3. 统一停止、程序化回滚及 pause/cancel/delete；归档协议、保留维护与幂等索引。
4. 分页查询及 services/CLI/RPC/帮助同源契约；文本和 JSON 的恢复操作指引。
5. 更新现行文档与冲突测试，完成隔离回归；交付修改文件、测试结果和剩余限制。

## 9. 验收与测试设施

复用现有真实 daemon + Worker + SQLite + IPC + 脚本化 Agent 的隔离 harness；不以用户真实账号和网络故障作为自动测试前提，不对真实用户任务执行 cancel/delete/迁移。通过注入时间/短测试退避验证时序，不在生产添加功能开关。

必须覆盖：

1. 首次失败、第二次失败后第三次成功；三次都失败进入 paused。daemon 在退避中重启仍保持次数和下一次时间，不超预算。preflight/Adapter 在 attempt 创建前失败也有限退出。
2. 同项目 A 连续失败后 paused，B 开始尝试；B 也失败则 paused，C 继续；另一项目不受阻。paused 不占位，但存活的 Agent/重叠仓库始终互斥。
3. 模拟登录失败且从未产生 session；恢复可用后人工 resume 能完成。已有 session 用 resume；有效报告和已提交仓库不重做；commit 歧义与基线漂移明确暂停。六 Adapter 使用共同契约，至少覆盖 Antigravity 早失败与 ZCode 末尾才有 session 的形态。
4. 漏报与异常交替仍不突破阶段预算；free 不进入提交或改动用户默认配置，已持久化成功轮次不因恢复重跑。
5. 暂停、取消、删除的状态矩阵覆盖 running、尚未执行、停止后和终态任务。运行中分别验证没有差异且没有写入工具、没有差异但工具即将写入、已有暂存和未暂存变更及新增、删除文件三种情况。应先确认任务进程和有写入能力的子进程已退出，再完成操作；有变更时仅回滚任务自身的未完成变更。验证先前和并发的外部修改、已完成提交、未跟踪与忽略文件、暂停后恢复时的失效上报，以及归属不明或回滚失败时的安全收尾。覆盖 daemon 停止、Worker 消失、PID 复用、收尾中断重试、并发 claim/resume/stop/delete 和已配对调用。
6. 用超过一页的热任务与归档覆盖默认 limit、上限、非法 cursor/cwd/filter 组合、空页、稳定排序、翻页期间新提交/删除/归档、文本下一页指引和 HTTP 全链路 metadata；daemon 统计、调度不受默认分页截断。
7. 19/20/21 条历史边界、多项目共用上限、大量待处理任务不归档；最老终态先归档。归档后 show/分页/cancel/delete 正确；原幂等键不重复执行，删空热库后 seq 不复用。
8. 归档写失败、空间不足、文件发布前后进程崩溃、DB 删除前后中断、重复维护、删除清理失败恢复；数据始终至少有一份完整可读，不留永久孤儿。归档不带临时账号配置、明文令牌或 IPC socket。
9. v1 数据库迁移、新库初始化、重复初始化、未来版本拒绝、旧代码拒绝新 schema；旧 blocked 的恢复及历史报告读取保持可用。

按现行方案调整 `tests/test_task_units.py::test_claim_respects_project_fifo` 与 `tests/test_delegation_loop*.py`、`tests/test_delegation_recovery.py` 中受影响的重试、停止和恢复断言，保留实际链路覆盖。同步调整 `tests/conftest.py` 的脚本化失败、停止、恢复和状态等待设施。

验证范围至少包括 task units/report、六目标 delegation loop、delegation recovery、transport RPC、pairing server/e2e、help-driven、result protocol、no-secret-leak；先运行受影响组，再运行完整离线测试与 Ruff。若遇现有无关失败，记录证据并区分本次引入的问题，不擅自削弱断言。

现行契约应同步到 `docs/cli-usage.md`、`docs/cli-command-architecture.md`、`docs/design.md`、`docs/testing.md`、必要的 `README.md`/`AGENTS.md` 当前状态段落，以及 `src/snow_agent/core/capabilities.py` 和发现用 Skill 中实际受影响的帮助。直接替换被本需求取代的规则，不保留删除经过或旧行为介绍；README/AGENTS 不链接本方案。

**同步审视测试与文档 harness**：调研当前测试 harness 和文档 harness 是否包含会维持、校验或重新生成与本次需求相违背内容的规则、断言或基线；如有冲突，方案必须把相应调整纳入需求和验收范围，不能只要求修改业务实现。未发现冲突时不虚构额外工作，且仍遵守本方案不预设具体文件和改法的边界。
