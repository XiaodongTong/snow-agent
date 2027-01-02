<p align="center">
  <img src="https://raw.githubusercontent.com/XiaodongTong/snow-agent/main/docs/assets/logo.svg" alt="snow-agent" width="150">
</p>

<h1 align="center">snow-agent</h1>

<p align="center">跑在终端里的开源编码 Agent：自己会干活，也会把活派给其他 Agent。</p>

<p align="center">
  <a href="https://pypi.org/project/snow-agent/"><img alt="PyPI" src="https://img.shields.io/pypi/v/snow-agent?color=38bdf8"></a>
  <img alt="Python" src="https://img.shields.io/badge/python-3.10%2B-38bdf8">
  <a href="https://github.com/XiaodongTong/snow-agent/blob/main/LICENSE"><img alt="License" src="https://img.shields.io/badge/license-MIT-38bdf8"></a>
</p>

## 它是什么

`snow-agent`（命令行叫 `snow`）是一个装好就能用的终端 AI 编码 Agent。

用你自己的 API Key，想用哪家的模型就配哪家。它能在你的项目里读代码、改文件、跑命令、查网页。你可以让它先出方案、批准后再动手；也可以丢给它一个目标和验收命令，让它自己迭代到测试通过。聊到一半换模型、插话改方向、关掉终端回头再接着聊，都行。

已经在用 Codex 或 Claude Code？snow 不绑定任何一家：模型随时换，任务也能派给本机的其他 Agent 排队干，执行、自测、提交都不用你盯着。

不依赖任何 Agent 框架。想看清一个编码 Agent 内部怎么运转，直接读源码。

## 特色

- **换模型不掉上下文**\
  OpenAI 与 Anthropic 两种协议都接，第一次运行的向导里就能选 DeepSeek、智谱、Kimi、OpenAI 等 30 余家供应商，也能指向自建端点。对话中途 `/model` 切换模型和思考强度，跨协议也保留上下文。

- **Plan / Auto：先出方案，批准再动手**\
  `shift+tab` 切到 Plan 模式，Agent 只读调研、向你提问、提交方案；你批准后，它才切回 Auto 开始改代码。

- **Goal：给个目标，自己迭代到达标**\
  `/goal` 让 Agent 自己跑「实现 → 跑验收命令 → 换一个只读的评审者挑毛病 → 修正」的循环，直到全部通过。轮数、停滞次数、时长都有上限，随时可以暂停介入。

- **Buddy 导师：没讲明白时，自动补课**\
  输入 `/buddy` 开启后，主回复没讲透、漏了前提，或者一段流程画图更清楚时，导师会自己判断要不要出场：一两句话点破关键，讲流程时配一张 Mermaid 图。`/ask` 可以直接提问，角色也能自己定义。

- **Mermaid 图，点开就能看**\
  回复和方案里的 Mermaid 代码块会生成离线预览页，点一下链接就能在浏览器里缩放、导出 SVG / PNG，不需要任何服务。

- **会话不丢，长对话不降智**\
  每轮对话都存到本地，关掉终端后台照跑，回来再接入。上下文快满时，自动把过时的工具输出压成摘要，还会对照原始记录核查摘要有没有跑偏，原文随时能翻回去看。被限流或额度用尽，恢复后原地续接。

- **一个终端，调度所有 Agent**\
  任务派给本机的 Codex、Claude Code 等 7 个目标，同一项目严格串行，Agent 自测后由 snow 核对并提交 Git。

## 安装

独立包覆盖 macOS Apple Silicon（M1 及更新机型）、Linux x86_64（glibc，Ubuntu 22.04 构建基线）和 Windows x64。安装后可运行 `snow` 或 `snow-agent`。

### npm（Node.js 20+）

```bash
npm install -g snow-agent
snow --version
```

### macOS 和 Linux（免 Python、免 Node.js）

```sh
curl -fsSL https://github.com/snow-ai-labs/snow-agent/releases/latest/download/install.sh | sh
```

如果安装器新增了 PATH 配置，打开新终端后运行 `snow`。

### Windows PowerShell（免 Python、免 Node.js）

```powershell
$installer = [IO.Path]::GetTempFileName(); try { Invoke-WebRequest -UseBasicParsing -Uri 'https://github.com/snow-ai-labs/snow-agent/releases/latest/download/install.ps1' -OutFile $installer; & ([ScriptBlock]::Create([IO.File]::ReadAllText($installer))) } finally { Remove-Item -LiteralPath $installer }
```

在 Windows 10 1903 及以上版本或 Windows 11 上，使用 Windows Terminal 和 PowerShell 7 或 Windows PowerShell 5.1。代码委派和 worktree 需要 Git for Windows。内置 Agent 通过 PowerShell 执行命令。

### PyPI 和手动下载

