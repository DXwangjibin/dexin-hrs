"""存量权限设置：人员账目表拆分后，旧勾选 account_list 等价替换为 account_view。

2026-12-18 菜单拆分：account_list 变为「人员账户」管理页（仅 ADMIN/GP），
原「人员账目表」报表改为 account_view。已保存的勾选里 account_list 指的是
拆分前的报表页，统一替换为 account_view，管理员无需逐个重新勾选。
"""

from django.db import migrations


def _as_menu_list(value):
    return [x for x in value if isinstance(x, str)] if isinstance(value, list) else None


def replace_account_list(apps, schema_editor):
    MenuPermission = apps.get_model("core", "MenuPermission")
    for perm in MenuPermission.objects.exclude(menus=None).iterator():
        menus = _as_menu_list(perm.menus)
        if menus is None or "account_list" not in menus:
            continue
        updated = [x for x in menus if x != "account_list"]
        if "account_view" not in updated:
            updated.append("account_view")
        perm.menus = updated
        perm.save(update_fields=["menus"])


def restore_account_list(apps, schema_editor):
    MenuPermission = apps.get_model("core", "MenuPermission")
    for perm in MenuPermission.objects.exclude(menus=None).iterator():
        menus = _as_menu_list(perm.menus)
        if menus is None or "account_view" not in menus:
            continue
        updated = [x for x in menus if x != "account_view"]
        if "account_list" not in updated:
            updated.append("account_list")
        perm.menus = updated
        perm.save(update_fields=["menus"])


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0016_menu_permission'),
    ]

    operations = [
        migrations.RunPython(replace_account_list, restore_account_list),
    ]
