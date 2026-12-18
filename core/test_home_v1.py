"""v1.0：个人主页页签、全员收益占比（激励）、按角色的菜单。"""
import datetime as dt
from decimal import Decimal as D

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from . import sample
from . import services as svc
from .models import AccountEntry


class RankingTest(TestCase):
    def setUp(self):
        self.d = sample.load()
        self.zs, self.ls, self.ww, self.xz = self.d["partners"]

    def _income(self, p):
        return sum(e.amount for e in p.entries.filter(kind__in=svc.INCOME_KINDS))

    def test_ranking_matches_ledger(self):
        rk = svc.income_ranking()
        rows = {r["partner"].id: r for r in rk["rows"]}
        for p in (self.zs, self.ls, self.ww, self.xz):
            self.assertEqual(rows[p.id]["total"], self._income(p), p)
        self.assertEqual(rk["total"], sum(self._income(p) for p in (self.zs, self.ls, self.ww, self.xz)))
        self.assertEqual(sum(r["share"] for r in rk["rows"]).quantize(D("0.0001")), D("1.0000"))
        totals = [r["total"] for r in rk["rows"]]
        self.assertEqual(totals, sorted(totals, reverse=True))
        self.assertEqual(rk["rows"][0]["rank"], 1)

    def test_period_filter_and_position(self):
        rk = svc.income_ranking(dt.date(2026, 4, 1), dt.date(2026, 6, 30))
        q2_total = sum(e.amount for e in AccountEntry.objects.filter(
            kind__in=svc.INCOME_KINDS, date__range=(dt.date(2026, 4, 1), dt.date(2026, 6, 30))))
        self.assertEqual(rk["total"], q2_total)
        pos = svc.my_position(rk, self.xz)
        self.assertEqual(pos["dividend_share"], 0)  # 非合伙人没有分红
        self.assertEqual(pos["count"], 4)
        first = rk["rows"][0]["partner"]
        self.assertIsNone(svc.my_position(rk, first)["gap_ahead"])

    def test_monthly_income(self):
        rows = svc.monthly_income(self.ls, 12, dt.date(2026, 6, 30))
        self.assertEqual(len(rows), 12)
        self.assertEqual((rows[-1]["year"], rows[-1]["month"]), (2026, 6))
        self.assertEqual((rows[0]["year"], rows[0]["month"]), (2025, 7))
        jan_jun = sum(e.amount for e in self.ls.entries.filter(
            kind__in=svc.INCOME_KINDS, date__range=(dt.date(2025, 7, 1), dt.date(2026, 6, 30))))
        self.assertEqual(sum(r["total"] for r in rows), jan_jun)


class HomePageTest(TestCase):
    def setUp(self):
        self.d = sample.load()
        self.zs, self.ls, self.ww, self.xz = self.d["partners"]
        for p, name in ((self.ls, "ls"), (self.xz, "xz"), (self.zs, "zs")):
            p.user = User.objects.create_user(name, password="x")
            p.save(update_fields=["user"])
        self.zs.user.groups.add(Group.objects.create(name="GL"))

    def test_partner_home_has_four_tabs_and_names(self):
        self.client.force_login(self.ls.user)  # 李四是 GP
        r = self.client.get(reverse("my_account"), {"tab": "rank", "range": "all"})
        for k in ("概览", "我的项目", "我的账户", "我的排名", "全员收益排行", "张三", "王五"):
            self.assertContains(r, k)
        # GP 菜单：可维护业务数据，但没有基础设置
        self.assertNotContains(r, "收益看板")
        self.assertContains(r, "项目管理")
        self.assertContains(r, ">GP</span>")
        self.assertNotContains(r, ">LP</span>")
        self.assertNotContains(r, "系统参数")
        # 2026-12-18 定版：GP 无“系统”与基础设置（分配规则/人员管理）菜单；人员账户页可见
        self.assertNotContains(r, 'href="/rules/"')
        self.assertNotContains(r, 'href="/partners/"')
        self.assertContains(r, 'href="/accounts/"')

    def test_lp_menu_is_readonly(self):
        """LP 菜单：只读查询，不出现维护菜单。"""
        self.ww.user = User.objects.create_user("ww", password="x")
        self.ww.save(update_fields=["user"])
        self.client.force_login(self.ww.user)
        r = self.client.get(reverse("my_account"))
        self.assertNotContains(r, "收益看板")  # 收益看板对 LP 不开放
        self.assertContains(r, "项目查询")  # 固定查询页入口
        self.assertContains(r, "回款查询")
        self.assertContains(r, ">LP</span>")
        self.assertNotContains(r, ">GP</span>")
        self.assertNotContains(r, "项目管理")
        self.assertNotContains(r, "系统参数")

    def test_staff_ranking_is_anonymous(self):
        self.client.force_login(self.xz.user)
        r = self.client.get(reverse("my_account"), {"tab": "rank", "range": "all"})
        self.assertContains(r, "我的排名")
        self.assertContains(r, "员工小赵")
        self.assertContains(r, "成员 ")
        # 排行榜里其他人匿名显示（自己项目弹窗里出现合作人姓名属预期，这里只看排行榜数据）
        labels = [row["label"] for row in r.context["ranking"]["rows"]]
        self.assertEqual(sum(1 for x in labels if x == "员工小赵"), 1)
        self.assertTrue(all(x.startswith("成员 ") for x in labels if x != "员工小赵"))
        self.assertNotContains(r, "收益看板")  # 员工只有“我的主页”

    def test_gl_menu(self):
        self.client.force_login(self.zs.user)
        r = self.client.get(reverse("my_account"))
        for k in ("项目管理", "系统参数", "审计日志"):
            self.assertContains(r, k)
        self.assertNotContains(r, "收益看板")

    def test_ledger_tab_after_period_filter(self):
        self.client.force_login(self.ls.user)
        r = self.client.get(reverse("my_account"), {"start": "2026-01-01", "end": "2026-12-31"})
        self.assertEqual(r.context["tab"], "ledger")
        self.assertContains(r, 'name="tab" value="ledger"')


class ReportActualTest(TestCase):
    def test_people_report_shows_actual_income(self):
        sample.load()
        User.objects.create_superuser("admin", password="x")
        self.client.login(username="admin", password="x")
        r = self.client.get(reverse("report_partners"))
        self.assertContains(r, "账户实得")
        rk = {x["partner"].id: x["total"] for x in svc.income_ranking()["rows"]}
        for row in r.context["rows"]:
            self.assertEqual(row["actual"], rk.get(row["partner"].id, 0))
