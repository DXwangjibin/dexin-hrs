"""装入样例数据并创建演示账号（gl / viewer，密码 demo12345）。仅用于空库演示。"""
from django.contrib.auth.models import Group, User
from django.core.management.base import BaseCommand, CommandError

from core import sample
from core.models import Partner


class Command(BaseCommand):
    help = "装入样例数据和演示账号（仅空库）"

    def handle(self, *args, **opts):
        if Partner.objects.exists():
            raise CommandError("数据库已有数据，不能装入样例")
        sample.load()
        gl, _ = Group.objects.get_or_create(name="GL")
        u = User.objects.create_user("gl", password="demo12345")
        u.groups.add(gl)
        User.objects.create_user("viewer", password="demo12345")
        self.stdout.write("已装入样例数据。账号：gl / viewer，密码 demo12345")
