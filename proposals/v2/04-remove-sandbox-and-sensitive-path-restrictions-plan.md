# 移除内置 Agent 工作区路径沙箱与敏感路径拦截

## 背景

内置 Agent（`agent chat` / `agent run`）目前在文件工具、Skill 读取与配置入口层分散实现了一套工作区路径沙箱和敏感路径拒绝逻辑：

- **`src/snow_agent/core/agent_tools.py`（及共用 `_direct_target` 的 `src/snow_agent/core/agent_edit.py`）**：
  - `_normalize_rel` 拒绝绝对路径和包含 `..` 的路径，返回 `path_not_allowed`。
  - `_direct_target` 逐层 `lstat`，遇到软链接时要求 `resolved.is_relative_to(self._root)`，否则报 `path_not_allowed`；遇到 `_is_blocked_component`（`.git`、`.env`、`*.env`）或 `_sensitive_rel` / `_sensitive_resolved` 命中的路径时，一律报 `sensitive_path`。
  - `_iter_files` 在 `Glob` / `Grep` 遍历时跳过 `_is_blocked_component` 与 `_sensitive_rel`，并以 `follow_symlinks=False` 忽略所有文件和目录软链接。
  - `WorkspaceTools` 接收 `sensitive_paths` 并暴露 `add_sensitive_paths()` 供运行时动态追加受保护路径。
- **`src/snow_agent/core/agent_capability_tools.py` 与 `src/snow_agent/core/agent_skills.py`**：
  - `AgentTools` 与 `CapabilityTools` 透传并维护 `_sensitive` 集合，`Skill` 读取 `SKILL.md` 及配套文件前通过 `_guard` 拒绝落入敏感路径的目标（`sensitive_path`）。
  - `agent_skills.py` 额外用 `_is_blocked_name` 屏蔽 `.git` / `.env` / `*.env`（`companion_files` 与 `_validate_companion_files`），遍历配套文件时不跟随软链接，且 `read_skill_file` 拒绝越出 skill 目录的软链接（`path_not_allowed`）。
- **入口与配置层的凭据路径收集**：
  - `src/snow_agent/entrypoints/tui.py` 与 `src/snow_agent/core/services.py` 在启动会话时收集全部模型条目的 `api_key_path` 与 `sensitive_search_paths()` 传给 `AgentTools`。
  - `src/snow_agent/entrypoints/agent_tui/chat_app.py` 在 `/connect` 与 `/search add` 打开向导/弹窗前及保存成功后，持续调用 `add_sensitive_paths` / `_protect_search_paths`。
  - `src/snow_agent/core/search_config.py` 专门维护 `SearchConfig.sensitive_paths`、`sensitive_search_paths()` 与 `_loose_sensitive_paths()` 供上述保护使用。

当前问题：

1. 内置 Agent 的 `Bash` 工具本身直接以当前用户权限运行 shell 命令，并不受这套文件工具沙箱约束；文件工具侧单方面保留硬拦截既不能提供完整安全边界，又会在访问 `.env`、`.git/`、工作区外文件或软链接时意外失败或静默跳过，增加调试和定位问题的成本。
2. 第一版本优先保证编码与排障效果，不在工具和入口层维护碎片化的路径脱敏与沙箱逻辑；后续若需要权限控制，由统一的权限架构承接。

## 目标

彻底移除内置 Agent 工具链与入口中的工作区路径沙箱和敏感路径拒绝逻辑，以及仅为此服务的凭据路径采集与动态注册代码，让 `Glob`、`Grep`、`Read`、`Write`、`Edit`、`Skill` 按常规文件系统语义直接访问路径。

### 明确保留（不在本次移除范围内）

- **资源上限与健壮性检查**：继续保留所有返回大小、行数、扫描字节上限（`MAX_*`）、非普通文件检查（`not_regular_file`）、非 UTF-8 检查（`not_utf8`）、`Edit` 唯一匹配检查、空字节 `\x00` 拒绝、原子写入（临时文件 + `os.replace`）以及遍历软链接时的环路检测。
- **日志脱敏约束**：日志不记录密钥、令牌或用户消息正文的规则保持不变。
- **配置读取能力**：保留 `agent_models.py` 和 `search_config.py` 中用于读取 API key 的 `api_key_path` 字段及读取逻辑。
- **跨设备配对与联网工具**：`pairing_server` 鉴权及 `WebFetch` / `WebSearch` 逻辑保持不变。

