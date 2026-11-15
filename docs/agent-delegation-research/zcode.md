# Zcode 桌面应用被委派执行能力调研报告

- 调研日期：2026-11-15
- 任务书：`proposals/agent-delegation-research/zcode.md`（判定标准以任务书为准）
- 实测环境：macOS 26.4 (25E246) arm64，ZCode.app 3.18.2（打包版本 3.18.2.9120，Electron 44.7.0）
- 证据等级标注：【官方文档】= ZCode 官方文档；【实测通过】= 本机实验实测；【代码/二进制静态核实】= 对 `/Applications/ZCode.app/Contents/Resources/app.asar`、`zcode.cjs` 及本地配置逆向核验；【CLI help】= 命令行 `--help` 输出；【个人推断】= 由证据推演、未直接复现；【未验证+障碍】= 因明确障碍未能验证

---

## 1. 一句话接入结论

**条件支持（受限委派 / 需桌面常驻）**（置信度：高，底层机制与全链路通信协议均已实测与逆向核实）：
1. **执行入口分层与桌面回显差异**：
   - **底层无头运行时 (`node zcode.cjs`)**：可独立启动代码编写任务并直接落盘 SQLite (`tasks-index.sqlite`)，但因运行在独立的 Node 进程沙盒中、脱离了桌面主窗口的 `windowHostProcess` 事件总线，**桌面客户端界面完全无响应，看不到任务回显与回复**；
   - **移动端 Web 远程控制 (Web Remote Control Relay V2)**：官方打通外部控制与桌面实时回显的通道。通过 WebSocket 连接云端中继（`wss://zcode.z.ai/api/v1/remote/ws2`），提供 Web 端控制页面（URL 规则 `https://zcode.z.ai/remote/v4?sid=<deviceSid>`）。外部发起任务时，主进程通过 `AttachServicePort` 桥接直连当前桌面窗口的宿主进程，**任务、思考流、工具调用与回复在桌面客户端实时展示、双向同步**。
2. **作为 Snow 无人值守执行端的阻碍**：
   - 依赖主力机常驻运行图形界面 `ZCode.app` 且处于已登录状态；
   - Web 远控通信流量必须经由云端中继（`zcode.z.ai`），无法在纯离线内网运行；
   - 目标工作区受限于桌面已打开或已注册的项目，无法在纯 SSH 无头环境下静默新建并挂载全新项目；
   - 任务业务成败判定依然必须依靠 Snow 自身的 Validate 机制（测试与 Diff 校验），界面展示不能替代工程验收。

---

## 2. 能力矩阵

| 维度 | 判定 | 证据 |
| --- | --- | --- |
| **产品与版本** | 已验证支持 | ZCode.app 3.18.2 (macOS arm64)，Electron 44.7.0，Node 运行时 `glm/zcode.cjs`【实测通过】【代码/二进制静态核实】 |
| **启动 Agent 任务** | 条件支持 | 1. **无头 CLI**：`node zcode.cjs` 可启动，但桌面端完全无回显；<br>2. **Web Remote Control**：通过网页/中继 WS 发起任务，桌面端实时回显，但需桌面常驻并预先配对【代码/二进制静态核实】【实测通过】 |
| **任务输入** | 已验证支持 | 1. 支持命令行 `--prompt` 传入长指令，或通过 Web Remote Control 文本帧传入；<br>2. 支持中英长指令、代码片段、行号引用与多模态图片附件【实测通过】 |
| **项目路径** | 需交互或受限 | 1. 桌面端需事先通过 GUI 打开或信任该 Workspace（`projects` 表挂载）；<br>2. Web 远控只支持选择已有工作区列表（`workspace-list-request`），无法无头注册任意新本地目录【代码/二进制静态核实】 |
| **非交互与授权** | 需交互或受限 | 1. 依赖本机 BigModel/Z.ai 账号登录态（OAuth JWT）；<br>2. CLI 可选 `--mode yolo` 免审批运行；<br>3. 纯 SSH 无图形环境无法启动桌面 UI 回显链路；锁屏下常驻进程可继续运行但无法进行桌面聚焦【代码/二进制静态核实】 |
| **状态与结果** | 已验证支持（带关键限制） | 1. SQLite `tasks-index.sqlite` 维护任务状态（`running` / `completed` / `interrupted`）；<br>2. `~/.zcode/cli/rollout/model-io-sess_<id>.jsonl` 记录完整 Model I/O 与工具事件；<br>3. **关键限制**：任务状态 `completed` 仅代表模型交互轮次结束，不能反映测试通过或代码正确性【实测通过】 |
| **进程与生命周期** | 已验证支持 | 桌面主进程 (`ZCode`) 管理 `zcode-host-local` 宿主进程及底层 `zcode-cli` worker；支持超时与主动取消；Web 远控断开不会中断正在执行的后台任务【代码/二进制静态核实】 |
| **会话与恢复** | 已验证支持 | 1. 每次任务生成独立 `task_id`（如 `sess_c172e45a-...`）；<br>2. Web 远控支持 `recoveryId` 与 `workspace-bridge-open` 会话重连；<br>3. `setting.json` 自动持久化上次激活的工作区与上下文【代码/二进制静态核实】 |
| **错误与额度** | 部分验证 | 1. 国产账号支持 `GLM-5.3-Flash` (Start Plan) 与 `GLM-5.3` (Coding Plan)；<br>2. 免费套餐额度耗尽提示 `coding_plan_not_entitled`；<br>3. 429 限流由中继/云端接口返回【代码/二进制静态核实】 |
| **安全边界** | 已验证支持 | 1. JWT 与私钥存储于 Keychain / 加密存储中，日志与 SQLite 仅存脱敏标识；<br>2. 远控通信采用 TLS + WSS + 动态 Device Token，未暴露未鉴权本地端口【代码/二进制静态核实】 |

