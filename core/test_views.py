import datetime as dt
from decimal import Decimal as D

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from . import sample
from . import services as svc
from .models import AccountEntry, CompanyEntry, FixedExpense, Partner, Project, Rule, SystemSetting


def project_post(rule, partner, stages, assigns=None, code="P900", contract="100000", fee="0", extra=None):
    data = {
        "code": code, "name": "测试项目", "rule": rule.pk, "contract_amount": contract,
        "intermediary_fee": fee, "sign_date": "",
        "stages-TOTAL_FORMS": len(stages), "stages-INITIAL_FORMS": 0,
        "assign-TOTAL_FORMS": len(assigns or []), "assign-INITIAL_FORMS": 0,
        "salary-TOTAL_FORMS": 0, "salary-INITIAL_FORMS": 0,
    }
    for i, (seq, planned, received, date) in enumerate(stages):
        data.update({f"stages-{i}-seq": seq, f"stages-{i}-name": "", f"stages-{i}-planned_amount": planned,
                     f"stages-{i}-planned_date": "", f"stages-{i}-received_amount": received,
                     f"stages-{i}-received_date": date})
    for i, (role, p, pct) in enumerate(assigns or []):
        data.update({f"assign-{i}-role": role.pk, f"assign-{i}-partner": p.pk, f"assign-{i}-percent": pct})
    data.update(extra or {})
    return data


