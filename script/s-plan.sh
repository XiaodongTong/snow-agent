#!/usr/bin/env bash
# 计算 proposals/ 下的规范方案文件路径；编号与目录由本脚本唯一决定，AI 不得手工猜测。
# 用法：
#   s-plan.sh list                     列出现有主题目录（不含 complete/）
#   s-plan.sh next <子目录> <主题>     输出下一个规范文件路径，必要时创建子目录
set -euo pipefail

usage() {
  echo "用法: s-plan.sh list | s-plan.sh next <子目录> <主题>" >&2
  exit 1
}

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PROPOSALS="$ROOT/proposals"

[ "$#" -ge 1 ] || usage
CMD="$1"

case "$CMD" in
  list)
    [ "$#" -eq 1 ] || usage
    if [ ! -d "$PROPOSALS" ]; then
      exit 0
    fi
    for dir in "$PROPOSALS"/*/; do
      [ -d "$dir" ] || continue
      name="$(basename "$dir")"
      [ "$name" = "complete" ] && continue
      count=$(find "$dir" -maxdepth 1 -name '[0-9][0-9]-*-plan.md' -type f | wc -l | tr -d ' ')
      echo "$name ($count)"
    done
    ;;

  next)
    [ "$#" -eq 3 ] || usage
    TOPIC="$2"
    SUBJECT="$3"

    case "$TOPIC" in
      ""|"."|".."|"complete")
        echo "错误: 子目录不能为空，且不得使用 complete（保留目录）。" >&2
        exit 1
        ;;
    esac
    case "$TOPIC" in
      */*|*\\*)
        echo "错误: 子目录只能是一级目录，不接受路径分隔符: $TOPIC" >&2
        exit 1
        ;;
    esac
    if ! printf '%s' "$SUBJECT" | grep -qE '^[a-z0-9]+(-[a-z0-9]+)*$'; then
      echo "错误: 主题必须是 kebab-case（小写字母、数字、连字符）: $SUBJECT" >&2
      exit 1
    fi

    TOPIC_DIR="$PROPOSALS/$TOPIC"
    if [ ! -d "$TOPIC_DIR" ]; then
      echo "提示: 子目录不存在，将新建 $TOPIC_DIR" >&2
    fi

    MAX=0
    if [ -d "$TOPIC_DIR" ]; then
      for f in "$TOPIC_DIR"/[0-9][0-9]-*-plan.md; do
        [ -e "$f" ] || continue
        base="$(basename "$f")"
        num="${base%%-*}"
        num="${num#0}"
        [ -z "$num" ] && num=0
        num=$((10#$num))
        if [ "$num" -gt "$MAX" ]; then
          MAX=$num
        fi
      done
    fi
    NEXT=$(printf '%02d' $((MAX + 1)))

    mkdir -p "$TOPIC_DIR"
    echo "$TOPIC_DIR/${NEXT}-${SUBJECT}-plan.md"
    ;;

  *)
    usage
    ;;
esac
