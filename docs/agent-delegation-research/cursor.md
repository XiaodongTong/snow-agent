# Cursor Agent CLI（命令 `agent` / `cursor-agent`）被委派执行能力调研报告

- 调研日期:2026-11-16
- 任务书风格对齐 `proposals/agent-delegation-research/` 各产品报告；本报告是 Cursor CLI 行为的现行事实源
- 实测环境:Cloud Agent VM（Linux x64）；安装渠道 `curl https://cursor.com/install -fsS | bash` → `~/.local/bin/agent` 与 `cursor-agent` 同指向版本化 `cursor-agent` 二进制
- 证据等级:【官方文档】= cursor.com/docs/cli；【CLI help】= 本机 `agent --help`；【实测通过】= 本机可复现；【未验证+障碍】= 明确障碍未能验证
- 边界:目标注册名固定为 `cursor`，**不以**通用命令名 `agent` 作为 Snow 目标 id（与规划中的 `snow-agent agent` 模块区分）；二进制优先解析更特异的 `cursor-agent`

---

## 1. 一句话接入结论

**条件支持**（置信度:中高，主链路参数与鉴权失败形态已实测，真实编码闭环因本环境无登录/无 API Key 未跑通）:Cursor 官方 CLI（安装后命令 `agent`，并保留 `cursor-agent` 符号链接）提供完整 headless print 模式（`-p/--print` + `--output-format json|stream-json` + `--force/--yolo` + `--trust` + `--workspace` + `--resume`），机器可读事件流含启动即得的 `session_id`，未登录时 `-p` **快速失败 exit 1、不挂起**。**阻碍/风险**:① 通用命令名 `agent` 易与 PATH 上其他产品冲突，必须指纹识别；② `agent create-chat` 实测打印 chat id 后进程不退出（需 timeout/信号杀死），**不得**作为 Snow 取会话 id 的路径；③ 无 `--force` 时需审批动作会被拒绝，无人值守须显式 `--force`；④ 团队可禁用 headless；⑤ 本环境未能完成真实编码任务验收（无 `CURSOR_API_KEY` / 未 `agent login`）。

## 2. 能力矩阵

| 维度 | 判定 | 证据 |
| --- | --- | --- |
| 产品与版本 | 已验证支持 | 官方安装脚本与文档【官方文档】；本机 `agent --version` → `2026.11.13-eacade1`；`agent about --format json` 含 `cliVersion`【实测通过】；`~/.local/bin/{agent,cursor-agent}` 均为指向同版本目录的符号链接【实测通过】 |
| 启动 Agent 任务 | 已验证支持（参数层）/ 真实编码【未验证+障碍】 | 官方 headless:`agent -p --force "..."`【官方文档】；CLI help 确认 `-p/--print`、`--force/--yolo`、`--trust`、`--workspace`、`--add-dir`【CLI help】；未登录时 `-p` 报 `Authentication required...` 且 exit 1【实测通过】；真实写文件/跑测【未验证+障碍:无登录态】 |
| 任务输入 | 已验证支持 | prompt 为位置参数 `agent [options] [prompt...]`，与布尔 `-p` 并列【CLI help】；方案文件由 Snow 落盘后在 prompt 内给绝对路径（与 claude-code/agy 同构）；另有 `--add-dir` 可扩展工作区【CLI help】 |
| 项目路径 | 已验证支持 | `--workspace <path>` 显式指定；默认当前工作目录；`--add-dir` 可追加根【CLI help / 官方文档】 |
| 非交互与授权 | 已验证支持（带团队策略限制） | `--print` 非交互；`--force`/`--yolo` 放行需审批动作；`--trust` 跳过工作区信任提示；无 force 时需审批动作被拒【官方文档】；团队可「Disable CLI headless mode」【官方文档】；缓存登录或 `CURSOR_API_KEY`【官方文档】；未登录快速失败不挂起【实测通过】 |
| 状态与结果 | 已验证支持（带关键限制） | `--output-format json` 终态信封含 `type:result`/`session_id`/`result`；`stream-json` NDJSON：`system/init`（含 `session_id`）、`assistant`、`tool_call`、终态 `result`【官方文档】；**`subtype=success`/exit 0 ≠ 业务成功**，须 Snow Validate【个人推断/与五家先例一致；真实假完成【未验证+障碍】】 |
| 进程与生命周期 | 部分验证 | 一次 `-p` 前台阻塞；对挂起的 `create-chat` 发 SIGTERM → 进程组退出（wait 143）【实测通过】；正式编码轮次的 SIGTERM/SIGKILL 孤儿细节【未验证+障碍:无登录态】 |
| 会话与恢复 | 已验证支持（参数层） | `stream-json` 的 `system/init.session_id` 启动即得【官方文档】；`--resume <chatId>` / `--continue`【CLI help】；`create-chat` 可预创建 id 但本机打印后不退出【实测通过】→ Snow **只用事件流中的 session_id，不调用 create-chat** |
| 目标循环 | 部分验证 | changelog 记载 `/goal` 可跨 idle/headless（gated）【官方文档 changelog】；Snow 首期不依赖原生 goal，外层 Validate 驱动 |
| 错误与额度 | 部分验证 | 未登录:`Authentication required. Please run 'agent login' first, or set CURSOR_API_KEY...`，exit 1【实测通过】；429/额度耗尽形态【未验证+障碍】 |
| 安全边界 | 需交互或受限 | permissions allow/deny、sandbox、team 策略、`--force` 仍受 deny/团队策略约束【官方文档】；凭据经 login 缓存或环境变量，不进 argv（避免 `--api-key` 进 shell 历史）【官方文档建议】 |

## 3. 实验记录

