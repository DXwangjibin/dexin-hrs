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
        r = self.client.post(reverse("partner_list"),
                             {"action": "create", "pk": person.pk, "username": username}, follow=True)
        msg = [str(m) for m in r.context["messages"]][0]
        return re.search(r"初始密码：(\w+)", msg).group(1)

    def test_create_account_force_password_change(self):
        pw = self.create_account(self.ls, "lisi")
        self.ls.refresh_from_db()
        self.assertEqual(self.ls.user.username, "lisi")
        self.assertTrue(self.ls.must_change_password)
        c = self.client_class()
        self.assertTrue(c.login(username="lisi", password=pw))
        self.assertRedirects(c.get(reverse("my_account")), reverse("password_change"))
        r = c.post(reverse("password_change"), {"old_password": pw, "new_password1": "Dexin-2026-ok",
                                                "new_password2": "Dexin-2026-ok"})
        self.assertRedirects(r, reverse("my_account"))
        self.ls.refresh_from_db()
        self.assertFalse(self.ls.must_change_password)
        self.assertEqual(c.get(reverse("report_partners")).status_code, 200)  # 合伙人可看全部
        # 李四是 GP：可编辑业务数据，但基础设置与系统页面仅管理员（页面访问也不开放）
        self.assertNotEqual(c.post(reverse("project_list"), {"action": "save"}).status_code, 403)
        self.assertEqual(c.get(reverse("settings")).status_code, 403)
        # 人员管理、分配规则：默认未开通给 GP，页面守卫 403；管理员可经「权限设置」单独授予
        self.assertEqual(c.get(reverse("partner_list")).status_code, 403)
        self.assertEqual(c.post(reverse("partner_list"), {"action": "save", "name": "x"}).status_code, 403)
        self.assertEqual(c.get(reverse("rule_list")).status_code, 403)
        self.assertEqual(c.post(reverse("rule_list"), {"action": "save"}).status_code, 403)
        self.assertContains(c.get(reverse("my_account")), "李四")

    def test_lp_is_readonly(self):
        """LP 看全部但只读：业务数据也不能改。"""
        pw = self.create_account(self.ww, "wangwu")
        self.ww.refresh_from_db()
        self.ww.must_change_password = False
        self.ww.save()
        c = self.client_class()
        self.assertTrue(c.login(username="wangwu", password=pw))
        self.assertEqual(c.get(reverse("report_partners")).status_code, 200)  # 可看全部
        self.assertEqual(c.post(reverse("project_list"), {"action": "save"}).status_code, 403)  # 只读（守卫拒绝）
        self.assertEqual(c.get(reverse("settings")).status_code, 403)
        r = c.get(reverse("my_account"))
        self.assertContains(r, ">LP</span>")
        self.assertNotContains(r, ">GP</span>")
        self.assertNotContains(r, "项目管理")  # LP 无管理页入口
        self.assertContains(r, "项目查询")  # 固定查询页入口，LP 可进
        self.assertContains(r, "回款查询")

    def test_staff_sees_only_own(self):
        pw = self.create_account(self.xz, "xiaozhao")
        self.xz.refresh_from_db()
        self.xz.must_change_password = False
        self.xz.save()
        c = self.client_class()
        c.login(username="xiaozhao", password=pw)
        for name in ("project_list", "report_partners", "account_list", "company_list"):
            self.assertRedirects(c.get(reverse(name)), reverse("my_account"), msg_prefix=name)
        r = c.get(reverse("my_account"))
        self.assertContains(r, "P001")
        # 项目详情弹窗只内嵌自己参与的项目（各人收益表按股东口径会列出全体合伙人，属既有设计）
        self.assertEqual([x["project"].code for x in r.context["my_projects"]], ["P001"])
        # 普通员工（Staff）不显示身份徽标
        self.assertNotContains(r, ">GP</span>")
        self.assertNotContains(r, ">LP</span>")
        self.assertContains(r, "改密码")
        # 机密系统禁止导出：导出路由已删除
        self.assertEqual(c.get(f"/accounts/{self.xz.pk}/export/").status_code, 404)
        cfg = SystemSetting.get()
        cfg.staff_can_view_all = True
        cfg.save()
        # 页面访问由菜单授权决定：员工默认没有「人员收益表」菜单，开通后即可进入
        # （staff_can_view_all 决定的是页内数据范围：全体 vs 仅自己）
        from .models import MenuPermission

        MenuPermission.objects.create(user=self.xz.user, menus=["report_partners"])
        self.assertEqual(c.get(reverse("report_partners")).status_code, 200)

    def test_reset_disable_and_gl(self):
        self.create_account(self.ww, "wangwu")
        self.ww.refresh_from_db()
        url = reverse("partner_list")
        r = self.client.post(url, {"action": "reset", "pk": self.ww.pk}, follow=True)
        pw = re.search(r"新密码：(\w+)", [str(m) for m in r.context["messages"]][0]).group(1)
        self.assertTrue(self.client_class().login(username="wangwu", password=pw))
        self.client.post(url, {"action": "toggle_active", "pk": self.ww.pk})
        self.assertFalse(self.client_class().login(username="wangwu", password=pw))
        self.client.post(url, {"action": "toggle_active", "pk": self.ww.pk})
        self.client.post(url, {"action": "toggle_gl", "pk": self.ww.pk})
        self.ww.user.refresh_from_db()
        self.assertTrue(self.ww.user.groups.filter(name="GL").exists())

    def test_duplicate_username_and_inactive_person(self):
        self.create_account(self.ww, "wangwu")
        r = self.client.post(reverse("partner_list"),
                             {"action": "create", "pk": self.ls.pk, "username": "wangwu"}, follow=True)
        self.assertContains(r, "已被使用")
        data = {"action": "save", "pk": self.ww.pk, "name": "王五", "identity": "LP", "share_ratio": "0.3",
                "receives_dividend": "on", "insured": "on"}
        self.client.post(reverse("partner_list"), data)  # 取消“在职”
        self.ww.refresh_from_db()
        self.assertFalse(self.ww.user.is_active)

    def test_unlinked_user(self):
        User.objects.create_user("nobody", password="x")
        c = self.client_class()
        c.login(username="nobody", password="x")
        self.assertRedirects(c.get(reverse("project_list")), reverse("my_account"))
        self.assertContains(c.get(reverse("my_account")), "还没有关联人员")

    def test_login_page_hides_business_info(self):
        """登录页任何人可访问，不得泄露系统用途等私密信息。"""
        r = self.client_class().get(reverse("login"))
        html = r.content.decode()
        for secret in ("收益分配", "合伙企业", "项目制", "分红", "结算", "合伙人"):
            self.assertNotIn(secret, html, f"登录页不应出现「{secret}」")
        # 只暴露公司名与系统简称
        self.assertIn("德新科技", html)
        self.assertIn("HRS", html)
        self.assertIn("用户名", html)
        self.assertIn("密码", html)


