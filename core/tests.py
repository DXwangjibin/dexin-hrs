import datetime as dt
from decimal import Decimal as D

from django.test import TestCase

from . import sample
from . import services as svc
from .models import (
    AccountEntry, CompanyEntry, DividendSettlement, FixedExpense, Partner, PaymentStage, ProjectSalary, SystemSetting,
)


class SplitTest(TestCase):
    def test_rounding_remainder_goes_to_last(self):
        parts = svc.split(D("100"), [("a", D("1")), ("b", D("1")), ("c", D("1"))])
        self.assertEqual([a for _, a in parts], [D("33.33"), D("33.33"), D("33.34")])

    def test_quarter_range(self):
        self.assertEqual(svc.quarter_range(2026, 4), (dt.date(2026, 10, 1), dt.date(2026, 12, 31)))


class SampleTest(TestCase):
    def setUp(self):
        self.d = sample.load()
        self.zs, self.ls, self.ww, self.xz = self.d["partners"]
        self.p1, self.p2 = self.d["projects"]

    def test_stage_breakdown_deducts_intermediary_pro_rata(self):
        bd = svc.stage_breakdown(self.p1.stages.get(seq=1))
        self.assertEqual(bd.base, D("54000.00"))
        self.assertEqual(bd.shareholder_pool, D("27000.00"))
        roles = {r.role.name: dict((p.name, a) for p, a in r.partners) for r in bd.roles}
        self.assertEqual(roles["销售和回款"], {"张三": D("5400.00")})
        self.assertEqual(roles["研发测试和实施"], {"李四": D("12960.00"), "员工小赵": D("8640.00")})

    def test_ops_salary_deducted(self):
        rs = [r for r in svc.stage_breakdown(self.p2.stages.get()).roles if r.role.name == "日常运维"][0]
        self.assertEqual((rs.gross, rs.salary_deduct, rs.net), (D("20000.00"), D("8000"), D("12000.00")))

    def test_quarter_dividend_and_company_account(self):
        q1 = DividendSettlement.objects.get(year=2026, quarter=1)
        self.assertEqual((q1.result, q1.distributed), (D("18920.00"), D("18920.00")))
        divs = dict(q1.accountentry_set.values_list("partner__name", "amount"))
        self.assertEqual(divs, {"张三": D("7568.00"), "李四": D("5676.00"), "王五": D("5676.00")})
        # Q2 亏损 18080：不分红（不再让股东分摊负数），亏损体现在公司账户余额
        q2 = DividendSettlement.objects.get(year=2026, quarter=2)
        self.assertEqual((q2.result, q2.company_covered, q2.distributed),
                         (D("-18080.00"), D("0"), D("0")))
        self.assertFalse(q2.accountentry_set.exists())
        self.assertEqual(svc.company_balance(), D("9920.00"))  # 全口径：回款−贡献分配−固定费用−分红+期初
        # Q3 盈利全额分红
        PaymentStage.objects.create(project=self.p2, seq=2, planned_amount=D("40000"),
                                    received_amount=D("40000"), received_date=dt.date(2026, 8, 1))
        q3 = svc.settle_quarter(2026, 3)
        self.assertEqual((q3.result, q3.distributed), (D("20000.00"), D("20000.00")))

    def test_prior_deficit_recovered_before_dividend(self):
        """前期亏损=公司账户负余额：结余为正先补亏（入公司账户），剩余才分红。"""
        CompanyEntry.objects.create(date=dt.date(2026, 1, 1), kind="adjust", amount=D("-30000"))
        PaymentStage.objects.create(project=self.p2, seq=2, planned_amount=D("40000"),
                                    received_amount=D("40000"), received_date=dt.date(2026, 8, 1))
        q3 = svc.settle_quarter(2026, 3)
        # Q3 结余 20000：先弥补公司账户负余额 20080 中的 20000，分红 0
        self.assertEqual((q3.company_covered, q3.distributed), (D("20000.00"), D("0")))
        self.assertFalse(q3.accountentry_set.exists())
        # 公司账户（全口径）：回款 40000 入账把负余额补回 19920
        self.assertEqual(svc.company_balance(), D("19920.00"))
        # 亏损补完后的季度正常分红
        PaymentStage.objects.create(project=self.p2, seq=3, planned_amount=D("20000"),
                                    received_amount=D("20000"), received_date=dt.date(2026, 11, 1))
        q4 = svc.settle_quarter(2026, 4)
        self.assertEqual((q4.company_covered, q4.distributed), (D("0"), D("10000.00")))

    def test_retain_ratio(self):
        cfg = SystemSetting.get()
        cfg.retain_ratio = D("0.1")
        cfg.save()
        q1 = DividendSettlement.objects.get(year=2026, quarter=1)
        svc.reverse_settlement(q1, dt.date(2026, 4, 1))
        new = svc.settle_quarter(2026, 1)
        self.assertEqual((new.retained, new.distributed), (D("1892.00"), D("17028.00")))

    def test_staff_no_dividend_but_same_social_rule(self):
        self.assertFalse(self.xz.entries.filter(kind=AccountEntry.Kind.DIVIDEND).exists())
        self.assertEqual(svc.social_self_cost(self.xz), D("360.00"))  # (6000-5000)×36%
        self.assertEqual(svc.balance(self.xz), D("12240.00"))  # 14400 - 360×6

    def test_partner_balance_and_advance(self):
        # 张三：贡献 9000 + 分红 7568 - 超额社保 1080×6 - 工资 20000 = -9912（预支；Q2 亏损不再扣个人）
        self.assertEqual(svc.social_self_cost(self.zs), D("1080.00"))
        self.assertEqual(svc.balance(self.zs), D("-9912.00"))

    def test_repost_is_idempotent_and_appends_correction(self):
        s = self.p1.stages.get(seq=1)
        self.assertEqual(svc.post_stage(s), [])
        n = AccountEntry.objects.count()
        s.received_amount = D("50000")
        s.save()
        svc.post_stage(s)
        self.assertEqual(AccountEntry.objects.count(), n + 3)  # 只追加差额，不改历史
        self.assertEqual(
            sum(e.amount for e in self.zs.entries.filter(stage=s)), D("4500.00")
        )

    def test_reverse_and_resettle(self):
        q1 = DividendSettlement.objects.get(year=2026, quarter=1)
        with self.assertRaises(ValueError):
            svc.settle_quarter(2026, 1)
        FixedExpense.objects.create(date=dt.date(2026, 3, 1), category="tax", amount=D("2000"))
        svc.reverse_settlement(q1, dt.date(2026, 4, 5))
        new = svc.settle_quarter(2026, 1)
        self.assertEqual(new.distributed, D("16920.00"))
        self.assertEqual(
            sum(e.amount for e in self.zs.entries.filter(kind=AccountEntry.Kind.DIVIDEND, settlement__year=2026, settlement__quarter=1)), D("6768.00")
        )

    def test_lp_switch(self):
        self.ww.receives_dividend = False
        self.ww.save()
        rep = svc.project_report(self.p1)
        est = {r["partner"].name: r["dividend_est"] for r in rep["partners"]}
        self.assertEqual(est["王五"], 0)
        self.assertEqual(est["张三"] + est["李四"], D("45000.00"))

    def test_partner_report(self):
        r = svc.partner_report(self.ls, dt.date(2026, 1, 1), dt.date(2026, 6, 30))
        self.assertEqual(r["contribution"], D("33600.00"))
        self.assertEqual(r["dividend"], D("5676.00"))  # Q1 分红；Q2 亏损不分红
        self.assertEqual({k.code: v for k, v in r["by_project"].items()}, {"P001": D("21600.00"), "P002": D("12000.00")})

    def test_company_social_auto_expense(self):
        jan = FixedExpense.objects.filter(date=dt.date(2026, 1, 1), auto=True)
        # 合伙人 3 人 × 7000，员工 1 人 × 5000；社保 26%，公积金 10%
        self.assertEqual(sorted(e.amount for e in jan), [D("2600.00"), D("6760.00")])
        self.assertEqual(svc.quarter_expenses(2026, 1), D("33080.00"))

    def test_settled_quarter_social_not_regenerated(self):
        Partner.objects.create(name="新人", identity="STAFF", receives_dividend=False)
        svc.post_monthly_social(2026, 1)  # Q1 已结算，不改动
        self.assertEqual(svc.quarter_expenses(2026, 1), D("33080.00"))

    def test_rates_configurable_and_self_rate_derived(self):
        cfg = SystemSetting.get()
        self.assertEqual((cfg.social_self_rate, cfg.fund_self_rate), (D("0.36"), D("0.20")))
        cfg.social_personal_rate = D("0.08")
        cfg.save()
        self.assertEqual(svc.social_self_cost(self.zs), D("1020.00"))  # 3000 × 34%

    def test_withdraw_rejects_non_withdraw_kind(self):
        with self.assertRaises(ValueError):
            svc.withdraw(self.zs, dt.date(2026, 1, 1), AccountEntry.Kind.DIVIDEND, D("1"))


