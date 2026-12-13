import datetime as dt
from decimal import Decimal as D

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from . import models as m
from . import sample
from . import services as svc
from .models import AccountEntry, CompanyEntry, FixedExpense, Partner, Project, Rule, SystemSetting


def project_post(rule, stages, contract="100000", fee="0", extra=None):
    """项目编号与阶段序号都由系统自动生成，提交里不再带这两个字段。"""
    data = {
        "action": "save",
        "name": "测试项目", "rule": rule.pk, "contract_amount": contract,
        "intermediary_fee": fee, "sign_date": "",
        "stages-TOTAL_FORMS": len(stages), "stages-INITIAL_FORMS": 0,
    }
    for i, (planned, received, date) in enumerate(stages):
        data.update({f"stages-{i}-name": "", f"stages-{i}-planned_amount": planned,
                     f"stages-{i}-planned_date": "", f"stages-{i}-received_amount": received,
                     f"stages-{i}-received_date": date})
    data.update(extra or {})
    return data


def add_member(client, project, role, partner, percent="1"):
    return client.post(reverse("project_list"),
                       {"action": "member_add", "pk": project.pk, "role": role.pk,
                        "partner": partner.pk, "percent": percent})


class ViewTest(TestCase):
    def setUp(self):
        self.gl = User.objects.create_user("gl", password="x")
        self.gl.groups.add(Group.objects.create(name="GL"))
        self.viewer = User.objects.create_user("viewer", password="x")
        self.p = Partner.objects.create(name="甲", identity="GP", share_ratio=D("1"), user=self.viewer)
        self.lp_user = User.objects.create_user("lpuser", password="x")
        self.lp = Partner.objects.create(name="丙", identity="LP", share_ratio=D("1"), user=self.lp_user)
        self.dev = Rule.objects.get(name="软件研发")

    def test_login_required(self):
        r = self.client.get(reverse("project_list"))
        self.assertRedirects(r, reverse("login") + "?next=" + reverse("project_list"))

    def test_gp_can_edit_business_but_not_settings(self):
        """GP（甲）可编辑业务数据，基础设置仍仅管理员。"""
        self.client.force_login(self.viewer)
        for name in ("home", "project_list", "partner_list", "rule_list", "expense_list", "company_list"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        self.assertEqual(self.client.get(reverse("settings")).status_code, 403)
        self.assertNotEqual(self.client.post(reverse("project_list"), {"action": "save"}).status_code, 403)
        self.assertNotEqual(self.client.post(reverse("expense_list"), {"action": "save"}).status_code, 403)
        self.assertEqual(self.client.post(reverse("partner_list"), {"action": "save", "name": "x"}).status_code, 403)
        self.assertEqual(self.client.post(reverse("rule_list"), {"action": "save"}).status_code, 403)

    def test_lp_can_read_not_edit(self):
        """LP（乙）可看全部，业务数据只读。"""
        self.client.force_login(self.lp_user)
        for name in ("home", "project_list", "partner_list", "rule_list", "expense_list", "company_list"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        self.assertEqual(self.client.get(reverse("settings")).status_code, 403)
        self.assertEqual(self.client.post(reverse("project_list"), {"action": "save"}).status_code, 403)
        self.assertEqual(self.client.post(reverse("partner_list"), {"action": "save", "name": "x"}).status_code, 403)
        self.assertEqual(self.client.post(reverse("expense_list"), {"action": "save"}).status_code, 403)

    def test_gl_pages_render(self):
        sample.load()
        self.client.force_login(self.gl)
        prj = Project.objects.get(code="P001")
        e = FixedExpense.objects.filter(auto=False).first()
        for url in (reverse("project_list"), reverse("project_list") + "?panel=new",
                    reverse("project_list") + f"?panel=edit&pk={prj.pk}",
                    reverse("project_list") + f"?panel=members&pk={prj.pk}",
                    reverse("project_list") + f"?panel=detail&pk={prj.pk}",
                    reverse("project_list") + f"?panel=payment&pk={prj.pk}",
                    reverse("project_list") + f"?panel=delete&pk={prj.pk}",
                    reverse("rule_list"), reverse("rule_list") + "?panel=new",
                    reverse("rule_list") + f"?panel=edit&pk={self.dev.pk}",
                    reverse("partner_list"), reverse("partner_list") + "?panel=new",
                    reverse("partner_list") + f"?panel=edit&pk={self.p.pk}",
                    reverse("expense_list"), reverse("expense_list") + "?panel=new",
                    reverse("expense_list") + f"?panel=edit&pk={e.pk}",
                    reverse("company_list"), reverse("company_list") + "?panel=new",
                    reverse("settings")):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_create_project_then_add_member_posts_contribution(self):
        self.client.force_login(self.gl)
        sales = self.dev.roles.get(name="销售和回款")
        r = self.client.post(reverse("project_list"), project_post(
            self.dev, [("60000", "60000", "2026-01-10"), ("40000", "0", "")], fee="10000"))
        prj = Project.objects.get()
        self.assertEqual(prj.code, "P001")  # 项目编号由系统自动生成
        self.assertEqual([s.seq for s in prj.stages.order_by("seq")], [1, 2])  # 阶段序号按行自动编号
        self.assertRedirects(r, reverse("project_list"))
        self.assertEqual(svc.balance(self.p), D("0"))  # 还没有成员，不产生贡献收益
        add_member(self.client, prj, sales, self.p)
        self.assertEqual(svc.balance(self.p), D("5400.00"))  # 60000×0.9×10%

    def test_planned_must_equal_contract(self):
        self.client.force_login(self.gl)
        r = self.client.post(reverse("project_list"), project_post(self.dev, [("50000", "0", "")]))
        self.assertContains(r, "应等于合同额")
        self.assertFalse(Project.objects.exists())

    def test_member_percent_cannot_exceed_one(self):
        self.client.force_login(self.gl)
        other = Partner.objects.create(name="乙", identity="GP", share_ratio=D("0"))
        rd = self.dev.roles.get(name="研发测试和实施")
        self.client.post(reverse("project_list"), project_post(self.dev, [("100000", "0", "")]))
        prj = Project.objects.get()
        add_member(self.client, prj, rd, self.p, "0.6")
        r = add_member(self.client, prj, rd, other, "0.6")
        self.assertContains(r, "不得超过 1")
        self.assertEqual(prj.assignments.count(), 1)

    def test_members_add_and_remove(self):
        self.client.force_login(self.gl)
        sales = self.dev.roles.get(name="销售和回款")
        self.client.post(reverse("project_list"), project_post(self.dev, [("100000", "100000", "2026-01-10")]))
        prj = Project.objects.get()
        r = add_member(self.client, prj, sales, self.p)
        self.assertContains(r, "已添加成员")
        self.assertEqual(svc.balance(self.p), D("10000.00"))
        member = prj.assignments.get()
        r = self.client.post(reverse("project_list"),
                             {"action": "member_remove", "pk": prj.pk, "assignment": member.pk})
        self.assertContains(r, "已移除成员")
        self.assertFalse(prj.assignments.exists())
        self.assertEqual(svc.balance(self.p), D("0"))

    def test_members_locked_after_settlement(self):
        self.client.force_login(self.gl)
        sales = self.dev.roles.get(name="销售和回款")
        self.client.post(reverse("project_list"), project_post(self.dev, [("100000", "100000", "2026-01-10")]))
        prj = Project.objects.get()
        svc.settle_quarter(2026, 1)
        r = add_member(self.client, prj, sales, self.p)
        self.assertContains(r, "已结算")
        self.assertFalse(prj.assignments.exists())

    def test_settled_quarter_locks_stage_and_expense(self):
        self.client.force_login(self.gl)
        self.client.post(reverse("project_list"), project_post(
            self.dev, [("100000", "100000", "2026-01-10")]))
        svc.settle_quarter(2026, 1)
        prj = Project.objects.get()
        st = prj.stages.get()
        data = project_post(self.dev, [("100000", "90000", "2026-01-10")])
        data.update({"pk": prj.pk, "stages-INITIAL_FORMS": 1, "stages-0-id": st.pk})
        r = self.client.post(reverse("project_list"), data)
        self.assertContains(r, "已分红结算")
        r = self.client.post(reverse("expense_list"),
                             {"action": "save", "date": "2026-02-01", "category": "rent", "amount": "1"})
        self.assertContains(r, "已分红结算")

    def test_edit_received_appends_correction(self):
        self.client.force_login(self.gl)
        sales = self.dev.roles.get(name="销售和回款")
        self.client.post(reverse("project_list"), project_post(
            self.dev, [("100000", "100000", "2026-01-10")]))
        prj = Project.objects.get()
        add_member(self.client, prj, sales, self.p)
        data = project_post(self.dev, [("100000", "50000", "2026-01-10")])
        data.update({"pk": prj.pk, "stages-INITIAL_FORMS": 1, "stages-0-id": prj.stages.get().pk})
        self.client.post(reverse("project_list"), data)
        self.assertEqual(AccountEntry.objects.filter(partner=self.p).count(), 2)
        self.assertEqual(svc.balance(self.p), D("5000.00"))

    def test_project_list_shows_stages_and_inline_panels(self):
        sample.load()
        self.client.force_login(self.gl)
        prj = Project.objects.get(code="P001")
        r = self.client.get(reverse("project_list"))
        self.assertContains(r, "新建项目")
        for panel in ("new", f"edit&amp;pk={prj.pk}", f"members&amp;pk={prj.pk}",
                      f"detail&amp;pk={prj.pk}", f"delete&amp;pk={prj.pk}"):
            self.assertContains(r, f"panel={panel}")
        self.assertContains(r, "首付款")       # 从表：阶段名称
        self.assertContains(r, "60,000.00")    # 从表：阶段金额
        self.assertContains(r, "2026-01-15")   # 从表：到账日期

    def test_project_focus_panels_only_show_current_project(self):
        """新建/详情/编辑面板聚焦当前项目：不再渲染项目列表和其他项目的阶段弹窗。"""
        sample.load()
        self.client.force_login(self.gl)
        p1 = Project.objects.get(code="P001")
        p2 = Project.objects.get(code="P002")
        for panel, heading in (("detail", f"项目详情：{p1.code}"),
                               ("edit", f"编辑项目：{p1.code}")):
            r = self.client.get(reverse("project_list"), {"panel": panel, "pk": p1.pk})
            self.assertEqual(r.status_code, 200)
            self.assertContains(r, heading)
            self.assertNotContains(r, p2.code)            # 其他项目编号
            self.assertNotContains(r, "<th>项目编号</th>")  # 主表表头（编辑表单里也有“项目编号”标签，不能用纯文本判断）
            self.assertNotContains(r, f'id="stages-{p2.pk}"')  # 其他项目的阶段弹窗
        r = self.client.get(reverse("project_list"), {"panel": "new"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "新建项目")
        self.assertNotContains(r, p2.code)            # 其他项目编号（提示语里的“P001 起顺延”是编号规则说明，不是项目数据）
        self.assertNotContains(r, p1.name)
        self.assertNotContains(r, p2.name)
        self.assertNotContains(r, "<th>项目编号</th>")
        self.assertNotContains(r, f'id="stages-{p1.pk}"')
        self.assertNotContains(r, f'id="stages-{p2.pk}"')
        # 关闭面板后，列表页仍展示全部项目
        r = self.client.get(reverse("project_list"))
        self.assertContains(r, p2.code)
        self.assertContains(r, "<th>项目编号</th>")

    def test_readonly_project_list_has_no_edit_panels(self):
        sample.load()
        self.client.force_login(self.lp_user)
        prj = Project.objects.get(code="P001")
        r = self.client.get(reverse("project_list"))
        self.assertContains(r, "首付款")
        for panel in ("new", f"edit&amp;pk={prj.pk}", f"members&amp;pk={prj.pk}", f"delete&amp;pk={prj.pk}"):
            self.assertNotContains(r, f"panel={panel}")
        self.assertContains(r, f"panel=detail&amp;pk={prj.pk}")
        self.assertNotContains(r, f"panel=payment&amp;pk={prj.pk}")

    def test_project_list_type_filter_and_left_toolbar(self):
        self.client.force_login(self.gl)
        other = Rule.objects.create(name="测试运维", shareholder_ratio=D("0.5"))
        self.client.post(reverse("project_list"), project_post(self.dev, [("100000", "0", "")]))
        self.client.post(reverse("project_list"), project_post(other, [("100000", "0", "")]))
        first, second = Project.objects.order_by("id")
        self.assertEqual((first.code, second.code), ("P001", "P002"))  # 编号按创建顺序自动顺延
        r = self.client.get(reverse("project_list"), {"rule": str(other.pk)})
        self.assertContains(r, second.code)
        self.assertNotContains(r, first.code)
        self.assertContains(r, "全部业务类型")
        self.assertNotContains(r, "gap-2 ms-auto filter-bar")

    def test_quick_payment_records_received_and_posts(self):
        self.client.force_login(self.gl)
        sales = self.dev.roles.get(name="销售和回款")
        self.client.post(reverse("project_list"), project_post(self.dev, [("100000", "0", "")]))
        prj = Project.objects.get()
        add_member(self.client, prj, sales, self.p)
        stage = prj.stages.get()
        r = self.client.get(reverse("project_list"), {"panel": "payment", "pk": prj.pk})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "登记回款")
        self.assertContains(r, f"panel=payment&amp;pk={prj.pk}")
        r = self.client.post(reverse("project_list"), {
            "action": "payment", "pk": prj.pk, "stage": stage.pk,
            "received_amount": "50000", "received_date": "2026-01-10",
        })
        self.assertRedirects(r, reverse("project_list"))
        stage.refresh_from_db()
        self.assertEqual(stage.received_amount, D("50000"))
        self.assertEqual(stage.received_date, dt.date(2026, 1, 10))
        self.assertEqual(svc.balance(self.p), D("5000.00"))
        self.assertEqual(AccountEntry.objects.filter(stage=stage).count(), 1)

    def test_quick_payment_rejects_amount_over_contract(self):
        self.client.force_login(self.gl)
        self.client.post(reverse("project_list"), project_post(
            self.dev, [("60000", "0", ""), ("40000", "0", "")]))
        prj = Project.objects.get()
        first, second = prj.stages.order_by("seq")
        self.client.post(reverse("project_list"), {
            "action": "payment", "pk": prj.pk, "stage": first.pk,
            "received_amount": "60000", "received_date": "2026-01-10",
        })
        r = self.client.post(reverse("project_list"), {
            "action": "payment", "pk": prj.pk, "stage": second.pk,
            "received_amount": "50000", "received_date": "2026-02-10",
        })
        self.assertContains(r, "超过合同额")
        second.refresh_from_db()
        self.assertEqual(second.received_amount, D("0"))

    def test_delete_project_inline(self):
        self.client.force_login(self.gl)
        self.client.post(reverse("project_list"), project_post(self.dev, [("100000", "0", "")]))
        prj = Project.objects.get()
        r = self.client.get(reverse("project_list"), {"panel": "delete", "pk": prj.pk})
        self.assertContains(r, "确定删除")
        self.assertTrue(Project.objects.filter(pk=prj.pk).exists())
        self.client.post(reverse("project_list"), {"action": "delete", "pk": prj.pk})
        self.assertFalse(Project.objects.filter(pk=prj.pk).exists())

    def test_rule_ratio_validation(self):
        self.client.force_login(self.gl)
        roles = list(self.dev.roles.all())
        data = {"action": "save", "pk": self.dev.pk, "name": self.dev.name, "deduct_intermediary": "on",
                "shareholder_ratio": "0.5", "roles-TOTAL_FORMS": 2, "roles-INITIAL_FORMS": 2}
        for i, r in enumerate(roles):
            data.update({f"roles-{i}-id": r.pk, f"roles-{i}-name": r.name, f"roles-{i}-ratio": "0.3"})
        self.assertContains(self.client.post(reverse("rule_list"), data), "应等于 1")

    def test_company_entry_and_settings(self):
        self.client.force_login(self.gl)
        self.client.post(reverse("company_list"), {"date": "2026-01-01", "kind": "initial", "amount": "10000"})
        self.assertEqual(svc.company_balance(), D("10000"))
        r = self.client.post(reverse("company_list"), {"date": "2026-01-01", "kind": "loss", "amount": "1"})
        self.assertEqual(r.status_code, 200)  # 不能手工录入“承担亏损”
        self.assertEqual(CompanyEntry.objects.count(), 1)
        data = {"action": "general", "partner_base": "7000", "staff_base": "5000", "social_company_rate": "0.26",
                "social_personal_rate": "0.08", "fund_company_rate": "0.1", "fund_personal_rate": "0.1",
                "retain_ratio": "0"}
        self.client.post(reverse("settings"), data)
        self.assertEqual(SystemSetting.get().social_self_rate, D("0.34"))

    def test_staff_cannot_hold_shares(self):
        self.client.force_login(self.gl)
        r = self.client.post(reverse("partner_list"), {"action": "save", "name": "员工", "identity": "STAFF",
                                                       "share_ratio": "0.1", "insured": "on", "active": "on"})
        self.assertContains(r, "非合伙人不能持股")

    def test_auto_expense_not_editable(self):
        self.client.force_login(self.gl)
        e = FixedExpense.objects.create(date=dt.date(2026, 1, 1), category="social", amount=1, auto=True)
        r = self.client.get(reverse("expense_list"), {"panel": "edit", "pk": e.pk})
        self.assertNotContains(r, "编辑固定费用")
        r = self.client.post(reverse("expense_list"),
                             {"action": "save", "pk": e.pk, "date": "2026-01-01", "category": "social", "amount": "2"})
        self.assertRedirects(r, reverse("expense_list"))
        e.refresh_from_db()
        self.assertEqual(e.amount, D("1"))

    def test_expense_list_shows_lock_reason(self):
        self.client.force_login(self.gl)
        FixedExpense.objects.create(date=dt.date(2026, 1, 1), category="rent", amount=1)
        FixedExpense.objects.create(date=dt.date(2026, 1, 1), category="social", amount=1, auto=True)
        r = self.client.get(reverse("expense_list"))
        self.assertContains(r, "系统生成")

    def test_readonly_list_has_no_edit_links(self):
        self.client.force_login(self.lp_user)
        r = self.client.get(reverse("partner_list"))
        self.assertNotContains(r, f"panel=edit&amp;pk={self.lp.pk}")
        self.assertContains(r, ">LP</span>")

    def test_403_page_explains(self):
        self.client.force_login(self.lp_user)
        r = self.client.get(reverse("settings"))
        self.assertEqual(r.status_code, 403)
        self.assertContains(r, "只读", status_code=403)

    def test_reverse_ledger_entry(self):
        self.client.force_login(self.gl)
        e = AccountEntry.objects.create(partner=self.p, date=dt.date(2026, 1, 1),
                                        kind=AccountEntry.Kind.ADJUST, amount=D("100"), note="误录")
        self.client.post(reverse("account_list"),
                         {"person": self.p.pk, "action": "reverse", "entry": e.pk})
        self.assertEqual(AccountEntry.objects.filter(partner=self.p).count(), 2)
        self.assertEqual(svc.balance(self.p), D("0"))

    def test_settlement_preview_has_confirm(self):
        sample.load()  # 2026Q1、Q2 已结算，Q3 未结算
        self.client.force_login(self.gl)
        r = self.client.get(reverse("settlements"), {"year": 2026, "quarter": 3, "preview": 1})
        self.assertContains(r, "确认结算")
        self.assertContains(r, "confirm(")

    def test_rule_delete_blocked_when_used(self):
        self.client.force_login(self.gl)
        Project.objects.create(code="P1", name="用到的项目", rule=self.dev, contract_amount=D("1"))
        self.client.post(reverse("rule_list"), {"action": "delete", "pk": self.dev.pk})
        self.assertTrue(Rule.objects.filter(pk=self.dev.pk).exists())
        tmp = Rule.objects.create(name="临时类型", shareholder_ratio=D("1"))
        self.client.post(reverse("rule_list"), {"action": "delete", "pk": tmp.pk})
        self.assertFalse(Rule.objects.filter(pk=tmp.pk).exists())

    # ---------------------------------------------------------------- P2 修复的回归测试

    def test_gp_sees_settle_and_project_status_controls(self):
        """GP 可编辑业务数据：季度结算和项目状态操作的按钮要对 GP 显示。"""
        self.client.force_login(self.viewer)
        y, q = dt.date.today().year, (dt.date.today().month - 1) // 3 + 1
        y, q = (y, q - 1) if q > 1 else (y - 1, 4)
        r = self.client.get(reverse("settlements"), {"year": y, "quarter": q, "preview": 1})
        self.assertEqual(r.context["preview"] is not None, True)
        self.assertContains(r, "确认结算")
        prj = Project.objects.create(code="P9", name="项目", rule=self.dev, contract_amount=D("1000"))
        self.assertContains(self.client.get(reverse("project_list"), {"panel": "detail", "pk": prj.pk}), "归档")
        self.assertNotContains(self.client.get(reverse("settlements")), "人员与账号")

    def test_negative_and_out_of_range_values_are_rejected(self):
        self.client.force_login(self.gl)
        r = self.client.post(reverse("project_list"),
                             project_post(self.dev, [("50000", "-20000", "2026-01-05")], contract="50000"))
        self.assertEqual(Project.objects.count(), 0)
        self.assertContains(r, "大于或等于")
        self.client.post(reverse("expense_list"),
                         {"action": "save", "date": "2026-01-01", "category": "rent", "amount": "-5000"})
        self.assertEqual(FixedExpense.objects.count(), 0)
        data = {"action": "general", "partner_base": "7000", "staff_base": "5000", "social_company_rate": "0.26",
                "social_personal_rate": "0.08", "fund_company_rate": "0.1", "fund_personal_rate": "0.1",
                "retain_ratio": "1.5"}
        self.client.post(reverse("settings"), data)
        self.assertEqual(SystemSetting.get().retain_ratio, D("0"))
        roles = list(self.dev.roles.all())
        data = {"action": "save", "pk": self.dev.pk, "name": self.dev.name, "deduct_intermediary": "on",
                "shareholder_ratio": "0.5", "roles-TOTAL_FORMS": 2, "roles-INITIAL_FORMS": 2}
        for i, role in enumerate(roles):
            data.update({f"roles-{i}-id": role.pk, f"roles-{i}-name": role.name,
                         f"roles-{i}-ratio": "0.7" if i == 0 else "-0.2"})
        r = self.client.post(reverse("rule_list"), data)
        self.assertContains(r, "大于或等于")
        self.dev.refresh_from_db()
        self.assertEqual({r.pk: r.ratio for r in self.dev.roles.all()}, {r.pk: r.ratio for r in roles})

    def test_role_in_use_cannot_be_deleted(self):
        self.client.force_login(self.gl)
        role = self.dev.roles.order_by("id").first()
        roles = list(self.dev.roles.order_by("id"))
        prj = Project.objects.create(code="P9", name="项目", rule=self.dev, contract_amount=D("1000"))
        m.ProjectAssignment.objects.create(project=prj, role=role, partner=self.p, percent=D("1"))
        data = {"action": "save", "pk": self.dev.pk, "name": self.dev.name, "deduct_intermediary": "on",
                "shareholder_ratio": "0.5", "roles-TOTAL_FORMS": 2, "roles-INITIAL_FORMS": 2}
        for i, role in enumerate(roles):
            data.update({f"roles-{i}-id": role.pk, f"roles-{i}-name": role.name, f"roles-{i}-ratio": str(role.ratio)})
        data["roles-0-DELETE"] = "on"
        r = self.client.post(reverse("rule_list"), data)
        self.assertEqual(r.status_code, 200)  # 不再是未捕获的 ProtectedError（500）
        self.assertContains(r, "不能删除")
        self.assertTrue(m.RuleRole.objects.filter(pk=roles[0].pk).exists())

    def test_out_of_range_year_does_not_crash(self):
        self.client.force_login(self.gl)
        r = self.client.post(reverse("settlements"), {"action": "settle", "year": "0", "quarter": "1"})
        self.assertEqual(r.status_code, 302)
        r = self.client.get(reverse("monthly_settlement"), {"year": "0", "month": "1"})
        self.assertEqual(r.status_code, 200)
        for year in ("0", "99999"):
            r = self.client.get(reverse("settlements"), {"year": year, "quarter": "1", "preview": "1"})
            self.assertEqual(r.status_code, 200)

    def test_account_username_charset(self):
        from core.views import _random_password

        self.client.force_login(self.gl)
        person = Partner.objects.create(name="新同事", identity="STAFF")
        for bad in ("o'brien", 'a");alert(1);//', "张三", "x"):
            r = self.client.post(reverse("partner_list"), {"action": "create", "pk": person.pk, "username": bad},
                                 follow=True)
            self.assertContains(r, "只能是 2 到 30 位")
        self.assertIsNone(Partner.objects.get(pk=person.pk).user)
        self.client.post(reverse("partner_list"), {"action": "create", "pk": person.pk, "username": "o.brien"})
        self.assertEqual(Partner.objects.get(pk=person.pk).user.username, "o.brien")
        self.assertGreaterEqual(len(_random_password()), 8)

    def test_back_only_accepts_site_relative_urls(self):
        from django.test import RequestFactory

        from core.views import _back
        post = RequestFactory().post
        for bad in ("//evil.example", "https://evil.example/x", "/\\evil.example/x", "/\tevil.example/x", ""):
            self.assertEqual(_back(post("/", {"next": bad}), "project_list"), reverse("project_list"), repr(bad))
        self.assertEqual(_back(post("/", {"next": "/projects/?page=2"}), "project_list"), "/projects/?page=2")

    def test_login_is_throttled_after_repeated_failures(self):
        from django.core.cache import cache

        from core import views
        cache.clear()
        self.addCleanup(cache.clear)
        User.objects.create_user("victim", password="correct-pass-1")
        url = reverse("login")
        for _ in range(views.LOGIN_MAX_FAILS):
            r = self.client.post(url, {"username": "Victim", "password": "wrong"})
            self.assertContains(r, "用户名或密码错误")
            self.assertNotContains(r, "失败次数过多")
        r = self.client.post(url, {"username": "victim", "password": "correct-pass-1"})
        self.assertContains(r, "失败次数过多")
        self.assertNotContains(r, "用户名或密码错误")
        self.assertFalse(r.wsgi_request.user.is_authenticated)
        # 正确登录成功后计数清零：换一个没有失败记录的账号正常登录，退出后再次登录不受影响
        self.client.force_login(self.gl)
        self.client.post(reverse("logout"))
        cache.clear()
        self.assertTrue(self.client.login(username="victim", password="correct-pass-1"))
