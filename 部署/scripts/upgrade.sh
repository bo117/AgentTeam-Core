#!/usr/bin/env bash
set -euo pipefail
umask 077

if [[ "$(id -u)" -ne 0 ]]; then
  echo "请用 root 运行升级脚本。" >&2
  exit 1
fi
if [[ $# -ne 1 || ! -f "$1" ]]; then
  echo "用法：sudo bash upgrade.sh AgentTeam-Server-版本-linux-x64.tar.gz" >&2
  exit 1
fi

PACKAGE="$(readlink -f "$1")"
INSTALL_DIR=/opt/agentteam
WORK_DIR="$(mktemp -d)"
trap 'rm -rf "$WORK_DIR"' EXIT
tar -xzf "$PACKAGE" -C "$WORK_DIR"
mapfile -t ROOTS < <(find "$WORK_DIR" -mindepth 1 -maxdepth 1 -type d)
if [[ "${#ROOTS[@]}" -ne 1 ]]; then
  echo "升级包目录结构不正确。" >&2
  exit 1
fi
SOURCE_DIR="${ROOTS[0]}"
if [[ ! -f "$SOURCE_DIR/SHA256SUMS" ]]; then
  echo "升级包缺少完整性清单。" >&2
  exit 1
fi
(cd "$SOURCE_DIR" && sha256sum -c SHA256SUMS >/dev/null)

bash "$SOURCE_DIR/scripts/backup.sh"

systemctl stop agentteam
rsync -a --exclude '.env' --exclude '.venv/' --exclude '数据/' --exclude '配置/配置.yaml' \
  "$SOURCE_DIR/" "$INSTALL_DIR/"
chown -R agentteam:agentteam "$INSTALL_DIR"
chmod 600 "$INSTALL_DIR/.env"
runuser -u agentteam -- "$INSTALL_DIR/.venv/bin/pip" install -r "$INSTALL_DIR/requirements-server.txt"
install -m 644 "$INSTALL_DIR/systemd/agentteam.service" /etc/systemd/system/agentteam.service
systemctl daemon-reload
systemctl start agentteam

if [[ ! -f /etc/nginx/sites-available/agentteam ]]; then
  echo "未找到既有 Nginx 配置；保留现有反向代理，不自动覆盖。" >&2
fi
curl -fsS http://127.0.0.1:8848/api/auth/status >/dev/null
systemctl is-active --quiet agentteam
echo "升级完成。访问令牌、配置与业务数据均已保留。"