class SalaryAcrossStagesTest(TestCase):
    def test_salary_larger_than_first_stage_carries(self):
        from .models import Project, ProjectAssignment, Rule
        ops = Rule.objects.get(name="系统运维")
        p = Partner.objects.create(name="甲", identity="GP", share_ratio=D("1"))
        prj = Project.objects.create(code="X", name="x", rule=ops, contract_amount=D("20000"))
        ProjectAssignment.objects.create(project=prj, role=ops.roles.get(name="日常运维"), partner=p)
        ProjectSalary.objects.create(project=prj, date=dt.date(2026, 1, 1), amount=D("6000"))
        s1 = PaymentStage.objects.create(project=prj, seq=1, planned_amount=D("10000"),
                                         received_amount=D("10000"), received_date=dt.date(2026, 1, 10))
        s2 = PaymentStage.objects.create(project=prj, seq=2, planned_amount=D("10000"),
                                         received_amount=D("10000"), received_date=dt.date(2026, 2, 10))
        net = lambda s: [r for r in svc.stage_breakdown(s).roles if r.role.name == "日常运维"][0].net
        self.assertEqual(net(s1), D("0"))      # 4000 不够扣 6000
        self.assertEqual(net(s2), D("2000.00"))  # 8000 - 6000


class ExpectedTest(TestCase):
    def test_contract_expected(self):
        d = sample.load()
        rep = svc.project_report(d["projects"][1])
        ls = [r for r in rep["partners"] if r["partner"].name == "李四"][0]
        self.assertEqual(ls["expected_contribution"], D("20000.00"))  # 合同预期不扣工资
        self.assertEqual(ls["contribution"], D("12000.00"))
