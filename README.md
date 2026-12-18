# 德新科技 收益分配系统

合伙企业项目制收益分配与合伙人账户（Python + Django + SQLite）。
页面、邮件和后台显示的公司名、系统名集中在 `config/settings.py`，可用 `.env` 的 `HRS_COMPANY_NAME`、`HRS_SYSTEM_NAME` 覆盖。

```bash
pip install -r requirements.txt
python manage.py migrate          # 建表并写入四类业务规则
python manage.py test core        # 运行测试
python manage.py sample_report    # 用样例数据演示计算（不保存）
python manage.py createsuperuser # 创建管理员（拥有 GL 权限）
python manage.py runserver        # 打开 http://127.0.0.1:8000
```

演示：在空库上运行 `python manage.py load_demo`，会装入样例数据和账号 zhangsan（GL）、lisi（合伙人只读）、xiaozhao（员工仅本人），密码都是 demo12345。

## 权限

每个人员一个登录账号，由 GL 在“人员管理”中开通、重置密码、停用或设为 GL。首次登录须修改密码。

菜单权限在「系统 → 权限设置」中按账号分配，默认分四档角色（菜单决定入口与页面访问；数据编辑/只读范围仍由角色与系统参数决定）：

- ADMIN（GL 或超级管理员）：除“我的”外全部菜单
- GP（普通合伙人）：除“系统”与基础设置（人员管理、分配规则）外全部菜单
- LP（有限合伙人）：我的 + 查询与报表类页面（只读）
- STUFF（非合伙人/员工）：我的 + 项目查询、回款查询（不含分红相关报表）

GL（或超级管理员）可查看和编辑全部，并独占人员管理、分配规则、系统参数等基础设置（页面访问与写权限均仅管理员）；合伙人查看全部业务数据、只读；非合伙人的数据范围可由系统参数“非合伙人可查看全部数据”放开。菜单权限为用户-菜单机制：管理员可在「权限设置」为任意账号勾选任意菜单（勾选即授予页面访问权，可超出角色默认范围），未配置的账号按角色默认生效，也可一键恢复默认。页面内部不做权限分支：同一功能对不同角色的可见性差异通过拆分独立页面实现（如 项目管理/项目查询、人员账户/人员账目表）。

## 页面

项目（项目-付款阶段主从表、分工、人员工资）、人员、账户（流水、提取、月度支出录入）、季度结算（预览、结算、冲正）、
项目报表、合伙人报表、对账邮件（每月自动发送）、固定费用、公司账户、规则、系统参数。
阶段填写到账后保存即自动过账；季度结算后对应季度的到账和费用锁定。

数据库默认 SQLite，路径可用环境变量 `HRS_DB_PATH` 指定；配置 `HRS_DB_HOST`（及 `HRS_DB_NAME`、`HRS_DB_USER`、`HRS_DB_PASSWORD`、`HRS_DB_PORT`）即切换 MySQL，业务代码无需改动，切换与搬数据步骤见 [docs/deploy.md](docs/deploy.md) 第 6 节。

Linux 服务器一键部署：`sudo bash deploy/install_linux.sh`，详见 [docs/deploy.md](docs/deploy.md)。计算口径见 [docs/rules.md](docs/rules.md)，计算代码在 `core/services.py`。
