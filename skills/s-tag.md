---
name: s-tag
description: 发布打版：升级版本号、创建发布 commit 与 vX.Y.Z tag 并直接推送，GitHub Actions 随 tag 自动发布到 PyPI。用法：/s-tag [1|2|3|X.Y.Z]，缺省升小版本
argument-hint: "[1|2|3|X.Y.Z]"
---

# /s-tag — 版本发布

用户输入的参数为：`$ARGUMENTS`（若占位符未被替换，指用户本条消息中 `/s-tag` 之后的内容）。

## 参数

| 输入 | 含义 | 示例（当前 0.2.2） |
|------|------|------|
| `1` | 升一个大版本 | → 1.0.0 |
| `2` | 升一个中间版本 | → 0.3.0 |
| `3` 或不传参数 | 升一个小版本（默认行为） | → 0.2.3 |
| `X.Y.Z` | 指定版本号 | → 0.2.5 |

## 执行步骤

**不做发布前检查**（不跑测试、不确认工作区与分支），直接执行打版脚本：

```bash
bash script/s-tag.sh [1|2|3|X.Y.Z]
```

脚本依次完成：升级 `src/snow_agent/__init__.py` 的 `__version__`、同步 `README.md` 的 PyPI 版本链接、创建 `chore: 发布 vX.Y.Z` 提交、打 annotated tag `vX.Y.Z`、推送当前分支与 tag 到 origin。脚本任一步失败时如实报告现场（已改文件、已建 commit/tag），不手工补救，等用户决定。

**报告结果**：版本变化（旧 → 新）、commit hash、tag 名、推送状态；Release 工作流已随 tag 推送触发，可用 `gh run list --workflow Release` 或仓库 Actions 页查看发布进度，不主动阻塞等待。

## 版本来源（唯一）

- `src/snow_agent/__init__.py` 的 `__version__` 是唯一版本来源；`pyproject.toml` 通过 `dynamic = ["version"]` 读取它，不要手工改 `pyproject.toml`。
- `README.md` 的 PyPI 链接由脚本同步；脚本提示跳过时如实转述。

## 发布流水线（GitHub Actions）

- tag `v*` 推送后，`.github/workflows/release.yml` 构建 sdist/wheel 并发布到 PyPI。
- 工作流会校验 tag 与包版本一致，不一致时发布失败并保留构建产物供排查。
- 发布走 PyPI Trusted Publishing，PyPI 侧已登记：owner `XiaodongTong`、repo `snow-agent`、workflow `release.yml`（environment 留空）；发布失败时先核对该登记与工作流匹配，修复后删掉失败 tag 重新打版。
- npm 发布未接入：npm 壳包尚未实施，Release 工作流只发布 PyPI。npm 包落地后在同一工作流中追加 publish job，本 skill 无需改动。

## 规则

- 调用本命令即授权提交发布 commit 并直接推送；不要中途再询问。
- 不绕过脚本手工拼 commit 或 tag；版本号改写、README 同步、commit message、tag 名一律以脚本输出为准。
- 脚本失败（版本号解析失败、tag 已存在等）时，把原因原样报告给用户，不重试、不变通。
