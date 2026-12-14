import datetime as dt
from decimal import Decimal as D

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from . import sample
from . import services as svc
from .models import (
    AccountEntry,
    FixedExpense,
    Partner,
    PaymentStage,
    Project,
    ProjectAssignment,
    ProjectProgress,
    Rule,
)


class ParticipateTest(TestCase):
    """参与角色：发起项目、申请加入、审批、进展；以及月度结算。"""

    def setUp(self):
        self.d = sample.load()
        self.zs, self.ls, self.ww, self.xz = self.d["partners"]
        self.gl = User.objects.create_user("gl", password="x")
        self.gl.groups.add(Group.objects.create(name="GL"))
        self.zs_u = self._account(self.zs, "zs")
        self.ww_u = self._account(self.ww, "ww")
        self.xz_u = self._account(self.xz, "xz")

    def _account(self, person, username):
        u = User.objects.create_user(username, password="x")
        person.user = u
        person.save(update_fields=["user"])
        return u

    def test_default_home_is_my_account(self):
        # 关联了人员的账号，首页是“我的主页”
        self.client.force_login(self.zs_u)
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "我的主页")
        self.assertContains(r, "我的账户流水")
        # 未关联人员的管理员，首页直接进收益看板
        self.client.force_login(self.gl)
        self.assertRedirects(self.client.get("/"), reverse("home"))

    def test_partner_initiates_project_and_gl_approves(self):
        rule = Rule.objects.get(name="软件研发")
        self.client.force_login(self.zs_u)
        r = self.client.post(reverse("my_account"), {
            "action": "initiate",
            "name": "新项目", "rule": rule.pk, "contract_amount": "60000",
            "intermediary_fee": "0", "sign_date": "",
            "stages-TOTAL_FORMS": "1", "stages-INITIAL_FORMS": "0",
            "stages-0-name": "首付款", "stages-0-planned_amount": "60000",
            "stages-0-planned_date": "",
        })
        self.assertRedirects(r, reverse("my_account"))
        p = Project.objects.get(name="新项目")
        self.assertEqual(p.code, "P003")  # 样例已占 P001/P002，编号由系统自动顺延
        self.assertEqual([s.seq for s in p.stages.all()], [1])  # 阶段序号自动编号
        self.assertEqual(p.initiator, self.zs)
        self.assertEqual(p.status, Project.Status.PENDING)
        self.assertEqual(p.stages.count(), 1)
        # 未审核通过前不接受申请
        self.client.force_login(self.ww_u)
        self.client.post(reverse("my_account"),
                         {"action": "apply", "project": p.pk, "role": rule.roles.first().pk, "percent": "1"})
        self.assertFalse(ProjectAssignment.objects.filter(project=p).exists())
        # GL 审核通过
        self.client.force_login(self.gl)
        self.client.post(reverse("project_approve", args=[p.pk]), {"action": "approve"})
        p.refresh_from_db()
        self.assertEqual(p.status, Project.Status.ACTIVE)

    def test_initiate_plan_must_match_contract(self):
        rule = Rule.objects.get(name="软件研发")
        self.client.force_login(self.zs_u)
        r = self.client.post(reverse("my_account"), {
            "action": "initiate",
            "name": "金额不符", "rule": rule.pk, "contract_amount": "60000",
            "intermediary_fee": "0", "sign_date": "",
            "stages-TOTAL_FORMS": "1", "stages-INITIAL_FORMS": "0",
            "stages-0-name": "首付款", "stages-0-planned_amount": "50000",
            "stages-0-planned_date": "",
        })
        self.assertContains(r, "应等于合同额")
        self.assertFalse(Project.objects.filter(name="金额不符").exists())

    def test_claim_confirmed_then_allocated(self):
        rule = Rule.objects.get(name="软件研发")
        p = Project.objects.create(code="P200", name="认领测试", rule=rule, contract_amount=D("100000"),
                                   status=Project.Status.ACTIVE)
        st = PaymentStage.objects.create(project=p, seq=1, name="首付款", planned_amount=D("100000"),
                                         received_amount=D("100000"), received_date=dt.date(2026, 7, 15))
        role = rule.roles.get(name="研发测试和实施")
        self.client.force_login(self.xz_u)
        self.client.post(reverse("my_account"),
                         {"action": "apply", "project": p.pk, "role": role.pk, "percent": "1", "note": "我来"})
        a = ProjectAssignment.objects.get(project=p, partner=self.xz, role=role)
        self.assertEqual(a.status, ProjectAssignment.Status.PENDING)
        self.assertEqual(a.source, ProjectAssignment.Source.CLAIM)
        # 申请中不参与分配
        self.assertFalse(AccountEntry.objects.filter(partner=self.xz, stage=st).exists())
        # 申请人可撤回，撤回后不再是申请中
        self.client.post(reverse("assignment_decide", args=[a.pk]), {"action": "withdraw"})
        a.refresh_from_db()
        self.assertEqual(a.status, ProjectAssignment.Status.WITHDRAWN)
        # 重新申请，GL 通过后自动重算已到账阶段
        self.client.post(reverse("my_account"),
                         {"action": "apply", "project": p.pk, "role": role.pk, "percent": "1"})
        self.client.force_login(self.gl)
        self.client.post(reverse("assignment_decide", args=[a.pk]), {"action": "approve"})
        a.refresh_from_db()
        self.assertEqual(a.status, ProjectAssignment.Status.CONFIRMED)
        self.assertTrue(AccountEntry.objects.filter(partner=self.xz, stage=st,
                                                    kind=AccountEntry.Kind.CONTRIBUTION).exists())

    def test_approve_blocked_when_percent_not_sum_to_one(self):
        p = Project.objects.get(code="P002")  # 样例里两个角色都已占满
        role = p.rule.roles.get(name="日常运维")
        self.client.force_login(self.xz_u)
        self.client.post(reverse("my_account"),
                         {"action": "apply", "project": p.pk, "role": role.pk, "percent": "1"})
        a = ProjectAssignment.objects.get(project=p, partner=self.xz, role=role)
        self.client.force_login(self.gl)
        self.client.post(reverse("assignment_decide", args=[a.pk]), {"action": "approve"})
        a.refresh_from_db()
        self.assertEqual(a.status, ProjectAssignment.Status.PENDING)

    def test_only_initiator_or_gl_can_decide(self):
        p = Project.objects.get(code="P002")
        role = p.rule.roles.get(name="日常运维")
        self.client.force_login(self.xz_u)
        self.client.post(reverse("my_account"),
                         {"action": "apply", "project": p.pk, "role": role.pk, "percent": "0.5"})
        a = ProjectAssignment.objects.get(project=p, partner=self.xz, role=role)
        self.client.force_login(self.ww_u)  # 既不是发起人也不是 GL
        r = self.client.post(reverse("assignment_decide", args=[a.pk]), {"action": "approve"})
        self.assertEqual(r.status_code, 403)

    def test_progress_by_initiator_only(self):
        p = Project.objects.get(code="P001")
        p.initiator = self.zs
        p.save(update_fields=["initiator"])
        self.client.force_login(self.zs_u)
        self.client.post(reverse("project_progress", args=[p.pk]),
                         {"date": "2026-08-01", "content": "已上线", "milestone": "on"})
        self.assertTrue(ProjectProgress.objects.filter(project=p, milestone=True).exists())
        self.client.force_login(self.ww_u)
        r = self.client.post(reverse("project_progress", args=[p.pk]), {"content": "越权"})
        self.assertEqual(r.status_code, 403)

    def test_staff_only_sees_own_projects(self):
        p1 = Project.objects.get(code="P001")  # 员工小赵参与
        p2 = Project.objects.get(code="P002")  # 员工小赵未参与
        self.client.force_login(self.xz_u)
        r = self.client.get(reverse("my_account"), {"panel": "detail", "pk": p1.pk})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "项目详情")
        r = self.client.get(reverse("my_account"), {"panel": "detail", "pk": p2.pk})
        self.assertContains(r, "只能查看自己发起或参与的项目")
        self.assertNotContains(r, "项目详情")
        r = self.client.get(reverse("my_account"))
        self.assertContains(r, "可申请加入的项目")
        self.assertContains(r, "P002")

    def test_monthly_settlement_page_and_social(self):
        self.client.force_login(self.gl)
        r = self.client.get(reverse("monthly_settlement"), {"year": 2026, "month": 8})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "社保基金预提")
        self.assertContains(r, "固定费用录入")
        self.assertContains(r, "当期回款")
        self.assertContains(r, "当期分配")
        before = FixedExpense.objects.filter(auto=True).count()
        self.client.post(reverse("monthly_settlement"), {"action": "social", "year": 2026, "month": 8})
        self.assertGreater(FixedExpense.objects.filter(auto=True).count(), before)

    def test_monthly_fixed_expense_entry(self):
        """当期费用里的“固定费用录入”：只收所选月份内的费用，日期越界不落库并回到弹窗。"""
        self.client.force_login(self.gl)
        url = reverse("monthly_settlement")
        r = self.client.post(url, {"action": "expense", "year": 2026, "month": 8, "date": "2026-08-15",
                                   "category": "rent", "amount": "1200", "note": "8月房租"})
        self.assertEqual(r.status_code, 302)
        e = FixedExpense.objects.get(date=dt.date(2026, 8, 15), category="rent")
        self.assertEqual((e.amount, e.auto, e.note), (D("1200"), False, "8月房租"))
        r = self.client.post(url, {"action": "expense", "year": 2026, "month": 8, "date": "2026-09-01",
                                   "category": "rent", "amount": "1200"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "费用日期应在 2026年8月 内")
        self.assertFalse(FixedExpense.objects.filter(date=dt.date(2026, 9, 1), category="rent").exists())

    def test_partner_cannot_run_monthly_social(self):
        self.client.force_login(self.ww_u)
        r = self.client.post(reverse("monthly_settlement"), {"action": "social", "year": 2026, "month": 8})
        self.assertEqual(r.status_code, 403)

    def test_unassigned_role_amount_goes_to_shareholder_pool(self):
        rule = Rule.objects.get(name="软件研发")
        p = Project.objects.create(code="P300", name="未认领", rule=rule, contract_amount=D("100000"),
                                   status=Project.Status.ACTIVE)
        st = PaymentStage.objects.create(project=p, seq=1, name="首付款", planned_amount=D("100000"),
                                         received_amount=D("100000"), received_date=dt.date(2026, 7, 15))
        role = rule.roles.get(name="研发测试和实施")
        bd = svc.stage_breakdown(st)
        self.assertEqual(bd.unallocated, sum((rs.net for rs in bd.roles), D("0")))  # 两个角色都没人认领
        self.assertEqual(bd.shareholder_pool, svc.q2(bd.base * rule.shareholder_ratio) + bd.unallocated)
        # 认领确认后只剩另一个角色未分配
        ProjectAssignment.objects.create(project=p, partner=self.xz, role=role, percent=D("1"))
        bd2 = svc.stage_breakdown(st)
        other = next(rs.net for rs in bd2.roles if rs.role.id != role.id)
        self.assertEqual(bd2.unallocated, other)

    def test_company_account_tabs(self):
        self.client.force_login(self.gl)
        r = self.client.get(reverse("company_list"))
        self.assertContains(r, "总账")
        self.assertContains(r, "明细账")
        for k in ("期初余额", "当期进账", "当期支出", "期末余额", "初始余额", "季度留存", "承担亏损"):
            self.assertContains(r, k)
        d = self.client.get(reverse("company_list"), {"tab": "detail", "start": "2025-01-01"})
        for k in ("期初余额", "本期入", "本期出", "余额", "本期合计", "来源", "手工录入", "结算自动"):
            self.assertContains(d, k)

    def test_project_account_tabs(self):
        self.client.force_login(self.gl)
        r = self.client.get(reverse("project_accounts"))
        for k in ("总账", "明细账", "期初余额", "当期进账", "当期支出", "股东池", "贡献人分配", "人员工资"):
            self.assertContains(r, k)
        d = self.client.get(reverse("project_accounts"), {"tab": "detail"})
        for k in ("期初余额", "本期入", "本期出", "余额", "阶段到账与分配", "本期合计"):
            self.assertContains(d, k)

    def test_people_account_tabs(self):
        self.client.force_login(self.gl)
        r = self.client.get(reverse("account_list"))
        for k in ("总账", "明细账", "期初余额", "当期进账", "当期支出", "贡献收益", "分红收益", "社保公积金扣款"):
            self.assertContains(r, k)
        d = self.client.get(reverse("account_list"), {"tab": "detail"})
        for k in ("期初余额", "本期入", "本期出", "余额", "本期合计", "人员", "录入提取", "录入调整"):
            self.assertContains(d, k)

    def test_apply_form_only_on_my_account(self):
        """申请加入只在“我的账户”，项目管理的详情面板里不出现。"""
        p = Project.objects.get(code="P001")
        self.client.force_login(self.gl)
        r = self.client.get(reverse("project_list"), {"panel": "detail", "pk": p.pk})
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, "申请加入")
        self.client.force_login(self.ww_u)  # 合伙人账号，有关联人员
        self.assertContains(self.client.get(reverse("my_account")), "可申请加入的项目")
