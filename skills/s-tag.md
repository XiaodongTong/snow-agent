---
name: s-tag
description: 发布打版：升级版本号、创建发布 commit 与 vX.Y.Z tag 并推送，GitHub Actions 随 tag 自动发布到 PyPI。用法：/s-tag <patch|minor|major|具体版本号>
argument-hint: "<patch|minor|major|X.Y.Z>"
---

# /s-tag — 版本发布

用户输入的参数为：`$ARGUMENTS`（若占位符未被替换，指用户本条消息中 `/s-tag` 之后的内容）。

## 参数

| 类型 | 说明 | 示例 |
|------|------|------|
| `patch` | 修复 bug | 0.1.0 → 0.1.1 |
| `minor` | 新功能，向后兼容 | 0.1.0 → 0.2.0 |
| `major` | 破坏性变更 | 0.1.0 → 1.0.0 |
| `X.Y.Z` | 指定版本号 | 0.1.0 → 0.1.5 |

参数缺失时询问用户，不要默认 patch。

## 执行步骤

1. **确认发布就绪**，任一不满足则停止并说明：
   - 运行全量测试并通过（`.venv/bin/python -m pytest`；无 venv 时用 `python -m pytest`）；
   - `git status` 工作区干净；
   - 当前分支是 `main`。
2. **执行打版脚本**：

   ```bash
   bash script/s-tag.sh <patch|minor|major|X.Y.Z>
   ```

   脚本会依次完成：升级 `src/snow_agent/__init__.py` 的 `__version__`、同步 `README.md` 中的 PyPI 版本链接、创建 `chore: 发布 vX.Y.Z` 提交、创建 annotated tag `vX.Y.Z`、推送分支与 tag。脚本任一步失败时如实报告现场（已改文件、已建 commit/tag），不手工补救，等用户决定。

3. **报告结果**：版本变化（旧 → 新）、commit hash、tag 名、推送状态；origin 存在时说明 Release 工作流已触发，可用 `gh run list --workflow Release` 或仓库 Actions 页查看发布进度，不主动阻塞等待。

## 版本来源（唯一）

- `src/snow_agent/__init__.py` 的 `__version__` 是唯一版本来源；`pyproject.toml` 通过 `dynamic = ["version"]` 读取它，不要手工改 `pyproject.toml`。
- `README.md` 的 PyPI 链接由脚本同步；脚本提示跳过时如实转述。

## 发布流水线（GitHub Actions）

- tag `v*` 推送后，`.github/workflows/release.yml` 构建 sdist/wheel 并发布到 PyPI。
- 工作流会校验 tag 与包版本一致，不一致时发布失败并保留构建产物供排查。
- 发布依赖 PyPI 侧的 Trusted Publisher 配置（GitHub 仓库 `XiaodongTong/snow-agent` + workflow `release.yml`）；未配置时 PyPI 发布会失败，需先到 PyPI 项目设置中补齐，再删掉失败 tag 重新打版。
- npm 发布未接入：npm 壳包尚未实施，Release 工作流只发布 PyPI。npm 包落地后在同一工作流中追加 publish job，本 skill 无需改动。

## 规则

- 调用本命令即授权提交发布 commit 并推送；不要中途再询问。
- 不绕过脚本手工拼 commit 或 tag；版本号改写、README 同步、commit message、tag 名一律以脚本输出为准。
- 脚本拒绝执行（工作区脏、非 main、tag 已存在等）时，把原因原样报告给用户，不重试、不变通。
- 打版前测试必须全绿；测试失败时停止发布流程并报告失败用例。
