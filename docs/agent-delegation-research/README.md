# 外部 Agent 被委派执行能力调研结果

本目录收纳 [proposals/agent-delegation-research/](../../proposals/agent-delegation-research/) 各任务书的实测回填报告。调研目标:Snow 能否在指定主机与项目路径,用用户已有登录态无人值守启动原生 Agent、可靠取得结果/失败/会话/取消状态,以支撑 `snow-agent delegate submit --agent <name>`。

- 调研日期:2026-11-15
- 实测环境:环境A = 本机 macOS 26.4 (25E246) arm64;环境B = SSH 主机 `target`(108.62.160.181,Ubuntu 系 Linux x86_64,`ssh -o BatchMode=yes target` 免密可达)
- 每份报告均含:一句话接入结论、任务书 10 维能力矩阵、带编号实验记录(命令/脱敏输出/退出码/产物状态/证据等级)、最小可复现 Demo、Snow Adapter 六接口草案、跨设备适配结论、无人值守风险清单、delegate targets 建议

## 报告索引

| 产品 | 入口 | 一句话结论 | 报告 |
| --- | --- | --- | --- |
| Claude Code CLI | `claude -p --output-format json/stream-json` | 条件支持 | [claude-code.md](claude-code.md) |
| Codex CLI | `codex exec --json -o <file>` | 条件支持 | [codex.md](codex.md) |
| OpenCode CLI | `opencode run --format json` / `opencode serve` + HTTP API | 条件支持 | [opencode.md](opencode.md) |
| Antigravity CLI(官方命令 `agy`) | `agy --output-format json/stream-json -p` | 条件支持 | [antigravity.md](antigravity.md) |
| ZCode Desktop | 1. 无头 CLI (`node zcode.cjs`)<br>2. Web 远控 (`https://zcode.z.ai/remote/v4?sid=...`) | 条件支持 (受限/需桌面常驻) | [zcode.md](zcode.md) |
| ZCode 内置 CLI(随桌面 App 分发,无头实测) | `node zcode.cjs --prompt --json`(+ `--target` / `--resume` / `--attach`) | 条件支持 (无头主链路已完整实测) | [zcode-cli.md](zcode-cli.md) |
| Grok Build | `grok`（兼容 `cursor-agent`），以 `cursor`、`grok` 或 `grok-build` 委派 | 真实无头写文件与同会话续接通过；假 CLI 覆盖 coding 和 free | [cursor.md](cursor.md) |

ZCode 供应商目录、实时权益、任务选模与续接限制见 [供应商与模型调研](model-selection.md)；各目标的供应商-模型-思考强度目录与单任务指定调研见 [docs/agent-provider-models/](../agent-provider-models/README.md)，对应 Snow 的 `delegate models` 查询与 `delegate submit` 选模选项。

## 横向要点

