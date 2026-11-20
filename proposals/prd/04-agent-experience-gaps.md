# 需求 04：内置 Agent 体验缺口清单（需求索引）

来源：2026-11-20 内置 Agent Loop（v0.2.7）使用者视角多轮实测与代码走查：`agent run` 5 轮实跑 + 错误路径、`agent chat` TUI pty 驱动多轮与首跑引导屏、对照成熟编码 Agent（Claude Code / Codex CLI / OpenCode）的代码级缺口梳理。范围只含 UI 与能力；安全与围栏类需求不在清单。

本文件是需求索引：每条缺口一份独立需求文档，按下表路由。需求 01-03 来自 TUI 交付验收；需求 05-44 来自本轮调研，各文档来源行标注对应 G 编号，映射为 需求编号 = G 编号 + 4。档位按对"成为可用编码 Agent"的影响排序：P0 基础可用性、P1 高频体验、P2 增强与收尾。

## 需求清单

### TUI 展示（TUI 交付验收，已立项）

| 编号 | 需求 | 文档 | 档位 |
| --- | --- | --- | --- |
| 01 | TUI 工具调用详情展示 | [01-tool-call-details.md](01-tool-call-details.md) | — |
| 02 | 思考过程流式展示 | [02-thinking-stream-display.md](02-thinking-stream-display.md) | — |
| 03 | 轮次过程收起与只看最终回复模式 | [03-turn-collapse-final-only.md](03-turn-collapse-final-only.md) | — |

### 会话与历史

| 编号 | 需求 | 文档 | 档位 |
| --- | --- | --- | --- |
| 05 | 会话持久化与 resume/continue | [05-session-persist-resume.md](05-session-persist-resume.md) | P0 |
| 06 | 切换模型保留会话上下文 | [06-model-switch-keeps-session.md](06-model-switch-keeps-session.md) | P2 |
| 07 | 失败/取消轮次后的已写文件感知 | [07-failed-turn-file-amnesia.md](07-failed-turn-file-amnesia.md) | P2 |
| 08 | 会话历史自动压缩 | [08-history-compaction.md](08-history-compaction.md) | P2 |
| 09 | agent run 会话延续 | [09-run-session-continuity.md](09-run-session-continuity.md) | P2 |

### 上下文与模型配置

| 编号 | 需求 | 文档 | 档位 |
| --- | --- | --- | --- |
| 10 | system prompt 与项目指令注入 | [10-system-prompt-project-instructions.md](10-system-prompt-project-instructions.md) | P0 |
| 11 | token 用量统计与展示 | [11-token-usage-accounting.md](11-token-usage-accounting.md) | P0 |
| 12 | 上下文窗口预算与溢出处理 | [12-context-window-budget.md](12-context-window-budget.md) | P2 |
| 13 | max_tokens 截断识别与续写 | [13-max-tokens-truncation-detection.md](13-max-tokens-truncation-detection.md) | P2 |
| 14 | 模型参数可配置 | [14-model-params-configurable.md](14-model-params-configurable.md) | P2 |
| 27 | 支持 http 本地端点与更多协议 | [27-http-local-endpoints-protocols.md](27-http-local-endpoints-protocols.md) | P2 |
| 28 | 备选模型降级链 | [28-model-fallback-chain.md](28-model-fallback-chain.md) | P2 |
| 29 | 模型连通性自检命令 | [29-models-connectivity-check.md](29-models-connectivity-check.md) | P2 |

### 工具集

| 编号 | 需求 | 文档 | 档位 |
| --- | --- | --- | --- |
| 15 | Edit 与 Bash 工具 | [15-edit-and-bash-tools.md](15-edit-and-bash-tools.md) | P0 |
| 16 | Write 自动创建父目录 | [16-write-creates-parent-dirs.md](16-write-creates-parent-dirs.md) | P2 |
| 17 | Grep 支持正则与上下文行 | [17-grep-regex-context.md](17-grep-regex-context.md) | P2 |
| 18 | Glob 目录可见性与 mtime 排序 | [18-glob-dirs-mtime-metadata.md](18-glob-dirs-mtime-metadata.md) | P2 |
| 19 | Read 返回总行数与媒体文件支持 | [19-read-total-lines-media.md](19-read-total-lines-media.md) | P2 |

