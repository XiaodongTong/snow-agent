# 需求 27：支持 http 本地端点与更多协议

来源：PRD 04（内置 Agent 体验缺口清单）G23，2026-11-20 多轮实测与代码走查。

## 现状与问题

- base_url 强制 `scheme == "https"` 硬校验（`core/agent_models.py:327`），Ollama/vLLM 等 `http://localhost` 端点全部被拒，本地与内网推理不可用。
- `ALLOWED_PROTOCOLS = ("openai","anthropic")`（`core/agent_models.py:29`）；OpenAI 协议恒拼 `openai/` 路由前缀（`core/model_adapter.py:327`），litellm 已支持的 azure、gemini 等 provider 无法表达。
- 对照：成熟工具普遍允许自定义 base URL 与本地端点。

## 需求

1. models.yaml 的 base_url 允许 `http` 与 `https` 两种 scheme：本地与内网明文端点由用户显式配置即生效，不追加确认步骤；校验失败的错误文案同步更新。
2. 模型配置支持指定 provider/路由前缀（如 `azure/`、`gemini/`），替代 OpenAI 协议恒拼 `openai/` 的硬编码；未指定时保持现状。
3. `agent models` 列表输出与 `--help` 同步展示新字段及合法取值；非法取值给出明确错误码与提示。
4. 已有 https 配置与默认行为完全不变，存量 models.yaml 无需修改。

## 验收

- 配置 `http://localhost:11434/v1`（Ollama）后通过解析并成功发起真实请求（连通验证口径见需求 29）。
- 配置非 openai 路由前缀后，适配层实际收到的 model 字符串按配置拼接（测试断言），不再恒拼 `openai/`。
- 现有 https 配置测试全绿；新增 http scheme 与路由前缀解析测试。

## 非目标

- 不内置各 provider 的凭据申请或登录流程。
- 不做代理、网关或连接池配置。
