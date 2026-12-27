# snow-agent

> 不用在各个 Agent 窗口之间来回切换，更不用守在屏幕前当“接力棒”。在同一个终端里一次性派完所有方案：同项目绝对串行排队、Agent 自测、CLI 自动受控提交，把人从琐碎的盯哨中彻底解放出来。

用 AI 编码 Agent 辅助开发，现实中往往被两件事折磨：
- **在各个 Agent 窗口之间来回横跳**：电脑里装了 Codex、Claude Code、OpenCode 等各种工具，做不同需求要在不同终端或应用窗口之间反复切换、各自盯进度，注意力被撕得稀碎。
- **人肉当调度器与防冲突接力棒**：手里有方案 A、B、C，并发派给多个 Agent 立刻引发代码冲突与覆盖；为了避免冲突，只能自己守在屏幕前，等一个跑完、确认后再手动派下一个，人被死死拴在 Human-in-the-loop 的低效循环里。

`snow-agent` 针对这两层痛点重构工作流：
- **单窗口统筹分发**：无需在不同客户端间来回切，同一个终端内直接把任务派给任意原生 Agent；
- **同项目绝对串行排队**：方案明确后一口气把所有任务全部提交。后台严格单任务推进，前序任务完成自测上报并自动提交 Git 后，后续任务才在干净的最新代码上启动，彻底消除代码合并冲突与人肉盯哨成本。

---

## 核心能力

- **跨 Agent 统一委派（告别窗口横跳与会话中断）**
  通过 `delegate submit --agent <name>`，在一个终端内把开发方案交给任意原生编码 Agent。
  - **一个入口统筹**：无需打开多个 Agent 客户端或终端分屏，统一提交、统一查进度；
  - **同项目绝对串行**：同项目任务 FIFO 串行排队推进，避免代码覆盖与合并冲突；
  - **离线持久运行**：提交后立即返回任务 ID，后台守护进程接管执行，终端关闭或人离开不影响任务进行；
  - **自测上报与受控提交**：Agent 完成实现和自测，CLI 当场校验上报与 Git 状态，并根据同一会话上报的提交信息完成 Git 提交；
  - **AI Native**：任何外部 Agent 无需预装专属 Prompt 或 Skill，仅凭 `--help` 分层帮助即可自主感知能力与排错。

- **辅助能力：局域网配对、常用命令与本地自动化**
  - **跨设备委派（HTTP 配对）**：被调用方 `daemon start --port <port>` 在局域网监听并输出 `http://<ip>:<port>` 地址；调用方 `host pair` 发起配对，到被调用方本机浏览器确认后获得与其 IP 绑定的长期凭据。凭据与来源 IP 缺一不可，未配对设备得不到任何服务；两个方向各自独立配对。配对后经 `--host` 使用委派与任务能力（`delegate submit/targets`、`task list/show/append/cancel/pause/delete/resume`），不开放任意命令的远程执行；
  - **常用命令托管**：通过 `command` 将本机常用 CLI 注册为命名命令并自动检查可执行性，日常使用 `command run` 快速调用；
  - **运维体检与配置查看**：`doctor` 一条命令输出八域结构化诊断树（环境、模型与搜索配置、daemon 与存储、配对设备、委派目标、job 存储、浏览器自动化），默认全离线，每项告警都带可执行的恢复建议；`config show/path` 只读、脱敏查看激活配置，坏一个文件不影响其余分区；
  - **浏览器自动化（`browser`）**：`snow browser`（`setup`/`status`/`connect`/`run`/`clean`）托管 `@playwright/cli`（缺少 Node ≥ 20 时按需拉取校验过的便携 Node LTS）并将快照与截图隔离在配置目录下，不污染代码仓库；默认复用日常 Chrome/Edge 的登录态，在新标签页打开网址并保护已有浏览器。Snow 自行连接和等待授权，只有明确要求时才使用隔离浏览器；内置 `browser` Skill 与 `browser` 子 Agent 角色，配合 `Read` 读取 PNG 截图完成网页调试与验证；
  - **本地自动化**：`job add --every 5m / --cron …` 定义「定时采集 → 确定性粗筛 → 后续动作」闭环（六种确定性过滤规则），动作支持 command / exec / 内置 agent / 跨设备 delegate（幂等键并入既有委派队列）；调度复用同一个 daemon 进程，不补跑、防重入，规则未命中零开销。

