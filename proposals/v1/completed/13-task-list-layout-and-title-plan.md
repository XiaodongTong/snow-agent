# 优化 `task list` 排版与新增任务 `title` 字段

## 背景

当前任务列表与委派提交流程存在以下具体问题：

1. **`task list` 文本排版不适合人类阅读**：[src/snow_agent/cli/app.py](src/snow_agent/cli/app.py) 的 `_cmd_task_list` 将所有信息挤在同一行输出（`{position}. {task_id}  {state}/{stage}  start: ...  end: ...  agent: ...  [archived]  plan: ...`）：
   - 重复的 `start:` / `end:` / `agent:` / `plan:` 标签造成大量视觉噪音；
   - 两位数序号（`1.` 与 `10.`）、不同长度的 `state/stage`、时间占位 `--` 与完整时间、`agent` 名称宽度均未对齐，整页列位错乱；
   - 无 `--file` 的内联或存量任务逐行打印 `plan: --`，而带长路径的任务会超过普通终端宽度并硬折到下一行行首，破坏列表扫描；
   - 当前版本虽已在 `queue`/`history` 拆分时从 `task list` 文本中移除了 `pos:`，但列表依然只有十六进制 `task_id` 与路径，缺少能让人一眼看懂「这个任务在做什么」的摘要字段。
2. **缺少任务 `title` 字段**：
   - [src/snow_agent/core/capabilities.py](src/snow_agent/core/capabilities.py) 的 `DELEGATE_SUBMIT` 未定义 `--title` 参数，[src/snow_agent/skills/snow/SKILL.md](src/snow_agent/skills/snow/SKILL.md) 也未引导委派方提供任务标题；
   - [src/snow_agent/core/task_store.py](src/snow_agent/core/task_store.py)（当前 `SCHEMA_VERSION = 4`）、[src/snow_agent/core/task_archive.py](src/snow_agent/core/task_archive.py)、[src/snow_agent/core/delegation.py](src/snow_agent/core/delegation.py)、[src/snow_agent/core/services.py](src/snow_agent/core/services.py) 和 [src/snow_agent/core/task_transport.py](src/snow_agent/core/task_transport.py) 均未持久化或透传 `title`；
   - `_cmd_task_show`（[src/snow_agent/cli/app.py](src/snow_agent/cli/app.py)）也未展示任务标题。

## 目标

1. **移除 `pos` 展示**：确保 `snow task list` 文本与列表行输出不再包含 `pos` 字段，仅保留页内展示序号（从 1 开始，右对齐）。
2. **新增 `title` 字段全链路支持**：
   - `delegate submit` 支持并要求传入 `--title TEXT`，引导 AI 在委派任务时高度提炼出 `< 50` 字（最多 49 个字符）的标题，说清该需求做什么；
   - 全链路持久化（SQLite 增量迁移 + 归档 `manifest.json`/`index.jsonl`）、跨设备 RPC 透传、`--json` 输出，并平滑兼容存量无标题任务和旧版配对端。
3. **重构 `snow task list` 文本排版**：采用人类优先的双行卡片式布局（带可选第 3 行 `plan:`），第一行按 `●  <title>  -  【<status>】` 组织，第二行定宽对齐元信息与紧凑时间区间，TTY 下提供克制的语义配色并在非 TTY / `NO_COLOR` 下无损退化为纯文本。
4. **同步增强 `snow task show` 与 `delegate submit` 文本输出**：展示 `title` 字段。

---

## 详细设计

### 1. `title` 字段契约与校验

- **CLI 声明（[src/snow_agent/core/capabilities.py](src/snow_agent/core/capabilities.py)）**：
  - 在 `DELEGATE_SUBMIT` 中新增必填值选项 `--title TEXT`（`required=True`），说明其用途：高度提炼本次任务要做什么，必须为非空单行文本且少于 50 字（`< 50` 个字符）。
  - 同步更新 `DELEGATE_SUBMIT` 的 `usage`、`examples`、`output` 与 `errors`（增加 `invalid_task_title` 说明）。
  - 同步更新 `TASK_LIST` 与 `TASK_SHOW` 的 `details` 和 `output` 描述（包含 `title` 字段与新的排版/占位语义）。
  - 同步更新内置 Skill 模板 [src/snow_agent/skills/snow/SKILL.md](src/snow_agent/skills/snow/SKILL.md)，提醒委派方提交任务时务必通过 `--title` 写清本次需求要做什么，并控制在 50 字以内。
