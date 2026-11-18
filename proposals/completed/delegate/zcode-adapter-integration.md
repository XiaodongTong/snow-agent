# ZCode 委派执行目标接入实施方案

## 1. 需求与授权

在已交付的 Codex / OpenCode / Claude Code / Antigravity 四目标本机闭环基础上，接入 ZCode Desktop 内置 CLI（`zcode.cjs`）作为第五个委派执行目标，端到端无人值守完成实现 → 测试 → 文档 → 独立审查 → commit → 委派 Antigravity 独立走查。本文是 [agent-adapter-integration.md](agent-adapter-integration.md) 系列的第五目标实施方案，边界声明对齐前例。

边界（与主方案一致）：

- 首期范围：one-shot `--prompt`/`--json` + `--attach` + `--resume` + SIGTERM 取消；`--target` 原生目标循环与 `app-server` 长驻协议不做（调研报告第 8 节列为二期）。
- 通用骨架语义不变，只允许为接入做必要扩展（`AgentStartSpec.attach` 可选字段）。
- `delegate targets` 只列已交付且当前设备探测通过的目标；本机（ZCode.app 3.18.2 / CLI 0.17.1）验收通过后注册。
- 对 `~/.zcode` 只做只读探测；无头子进程只用一次性沙盒仓库。

## 2. 调研依据与差异要点

差异以实测调研报告为准：[zcode-cli.md](../docs/agent-delegation-research/zcode-cli.md)（CLI 无头链路 E1–E9，本报告是 ZCode CLI 行为的唯一事实源）、[zcode.md](../docs/agent-delegation-research/zcode.md)（桌面形态补充）。接入前的本机冒烟（2026-11-15）补充验证：

| 项 | ZCode 内置 CLI（本机 0.17.1，调研基线一致） |
| --- | --- |
| 启动 | `node <zcode.cjs> --cwd <项目> --mode yolo --json --prompt <指令>`，prompt 走 argv；`--mode yolo` 显式传（防默认漂移）；`zcode.cjs` 经候选路径动态发现（App 升级会替换产物），非标准安装用 `SNOW_ZCODE_CJS_PATH` 指定 |
| 方案输入 | 方案快照经 `--attach` 注入新会话轮（续接轮不重附，会话上下文已含方案）；yolo 模式实测可读 cwd 外文件、可写任务目录（冒烟：读 attach 附件 + 写 `/tmp` 任务目录成功） |
| 会话 ID | stdout 是轮次结束时打印的**单个 JSON 信封**（sessionId/response/usage/projection），无逐事件流；会话 ID 仅在轮次结束时可知 |
| 续接 | `--resume <session-id>`（须完整 id；冒烟跨进程 resume 成功） |
| 终态语义 | exit 0 + 信封仅为轮次结束；信封无业务成败字段，Snow Validate 是唯一完成判据 |
| 取消 | 对进程组 SIGTERM → SIGKILL（冒烟 1.6s 干净退出，stderr 单行 `Error: Turn was cancelled. (traceId: …)`，无孤儿）；取消轮无信封 |
| 模型 | CLI 无 `--model` 参数，跟随账号默认；`delegate targets` 输出受限说明 `zcode headless via bundled CLI; model fixed to account default; path drifts with app updates` |
| 登录/套餐探针 | `~/.zcode/v2/credentials.json` 存在性（不读内容）；`coding-plan-cache.json` 的 `entryStatus.items` 静态判读（任一条目 `available` 即通过；文件缺失视为未知不拦截）；最后一步最小 ping 探针（一次真实无头轮次，实测约 2 万输入 token） |
| 版本门槛 | `doctor` 输出 `version:`，接受 0.17.x（基线 0.17.1），基线外探测拒绝 |

## 3. 实现方案

### 3.1 Adapter 与骨架扩展

- 新增 `adapters/zcode.py`，导出 `AGENT_NAME` / `probe()` / `Adapter` / `STOP_SEQUENCE`（SIGTERM→SIGKILL，与默认阶梯一致，显式声明）。进程对象复用 `adapters/_process.py` 的 `JsonlProcess`（prompt 通道为 argv、`prompt_stdin=False`，同 antigravity），并覆写 stdout 读取：按行尝试解析 + 进程退出后整段合并解析，兼容单行与多行信封。
- `core/agent_adapters.py`：注册表增加 `zcode`；`ProbeResult` 增加可选 `note` 字段（`delegate targets` 的受限说明，仅 zcode 设置）；`AgentStartSpec` 增加可选 `attach` 字段（方案快照路径，worker 从任务 `input_path` 填充，仅 zcode 消费——codex 的任务目录授权走 `--add-dir`，其余目标由 prompt 内绝对路径交付，均不受影响）；`native_viewer` 增加 zcode 指引（CLI 无只读导出，指引 TUI resume + 会话数据位置）。

### 3.2 测试设施

- 复用共享假 CLI 行为核心：新增 zcode 契约垫片（conftest `PYFAKE_ZCODE_SHIM`），以假 `node` 执行器 + 假 `zcode.cjs` 文件 + `SNOW_ZCODE_CJS_PATH` 注入；doctor/ping 探针与任务轮次分别应答，信封在轮次结束时单行输出。
- `tests/test_delegation_loop_zcode.py` 绑定共享场景矩阵（21 场景）；信封契约的两个真实差异单独建模：零事件轮次不宣布会话（续接只能新开轮次）、Worker 崩溃收养后信封随死亡进程管道丢失（commit 阶段按 `no_session_to_resume` 阻塞，与早宣布会话的四家不同）。
- probe 单测覆盖 binary/runtime/version/login/plan/ping 六项检查的通过与拒绝分支（override 指向缺失文件、node 缺失、版本漂移、doctor 无法解析、未登录、套餐无可用条目、缓存缺失不拦截、ping 失败）。

