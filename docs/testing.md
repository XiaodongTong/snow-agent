# 测试分层与交互式链路回归

## 命令入口与按改动选测

`pyproject.toml` 注册了两个进程级标记：`e2e`（全部真实进程端到端测试）与 `e2e_delegation`（真实 daemon/worker 委派闭环与恢复矩阵）。默认 `addopts` 排除 `e2e_delegation`，使常规自测保持秒级到分钟内反馈；需要覆盖委派运行时或发版前通过 `-m ""` 跑全量。

| 改动范围 | 必跑命令 |
| --- | --- |
| 常规改动（CLI 文本/help、docs、Skill、models/provider、store/archive、单测模块） | 默认 `pytest` + 对应模块测试；**不要无故跑全量 `e2e_delegation`** |
| 内置 Agent TUI（含内联聊天）/ 首跑向导 / 输入法与终端字节 | 默认 `pytest`（已包含 `tests/test_agent_first_run_e2e.py` 与 `tests/test_agent_chat_inline_e2e.py`） |
| 跨设备配对 / HTTP RPC 转发 | 默认 `pytest`（已包含 `tests/test_pairing*.py` 与 `tests/test_transport_rpc.py`） |
| 单一外部 Agent Adapter（如 `zcode`） | 默认 `pytest` + `pytest -m "" tests/test_delegation_loop_<agent>.py` |
| 共享委派运行时（`daemon`、`worker`、`delegation`、`task_contract`、`task_git`）或 job 调度内核（`job_scheduler`、`job_runner_core`、`runtime/job_runner`）改动或发版前 | 全量 `pytest -m ""`（或仅重矩阵 `pytest -m e2e_delegation`）；job 内核另跑 `pytest tests/test_job_cli_and_scheduler.py tests/test_job_schedule_filter.py` |

## 源码预算、依赖和产物

- `python3 script/check_source_budget.py` 检查 `src/snow_agent` 下每个维护文件的实际字节数，上限 51,200 字节，等于上限时通过。Python、JavaScript、样式、SQL、协议映射和随包交付的 Skill 都纳入统计。包外的文档、测试与构建目录以及包内 `__pycache__`、`.pytest_cache`、`.ruff_cache` 目录不纳入统计。
- 默认 `pytest` 执行预算和导入检查。架构测试扫描 Core 和 TUI 模块，检出内部循环与逆向依赖，并在新进程中验证文字和 JSON 帮助的轻量导入以及组件可独立导入。
- PR、push 和 tag 发布运行预算检查。打包后执行 `python script/check_distribution.py dist/*.whl dist/*.tar.gz`，核对维护文件进入两个产物，再用独立虚拟环境验证两个命令入口、TUI 类、Worker 和运行时资源。可用 `python -m build` 生成两种产物。

## 分层

