# Linux 部署说明

适用于 Ubuntu 22.04+ / Debian 12+ / Rocky、AlmaLinux、CentOS Stream 9 等，需要 Python 3.11 及以上。
数据库是 SQLite（一个文件），不需要另装数据库。

## 1. 一键安装

在服务器上用 root 执行：

```bash
git clone https://github.com/DXwangjibin/dexin-hrs.git /tmp/dexin-hrs
sudo bash /tmp/dexin-hrs/deploy/install_linux.sh
```

可选参数（环境变量）：`HRS_PORT`（默认 8000）、`HRS_HOST`（访问 IP 或域名，默认本机第一个 IP）、
`HRS_APP_DIR`（默认 `/opt/dexin-hrs`）、`HRS_BACKUP_DIR`（默认 `/var/backups/dexin-hrs`）。

脚本会完成：

| 步骤 | 结果 |
|---|---|
| 系统依赖 | python3、venv、sqlite3、git、curl（apt / dnf / yum 自动识别） |
| 用户和目录 | 运行用户 `hrs`，程序在 `/opt/dexin-hrs` |
| 配置 | 首次生成 `/opt/dexin-hrs/.env`，含随机密钥，权限 600 |
| 数据库 | 迁移建表，写入四类业务规则和默认系统参数 |
| 服务 | systemd 服务 `dexin-hrs`，开机自启，异常自动重启 |
| 定时任务 | `/etc/cron.d/dexin-hrs`：每天 9:00 检查发送对账表；每天 2:00 备份数据库，保留 30 天 |

装完后创建管理员：

```bash
cd /opt/dexin-hrs && sudo runuser -u hrs -- .venv/bin/python manage.py createsuperuser
```

防火墙放行端口：`ufw allow 8000/tcp`，或 `firewall-cmd --add-port=8000/tcp --permanent && firewall-cmd --reload`。
然后浏览器打开 `http://服务器IP:8000`。

## 2. 首次使用

1. 用管理员登录，在“人员管理”录入每个人，进入人员编辑页点“开通账号”。系统生成初始密码（只显示一次），本人首次登录须修改密码。
   同一页面可以重置密码、停用账号、设为 GL（可编辑全部数据）。
   - GL：查看和编辑全部；合伙人（GP/LP）：查看全部，只读；非合伙人：只看自己的账户和贡献（系统参数可放开）。
2. 系统参数：核对社保公积金基数和比例；填写 SMTP（授权码加密保存），点“发送测试邮件”验证。
3. 公司账户：录入一笔“初始余额”。
4. 录入项目、付款阶段和分工。

## 3. 日常运维

```bash
systemctl status dexin-hrs          # 服务状态
journalctl -u dexin-hrs -n 100      # 服务日志
tail -f /opt/dexin-hrs/logs/statements.log   # 对账邮件日志
ls /var/backups/dexin-hrs/          # 数据库备份
```

**升级：**把新代码拉到任意目录，再跑一次安装脚本即可。脚本保留 `.env`、数据库和日志，自动迁移并重启服务：

```bash
cd /tmp/dexin-hrs && git pull && sudo bash deploy/install_linux.sh
```

**恢复备份：**

```bash
systemctl stop dexin-hrs
cp /var/backups/dexin-hrs/hrs-2026-12-01.sqlite3 /opt/dexin-hrs/db.sqlite3 && chown hrs:hrs /opt/dexin-hrs/db.sqlite3
systemctl start dexin-hrs
```

建议定期把 `/var/backups/dexin-hrs` 再拷到另一台机器或网盘。

## 4. 域名和 https（可选）

参考 `deploy/nginx.conf` 配置 Nginx 反向代理，并按文件开头的说明修改 `.env`，
把服务监听改为 `127.0.0.1:8000`（编辑 `/etc/systemd/system/dexin-hrs.service` 后 `systemctl daemon-reload && systemctl restart dexin-hrs`）。

## 5. 配置项（/opt/dexin-hrs/.env）

