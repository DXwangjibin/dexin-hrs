#!/usr/bin/env bash
# 德信收益分配系统 Linux 一键安装 / 升级脚本
#
# 用法（root 执行）：
#   sudo bash deploy/install_linux.sh            # 首次安装或升级
#   sudo HRS_PORT=8000 HRS_HOST=192.168.1.10 bash deploy/install_linux.sh
#
# 做的事：
#   1. 安装系统依赖（python3、venv、sqlite3、git），支持 apt / dnf / yum
#   2. 创建运行用户 hrs，代码放在 /opt/dexin-hrs（脚本所在仓库会被复制过去）
#   3. 创建虚拟环境、安装依赖、首次生成 .env（随机密钥）
#   4. 数据库迁移、收集静态文件
#   5. 注册 systemd 服务 dexin-hrs（开机自启）
#   6. 写入定时任务：每天 9:00 检查发送对账表，每天 2:00 备份数据库（保留 30 天）
set -euo pipefail

APP_DIR=${HRS_APP_DIR:-/opt/dexin-hrs}
APP_USER=${HRS_USER:-hrs}
PORT=${HRS_PORT:-8000}
HOST=${HRS_HOST:-$(hostname -I 2>/dev/null | awk '{print $1}')}
BACKUP_DIR=${HRS_BACKUP_DIR:-/var/backups/dexin-hrs}
SRC_DIR=$(cd "$(dirname "$0")/.." && pwd)

[ "$(id -u)" = 0 ] || { echo "请用 root 运行：sudo bash $0"; exit 1; }

echo "==> 1/6 安装系统依赖"
if command -v apt-get >/dev/null; then
  apt-get update -qq
  apt-get install -y -qq python3 python3-venv python3-pip sqlite3 git rsync curl >/dev/null
elif command -v dnf >/dev/null; then
  dnf install -y -q python3 python3-pip sqlite git rsync curl cronie
  systemctl enable --now crond
elif command -v yum >/dev/null; then
  yum install -y -q python3 python3-pip sqlite git rsync curl cronie
  systemctl enable --now crond
else
  echo "未识别的包管理器，请手动安装 python3(>=3.11)、sqlite3、git、rsync"; exit 1
fi

PY=$(command -v python3.13 || command -v python3.12 || command -v python3.11 || command -v python3)
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
  echo "需要 Python 3.11 及以上，当前为 $("$PY" -V)。"
  echo "Ubuntu 22.04+/Debian 12+/Rocky 9（dnf install python3.11）均可满足。"; exit 1
fi
echo "    使用 $("$PY" -V)"

echo "==> 2/6 创建用户和目录"
id "$APP_USER" >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin "$APP_USER"
mkdir -p "$APP_DIR" "$BACKUP_DIR"
if [ "$SRC_DIR" != "$APP_DIR" ]; then
  rsync -a --delete --exclude .venv --exclude .env --exclude db.sqlite3 --exclude logs \
        --exclude staticfiles "$SRC_DIR"/ "$APP_DIR"/
fi
mkdir -p "$APP_DIR/logs"

echo "==> 3/6 虚拟环境和依赖"
[ -d "$APP_DIR/.venv" ] || "$PY" -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install -q --upgrade pip
"$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

if [ ! -f "$APP_DIR/.env" ]; then
  SECRET=$("$APP_DIR/.venv/bin/python" -c "import secrets;print(secrets.token_urlsafe(50))")
  cat > "$APP_DIR/.env" <<EOF
HRS_DEBUG=false
HRS_SECRET_KEY=$SECRET
HRS_ALLOWED_HOSTS=$HOST,localhost,127.0.0.1
HRS_CSRF_TRUSTED_ORIGINS=
HRS_HTTPS=false
HRS_SITE_URL=http://$HOST:$PORT
HRS_DB_PATH=$APP_DIR/db.sqlite3
EOF
  echo "    已生成 $APP_DIR/.env（访问地址 http://$HOST:$PORT，用域名访问时请修改 HRS_ALLOWED_HOSTS 和 HRS_SITE_URL）"
fi
chown -R "$APP_USER:$APP_USER" "$APP_DIR" "$BACKUP_DIR"
chmod 600 "$APP_DIR/.env"

echo "==> 4/6 数据库迁移和静态文件"
runuser -u "$APP_USER" -- bash -c "cd '$APP_DIR' && .venv/bin/python manage.py migrate --noinput -v0 && \
  .venv/bin/python manage.py collectstatic --noinput -v0 && .venv/bin/python manage.py check -v0"

if [ -n "${HRS_NO_SYSTEMD:-}" ]; then
  echo "==> 已设置 HRS_NO_SYSTEMD，跳过服务和定时任务注册"
  exit 0
fi

echo "==> 5/6 注册 systemd 服务"
cat > /etc/systemd/system/dexin-hrs.service <<EOF
[Unit]
Description=Dexin HRS 收益分配系统
After=network.target

[Service]
User=$APP_USER
Group=$APP_USER
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/.venv/bin/waitress-serve --listen=0.0.0.0:$PORT --threads=8 config.wsgi:application
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable dexin-hrs >/dev/null 2>&1
systemctl restart dexin-hrs

echo "==> 6/6 定时任务（对账邮件、备份）"
cat > /etc/cron.d/dexin-hrs <<EOF
# 每天 9:00 检查是否到“每月发送日”，到了就发上月对账表（已发不重发，失败次日重试）
0 9 * * * $APP_USER cd $APP_DIR && .venv/bin/python manage.py send_statements --scheduled >> logs/statements.log 2>&1
# 每天 2:00 备份数据库，保留 30 天
0 2 * * * $APP_USER sqlite3 $APP_DIR/db.sqlite3 ".backup '$BACKUP_DIR/hrs-\$(date +\%F).sqlite3'" && find $BACKUP_DIR -name 'hrs-*.sqlite3' -mtime +30 -delete
EOF
chmod 644 /etc/cron.d/dexin-hrs

sleep 2
if curl -fsS -o /dev/null "http://127.0.0.1:$PORT/login/"; then
  echo
  echo "安装完成：http://$HOST:$PORT"
else
  echo "服务未正常响应，请查看：journalctl -u dexin-hrs -n 50"; exit 1
fi

if ! runuser -u "$APP_USER" -- bash -c "cd '$APP_DIR' && .venv/bin/python manage.py shell -c \
  'from django.contrib.auth.models import User; import sys; sys.exit(0 if User.objects.filter(is_superuser=True).exists() else 1)'"; then
  echo
  echo "下一步：创建管理员账号"
  echo "  cd $APP_DIR && runuser -u $APP_USER -- .venv/bin/python manage.py createsuperuser"
fi
echo "防火墙放行端口（如需要）：ufw allow $PORT/tcp  或  firewall-cmd --add-port=$PORT/tcp --permanent && firewall-cmd --reload"
