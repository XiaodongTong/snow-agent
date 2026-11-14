# snow-agent

A lightweight local agent orchestrator for task routing, delegation, handoffs, and automated workflows across AI agents.

snow-agent 计划让不同的 Agent 在本地互相委派任务、回收结果，并根据结果继续工作。例如，在 Codex 中把设计任务交给 Gemini，或把检查脚本交给 OpenCode。

项目目前处于设计阶段，尚未提供可安装的软件或可用命令。

## 文档

- [产品与架构](docs/design.md)：目标、主要能力、架构方向和待验证问题。
- [AI Native 与统一能力接口](docs/ai-native-capabilities.md)：面向人和 Agent 的能力发现与复用原则。
- [CLI 命令体系与模块划分方案](docs/cli-command-architecture.md)：命令体系、模块职责和分阶段交付方案。