## 实现步骤

### 1. 移除 `WorkspaceTools` 的路径沙箱与敏感路径拦截

涉及 `src/snow_agent/core/agent_tools.py` 与 `src/snow_agent/core/agent_edit.py`：

1. **移除敏感路径状态与黑名单**：
   - 移除 `WorkspaceTools.__init__` 的 `sensitive_paths` 参数，删除 `_sensitive_resolved`、`_sensitive_rel`、`add_sensitive_paths`、`_extend_sensitive_rel`、`_is_sensitive_rel`、`_is_sensitive_resolved` 和 `_is_blocked_component`。
   - 不再在 `WorkspaceTools` 中产生 `sensitive_path` 或 `path_not_allowed` 错误码。
2. **放开直接路径解析（`Read` / `Write` / `Edit` / 单文件精确路径 `Grep`）**：
   - 将路径校验改为常规解析：仅拒绝包含 `\x00` 的非法字符串（返回 `invalid_params`）；相对路径以 `self._root` 为基准解析，绝对路径直接按绝对路径使用，不再拦截 `..`、工作区外路径或软链接（软链接按操作系统正常语义跟随）。
   - 返回结果中的 `path` 字段与 `record_change()` / `changed_files()` 保持统一规则：位于 `self._root` 之内的目标返回工作区相对 POSIX 路径，位于 `self._root` 之外的目标返回规范化后的绝对 POSIX 路径。
   - `Write` 创建新文件时仍要求其父目录已存在且为目录；`Read` / `Write` / `Edit` / 单文件 `Grep` 仍拒绝非普通文件（如目录、FIFO）。
3. **放开 `Glob` 与通配符 `Grep` 的遍历与模式起点**：
   - 允许 `pattern` 为相对路径、含 `..` 的路径或绝对路径（仍拒绝 `\x00`，报 `invalid_params`）。按通配符（`*`、`?`、`**`）前的静态目录前缀确定遍历起点：无逃逸前缀的相对模式从 `self._root` 扫描；带绝对路径或前导 `..` 的模式从解析后的静态基目录扫描。
   - `_iter_files` 不再跳过 `.git`、`.env`、`*.env` 或密钥文件；遍历时跟随软链接并列出软链接指向的常规文件，同时基于目录的 `(st_dev, st_ino)` 记录已访问祖先/目录集合以防止循环软链接导致死循环。
   - 返回匹配路径遵循同一表示规则：在 `self._root` 内输出工作区相对 POSIX 路径，在 `self._root` 外输出规范化绝对 POSIX 路径。
4. **同步更新工具 Schema 与注释**：
   - 更新 `_build_schemas()` 中 `Glob`、`Grep`、`Read`、`Write`、`Edit` 的描述与参数说明，去掉“仅限工作区相对路径、不允许 `..`/绝对路径、不跟随软链接、跳过 `.git`/`.env`/密钥文件”等不再成立的表述。

### 2. 移除 `AgentTools` / `CapabilityTools` 与 `agent_skills.py` 中的同类限制

1. **`src/snow_agent/core/agent_capability_tools.py`**：
   - `AgentTools.__init__` 移除 `sensitive_paths` 参数；`AgentTools` 与 `CapabilityTools` 删除 `_sensitive`、`add_sensitive_paths` 及 `_guard` 检查逻辑。
2. **`src/snow_agent/core/agent_skills.py`**：
   - 删除 `_is_blocked_name`，移除 `companion_files` 与 `_validate_companion_files` 中对 `.git` / `.env` / `*.env` 的屏蔽。
   - `companion_files` 遍历时不再用 `follow_symlinks=False` 忽略软链接，改为允许列出和跟随软链接并加入 `(st_dev, st_ino)` 防循环检测。
   - `read_skill_file` 移除 `not resolved.is_relative_to(root)` 的 `path_not_allowed` 拦截（保留空路径/目录/`not_regular_file`/`content_too_large`/`not_found` 等基本文件读取校验）。

