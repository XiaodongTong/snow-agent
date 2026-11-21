# 测试分层与交互式链路回归

## 分层

- **单元测试**：按模块断言内部契约,外部边界(网络、SDK、时间)在注入点替换,全套离线运行。
- **组件测试**:textual `run_test()` pilot 驱动 TUI 状态机,session factory、catalog loader、saver 等协作者以假货注入。
- **交互式链路回归**(`tests/test_agent_first_run_e2e.py`):组合真实链路——真实进程、真实协作者,只在最外圈替换网络端点。三层各自通过不能保证组合成立;首跑目录不可达硬阻塞曾同时通过全部单元与组件测试,该层即为堵住此类缺口而设。

## 交互式链路回归的契约

覆盖 `agent` 交互式工具的真实使用链路,入口到出口:

1. **首跑全链路**:TTY 判定 → 首跑向导启动 → 目录加载(真实 `load_catalog`)→ 供应商列表 → 凭据页(目录预填 base URL)→ 端点模型发现(真实 `discover_models`)→ 保存 models.yaml(真实 `save_provider`)→ 重载配置进入会话画面;并断言磁盘上 models.yaml 的内容与目录元数据(reasoning 选项)贯通。
2. **目录不可达错误路径**:错误码与 Retry 按钮真实上屏、向导存活,Retry 后恢复到供应商列表。
3. **非 TTY 边界**:真实进程无 TTY 时输出结构化错误并退出,不挂起。

TUI 用户可见文本(错误码 `error[code]:` 等)必须字面渲染:状态 Static 一律 `markup=False`,否则 Rich markup 会吞掉 `[code]`;该契约由第 1、2 条对真实屏幕的断言保证。

## 设施与约束

- models.dev 目录与 OpenAI 协议端点由本地 HTTP 服务扮演(`LocalEndpoints`),离线、确定性;`SNOW_AGENT_CATALOG_URL` 与供应商 api_base 都指向该服务。
- `PtyCli` 以伪终端启动 `python -m snow_agent`,剥离代理环境变量,按窗口尺寸渲染,按 ANSI 转义清洗后对累计屏幕文本断言。
- PTY 按键时序:阶段画面稳定后再发键,键与键分开发送留间隔;一次性突发会在焦点落定前到达而被丢弃。新建 OptionList 无初始高亮,先按方向键再回车。
- 仅 POSIX(PTY);改动首跑向导、目录加载、入口 TTY 判定或 TUI 错误渲染时,必须跑该层并按行为变化同步扩展断言。
