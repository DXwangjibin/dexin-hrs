"""分配规则描述引擎（core.rule_desc）的三层叙述测试。"""
from decimal import Decimal as D

from django.test import TestCase

from . import models as m
from . import rule_desc


class RuleDescTest(TestCase):
    def _rule(self, company="0.2", cap=D("0"), **p):
        rule = m.Rule.objects.create(name=f"描述测试规则{p.get('tag', id(p))}", shareholder_ratio=D(company),
                                     deduct_intermediary=p.get("deduct", False))
        m.RuleRole.objects.create(rule=rule, name="回款", ratio=D("0.1"))
        m.RuleRole.objects.create(rule=rule, name="交付", ratio=D("0.1"),
                                  includes_salary=p.get("salary", False))
        return rule

    def test_three_layers_with_members_and_normalization(self):
        rule = self._rule(company="0.8")
        prj = m.Project.objects.create(code="P901", name="三层测试", rule=rule,
                                       contract_amount=D("100000"))
        zs = m.Partner.objects.create(name="张三", identity="GP", share_ratio=D("0.2"))
        ls = m.Partner.objects.create(name="李四", identity="LP", share_ratio=D("0.2"))
        role = rule.roles.get(name="交付")
        m.ProjectAssignment.objects.create(project=prj, role=role, partner=zs, percent=D("0.8"),
                                           status=m.ProjectAssignment.Status.CONFIRMED)
        m.ProjectAssignment.objects.create(project=prj, role=role, partner=ls, percent=D("0.2"),
                                           status=m.ProjectAssignment.Status.CONFIRMED)
        d = rule_desc.describe_project(prj)
        self.assertEqual((d["contrib_pct"], d["company_pct"]), ("20%", "80%"))
        step1, step2, step3 = d["steps"]
        self.assertIn("贡献人:全体股东 = 20%:80%", "".join(step1["lines"]))
        self.assertIn("交付 10%", "".join(step2["lines"]))
        # 第三层：角色内折算回占基数比例（交付 10% × 80% = 8%，× 20% = 2%）
        t3 = "".join(step3["lines"])
        self.assertIn("张三 8%（角色内 80%）", t3)
        self.assertIn("李四 2%（角色内 20%）", t3)
        self.assertIn("回款 10% —— 暂无成员认领：该角色金额并入股东池", t3)
        items = {i["who"]: i["amount"] for i in d["per_100"]["items"]}
        self.assertEqual(items["张三"], "8.00")
        self.assertEqual(items["李四"], "2.00")
        self.assertEqual(items["全体股东（含未认领角色并入）"], "90.00")
        self.assertEqual(d["per_100"]["prefix"], "每 100 元回款：")

    def test_usage_with_priority_cap(self):
        rule = self._rule(company="0.8")
        prj = m.Project.objects.create(code="P902", name="随量测试", rule=rule,
                                       contract_amount=D("0"),
                                       billing_mode=m.Project.BillingMode.USAGE,
                                       contribution_priority_amount=D("50000"))
        d = rule_desc.describe_project(prj)
        t1 = "".join(d["steps"][0]["lines"])
        self.assertIn("优先贡献分配额度 50,000.00", t1)
        self.assertIn("额满后按 贡献人 20% : 全体股东 80%", t1)
        self.assertIn("每期到账金额", t1)
        t2 = "".join(d["steps"][1]["lines"])
        self.assertIn("回款 50%、交付 50%", t2)  # 额度内按角色比例归一化
        t3 = "".join(d["steps"][2]["lines"])
        self.assertIn("额度外部分并入股东池，额度内部分暂挂待认领", t3)
        self.assertEqual(d["per_100"]["prefix"], "额满后每 100 元回款：")

    def test_salary_role_mentions_deduction_only_when_enabled(self):
        rule = self._rule(company="0.8", salary=True)
        prj = m.Project.objects.create(code="P903", name="工资测试", rule=rule,
                                       contract_amount=D("100000"))
        m.ProjectSalary.objects.create(project=prj, date="2026-11-01", amount=D("5000"))
        d = rule_desc.describe_project(prj)
        self.assertIn("含人员工资的角色（交付）先扣截止到账日累计登记工资 5,000.00",
                      "".join(d["steps"][1]["lines"]))
        # 不涉及工资的规则不出现工资字样
        rule2 = self._rule(company="0.5", salary=False, tag="B")
        prj2 = m.Project.objects.create(code="P904", name="无工资", rule=rule2,
                                        contract_amount=D("10000"))
        self.assertNotIn("工资", str(rule_desc.describe_project(prj2)))
