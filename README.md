# DexinHRS 合伙企业项目制收益分配系统

Python + Django + SQLite。

```bash
pip install -r requirements.txt
python manage.py migrate          # 建表并写入四类业务规则
python manage.py test core        # 运行测试
python manage.py sample_report    # 用样例数据演示计算（不保存）
python manage.py createsuperuser # 创建管理员（拥有 GL 权限）
python manage.py runserver        # 打开 http://127.0.0.1:8000
```

演示：在空库上运行 `python manage.py load_demo`，会装入样例数据和账号 gl / viewer（密码 demo12345）。

## 权限

- 超级管理员或 “GL” 组的用户：可编辑所有数据。在 /admin/ 的“组”里建一个名为 GL 的组，把用户加进去。
- 其他登录用户：只读。
- 人员表可关联登录账号，后续用于“我的账户”。

## 页面

项目（项目-付款阶段主从表、分工、人员工资）、人员、账户（流水、提取、月度支出录入）、季度结算（预览、结算、冲正）、
项目报表、合伙人报表（可导出 Excel）、对账邮件（每月自动发送）、固定费用、公司账户、规则、系统参数。
阶段填写到账后保存即自动过账；季度结算后对应季度的到账和费用锁定。

数据库路径可用环境变量 `HRS_DB_PATH` 指定，默认项目目录下 `db.sqlite3`。

Linux 服务器一键部署：`sudo bash deploy/install_linux.sh`，详见 [docs/deploy.md](docs/deploy.md)。计算口径见 [docs/rules.md](docs/rules.md)，计算代码在 `core/services.py`。
