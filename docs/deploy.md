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
| `HRS_DB_PATH` | 数据库文件位置 |
| `HRS_EMAIL_*` | SMTP 兜底配置，页面“系统参数”未填写时使用 |
| `HRS_COMPANY_NAME`、`HRS_SYSTEM_NAME` | 页面、邮件、后台显示的公司名与系统名，默认“德新科技”“收益分配系统” |

修改 `.env` 后执行 `systemctl restart dexin-hrs`。

## 附：手动运行（开发或临时试用）

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate && python manage.py createsuperuser
bash deploy/start.sh
```