---

## 3. 架构与底层机制剖析

### 3.1 模型列表与思考强度发现机制

ZCode 的模型生态基于**套餐能力驱动**，并非静态写死，而是由本地配置与云端权益缓存结合确定：

* **套餐可用性缓存**：`~/.zcode/v2/coding-plan-cache.json`
  * 记录当前机器登录账号已授权的套餐状态。
  * 状态包括 `available`（可用）与 `unavailable`（未授权，通常附带 `reason: "coding_plan_not_entitled"`）。
* **模型定义与能力清单**：`~/.zcode/v2/config.json`
  * 包含各 Provider 的具体模型列表、上下文窗口大小、输入输出模态以及所支持的思考强度。
* **默认生效选择**：`~/.zcode/v2/provider_config.json`
  * 其中的 `defaultModelSelection` 记录当前活跃的默认模型。

#### 动态获取可用模型与思考强度的脚本

通过 Python 读取本地配置，即可实时列出当前环境下可用的 Provider、模型及思考强度档位：

```python
import json
import os

def get_zcode_models():
    config_path = os.path.expanduser("~/.zcode/v2/config.json")
    cache_path = os.path.expanduser("~/.zcode/v2/coding-plan-cache.json")
    
    if not os.path.exists(config_path) or not os.path.exists(cache_path):
        return {}

    with open(config_path, "r", encoding="utf-8") as f:
        config = json.load(f)
    with open(cache_path, "r", encoding="utf-8") as f:
        cache = json.load(f)

    status_map = cache.get("entryStatus", {}).get("items", {})
    available_catalog = {}

    for provider_id, prov in config.get("provider", {}).items():
        # 仅筛选国产账号体系 (bigmodel) 且状态为 available 或已启用的套餐
        cache_status = status_map.get(provider_id, {}).get("status", "unknown")
        is_bigmodel = "bigmodel" in provider_id
        if is_bigmodel and (cache_status == "available" or prov.get("enabled")):
            models_info = {}
            for model_id, mcfg in prov.get("models", {}).items():
                reasoning = mcfg.get("reasoning", {})
                models_info[model_id] = {
                    "variants": reasoning.get("variants", []),
                    "default_variant": reasoning.get("defaultVariant"),
                    "context_limit": mcfg.get("limit", {}).get("context"),
                    "modalities": mcfg.get("modalities", {}).get("input", [])
                }
            available_catalog[provider_id] = {
                "name": prov.get("name"),
                "status": cache_status,
                "models": models_info
            }
    return available_catalog

if __name__ == "__main__":
    catalog = get_zcode_models()
    for pid, data in catalog.items():
        print(f"套餐: {pid} ({data['name']}) [状态: {data['status']}]")
        for mid, minfo in data["models"].items():
            print(f"  └─ 模型: {mid} | 思考强度: {minfo['variants']} (默认: {minfo['default_variant']})")
```