### 反馈与流式

| 编号 | 需求 | 文档 | 档位 |
| --- | --- | --- | --- |
| 20 | agent run 流式输出 | [20-run-streaming-output.md](20-run-streaming-output.md) | P1 |
| 21 | 模型请求自动重试与退避 | [21-auto-retry-backoff.md](21-auto-retry-backoff.md) | P1 |
| 22 | 轮次结束摘要（耗时/请求数/工具数） | [22-turn-summary-metrics.md](22-turn-summary-metrics.md) | P2 |
| 23 | 轮次进行中等待指示 | [23-turn-spinner-indicator.md](23-turn-spinner-indicator.md) | P2 |
| 24 | 运行中输入与消息排队 | [24-queue-input-during-turn.md](24-queue-input-during-turn.md) | P2 |
| 25 | 取消轮次的续接语义 | [25-cancelled-turn-continuity.md](25-cancelled-turn-continuity.md) | P2 |
| 26 | 失败时保留部分回复 | [26-partial-reply-on-failure.md](26-partial-reply-on-failure.md) | P2 |

### TUI 交互

| 编号 | 需求 | 文档 | 档位 |
| --- | --- | --- | --- |
| 30 | Enter 发送与多行输入 | [30-enter-to-send.md](30-enter-to-send.md) | P1 |
| 31 | 输入历史召回 | [31-input-history-recall.md](31-input-history-recall.md) | P2 |
| 32 | Esc 中断与 slash 命令 | [32-esc-interrupt-slash-commands.md](32-esc-interrupt-slash-commands.md) | P1 |
| 33 | 退出确认 | [33-quit-confirmation.md](33-quit-confirmation.md) | P2 |
| 34 | 会话区滚动键位 | [34-conversation-scroll-keys.md](34-conversation-scroll-keys.md) | P2 |

### 配置与引导

| 编号 | 需求 | 文档 | 档位 |
| --- | --- | --- | --- |
| 35 | 首跑配置引导 | [35-first-run-setup-guidance.md](35-first-run-setup-guidance.md) | P1 |
| 36 | 启动时凭据预检 | [36-startup-key-precheck.md](36-startup-key-precheck.md) | P2 |

### agent run 非交互模式

| 编号 | 需求 | 文档 | 档位 |
| --- | --- | --- | --- |
| 37 | agent run 支持 stdin 管道输入 | [37-run-stdin-input.md](37-run-stdin-input.md) | P2 |
| 38 | agent run --json 元信息 | [38-run-json-metadata.md](38-run-json-metadata.md) | P1 |
| 39 | 中断路径的 JSON 信封 | [39-json-envelope-on-interrupt.md](39-json-envelope-on-interrupt.md) | P2 |

### 可观测性与工程细节

| 编号 | 需求 | 文档 | 档位 |
| --- | --- | --- | --- |
| 40 | 日志文件与 verbose 开关 | [40-log-file-and-verbose.md](40-log-file-and-verbose.md) | P2 |
| 41 | run 路径轮次日志与关联 ID | [41-turn-logs-correlation-id.md](41-turn-logs-correlation-id.md) | P2 |
| 42 | 工作区追加目录 | [42-workspace-add-dir.md](42-workspace-add-dir.md) | P2 |
| 43 | Write 产出文件权限对齐 umask | [43-write-file-permissions.md](43-write-file-permissions.md) | P2 |
| 44 | 框架文案语言一致性 | [44-output-language-consistency.md](44-output-language-consistency.md) | P2 |

## 建议实施顺序

1. **P0 基础可用性**：15（Edit/Bash）→ 10（system prompt/项目指令）→ 05（会话持久化）→ 11（token 用量）。
2. **P1 高频体验**：20、21、30、32、35、38。
3. **P2**：其余按域推进；06、09、38 等依赖项在依赖落地后跟进。