| 变量 | 说明 |
|---|---|
| `HRS_SECRET_KEY` | 随机密钥，安装时自动生成。**更换后需要重新填写 SMTP 授权码** |
| `HRS_ALLOWED_HOSTS` | 允许访问的 IP / 域名，逗号分隔 |
| `HRS_SITE_URL` | 系统访问地址，写在对账邮件里 |
| `HRS_CSRF_TRUSTED_ORIGINS`、`HRS_HTTPS` | 使用 https 域名时填写 |
| `HRS_DB_PATH` | SQLite 数据库文件位置（默认项目目录 `db.sqlite3`） |
| `HRS_DB_HOST`、`HRS_DB_PORT`、`HRS_DB_NAME`、`HRS_DB_USER`、`HRS_DB_PASSWORD` | 配置后改用 MySQL，详见第 6 节 |
| `HRS_DB_CONN_MAX_AGE` | MySQL 连接复用秒数，默认 60 |
| `HRS_EMAIL_*` | SMTP 兜底配置，页面“系统参数”未填写时使用 |
| `HRS_COMPANY_NAME`、`HRS_SYSTEM_NAME` | 页面、邮件、后台显示的公司名与系统名，默认“德新科技”“收益分配系统” |

修改 `.env` 后执行 `systemctl restart dexin-hrs`。

## 6. 切换到 MySQL（可选）

默认仍是 SQLite；`.env` 里填了 `HRS_DB_HOST` 就切到 MySQL，业务代码与模板无需改动。
驱动用 PyMySQL（纯 Python，`requirements.txt` 已含），镜像不需要编译工具。

**1）建库（MySQL 8.0+，必须 utf8mb4）**

```sql
CREATE DATABASE dexin_hrs CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
CREATE USER 'dexin_hrs'@'%' IDENTIFIED BY '换成强口令';
GRANT ALL PRIVILEGES ON dexin_hrs.* TO 'dexin_hrs'@'%';
```

**2）`.env` 增加**

```ini
HRS_DB_HOST=127.0.0.1
HRS_DB_PORT=3306
HRS_DB_NAME=dexin_hrs
HRS_DB_USER=dexin_hrs
HRS_DB_PASSWORD=换成强口令
```

**3）建表并搬数据**

先停掉旧环境服务（迁移期间不能再写入），再导出、导入。新环境的 `HRS_SECRET_KEY` 必须与旧环境相同，否则已保存的 SMTP 授权码无法解密，需要重新填写。

```bash
# 旧环境（SQLite）导出整库：账号密码哈希原样带走，不需要重置密码。
# 必须整库导出。只导出部分模型会漏掉项目、回款、分工、账户流水、季度结算、公司账户
# 和 GL 组（auth.group）：导入时要么报外键错误，要么管理员失去管理权限、业务数据全部为空。
python manage.py dumpdata --exclude contenttypes --exclude sessions --exclude admin.logentry \
  --indent 2 -o hrs.json

# 新环境（MySQL，已配好 HRS_DB_*）：建表 + 导入
python manage.py migrate --noinput
python manage.py loaddata hrs.json
```

导入后在**两个环境各执行一次**下面的命令，输出必须完全一致（行数、账户与公司账户合计、全部用户的密码哈希摘要）：

```bash
python manage.py shell -c "import hashlib; from django.contrib.auth.models import User, Group; from core import models as m; from django.db.models import Sum; print(User.objects.count(), Group.objects.count(), m.Partner.objects.count(), m.Project.objects.count(), m.PaymentStage.objects.count(), m.AccountEntry.objects.count(), m.AccountEntry.objects.aggregate(s=Sum('amount'))['s'], m.CompanyEntry.objects.aggregate(s=Sum('amount'))['s'], hashlib.sha256(repr(sorted(User.objects.values_list('username', 'password'))).encode()).hexdigest())"
```

核对无误后删除 `hrs.json`（内含密码哈希和授权码密文）。旧库文件先保留：把 `.env` 里的 `HRS_DB_*` 去掉并重启，就回到 SQLite。

**4）备份改成 mysqldump**

把连接凭据写到 600 权限的 `/opt/dexin-hrs/.backup.cnf`（不进 git）：

```ini
[client]
host=172.21.16.17
port=3306
user=dexinhr
password=口令
default-character-set=utf8mb4
```