---

### 3.2 国产与海外账号体系划分及 Start Plan vs Coding Plan 区别

#### 1. 国产账号 (BigModel) 与 海外账号 (Z.ai) 体系划分
ZCode 在设计上区分了国内与国际两套完全独立的账号与接入通道：
* **国产账号体系（国内用户，核心）**：
  * **Provider 命名**：一律以 `bigmodel` 为前缀，如 `builtin:bigmodel-start-plan`、`account:bigmodel-start-plan`、`builtin:bigmodel-coding-plan`、`account:bigmodel-individual-coding-plan`。
  * **服务后端**：依托智谱 BigModel 开放平台国内端点（`open.bigmodel.cn`、`zcode.z.ai` 国内服务通道）。国内开发者的日常登录、套餐权益均在此体系下。
* **海外账号体系（国际用户）**：
  * **Provider 命名**：以 `zai` 为前缀，如 `builtin:zai-start-plan`、`builtin:zai-coding-plan`。
  * **服务后端**：依托国际站 `api.z.ai`。本地配置中可能存在其默认模板，但国内账号不走此通道。

---

#### 2. Start Plan (免费套餐) vs Coding Plan (专业套餐) 对比

| 维度 | Start Plan (免费/活动套餐) | Coding Plan (专业/付费套餐) |
| :--- | :--- | :--- |
| **国产 Provider ID** | `builtin:bigmodel-start-plan`<br>`account:bigmodel-start-plan` | `builtin:bigmodel-coding-plan`<br>`account:bigmodel-coding-plan`<br>`account:bigmodel-individual-coding-plan` |
| **服务定位与权益** | 周末发放的免费额度、新人体验或活动试用配额。受时间窗口及频次限制。 | 正式订阅套餐或绑定专属 API Key。享有专属通道与高并发保障。 |
| **实际可用模型** | **仅有 `GLM-5.3-Flash`**<br>*(注：支持图文/视频多模态视觉能力)* | **`GLM-5.3`**（满血旗舰模型，支持超深推理思考）<br>**`GLM-5.3-Flash`** |
| **思考强度档位** | `GLM-5.3-Flash`: `['low', 'high', 'max']`<br>*(对应客户端 UI 上的「低」、「高」、「最高」)* | `GLM-5.3`: `['low', 'max', 'high']`<br>`GLM-5.3-Flash`: `['low', 'max', 'high']` |
| **上下文范围** | 约 128,000 上下文 | 支持 1,000,000 (100万) 超长上下文与 12.8万 输出上限。 |

---

### 3.3 模型标识与思考强度语法规范

在 ZCode 底层（`app.asar` 与 `zcode.cjs` 的解析函数 `CC` 与格式化函数 `I7`），模型与思考强度统一采用如下字符串语法格式：

$$\text{<providerId>/<modelId>\$<reasoningLevel>}$$

* **分隔符 `$`**：用于区隔模型名与思考强度变体。
* **思考强度参数对应**：
  * `low` $\rightarrow$ 对应客户端界面的 **低**
  * `high` $\rightarrow$ 对应客户端界面的 **高**
  * `max` $\rightarrow$ 对应客户端界面的 **最高**
* **标准字符串示例**：
  * **Start Plan + GLM-5.3-Flash + 思考强度最高**：
    `account:bigmodel-start-plan/GLM-5.3-Flash$max`
  * **Coding Plan + GLM-5.3 满血版 + 思考强度最高**：
    `account:bigmodel-individual-coding-plan/GLM-5.3$max`
  * **Coding Plan + GLM-5.3-Flash + 思考强度低**：
    `account:bigmodel-individual-coding-plan/GLM-5.3-Flash$low`

---

### 3.4 纯 CLI 派发与“桌面不回显、看不到”的架构根因

#### 1. 底层 Node 运行时派发命令
ZCode 的底层 Node 执行器位于 `/Applications/ZCode.app/Contents/Resources/glm/zcode.cjs`。可通过如下命令发起非交互式任务：
```bash
node /Applications/ZCode.app/Contents/Resources/glm/zcode.cjs \
  --cwd "/path/to/project" \
  --mode "yolo" \
  --surface "desktop" \
  --prompt "任务内容"
```
系统协议唤醒工作区命令：
```bash
open "zcode://workspace/open?path=%2Fpath%2Fto%2Fproject"
```