### R1 安装与身份（0 模型调用）【实测通过】

- `curl https://cursor.com/install -fsS | bash` 安装 `2026.11.13-eacade1`
- `which agent` → `~/.local/bin/agent` → `.../versions/2026.11.13-eacade1/cursor-agent`
- `cursor-agent --version` 与 `agent --version` 同为 `2026.11.13-eacade1`
- `agent about --format json` 含 `cliVersion`，可作为指纹（与 PATH 上其它名为 `agent` 的二进制区分）

### R2 帮助与 headless 参数【CLI help + 官方文档】

- 全局选项含:`-p/--print`、`--output-format`、`--force`/`--yolo`、`--trust`、`--workspace`、`--add-dir`、`--resume`、`--continue`、`--model`、`--api-key`/`CURSOR_API_KEY`
- 子命令含:`login`/`logout`/`status|whoami`/`about`/`create-chat`/`models`/`mcp`/`update` 等

### R3 鉴权探针【实测通过】

- `agent status --format json` → `{"status":"unauthenticated","isAuthenticated":false,...,"message":"Not logged in"}`，exit 0
- `agent status`（文本）→ `Not logged in`，exit 0，未挂起
- 未设置 `CURSOR_API_KEY` 时 `agent -p --output-format json --trust --force "ping"` → stderr 鉴权错误，**exit 1**，stdout 空

### R4 create-chat 行为【实测通过】

- `agent create-chat` 向 stdout 打印 UUID，但进程不退出（`timeout 10` → exit 124）；SIGTERM 可杀死（wait 143）
- **结论**:Adapter 禁止依赖 `create-chat` 取会话；用 `stream-json` 的 `system/init.session_id`

### R5 真实编码闭环【未验证+障碍】

- 障碍:本 Cloud Agent 环境无 Cursor 账号登录、无可用 `CURSOR_API_KEY` 密钥
- 补测:在已 `agent login` 或注入 `CURSOR_API_KEY` 的设备上跑标准 fib+pytest 沙盒任务、`--resume` 续接、运行中 SIGTERM 取消

## 4. 最小可复现 Demo（登录设备）

```bash
# 前置：agent login  或  export CURSOR_API_KEY=...
cd /tmp/snow-cursor-sandbox   # 专用 git 仓库
agent --print --output-format stream-json --force --trust \
  --workspace "$PWD" \
  "创建 fib.py 与 test_fib.py，跑通 pytest；完成后只输出 DONE。"
# 从 NDJSON 的 system/init 读取 session_id，续接：
agent --resume "$SESSION_ID" --print --output-format stream-json --force --trust \
  --workspace "$PWD" \
  "列出你创建的文件名，不要修改。"
```

## 5. Snow Adapter 契约（已实现于 `adapters/cursor.py`）

| 接口 | Cursor 映射 |
| --- | --- |
| probe | 解析二进制（`SNOW_CURSOR_AGENT_PATH` → `cursor-agent` → 指纹通过的 `agent`）→ `about`/`--version` 基线 ≥2026.11.13 → `status --format json` 或 `CURSOR_API_KEY` |
| start | `cursor-agent --print --output-format stream-json --force --trust --model <策略标准档> --workspace <cwd> --add-dir <task_dir> <prompt>`（prompt 走 argv 位置参数；`--model` 由委派策略选出，不省略） |
| observe | 解析 NDJSON：`system/init` 与 `result` 上的 `session_id`；进程退出为轮次终态 |
| resume | 同上并加 `--resume <session_id>` |
| cancel | SIGTERM → SIGKILL（进程组） |
| 完成判定 | 产品 success/exit 0 不作为业务完成；走 Snow Validate |

**不使用** `create-chat`（挂起缺陷）。**不把** `--api-key` 写入 argv（用环境中的 `CURSOR_API_KEY` 或已缓存 login）。

## 6. 跨设备适配

- SSH BatchMode 短请求转发沿用既有 `_rpc`；执行端需已安装 CLI 且 login/`CURSOR_API_KEY` 可用
- 禁用 `ssh -tt`；长任务由执行端 Daemon/Worker 托管
- 真实双机闭环【未验证】

## 7. 无人值守风险清单

| 风险 | 处置 |
| --- | --- |
| PATH 上错误的 `agent` | 优先 `cursor-agent` + `about.cliVersion` / 日期版本指纹；`SNOW_CURSOR_AGENT_PATH` 覆盖 |
| `create-chat` 挂起 | 不调用 |
| 假完成 | Snow Validate 唯一完成判据 |
| 团队禁用 headless / 禁用 Run Everything | probe 或首轮失败 → blocked + 可读错误 |
| 登录过期 mid-run | 未实测；失败应落 `agent_failed`，队列可挂起 |
| `--force` 权限面 | 任务应落在专用沙盒仓库（与 antigravity 同口径操作约束） |

## 8. delegate targets 建议

- 目标名:`cursor`
- 首期范围:print + stream-json + force + trust + workspace + add-dir + resume + SIGTERM 取消
- 二期:原生 `/goal`、worktree 隔离、MCP 自动批准策略细化
- 注册条件:假 CLI 场景矩阵通过；真实登录设备上的单任务闭环 / 取消 / resume 作为上线前补测（本报告 R5）
- Skill 安装:用户级 `~/.agents/skills/snow/SKILL.md`，与 Codex 共用【官方文档: cursor.com/docs/skills】。`snow-agent skill` 默认包含 `cursor`；`skill cursor` 写入该路径，`shared_with` 为 `["codex"]`，不额外返回未选择的 Codex。同一次调用对该文件只写一次。安装范围是执行命令设备上的用户级 Skill，不探测本机是否已安装 Cursor
