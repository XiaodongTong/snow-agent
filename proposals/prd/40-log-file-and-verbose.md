# 需求 40：日志文件与 verbose 开关

来源：PRD 04（内置 Agent 体验缺口清单）G36，2026-11-20 多轮实测与代码走查。

## 现状与问题

- 日志 handler 直写 stderr，级别仅由环境变量 `SNOW_AGENT_LOG_LEVEL` 控制（`core/logutil.py:18-41`）；根命令选项无 `--verbose/--debug`（`core/capabilities.py:129-140`）。
- 没有日志文件落地，进程退出后排查只能依赖终端回滚；对照 Claude Code / Codex 均有日志文件供事后排查。
- 待核实：TUI 全屏接管下 stderr 通道的表现尚不确定，需先验证再决定 TUI 场景的 stderr 处理方式。

## 需求

1. 根命令新增 `--verbose` 开关：将日志级别提升为 DEBUG，优先级高于 `SNOW_AGENT_LOG_LEVEL`。
2. 新增 `--log-file PATH` 选项：日志同时写入指定文件（含时间戳与级别）；文件不存在则创建，父目录不存在时报参数错误。
3. 默认行为（两个选项均未给出）与现状完全一致：仅 stderr、级别由环境变量控制，不默认产生日志文件。
4. 在上述待核实项查清之前，TUI 场景不改 stderr 行为，文件日志作为 TUI 下的主要排查通道。

## 验收

- `snow-agent agent run --verbose --task "…"` 的 stderr 出现 DEBUG 级日志；不加 `--verbose` 时级别与现状一致。
- `--log-file /tmp/snow.log` 执行后文件存在且含时间戳与级别字段；未加该选项时不产生日志文件。
- `SNOW_AGENT_LOG_LEVEL` 与 `--verbose` 同时存在时以 `--verbose`（DEBUG）为准。

## 非目标

- 不做日志轮转、压缩与自动清理策略。
- 不改现有日志事件的内容结构与脱敏规则。