- **四家 CLI 全部实测跑通主链路**:双机各完成真实编码任务(沙盒 git 仓库内创建 fib.py + 测试并运行 pytest)、SSH BatchMode 非交互提交、取消信号干净、会话可恢复;验收时(2026-11-15)四条链路经独立最小调用复测依然可用。
- **ZCode 内置 CLI 本机实测跑通同构主链路**:`--attach` 方案文件 → `--prompt` 无头执行 → `--json` 结果信封 → pytest 复跑验收;取消(SIGINT/SIGTERM)干净、会话可恢复(含 interrupted 会话);SSH 双机提交未实测。官方无独立 CLI 安装渠道,CLI 随桌面 App bundle 分发,路径随 App 升级漂移。
- **无一例外:退出码/结果信封都不反映任务业务成败**。已实测的五家(四家 CLI 与 ZCode 内置 CLI)在"agent 轮次正常结束"与"任务真正成功"上均不可区分(任务内测试失败、工具被拒、甚至写错位置时照样 success/exit 0)。Snow 的 completed 判定必须来自自身 Validate(复跑测试 + git diff 核对),这是 delegate 工作流的硬规则。
- **SSH 跨设备模式统一可行**:主力机执行 + 备用机 `ssh -o BatchMode=yes` 提交;后台长任务用 `setsid`/`nohup` + 事件/退出码落盘,状态判定以主力机磁盘(session 存储 + 产物)为准;禁用 `ssh -tt`(pty 断线即 HUP 杀进程,claude 报告 E8 对照实测)。
- **鉴权均为"缓存凭据可无头、过期需人工"**:四家 headless 都不做登录流程,凭据失效时报错不挂起;恢复登录都是一次性人工交互。Snow Preflight 必须做登录态探针,失效即挂起队列。
- **`/goal` 目标循环能力支持**:
  - **Antigravity(`agy`)**:`agy -p` 默认展开斜杠命令,直接支持 `agy -p "/goal <目标>"`;底层激活 `GoalState` 与 `NewGoalStopHook`,在模型输出 `<!-- GOAL_COMPLETE -->`(或 `<!-- GOAL_CANCELLED -->`)前自动拦截停止并续跑,需配合 `--print-timeout` 限制总时长。
  - **Claude Code(`claude`)**:`init.slash_commands` 含 `goal`,且内部专门注册了非交互实现 `goalNonInteractive`(`supportsNonInteractive: true`),直接支持 `claude -p "/goal <条件>"`;底层挂载会话级 `Stop` prompt hook 逐轮校验条件直至达成。条件文本上限 4000 字符(长方案须落盘后在条件中引用路径),且不可传 `--disable-slash-commands` 或禁用 hooks。
  - **Codex(`codex`)**:`codex features list` 中 `goals` 特性默认为 `stable / true`,内置 `codex_goal_extension`(`create_goal` / `update_goal` 工具 + `on_turn_stop` 自动注入 `goals/continuation.md` 严格逐项核验模板,支持 `token_budget`),但 `/goal` 斜杠命令仅限 TUI(`slash_dispatch.rs`),`codex exec` 不解析 `/goal` 斜杠前缀。
  - **OpenCode(`opencode`)**:**不支持**内置 `/goal` 命令或 Stop Hook 防停循环(自定义 `.opencode/command/goal.md` + `opencode run --command goal` 仅为静态 Prompt 展开,无进程级拦截);多轮目标闭环须由 Snow 外层结合 Validate 与 `-s <sessionID>`(或 Server 模式 `prompt_async`)续接驱动。
  - **ZCode(内置 CLI)**:`--target "<目标>"` 无头可用,原生 GoalState 状态机(active/paused/complete)+ 独立 GoalVerification 模型核验,goal 状态、token/时间预算落盘 `~/.zcode/cli/db/db.sqlite` 的 `session_target` 表可观察;与其他家相同,模型自评核验不替代 Snow Validate。
  - 即使启用内置 `/goal`,模型自评完成(`<!-- GOAL_COMPLETE -->` / Stop hook / `update_goal(complete)`)仍不替代 Snow 侧的 Validate 产物核验。

## 各产品关键条件与阻碍(摘要)

