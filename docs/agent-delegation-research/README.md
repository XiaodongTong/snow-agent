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

## 四产品横向要点

- **全部实测跑通主链路**:双机各完成真实编码任务(沙盒 git 仓库内创建 fib.py + 测试并运行 pytest)、SSH BatchMode 非交互提交、取消信号干净、会话可恢复;验收时(2026-11-15)四条链路经独立最小调用复测依然可用。
- **无一例外:退出码/结果信封都不反映任务业务成败**。四家在"agent 轮次正常结束"与"任务真正成功"上均不可区分(任务内测试失败、工具被拒、甚至写错位置时照样 success/exit 0)。Snow 的 completed 判定必须来自自身 Validate(复跑测试 + git diff 核对),这是 delegate 工作流的硬规则。
- **SSH 跨设备模式统一可行**:主力机执行 + 备用机 `ssh -o BatchMode=yes` 提交;后台长任务用 `setsid`/`nohup` + 事件/退出码落盘,状态判定以主力机磁盘(session 存储 + 产物)为准;禁用 `ssh -tt`(pty 断线即 HUP 杀进程,claude 报告 E8 对照实测)。
- **鉴权均为"缓存凭据可无头、过期需人工"**:四家 headless 都不做登录流程,凭据失效时报错不挂起;恢复登录都是一次性人工交互。Snow Preflight 必须做登录态探针,失效即挂起队列。

## 各产品关键条件与阻碍(摘要)

| 产品 | 可用性硬条件 | 主要阻碍/风险 |
| --- | --- | --- |
| Claude Code | `claude auth status` loggedIn;显式 `--permission-mode bypassPermissions` + 工具白名单;cwd 禁止 `$HOME` | 实测鉴权来自 `~/.claude/settings.json` env 块的第三方中转令牌(非 Anthropic OAuth 订阅),额度/限流行为未验证;信封 success 不反映业务成败 |
| Codex | `codex login status` 通过;显式 `--sandbox`(默认值随 config.toml 漂移);stdin 必须 `</dev/null` | 任务内失败仍 exit 0;**target 主机因 Ubuntu AppArmor 限制非特权 userns,read-only/workspace-write 沙盒全部不可用**(bwrap 报错),远端仅 `danger-full-access` 可用或需用户做系统级修复;401 鉴权失败需挂起队列 |
| OpenCode | 显式 `-m <provider/model>`(无凭据时会匿名兜底免费模型);权限必须 allow 白名单或 `--auto`(`ask` 非交互下静默拒绝);serve 模式必须设 `OPENCODE_SERVER_PASSWORD` | 模型/provider/网络错误在 stderr 同形(笼统 UnknownError);执行所有权在 server(杀 attach 客户端≠取消,必须 abort API);版本将漂移到 V2(权限字段改名) |
| Antigravity(`agy`) | 版本 ≥1.5.3(1.1.x 有把文件写到 `$HOME` 的 cwd 缺陷);`agy models` 探针通过;**仅限 Snow 管理的专用沙盒仓库** | v1.5.3 headless 下细粒度 `permissions.allow` 规则实测全部不生效,无人值守唯一授权路径是 `--dangerously-skip-permissions`;假完成风险实测存在(工具被拒/写错位置仍 SUCCESS+"DONE");取消信号必须直达 agy PID(经 timeout 包装转发无效) |

## 未验证项(共同)

各报告均如实标注:429 限流/额度耗尽的真实事件形态、登录过期 mid-run 行为、SIGKILL 硬杀孤儿细节等——障碍为不可控触发或预算限制,补测项与最低成本方案见各报告"风险清单/后续补测"。

## 结果进入 Snow 的方式

按 [proposals/agent-delegation-research/README.md](../../proposals/agent-delegation-research/) 的约定,各产品报告的 Adapter 草案(`inspectCapabilities` / `startTask` / `observeTask` / `getResult` / `cancelTask` / `recoverTask` + 错误映射)是 `delegate targets` / `delegate inspect` / Preflight 与失败分类的实现依据;未经验证的能力一律不启用,缺少可靠完成判据时不得标记 completed、不得释放项目队列。
