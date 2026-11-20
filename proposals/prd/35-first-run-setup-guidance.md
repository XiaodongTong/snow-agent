# 需求 35：首跑配置引导

来源：PRD 04（内置 Agent 体验缺口清单）G31，2026-11-20 多轮实测与代码走查。

## 现状与问题

- 实测：无 models.yaml 启动 TUI 只显示固定文字"手写 YAML + 去看 --help"，按 q 退出；用户没有任何可复制的配置起点。
- `snow-agent init` 只创建 `config.json`，不涉及模型配置（`core/capabilities.py:194-218`）；`agent models` 子命令没有任何写操作（无 init/add/set-default，`cli/app.py:606-618`）。
- 对照：Codex `codex login`、Claude Code 首跑引导可在引导过程中直接完成配置落地。

## 需求

1. 无 models.yaml 时 TUI setup 屏内嵌一份最小可用 YAML 模板（含 `provider/protocol/base_url/model/api_key_file` 及注释示例），用户可直接复制修改。
2. 新增 `agent models init`：在当前配置路径生成带注释的 models.yaml 模板；文件已存在时不覆盖，输出现有路径提示。
3. 模型配置缺失或解析失败的错误信息内联同一份模板片段与期望文件路径，不再只引导用户"去看 --help"。
4. setup 屏显示配置文件的期望绝对路径与必填字段清单；`q` 退出行为保持不变。
5. 模板内容收敛为单一来源（常量/模块），setup 屏、`agent models init` 与错误信息三处复用，避免文案漂移。

## 验收

- 删除 models.yaml 后启动 `agent chat`，setup 屏可见内嵌模板与配置路径说明。
- 空环境执行 `snow-agent agent models init` 生成模板文件；重复执行不覆盖已有文件且有明确提示。
- 移除 models.yaml 后执行 `snow-agent agent run --task "hi"`，错误输出包含模板片段与期望路径。

## 非目标

- 不做逐字段问答式表单向导。
- 不做 key 自动获取或 OAuth 登录流程。
- 不改 models.yaml 的字段白名单与校验规则。
