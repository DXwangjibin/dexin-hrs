#!/bin/bash
# 每日备份云 MySQL 到 /var/backups/dexin-hrs，保留 30 天。
#
# 宿主机不需要装 mysql 客户端：用官方 mysql:8.0 镜像里的 mysqldump，走 --network host 连云库。
# 连接凭据放在 600 权限的 /opt/dexin-hrs/.backup.cnf（[client] 段，不进 git）。
#
# 用法：sh /opt/dexin-hrs/deploy/backup_mysql.sh
# 环境变量：HRS_BACKUP_DIR（默认 /var/backups/dexin-hrs）、HRS_BACKUP_CNF（默认 /opt/dexin-hrs/.backup.cnf）、
#          HRS_DB_NAME（不传则从应用的 .env 里读 HRS_DB_NAME）、HRS_ENV_FILE（默认 /opt/dexin-hrs/.env）
set -eu
umask 077

BACKUP_DIR="${HRS_BACKUP_DIR:-/var/backups/dexin-hrs}"
CNF="${HRS_BACKUP_CNF:-/opt/dexin-hrs/.backup.cnf}"
ENV_FILE="${HRS_ENV_FILE:-/opt/dexin-hrs/.env}"

# 库名以应用实际使用的为准：各处建库名并不统一（dexin_hrs、dexin-hrs 都有），
# 猜错库名时 mysqldump 只报错不输出，容易留下一个“成功”的空备份。
if [ -z "${HRS_DB_NAME:-}" ]; then
  HRS_DB_NAME=$(sed -n 's/^[[:space:]]*HRS_DB_NAME[[:space:]]*=[[:space:]]*//p' "$ENV_FILE" 2>/dev/null | tail -n 1 \
    | tr -d '"'"'"'\r[:space:]')
fi
[ -n "$HRS_DB_NAME" ] || { echo "无法确定要备份的库名：请设置 HRS_DB_NAME，或在 $ENV_FILE 里写 HRS_DB_NAME" >&2; exit 1; }
DB_NAME="$HRS_DB_NAME"

[ -r "$CNF" ] || { echo "缺少备份凭据文件：$CNF" >&2; exit 1; }
mkdir -p "$BACKUP_DIR"

TS=$(date +%F)
TARGET="$BACKUP_DIR/${DB_NAME}-${TS}.sql.gz"
RAW="${TARGET%.gz}"

# --single-transaction：InnoDB 一致性快照，不锁表
# --set-gtid-purged=OFF：腾讯云 CDB 不支持在导入时设置 GTID_PURGED
# --no-tablespaces：避免依赖 PROCESS 权限，导入更省事
# 导出和压缩分两步：写成管道时 mysqldump 的失败会被 gzip 的退出码掩盖，
# 留下一个 20 字节、能通过 -s 检查的空备份。
docker run --rm --network host -v "$CNF:/root/.my.cnf:ro" mysql:8.0 \
  mysqldump --defaults-extra-file=/root/.my.cnf \
  --single-transaction --set-gtid-purged=OFF --no-tablespaces --databases "$DB_NAME" \
  > "$RAW" || { rm -f "$RAW"; echo "mysqldump 失败，未生成备份" >&2; exit 1; }

# 空文件说明导出失败，删掉以免留下坏备份
[ -s "$RAW" ] || { rm -f "$RAW"; echo "备份文件为空，已删除" >&2; exit 1; }
gzip -f "$RAW"

find "$BACKUP_DIR" -name "${DB_NAME}-*.sql.gz" -mtime +30 -delete
echo "$(date '+%F %T') 备份完成 $TARGET $(du -h "$TARGET" | cut -f1)"