然后用仓库里的 `deploy/backup_mysql.sh`（宿主机不需要装 mysql 客户端，脚本用 `mysql:8.0` 镜像里的 mysqldump）：

```cron
0 2 * * * root bash /opt/dexin-hrs/deploy/backup_mysql.sh >> /opt/dexin-hrs/logs/backup.log 2>&1
```

备份落在 `/var/backups/dexin-hrs/dexin_hrs-YYYY-MM-DD.sql.gz`（只有 root 可读），脚本内自动清理 30 天前的文件。mysqldump 失败时脚本以非零退出、不留下备份文件，日志里会有 `备份完成` 才代表成功。

还原：备份里有 `CREATE DATABASE` 和 `USE` 语句，导入会覆盖同名的库。先停应用，再用同一个凭据文件导入（下面的命令未在真实环境演练过，首次恢复前请先在测试库验证）：

```bash
gunzip -c /var/backups/dexin-hrs/dexin_hrs-YYYY-MM-DD.sql.gz \
  | docker run --rm -i --network host -v /opt/dexin-hrs/.backup.cnf:/root/.my.cnf:ro mysql:8.0 \
    --defaults-extra-file=/root/.my.cnf
```

**注意事项**

- `.backup.cnf` 和 `hrs.json` 已列入 `.dockerignore`。如果换了文件名，记得同步加入，否则 `docker compose build` 会把凭据和密码哈希打进镜像。
- `DividendSettlement` 的 `uniq_active_settlement` 是“带条件的唯一索引”，MySQL 不支持，`migrate` 时不会创建（Django 提示 `models.W036`，本项目在 MySQL 下已静默该警告）。季度结算的并发互斥改由 `core/services.py` 里 `settle_quarter` 的系统参数行锁保证，**不要删除那两行**。
- MySQL 默认排序规则 `utf8mb4_0900_ai_ci` 大小写不敏感：登录名、姓名、项目编号的唯一性判定比 SQLite 宽（`ABC` 与 `abc` 视为重复）。
- MySQL 8 默认严格模式：超长字符串、空串写数值列会直接报错，不再静默截断。导入历史数据时要留意。
- `deploy/install_linux.sh` 仍按 SQLite 设计（依赖 sqlite3、用 `.backup` 定时备份）。用 MySQL 时请走 Docker 部署，或自行调整依赖与备份命令。

## 7. Docker 部署的定时任务（对账邮件、拉取计量、备份）

镜像和 `docker-compose.yml` 里没有定时任务。Docker 部署装完后，在宿主机用 root 执行 `crontab -e` 加上下面几行，否则月度对账邮件不会发送、随量项目不会自动拉取、数据库也没有备份：

```cron
# 每天 9:00 检查是否到“每月发送日”，到了就发上月对账表
0 9 * * * docker exec dexin-hrs python manage.py send_statements --scheduled >> /opt/dexin-hrs/logs/statements.log 2>&1
# 每天 10:00 向周边系统拉取随量项目的上一期间应收款（只写计划付款金额，不影响已入账分配）
0 10 * * * docker exec dexin-hrs python manage.py sync_usage --scheduled >> /opt/dexin-hrs/logs/sync_usage.log 2>&1
# 每天 2:00 备份 SQLite，保留 30 天（用 MySQL 时换成第 6 节的备份命令）
0 2 * * * mkdir -p /var/backups/dexin-hrs && sqlite3 /opt/dexin-hrs/data/db.sqlite3 ".backup '/var/backups/dexin-hrs/hrs-'$(date +\%F)'.sqlite3'" && find /var/backups/dexin-hrs -name 'hrs-*.sqlite3' -mtime +30 -delete
```

加完后用 `crontab -l` 确认已写入。这些行未在真实主机上演练过，上线后请次日查看 `logs/statements.log`、`logs/sync_usage.log` 和备份目录确认生效。
拉取失败只会记在「计量拉取记录」里、不改任何业务数据；需要人工介入时可在项目编辑面板手工补录。

## 附：手动运行（开发或临时试用）

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate && python manage.py createsuperuser
bash deploy/start.sh
```
