from decimal import Decimal

from django.db import migrations

RULES = [
    ("软件研发", True, [("销售和回款", "0.10", False), ("研发测试和实施", "0.40", False)]),
    ("系统运维", False, [("回款", "0.10", False), ("日常运维", "0.40", True)]),
    ("经销翼-方案交付", True, [("销售和回款", "0.20", False), ("方案和实施", "0.30", False)]),
    ("经销翼-日常业务", True, [("回款", "0.10", False), ("日常运维", "0.40", True)]),
]


def seed(apps, schema_editor):
    apps.get_model("core", "SystemSetting").objects.create(pk=1)
    Rule = apps.get_model("core", "Rule")
    RuleRole = apps.get_model("core", "RuleRole")
    for name, deduct, roles in RULES:
        rule = Rule.objects.create(name=name, deduct_intermediary=deduct, shareholder_ratio=Decimal("0.5"))
        for rname, ratio, salary in roles:
            RuleRole.objects.create(rule=rule, name=rname, ratio=Decimal(ratio), includes_salary=salary)


class Migration(migrations.Migration):
    dependencies = [("core", "0001_initial")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
