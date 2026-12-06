# 项目级开发运维 Skills（s-*）

本仓库为日常开发运维维护一组项目级 Agent Skills，供各 Agent 在本仓库工作时以 `/s-commit` 等形式调用。布局沿用「正本 + 软链接」：

- `skills/s-*.md` 是唯一正本，内容修改只发生在正本上；
- `.agents/skills/<name>/SKILL.md` 是接入各 Agent 的软链接，指向 `../../../skills/<name>.md`；
- 新增或改名 Skill 时两处同步，且 frontmatter `name` 必须与文件名一致。

Snow 的内置 Agent 从本仓库根目录启动时同样把这四个 skill 发现为项目级 skill：`.agents/skills/<name>/SKILL.md` 经软链接加载 `skills/<name>.md` 的正文，`/s-commit`、`/s-plan`、`/s-plan-v2`、`/s-tag` 可直接调用（见 [CLI 使用指南](cli-usage.md#skills三层发现按需加载与直接调用)）。

## s-commit

`/s-commit [补充说明]`：提交仓库改动。范围按「暂存区非空 → 只提交暂存区；上下文明确涉及 → 只加这些文件；否则 → `git add -A`」确定，一轮最多一个 commit，剩余改动留待下次。commit message 由 AI 依据 diff 生成，conventional commit 标题 + 简体中文描述。提交前拦截敏感文件，并按 AGENTS.md 自检文档/测试同步遗漏（只提醒，不擅自扩改）。不 push、不 amend、不绕过 hook。

## s-plan 与 s-plan-v2

`/s-plan <子目录> <需求描述>` 与 `/s-plan-v2 <子目录> <需求描述>`：把方案写成 `proposals/` 下的单个 markdown 文件。两者共享文件路径规则，差别在写作契约：

- `s-plan`：通用实施方案。必须写清背景（用具体代码事实佐证）与目标，按需展开实现步骤与验收口径。
- `s-plan-v2`：需求闭合、实现不预设。方案规定要解决的问题与结果，不替执行者决定具体改法；明确列有禁止写入清单（实现步骤、文件清单、架构设计等不得主动补写）。

两者共同约束：方案自包含，禁止引用 `proposals/` 与 `docs/` 下的文件作为事实来源；不重复 AGENTS.md 概况；不进入 plan mode；写完不执行、不自动提交；每份方案末尾必须原样携带「同步审视测试与文档 harness」要求。

### 文件路径与编号

由 `script/s-plan.sh` 唯一决定，AI 不手工猜测：

```bash
bash script/s-plan.sh list                    # 列出主题目录及各自的待处理方案数
bash script/s-plan.sh next <子目录> <主题>    # 输出下一个规范文件路径，必要时创建子目录
```

- 文件名形如 `proposals/<子目录>/<编号>-<kebab-case 主题>-plan.md`。编号从 `01` 开始，取主题目录和它的 `completed/` 直属方案中的最大编号加一。
- 完成的方案移入 `proposals/<子目录>/completed/`，保留原文件名和编号。
- 子目录只允许一级，`complete` 和 `completed` 为保留目录名。主题必须使用 kebab-case。

## s-tag

`/s-tag [1|2|3|X.Y.Z]`：检查源码文件预算后打版推送。参数：`1` 升大版本，`2` 升中间版本，`3` 升小版本（缺省即升小版本），`X.Y.Z` 指定版本号。核心动作固化为：

```bash
bash script/s-tag.sh [1|2|3|X.Y.Z]
```

脚本先执行 `python3 script/check_source_budget.py`，然后升级 `src/snow_agent/__init__.py` 的 `__version__` → 同步 `README.md` 的 PyPI 版本链接 → 提交 `chore: 发布 vX.Y.Z` → 创建 annotated tag `vX.Y.Z` → 推送当前分支与 tag → 在超时时间内（默认 300 秒，`S_TAG_WAIT_TIMEOUT` 可配）等待 GitHub Actions `Release` 工作流完成且 PyPI 发布出新版本后，自动升级本地 `snow` 版本。若超时未打出新版本或 GitHub Actions 测试/构建未通过，脚本打印提示后直接忽略并正常结束（exit 0），不阻塞或追查工作流失败；打版与推送阶段任一步失败即停止，已产生的变更如实报告，不自动回滚。

- `src/snow_agent/__init__.py` 的 `__version__` 是唯一版本来源；`pyproject.toml` 以 `dynamic = ["version"]` 读取，禁止手工改 `pyproject.toml` 版本。
- 发布在当前分支上进行；本地或远程已存在同名 tag、或新版本与当前版本相同时拒绝执行。

## 发布流水线（GitHub Actions）

`.github/workflows/release.yml` 由 tag `v*` 推送触发，依次校验 tag 版本和源码字节预算，构建并验证 sdist 与 wheel，再通过 PyPI Trusted Publishing（OIDC）发布。`.github/workflows/tests.yml` 只由分支推送与 pull request 触发，tag 推送不再触发；因此一次打版只产生分支上的 Tests 与 tag 上的 Release 两次运行。

- 仓库不存放 PyPI token；发布凭据由 PyPI 侧的 Trusted Publisher 颁发，已在 PyPI 的 snow-agent 项目设置中登记：owner `XiaodongTong`、repo `snow-agent`、workflow `release.yml`（environment 留空）。发布失败时先核对该登记与工作流是否匹配，修复后删除该 tag 重新打版。
- npm 发布未接入：npm 壳包尚未实施，当前工作流只发布 PyPI。npm 包落地后在同一工作流追加 publish job，skill 与本文档同步更新。
