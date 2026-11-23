# 交互式 TUI 终端断开 CPU 空转、测试孤儿进程与 ZCode Start Plan 实测适配修复方案

## 背景

1. **交互式 TUI 在标准输入 EOF / 伪终端断开时陷入 100% CPU 死循环且不退出**：
   运行 `python -m snow_agent` 或 `snow-agent agent chat` 进入交互式 TUI（首跑配置向导或对话界面）时，一旦对端关闭伪终端 master 或标准输入到达 EOF 且进程未收到 `SIGHUP`，底层 Textual `LinuxDriver.run_input_thread` 的 `selector.select(0.1)` 对已处于 EOF 的标准输入描述符不会阻塞等待，而是立即返回可读（`EVENT_READ`），随后 `os.read` 立即返回空字节 `b""`（解码为空串 `""`）。Textual 内部 `process_selector_events` 中的 `if not unicode_data: break` 仅跳出了单次事件处理的内层 `for` 循环，外层 `while not self.exit_event.is_set():` 紧接着进入下一轮 `select` → `os.read` → `b""`，导致输入线程零阻塞空转，长期占满单核 100% CPU 且应用永不退出。

2. **交互式 PTY 测试与配对端到端测试缺少进程生命周期保底，异常中断时遗留后台孤儿进程**：
   - 首跑向导 PTY 测试以 `pty.openpty()` 创建伪终端后，通过 `subprocess.Popen(..., stdin=slave, stdout=slave, stderr=slave, start_new_session=True)` 启动 `python -m snow_agent`。`start_new_session=True` 在子进程中调用 `setsid()` 脱离了原控制终端，但未将伪终端 `slave` 设为新会话的控制终端，导致子进程无控制终端（`ps` 中 `TTY` 为 `??`）。在 macOS / POSIX 下，由于 `slave` 不是控制终端，父进程异常退出或关闭 `master` 时内核不会向子进程组发送 `SIGHUP`，子进程遂成为 `launchd (1)` 下的孤儿进程并立即触发上述 100% CPU 死循环。
   - 跨设备配对端到端测试在测试体内启动被调用方 `daemon` 后，仅在测试函数末尾调用 `daemon stop`，fixture teardown 只删除临时配置目录、未在测试中途失败时保底终止该 `daemon`，导致失败用例把 `snow_agent.runtime.daemon` 遗留在后台。

3. **ZCode 委派在账号存在真实生效的 Start Plan 权益时无法启动**：
   此前开发时账号无活动 Start Plan 权益，仅以离线假数据覆盖。在真实生效的 Start Plan 套餐（如 `zcode-v3-start-plan-wk-1120`）下实测暴露出三处阻断，导致 `delegate targets` 探针与 `delegate submit --agent zcode` 均失败：
   - `/api/v1/zcode-plan/billing/balance` 真实返回的 `capabilities` 为小写 `"model:glm-5.3-flash"`（`show_name` 为 `"GLM-5.3-Flash"`），而内置目录 `zcode-builtin.json` 中的模型 ID 为 `"GLM-5.3-Flash"`，运行时桥接按大小写精确匹配目录失败并报错 `The task model is not in the native catalog`；
   - `zcode.cjs` 对 `*.z.ai` 域名（`https://zcode.z.ai/api/v1/zcode-plan/anthropic`）且 `access.type === "api-key"` 的供应商会启用客户端签名凭据解析（只接受两段式 `<id>.<secret>` 或 `project_access` JWT），直接将三段式 `zcodejwttoken` 作为 `access.apiKey` 传入会在发起请求前抛出 `invalid-config`；
   - 无头启动 `zcode.cjs` 时未注入 Desktop 包版本号 `ZCODE_APP_VERSION`，导致请求头 `User-Agent` 退化为 `ZCode/unknown` 且缺少 `X-ZCode-App-Version`，被 Start Plan 网关以 `HTTP 405 / code 3012`（`This client is not supported. Please use the official ZCode client.`）拒绝。

