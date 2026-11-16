#!/usr/bin/env bash
# 发布打版：升级 src/snow_agent/__init__.py 的 __version__ 与 README 的 PyPI 链接，
# 创建发布 commit 与 vX.Y.Z tag 并推送。前置条件：pytest 全绿、工作区干净、当前分支 main。
# 用法：s-tag.sh <patch|minor|major|X.Y.Z>
set -euo pipefail

usage() {
  echo "用法: s-tag.sh <patch|minor|major|X.Y.Z>" >&2
  exit 1
}

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

VERSION_FILE="src/snow_agent/__init__.py"
README_FILE="README.md"

[ "$#" -eq 1 ] || usage
BUMP="$1"

die() {
  echo "错误: $1" >&2
  exit 1
}

# 前置检查
[ -f "$VERSION_FILE" ] || die "未找到 $VERSION_FILE"
dirty="$(git status --porcelain)"
[ -z "$dirty" ] || die "工作区不干净，先提交或暂存改动:
$dirty"

branch="$(git branch --show-current)"
[ "$branch" = "main" ] || die "当前分支是 ${branch}，发布只允许在 main 上进行"

version_line="$(grep -E '^__version__ = "[0-9]+\.[0-9]+\.[0-9]+"$' "$VERSION_FILE")" \
  || die "$VERSION_FILE 中未找到 __version__ 行"
OLD_VERSION="$(printf '%s' "$version_line" | sed -E 's/^__version__ = "([0-9]+\.[0-9]+\.[0-9]+)"$/\1/')"

MAJOR="${OLD_VERSION%%.*}"
REST="${OLD_VERSION#*.}"
MINOR="${REST%%.*}"
PATCH="${REST#*.}"

case "$BUMP" in
  patch)
    PATCH=$((PATCH + 1))
    ;;
  minor)
    MINOR=$((MINOR + 1))
    PATCH=0
    ;;
  major)
    MAJOR=$((MAJOR + 1))
    MINOR=0
    PATCH=0
    ;;
  *)
    # 显式版本号用 grep 严格校验，bash case 的 glob 通不过带多余点号的串
    if ! printf '%s' "$BUMP" | grep -qE '^[0-9]+\.[0-9]+\.[0-9]+$'; then
      usage
    fi
    MAJOR="${BUMP%%.*}"
    REST="${BUMP#*.}"
    MINOR="${REST%%.*}"
    PATCH="${REST#*.}"
    ;;
esac
NEW_VERSION="${MAJOR}.${MINOR}.${PATCH}"

if [ "$NEW_VERSION" = "$OLD_VERSION" ]; then
  die "新版本与当前版本相同 ($OLD_VERSION)"
fi

TAG="v$NEW_VERSION"
if git rev-parse -q --verify "refs/tags/$TAG" >/dev/null; then
  die "本地已存在 tag $TAG"
fi
if git ls-remote --tags origin "refs/tags/$TAG" 2>/dev/null | grep -q "$TAG"; then
  die "远程 origin 已存在 tag $TAG"
fi

# 改写版本号
perl -pi -e 's/^__version__ = "\d+\.\d+\.\d+"$/__version__ = "'"$NEW_VERSION"'"/' "$VERSION_FILE"
grep -q '^__version__ = "'"$NEW_VERSION"'"$' "$VERSION_FILE" \
  || die "版本号改写失败，$VERSION_FILE 未包含 $NEW_VERSION"

# 同步 README 中的 PyPI 版本链接；没有该链接时跳过并提示
if grep -q 'pypi.org/project/snow-agent/[0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*/' "$README_FILE"; then
  perl -pi -e 's{pypi\.org/project/snow-agent/\d+\.\d+\.\d+/}{pypi.org/project/snow-agent/'"$NEW_VERSION"'/}g' "$README_FILE"
else
  echo "提示: $README_FILE 中未发现 PyPI 版本链接，跳过 README 同步。"
fi

git add "$VERSION_FILE" "$README_FILE"
git commit -m "chore: 发布 $TAG"

# 推送与打 tag
push_note="未配置 origin，跳过推送；请自行推送分支与 tag。"
if git remote get-url origin >/dev/null 2>&1; then
  git push origin "$branch"
  git tag -a "$TAG" -m "snow-agent $TAG"
  git push origin "$TAG"
  push_note="已推送 $branch 与 $TAG 到 origin。"
else
  git tag -a "$TAG" -m "snow-agent $TAG"
fi

echo "发布完成: $OLD_VERSION -> $NEW_VERSION"
echo "commit: $(git rev-parse --short HEAD)"
echo "tag: $TAG"
echo "$push_note"
echo "GitHub Actions Release 工作流将随 tag 推送触发（需 origin）。"
