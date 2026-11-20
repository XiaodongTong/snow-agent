# 需求 12：上下文窗口预算与溢出处理

来源：PRD 04（内置 Agent 体验缺口清单）G08，2026-11-20 多轮实测与代码走查。

## 现状与问题

- 每轮原样发送全部历史（`core/agent_loop.py:277-281`），无窗口预算概念；超限表现为笼统 `model_request_failed`（`core/model_adapter.py:224-233`），无法与网络等其他错误区分。
- models.yaml 无窗口字段（字段白名单仅见 `core/agent_models.py:30`）。
- 对照：成熟 agent 按模型窗口预算在临界点自动压缩或给出明确错误。

## 需求

1. models.yaml entry 支持可选的上下文窗口字段；未配置时以本地 token 估算兜底，并将 provider 的超限错误用于修正判断。
2. 每轮发送前估算历史体积：接近上限时优先触发压缩（需求 08）；无法压缩时返回明确错误码（如 `context_window_exceeded`）与出路提示（新会话/减小输入）。
3. provider 超限错误可识别时归一化为上述专用错误码，不再笼统上报 `model_request_failed`。
4. 窗口占用在 TUI/`--json` 可见（如剩余额度比例），与需求 11 的 usage 共用数据源。
5. 关联：需求 08（压缩是预算临界的处置手段）、需求 11（体积依据）、需求 14（窗口字段随 models.yaml 参数化一并落地）。

## 验收

- 配置极小窗口并构造大历史：请求前触发压缩或返回 `context_window_exceeded`，错误消息含建议动作；不再出现无法辨别的 `model_request_failed`。
- 未配置窗口字段的存量 models.yaml 行为不劣于现状，正常会话可跑通。
- `--json` 结果或 TUI 状态中可见窗口占用信息。

## 非目标

- 不做跨 provider 的精确 token 计费口径统一，估算即可。
- 不做超限时自动更换更大窗口模型。