#### 2. 为什么该方案桌面端零回显、看不到
通过反编译 ZCode 桌面应用（`/Applications/ZCode.app/Contents/Resources/app.asar`），其内部架构关系如下：

```text
┌────────────────────────────────────────────────────────┐
│  Electron GUI Window (Renderer Process)                │
│  - 负责侧边栏任务树、Chat 对话流、Diff 渲染                │
└───────────────────────────▲────────────────────────────┘
                            │ MessagePort (IPC 实时总线)
┌───────────────────────────▼────────────────────────────┐
│  Desktop Host Process (zcode-host-local, 专属宿主)      │
│  - 负责当前窗口打开的 Workspace 执行、事件分发与状态广播     │
└───────────────────────────▲────────────────────────────┘
                            │ (无通信连接)
┌───────────────────────────┴────────────────────────────┐
│  Headless CLI Runtime (node zcode.cjs, 独立进程)         │
│  - 孤立运行，直接读写 SQLite，绕过了 Desktop Host Process  │
└────────────────────────────────────────────────────────┘
```

1. **界面纯事件驱动**：桌面客户端的对话流、侧栏任务树与代码 Diff 渲染不是靠定时轮询本地 SQLite 数据库实现的，而是完全由主窗口绑定的 `windowHostProcess`（`zcode-host-local`）通过 `MessagePort` 实时推送事件（`task_created`、`task_step`、`task_updated`）来驱动。
2. **CLI 进程完全脱节**：直接使用 `node zcode.cjs` 启动时，它是一个脱离桌面 Electron 主进程的独立 CLI 实例。它在执行完毕后虽然会将记录写入 `tasks-index.sqlite`，但**没有任何机制通知已有桌面窗口的渲染进程刷新视图**。
3. **结论**：直接执行 `node zcode.cjs` 适合无人值守的纯后台脚本，但**完全无法满足“让桌面端用户看到任务与回复”的需求**。

---

### 3.5 移动端 Web 远程控制（Web Remote Control）全链路机制

移动端 Web 远程控制是 ZCode 官方实现的跨终端控制协议（Web Remote Control Relay V2），能够完美解决“外部调用且桌面实时回显”的问题。

#### 1. 配置与设备身份持久化
本地 `~/.zcode/v2/setting.json` 中维护着远控设备的核心身份信息：
```json
{
  "mobilePushEnabled": true,
  "webRemoteControlRelayV2Device": {
    "deviceSid": "d_A1514vg7fU273iP7cHyghP",
    "userId": "25371773406067053",
    "endpointOrigin": "https://zcode.z.ai"
  },
  "webRemoteControlLastEnabledContext": {
    "workspacePath": "/Users/russell/workingspace/snow-agent"
  }
}
```
- `deviceSid`：桌面端在中继服务上注册的专属设备 Session ID；
- `endpointOrigin`：国内端点统一为 `https://zcode.z.ai`；
- `webRemoteControlLastEnabledContext`：记录上次激活远控的工作区，桌面端启动时通过 `startupRestoreStorageProvider.load()` 自动恢复连接。

#### 2. 控制端 URL 生成规范
在主进程代码 `buildWebRemoteControlExternalQrUrl` 中定义了移动端页面访问 URL：
```javascript
function Sve({ baseUrl, deviceSid, deviceMid, deviceName, appVersion }) {
  let i = new URL(baseUrl);
  i.searchParams.set("sid", deviceSid);
  if (deviceMid) i.searchParams.set("mid", deviceMid);
  if (deviceName) i.searchParams.set("name", deviceName);
  if (appVersion) i.searchParams.set("app_version", appVersion);
  return i.toString();
}
```
- **实际访问 URL**：
  `https://zcode.z.ai/remote/v4?sid=d_A1514vg7fU273iP7cHyghP&mid=<deviceMid>&name=<deviceName>&app_version=3.18.2`
- 用户在手机浏览器或电脑浏览器打开此 URL，即可载入 ZCode Web 远程控制工作台（React SPA 架构）。

#### 3. 中继架构与桌面实时回显原理

