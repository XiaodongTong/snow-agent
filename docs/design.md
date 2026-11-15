# 产品与架构

面向人和 Agent 的接口设计原则见 [AI Native 与统一能力接口](ai-native-capabilities.md)。

## 目标

在本地连接不同的 Agent，让一个 Agent 能向另一个 Agent 委派工作、获取执行结果，并继续统筹后续任务。任何具备适当调用能力的 Agent 都可以发起委派，不预设某个产品始终担任主 Agent。

执行方优先考虑具备非交互接口的 CLI Agent，复用各自正常的登录与权限机制。项目不限定于某一家 Agent 或模型服务。

## 核心流程

1. 发起方提交任务、目标 Agent 和工作上下文。
2. 系统创建任务并尽快返回标识，由独立执行过程运行任务。
3. 执行方按契约上报实现完成，系统核验后进入提交阶段；提交完成后再次上报，系统核对 Git 与进程状态再结项。
4. 发起方通过任务查询获取阶段、验证结论、提交哈希和原生会话引用，按需取消或处理阻塞后恢复。

任务执行时间不应依赖一次长时间阻塞的工具调用。原生 Agent 一轮结束不等于业务完成；Snow 必须核验完成上报、项目验证和 Git 提交，才能把任务标记 completed 并启动下一个方案。发起方仍可基于这些证据做进一步验收。

## 架构方向

```text
发起方 Agent / 用户
        │
  CLI（delegate / task）
        │  本地调用 / SSH 短请求转发（snow-agent _rpc）
        ▼
 Task Daemon（单实例调度；SQLite Task Store 是唯一状态真相）
        │ 按队列领取
        ▼
 任务 Worker（独立进程；持有项目/仓库锁与 Agent 进程组）
   │                      │
 Agent Adapter         阶段核验 / 受控 Git
 （首期 Codex）             ▲
   │                      │
 目标 Agent ── 任务 IPC 上报（socket + token）──┘
```

- **入口**：`delegate submit/targets` 与 `task list/show/cancel/resume/report` 已交付。调用按 `--host` 路由：本地直接读写执行核心，跨设备经 SSH 短请求转发到执行端 `snow-agent _rpc`（一次一个 JSON 请求与响应，重试复用同一 request id，由执行端按幂等键去重；模拟传输已验证）。MCP 接入后续交付。
- **Task Daemon**：单用户单实例调度器。任务真相只在 SQLite Task Store；daemon 每个周期先恢复 worker 已死的任务，再按队列为每个可执行任务启动独立 Worker 进程。`daemon stop` 只停止调度：运行中的 Worker 保留项目锁并完成当前轮次。
- **Worker**：每个活动任务一个独立进程，先取得项目/仓库文件锁再经 SQLite 比较更新领取任务（锁竞争时任务保持 queued 由 Daemon 重试），持有 Agent 进程组、任务 IPC（本地 socket 与轮次 token），经同一 Core 事务写执行端 SQLite。Worker 死亡后的处理走统一恢复决策表：依据持久记录判定 hold（worker 仍存活）、requeue（从核实阶段续接，含提交意图与 Git 实际提交的唯一匹配回收）或 blocked（需人工核实）。
- **Loop**：正常轮次结束但漏报时，Worker 在同一原生会话内有限续接补报；每阶段连续自动补报最多 2 轮且共享阶段期限，人工 resume 授权新轮次并刷新期限，超限或真实失败转 blocked。自主循环（超出漏报补报的规划与重试）未实现。
- **Router**：未实现。目标由调用方在 `delegate submit --agent` 显式选择；自动路由策略待确定。
- **Agent Adapter**：已交付 Codex Adapter（probe 启动前探测、start 新会话、resume 续接、轮次事件观察与受控停止）：新会话以 `codex exec --json --sandbox workspace-write` 启动，续接用 `codex exec resume <session-id>` 回到同一会话；业务完成判定留在 Core 工作流。其他 Agent 依据独立调研逐个验收接入，不提前列入目标。

Daemon 与 Worker 是独立进程；Loop 内嵌于 Worker，Adapter 接口与业务完成核验分离，CLI/MCP/未来 Snow Agent 复用同一 Core。任务状态、轮次、回报、验证、提交意图与会话引用持久化在执行端 SQLite；日志不得包含凭据、令牌或用户消息正文。

## 设计重点

- **任务生命周期**：明确提交、运行、完成、失败和取消等状态，以及异常退出后的可观察结果。
- **结果回收**：区分执行状态、结果和验收结论；调用方离开后仍应能查询已保存的结果。
- **长任务**：等待操作应有界，等待结束不意味着任务终止；进度通知不应被当作所有客户端都能延长调用时限的保证。
- **工作区与权限**：并行修改同一项目时需要考虑隔离和冲突；执行应遵循目标 Agent 的权限机制。
- **会话与交接**：新建执行会话和接入已有会话是不同能力；完成通知也不等于自动恢复发起方的推理。

## 待验证和确定

- 真实 Codex 产品环境（订阅登录、真实事件流、沙盒行为）下的无人值守闭环验收；现有自动化验收以脚本化 Codex 替身驱动真实的 daemon/Worker/SQLite/IPC，不能替代真实产品行为验证。
- 各目标 Agent 的非交互执行、状态、取消和会话恢复接口，以及不同版本的实际限制。
- 能否向桌面应用已有会话派活并接收结果；不能假设 CLI 与桌面端共享会话。
- 崩溃恢复决策表（Worker/Agent 崩溃、漏报轮次、提交意图与 Git 实际提交的匹配回收）已实现并经单元与闭环测试验证；真实长时间运行与重叠工作区的恢复、互斥仍需实际验收。
- 后续 Router 如何选择目标，漏报补报之外的自主循环由谁驱动，以及完成后如何主动通知或恢复发起方。
- 后续 MCP 与新增 Adapter 对现有 Core 契约的复用与验收。
