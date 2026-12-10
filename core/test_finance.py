import datetime as dt
from decimal import Decimal as D
from io import BytesIO

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from . import sample
from . import services as svc
from .models import AccountEntry, DividendSettlement, Partner, PaymentStage, Project


class FinanceViewTest(TestCase):
    def setUp(self):
        self.d = sample.load()
        self.zs, self.ls, self.ww, self.xz = self.d["partners"]
        self.gl = User.objects.create_user("gl", password="x")
        self.gl.groups.add(Group.objects.create(name="GL"))
        self.viewer = User.objects.create_user("viewer", password="x")
        self.ww.user = self.viewer  # 合伙人账号：只读全部
        self.ww.save()

    def test_pages_render_for_viewer(self):
        self.client.force_login(self.viewer)
        for url in (reverse("settlements") + "?year=2026&quarter=1&preview=1", reverse("account_list"),
                    reverse("account_list") + f"?tab=detail&person={self.zs.pk}", reverse("report_projects"),
                    reverse("report_partners"), reverse("monthly_settlement")):
            self.assertEqual(self.client.get(url).status_code, 200, url)
        self.assertEqual(self.client.post(reverse("monthly_settlement"),
                                          {"action": "social", "year": 2026, "month": 8}).status_code, 403)
        self.assertEqual(self.client.post(reverse("settlements"),
                                          {"action": "settle", "year": 2026, "quarter": 3}).status_code, 403)
        r = self.client.post(reverse("account_list"),
                             {"person": self.zs.pk, "date": "2026-01-01", "kind": "pay_salary", "amount": "1"})
        self.assertEqual(r.status_code, 403)

    def test_preview_matches_settlement(self):
        self.client.force_login(self.gl)
        q1 = DividendSettlement.objects.get(year=2026, quarter=1)
        r = self.client.get(reverse("settlements"), {"year": 2026, "quarter": 1, "preview": 1})
        self.assertEqual(r.context["preview"]["result"], q1.result)

    def test_settle_and_reverse_via_page(self):
        self.client.force_login(self.gl)
        PaymentStage.objects.create(project=self.d["projects"][1], seq=2, planned_amount=D("40000"),
                                    received_amount=D("40000"), received_date=dt.date(2026, 8, 1))
        self.client.post(reverse("settlements"), {"action": "settle", "year": 2026, "quarter": 3})
        st = DividendSettlement.objects.get(year=2026, quarter=3)
        # 结算时自动生成 Q3 三个月社保：每月 9360
        self.assertEqual(st.expenses, D("28080.00"))
        self.client.post(reverse("settlements"), {"action": "reverse", "pk": st.pk})
        st.refresh_from_db()
        self.assertTrue(st.reversed)
        self.assertEqual(sum(e.amount for e in AccountEntry.objects.filter(settlement=st)), 0)

    def test_cannot_settle_unfinished_quarter(self):
        self.client.force_login(self.gl)
        today = dt.date.today()
        q = (today.month - 1) // 3 + 1
        self.client.post(reverse("settlements"), {"action": "settle", "year": today.year, "quarter": q})
        self.assertFalse(DividendSettlement.objects.filter(year=today.year, quarter=q).exists())

    def test_monthly_withdraw(self):
        self.client.force_login(self.gl)
        before = svc.balance(self.ls)
        data = {"year": 2026, "month": 7, "date": "2026-07-31",
                f"{self.ls.pk}-pay_salary": "5000", f"{self.ls.pk}-pay_reimburse": "300.5"}
        r = self.client.post(reverse("monthly_settlement"), data)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(svc.balance(self.ls), before - D("5300.50"))
        r = self.client.post(reverse("monthly_settlement"),
                             {"year": 2026, "month": 7, f"{self.ls.pk}-pay_exit": "-1"})
        self.assertContains(r, "金额应大于 0")

    def test_account_withdraw_and_adjust(self):
        self.client.force_login(self.gl)
        url = reverse("account_list")
        before = svc.balance(self.ww)
        self.client.post(url, {"person": self.ww.pk, "date": "2026-07-01", "kind": "pay_dividend", "amount": "1000"})
        self.client.post(url, {"person": self.ww.pk, "action": "adjust",
                               "date": "2026-07-02", "amount": "200", "note": "更正"})
        self.assertEqual(svc.balance(self.ww), before - D("800"))

    def test_ledger_running_balance(self):
        led = svc.ledger(self.zs)
        self.assertEqual(led["closing"], svc.balance(self.zs))
        part = svc.ledger(self.zs, dt.date(2026, 4, 1), dt.date(2026, 6, 30))
        self.assertEqual(part["opening"], svc.balance(self.zs, dt.date(2026, 3, 31)))
        self.assertEqual(part["closing"], svc.balance(self.zs, dt.date(2026, 6, 30)))

    def test_excel_exports(self):
        self.client.force_login(self.viewer)
        r = self.client.get(reverse("report_projects"), {"export": 1})
        wb = load_workbook(BytesIO(r.content))
        self.assertEqual(wb.sheetnames, ["项目汇总", "阶段明细"])
        self.assertEqual(wb["项目汇总"]["A2"].value, "P001")
        r = self.client.get(reverse("report_partners"), {"export": 1})
        ws = load_workbook(BytesIO(r.content)).active
        row = {ws.cell(1, c).value: ws.cell(2, c).value for c in range(1, ws.max_column + 1)}
        self.assertEqual(row["姓名"], "张三")
        self.assertAlmostEqual(row["P001-贡献收益"], 9000.0)
        self.assertAlmostEqual(row["P001-分红收益(参考)"], 18000.0)
        self.assertAlmostEqual(row["收益合计"], 37000.0)
        r = self.client.get(reverse("ledger_export", args=[self.zs.pk]))
        self.assertEqual(r.status_code, 200)

    def test_projects_summary_totals(self):
        data = svc.projects_summary()
        p2 = [r for r in data["rows"] if r["project"].code == "P002"][0]
        self.assertEqual(p2["received"], D("50000.00"))
        self.assertEqual(p2["contribution"], D("17000.00"))  # 王五 5000 + 李四 12000

    def test_projects_summary_stages_add_up_to_project(self):
        data = svc.projects_summary()
        p1 = [r for r in data["rows"] if r["project"].code == "P001"][0]
        self.assertEqual(len(p1["stages"]), 2)
        # 各阶段按人合计 = 项目整体口径
        for i, cell in enumerate(p1["cells"]):
            self.assertEqual(sum((s["cells"][i]["contribution"] for s in p1["stages"]), D("0")), cell["contribution"])
            self.assertEqual(sum((s["cells"][i]["dividend_est"] for s in p1["stages"]), D("0")), cell["dividend_est"])
        # P001 第 1 期到账 60000：基数 54000，股东池 27000
        s1 = p1["stages"][0]
        self.assertEqual(s1["breakdown"].base, D("54000.00"))
        self.assertEqual(s1["breakdown"].shareholder_pool, D("27000.00"))
        self.assertEqual(p1["pool_total"], D("45000.00"))

    def test_people_summary_is_transpose_of_projects(self):
        prj = svc.projects_summary()
        ppl = svc.people_summary()
        self.assertEqual([r["project"] for r in prj["rows"]], ppl["projects"])
        for i, row in enumerate(ppl["rows"]):
            self.assertEqual(row["partner"], prj["people"][i])
            for j, c in enumerate(row["cells"]):
                self.assertEqual(c["contribution"], prj["rows"][j]["cells"][i]["contribution"])
                self.assertEqual(c["dividend_est"], prj["rows"][j]["cells"][i]["dividend_est"])
            self.assertEqual(row["contribution"], sum((c["contribution"] for c in row["cells"]), D("0")))
            self.assertEqual(row["total"], row["contribution"] + row["dividend_est"])

    def test_people_report_page_and_export(self):
        self.client.force_login(self.viewer)
        r = self.client.get(reverse("report_partners"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "P001")
        self.assertContains(r, "张三")
        wb = load_workbook(BytesIO(self.client.get(reverse("report_partners"), {"export": 1}).content))
        self.assertEqual(wb.sheetnames, ["人员汇总"])

    def test_project_report_stage_view_and_export(self):
        self.client.force_login(self.viewer)
        r = self.client.get(reverse("report_projects"), {"view": "stage"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.context["by_stage"])
        self.assertContains(r, "第1期")
        self.assertContains(r, "小计")
        r = self.client.get(reverse("report_projects"), {"view": "stage", "export": 1})
        wb = load_workbook(BytesIO(r.content))
        self.assertEqual(wb.sheetnames, ["项目汇总", "分阶段汇总", "阶段明细"])
        ws = wb["分阶段汇总"]
        self.assertEqual(ws["A2"].value, "P001")
        self.assertEqual(ws["D2"].value, "第1期")
        # 默认导出保持两张表
        r = self.client.get(reverse("report_projects"), {"export": 1})
        self.assertEqual(load_workbook(BytesIO(r.content)).sheetnames, ["项目汇总", "阶段明细"])

    def test_stage_view_handles_project_without_stages(self):
        Project.objects.create(code="P900", name="无阶段项目", rule=self.d["projects"][0].rule,
                               contract_amount=D("10000"))
        self.client.force_login(self.viewer)
        r = self.client.get(reverse("report_projects"), {"view": "stage"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "暂无付款阶段")