class ViewTest(TestCase):
    def setUp(self):
        self.gl = User.objects.create_user("gl", password="x")
        self.gl.groups.add(Group.objects.create(name="GL"))
        self.viewer = User.objects.create_user("viewer", password="x")
        self.p = Partner.objects.create(name="甲", identity="GP", share_ratio=D("1"), user=self.viewer)
        self.dev = Rule.objects.get(name="软件研发")

    def test_login_required(self):
        r = self.client.get(reverse("project_list"))
        self.assertRedirects(r, reverse("login") + "?next=" + reverse("project_list"))

    def test_viewer_can_read_not_edit(self):
        self.client.force_login(self.viewer)
        for name in ("home", "project_list", "partner_list", "rule_list", "expense_list", "company_list"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        self.assertEqual(self.client.get(reverse("project_create")).status_code, 403)
        self.assertEqual(self.client.get(reverse("settings")).status_code, 403)
        self.assertEqual(self.client.post(reverse("partner_create"), {"name": "x"}).status_code, 403)

    def test_gl_pages_render(self):
        sample.load()
        self.client.force_login(self.gl)
        prj = Project.objects.get(code="P001")
        for url in (reverse("project_create"), reverse("project_edit", args=[prj.pk]),
                    reverse("project_detail", args=[prj.pk]), reverse("rule_edit", args=[self.dev.pk]),
                    reverse("rule_create"), reverse("partner_create"), reverse("expense_create"),
                    reverse("company_create"), reverse("settings")):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_create_project_posts_contribution(self):
        self.client.force_login(self.gl)
        sales = self.dev.roles.get(name="销售和回款")
        data = project_post(self.dev, self.p, [(1, "60000", "60000", "2026-01-10"), (2, "40000", "0", "")],
                            assigns=[(sales, self.p, "1")], fee="10000")
        r = self.client.post(reverse("project_create"), data)
        prj = Project.objects.get(code="P900")
        self.assertRedirects(r, reverse("project_detail", args=[prj.pk]))
        self.assertEqual(svc.balance(self.p), D("5400.00"))  # 60000×0.9×10%

    def test_planned_must_equal_contract(self):
        self.client.force_login(self.gl)
        r = self.client.post(reverse("project_create"), project_post(self.dev, self.p, [(1, "50000", "0", "")]))
        self.assertContains(r, "应等于合同额")
        self.assertFalse(Project.objects.exists())

    def test_assignment_percent_must_sum_to_one(self):
        self.client.force_login(self.gl)
        sales = self.dev.roles.get(name="销售和回款")
        data = project_post(self.dev, self.p, [(1, "100000", "0", "")], assigns=[(sales, self.p, "0.5")])
        self.assertContains(self.client.post(reverse("project_create"), data), "占比合计应等于 1")

    def test_settled_quarter_locks_stage_and_expense(self):
        self.client.force_login(self.gl)
        sales = self.dev.roles.get(name="销售和回款")
        self.client.post(reverse("project_create"), project_post(
            self.dev, self.p, [(1, "100000", "100000", "2026-01-10")], assigns=[(sales, self.p, "1")]))
        svc.settle_quarter(2026, 1)
        prj = Project.objects.get(code="P900")
        st = prj.stages.get()
        data = project_post(self.dev, self.p, [(1, "100000", "90000", "2026-01-10")],
                            assigns=[(sales, self.p, "1")])
        data.update({"stages-INITIAL_FORMS": 1, "stages-0-id": st.pk,
                     "assign-INITIAL_FORMS": 1, "assign-0-id": prj.assignments.get().pk})
        r = self.client.post(reverse("project_edit", args=[prj.pk]), data)
        self.assertContains(r, "已分红结算")
        r = self.client.post(reverse("expense_create"), {"date": "2026-02-01", "category": "rent", "amount": "1"})
        self.assertContains(r, "已分红结算")

    def test_edit_received_appends_correction(self):
        self.client.force_login(self.gl)
        sales = self.dev.roles.get(name="销售和回款")
        self.client.post(reverse("project_create"), project_post(
            self.dev, self.p, [(1, "100000", "100000", "2026-01-10")], assigns=[(sales, self.p, "1")]))
        prj = Project.objects.get(code="P900")
        data = project_post(self.dev, self.p, [(1, "100000", "50000", "2026-01-10")],
                            assigns=[(sales, self.p, "1")])
        data.update({"stages-INITIAL_FORMS": 1, "stages-0-id": prj.stages.get().pk,
                     "assign-INITIAL_FORMS": 1, "assign-0-id": prj.assignments.get().pk})
        self.client.post(reverse("project_edit", args=[prj.pk]), data)
        self.assertEqual(AccountEntry.objects.filter(partner=self.p).count(), 2)
        self.assertEqual(svc.balance(self.p), D("5000.00"))

    def test_rule_ratio_validation(self):
        self.client.force_login(self.gl)
        roles = list(self.dev.roles.all())
        data = {"name": self.dev.name, "deduct_intermediary": "on", "shareholder_ratio": "0.5",
                "roles-TOTAL_FORMS": 2, "roles-INITIAL_FORMS": 2}
        for i, r in enumerate(roles):
            data.update({f"roles-{i}-id": r.pk, f"roles-{i}-name": r.name, f"roles-{i}-ratio": "0.3"})
        self.assertContains(self.client.post(reverse("rule_edit", args=[self.dev.pk]), data), "应等于 1")

    def test_company_entry_and_settings(self):
        self.client.force_login(self.gl)
        self.client.post(reverse("company_create"), {"date": "2026-01-01", "kind": "initial", "amount": "10000"})
        self.assertEqual(svc.company_balance(), D("10000"))
        r = self.client.post(reverse("company_create"), {"date": "2026-01-01", "kind": "loss", "amount": "1"})
        self.assertEqual(r.status_code, 200)  # 不能手工录入“承担亏损”
        self.assertEqual(CompanyEntry.objects.count(), 1)
        data = {"partner_base": "7000", "staff_base": "5000", "social_company_rate": "0.26",
                "social_personal_rate": "0.08", "fund_company_rate": "0.1", "fund_personal_rate": "0.1",
                "retain_ratio": "0", "smtp_security": "ssl", "statement_day": "5"}
        self.client.post(reverse("settings"), data)
        self.assertEqual(SystemSetting.get().social_self_rate, D("0.34"))

    def test_staff_cannot_hold_shares(self):
        self.client.force_login(self.gl)
        r = self.client.post(reverse("partner_create"), {"name": "员工", "identity": "STAFF", "share_ratio": "0.1",
                                                         "insured": "on", "active": "on"})
        self.assertContains(r, "非合伙人不能持股")

    def test_auto_expense_not_editable(self):
        self.client.force_login(self.gl)
        e = FixedExpense.objects.create(date=dt.date(2026, 1, 1), category="social", amount=1, auto=True)
        self.assertEqual(self.client.get(reverse("expense_edit", args=[e.pk])).status_code, 404)
