# Snow-agent 产品路线图（薄索引）

- **权威叙事**：[agent-product-blueprint.md](./agent-product-blueprint.md)（愿景 · 能力宇宙 · 成熟度 · 分阶段蓝图 · Snow 叠加 · 非目标）。
- **证据附录**：[opencode-capability-evolution.md](./opencode-capability-evolution.md)。
- **基线**：`XiaodongTong/snow-agent` `origin/main` @ **`1ba925c`**；行业信号 OpenCode tip **`dc390b6`** / **v2.4.2**。
- **本文件职责**：只做阶段入口与提案挂钩；**不**重复能力宇宙全文，**不**充当差距短名单。

历史文件 [`opencode-gap-roadmap.md`](./archive/opencode-gap-roadmap.md) 已废黜为权威，仅供考古。

---

## 阶段索引（详述见主蓝图 §6）

| 阶段 | 名称 | 主覆盖轴 | 一句话结果 | 提案入口建议 |
| --- | --- | --- | --- | --- |
| **S0** | 编排腿基线加固 | #14 | 六目标/配对「已交付」与实测对齐 | `proposals/` · delegation 补测与契约 |
| **S1** | 本机编码闭环 + 权限 | #3 #4 | 不委派也能改旧文件并跑测；危险动作可配置 | Edit/Shell/Permissions |
| **S2** | 可运营会话 + 压缩 | #6 #8 | 重启续跑；长任务 compact | Session store / Compaction |
| **S3** | 交互控制产品化 | #7 | Steer · Queue · Stop 正交（≠ Task-FIFO） | Session inbox / Delivery |
| **S4** | 可扩展运行时 | #11 + 外联 | MCP Client + WebFetch 等 | MCP client |
| **S5** | 多角色 × 多 Agent | #5 #10 #14 | Plan/Build/Explore；subagent；MCP Server；内置→委派接力 | Agents / Subagent / mcp serve |
| **S6** | 自动化与 Ops | #13 #15 | Job + config + doctor | job / doctor |
| **S7** | 回退与生态纵深 | #12 + 选配 | Snapshots/Undo；按需 Goal/Plugins | snapshots |

依赖总图与「为何此序」→ 主蓝图 **§7**。  
Plan mode 专题 → 主蓝图 **§8**。  
Steer/Queue 定位 → 主蓝图 **§9** + 演进附录 **§0**。  
刻意非目标 → 主蓝图 **§11**。

---

## 开提案时的最小检查单

1. 落在哪一轴？（主蓝图 §2）
2. 当前成熟度档位 M0–M3？（§5）
3. 前序阶段退出标准是否已满足？（§6–§7）
4. 是否误把 Task-FIFO / 全屏 TUI / 取代委派写进范围？（§11）
5. 证据是否需要回链演进附录的 release/源码锚？

---

## 今日投影速查（细节 → 主蓝图 §4）

| 腿 | 状态摘要 |
| --- | --- |
| **编排腿** | 六目标委派、daemon、coding/free、host 配对已交付；Router/Job/MCP 未做 |
| **内置腿** | 模型+循环+Skills+只读/新建文件已交付；Edit/Shell/Permissions/Modes/持久会话/Steer/Compaction/MCP 未齐 |

定位句：Snow = 跨 Agent/跨设备编排运行时 + 逐渐成熟的可选内置 Agent。