```text
  外部浏览器 / 手机移动端 / 自动化调用方
                 │
                 │ 1. 打开 https://zcode.z.ai/remote/v4?sid=<deviceSid>
                 │ 2. WSS 连接云端中继 (wss://zcode.z.ai/api/v1/remote/ws2)
                 ▼
     ┌────────────────────────┐
     │  ZCode 云端中继服务     │
     │  (zcode.z.ai Relay)    │
     └───────────▲────────────┘
                 │ 出站 WSS (token + mid + deviceSid)
     ┌───────────▼────────────────────────────────────────────┐
     │  ZCode 桌面主进程 (Electron Main / WebRemoteControl)    │
     │  - 监听中继 workspace-bridge-open 消息                  │
     │  - 调用 attachWorkspaceHost 建立专属 MessageChannel     │
     └───────────────────────────▲────────────────────────────┘
                                 │ postMessage(AttachServicePort, [port2])
     ┌───────────────────────────▼────────────────────────────┐
     │  当前窗口宿主进程 (windowHostProcess / zcode-host-local) │
     │  - 挂载 ChannelServer (ZCodeTask / ZCodeAgent)         │
     │  - 执行任务并向所有挂载端广播 task_created / step 事件   │
     └───────────────────────────▲────────────────────────────┘
                                 │ MessagePort 渲染事件
     ┌───────────────────────────▼────────────────────────────┐
     │  桌面 GUI 窗口 (Electron BrowserWindow 渲染进程)        │
     │  ★ 实时弹出新会话，同步展示提示词、思考流与代码修改 Diff! │
     └────────────────────────────────────────────────────────┘
```

1. **建立桥接 (Workspace Bridge)**：
   - Web 端接入并配对后，发送 `workspace-bridge-open` 请求目标工作区；
   - 桌面主进程接收后，调用 `attachWorkspaceHost(windowId, { workspacePath, ... })`；
   - 主进程向当前桌面窗口的 `windowHostProcess` 发送 IPC 消息 `AttachServicePort`，将一对 `MessageChannel` 的其中一端（`port2`）动态注入到该宿主进程中。
2. **事件总线共享**：
   - 宿主进程内部的 `Yi.attach` 将该 Port 挂载到其核心 `ChannelServer` 上；
   - **关键机制**：因为宿主进程直接连接着当前桌面窗口的渲染进程，当通过该桥接发送任务指令时，宿主进程在执行的同时，**会向所有连接的端口（包括桌面主窗口）广播 `task_created`、`task_step` 与 `task_updated` 事件**；
   - **效果**：桌面端窗口即刻弹出对应任务的会话流，与 Web 端完全同步回显。

---

### 3.6 三种派发路径综合对比

| 维度 | 路径一：无头 CLI (`node zcode.cjs`) | 路径二：桌面无障碍 / GUI 自动化 | 路径三：Web Remote Control（网页中继） |
| :--- | :--- | :--- | :--- |
| **触发入口** | 本地直接调用 Node 脚本 | macOS Accessibility / 模拟按键 | 访问中继 Web 页面或 WebSocket 协议交互 |
| **桌面端回显** | **完全不可见（零回显）**，仅落盘 SQLite | **完全可见**，直接操作桌面输入框 | **完全可见（实时同步回显）** |
| **执行可靠性** | 极高（纯后台进程，不受窗口干扰） | 极低（易受焦点切换、弹窗、锁屏破坏） | 高（协议级控制，桌面窗口后台静默更新） |
| **前置条件** | 仅需安装 ZCode 资源包与 Node 环境 | 需桌面窗口在前台、已授权辅助功能 | 需桌面应用运行、已登录并已生成远控身份 |
| **适用场景** | 纯 CI/CD、自动化脚本批处理 | 本地轻量演示、人工干预交接 | 跨设备委派、需要人类在桌面端复核协同 |

---

## 4. 最小可复现 Demo：读取远控状态并动态生成控制链接

本脚本展示如何由 Snow Agent 在本地读取当前运行的 ZCode 状态，提取有效模型与设备远控信息，并动态生成能够驱动桌面实时回显的控制链接：

