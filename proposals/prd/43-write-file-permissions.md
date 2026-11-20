# 需求 43：Write 产出文件权限对齐 umask

来源：PRD 04（内置 Agent 体验缺口清单）G39，2026-11-20 多轮实测与代码走查。

## 现状与问题

- 实测：Write 创建的 `summary.md` 权限为 `-rw-------`（600），同一工作区用户手工创建的文件为 644；脚本与同组其他用户无法读取 Agent 产出。
- 根因：Write 经 `tempfile.mkstemp` 落盘（`core/agent_tools.py:977`），mkstemp 固定以 600 创建，`os.replace` 成最终文件后未按 umask 调整权限位。
- 对照：常规 CLI 工具创建文件遵循 umask（如 shell 下 `touch` 在默认 umask 022 得到 644）。

## 需求

1. Write 落盘最终文件时按进程 umask 设置权限（`0o666 & ~umask`），使产出文件权限与用户在该目录手工创建文件的默认结果一致。
2. 保持现有原子替换机制不变：仍经同目录 `mkstemp` 暂存 + `os.replace`，仅对最终文件补齐权限位；替换失败不留残留文件的现有行为不变。
3. Write 只创建新文件、拒绝已存在目标的语义（`already_exists`）不变，权限对齐仅作用于新建文件。
4. umask 取值异常或极端环境（如 umask 077）下结果可预期：权限随 umask 收紧即为正确行为，不额外放宽。

## 验收

- umask 022 下 `agent run` 产出新文件，`ls -l` 显示 `-rw-r--r--`（644）；umask 077 下显示 `-rw-------`（600）。
- 对已存在目标的 Write 仍返回 `already_exists`，原文件内容与权限不变。
- 单元测试覆盖不同 umask 下新建文件的权限断言。

## 非目标

- 不提供权限位显式配置项。
- 不改父目录创建语义（Write 自动创建父目录属需求 16，目录权限遵循系统 mkdir 默认行为）。
