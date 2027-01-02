---
name: s-tag
description: 发布打版：升级版本号、创建发布 commit 与 vX.Y.Z tag 并直接推送，等待 GitHub Actions 发布到 PyPI 后更新本地 snow 版本。用法：/s-tag [1|2|3|X.Y.Z]，缺省升小版本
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

打版脚本先验证源码文件字节预算，通过后更新版本并推送。

```bash
bash script/s-tag.sh [1|2|3|X.Y.Z]
```

脚本依次完成：升级 `src/snow_agent/__init__.py` 的 `__version__`、同步 `README.md` 的 PyPI 版本链接、创建 `chore: 发布 vX.Y.Z` 提交、打 annotated tag `vX.Y.Z`、推送当前分支与 tag 到 origin，随后在超时时间（默认 900 秒，可通过 `S_TAG_WAIT_TIMEOUT` 覆盖）内轮询 GitHub Actions `Release` 工作流与 PyPI 新版本，发布就绪后自动更新本地安装的 `snow` 版本。

- 若超时时间内未在 PyPI 检测到新版本，或 GitHub Actions 工作流未通过（`conclusion` 非 `success`），脚本输出提示后直接正常结束（exit 0），忽略该问题且不再去排查或处理构建失败。
- 打版与推送阶段任一步失败时如实报告现场（已改文件、已建 commit/tag），不手工补救，等用户决定。

**报告结果**：版本变化（旧 → 新）、commit hash、tag 名、推送状态，以及 各渠道发布状态与本地 `snow` 版本更新结果（若超时或工作流未通过则如实说明已忽略并结束）。

## 版本来源（唯一）

- `src/snow_agent/__init__.py` 的 `__version__` 是唯一版本来源；`pyproject.toml` 通过 `dynamic = ["version"]` 读取它，不要手工改 `pyproject.toml`。
- `README.md` 的 PyPI 链接由脚本同步；脚本提示跳过时如实转述。

## 发布流水线（GitHub Actions）

- 推送 `v*` tag 后，`release.yml` 先构建并验收 PyPI 与三个独立平台包，再发布 PyPI、npm 和 GitHub Release。
- PyPI 和 npm 都通过 Trusted Publishing 发布。GitHub Release 在两个 registry 发布成功后公开。
- 发布中途失败时保留 tag，在原工作流运行中重新运行失败的 job，复用已验收的产物。渠道配置和产物见 [发布流水线](../docs/dev-skills.md#发布流水线github-actions)。

## 规则

- 调用本命令即授权提交发布 commit 并直接推送；不要中途再询问。
- 不绕过脚本手工拼 commit 或 tag；版本号改写、README 同步、commit message、tag 名一律以脚本输出为准。
- 脚本失败（版本号解析失败、tag 已存在等）时，把原因原样报告给用户，不重试、不变通。
