# OpenCode：供应商、模型与思考强度

实测 2026-12-14，opencode 2.5.1，本机 macOS arm64；凭据 4 条（OpenCode Go ×2、MiniMax Token Plan、SenseNova）。2.x 之前的命令面（1.19.5，2026-11-19 实测）在文中标为「2.x 之前」。Snow Adapter 入口为 `opencode run` / `run -s <sessionID>`（见 `src/snow_agent/adapters/opencode.py`）。

## 进程形态

2.x 起 CLI 命令都是后台 service（`opencode serve --service`，首个命令自动拉起、ppid 为 1）的客户端，`run` 不再内嵌 server：

- 冷启动：首个命令约 24–40 秒返回，其后一条仍可能等待约 70 秒，第三条约 5 秒，之后每条约 0.05 秒；`--version` 与 `run --help` 不依赖 service。Snow 对依赖 service 的调用使用 240 秒超时，读不到凭据时报 service 未就绪而不是误报未登录。
- `--standalone` 让 `run` 自带私有 server，但首事件约 35 秒才出现、SIGTERM 后约 10 秒才退出，Snow 不采用。
- 取消：对 `run` 客户端的进程组发 SIGTERM，客户端向 service 发出中断、确认后退出（退出码 143），会话 `outcome=interrupted`、工具子进程被回收。直接 SIGKILL 客户端时会话继续在 service 中跑完（实测 `sleep 40` 跑完后 `outcome=succeeded`）；`opencode api session.interrupt --param sessionID=<id>` 可中断这样的会话（返回 `{"interrupted":true}`，对已结束的会话返回 `false`，未知会话 404）。Snow 停止任务、进程组消失后调用它兜底；仍在调度中的任务（running / queued）即使没有进程组可发信号也调用，已暂停或阻塞且没有进程组在跑的任务不调用，以免中断被人工接管的会话。对仍在运行的会话执行 `run -s` 时，新提示等当前轮次结束后才执行（实测阻塞约等于剩余时长），不会并发。
- service 端口被占用时所有命令失败（"Managed service port … is already in use"），可用 `opencode service set port <port>` 换端口。

## 查询目录

```sh
opencode models                                   # 每行一个 "provider/model"，两代 CLI 相同
opencode api model.list                           # 2.x：{location, data:[Model.Info…]}，含 variants
opencode api model.default                        # 2.x：run 不带 -m 时的模型
opencode models --verbose                         # 2.x 之前：头行 + 多行 JSON；2.x 拒绝该旗标并退出 1
```

- `model.list` 的条目带 `variants: [{id, settings:{reasoningEffort…}}]`，键即思考强度；同一份条目还带 `settings.apiKey` 等供应商凭据，Snow 只提取 id、providerID 与 variant id，原文不进目录、日志或错误信息。
- 2.x 的 `opencode models` 与 `model.list` 的 id 集合一致（查询时点 57 条：opencode 免费系、opencode-go、minimax(-cn-coding-plan)、sensenova 以及 config 自定义 provider 如 glm），内容随凭据与 `~/.config/opencode/opencode.json` 配置漂移。
- `opencode debug config` 在 2.x 返回配置来源列表（`[{type, path, info}]`），`permission` / `model` 位于各来源的 `info` 内；2.x 之前返回合并后的配置对象。该输出同样含供应商凭据，探测只读出权限规则。
- 思考强度各模型差异很大：有的五档（none/minimal/low/medium/high/xhigh/max 的子集），有的没有档位。
- 默认值：2.x 取 `model.default`（实测为 `opencode-go/deepseek-v4.1-flash`）；2.x 之前取 config 顶层 `model`。

## 单任务指定

```sh
opencode run -m opencode-go/deepseek-v4.1-flash#high --format json --auto   # 2.x
opencode run -m opencode-go/glm-5.3 --variant low --format json --auto 'ping' # 2.x 之前
opencode run -s <sessionID> -m zai/glm-5.3#high --format json --auto          # 续接
```

生效证据：`opencode session export <sessionID>` 的 `info.model.variant`（实测 `#high` 记为 `variant: "high"`）。不存在的档位以 `{"type":"error","error":{"type":"provider.no-route","message":"Variant unavailable for …"}}` 事件结束、退出码 1。Snow 用 `run --help` 是否列出 `--variant` 决定用哪种写法，不比较版本号。

2.x 之前：server log（`~/.local/share/opencode/log/opencode.log`）记录 `message="llm runtime selected" llm.provider=… llm.model=…`；`-m/--variant` 的接收与应用由 log 证实，真实生成当时因凭据过期未复现。

未知值行为：provider 不在目录时可能是 config 自定义 provider，Snow 透传不拦；provider 在目录时 Snow 校验 model 与 variant（2.x 之前的原生错误同为笼统 `UnknownError`，拦截在启动前更有可操作性）。

## 与 Snow 的边界

- fast 不支持：目录与 help 均无速度档入口。
- 目录里的供应商组成随凭据状态变化，换设备结果不同；`delegate models` 每次实时查询。
- `opencode auth list`：2.x 输出集成表（每行以 `stored` 结尾，无凭据时为 `No authenticated integrations`），2.x 之前输出 `N credentials`。无凭据时 `opencode models` 只剩 `opencode/*-free` 匿名免费模型。
- 会话只读导出为 `opencode session export <id>`（2.x 之前为 `opencode export <id>`）。
