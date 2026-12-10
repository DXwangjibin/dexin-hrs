import re

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from . import sample
from .models import SystemSetting


class AccessTest(TestCase):
    def setUp(self):
        self.d = sample.load()
        self.zs, self.ls, self.ww, self.xz = self.d["partners"]
        self.gl = User.objects.create_user("gl", password="x")
        self.gl.groups.add(Group.objects.create(name="GL"))
        self.client.force_login(self.gl)

    def create_account(self, person, username):
        r = self.client.post(reverse("partner_account", args=[person.pk]),
                             {"action": "create", "username": username}, follow=True)
        msg = [str(m) for m in r.context["messages"]][0]
        return re.search(r"初始密码：(\w+)", msg).group(1)

    def test_create_account_force_password_change(self):
        pw = self.create_account(self.ls, "lisi")
        self.ls.refresh_from_db()
        self.assertEqual(self.ls.user.username, "lisi")
        self.assertTrue(self.ls.must_change_password)
        c = self.client_class()
        self.assertTrue(c.login(username="lisi", password=pw))
        self.assertRedirects(c.get(reverse("home")), reverse("password_change"))
        r = c.post(reverse("password_change"), {"old_password": pw, "new_password1": "Dexin-2026-ok",
                                                "new_password2": "Dexin-2026-ok"})
        self.assertRedirects(r, reverse("home"))
        self.ls.refresh_from_db()
        self.assertFalse(self.ls.must_change_password)
        self.assertEqual(c.get(reverse("report_partners")).status_code, 200)  # 合伙人可看全部
        self.assertEqual(c.get(reverse("project_create")).status_code, 403)    # 但只读
        self.assertContains(c.get(reverse("my_account")), "李四")

    def test_staff_sees_only_own(self):
        pw = self.create_account(self.xz, "xiaozhao")
        self.xz.refresh_from_db()
        self.xz.must_change_password = False
        self.xz.save()
        c = self.client_class()
        c.login(username="xiaozhao", password=pw)
        for name in ("home", "project_list", "report_partners", "account_list", "company_list"):
            self.assertRedirects(c.get(reverse(name)), reverse("my_account"), msg_prefix=name)
        self.assertRedirects(c.get(reverse("account_detail", args=[self.zs.pk])), reverse("my_account"))
        r = c.get(reverse("my_account"))
        self.assertContains(r, "P001")
        self.assertNotContains(r, "张三")
        self.assertEqual(c.get(reverse("ledger_export", args=[self.xz.pk])).status_code, 200)
        self.assertEqual(c.get(reverse("ledger_export", args=[self.zs.pk])).status_code, 403)
        cfg = SystemSetting.get()
        cfg.staff_can_view_all = True
        cfg.save()
        self.assertEqual(c.get(reverse("report_partners")).status_code, 200)

    def test_reset_disable_and_gl(self):
        self.create_account(self.ww, "wangwu")
        self.ww.refresh_from_db()
        url = reverse("partner_account", args=[self.ww.pk])
        r = self.client.post(url, {"action": "reset"}, follow=True)
        pw = re.search(r"新密码：(\w+)", [str(m) for m in r.context["messages"]][0]).group(1)
        self.assertTrue(self.client_class().login(username="wangwu", password=pw))
        self.client.post(url, {"action": "toggle_active"})
        self.assertFalse(self.client_class().login(username="wangwu", password=pw))
        self.client.post(url, {"action": "toggle_active"})
        self.client.post(url, {"action": "toggle_gl"})
        self.ww.user.refresh_from_db()
        self.assertTrue(self.ww.user.groups.filter(name="GL").exists())

    def test_duplicate_username_and_inactive_person(self):
        self.create_account(self.ww, "wangwu")
        r = self.client.post(reverse("partner_account", args=[self.ls.pk]),
                             {"action": "create", "username": "wangwu"}, follow=True)
        self.assertContains(r, "已被使用")
        data = {"name": "王五", "identity": "LP", "share_ratio": "0.3", "receives_dividend": "on", "insured": "on"}
        self.client.post(reverse("partner_edit", args=[self.ww.pk]), data)  # 取消“在职”
        self.ww.refresh_from_db()
        self.assertFalse(self.ww.user.is_active)

    def test_unlinked_user(self):
        User.objects.create_user("nobody", password="x")
        c = self.client_class()
        c.login(username="nobody", password="x")
        self.assertRedirects(c.get(reverse("home")), reverse("my_account"))
        self.assertContains(c.get(reverse("my_account")), "还没有关联人员")