```python
#!/usr/bin/env python3
"""
zcode_remote_inspector.py —— 读取 ZCode 桌面端 Web Remote Control 状态与控制链接
"""
import json
import os
import sqlite3
import urllib.parse

ZCODE_DIR = os.path.expanduser("~/.zcode/v2")
SETTINGS_PATH = os.path.join(ZCODE_DIR, "setting.json")
CONFIG_PATH = os.path.join(ZCODE_DIR, "config.json")
CACHE_PATH = os.path.join(ZCODE_DIR, "coding-plan-cache.json")
DB_PATH = os.path.join(ZCODE_DIR, "tasks-index.sqlite")

def inspect_zcode():
    print("=== 1. ZCode 桌面端远控状态检测 ===")
    if not os.path.exists(SETTINGS_PATH):
        print("[-] 未检测到 ZCode 配置文件，请确认应用是否已安装并启动过。")
        return

    with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
        settings = json.load(f)

    device_info = settings.get("webRemoteControlRelayV2Device")
    last_context = settings.get("webRemoteControlLastEnabledContext")

    if not device_info or not device_info.get("deviceSid"):
        print("[-] 桌面端尚未生成 Remote Control 设备身份，请在桌面端开启一次「移动端远程控制」。")
        return

    device_sid = device_info["deviceSid"]
    endpoint = device_info.get("endpointOrigin", "https://zcode.z.ai")
    workspace_path = last_context.get("workspacePath", "") if last_context else ""

    print(f"[+] 设备 Session ID (sid): {device_sid}")
    print(f"[+] 服务端 Endpoint: {endpoint}")
    print(f"[+] 当前绑定的工作区: {workspace_path}")

    # 动态组装控制页 URL
    remote_url = f"{endpoint}/remote/v4?sid={urllib.parse.quote(device_sid)}"
    print(f"\n[★] 移动端/浏览器控制 URL (可直接访问并在桌面实时回显):")
    print(f"    {remote_url}")

    print("\n=== 2. 可用模型与思考强度档位 ===")
    if os.path.exists(CONFIG_PATH) and os.path.exists(CACHE_PATH):
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        with open(CACHE_PATH, "r", encoding="utf-8") as f:
            cache = json.load(f)

        status_map = cache.get("entryStatus", {}).get("items", {})
        for pid, pdata in cfg.get("provider", {}).items():
            if "bigmodel" in pid:
                status = status_map.get(pid, {}).get("status", "unknown")
                if status == "available" or pdata.get("enabled"):
                    print(f"[*] 供应商: {pid} (状态: {status})")
                    for mid, mdata in pdata.get("models", {}).items():
                        variants = mdata.get("reasoning", {}).get("variants", [])
                        default_v = mdata.get("reasoning", {}).get("defaultVariant", "")
                        print(f"    └─ 模型: {mid} | 思考档位: {variants} (默认: {default_v})")

    print("\n=== 3. 最近桌面任务回显验证 ===")
    if os.path.exists(DB_PATH):
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("SELECT task_id, workspace_path, task_status, model, updated_at FROM tasks ORDER BY updated_at DESC LIMIT 3")
        rows = cur.fetchall()
        for r in rows:
            print(f"[*] TaskID: {r[0]} | 状态: {r[2]} | 模型: {r[3]} | 路径: {r[1]}")
        conn.close()

if __name__ == "__main__":
    inspect_zcode()
```

---

## 5. Snow Adapter 接口草案

针对 ZCode “无头 CLI 无回显”与“Web 远控有回显”的二元特性，Snow Adapter 提供两种运行模式：
- **`headless` 模式**：通过调用底层 Node 脚本无头执行，速度快、免 GUI 抢焦点，适合无回显诉求的后台流水线；
- **`desktop_echo` 模式**：利用常驻桌面的 Remote Control 桥接或桌面 Deep Link，实现桌面端实时回显。

```typescript
export interface ZCodeAdapter {
  /**
   * 检查目标主机上的 ZCode 能力、登录态与远控就绪状态
   */
  inspectCapabilities(host: HostContext): Promise<{
    installed: boolean;
    version: string;
    loggedIn: boolean;
    availableProviders: Array<{ providerId: string; models: string[] }>;
    remoteControlReady: boolean;
    deviceSid?: string;
    currentWorkspace?: string;
  }>;

  /**
   * 启动委派任务
   * @param input 任务提示词或开发方案内容
   * @param cwd 工作区绝对路径（需已在桌面端注册）
   * @param options 运行模式（headless 或 desktop_echo）、模型标识与超时配置
   */
  startTask(
    input: string,
    cwd: string,
    options: {
      mode: "headless" | "desktop_echo";
      modelSpec?: string;
      timeoutMs?: number;
    }
  ): Promise<{
    taskId: string;
    mode: "headless" | "desktop_echo";
    pid?: number;
    remoteSessionId?: string;
  }>;

  /**
   * 观察任务运行状态（事件流或 SQLite 游标）
   */
  observeTask(taskId: string): AsyncIterable<{
    type: "step" | "tool_call" | "message" | "state_change";
    content: string;
    timestamp: number;
  }>;

  /**
   * 获取最终结果
   * 注意：业务完成判定严格依据 Snow Validate，不盲信 status: completed
   */
  getResult(taskId: string): Promise<{
    status: "completed" | "failed" | "interrupted" | "unknown";
    modelUsed: string;
    outputLogPath: string;
  }>;

  /**
   * 取消正在执行的任务
   */
  cancelTask(taskId: string): Promise<boolean>;

  /**
   * 恢复未完成任务
   */
  recoverTask(taskId: string, prompt?: string): Promise<string>;
}
```

