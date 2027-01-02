#!/usr/bin/env bash
# 发布打版：升级 src/snow_agent/__init__.py 的 __version__ 与 README 的 PyPI 链接，
# 创建发布 commit 与 vX.Y.Z tag 并推送。
# 用法：s-tag.sh [1|2|3|X.Y.Z]：1=大版本 2=中间版本 3=小版本（缺省） X.Y.Z=指定版本
set -euo pipefail

usage() {
  echo "用法: s-tag.sh [1|2|3|X.Y.Z]（1=大版本 2=中间版本 3=小版本，缺省为 3；X.Y.Z=指定版本）" >&2
  exit 1
}

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

VERSION_FILE="src/snow_agent/__init__.py"
README_FILE="README.md"

[ "$#" -le 1 ] || usage
BUMP="${1:-3}"

die() {
  echo "错误: $1" >&2
  exit 1
}

# 机制性防撞（非发布门禁）
[ -f "$VERSION_FILE" ] || die "未找到 $VERSION_FILE"

branch="$(git branch --show-current)"

version_line="$(grep -E '^__version__ = "[0-9]+\.[0-9]+\.[0-9]+"$' "$VERSION_FILE")" \
  || die "$VERSION_FILE 中未找到 __version__ 行"
OLD_VERSION="$(printf '%s' "$version_line" | sed -E 's/^__version__ = "([0-9]+\.[0-9]+\.[0-9]+)"$/\1/')"

MAJOR="${OLD_VERSION%%.*}"
REST="${OLD_VERSION#*.}"
MINOR="${REST%%.*}"
PATCH="${REST#*.}"

case "$BUMP" in
  3|patch)
    PATCH=$((PATCH + 1))
    ;;
  2|minor)
    MINOR=$((MINOR + 1))
    PATCH=0
    ;;
  1|major)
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

python3 script/check_source_budget.py

# 改写版本号
perl -pi -e 's/^__version__ = "\d+\.\d+\.\d+"$/__version__ = "'"$NEW_VERSION"'"/' "$VERSION_FILE"
grep -q '^__version__ = "'"$NEW_VERSION"'"$' "$VERSION_FILE" \
  || die "版本号改写失败，$VERSION_FILE 未包含 $NEW_VERSION"

# 同步 README 中的 PyPI 版本链接与文案；没有该链接时跳过并提示
if grep -q 'pypi.org/project/snow-agent/[0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*/' "$README_FILE"; then
  perl -pi -e 's{\[\d+\.\d+\.\d+([^]]*)\]\(https://pypi\.org/project/snow-agent/\d+\.\d+\.\d+/\)}{['"$NEW_VERSION"'$1](https://pypi.org/project/snow-agent/'"$NEW_VERSION"'/)}g; s{pypi\.org/project/snow-agent/\d+\.\d+\.\d+/}{pypi.org/project/snow-agent/'"$NEW_VERSION"'/}g' "$README_FILE"
else
  echo "提示: $README_FILE 中未发现 PyPI 版本链接，跳过 README 同步。"
fi

git add "$VERSION_FILE" "$README_FILE"
git commit -m "chore: 发布 $TAG"

# 推送与打 tag
has_origin=0
push_note="未配置 origin，跳过推送；请自行推送分支与 tag。"
if git remote get-url origin >/dev/null 2>&1; then
  has_origin=1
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

if [ "$has_origin" -eq 0 ]; then
  exit 0
fi

# 等待各渠道发布完成后更新本机的 PyPI 安装。
TIMEOUT_SECONDS="${S_TAG_WAIT_TIMEOUT:-900}"
POLL_INTERVAL="${S_TAG_POLL_INTERVAL:-5}"
PYPI_URL_BASE="${S_TAG_PYPI_URL_BASE:-https://pypi.org/pypi/snow-agent}"

