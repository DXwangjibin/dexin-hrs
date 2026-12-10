# DexinHRS 合伙企业项目制收益分配系统

Python + Django + SQLite。

```bash
pip install -r requirements.txt
python manage.py migrate          # 建表并写入四类业务规则
python manage.py test core        # 运行测试
python manage.py sample_report    # 用样例数据演示计算（不保存）
python manage.py createsuperuser && python manage.py runserver   # 临时后台 /admin/
```

计算口径见 [docs/rules.md](docs/rules.md)，计算代码在 `core/services.py`。