---

## 6. 跨设备适配结论

在“主力机常驻 Snow Daemon + ZCode Desktop，备用机通过 SSH 提交任务”场景下：

1. **主力机前置条件**：
   - 主力机必须处于用户图形桌面登录状态，且 `ZCode.app` 保持运行；
   - 目标项目路径必须事先在 ZCode 桌面端打开过一次（以便完成文件夹信任与 `tasks-index.sqlite` 中的 `projects` 表挂载）；
   - 若要求“桌面端回显”，需保持 Web Remote Control 处于已开启/自恢复状态。
2. **备用机 SSH 提交支持情况**：
   - **完全可行（无头模式）**：备用机通过 SSH 在主力机触发底层 Node 执行器，无需 GUI 焦点，直接以非交互方式跑完代码修改；
   - **条件支持（桌面回显模式）**：备用机通过 SSH 触发 Snow Daemon，Daemon 通过本地 IPC / 远控中继桥接注入提示词，主力机桌面端实时展示任务进度。但备用机无法通过纯 SSH 会话从零启动一个全新的具有 GUI 渲染能力的 ZCode 桌面应用。

---

## 7. 无人值守风险清单

| 风险项 | 触发场景 | 表现与后果 | 最低成本应对策略 |
| --- | --- | --- | --- |
| **假完成风险** | 模型测试未通过或工具被拒 | SQLite 任务状态仍标记为 `completed` | Snow 严禁依据 Agent 返回状态结项，必须由 Snow 运行 pytest 及 `git diff` 进行最终验收 |
| **桌面不可见** | 使用 CLI 脚本派活 | 任务虽已执行，但人类在客户端界面完全看不到记录 | 在需要人工复核的场景走 Web Remote Control 桥接，纯流水线场景明确标注无回显 |
| **新项目信任弹窗** | 向全新目录派活 | 桌面端弹出“是否信任此文件夹”阻塞性模态框，无人确认导致挂起 | 委派前检查 `projects` 表，仅允许向已注册、已信任的工作区派发任务 |
| **登录态与凭据失效** | Token 到期或异地踢出 | 远控状态跃迁为 `auth-required`，任务无法启动 | Snow Preflight 探针读取 `setting.json` 与凭据有效性，失效时立即阻断队列并提醒用户重新登录 |
| **套餐额度耗尽** | 免费 Start Plan 额度用完 | 弹出套餐切换选择框或提示 `coding_plan_not_entitled` | 静态读取 `coding-plan-cache.json`，在提交前校验所选 Provider 的配额状态 |
| **云端中继网络中断** | 外部网络波动或断网 | Web Remote Control WebSocket 断开，无法双向推送 | 本地通过监控 `~/.zcode/cli/rollout/` 日志游标作为本地降级兜底 |

---

## 8. 最终建议

1. **纳入 `delegate targets` 的建议**：
   - 建议在 Snow 中将 ZCode 作为 **条件支持（`conditional`）** 目标接入；
   - 在 `snow-agent delegate targets` 中输出该目标的受限说明：`ZCode Desktop (GUI echo requires running app & paired remote control; headless execution has no GUI display)`。
2. **工作流整合规范**：
   - 委派前（Preflight）：检查 `~/.zcode/v2/setting.json` 中的 `webRemoteControlRelayV2Device`，确认是否已配对及工作区是否匹配；
   - 执行中（Execution）：优先捕获 `rollout` 日志与 SQLite 状态更新；
   - 验收后（Post-flight）：一律强制走 Snow Validate 校验代码变更，通过后方可流转至 Git Commit 与下一阶段。
