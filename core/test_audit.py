"""审计日志：登录/退出与关键数据增删改的自动记录，以及审计页访问控制。"""
from django.contrib.auth.models import Group, User
from django.test import RequestFactory, TestCase
from django.urls import reverse

from . import audit, sample
from .models import AuditLog, Partner


class AuditSignalTest(TestCase):
    def setUp(self):
        self.d = sample.load()
        self.gl = User.objects.create_user("gl", password="x")
        self.gl.groups.add(Group.objects.create(name="GL"))

    def bind(self, user):
        req = RequestFactory().get("/")
        req.user = user
        audit.bind(req)

    def test_crud_logged_with_diff(self):
        self.assertEqual(AuditLog.objects.count(), 0)  # 种子数据/命令行任务不留审计
        self.bind(self.gl)
        try:
            p = Partner.objects.create(name="审计测试员", identity=Partner.Identity.STAFF)
            self.assertTrue(AuditLog.objects.filter(action="create", model="人员", obj="审计测试员").exists())
            p.name = "审计改名"
            p.save()
            row = AuditLog.objects.filter(action="update", model="人员").latest("id")
            self.assertIn("姓名", row.note)
            self.assertIn("审计测试员", row.note)
            self.assertIn("审计改名", row.note)
            p.delete()
            self.assertTrue(AuditLog.objects.filter(action="delete", obj="审计改名").exists())
            # 内容没变的保存不记
            n = AuditLog.objects.count()
            z = self.d["partners"][0]
            z.save()
            self.assertEqual(AuditLog.objects.count(), n)
        finally:
            audit.unbind()

    def test_no_user_context_not_logged(self):
        Partner.objects.create(name="无主记录", identity=Partner.Identity.STAFF)
        self.assertEqual(AuditLog.objects.count(), 0)

    def test_login_logout_logged(self):
        User.objects.create_user("u1", password="pw-x-123")
        self.assertTrue(self.client.login(username="u1", password="pw-x-123"))
        self.assertTrue(AuditLog.objects.filter(action="login", user_name="u1").exists())
        self.client.logout()
        self.assertTrue(AuditLog.objects.filter(action="logout", user_name="u1").exists())


class AuditPageTest(TestCase):
    def setUp(self):
        self.d = sample.load()
        self.gl = User.objects.create_user("gl", password="x")
        self.gl.groups.add(Group.objects.create(name="GL"))

    def test_gl_sees_page_and_menu(self):
        self.client.force_login(self.gl)
        r = self.client.get(reverse("audit_log"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "审计日志")
        html = r.content.decode()
        # 新的一级菜单「系统」包含系统参数与审计日志两个条目（避开 <title> 里的同名文本）
        self.assertIn('>系统</span>', html)
        self.assertIn('id="menu-system"', html)
        menu = html[html.index('id="menu-system"'):html.index('</li>', html.index('id="menu-system"'))]
        self.assertIn("系统参数", menu)
        self.assertIn("审计日志", menu)

    def test_gp_forbidden(self):
        zs = self.d["partners"][0]  # 张三是 GP
        u = User.objects.create_user("u2", password="pw-x-123")
        zs.user = u
        zs.save()
        self.client.force_login(u)
        r = self.client.get(reverse("audit_log"))
        self.assertEqual(r.status_code, 403)  # 审计日志仅 admin

    def test_plain_user_redirected(self):
        User.objects.create_user("u3", password="pw-x-123")
        self.client.force_login(User.objects.get(username="u3"))
        r = self.client.get(reverse("audit_log"))
        self.assertRedirects(r, reverse("my_account"))
