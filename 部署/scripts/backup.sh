#!/usr/bin/env bash
set -euo pipefail
umask 077

if [[ "$(id -u)" -ne 0 ]]; then
  echo "请用 root 运行备份脚本。" >&2
  exit 1
fi

INSTALL_DIR=/opt/agentteam
DATA_DIR=/var/lib/agentteam
BACKUP_DIR="$DATA_DIR/备份"
STAMP="$(date +%Y%m%d-%H%M%S)"
TARGET="$BACKUP_DIR/agentteam-$STAMP.tar.gz"
mkdir -p "$BACKUP_DIR"
WORK_DIR="$(mktemp -d)"
trap 'rm -rf "$WORK_DIR"' EXIT
mkdir -p "$WORK_DIR/app" "$WORK_DIR/data"

items=()
for item in .env 配置 技能; do
  if [[ -e "$INSTALL_DIR/$item" ]]; then
    cp -a "$INSTALL_DIR/$item" "$WORK_DIR/app/"
    items+=("$item")
  fi
done
shopt -s dotglob nullglob
for item in "$DATA_DIR"/*; do
  if [[ "$(basename "$item")" != "备份" ]]; then
    cp -a "$item" "$WORK_DIR/data/"
    items+=(data)
  fi
done
shopt -u dotglob nullglob
if [[ "${#items[@]}" -eq 0 ]]; then
  echo "备份失败：没有可备份的数据。" >&2
  exit 1
fi
tar -czf "$TARGET" -C "$WORK_DIR" app data
if [[ ! -s "$TARGET" ]]; then
  rm -f "$TARGET"
  echo "备份失败：没有可备份的数据。" >&2
  exit 1
fi
chmod 600 "$TARGET"
sha256sum "$TARGET" > "$TARGET.sha256"
find "$BACKUP_DIR" -maxdepth 1 -type f -name 'agentteam-*.tar.gz*' -mtime +14 -delete
echo "备份完成：$TARGET"