- **规范化与校验（[src/snow_agent/core/delegation.py](src/snow_agent/core/delegation.py)）**：
  - 提供统一的标题校验函数（常量 `MAX_TITLE_LENGTH = 49`，即严格小于 50 个 Unicode 字符）：
    - 接受 `str | None`：当传入 `None` 时返回 `None`（供内部 API 及旧版配对客户端兼容）；
    - 当传入字符串时，将其内部所有连续空白字符（含 `\r`、`\n`、`\t`）折叠为单个空格并去除首尾空白；
    - 规范化后若为空字符串或 `len(normalized) >= 50`，抛出 `SnowError("invalid_task_title", ...)`，给出明确的 `next_steps` 提示（要求非空且少于 50 个字符）。
  - CLI 层（`parse_invocation` / `_cmd_delegate_submit`）因 `--title` 为 `required=True`，漏传会在参数校验阶段返回 `missing_required_option`；传入非法标题时在核心层返回 `invalid_task_title`。
  - 幂等指纹（`fingerprint`）：当 `title` 非空时将其纳入指纹材料；当 `title is None` 时保持与既有指纹计算完全一致，避免存量幂等键行为漂移。
- **跨设备 RPC 透传与兼容（[src/snow_agent/core/services.py](src/snow_agent/core/services.py)、[src/snow_agent/core/task_transport.py](src/snow_agent/core/task_transport.py)）**：
  - `services.submit_delegation` 接收 `title: str | None = None` 并在 `submit` RPC 参数中携带 `"title": title`。
  - `task_transport.local_dispatch("submit", ...)` 读取 `params.get("title")` 并传给 `delegation.submit_task`；旧版调用方未传 `title` 时值为 `None`，服务端正常受理。
  - 若目标执行端为未升级的旧版本（忽略 `title` 字段），提交仍正常返回不报错。

### 2. 存储、归档与 JSON 视图

- **SQLite 增量迁移（[src/snow_agent/core/task_store.py](src/snow_agent/core/task_store.py)）**：
  - `SCHEMA_VERSION` 升级为 `5`。
  - 新建库 `_DDL` 的 `tasks` 表增加 `title TEXT` 列。
  - 新增 `_migrate_v5(conn)`，在事务内检查 `PRAGMA table_info(tasks)`，缺失时执行 `ALTER TABLE tasks ADD COLUMN title TEXT`，随后更新 `schema_version` 为 `5`。
  - `init()` 将 `version in (1, 2, 3, 4)` 纳入迁移链（保持迁移前单一快照备份 `_backup_before_migration`），存量任务 `title` 保持 `NULL`，不做回填。
  - `create_task` 增加可选参数 `title: str | None = None` 并写入 `tasks.title`。
- **归档同步（[src/snow_agent/core/task_archive.py](src/snow_agent/core/task_archive.py)）**：
  - `archive_task` 写入 `manifest.json` 时增加 `"title": task.get("title")`。
  - `_index_entry_from_manifest` 增加 `"title": manifest.get("title")`，使 `index.jsonl` 直接携带标题、`--type history` 分页无需回读单任务文件；历史旧归档缺少该键时自然返回 `None`。
- **JSON 视图（[src/snow_agent/core/delegation.py](src/snow_agent/core/delegation.py)）**：
  - `task_view`（无论 `include_summary` 为 `True` 还是 `False`）、`list_tasks` 构造的归档列表项、以及 `archived_task_view` 均稳定包含 `"title": ...`（无标题为 `null`）。
  - 列表项中不出现 `pos` / `queue_position`。

### 3. `snow task list` 排版规范（[src/snow_agent/cli/app.py](src/snow_agent/cli/app.py)）

保留现有的视图头部（`Queue (execution order, N shown):` / `History (newest first, N shown):`）、空页提示与末尾翻页命令 `next: ...`。每条任务之间以一个空行分隔（顶部 header 与首条任务之间、末条任务与 `next:` 之间各留一个空行，使分组边界清晰）。

#### 示例输出

执行队列（`snow task list`）：

```text
Queue (execution order, 3 shown):

  1. ●  修复 ZCode 长轮次凭据过期自动恢复与会话续接  -  【running/implement】
     t-47ae57fb5fb1ba80  antigravity  11-22 17:24 → ...
     plan: plans/zcode-credential-recovery.md

  2. ○  优化 task list 排版并新增任务 title 字段  -  【queued】
     t-83045d85ba495bc3  codex        --

  3. ‖  排查 PTY 交互测试偶发超时并加固等待逻辑  -  【paused/implement】
     t-54aa09fd357c1ec1  zcode        11-22 16:08 → --
```

