import datetime as dt
from decimal import Decimal as D
from io import BytesIO

from django import forms
from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse
from django.db.models import Sum
from openpyxl import load_workbook

from . import forms as f
from . import models as m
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
        # 只读合伙人走独立的固定查询页；管理页（settlements）改为 403
        for url in (reverse("settlement_view") + "?year=2026&quarter=1&preview=1", reverse("account_list"),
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
        # 固定费用只取已落库数据：Q3 未做月度计提，社保公积金不计入（需先在固定费用页逐月计提）
        self.assertEqual(st.expenses, D("0.00"))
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

    def test_resettle_after_reverse_keeps_company_cover(self):
        """亏损季度冲正后重新结算，公司账户承担额必须与第一次相同。

        冲正流水记在“今天”，晚于季末；公司余额若按“季末之前”统计，就看不到这笔返还，
        会误以为公司余额为 0，把本该由公司承担的亏损全部转扣到合伙人头上。
        """
        first = DividendSettlement.objects.get(year=2026, quarter=2)
        self.assertGreater(first.company_covered, D("0"))  # 样例数据：Q2 亏损，公司余额部分承担
        expected = (first.company_covered, first.distributed, first.result)
        balance = svc.company_balance()
        dividends = {e.partner_id: e.amount for e in AccountEntry.objects.filter(settlement=first)}
        self.client.force_login(self.gl)
        self.client.post(reverse("settlements"), {"action": "reverse", "pk": first.pk})
        self.assertEqual(svc.company_balance(), balance + first.company_covered)  # 冲正后公司余额恢复
        self.client.post(reverse("settlements"), {"action": "settle", "year": 2026, "quarter": 2})
        again = DividendSettlement.objects.get(year=2026, quarter=2, reversed=False)
        self.assertEqual((again.company_covered, again.distributed, again.result), expected)
        self.assertEqual(svc.company_balance(), balance)
        self.assertEqual({e.partner_id: e.amount for e in AccountEntry.objects.filter(settlement=again)}, dividends)

    def test_monthly_withdraw(self):
        """提取（工资/报销等）不再走月度结算页：由人员账户页代录，本人主页后续自助。"""
        self.client.force_login(self.gl)
        before = svc.balance(self.ls)
        r = self.client.post(reverse("account_list"),
                             {"person": self.ls.pk, "date": "2026-07-31", "kind": "pay_salary", "amount": "5000"})
        self.assertEqual(r.status_code, 302)
        self.client.post(reverse("account_list"),
                         {"person": self.ls.pk, "date": "2026-07-31", "kind": "pay_reimburse", "amount": "300.5"})
        self.assertEqual(svc.balance(self.ls), before - D("5300.50"))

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
        self.assertContains(r, "全部合计")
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

    def test_excel_exports_neutralise_formula_prefix(self):
        """用户录入的文本以 = + - @ 开头时，导出的单元格里前置单引号，不能成为公式。"""
        Project.objects.create(code="=1+1", name='=HYPERLINK("http://evil.example/x","click")',
                               rule=self.d["projects"][0].rule, contract_amount=D("1"))
        self.client.force_login(self.viewer)
        for url in (reverse("report_projects"), reverse("report_partners")):
            wb = load_workbook(BytesIO(self.client.get(url, {"export": 1}).content))
            for ws in wb.worksheets:
                for row in ws.iter_rows():
                    for c in row:
                        self.assertNotEqual(c.data_type, "f", f"{ws.title}!{c.coordinate}")
        self.assertEqual(wb["人员汇总"]["C1"].value, "'=1+1-贡献收益")


def _formset_data(fs):
    """按未绑定的表单集生成一份“原样提交”的数据字典，测试里再改其中个别字段。"""
    data = {f"{fs.prefix}-{k}": str(v) for k, v in fs.management_form.initial.items()}
    data[f"{fs.prefix}-TOTAL_FORMS"] = str(len(fs.initial_forms))  # 不提交“新增”的那一空行
    for i, form in enumerate(fs.initial_forms):
        if form.instance.pk is not None:
            data[f"{fs.prefix}-{i}-id"] = str(form.instance.pk)
        for name, field in form.fields.items():
            value = form.initial.get(name)
            if isinstance(field, forms.BooleanField):
                if value:
                    data[f"{fs.prefix}-{i}-{name}"] = "on"
            elif value is not None:
                data[f"{fs.prefix}-{i}-{name}"] = str(value)
    return data


class SettledQuarterLockTest(TestCase):
    """已结算季度锁定后，项目合同信息与分配规则的比例也不能再改（样例数据 Q1、Q2 已结算）。"""

    def setUp(self):
        self.d = sample.load()
        self.project = (Project.objects.filter(stages__received_date__isnull=False).distinct()
                        .order_by("pk").first())
        self.assertTrue(svc.quarter_settled(self.project.stages.exclude(received_date=None).first().received_date))
        self.rule = self.project.rule

    def _project_forms(self, **changes):
        stages = f.StageFormSet(instance=self.project, prefix="stages")
        data = {"code": self.project.code, "name": self.project.name, "rule": self.rule.pk,
                "contract_amount": self.project.contract_amount,
                "intermediary_fee": self.project.intermediary_fee, **_formset_data(stages), **changes}
        return f.ProjectForm(data, instance=self.project), f.StageFormSet(data, instance=self.project, prefix="stages")

    def _rule_forms(self, **changes):
        roles = f.RoleFormSet(instance=self.rule, prefix="roles")
        data = {"name": self.rule.name, "deduct_intermediary": self.rule.deduct_intermediary,
                "shareholder_ratio": self.rule.shareholder_ratio, **_formset_data(roles), **changes}
        return f.RuleForm(data, instance=self.rule), f.RoleFormSet(data, instance=self.rule, prefix="roles")

    def test_unchanged_and_harmless_edits_still_pass(self):
        form, fs = self._project_forms(name="改名")
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(fs.is_valid(), fs.errors)
        form, fs = self._rule_forms(name="改名")
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(fs.is_valid(), fs.errors)

    def test_project_header_changes_in_settled_quarter_are_blocked(self):
        more = self.project.contract_amount + D("1000")
        for change in ({"intermediary_fee": self.project.contract_amount}, {"contract_amount": more},
                       {"rule": m.Rule.objects.exclude(pk=self.rule.pk).first().pk}):
            form, _ = self._project_forms(**change)
            self.assertFalse(form.is_valid(), change)
            self.assertIn("已分红结算", str(form.non_field_errors()))

    def test_rule_ratio_changes_used_by_settled_quarter_are_blocked(self):
        form, fs = self._rule_forms(shareholder_ratio=D("1"))
        self.assertFalse(form.is_valid())
        self.assertIn("已分红结算", str(form.non_field_errors()))
        form, fs = self._rule_forms(**{"roles-0-ratio": D("0.01")})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertFalse(fs.is_valid())
        self.assertIn("已分红结算", str(fs.non_form_errors()))

    def test_rule_not_used_by_settled_quarter_can_change(self):
        rule = m.Rule.objects.create(name="新规则", shareholder_ratio=D("0.5"))
        Project.objects.create(code="P998", name="未到账", rule=rule, contract_amount=D("1000"))
        form = f.RuleForm({"name": rule.name, "deduct_intermediary": "on", "shareholder_ratio": "0.6"}, instance=rule)
        self.assertTrue(form.is_valid(), form.errors)


class P2RegressionTest(TestCase):
    """交付前评审发现的 P2 问题：逐项锁定修复后的行为。"""

    def setUp(self):
        self.d = sample.load()
        self.zs, self.ls, self.ww, self.xz = self.d["partners"]
        self.gl = User.objects.create_user("admin_x", password="x")
        self.gl.groups.add(Group.objects.get_or_create(name="GL")[0])
        self.client.force_login(self.gl)

    def test_reverse_entries_are_dated_at_quarter_end(self):
        """冲正流水记在该季度最后一天，而不是冲正当天。"""
        st = DividendSettlement.objects.get(year=2026, quarter=2)  # 样例数据：Q2 亏损，公司账户承担了一部分
        svc.reverse_settlement(st)
        dates = {e.date for e in AccountEntry.objects.filter(settlement=st, note__contains="冲正")}
        self.assertEqual(dates, {dt.date(2026, 6, 30)})
        self.assertEqual({e.date for e in m.CompanyEntry.objects.filter(settlement=st)}, {dt.date(2026, 6, 30)})

    def test_preview_does_not_write_and_matches_settlement(self):
        """预览是 GET 请求，不写库；固定费用只查已落库数据（不做现算），预览与结算一致。"""
        n = m.FixedExpense.objects.count()
        r = self.client.get(reverse("settlements"), {"year": 2026, "quarter": 3, "preview": 1})
        self.assertEqual(r.context["preview"]["expenses"], D("0.00"))
        self.assertEqual(m.FixedExpense.objects.count(), n)
        self.client.post(reverse("settlements"), {"action": "settle", "year": 2026, "quarter": 3})
        self.assertEqual(DividendSettlement.objects.get(year=2026, quarter=3).expenses, D("0.00"))

    def test_departed_partner_stays_in_reports(self):
        """离职人员仍在项目分工里时，收益报表要列出并计入合计。"""
        a = m.ProjectAssignment.objects.filter(status=m.ProjectAssignment.Status.CONFIRMED).select_related("partner").first()
        a.partner.active = False
        a.partner.save(update_fields=["active"])
        data = svc.projects_summary()
        self.assertIn(a.partner, data["people"])
        self.assertEqual(data["people"][-1], a.partner)  # 排在在职人员之后
        row = next(r for r in data["rows"] if r["project"].pk == a.project_id)
        posted = m.AccountEntry.objects.filter(kind=m.AccountEntry.Kind.CONTRIBUTION,
                                               stage__project_id=a.project_id).aggregate(s=Sum("amount"))["s"]
        self.assertEqual(row["contribution"], posted)
        self.assertIn(a.partner, [r["partner"] for r in svc.people_summary()["rows"]])
        r = self.client.get(reverse("report_projects"))
        self.assertContains(r, str(a.partner))

    def test_settled_quarter_blocks_manual_account_entries(self):
        url, base = reverse("account_list"), m.AccountEntry.objects.count()
        for post in ({"action": "adjust", "date": "2026-05-01", "amount": "100000", "note": "手工调整"},
                     {"date": "2026-05-01", "kind": "pay_salary", "amount": "1", "note": ""}):
            r = self.client.post(url, {"person": self.zs.pk, **post}, follow=True)
            self.assertContains(r, "已分红结算，账户不能再手工记账")
        self.assertEqual(m.AccountEntry.objects.count(), base)
        # 季度分红产生的流水不能单独冲正，必须冲正整个季度
        dividend = m.AccountEntry.objects.filter(settlement__isnull=False).first()
        r = self.client.post(url, {"person": dividend.partner_id, "action": "reverse", "entry": dividend.pk},
                             follow=True)
        self.assertContains(r, "季度分红结算")
        # 已结算季度内的手工流水同样不能冲正；之后的季度可以
        old = m.AccountEntry.objects.filter(settlement=None, date__lt=dt.date(2026, 7, 1)).first()
        self.client.post(url, {"person": old.partner_id, "action": "reverse", "entry": old.pk}, follow=True)
        self.assertEqual(m.AccountEntry.objects.count(), base)
        recent = m.AccountEntry.objects.create(partner=self.zs, date=dt.date(2026, 9, 1),
                                               kind=m.AccountEntry.Kind.ADJUST, amount=D("1"))
        self.client.post(url, {"person": self.zs.pk, "action": "reverse", "entry": recent.pk}, follow=True)
        self.assertEqual(m.AccountEntry.objects.count(), base + 2)
        # 已结算季度内的提取核销也一样（提取现在走人员账户页/本人主页）
        r = self.client.post(reverse("account_list"),
                             {"person": self.zs.pk, "date": "2026-05-31", "kind": "pay_salary", "amount": "1"},
                             follow=True)
        self.assertContains(r, "已分红结算，账户不能再手工记账")
        self.assertEqual(m.AccountEntry.objects.count(), base + 2)


class SettlementOrderTest(TestCase):
    def test_manual_retained_amount(self):
        """GP 录入公司保留金额：按录入值留存，最终可分配 = 结余 − 保留。"""
        Partner.objects.create(name="乙", identity="GP", share_ratio=D("1"), insured=False)
        m.CompanyEntry.objects.create(date=dt.date(2026, 1, 1), kind="initial", amount=D("10000"))
        rule = m.Rule.objects.create(name="留存测试规则", shareholder_ratio=D("1"))
        prj = Project.objects.create(code="P960", name="留存测试", rule=rule, contract_amount=D("1000"))
        PaymentStage.objects.create(project=prj, seq=1, planned_amount=D("1000"),
                                    received_amount=D("1000"), received_date=dt.date(2026, 1, 15))
        prev = svc.preview_quarter(2026, 1, retained=D("300"))
        self.assertEqual(prev["retained"], D("300"))
        self.assertEqual(prev["distributed"], D("700"))
        st = svc.settle_quarter(2026, 1, retained=D("300"))
        self.assertEqual((st.retained, st.distributed), (D("300"), D("700")))
        self.assertEqual(m.CompanyEntry.objects.filter(kind="retain", settlement=st).get().amount, D("300"))
        self.assertEqual({e.partner_id: e.amount for e in st.accountentry_set.all()},
                         {Partner.objects.get(name="乙").id: D("700")})

    def test_settling_later_quarter_first_does_not_reuse_company_money(self):
        """先结算后面的季度、再补结算前面的季度，公司余额不能被重复承担成负数。"""
        Partner.objects.create(name="甲", identity="GP", share_ratio=D("1"))
        m.CompanyEntry.objects.create(date=dt.date(2026, 1, 1), kind="initial", amount=D("10000"))
        for day in (dt.date(2026, 2, 1), dt.date(2026, 5, 1)):
            m.FixedExpense.objects.create(date=day, category="rent", amount=D("15000"))
        q2 = svc.settle_quarter(2026, 2)
        self.assertEqual(svc.preview_quarter(2026, 1)["company_covered"], D("0.00"))  # 预览与结算口径一致
        q1 = svc.settle_quarter(2026, 1)
        self.assertEqual((q2.company_covered, q1.company_covered), (D("10000.00"), D("0.00")))
        self.assertEqual(svc.company_balance(), D("0.00"))