| 产品 | 可用性硬条件 | 主要阻碍/风险 |
| --- | --- | --- |
| Claude Code | `claude auth status` loggedIn;显式 `--permission-mode bypassPermissions` + 工具白名单;cwd 禁止 `$HOME` | 实测鉴权来自 `~/.claude/settings.json` env 块的第三方中转令牌(非 Anthropic OAuth 订阅),额度/限流行为未验证;信封 success 不反映业务成败 |
| Codex | `codex login status` 通过;Snow 启动显式传 `--dangerously-bypass-approvals-and-sandbox`(不依赖 config.toml 默认、也不使用 `workspace-write`),启动与续接均传 `--skip-git-repo-check`(覆盖 `free` 流程的非 git 目录,不传 `--trust`);stdin 必须 `</dev/null` | 任务内失败仍 exit 0;沙盒档在部分 Linux 上不可用,故委派统一关闭审批与沙箱以匹配本机人工全权限用法;启动期目录信任提示或未信任错误以 `workspace_trust_required` 直接暂停;401 鉴权失败需挂起队列 |
| OpenCode | 有存储凭据(无凭据时会匿名兜底免费模型);Snow 启动显式传 `--auto` 自动批准 ask(不依赖配置白名单);serve 模式必须设 `OPENCODE_SERVER_PASSWORD` | 2.x 起 `run` 是后台 service 的客户端:SIGTERM 经客户端转为会话中断,客户端被 SIGKILL 时会话继续运行,Snow 停止任务后补一次 `opencode api session.interrupt`(仍在调度的 running / queued 任务即使没有进程组也调用;已暂停或阻塞且无进程在跑的任务不调用,以免中断人工接管的会话);service 冷启动首条命令阻塞约两分钟;`models --verbose` 与 `--variant` 已移除(见 [opencode](opencode.md) 的 2.x 复测) |
| Antigravity(`agy`) | `agy models` 探针通过;Snow 启动显式 `--dangerously-skip-permissions` | 1.5.3 之前的版本有把文件写到 `$HOME` 的 cwd 缺陷(Snow 探测只展示版本,是否用旧版由使用者判断);v1.5.3 headless 下细粒度 `permissions.allow` 规则实测全部不生效,无人值守唯一授权路径是全放行;假完成风险实测存在(工具被拒/写错位置仍 SUCCESS+"DONE");取消信号必须直达 agy PID(经 timeout 包装转发无效) |
| ZCode Desktop | 桌面端已登录且保持运行; 工作区需预先在桌面注册/信任; 桌面回显需启用 Web Remote Control | 原 CLI 方案无头运行但桌面端零回显(看不到任务); 桌面实时回显必须走 Web 远控或无障碍自动化; 远控依赖云端中继(`zcode.z.ai`); 纯 SSH 无图形环境无法驱动桌面回显 |
| ZCode 内置 CLI | 桌面 App 已安装(bundle 内 CLI,实测 0.17.1、0.18.0 与 0.18.4)+ `~/.zcode` 登录态;显式 `--mode yolo`;`--json` 信封,完成判定走 Snow Validate | 官方无独立 CLI 安装,App 升级替换 zcode.cjs 后供应商目录按 Desktop 版本重新解析,探测只展示 CLI 版本号;原生 CLI 无 `--model` 参数，Snow 用任务级 `--model` 或自动规则写入任务独立账号配置并固定模型，见选模调研；完整桌面账号与 standalone CLI 的套餐覆盖不同；SSH 双机未实测;取消时无 JSON 信封(仅 stderr 单行 cancelled) |
| Grok Build | `grok login`、`XAI_API_KEY`、旧版 `CURSOR_API_KEY` 或 CLI 报告正在使用 API key；Grok 使用 `--always-approve` 全放行 | 通用名 `agent` 需指纹校验；新会话拒绝附加目录时去掉参数重试，续接使用会话原有目录 |

## 未验证项(共同)

各报告均如实标注:429 限流/额度耗尽的真实事件形态、登录过期 mid-run 行为、SIGKILL 硬杀孤儿细节等——障碍为不可控触发或预算限制,补测项与最低成本方案见各报告"风险清单/后续补测"。

## 结果进入 Snow 的方式

按 [proposals/agent-delegation-research/README.md](../../proposals/agent-delegation-research/) 的约定,各产品报告的 Adapter 草案(`inspectCapabilities` / `startTask` / `observeTask` / `getResult` / `cancelTask` / `recoverTask` + 错误映射)是 `delegate targets` / Preflight 与失败分类的实现依据;未经验证的能力一律不启用,缺少可靠完成判据时不得标记 completed、不得释放项目队列。

## Snow 接入现状

Codex / OpenCode / Claude Code / Antigravity / ZCode / Grok Build 的工作流与恢复规则见 [委派架构](../design.md)。`delegate targets` 返回各已交付名字及执行设备的可用状态：登录态与凭据是可用性门槛，版本号只作信息展示，Snow 不维护已验证版本清单，参数面按 CLI 自身暴露的能力选择。

Agent 通过 `task report` 上报 implemented/committed，Snow 再核验验证结果、Git 状态及写入停止；正常轮次结束但漏报时有限续接原会话补报。各报告的产品级 success/退出码、原生目标循环均不能代替这一契约。

首期通过 `task show` 汇总阶段、结论、提交哈希与原生会话引用；不复制完整对话建立统一日志界面。各目标的机器可读输出用于内部观察；ZCode 无头会话不进桌面任务列表，观察走 CLI 自身 db/日志，不能承诺可直接在 GUI 中查看。相关命令与阶段契约见 [CLI 架构](../cli-command-architecture.md)。