终态历史（`snow task list --type history`）：

```text
History (newest first, 3 shown):

  1. ✓  修复 ZCode 长轮次凭据过期自动恢复与会话续接  -  【completed】
     t-47ae57fb5fb1ba80  antigravity  11-22 17:24 → 18:21 (57m)
     plan: plans/zcode-credential-recovery.md

  2. ✕  (no title)  -  【cancelled/preflight】
     t-f0d36e62b959cf86  antigravity  -- → 11-22 02:16

  3. ✕  排查跨设备配对 RPC 超时重试去重边界问题  -  【cancelled/implement】
     t-a4ac89a10c4368e8  zcode        11-22 14:06 → 15:30 (1h24m)  [archived]

next: snow-agent task list --type history --cursor <CURSOR>
```

#### 逐行与字段格式规则

1. **第 1 行（序号 + 图标 + 标题 + 状态）**：
   - 纯文本模板：`f" {position:>2}. {symbol}  {display_title}  -  【{status_label}】"`
   - 序号：`position` 从 1 计数（每页重计），占 2 位右对齐（` 1.` .. `20.`），前导共 5 列（`"  1. "` / `" 10. "`）。
   - `display_title`：有 `title` 时原样输出；缺失时显示 `(no title)`。
   - 状态图标与 `status_label` 映射：
     - `running`：`●`，标签 `running/<stage>`
     - `queued`：`○`，当 `stage == "preflight"` 且 `started_at` 为空时标签简化为 `queued`，否则为 `queued/<stage>`
     - `paused`：`‖`，标签 `paused/<stage>`
     - `blocked`：`!`，标签 `blocked/<stage>`
     - `unknown`：`?`，标签 `unknown/<stage>`
     - `completed`：`✓`，标签简化为 `completed`
     - `cancelled`：`✕`，标签 `cancelled/<stage>`
2. **第 2 行（固定 5 空格缩进，与第 1 行图标列左对齐）**：
   - 纯文本模板：`f"     {task_id:<18}  {agent:<11}  {time_window}{archived_suffix}"`
   - `task_id` 固定宽 18 左对齐；`agent` 固定宽 11 左对齐（足以容纳 `antigravity`、`claude-code` 等现有全部目标；若未来目标名超过 11 字符自然按实际宽度顺延并保留至少 2 个空格分隔）。
   - `time_window`（转换为运行 CLI 的本地时间，非法或缺失值按无时间戳处理）：
     - 同时存在 `started_at` 与 `terminal_at`：
       - 本地日期同年同月同日：`MM-DD HH:MM → HH:MM`
       - 跨日：`MM-DD HH:MM → MM-DD HH:MM`
       - 若 `terminal_at >= started_at`，追加耗时 ` ({duration})`：`< 60s` 显示 `Xs`（至少 `0s` 或 `<1m`，优先精确到秒如 `42s`，`0s` 时显示 `<1m` 或 `0s`，保持单调一致：`< 60s` 用 `<1m`，`1–59m` 用 `Nm`，`>= 60m` 用 `XhYm` 且 `Y == 0` 时省略分钟部分如 `1h`）；
     - 仅有 `started_at`、无 `terminal_at`：`running` 显示 `MM-DD HH:MM → ...`，其余状态显示 `MM-DD HH:MM → --`；
     - 无 `started_at`、仅有 `terminal_at`：`-- → MM-DD HH:MM`；
     - 两者均无：`--`。
   - `archived_suffix`：当 `task.get("archived")` 为真时为 `"  [archived]"`，否则为空字符串。
   - 行尾不留多余空格。
3. **第 3 行（可选，`source_path` 存在时才输出）**：
   - 纯文本模板：`f"     plan: {source_path}"`
   - 当 `source_path` 为空时**不输出此行**，不再打印 `plan: --`。
4. **TTY 轻量配色与纯文本降级**：
   - 仅在 `sys.stdout.isatty()` 为真且 `os.environ.get("NO_COLOR", "") == ""` 时注入标准 ANSI SGR 样式：
     - 序号、`-`、`(no title)`、第 2 行元数据、第 3 行 `plan:` 弱化（dim）；
     - 正常标题加粗（bold）；
     - 状态符号与 `【...】` 按语义着色：`completed` 绿、`running` 青、`queued` 蓝/默认、`paused`/`unknown` 黄、`blocked`/`cancelled` 红/暗红。
   - 非 TTY（管道、重定向、测试捕获）或设置了 `NO_COLOR` 时输出完全不含 ANSI 转义符的纯文本。