- **单元测试**：按模块断言内部契约，外部边界（网络、SDK、时间）在注入点替换，全套离线运行。
- **TUI 组件测试**中，`test_agent_tui.py` 覆盖草稿编辑、斜杠菜单、Steer/Queue 待发预览与提升、暂停态召回与恢复、退出手势以及横幅、状态行与工作区标签。`test_agent_inbox.py` 覆盖 Core 层 `SessionInbox` 的双通道入队校验、安全消费优先级（Steer 先于 Queue）、FIFO drain 幂等、最新召回与提升语义。`test_agent_tui_transcript.py` 以纯单元方式覆盖 `TranscriptWriter`：整行换行结尾的块、块间空行策略、Markdown 单元与围栏/表格缓冲、工具详情字节裁剪、调色板 SGR、`SteerInjected` 块与回滚提示、final-only / tool-detail 只作用于后续输出。`test_agent_tui_conversation.py` 覆盖脚本化轮次的转录顺序（含安全步进点注入的 Steer 时序与收件日志脱敏）、错误与取消块、视图开关、pageup/pagedown/ctrl+end 只移动草稿光标不产生打印、命令说明行与 `/clear` 分隔线。`test_agent_tui_model_picker.py` 覆盖模型/思考模态。`test_agent_tui_provider_setup.py` 覆盖首跑和聊天内向导。`test_agent_tui_terminal.py` 覆盖解析器、IME 同批事件、内联驱动的 stdout 输出与 EOF 退出、非 TTY 入口。无头组件测试的转录断言读取内存中的 `app.transcript_text`（剥除 SGR 后比较），不再经过控件树。共享夹具用 Textual pilot 驱动界面，并注入产生真实 Agent 事件的 fake session、目录与保存协作者。慢流、队列交接和保存测试可以用受控事件或回调驱动。
- **内置 Agent Skills 与能力工具**（`tests/test_agent_skills.py`）覆盖三层发现与同名覆盖优先级、损坏 skill 安全跳过与 `agent_skill_scan` 诊断、按需加载（含内置 `snow` 模板动态渲染与配套文件读取）、SkillCreate 项目/全局落盘与即刻可发现、Skill / SkillCreate / Snow 工具信封与参数校验（Snow 经 monkeypatch 服务层验证全部操作映射与错误透传）、session primer 随请求携带与失败轮保留、loop 内线程执行 SkillCreate/Snow 的真实轮次、`agent run` 与 TUI `/skills` 的入口接线。
- **内置 Agent 工具与轮次**（`tests/test_agent_shell.py`、`tests/test_agent_tools.py`、`tests/test_agent_loop.py`）覆盖 Bash 执行（cwd、超时终止进程组、输出与信封预算、退出码语义）、Edit/Write 覆盖语义与上限、Grep 正则、常规文件系统路径语义（绝对路径与 `..`、symlink 跟随、遍历环路防护、`.git`/`.env` 类名字与密钥文件按普通文件访问、工作区内外路径的相对/绝对表示）、改动文件清单（created/modified 与顺序），以及无每轮模型请求上限、三条退出路径对正在运行命令的打断与三条终态路径的 files 上报。
- **内置 Agent 联网工具与搜索 provider**（`tests/test_web_fetch.py`、`tests/test_web_search.py`、`tests/test_agent_search_cli.py`、`tests/test_agent_search_tui.py`）：抓取走真实 `httpx2` 传输到回环服务器（`tests/_web_harness.py` 的 `LocalWeb`，可脚本化路由的延迟、滴流、gzip 与请求记录），覆盖 HTML 转文本（标题、列表、表格、链接、预格式、页面框架按标签与 ARIA role 丢弃、正文区域优先与回退）、URL 校验、重定向上限、内容类型判定与嗅探、二进制拒绝、大小与时间预算截断、各失败形态与状态码；搜索覆盖两家 provider 的请求构造与响应归一化、默认优先与按配置顺序切换、各类服务故障（限流、鉴权、额度、服务端错误、不可达、超时、响应非结果列表）的切换、空结果与关键词被拒不切换、全部失败的逐项恢复建议、未配置时的配置指引、会话内新增 provider 后下一次调用即生效、密钥与关键词不进入结果与日志；CLI 覆盖 `agent search` 四个子命令的文本/JSON 输出、业务错误、帮助契约与密钥不泄漏（文件 0600、`--api-key-file` 只存引用），`agent run` 经放开后的常规路径语义读取搜索凭据与经 CLI 配置后的真实搜索链路；TUI 组件测试覆盖 `/search` 的列表、遮罩输入添加（密钥不进转录、草稿与输入历史）、取消保存不落盘、设默认、删除、运行中拒绝、保存失败提示与菜单/帮助登记。停止语义断言进行中的抓取或搜索在停止后立即返回 `cancelled`、且不再联系后续 provider、调用启动前到达的中断在首次建连前生效。
- **Token 用量与上下文窗口可观测性**（`tests/test_agent_usage.py`、`tests/test_agent_tui_usage.py`）：单元层覆盖 OpenAI/Anthropic usage 抽取（cached/reasoning 明细、DeepSeek 顶层字段、Anthropic `input + cache_read + cache_creation` 归一化、非法值静默降级）、用量累加、历史估算、`resolve_context_window` 的 models.yaml > 本地目录缓存 > 未知三级解析（缓存只读、损坏静默）、tracker 的 begin/finish/rollback 语义、`usage_to_dict`/`empty_usage_dict` 形状与状态栏/`agent run`/`/usage` 三种格式化；adapter 层经 `httpx2.MockTransport` 缝隙断言流式请求携带 `stream_options={"include_usage": True}` 并捕获末尾 usage 帧、网关 400/422 拒收时单次降级、其他 400 原样抛出、Anthropic 合并归一化；loop 层断言每子请求 `UsageUpdated`（含多步 tool-call 的上下文增长）、失败/取消回滚历史时占用回退而累计保留、`switch_model` 重算窗口、`needs_compaction` 阈值边界；TUI 组件层覆盖状态栏徽标（`ctx x/y (p%) · tok n`、估算 `~` 前缀）、80%/95% 告警类切换、`/usage` 明细与估算备注、`UsageUpdated` 不进滚动缓冲、`/clear` 清零与切模型实时刷新。改动用量采集、上下文估算、窗口解析或 TUI 用量呈现时必跑这两个文件。
- **模型清单收敛与供应商解析**（`tests/test_provider_models.py`、`tests/test_provider_catalog.py`、`tests/test_agent_cli.py`）：断言端点公布 `shutdown_date` 的模型不论日期是否到达都剔除、带日期快照在无日期别名同时在清单中时折叠、快照无自有目录记录时继承别名记录再应用收敛、id 命中非对话产品词的模型不论目录是否收录都剔除（自建端点也一样）、目录未收录模型在目录供应商下于已收录模型数达到其两倍时剔除（自建端点与目录覆盖不足时保留）、末段含字母的限定词变体按基座发布日期折叠与排序（不挤掉同代基座、旧代变体随基座折叠，目录回退路径同样适用）且目录未收录时只继承基座的弃用状态与发布日期（`name=None`、无思考选项）、`match_endpoint` 的 id 精确 / 大小写不敏感 / base URL 三级解析（共用地址取码点序最小 id，仅 base URL 命中时显示名保持用户 slug）。
- **内置 Agent 持久化会话**（`tests/test_agent_session_store.py`、`tests/test_agent_sessions_cli.py`、`tests/test_agent_sessions_tui.py`）：单元层覆盖全部 6 种协议中立部件与 3 类思考强度选择的无损往返（含 Anthropic signature、redacted 块、opaque payload、OpenAI 非法 JSON 的 `raw_args` 保留）及恢复后对两协议 adapter `encode_history` 与内存直传的一致性、损坏与高版本防护（`session_corrupt` / `session_store_version_too_new` 且不改原文件）、单事务原子性与注入失败的回滚、失败/取消轮次零污染、空会话不落盘、primer 不入库且恢复不重复、跨真实子进程的 flock 冲突与 SIGKILL 自动释放、删除锁安全、TaskStore/SessionStore 对象隔离、同秒记录的键集分页稳定性与游标过滤一致性校验；CLI 集成层以脚本化 adapter 走完整生命周期（run 落盘 → list/show/show --messages → `--session` 续跑断言历史含完整前轮与单份 primer → `--continue` → delete）、错误矩阵（互斥、`session_cwd_mismatch`、`session_not_found`、模型删除回退 `model_fallback_from`、跨进程 `session_in_use` 与恢复后重试）、0600/0700 权限、空配置目录离线只读、帮助驱动发现与 session/task 文案不混称；TUI 组件层用带 `conversation_history` 的脚本会话驱动真实 App、store 与控制器，覆盖落盘后跨 App 实例的恢复回放（分隔线、省略提示、启动 model 回退 note、完整历史进模型上下文且单份 primer）、`/sessions [all]`、`/resume <id>` 与内联选择器、`/new` `/clear` 保留磁盘会话、运行中/排队拒绝切换、其他工作区与被占用会话的错误保持当前会话与锁、模型切换同步落盘、失败/取消轮不写库；PTY e2e（标记 `e2e`）驱动两个真实 `agent chat` 进程验证 `--continue` 跨进程恢复回放、无备用屏序列与续跑请求携带完整前轮，以及 `agent chat --session` 占用期间 `agent run --session` 立即 `session_in_use` 失败、退出后重试成功。
- **交互式链路回归**（`tests/test_agent_first_run_e2e.py`、`tests/test_agent_chat_inline_e2e.py` 与 `tests/test_agent_interrupt_e2e.py`，标记 `e2e`）：组合真实链路——真实进程、真实协作者，只在最外圈替换网络端点。三层各自通过不能保证组合成立；首跑目录不可达硬阻塞曾同时通过全部单元与组件测试，该层即为堵住此类缺口而设。
- **运维与自动化命令**（`tests/test_config_cli.py`、`tests/test_doctor.py`、`tests/test_job_schedule_filter.py`、`tests/test_job_cli_and_scheduler.py`）：`config` 覆盖 `path`/`show` 全量与分区 JSON 契约、空目录严格零副作用（目录绝不创建）、损坏单文件分区容错与严格脱敏（密钥、token、token_hash、header 值、URL userinfo 零泄漏）；`doctor` 覆盖 7 个域的离线判定矩阵（缺失/损坏/权限/遗留 SSH/blocked 任务/死 pid 文件）、`--only` 过滤与非法值、`--network` 探针经 monkeypatch 缝隙映射 pass/auth/timeout 不可达判定、`--strict` 退出码与 JSON 契约；`job` 覆盖 interval/cron 解析边界（<10s 拒绝、步长/范围/列表/周日 0&7/跨年/IANA 时区/永不匹配的结构化失败）与 6 种确定性 filter（含 negate 与非法 JSON 降级），CLI 层覆盖全生命周期（含 `--spec` YAML）、四类动作（delegate 经真实 daemon 落入 tasks.sqlite3 的 requests 幂等键表、无 daemon 时结构化 `daemon_not_running`）、`--spec` 与短参数互斥校验、错误矩阵、100 条历史修剪、真实 runner 子进程闭环、调度器 spawn/重叠跳过/死 runner 回收与损坏 job 行的异常隔离。改动这三个命令的契约或 job 调度内核时按文件对应跑。
- **委派运行时与多目标适配回归**（`tests/test_delegation_loop*.py`、`tests/test_delegation_recovery.py`，标记 `e2e` + `e2e_delegation`）：真实 daemon + Worker + SQLite + Git + 脚本化假 Agent。共享运行时不变量由 `test_delegation_loop.py`（Codex）、`test_delegation_recovery.py` 与代表性 JSONL 目标 `test_delegation_loop_opencode.py` 完整覆盖；`test_delegation_loop_zcode.py` 额外覆盖信封式会话差异；其余目标（`claude_code` / `cursor` / `antigravity`）专注各自的 Adapter 启动参数、会话续接、失败/取消杀进程组、崩溃接管与 `free` 契约，避免把公共内核重复演习六遍。

