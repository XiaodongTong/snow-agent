#!/usr/bin/env bash
# 计算 proposals/ 下的规范方案文件路径；编号与目录由本脚本唯一决定，AI 不得手工猜测。
# 用法：
#   s-plan.sh list                     列出现有主题目录及待处理方案数
#   s-plan.sh next <子目录> <主题>     输出下一个规范文件路径，必要时创建子目录
set -euo pipefail

usage() {
  echo "用法: s-plan.sh list | s-plan.sh next <子目录> <主题>" >&2
  exit 1
}

plan_numbers() {
  local dir file name number
  for dir in "$@"; do
    for file in "$dir"/*-*-plan.md; do
      [ -f "$file" ] || continue
      name=${file##*/}
      number=${name%%-*}
      if [[ "$number" =~ ^[0-9]{2,}$ ]]; then
        printf '%s\n' "$number"
      fi
    done
  done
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
      case "$name" in
        complete|completed) continue ;;
      esac
      count=$(plan_numbers "$dir" | wc -l | tr -d ' ')
      echo "$name ($count)"
    done
    ;;

  next)
    [ "$#" -eq 3 ] || usage
    TOPIC="$2"
    SUBJECT="$3"

    case "$TOPIC" in
      ""|"."|".."|complete|completed)
        echo "错误: 子目录不能为空，且不得使用保留目录名（.、..、complete、completed）。" >&2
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
    while IFS= read -r num; do
      num=$((10#$num))
      if [ "$num" -gt "$MAX" ]; then
        MAX=$num
      fi
    done < <(plan_numbers "$TOPIC_DIR" "$TOPIC_DIR/completed")
    NEXT=$(printf '%02d' $((MAX + 1)))

    mkdir -p "$TOPIC_DIR"
    echo "$TOPIC_DIR/${NEXT}-${SUBJECT}-plan.md"
    ;;

  *)
    usage
    ;;
esac