### 3.3 真实闭环验收

probe 六项真实通过（含真实 ping 探针）；真实登录态下：单任务闭环（implement 上报 → Snow 独立验证 → commit 阶段 resume 同一真实会话受控提交）、运行中取消（无残留变更、无孤儿进程）、跨进程 resume。

## 4. 交付标准

1. zcode 假 CLI 场景矩阵纳入 pytest 且全仓测试（含既有四目标用例）不回归。
2. 真实闭环验收通过；存在具体阻碍则不注册，阻碍与证据写入文档。
3. 文档同步：AGENTS.md、README.md、docs/cli-usage.md、docs/cli-command-architecture.md、docs/design.md、docs/agent-delegation-research/README.md 能力矩阵与接入现状。

## 5. 验收结果（2026-11-15，本机）

- 冒烟：probe 6/6 通过（真实 doctor + 凭据 + 套餐 + ping）；最小无头任务（hello.txt 落盘 + exit 0 + 信封 sessionId）；跨进程 resume 回答正确；SIGTERM 取消 1.6s 干净退出；`--attach` + cwd 外任务目录写入成功。
- 真实闭环：`t-1045c6f79cd3f5be`（greet 改返回值 + 测试同步）完整跑通 —— implement 上报 accepted → Snow 复跑 pytest passed → commit 阶段 `--resume sess_091daf99…` 受控提交 `2505abb → b0de824`（提交信息 `feat: greet 返回值追加感叹号`），仓库树干净。运行中取消 `t-abb6048a3ec29d79` → cancelled，无残留变更、无孤儿 zcode 进程。
- 假 CLI 场景矩阵 21 项 + probe 单测 9 项全绿；全仓测试通过（吸收审查修复后复跑确认）。
- `delegate targets` 五目标全部可用，zcode 附受限说明。
- 已知摩擦（非缺陷，与前例方案同口径如实记录）：agent 自验运行 pytest 产生的未跟踪 `__pycache__`/`.pytest_cache` 会在 preflight/validate/finalize 的仓库干净检查处阻塞，需按提示清理后 `task resume`；沙盒仓库建议配置忽略规则。取消中断点语义：agent 已落盘后被取消的任务先停在 `blocked/cancel_residual_changes`，回滚残留并 resume 后到达 `cancelled`。

## 6. 独立审查与吸收（2026-11-15）

三路独立审查（code review / 调用方功能验证 / 文档与测试 harness 核查）。功能验证 5/5 PASS（targets 列表与受限说明、真实闭环、取消、adapter 级续接与截断 id 报错形态、结构化错误）。code review 吸收的修复：

- **P1（ping 探针进程组失控）**：ping 探针原经 `run_probe` 跑真实 agent 轮次——超时只 SIGKILL 直接子进程，CLI 的工具子进程同组残留，且轮次跑在调用方任意 cwd。已改为独立进程组 + 一次性 scratch cwd + 超时 SIGTERM→SIGKILL 阶梯（与 Worker 同款）。
- 采纳的 P2：方案快照缺失由静默跳过 `--attach` 改为 `agent_start_failed` 快速失败；`native_viewer` 提示语删除未实测的「打开 TUI」断言；文档补「套餐缓存缺失视为未知」与 ping 兜底；模块 docstring 注明 bundle 发现当前仅覆盖 macOS 安装路径；stdout 解析注释写明「整段 stdout 即单一信封」的契约假设。

驳回/记录不改的 P2：`_version_supported` 的 unrecognized 分支在 probe 路径不可达（正则预筛后传入）——保留为防御性代码；信封型目标在孙进程继承 stdout 延缓 EOF 时 session 持久化延迟——已被建模的骨架语义（崩溃收养场景），非错误行为。

文档与测试 harness 核查吸收的修复：docs/design.md「待验证和确定」拆分 zcode 真实产品验收口径（真实验收覆盖单任务闭环、运行中取消与跨进程续接；同项目串行、漏报补报、无变更结项属脚本化替身验收，不与四家 CLI 的真实验收清单混同）；本方案两处 `## 6` 重复编号顺延为 `## 7`；`tests/_agent_matrix.py` 与 `tests/conftest.py` 的模块注释补入 zcode（原文仍写三家）。核查确认 zcode 假 CLI 场景矩阵 21 项与 probe 单测 9 项全绿，既有 opencode 套件无回归。

## 7. 遗留项（不在本次范围，待真实环境补测）

- 退出桌面 App 后无头 CLI 是否独立可用（调研 3.9 节列为上线前必补验证；本次实测全程桌面 App 运行中）。
- 登录过期与 429/额度耗尽的真实报错形态（probe 的 ping 探针可暴露登录态失效，但 mid-run 失败分类未实测）。
- SSH 双机提交（跨设备形态沿用既有 SSH 短请求转发，未做真实远端验收）。
- `--target` 原生目标循环与 `app-server` 长驻协议（调研第 8 节二期）。