## 交互式链路回归的契约

覆盖 `agent` 交互式工具的真实使用链路,入口到出口:

1. **首跑全链路**:TTY 判定 → 首跑向导启动 → 目录加载(真实 `load_catalog`)→ 供应商列表(搜索框直接 `↑`/`↓` 选定、首屏不显示 `esc Back`)→ 拆分凭据两步(Step 1/2 目录预填 base URL → Step 2/2 遮罩 API key)→ 端点模型发现(真实 `discover_models`)→ 模型列表单次 Enter 直接保存 models.yaml(真实 `save_provider`)→ 重载配置进入内联聊天画面,横幅与上下文行展示解析后的绝对工作区路径;并断言磁盘上 models.yaml 的内容与目录元数据(reasoning 选项)贯通。假端点 `/v1/models` 除两个真实模型外还返回带日期快照(无日期别名同时在)、目录未收录的非对话产品词模型与发布 `shutdown_date` 的模型:三者都不得出现在向导模型列表。另有一条断言第一方供应商(目录记录不带 `api`)出现在列表中,选中后 base URL 预填随包端点,并在提交密钥前停止。
2. **目录不可达错误路径**:错误码与 Retry 按钮真实上屏、向导存活,Retry 后恢复到供应商列表。
3. **非 TTY 边界**:真实进程无 TTY 时输出结构化错误并退出,不挂起。
4. **终端断开退出**:父进程关闭伪终端 master(不发任何信号)后,首跑向导与聊天画面进程都必须在数秒内自行退出且退出码为 0,终止过程中不再向已失效的终端写出(驱动在输入循环确认终端失效后丢弃后续写入与 flush,并把指向同一失效终端的标准 fd 重定向到 devnull——write 失败不会清空已缓冲字节,解释器退出时对滞留数据的最终刷盘绕过所有 Python 层包装,必须由 fd 重定向兜底,否则约十分之一概率以状态码 120 退出);子进程以独立会话运行、无控制终端,及时退出即证明 TUI 主动停止对失效描述符的轮询,而非遗留 100% CPU 孤儿。
5. **聊天输入、IME 与退出契约**:真实进程 PTY 以终端字节驱动聊天画面——驱动推送 Kitty flag 1(`CSI >1u`)而非 `CSI >25u`;CR 发送一次并逐字断言请求体(且无改动文件时不打印 `no files changed` 与 `files:` 行);Shift+Enter(Kitty `CSI 13;2u` 与 XTerm modifyOtherKeys `CSI 27;2;13~`)、Alt+Enter(`CSI 13;3u`)与行尾 `\` + enter 仅插入换行;原始 LF(`\n`)与 Kitty Ctrl+J(`CSI 106;5u`)既不发送也不换行;中文与中英混合正常提交及 IME 选词字节(Kitty 关联文本 `CSI 13;1;<cp>u` 与同次读取的 `<text>\r` / `<text>CSI 13u` 突发)不误发,再次按 Enter 正常发送;bracketed paste 含中文、`/` 与多行代码时保持原文、不自动执行;Esc 在等待首 token 阶段不停止轮次,首次 Ctrl+C 停止轮次并提示「再按一次 Ctrl+C 退出」,连续两次 Ctrl+C(含带草稿状态)直接退出。组件层 pilot 按键无法证明终端字节兼容,此条覆盖真实字节路径(注:PTY 字节测试不能替代真实桌面终端 + 系统 IME 的交互实测)。
6. **内联聊天 PTY 契约**(`tests/test_agent_chat_inline_e2e.py`):真实进程 PTY 驱动 `agent chat`,断言原始字节流——启动时横幅标题与 `cwd` 行先于首个常驻区帧,整条流从不进入备用屏、不开启鼠标跟踪、不清屏也不光标归位,且恰好转推一次 Kitty flag 1(`CSI >1u`);脚本化首个轮次按事件顺序流式打印(用户 `❯`、思考行、真实 Write 工具调用及其 `→ Write ok` 行、含围栏代码块的 Markdown 答案与 `files:` 清单,工具真实写出文件),随后双 ctrl+c 干净退出;ctrl+o / ctrl+t 的切换说明行与 `/clear` 分隔线各自落入滚动缓冲并伴随常驻区重绘,`/model` 打开 13 行内联选择器且 esc 收回后不再渲染弹窗帧,`/exit` 与双 ctrl+c 的退出尾部恢复 bracketed paste / Kitty / 光标 / 焦点状态且退出码为 0;PTY master 关闭(空闲与轮次中)进程数秒内退出码 0。另有一条基于 tmux 的真实终端滚动缓冲断言(私有 tmux server socket,`finally` 中清理;聊天前的 shell 输出保持在横幅上方、滚出可视区的最早轮次只能从滚动缓冲找回、常驻区占据可视区末尾行、`/exit` 后常驻区擦除且 shell 提示符跟随最后一行转录;`tmux` 不在 PATH 时自动跳过)。
7. **工作区路径契约**:在 Git 子目录中裸跑 `python -m snow_agent` 默认以启动时的当前子目录为工具工作区(而非仓库根),显式 `--cwd` 覆盖生效;解析后的绝对路径经横幅 `cwd` 行与上下文行展示(上下文行过长时省略号截断)。
8. **中断与请求上限契约**(`tests/test_agent_interrupt_e2e.py`):真实 PTY 下 `agent chat` 在命令运行中按 ctrl+c,正在运行的 Bash 命令及其子进程被终止后聊天干净退出;`agent run` 按 ctrl+c 输出 `turn_cancelled` 结构化错误并以退出码 1 结束,正在运行的命令随之终止;单轮可完成超过 12 次模型请求,证明没有每轮请求上限。`PtyCli(foreground=True)` 让 ctrl+c 字节成为真的 SIGINT(前台进程组),仅 `agent run` 中断用例使用。同一文件内的 Steer/Queue 场景:命令运行期间经真实键入 enter(Steer)与 ctrl+n(Queue)后,第二次模型请求的 `messages` 严格为 `[..., assistant(tool_calls), tool, user(steer)]` 且不含 queue 项、转录区打印 `↳ steer: …`,轮次结束后第三次请求以 queue 项开新轮;工具运行期先 ctrl+n 再 ctrl+c 时 Bash 被杀死、打印 `turn cancelled.`、queue 项保留在暂停预览中且不自动发出请求,空草稿 enter 恢复后正常执行。
9. **联网工具真实进程契约**(`tests/test_agent_web_e2e.py`):真实进程 `agent run` 经脚本化模型端点发起 WebFetch,回答只能来自真实抓到的页面内容;HTTP 错误以明确状态回到模型且轮次继续;抓取响应很慢的页面时 ctrl+c 使 CLI 在数秒内以 `turn_cancelled` 结束(远早于页面响应),且不再发出第二次模型请求;真实 PTY 下 `agent chat` 的 `/search add` 全流程(打开遮罩输入、录入密钥、保存、`/search` 显示已配置)中,密钥不出现在终端字节流里,只落在配置文件中。

TUI 用户可见文本(错误码 `error[code]:` 等)必须字面渲染:状态与提示 Static 一律 `markup=False`,对话行经 `TranscriptWriter` 以 Rich `Text` 渲染、不解析 markup,否则 Rich markup 会吞掉 `[code]`;该契约由第 1、2、6 条对真实屏幕/输出的断言保证。

## 跨设备配对链路回归

配对与配对后调用(`tests/test_pairing*.py`、`tests/test_transport_rpc.py`)同样走真实链路,只是把"两台设备"压缩到本机:

- `test_pairing_server.py` 在临时端口起真实监听,用真实 HTTP 请求覆盖配对流程与拒绝矩阵(未配对 IP 无信息、凭据错误、IP 变化、解除配对、op 白名单、非本机确认、自定义配对头与 Host 头校验);无非回环 IPv4 的机器自动跳过"其他设备打开链接"用例。
- `test_transport_rpc.py` 用真实 daemon(`daemon start --port`)+ 回环配对驱动委派闭环,并以丢弃首响应的本地代理验证"同 request id 重试不产生第二个任务";分页对象随 list 全链路透传。
- `test_pairing_e2e.py` 以两个独立配置目录作为两台设备走 CLI 全链路:监听与地址输出 → `host pair`(从 stderr 取确认链接)→ 浏览器侧确认 → `--host` 委派提交与查询 → 反向未配对拒绝 → daemon 同端口重启免重配 → 解除配对即时生效。fixture teardown 保底停止被调用方 daemon(先 `daemon stop`,再按 pid 文件对进程组 SIGKILL),用例中途失败也不会遗留后台监听进程;`test_ensure_daemon_stopped_kills_running_daemon` 回归该保底行为。任务 IPC socket 受 unix 路径长度限制,双部署配置目录须用 `/tmp` 短路径。

## 委派任务生命周期回归

- 预算重试、统一停止(pause/cancel/delete + 程序回滚)、分页与历史归档在两层验证:`tests/test_task_lifecycle.py`(单元层:真实 SQLite/git,无 daemon——预算计数与重置、队尾 resume、回滚归属与拒绝、删除墓碑、19/20/21 条保留边界、归档索引重建、v1→v2 迁移与备份、未来版本拒绝)与 `tests/test_delegation_loop*.py`、`tests/test_delegation_recovery.py`(真实 daemon + Worker + IPC + 脚本化 Agent:三次预算收敛为 paused、退避持久化跨 daemon 重启、paused 释放队列、停止回滚运行中任务、多轮 preflight 收敛、信封目标缺会话时的新会话提交)。交付分支绑定、跨目录 FIFO、合回与部分合回后拒绝释放队列在 `tests/test_delivery_target.py`(真实 git + TaskStore,无 daemon);隔离 worktree 上连续两个任务经 `--deliver-from` 合回原分支在 `tests/test_delegation_loop.py`。
- 委派 E2E 定时参数在测试夹具中通过环境变量注入更短周期（`SNOW_TASK_RETRY_DELAYS_S=0.6,1.0`、`SNOW_TASK_REPORT_GRACE_S=2.0`、`SNOW_DAEMON_TICK_S=0.1`、`SNOW_WORKER_POLL_S=0.05`、`SNOW_WORKER_LOCK_RETRY_S=0.5`），daemon/Worker 子进程继承读取，生产默认值不变，不引入生产开关；配置目录通过 `tempfile.mkdtemp(..., dir="/tmp")` 隔离，保证短 Unix socket 路径与并发安全。
- 停止矩阵按状态覆盖:尚未执行(直接转换)、运行中(worker 收尾)、停止后与终态;归档/删除路径断言幂等键墓碑与 seq 不复用。

## 设施与约束

- models.dev 目录、端点模型清单与 OpenAI 协议流式对话端点由本地 HTTP 服务扮演(`LocalEndpoints`),对话端点经可覆盖的 `chat_stream_chunks(body)` 钩子生成流式回复(默认把最后一条用户消息回显为回复,内联聊天契约用例以子类脚本化思考、工具调用与 Markdown 回答),并可注入首 token 延迟,离线、确定性;`SNOW_AGENT_CATALOG_URL` 与带 `api` 的供应商 api_base 都指向该服务。第一方记录不带 `api` 时向导预填随包端点;该断言停在 base URL 步且不提交密钥,因此不会请求该真实地址。
- `LocalWeb`(`tests/_web_harness.py`)是可脚本化的回环 HTTP 服务器,充当被抓取的网页与搜索 provider:按路径登记路由(状态码、正文、内容类型、响应头、`gzip`),`delay` 推迟响应头以驱动超时与停止,`drip` 在响应头之后逐字节慢发正文(用于总时限与读途中停止),记录每个请求的方法、头与正文;搜索 provider 经其 `endpoint` 实例属性指向该服务器。超时类用例缩短 `web_http` / `web_fetch` 的预算常量,生产默认值不变。
- `PtyCli` 以伪终端启动 `python -m snow_agent`,剥离代理环境变量,按窗口尺寸渲染,按 ANSI 转义清洗后对累计屏幕文本断言;后台读取线程持续排空 master,防止 TUI 因输出缓冲写满而整体阻塞;`close_master()`/`wait_exit()` 服务于终端断开契约,常规清理仍 SIGKILL 进程组兜底。
- PTY 按键时序:阶段画面稳定后再发键,键与键分开发送留间隔;一次性突发会在焦点落定前到达而被丢弃。向导列表默认高亮有效项,回车即选中默认高亮项;供应商页焦点在过滤输入框,打字即过滤。
- 仅 POSIX(PTY);改动首跑向导、目录加载、入口 TTY 判定、TUI 错误渲染、聊天输入/按键路由、对话打印通道或常驻区/模态弹窗布局时,必须跑该层并按行为变化同步扩展断言。
