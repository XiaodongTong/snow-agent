# 需求 29：模型连通性自检命令

来源：PRD 04（内置 Agent 体验缺口清单）G25，2026-11-20 多轮实测与代码走查。

## 现状与问题

- `agent models` 明确只读元数据、无网络访问（`core/capabilities.py:1199-1201`）；host 有 `host test`、command 有 `command check`，唯独模型没有连通性自检，配置对错要等首轮对话才暴露。
- 对照：Claude Code 配置完成后即验证登录态。

## 需求

1. 新增 `agent models check [ID]`：对指定 entry（缺省为默认 entry）发一次最小真实请求，依次验证 key 文件可读、端点可达、模型可响应。
2. 输出逐项结果：每一步 ok/失败码与错误消息；某步失败即停，不继续后续步骤，错误沿用现有错误体系并给出 next_steps。
3. 支持 `--json` 结构化输出，供外部 Agent 与脚本判读，风格与 `agent models` 一致。
4. 自检请求使用最小开销（如 1 token 补全或 models list），不产生会话历史，不占用轮次预算。
5. key 相关错误信息与首跑 setup 引导中提示可用该命令自查（与需求 36 的启动预检互补）。

## 验收

- `agent models check` 对可用 entry 三步全 ok；key 文件缺失时第一步即报缺失路径与错误码，且测试断言未发起 HTTP 请求。
- `agent models check --json` 输出结构化字段；`agent models check 不存在的ID` 报 entry 不存在。
- 现有 `agent models` 只读行为与输出不变。

## 非目标

- 不做全部 entry 的批量巡检或延迟基准测试。
- 不把自检结果写回 models.yaml 或任何持久化状态。