pypi_has_version() {
  python3 - "$PYPI_URL_BASE/$1/json" "$1" <<'PY'
import json, sys, urllib.request
url, expected = sys.argv[1], sys.argv[2]
try:
    req = urllib.request.Request(url, headers={"Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        status = getattr(resp, "status", None) or resp.getcode()
        if status not in (None, 200):
            sys.exit(1)
        data = json.loads(resp.read().decode("utf-8"))
        sys.exit(0 if data.get("info", {}).get("version") == expected else 1)
except Exception:
    sys.exit(1)
PY
}

gh_release_state() {
  if ! command -v gh >/dev/null 2>&1; then
    echo "unknown"
    return 0
  fi
  gh run list --workflow Release --branch "$TAG" --limit 1 --json status,conclusion \
    --jq 'if length == 0 then "pending" else "\(.[0].status):\(.[0].conclusion // "")" end' 2>/dev/null \
    || echo "unknown"
}

upgrade_local_snow() {
  local index_url="https://pypi.org/simple"
  if command -v uv >/dev/null 2>&1 && uv tool list 2>/dev/null | grep -q '^snow-agent '; then
    uv tool install --force --refresh --index-url "$index_url" "snow-agent==$NEW_VERSION"
  elif command -v pipx >/dev/null 2>&1 && pipx list 2>/dev/null | grep -q 'package snow-agent '; then
    pipx install --force --pip-args="--index-url $index_url" "snow-agent==$NEW_VERSION"
  elif command -v uv >/dev/null 2>&1; then
    uv tool install --force --refresh --index-url "$index_url" "snow-agent==$NEW_VERSION"
  else
    python3 -m pip install --upgrade --index-url "$index_url" "snow-agent==$NEW_VERSION"
  fi
}

echo "等待 GitHub Actions Release 工作流与 PyPI 发布 ${NEW_VERSION}（超时 ${TIMEOUT_SECONDS}s）..."
deadline=$((SECONDS + TIMEOUT_SECONDS))
release_ready=0

release_and_pypi_ready() {
  local gh_state
  gh_state="$(gh_release_state)"
  case "$gh_state" in
    completed:success)
      pypi_has_version "$NEW_VERSION"
      ;;
    completed:*)
      local conclusion="${gh_state#completed:}"
      echo "提示: GitHub Actions Release 工作流未通过（conclusion=${conclusion:-unknown}），忽略并结束，跳过本地 snow 更新。"
      exit 0
      ;;
    unknown)
      # Without gh access, the public installer asset confirms the draft has been published.
      curl -fsIL --max-time 10 \
        "https://github.com/snow-ai-labs/snow-agent/releases/download/$TAG/install.sh" \
        >/dev/null 2>&1 && pypi_has_version "$NEW_VERSION"
      ;;
    *) return 1 ;;
  esac
}

sleep_until_deadline() {
  local remaining=$((deadline - SECONDS))
  if [ "$remaining" -le 0 ]; then
    return 1
  fi
  local sleep_sec="$POLL_INTERVAL"
  if [ "$remaining" -lt "$sleep_sec" ]; then
    sleep_sec="$remaining"
  fi
  sleep "$sleep_sec"
}

while [ "$SECONDS" -lt "$deadline" ]; do
  if release_and_pypi_ready; then
    release_ready=1
    break
  fi
  sleep_until_deadline || break
done

if [ "$release_ready" -ne 1 ] && ! release_and_pypi_ready; then
  echo "提示: 等待 ${TIMEOUT_SECONDS}s 后仍未检测到 ${NEW_VERSION} 完成发布，忽略并结束，跳过本地 snow 更新。"
  exit 0
fi

echo "检测到 PyPI 已发布 snow-agent ${NEW_VERSION}，正在更新本地 snow 版本..."
upgraded=0
while :; do
  if upgrade_local_snow; then
    upgraded=1
    break
  fi
  if [ "$SECONDS" -ge "$deadline" ]; then
    break
  fi
  echo "等待 PyPI Simple 索引边缘缓存同步，${POLL_INTERVAL}s 后重试..."
  sleep_until_deadline || break
done

if [ "$upgraded" -eq 1 ]; then
  installed_ver="$(snow --version 2>/dev/null || snow-agent --version 2>/dev/null || echo "$NEW_VERSION")"
  echo "本地 snow 已更新: $installed_ver"
else
  echo "提示: 本地 snow 更新在超时时间内未完成，忽略并结束。"
fi
