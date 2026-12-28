# Grok Build 委派适配

Snow 用同一个 Adapter 处理 `cursor`、`grok` 和 `grok-build`。提交与查询保留调用方使用的名字，会话和模型目录均来自执行设备上的同一个 CLI。

## 本机验证

2026-12-06 在 macOS arm64 验证 `grok 2.0.13 (c886b8920efa, public 1.0.104) [unified]`。`~/.local/bin/grok`、`cursor-agent` 和 `agent` 都链接到 `~/.grok/bin/agent-host`。`cursor` 是 IDE 启动垫片，`cursor agent` 会转交给 Agent CLI。

| 检查 | 结果 |
| --- | --- |
| `grok --version` / `grok about --format json` | 版本横幅带产品名 `grok`，`about.cliVersion` 为 `2.0.13` |
| `grok status --format json` / `grok models` | OAuth 状态为未登录，`models` 同时报告正在使用 `XAI_API_KEY`；无头轮次可写文件 |
| `grok --help` | 公布 `-p/--single`、`--cwd`、`--always-approve`、`--permission-mode bypassPermissions`、`--reasoning-effort`（别名 `--effort`）、`--add-dir` 和 `--resume` |
| 无头启动 | 同时接受 `--print --output-format stream-json --force --trust --always-approve --workspace <项目>`。提示词以位置参数传入，`init.cwd` 是工作区，`system/init` 与 `result` 均携带 `session_id` |
| 授权与工具调用 | 无头轮次成功读取任务目录中的方案并写出验证文件；`init.permissionMode` 仍可为 `default` |
| 任务目录与恢复 | Grok 可在创建会话前拒绝重叠、直接同父目录或未受信任的附加目录。去掉附加目录后，方案绝对路径仍可读取。Grok 拒绝在 `--resume` 时同时传入 `--add-dir`；恢复时沿用会话文件夹，同一 `session_id` 下续接写入成功 |

在 macOS 的独立临时 HOME 和新工作区中验证 Grok Build 2.0.21。使用测试密钥，仅检查启动到 `system/init`。不带 `--trust` 的 `--print` 也能初始化会话。带上 Snow 的启动参数后，Grok 在 `~/.grok/trusted_folders.toml` 中为当前工作区写入 `trusted = true`，同时传入 `--add-dir` 时信任记录中也只有工作区。交互界面的首次确认不能单独证明无头任务因目录信任失败。

## Snow 执行契约

- **发现与鉴权**：可通过 `SNOW_GROK_AGENT_PATH` 指定可执行文件，兼容 `SNOW_CURSOR_AGENT_PATH`，两项同时设置时优先用前者。默认依次探测 `grok`、`cursor-agent`、`agent`。Grok 以带产品名的 semver 横幅识别；日期版 Cursor Agent CLI 以 `--version` 或 `about.cliVersion` 的 `YYYY.MM.DD-<hash>` 指纹识别，最低为 `2026.11.13`。探测认可 `grok login` 的登录状态、`XAI_API_KEY`、旧版 `CURSOR_API_KEY`，以及 CLI 在目录输出中报告的 API key 用法。
- **启动**：有任务选择时传入 `--model`；Grok 的思考强度使用 `--reasoning-effort`。日期版沿用 `--print --output-format stream-json --force --trust --workspace` 及目录中的模型档位后缀。新会话可通过 `--add-dir` 注入不重叠的任务目录；若在创建会话前被 CLI 明确拒绝，Snow 去掉目录并重试一次，保留提示词中的方案绝对路径。
- **目录信任**：初次启动、去掉附加目录后的重试和续接都保留 `--trust`。启动期间若出现目录信任询问或明确的未信任错误，Snow 以 `workspace_trust_required` 暂停，并给出执行设备上的确认和恢复步骤。匹配只使用启动诊断，任务记录只保存固定提示。正常会话中的用户消息、工具结果和模型回答不参与判断。
- **观察、续接与取消**：从 `system/init` 和 `result` 读取会话 ID，不调用 `create-chat`。人工查看用 `grok --resume <id>` 或 `cursor-agent --resume <id>`。后台轮次通过进程组停止，先 SIGTERM 后 SIGKILL。进程退出表示一次轮次结束，任务交付由 Snow 的工作流核验。
- **Skill**：Grok 自有用户级目录为 `~/.grok/skills/`，也扫描 `~/.agents/skills/`、`~/.claude/skills/` 与 `~/.cursor/skills/`。Snow 将同一份发现 Skill 安装到 Grok Build 和 Codex 共用的 `~/.agents/skills/snow/SKILL.md`。
- **运行范围（历史注记）**：早先跨设备配对设计已移除，当前 Snow 仅在本机执行委派任务，CLI、凭据、会话与工作区均在本机。三种名字适用相同的探测和运行规则。

目录与单任务选模见 [Grok Build 模型目录](../agent-provider-models/cursor.md)。