### 4. `snow task show` 与 `delegate submit` 文本展示

- `_cmd_task_show`（[src/snow_agent/cli/app.py](src/snow_agent/cli/app.py)）：
  - 在 `task: {task['task_id']}` 紧下方新增一行 `title: {task.get('title') or '--'}`；
  - 保留既有字段（`project`、`agent`/`workflow`、`state`/`stage`、`start`/`end`、`plan`、`queue_position`、`archived`、`retry`、`model_selection*`、`session`、`validation`、`commits`、`error`、`next` 等）不变，避免破坏现有排查习惯与无关断言。
- `_cmd_delegate_submit`（[src/snow_agent/cli/app.py](src/snow_agent/cli/app.py)）：
  - 在 `  project: ...` 之前或之后增加一行 `  title: {result['title']}`（仅当 `result.get("title")` 非空时输出）。

---

## 实施要点与边界

1. **数据库与归档迁移验证**：覆盖 v4 → v5 迁移后存量行 `title` 为 `NULL`、新提交行持久化 `title`、归档及 `rebuild_index` 保留 `title`、以及旧归档无 `title` 键时读取不报错。
2. **标题边界用例**：覆盖中文/英文/混合 49 字通过、50 字拒绝、纯空白拒绝、含换行与多空格时自动折叠为单行并再校验长度、跨设备 RPC 旧客户端不传 `title` 兼容、以及带/不带 `title` 的幂等键去重与冲突检测。
3. **排版与渲染用例**：
   - 覆盖 `queue` 与 `history` 视图的 1..10+ 序号对齐、各状态图标与 `【...】` 映射（含 `completed` 省略 `/finalize`、`queued` 在 `preflight` 且未开始时省略 `/preflight`）、同日/跨日时间区间与耗时格式化、有/无 `source_path` 时第 3 行的显示与省略、归档标记 `[archived]`、无标题回退 `(no title)`、不含 `pos:`；
   - 覆盖非 TTY 默认无 ANSI 转义码、模拟 TTY 开启着色且 `NO_COLOR=1` 时关闭着色；
   - 覆盖 `task show` 与 `delegate submit` 的文本及 `--json` 中 `title` 展示。
4. **同步审视测试与文档 harness**：调研当前测试 harness 和文档 harness 是否包含会维持、校验或重新生成与本次需求相违背内容的规则、断言或基线；如有冲突，方案必须把相应调整纳入需求和验收范围，不能只要求修改业务实现。未发现冲突时不虚构额外工作，且仍遵守本方案不预设具体文件和改法的边界。
   - 特别注意核查：现有测试中直接通过 CLI 调用 `delegate submit` 的用例（例如帮助驱动测试对 `DELEGATE_SUBMIT` 示例参数顺序与提交流程的断言、配对端到端和单测中对 `delegate submit` 的 CLI 调用）、以及现有单测中对 `task list` 旧单行文本格式（`. t-`、`start:`、`end:`、`plan: --`）的断言，须同步更新为新契约；同时同步更新受影响的现行使用说明、命令架构文档与 `AGENTS.md`（若受影响）。

## 验收标准

1. `snow-agent delegate submit --help` 清晰声明必填项 `--title TEXT`、`< 50` 字限制与 `invalid_task_title` 错误，内置 `snow` Skill 同步引导 AI 委派时撰写精炼标题。
2. 提交合法 `--title`（含中英文混合、含多余空白或换行）后规范化持久化；空标题或长度 `>= 50` 字符返回 `invalid_task_title`；遗漏 `--title` 时 CLI 返回 `missing_required_option`；核心与 RPC 层兼容旧客户端缺省 `title=None`。
3. `snow-agent task list`（`queue` 与 `history`）按上述双行/可选三行卡片规范输出，第一行严格呈现 `{position:>2}. {symbol}  {title}  -  【{status}】`，无 `pos` 字段，无冗余 `plan: --`，TTY 有克制着色、非 TTY 与 `NO_COLOR` 下为干净纯文本。
4. `snow-agent task show` 与 `snow-agent delegate submit` 文本及 `--json` 均正确展示 `title`（存量无标题任务显示 `--` / `null`）。
5. 存量 v4 SQLite 数据库与既有归档文件自动平滑升级与读取，不丢失历史任务数据。
6. 按项目测试分层要求执行 `pytest`（默认快速测试集与受影响的端到端/帮助驱动用例），全部通过，相关现行文档同步更新且 `ruff check` 无新增告警。
