# 部署说明

系统是 Python + Django + SQLite，单机即可运行，Linux 和 Windows 都支持。需要 Python 3.11 及以上。

## 1. 安装

```bash
git clone https://github.com/DXwangjibin/dexin-hrs.git && cd dexin-hrs
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env               # Windows: copy .env.example .env
```

编辑 `.env`：至少设置 `HRS_SECRET_KEY`、`HRS_ALLOWED_HOSTS`、`HRS_SITE_URL`。

```bash
python manage.py migrate
python manage.py createsuperuser   # 管理员账号（拥有 GL 权限）
```

## 2. 启动

- Linux：`bash deploy/start.sh`；长期运行用 systemd，参考 `deploy/dexin-hrs.service`。
- Windows：运行 `deploy\start.bat`；长期运行可用任务计划程序“开机时运行”，或 NSSM 注册为服务。

默认监听 8000 端口，浏览器打开 `http://服务器IP:8000`。需要 https 或域名时，在前面加 Nginx / IIS 反向代理，并设置 `HRS_CSRF_TRUSTED_ORIGINS`。

## 3. 账号与权限

1. 用管理员登录 `/admin/`，在“组”里新建名为 **GL** 的组。
2. 新建各合伙人的登录账号；GL 加入 GL 组（可编辑），其他人不加组（只读）。
3. 在“人员”页面给每人填写邮箱，并可关联登录账号。

## 4. 初始化数据

1. 系统参数：核对社保公积金基数和比例，填写 SMTP（授权码加密保存），点“发送测试邮件”验证。
2. 公司账户：录入一笔“初始余额”。
3. 人员、项目、付款阶段、分工，按实际录入。

## 5. 每月对账表邮件

定时任务**每天**运行一次 `send_statements --scheduled`，到“每月发送日”（默认 5 号）发送上月对账表，已发送成功的不会重复，失败的第二天自动重试。

- Linux（crontab -e）：
  ```
  0 9 * * * cd /opt/dexin-hrs && .venv/bin/python manage.py send_statements --scheduled >> logs/statements.log 2>&1
  ```
- Windows：任务计划程序新建“每天 9:00”任务，运行 `deploy\send_statements.bat`（先建好 `logs` 文件夹）。

也可在“对账邮件”页面手动发送或重发。

## 6. 备份

所有数据在 SQLite 文件里（默认 `db.sqlite3`）。每天复制一份到其他位置即可，例如：

```
0 2 * * * sqlite3 /opt/dexin-hrs/db.sqlite3 ".backup '/backup/hrs-$(date +\%F).sqlite3'"
```

注意：更换 `HRS_SECRET_KEY` 后，需要在系统参数里重新填写 SMTP 授权码。

## 7. 升级

```bash
git pull && pip install -r requirements.txt && python manage.py migrate
```
然后重启服务。
