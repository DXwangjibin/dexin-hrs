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
                    reverse("account_detail", args=[self.zs.pk]), reverse("report_projects"),
                    reverse("report_partners") + "?start=2026-01-01&end=2026-06-30"):
            self.assertEqual(self.client.get(url).status_code, 200, url)
        self.assertEqual(self.client.get(reverse("monthly_withdraw")).status_code, 403)
        self.assertEqual(self.client.post(reverse("settle"), {"year": 2026, "quarter": 3}).status_code, 403)
        r = self.client.post(reverse("account_detail", args=[self.zs.pk]),
                             {"date": "2026-01-01", "kind": "pay_salary", "amount": "1"})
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
        self.client.post(reverse("settle"), {"year": 2026, "quarter": 3})
        st = DividendSettlement.objects.get(year=2026, quarter=3)
        # 结算时自动生成 Q3 三个月社保：每月 9360
        self.assertEqual(st.expenses, D("28080.00"))
        self.client.post(reverse("settlement_reverse", args=[st.pk]))
        st.refresh_from_db()
        self.assertTrue(st.reversed)
        self.assertEqual(sum(e.amount for e in AccountEntry.objects.filter(settlement=st)), 0)

    def test_cannot_settle_unfinished_quarter(self):
        self.client.force_login(self.gl)
        today = dt.date.today()
        q = (today.month - 1) // 3 + 1
        self.client.post(reverse("settle"), {"year": today.year, "quarter": q})
        self.assertFalse(DividendSettlement.objects.filter(year=today.year, quarter=q).exists())

    def test_monthly_withdraw(self):
        self.client.force_login(self.gl)
        before = svc.balance(self.ls)
        data = {"year": 2026, "month": 7, "date": "2026-07-31",
                f"{self.ls.pk}-pay_salary": "5000", f"{self.ls.pk}-pay_reimburse": "300.5"}
        r = self.client.post(reverse("monthly_withdraw"), data)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(svc.balance(self.ls), before - D("5300.50"))
        r = self.client.post(reverse("monthly_withdraw"), {"year": 2026, "month": 7, f"{self.ls.pk}-pay_exit": "-1"})
        self.assertContains(r, "金额应大于 0")

    def test_account_withdraw_and_adjust(self):
        self.client.force_login(self.gl)
        url = reverse("account_detail", args=[self.ww.pk])
        before = svc.balance(self.ww)
        self.client.post(url, {"date": "2026-07-01", "kind": "pay_dividend", "amount": "1000"})
        self.client.post(url, {"action": "adjust", "date": "2026-07-02", "amount": "200", "note": "更正"})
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
        r = self.client.get(reverse("report_partners"), {"export": 1, "start": "2026-01-01", "end": "2026-06-30"})
        ws = load_workbook(BytesIO(r.content)).active
        row = {ws.cell(1, c).value: ws.cell(2, c).value for c in range(1, ws.max_column + 1)}
        self.assertEqual(row["姓名"], "张三")
        self.assertAlmostEqual(row["期末余额"], float(svc.balance(self.zs, dt.date(2026, 6, 30))))
        r = self.client.get(reverse("ledger_export", args=[self.zs.pk]))
        self.assertEqual(r.status_code, 200)

    def test_projects_summary_totals(self):
        data = svc.projects_summary()
        p2 = [r for r in data["rows"] if r["project"].code == "P002"][0]
        self.assertEqual(p2["received"], D("50000.00"))
        self.assertEqual(p2["contribution"], D("17000.00"))  # 王五 5000 + 李四 12000
