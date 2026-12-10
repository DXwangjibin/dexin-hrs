"""装入样例数据并创建演示账号（zhangsan=GL、lisi=合伙人只读、xiaozhao=员工仅本人，密码 demo12345）。仅用于空库演示。"""
from django.contrib.auth.models import Group, User
from django.core.management.base import BaseCommand, CommandError

from core import sample
from core.models import Partner


class Command(BaseCommand):
    help = "装入样例数据和演示账号（仅空库）"

    def handle(self, *args, **opts):
        if Partner.objects.exists():
            raise CommandError("数据库已有数据，不能装入样例")
        data = sample.load()
        zs, ls, _, xz = data["partners"]
        gl, _ = Group.objects.get_or_create(name="GL")
        for person, username in ((zs, "zhangsan"), (ls, "lisi"), (xz, "xiaozhao")):
            person.user = User.objects.create_user(username, password="demo12345", first_name=person.name)
            person.save(update_fields=["user"])
        zs.user.groups.add(gl)
        self.stdout.write("已装入样例数据。账号：zhangsan（GL）/ lisi（合伙人只读）/ xiaozhao（员工仅本人），密码 demo12345")