class MenuGrantTest(TestCase):
    """菜单授权即页面授权：管理员可为任意账号勾选任意菜单，勾了就能进对应页面。"""

    def setUp(self):
        self.d = sample.load()
        self.ls = self.d["partners"][1]  # 李四 GP
        self.gl = User.objects.create_user("gl", password="x")
        self.gl.groups.add(Group.objects.create(name="GL"))
        self.client.force_login(self.gl)
        # 直接为李四建账号（不走 create 动作，避免与本测试无关的密码流转）
        self.ls.user = User.objects.create_user("lisi", password="x")
        self.ls.save(update_fields=["user"])

    def _grant(self, menus):
        from .models import MenuPermission

        MenuPermission.objects.update_or_create(user=self.ls.user, defaults={"menus": sorted(menus)})

    def _lisi_client(self):
        c = self.client_class()
        c.login(username="lisi", password="x")
        return c

    def test_dialog_has_no_role_ceiling(self):
        """权限弹窗：所有菜单均可勾选，不再有「当前角色不可用」的禁选项。"""
        r = self.client.get(reverse("permission_list") + f"?panel=perm&pk={self.ls.user.pk}")
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, "当前角色不可用")
        self.assertContains(r, 'value="settings"')
        self.assertContains(r, 'value="rule_list"')

    def test_save_accepts_menus_beyond_role_default(self):
        """保存不做角色天花板过滤：勾选系统/基础设置菜单也能存进去并生效。"""
        r = self.client.post(reverse("permission_list"),
                             {"pk": self.ls.user.pk, "action": "save",
                              "menus": ["rule_list", "partner_list", "settings", "audit_log",
                                        "permission_list"]}, follow=True)
        self.assertContains(r, "已保存")
        c = self._lisi_client()
        self.assertEqual(c.get(reverse("rule_list")).status_code, 200)
        self.assertEqual(c.get(reverse("partner_list")).status_code, 200)
        self.assertEqual(c.get(reverse("settings")).status_code, 200)
        self.assertEqual(c.get(reverse("audit_log")).status_code, 200)
        self.assertEqual(c.get(reverse("permission_list")).status_code, 200)

    def test_gp_without_grant_still_forbidden(self):
        """未授权时默认不变：GP 未开通的菜单页面由页面守卫 403。"""
        self._grant(["project_view"])
        c = self._lisi_client()
        for name in ("rule_list", "partner_list", "settings", "audit_log", "permission_list"):
            self.assertEqual(c.get(reverse(name)).status_code, 403, name)

    def test_allowed_menus_custom_wins(self):
        """配置过菜单权限的账号：实际可访问集合 = 勾选集合（+非 ADMIN 的我的主页）。"""
        from .access import allowed_menus

        self._grant(["rule_list", "report_partners"])
        allowed = allowed_menus(self.ls.user)
        self.assertIn("rule_list", allowed)
        self.assertIn("report_partners", allowed)
        self.assertIn("my_account", allowed)
        self.assertNotIn("settings", allowed)