PyPI 安装需要 Python 3.10 或更高版本，也适用于 Windows ARM64。[1.7.5 已发布至 PyPI](https://pypi.org/project/snow-agent/1.7.5/)。

```bash
pip install snow-agent
snow --version
```

Windows 上也可运行 `py -m pip install snow-agent`。Python 安装使用 IANA 时区名时，若系统缺少时区数据，可运行 `py -m pip install tzdata`。

手动安装可到 [GitHub Releases](https://github.com/snow-ai-labs/snow-agent/releases) 下载对应压缩包和 `SHA256SUMS.txt`，核对后完整解压，再把解压目录加入 PATH。

用原渠道升级。npm 使用 `npm install -g snow-agent@latest`，脚本安装重跑安装命令，PyPI 安装使用 `snow upgrade`。

## 三分钟上手

```bash
snow
```

第一次运行进入向导：选供应商、填 API Key、选模型。然后就可以聊了：

- 直接说需求，它读代码、改文件、跑命令，过程实时可见，`ctrl+o` 展开细节
- `shift+tab` 进 Plan 模式，只调研不改代码，方案批准后再动手
- `/goal --check "pytest -q tests/test_auth.py" 让 tests/test_auth.py 通过`，让它自己迭代到达标
- `/model` 换模型，`/resume` 回到历史会话，`/btw 问题` 在任务运行中插一句

不开交互界面也能用：

```bash
snow -p '总结 notes/ 并写入 summary.md'
snow -p --goal < goal.md --check 'pytest -q'     # 迭代到检查与评审都通过
snow -p --continue '接着刚才的结论继续'
```

## 权限与安全

- Plan 模式只读：写文件和执行命令都会被拒绝，可以放心让它先调研。
- Auto 模式下工具直接执行，命令以你当前的系统用户权限运行，没有逐条确认。
- 按内置规则，Agent 提交 Git 或启动常驻服务前会先征得你的同意。这是写在系统提示里的约束，不是技术拦截。

## 把任务派给其他 Agent

```bash
snow daemon start                                       # 启动后台调度，关掉终端也在跑
snow delegate targets                                   # 本机有哪些 Agent 可用
snow delegate submit --cwd . --agent codex --title '登录页支持 SSO' --file plan.md
snow task list                                          # 进度；task show / append / pause / resume
```

同一项目上的任务严格串行：前一个自测、提交之后，后一个才在干净的代码上开始。不想让它提交 Git，加 `--workflow free`。daemon 启动后，在 Auto 模式的聊天里输入 `/task codex 需求描述` 也能直接派活。

## 已支持的 Agent

`snow delegate targets` 一键检测本机已安装且可用的 Agent：

| `--agent` | 工具 | 说明 |
| --- | --- | --- |
| `snow` | 内置 Snow Agent | 沿用上次保存的模型与思考档位 |
| `codex` | Codex CLI | 关闭审批与沙箱，全权限执行 |
| `claude-code` | Claude Code CLI | 复用本机登录态 |
| `opencode` | OpenCode CLI | 自动识别凭据与模型 |
| `antigravity` | Antigravity CLI (`agy`) | 全权限执行，建议在独立沙盒仓库中使用 |
| `zcode` | ZCode Desktop | 经桌面端无头执行，账号运行时当前需要完整的 macOS 桌面端，非标准位置可设置 `SNOW_ZCODE_CJS_PATH` |
| `cursor` / `grok` / `grok-build` | Grok Build 或 Cursor Agent CLI | 三个名字共用一个目标，本机装了哪个就用哪个；`grok login`、`XAI_API_KEY` 或 `CURSOR_API_KEY` |

为了无人值守，Codex、Claude Code 等外部 Agent 都以全权限运行，请只在可信仓库里委派。

## 更多能力

- Skills：项目 / 全局 / 内置三层，`/名字` 直接调用
- 会话内子 Agent（`explore`、`browser`、`general`，可自定义）
- 需要时用 `/worktree` 把改动隔离在独立的 Git worktree 里，不碰你当前的工作目录
- 截图直接 `ctrl+v` 贴进对话
- 任务运行中随时插话改需求，或排队下一条
- 浏览器自动化：复用日常 Chrome / Edge 的登录态
- 联网工具 WebFetch / WebSearch，macOS 桌面通知
- 自动读取项目里的 `AGENTS.md`，也支持自定义聊天规则
- 定时任务 `job`、一键体检 `doctor`
- 对 AI 友好的命令行：别的 Agent 不用装任何插件，靠逐层 `--help` 就能学会用，结果可以输出 JSON

## 当前边界

- MCP 接入仍在规划中。

## 深入了解

- [CLI 使用指南](docs/cli-usage.md)：全部命令、按键、工作流与错误处理
- [AI Native 与统一能力接口](docs/ai-native-capabilities.md)
- [跨 Agent 任务委派与协同架构](docs/design.md)

## 许可证

[MIT](LICENSE)