## 目标

交互式 TUI 在标准输入 EOF 或伪终端 master 关闭时能够主动干净退出，不再产生 100% CPU 空转；测试套件在正常结束或异常失败时均不会遗留孤儿 TUI 或孤儿 daemon 进程；ZCode 委派在真实生效的 Start Plan 权益下能正确完成目录模型匹配、鉴权与请求，顺利执行探针与委派任务。

## 需求

1. **交互式 TUI 标准输入断开 / EOF 自动退出**：
   - 首跑配置向导与聊天 TUI 运行期间，当标准输入到达 EOF、伪终端 master 被关闭或底层读取抛出终端断开 I/O 错误时，TUI 必须停止对失效输入描述符的空转轮询并干净退出进程，不得陷入 CPU 忙等循环。
   - 正常交互输入、快捷键、命令与现有退出码语义保持不变。

2. **PTY 测试与配对端到端测试的孤儿进程防护**：
   - PTY 测试启动的子进程在父进程关闭伪终端 master 或测试 fixture 退出时必须能够可靠终止；即使子进程未收到显式清理调用，关闭 master 后子进程也必须在有限时间内自行退出，不得残留为 `launchd` 下的后台进程。
   - 配对端到端测试 fixture 的 teardown 必须保底停止测试期间启动的 `daemon` 进程，确保用例在中途断言失败或异常退出时不会在后台残留监听端口的 `snow_agent.runtime.daemon`。

3. **ZCode Start Plan 真实权益下的模型匹配与请求连通**：
   - Start Plan 可用模型从余额接口解析时，须与内置目录模型 ID 做大小写无关的规范化对齐（如 `"model:glm-5.3-flash"` 归一到目录中的 `"GLM-5.3-Flash"`），并同时兼容 `show_name`。
   - 生成的任务专属 Start Plan 供应商配置与运行环境必须满足 `zcode.cjs` 的客户端签名凭据校验及 Start Plan 网关的官方客户端版本头校验，使无头 `zcode.cjs` 能使用 Start Plan 令牌直接请求 `https://zcode.z.ai/api/v1/zcode-plan/anthropic` 并成功返回，且凭据材料仍只保存在 0600 私有临时配置中、不泄漏到 `zcode-model.json` 或标准输出/错误。

**同步审视测试与文档 harness**：调研当前测试 harness 和文档 harness 是否包含会维持、校验或重新生成与本次需求相违背内容的规则、断言或基线；如有冲突，方案必须把相应调整纳入需求和验收范围，不能只要求修改业务实现。未发现冲突时不虚构额外工作，且仍遵守本方案不预设具体文件和改法的边界。

## 验收标准

1. **伪终端 master 关闭不空转、不残留**：在伪终端下启动 `python -m snow_agent`（无论停留在首跑向导还是聊天界面），当父进程直接关闭伪终端 master 而不显式发送 `SIGKILL` 时，子进程在数秒内自行退出，不会继续存活并占用 100% CPU。
2. **测试异常退出无孤儿进程**：运行首跑 PTY e2e 与配对 e2e 测试（含模拟用例中途失败触发 teardown），测试结束后系统中无残留的 `snow_agent` TUI 或测试 `snow_agent.runtime.daemon` 进程。
3. **ZCode Start Plan 真实与离线链路通过**：
   - 离线边界测试覆盖小写 `model:glm-5.3-flash` capability 归一到目录模型 ID `GLM-5.3-Flash`，以及生成的 Start Plan 配置与环境变量满足无头调用要求；
   - 在当前具备活动 Start Plan 权益的本机环境下，`snow-agent delegate targets` 中 `zcode` 的 `ping` 探针通过并显示选用 `account:bigmodel-start-plan/GLM-5.3-Flash`（`Start Plan: available`）。
4. **全量回归与文档同步**：相关单元、组件与端到端测试全部通过，受影响的文档同步更新。