- **内置 Agent Loop（`agent`）**
  - **无参数即用**：交互式终端直接运行 `snow-agent` 即进入内置 Agent TUI，与选定模型流式对话并驱动工具执行；
  - **模型配置**：`models.yaml` 声明 openai / anthropic 协议模型条目（`id`/`provider`/`protocol`/`base_url`/`model`/`api_key_file`），或多供应商 `providers` 段（内联 key + 拉取的模型清单与思考强度选项，支持 `thinking_params` 思考参数映射覆盖与 `headers` 请求头覆盖）；首跑无配置时 TUI 向导或非交互 `agent providers` + `agent setup --provider ID --api-key-stdin`（密钥经 stdin 读取）选择供应商、拉取模型并保存；密钥不进命令行参数、环境变量与日志；`agent models` 离线查看已配置模型目录；
  - **普通编码请求在当前工作区直接完成**。系统提示将委派限定为用户明确要求交给其他 Agent 或交到后台执行的任务。暂存文件、提交 Git 改动和启动常驻服务也需明确授权。[任务范围与权限](docs/cli-usage.md#默认系统提示与项目指令)
  - **工具与轮次**：Glob / Grep / Read / Write / Edit / Bash 六个工作区工具：文件工具可改写已有文件，`Read` 同时支持读取本地 PNG 图片（如网页截图，以原生图片内容交给支持视觉的模型），找文件与搜内容遵守 `.gitignore`，模型收到的工具结果为纯文本，参数按其他 Agent 的习惯写法自动纠偏；Bash 以工作区根（或 `workdir`）为 cwd 执行 shell 命令；另有 WebFetch（读取网页与文本资源，HTML 转为可读文本；超长正文完整落盘，模型用 Read 按行续读）与 WebSearch（经用户自备凭据的搜索 provider 联网搜索，凭据以 `agent search` 或会话内 `/connect` 的 Web Search 选项卡配置，默认 provider 故障时自动切换）两个联网工具；主会话另有只读的 HistorySearch / HistoryRead，按关键词检索并按原始消息编号回读本会话的历史证据（含已被摘要覆盖的记录）；轮次没有固定请求次数上限。每批工具结果按调用顺序交给模型，由模型决定下一步或给出最终回答。
  - **会话内子 Agent**支持同步取回答复或后台继续执行，默认提供 `browser`、`explore` 和 `general`，可在配置目录的 `subagent/<角色 ID>/config.yaml` 自定义。仅主 Agent 可派生子会话，子会话屏蔽内置 `snow` skill；后台结果归入父会话，ctrl+c 取消在途子 Agent。[角色配置与调用](docs/cli-usage.md#会话内子-agentsubagent)
  - **模型限额恢复**：短时限流自动重发原请求，套餐长窗口保存已完成的工具结果和恢复时间，重新打开后继续等待或续接。余额或硬预算暂停后可手动继续。见 [模型限额恢复](docs/cli-usage.md#模型限额恢复)。
  - **两种使用方式**：`agent chat` 交互式多轮对话（以内联方式运行，对话追加到终端滚动缓冲，可用终端原生滚动回看对话和先前的命令执行；`/model` 默认打开常用模型，用 `←/→` 切换选项卡，按 `ctrl+f` 或 `*` 收藏或取消收藏。常用最多 6 个，收藏优先，其余按使用频率排序。切换同协议或跨协议模型均保留当前对话上下文；`/connect` 统一配置供应商，在供应商列表用 `←/→` 切换 LLM、Web Search 和 Decision model，用 `tab` 切换表单焦点，保存后对当前会话生效（`/decision-model` 直接进入 Decision model 选项卡，`/model-buddy` 为 Buddy 选择默认模型与思考强度）；运行中按 enter 排队（显示 `queued`，本轮完成后启动下一条），空草稿再按 enter 将最新待发消息变为 `steering...：原文`，模型开始思考、回复正文或调用工具时恢复普通用户消息。ctrl+n 也可排队，ctrl+p 可转向最早的待发消息，聊天主界面按 ctrl+c 中断执行且保留全部待发项，弹框中按 ctrl+c 与 esc 一样返回或取消；ctrl+o 工具详情与 ctrl+t Final-only 只看结论视图（ctrl+t 只影响之后的输出；ctrl+o 按模型调用顺序整体展开或收起当前会话的思考、已完成和执行中的工具详情，后续输出沿用当前选择；Final-only 期间隐藏的思考与工具调用在关闭 Final-only 后同样随 ctrl+o 出现）），`agent run [PROMPT]` 从位置参数或标准输入读取提示词，前台执行，主会话 Bash 转后台后每条默认限时 10 分钟，模型可指定更长时限或用 `TaskStop` 停止指定命令。Snow 将结果交给模型后，输出末轮答案与改动文件清单（`--json` 结构化）。
  - **Plan 模式与向用户提问**：`agent chat` 按 shift+tab 在 Auto（完整工具集）与只读的 Plan 之间切换，状态区显示当前模式。Plan 下模型只能调研与澄清：工具只剩 Glob / Grep / Read、WebFetch / WebSearch、HistorySearch / HistoryRead 与只读子 Agent，写文件与执行命令在工具暴露和实际执行两层都被拒绝，也不启动 `/goal`；可用 `AskUserQuestion` 在内联卡片上向用户提问（单选 / 多选 / 自由输入，同一回合带着答案继续），方案成熟后用 `SubmitPlan` 提交，由用户选择立即切到 Auto 实现、只把方案保存到建议路径，或留在 Plan 继续修改。模式只属于当前交互会话，`agent run` 与恢复的会话均为 Auto。
  - **Goal 闭环**：把「实现 → 验证 → 修正」交给内置 Agent 自主推进，`agent run [PROMPT] --goal`（非交互）与 `agent chat` 内的 `/goal OBJECTIVE` 共用同一闭环：每轮由 Worker 执行并接收后台结果，随后按序运行可重复的 `--check` 确定性验收命令（全部退出码 0 才通过），再由独立只读 Reviewer（只有 Glob / Grep / Read 的隔离会话，不进主会话历史与会话库）对照目标核查工作区；检查失败则短路跳过评审，失败诊断与评审缺口作为下一轮的结构化反馈。硬护栏触达即停：`--max-rounds`（默认 8）、`--max-stalls`（连续停滞轮次，默认 2）、`--max-duration`（累计活跃时长，默认 30m，暂停不计时）。交互下运行中输入的普通文本成为下一轮的纠偏（`↑` 可撤回），验证通过但仍有未吸收纠偏时不会提前结项；ctrl+c 随时中断在途模型请求、检查进程组或评审并暂停（保留全部进度），可人工介入或换模型后 `/goal resume`（预算耗尽须显式增配）继续；`/goal status` 随时可用，`/goal pause` 与 `/goal clear` 分别用于运行中与暂停/终态。
  - **用量与上下文可观测**：采集 OpenAI / Anthropic 流式 `usage`（cached / reasoning 明细），`agent run --json` 返回规范 `usage` 对象；`agent chat` 实时显示上下文占用百分比与累计 token，占用达到 80% 和 95% 时分别提示警告和危急状态，`/usage` 输出完整明细。每次工作请求前，Core 估算有效消息与工具定义的输入量。当前占用或预计输入达到窗口的 80% 时，先在本地精简已消费的旧工具结果。若未能将预计输入降至窗口的 60% 以内，Core 按完整步骤增量更新摘要，目标为 50% 以内，并用原始证据核查可能的结论漂移。保留用户原文和近期完整工具批。主模型可用 HistoryRead 按 `[msg:N]` 回查证据，或用 HistorySearch 检索原文。空闲时可用 `/compact` 主动压缩。恢复会话时沿用有效摘要，完整原文仍可回看。

---

## 已支持的 Agent

运行 `snow-agent delegate targets` 可一键检测本机已安装且可用的 Agent：

| 标识 (`--agent`) | 对应工具 | 特点与运行环境 |
| --- | --- | --- |
| `snow` | 内置 Snow Agent | 沿用执行端上次保存的模型和思考档位，支持 `coding` 和 `free` |
| `codex` | Codex CLI | 沙盒隔离执行，任务目录按需授权 |
| `claude-code` | Claude Code CLI | 复用本机登录态，无人值守执行 |
| `opencode` | OpenCode CLI | 自动识别凭据与模型，需配置放行权限 |
| `antigravity` | Antigravity CLI (`agy`) | 全放行模式执行，建议独立沙盒仓库 |
| `zcode` | ZCode Desktop | 经桌面端内置 bundle 无头执行 |
| `cursor` / `grok` / `grok-build` | Grok Build（`grok`，兼容 `cursor-agent`） | 三个名字共用一个无头委派目标，使用 `grok login` 或 `XAI_API_KEY`，兼容旧版 `CURSOR_API_KEY` |

---

## 安装

已发布至 [PyPI](https://pypi.org/project/snow-agent/1.6.4/)，要求 Python >= 3.10；运行时依赖 `openai` 与 `anthropic`（官方协议客户端与模型清单，共用 `httpx2` 传输栈）、`textual`（内置 Agent TUI）、`truststore`（版本检查、模型请求与 WebFetch / WebSearch 信任操作系统证书库）、`PyYAML`（`models.yaml` 与映射数据解析）与 `certifi`（机器上没有系统证书库时提供随包的 Mozilla 根证书），分层帮助与能力发现仍离线可用。


```bash
# 一次安装，同时提供 `snow` 与 `snow-agent` 两个等价命令入口。
pip install snow-agent
snow-agent --version
snow-agent upgrade    # 与 pip install --upgrade snow-agent 等价
```

也可以直接从 [GitHub Releases](https://github.com/XiaodongTong/snow-agent/releases) 下载免 Python 环境的独立可执行压缩包（`snow-agent-v<version>-<linux-x86_64|macos-arm64>.tar.gz`），解压后直接运行其中的 `snow` / `snow-agent`（附 `SHA256SUMS.txt` 校验文件）。

---

## 快速开始

### 1. 委派任务给原生编码 Agent（本机主线）

初始化配置并启动后台调度器（下文示例用 `snow-agent`；也可一律换成 `snow`）：
```bash
snow-agent init
snow-agent daemon start
snow-agent delegate targets                        # 查看本机可用的 Agent
```

委派给内置 Snow 时，如果没有指定模型或配置候选，执行端使用上次通过 `/model` 保存的选择。可在执行端用 `snow-agent delegate models --agent snow --json` 查看已配置模型和当前默认值。
```bash
snow-agent delegate submit --cwd /path/to/repo --agent snow \
  --title '高度提炼的需求标题' --file ./plans/feat.md
snow-agent task show <task_id>                     # 查询执行阶段、验证结果与提交状态
```
提交后即可关闭终端，后台守护进程接管排队与执行；默认 `coding` 在启动前若发现工作区已有未提交改动（如新写的方案文档）会先让 Agent 提交，并在任务完成且验证通过后自动受控提交 Git。只想把提示词交给 Agent、不要求干净工作区也不创建提交时，加 `--workflow free`（所有委派目标相同；做完后本机 `snow-agent task report <task-id> --stage done --summary "..."` 即可结项，不必带任务环境变量）。对 `snow` 或 `zcode` 任务，可用 `snow-agent task append TASK_ID --message "只对当前改动做测试"` 补充要求，保留已完成的改动。使用 `snow-agent task list/show/append/cancel/pause/delete/resume` 可随时查看和管理任务：重试耗尽或无法继续的任务退出队列，通过 `task list --type failed` 查看、`task resume TASK_ID` 恢复。人工暂停的任务仍在默认列表中，更早的终态历史自动归档并经 `task list --type history` 查看。

执行设备的 [`task_config.yaml`](docs/cli-usage.md#委派模型优先级) 可按 Agent 配置多个模型和供应商，按列表顺序尝试。空列表沿用各 Agent 的原生默认值。指定任意选模参数时跳过列表，例如
```bash
snow-agent delegate config --agent codex --json    # 定位默认配置、核对顺序和字段
snow-agent delegate models --agent codex           # 查供应商、模型与思考强度目录
snow-agent delegate submit --cwd /path/to/repo --agent codex \
  --model gpt-6.1-sol --reasoning high --title '高度提炼的需求标题' --file ./plans/feat.md
```

### 2. 辅助能力：局域网配对委派与常用命令

跨设备委派先在**被调用方**启动监听（同一局域网内）：
```bash
snow-agent daemon start --port 8801                 # 输出 http://<ip>:8801 供调用方使用
```

再在**调用方**发起配对，并按提示到被调用方本机浏览器打开链接确认：
```bash
snow-agent host pair http://192.168.1.10:8801 main  # 阻塞等待被调用方确认
snow-agent delegate submit --host main --cwd /path/to/repo --agent codex --title '高度提炼的需求标题' --file ./plans/feat.md
snow-agent task list --host main                    # 查询、取消与恢复同样支持 --host
snow-agent host paired                              # 被调用方查看已配对设备
snow-agent host unpair main                         # 被调用方解除配对，立即生效
```
配对关系持久保存，daemon 重启后无需重新配对。本机常用命令托管：
```bash
snow-agent command add meishi --host local --bin /opt/homebrew/bin/meishi
snow-agent command run meishi -- unread            # 作为命名命令快速复用
```

### 3. 内置 Agent Loop：直接与模型对话

首次运行直接进入引导向导：选供应商（打开即显示随包的主流供应商精选目录，无需等待网络；models.dev 在后台加载补齐模型元数据，过滤可找到其余目录供应商；或自建 vLLM/Ollama 端点）→ 确认 base URL 与 API key → 自动拉取该供应商的模型清单、选择思考强度并保存到 `~/.snow-agent/models.yaml` 的 `providers` 段；也可手写条目（或 `--config` 指定路径）：
```yaml
models:
  - id: gpt-6-luna
    provider: openai
    protocol: openai
    base_url: https://api.example.com/v1
    model: gpt-6-luna
    api_key_file: ./keys/openai.txt   # 相对 models.yaml 所在目录，按请求读取
default_model: gpt-6-luna
```

```bash
snow-agent agent providers --filter zhipu          # 查看 models.dev 目录中的供应商
printf '%s\n' "$API_KEY" | snow-agent agent setup --provider zhipu --api-key-stdin
snow-agent agent models --json                     # 离线查看已配置模型、默认值和思考档位
snow-agent agent rules add --prompt '请用简体中文回复。'     # 所有聊天工作区
snow-agent agent rules add --path . --prompt '使用 pytest。' # 当前目录及其子目录
snow-agent agent rules list --cwd .                 # 预览当前工作区的聊天规则
snow-agent agent search list                       # WebSearch 支持的搜索 provider 与配置状态
printf '%s\n' "$TAVILY_API_KEY" | snow-agent agent search add --provider tavily --api-key-stdin
snow-agent                                         # 交互式终端直接进入 Agent TUI（无配置时先跑向导）
snow-agent agent chat --cwd /path/to/repo          # 指定工作区的交互对话；/model 切换模型并保留当前对话
snow-agent agent run 'Summarize notes/ and write summary.md' --json
snow-agent agent run --json < task.md             # 从标准输入读取任务
snow-agent agent run --goal < task.md             # 从标准输入读取目标并迭代验收
snow-agent agent run --continue '接着刚才的结论继续' --json   # 续跑该工作区最近一次持久化会话
snow-agent agent run '让 tests/test_new.py 通过' --goal --check 'pytest -q tests/test_new.py' --json   # 迭代到检查与独立评审都通过
snow-agent agent run '从 notes/ 生成 summary.md' --goal --check 'test -s summary.md' --no-review      # 只用确定性检查验收
snow-agent agent sessions create '只读检查项目性能' # 创建独立后台会话，返回会话 ID
snow-agent agent sessions list                     # 查看活跃会话与历史
snow-agent agent chat --session ID                 # 进入后台会话或恢复已保存的对话
```

直接打开 `snow agent chat` 和通过 `sessions create` 创建的会话都在独立进程中运行。用 `/resume` 或 `/sessions` 切换会话，原任务继续执行。关闭终端后可用 `snow agent chat --session ID` 重新接入，继续使用 Plan 审批、图片、模型切换、Buddy 等完整功能。任务运行时按 `ctrl+d` 或输入 `/exit`，按 `y` 保持运行并退出，按 `ctrl+c` 停止并退出，按 `esc` 取消。详见[后台会话与实时接入](docs/cli-usage.md#后台会话与实时接入)。

本机启动 `snow daemon start` 后，在聊天中输入 `/task codex 修复登录异常并补充测试` 即可委派当前工作区的任务。默认 `coding` 会提交已有改动和任务改动。用 `/task-list` 查看队列，`/task-show` 查看最近提交的任务，`/task-history` 查看历史。详见[聊天委派与查询](docs/cli-usage.md#在聊天中委派和查询本机任务)。

主任务运行时，可以输入 `/btw 刚才的测试为什么失败？` 或 `/side 这个函数有哪些调用方？`。每条侧问单独回答，工具调用和回答可以一起回看。下次侧问仍需带命令，普通消息发给主会话。

在聊天中输入 `/project`，按名称或路径搜索本地 Git 仓库，按 `enter` 在所选仓库开启新会话。首次扫描后复用缓存，新建或移动仓库后可在选择器中按 `ctrl+r` 刷新。经 `/project` 换过目录再退出时，shell 会停在该目录，无需额外配置。

聊天回复或 Plan 方案中出现 `mermaid` 代码块时，Snow 会生成离线预览。点击链接或将 `file://` 地址粘贴到本机浏览器，可缩放图表、复制源码或导出 SVG 和 PNG。在终端按 `ctrl+o` 也能查看源码。

在 `agent chat` 里按 `ctrl+v` 粘贴剪贴板图片。macOS 终端用 `⌘V` 插入临时 `pasted-image-*.png` 路径时，Snow 自动将它作为图片附上。可单独发送或配合文字提问。用 `←` / `→` 选中整张图片，按 `backspace` 或 `delete` 删除。请选择支持图片输入的模型。图片随会话保存在本机。

每轮完成后，主会话消息写入配置目录的 `sessions/<id>.jsonl`，由 `agent_sessions.sqlite3` 索引。备份时请同时保留两者。`agent chat` / `agent run` 均可用 `--continue` 或 `--session <id>` 恢复上下文继续对话，TUI 内用 `/resume` 浏览和恢复当前工作区历史，左右翻页、上下选行；另有 `/sessions`、`/new`、`/clear` 管理会话。

macOS 上，`agent chat` 的回复完成、轮次失败与 Goal 的达成、暂停，以及 `agent run` 的任务结束（成功或失败）都会发送系统通知：回复完成的正文是回复的简写，Goal 为状态加目标简写，工作区目录名与通知标题 `snow-agent` 不同时才附上目录名。同一聊天会话连接多个终端时，每次只由一个支持并启用通知的终端发送，重连不补发。iTerm2、Ghostty、WezTerm 与 kitty 中由终端自己发出通知，点击回到对应的终端会话（需在系统设置中允许该终端发送通知）；其余终端、tmux 与 screen 之内以及其他平台不发送通知。经管道、重定向或由其他程序拉起的 `agent run` 不通知；`SNOW_AGENT_NOTIFY=0` 可关闭。

---

## 当前边界

MCP 接入仍在规划中。此外，跨设备委派的 HTTP 配对通道为本期新交付（仅同一局域网，明文 HTTP），持续完善中。

---

## 深入了解

全部命令参数、跨设备委派完整工作流、状态机与错误处理规范，请查阅完整文档：
- [CLI 使用指南](docs/cli-usage.md)
