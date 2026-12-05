#!/usr/bin/env bash
set -euo pipefail
umask 077

DOMAIN="${1:-}"
EMAIL="${2:-}"
INSTALL_DIR=/opt/agentteam
DATA_DIR=/var/lib/agentteam

if [[ "$(id -u)" -ne 0 ]]; then
  echo "请用 root 运行：sudo bash deploy.sh 你的域名 你的邮箱" >&2
  exit 1
fi
if [[ ! "$DOMAIN" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*[A-Za-z0-9]$ ]]; then
  echo "用法：sudo bash deploy.sh agent.example.com admin@example.com" >&2
  exit 1
fi
if [[ ! -f "$(dirname "$0")/SHA256SUMS" ]]; then
  echo "缺少 SHA256SUMS，拒绝部署不完整的包。" >&2
  exit 1
fi

SOURCE_DIR="$(cd "$(dirname "$0")" && pwd)"
WORK_DIR="$(mktemp -d)"
trap 'rm -rf "$WORK_DIR"' EXIT
cp -a "$SOURCE_DIR/." "$WORK_DIR/"
(cd "$WORK_DIR" && sha256sum -c SHA256SUMS >/dev/null)

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y python3 python3-venv python3-pip nginx rsync curl openssl

if ! id agentteam >/dev/null 2>&1; then
  useradd --system --home-dir "$INSTALL_DIR" --shell /usr/sbin/nologin agentteam
fi
install -d -o agentteam -g agentteam -m 750 "$INSTALL_DIR" "$DATA_DIR"
install -d -m 750 "$DATA_DIR/备份"

if [[ ! -f "$INSTALL_DIR/.env" ]]; then
  TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
  cat > "$INSTALL_DIR/.env" <<EOF
WDA_SERVER_MODE=1
WDA_WEB_TOKEN=$TOKEN
WDA_STORAGE_ROOT=$DATA_DIR
WDA_SKILLS_DIR=$INSTALL_DIR/技能
AI_PROVIDER=deepseek
AI_API_KEY=
AI_BASE_URL=
AI_MODEL=
EOF
  chmod 600 "$INSTALL_DIR/.env"
  echo "已生成访问令牌。请用 sudo cat $INSTALL_DIR/.env 查看，勿截图外发。"
else
  if ! grep -q '^WDA_WEB_TOKEN=.\{32\}' "$INSTALL_DIR/.env"; then
    echo "$INSTALL_DIR/.env 中缺少至少 32 位 WDA_WEB_TOKEN。" >&2
    exit 1
  fi
fi

rsync -a --exclude '.env' --exclude '.venv/' --exclude '数据/' --exclude '配置/配置.yaml' \
  "$WORK_DIR/" "$INSTALL_DIR/"
if [[ ! -f "$INSTALL_DIR/配置/配置.yaml" ]]; then
  cp "$INSTALL_DIR/配置/配置示例-server.yaml" "$INSTALL_DIR/配置/配置.yaml"
fi
chown -R agentteam:agentteam "$INSTALL_DIR"
chmod 600 "$INSTALL_DIR/.env"

if [[ ! -x "$INSTALL_DIR/.venv/bin/python" ]]; then
  runuser -u agentteam -- python3 -m venv "$INSTALL_DIR/.venv"
fi
runuser -u agentteam -- "$INSTALL_DIR/.venv/bin/pip" install --upgrade pip
runuser -u agentteam -- "$INSTALL_DIR/.venv/bin/pip" install -r "$INSTALL_DIR/requirements-server.txt"

install -m 644 "$INSTALL_DIR/systemd/agentteam.service" /etc/systemd/system/agentteam.service
systemctl daemon-reload
systemctl enable --now agentteam

if [[ ! -f /etc/nginx/sites-available/agentteam ]]; then
  sed "s/agent\.example/$DOMAIN/g" "$INSTALL_DIR/nginx/agentteam.conf" \
    > /etc/nginx/sites-available/agentteam
  ln -sfn /etc/nginx/sites-available/agentteam /etc/nginx/sites-enabled/agentteam
  rm -f /etc/nginx/sites-enabled/default
fi
nginx -t

if [[ -n "$EMAIL" ]]; then
  apt-get install -y certbot python3-certbot-nginx
  certbot --nginx --non-interactive --agree-tos --redirect -m "$EMAIL" -d "$DOMAIN"
fi
systemctl reload nginx

for _ in 1 2 3 4 5; do
  if curl -fsS http://127.0.0.1:8848/api/auth/status >/dev/null; then
    break
  fi
  sleep 2
done
curl -fsS http://127.0.0.1:8848/api/auth/status >/dev/null
systemctl is-active --quiet agentteam
systemctl is-active --quiet nginx

echo "部署完成：https://$DOMAIN"
echo "服务状态：systemctl status agentteam --no-pager"
echo "备份命令：$INSTALL_DIR/scripts/backup.sh"