### 3. 清理入口与配置层的凭据路径采集和动态注册

1. **`src/snow_agent/entrypoints/tui.py` 与 `src/snow_agent/core/services.py`**：
   - 构造 `AgentTools` 时不再传入 `sensitive_paths`，移除对 `sensitive_search_paths` 的导入与调用。
2. **`src/snow_agent/entrypoints/agent_tui/chat_app.py`**：
   - 删除 `_command_connect` 与 `_absorb_saved_config` 中调用 `add_sensitive_paths` 的逻辑。
   - 删除 `_search_add` 与 `_search_saved` 中调用 `_protect_search_paths` 的逻辑，并删除 `_protect_search_paths` 方法及不再使用的 `sensitive_search_paths` 导入。
3. **`src/snow_agent/core/search_config.py`**：
   - 删除 `SearchConfig.sensitive_paths` 字段、`sensitive_search_paths()`、`_loose_sensitive_paths()` 及其在 `__all__` 中的导出；保留 `SearchProviderEntry.api_key_path` 与正常的配置读写、校验和 key 加载。

### 4. 同步审视测试与文档 harness

**同步审视测试与文档 harness**：调研当前测试 harness 和文档 harness 是否包含会维持、校验或重新生成与本次需求相违背内容的规则、断言或基线；如有冲突，方案必须把相应调整纳入需求和验收范围，不能只要求修改业务实现。未发现冲突时不虚构额外工作，且仍遵守本方案不预设具体文件和改法的边界。

已知受影响范围（执行时须逐项核查并补全）：

- 现有单元测试与测试辅助设施中构造 `WorkspaceTools(..., sensitive_paths=...)` 或断言 `sensitive_path` / `path_not_allowed` 的用例（涉及文件工具、Skill、agent CLI、TUI 会话与 `/connect` / `/search` 测试），须改为验证放开后的正常访问语义并移除过时的 `sensitive_paths` 传参。
- 仓库内现行使用指南与架构契约文档中关于“工作区相对路径限制、拒绝绝对路径/`..`/symlink 逃逸、跳过 `.git`/`.env`/密钥文件、`/connect` 与 `/search` 动态加入敏感保护集合”的描述，须同步更新为放开后的当前行为。

## 验收标准

1. **敏感文件可直接访问与检索**：在工作区内创建 `.env`、`secrets.env`、`.git/config`、配置引用的模型/搜索密钥文件以及 `models.yaml` / `search.yaml`，`Glob`、`Grep`、`Read`、`Write`、`Edit` 均可正常发现、读取和修改，不再跳过也不再返回 `sensitive_path`。
2. **工作区外路径与软链接可直接访问**：`Read`、`Write`、`Edit`、`Grep`、`Glob` 使用绝对路径、`..` 上级路径以及指向工作区外文件/目录的软链接时均正常执行，不再返回 `path_not_allowed`；工作区外文件的写入/编辑会在 `changed_files()` 中以规范化绝对 POSIX 路径记录，工作区内文件仍以工作区相对 POSIX 路径记录。
3. **软链接循环不死循环**：工作区或 skill 目录内存在指向自身或祖先目录的循环软链接时，`Glob`、`Grep` 与 `Skill` 配套文件列举均可有限终止并返回结果。
4. **Skill 读取不再受敏感路径或软链接逃逸拦截**：`Skill` 工具读取指向密钥文件或目录外文件的软链接配套文件时正常返回内容，不再报 `sensitive_path` 或 `path_not_allowed`。
5. **配置与交互流程无回归**：`agent run`、`agent chat`、`/connect`、`/search`（`list` / `add` / `default` / `remove`）均可正常加载与保存凭据；代码中不再残留 `sensitive_paths` / `add_sensitive_paths` / `sensitive_search_paths` / `_is_blocked_component` / `_is_blocked_name` 等路径保护逻辑。
6. **测试、文档与体积预算通过**：测试和文档 harness 中与本次需求冲突的规则、断言或基线已同步调整；默认 `pytest` 全量通过，且 `python3 script/check_source_budget.py` 通过。
