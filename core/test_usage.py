"""随量收费项目与「贡献优先额度」的测试。

额度口径：项目级累计回款先到先得；额度内回款全部归贡献收益（不扣人员工资），
超出部分回归贡献收益与分红收益的比例机制；额度内未认领的角色金额暂挂，不进股东池。
"""
import datetime as dt
import json
from decimal import Decimal as D

from django.contrib.auth.models import Group, User
from django.db.models import Sum
from django.test import TestCase
from django.urls import reverse

from . import forms as f
from . import models as m
from . import services as svc


def _contrib(stage, partner):
    """某人在某阶段已入账的贡献收益合计。"""
    return m.AccountEntry.objects.filter(
        stage=stage, partner=partner, kind=m.AccountEntry.Kind.CONTRIBUTION
    ).aggregate(s=Sum("amount"))["s"] or D("0")


class PriorityCapTest(TestCase):
    """软件研发规则：股东 50%，销售和回款 10%，研发测试和实施 40%。"""

    def setUp(self):
        self.dev = m.Rule.objects.get(name="软件研发")
        self.zs = m.Partner.objects.create(name="张三", identity="GP", share_ratio=D("0.4"))
        self.ls = m.Partner.objects.create(name="李四", identity="GP", share_ratio=D("0.3"))
        self.ww = m.Partner.objects.create(name="王五", identity="LP", share_ratio=D("0.3"))

    def _project(self, cap=D("0"), code="P001"):
        return m.Project.objects.create(code=code, name="测试项目", rule=self.dev,
                                        contract_amount=D("100000"), contribution_priority_amount=cap)

    def _assign(self, project, roles=("销售和回款", "研发测试和实施")):
        for name, partner in zip(roles, (self.zs, self.ls)):
            m.ProjectAssignment.objects.create(project=project, role=project.rule.roles.get(name=name),
                                               partner=partner)

    def _stage(self, project, seq, amount, date):
        return m.PaymentStage.objects.create(project=project, seq=seq, planned_amount=amount,
                                             received_amount=amount, received_date=date)

    def test_no_cap_keeps_ratio_mechanism(self):
        """额度为 0（默认）时与原有比例机制完全一致。"""
        p = self._project()
        self._assign(p)
        bd = svc.stage_breakdown(self._stage(p, 1, D("60000"), dt.date(2026, 1, 15)))
        self.assertEqual((bd.within_base, bd.beyond_base, bd.pending_claim), (D("0"), D("60000.00"), D("0")))
        self.assertEqual(bd.shareholder_pool, D("30000.00"))
        self.assertEqual({rs.role.name: rs.net for rs in bd.roles},
                         {"销售和回款": D("6000.00"), "研发测试和实施": D("24000.00")})

    def test_within_cap_all_goes_to_contribution(self):
        p = self._project(cap=D("50000"))
        self._assign(p)
        bd = svc.stage_breakdown(self._stage(p, 1, D("60000"), dt.date(2026, 1, 15)))
        self.assertEqual((bd.within_base, bd.beyond_base), (D("50000.00"), D("10000.00")))
        self.assertEqual(bd.shareholder_pool, D("5000.00"))  # 额度内不进股东池
        nets = {rs.role.name: rs.net for rs in bd.roles}
        # 额度内按角色比例归一化：销售 10000 + 研发 40000；额度外按原比例：销售 1000 + 研发 4000
        self.assertEqual(nets, {"销售和回款": D("11000.00"), "研发测试和实施": D("44000.00")})
        self.assertEqual(sum(nets.values()) + bd.shareholder_pool, D("60000.00"))

    def test_cap_accumulates_across_stages(self):
        """额度按项目累计回款先到先得，跨阶段、跨季度累计。"""
        p = self._project(cap=D("50000"))
        self._assign(p)
        b1 = svc.stage_breakdown(self._stage(p, 1, D("30000"), dt.date(2026, 1, 15)))
        self.assertEqual((b1.within_base, b1.beyond_base, b1.shareholder_pool), (D("30000.00"), D("0"), D("0")))
        b2 = svc.stage_breakdown(self._stage(p, 2, D("40000"), dt.date(2026, 4, 10)))
        self.assertEqual((b2.within_base, b2.beyond_base, b2.shareholder_pool),
                         (D("20000.00"), D("20000.00"), D("10000.00")))

    def test_salary_not_deducted_within_cap(self):
        """额度内不扣人员工资：工资只在额度外部分按累计口径扣。"""
        ops = m.Rule.objects.get(name="系统运维")  # 日常运维 40% 含人员工资
        p = m.Project.objects.create(code="P002", name="运维项目", rule=ops, contract_amount=D("100000"),
                                     contribution_priority_amount=D("50000"))
        m.ProjectAssignment.objects.create(project=p, role=ops.roles.get(name="回款"), partner=self.zs)
        m.ProjectAssignment.objects.create(project=p, role=ops.roles.get(name="日常运维"), partner=self.ls)
        m.ProjectSalary.objects.create(project=p, date=dt.date(2026, 1, 1), amount=D("8000"))
        bd = svc.stage_breakdown(self._stage(p, 1, D("60000"), dt.date(2026, 2, 20)))
        by = {rs.role.name: rs for rs in bd.roles}
        self.assertEqual(by["日常运维"].priority, D("40000.00"))
        self.assertEqual(by["日常运维"].salary_deduct, D("4000.00"))  # 只扣额度外 10000 × 40%
        self.assertEqual(by["日常运维"].net, D("40000.00"))
        self.assertEqual(by["回款"].net, D("11000.00"))

    def test_unclaimed_within_cap_is_pending_then_claimed(self):
        """额度内未认领的角色金额暂挂，不进股东池；认领确认后重算补记。"""
        p = self._project(cap=D("50000"))
        m.ProjectAssignment.objects.create(project=p, role=p.rule.roles.get(name="销售和回款"), partner=self.zs)
        s = self._stage(p, 1, D("60000"), dt.date(2026, 1, 15))
        bd = svc.stage_breakdown(s)
        self.assertEqual(bd.pending_claim, D("40000.00"))
        # 额度外未认领的 4000 仍并入股东池，额度内的 40000 不进
        self.assertEqual(bd.shareholder_pool, D("9000.00"))
        svc.post_stage(s)
        self.assertEqual(_contrib(s, self.ls), D("0"))
        m.ProjectAssignment.objects.create(project=p, role=p.rule.roles.get(name="研发测试和实施"),
                                           partner=self.ls)
        svc.repost_project(p)
        self.assertEqual(_contrib(s, self.ls), D("44000.00"))

    def test_changing_cap_reposts_all_stages(self):
        """改额度后整体重算，只追加差额。"""
        p = self._project()
        self._assign(p)
        s1 = self._stage(p, 1, D("30000"), dt.date(2026, 1, 15))
        s2 = self._stage(p, 2, D("40000"), dt.date(2026, 4, 10))
        svc.repost_project(p)
        self.assertEqual(_contrib(s2, self.ls), D("16000.00"))
        p.contribution_priority_amount = D("50000")
        p.save()
        svc.repost_project(p)
        # 第 2 期额度内 16000 + 额度外 8000
        self.assertEqual(_contrib(s2, self.ls), D("24000.00"))
        self.assertEqual(_contrib(s1, self.ls), D("24000.00"))  # 30000 全部在额度内

    def test_quarter_pool_excludes_within_cap(self):
        p = self._project(cap=D("50000"))
        self._assign(p)
        self._stage(p, 1, D("60000"), dt.date(2026, 1, 15))
        self.assertEqual(svc.quarter_pool(2026, 1), D("5000.00"))

    def test_project_report_expected_uses_cap(self):
        p = self._project(cap=D("50000"))
        self._assign(p)
        cells = {r["partner"].name: r for r in svc.project_report(p, [self.zs, self.ls, self.ww])["partners"]}
        # 合同 100000 全部回款：额度内 50000 全给贡献（销售 10000、研发 40000），额度外按比例
        self.assertEqual(cells["张三"]["expected_contribution"], D("15000.00"))
        self.assertEqual(cells["李四"]["expected_contribution"], D("60000.00"))
        self.assertEqual(cells["张三"]["expected_dividend"], D("10000.00"))  # 股东池 25000 × 0.4


class UsageProjectFormTest(TestCase):
    def setUp(self):
        self.gl = User.objects.create_user("gl", password="x")
        self.gl.groups.add(Group.objects.create(name="GL"))
        self.dev = m.Rule.objects.get(name="软件研发")
        self.client.force_login(self.gl)

    def _post(self, **over):
        data = {
            "action": "save", "code": "U001", "name": "随量项目", "rule": self.dev.pk,
            "contract_amount": "100000", "intermediary_fee": "0", "sign_date": "",
            "billing_mode": "usage", "usage_cycle": "month", "contribution_priority_amount": "50000",
            "stages-TOTAL_FORMS": "1", "stages-INITIAL_FORMS": "0",
            "stages-MIN_NUM_FORMS": "0", "stages-MAX_NUM_FORMS": "1000",
            "stages-0-seq": "1", "stages-0-name": "", "stages-0-planned_amount": "0",
            "stages-0-planned_date": "", "stages-0-received_amount": "0", "stages-0-received_date": "",
        }
        data.update(over)
        return self.client.post(reverse("project_list"), data)

    def test_usage_project_skips_planned_total_check(self):
        """随量项目不要求各阶段计划金额合计等于合同额。"""
        self._post()
        p = m.Project.objects.get(code="U001")
        self.assertEqual(p.billing_mode, "usage")
        self.assertEqual(p.contribution_priority_amount, D("50000"))

    def test_fixed_project_still_requires_planned_total(self):
        self._post(billing_mode="fixed")
        self.assertFalse(m.Project.objects.filter(code="U001").exists())

    def test_usage_project_requires_contract_estimate(self):
        self._post(contract_amount="0")
        self.assertFalse(m.Project.objects.filter(code="U001").exists())

    def test_missing_cap_field_keeps_existing_cap(self):
        """老页面/脚本提交不带额度字段时，不能悄悄把额度清零。"""
        p = m.Project.objects.create(code="U002", name="随量项目", rule=self.dev, contract_amount=D("100000"),
                                     billing_mode="usage", contribution_priority_amount=D("50000"))
        form = f.ProjectForm({"code": "U002", "name": "随量项目", "rule": self.dev.pk,
                              "contract_amount": "100000", "intermediary_fee": "0", "sign_date": ""}, instance=p)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().contribution_priority_amount, D("50000"))

    def test_clearing_cap_field_disables_priority(self):
        p = m.Project.objects.create(code="U003", name="随量项目", rule=self.dev, contract_amount=D("100000"),
                                     billing_mode="usage", contribution_priority_amount=D("50000"))
        form = f.ProjectForm({"code": "U003", "name": "随量项目", "rule": self.dev.pk, "contract_amount": "100000",
                              "intermediary_fee": "0", "sign_date": "", "contribution_priority_amount": ""},
                             instance=p)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().contribution_priority_amount, D("0"))

    def test_received_total_still_capped_by_contract(self):
        """随量项目的到账合计仍不能超过合同额（预估上限）。"""
        p = m.Project.objects.create(code="U004", name="随量项目", rule=self.dev, contract_amount=D("1000"),
                                     billing_mode="usage")
        s = m.PaymentStage.objects.create(project=p, seq=1, planned_amount=D("500"))
        form = f.PaymentForm({"stage": s.pk, "received_amount": "1200", "received_date": "2026-03-01"}, project=p)
        self.assertFalse(form.is_valid())
        self.assertIn("超过合同额", str(form.errors))


class UsageApiTest(TestCase):
    def setUp(self):
        self.dev = m.Rule.objects.get(name="软件研发")
        self.project = m.Project.objects.create(code="U001", name="随量项目", rule=self.dev,
                                                contract_amount=D("1000000"),
                                                billing_mode="usage", usage_cycle="month")
        cfg = m.SystemSetting.get()
        cfg.usage_api_enabled = True
        cfg.usage_api_key = "secret-key"
        cfg.save()
        self.url = reverse("api_usage")

    def _post(self, payload, key="secret-key"):
        return self.client.post(self.url, data=json.dumps(payload), content_type="application/json",
                                HTTP_X_API_KEY=key)

    def test_business_amount_and_rate(self):
        r = self._post({"project_code": "U001", "period": "2026-01",
                        "business_amount": "1000000", "rate": "0.02"})
        self.assertEqual(r.status_code, 201)
        stage = m.PaymentStage.objects.get(project=self.project, period_key="2026-01")
        self.assertEqual(stage.planned_amount, D("20000.00"))
        self.assertEqual(stage.planned_date, dt.date(2026, 1, 31))  # 缺省取期间最后一天
        self.assertEqual(stage.source, m.PaymentStage.Source.API)
        self.assertEqual((stage.business_amount, stage.rate), (D("1000000"), D("0.02")))
        self.assertTrue(m.UsageApiLog.objects.filter(result="ok", project=self.project).exists())

    def test_direct_planned_amount(self):
        r = self._post({"project_code": "U001", "period": "2026-02", "planned_amount": "12345.67"})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(m.PaymentStage.objects.get(period_key="2026-02").planned_amount, D("12345.67"))

    def test_planned_amount_wins_over_business_amount(self):
        self._post({"project_code": "U001", "period": "2026-03", "planned_amount": "100",
                    "business_amount": "1000000", "rate": "0.02"})
        stage = m.PaymentStage.objects.get(period_key="2026-03")
        self.assertEqual(stage.planned_amount, D("100"))
        self.assertEqual(stage.business_amount, D("1000000"))  # 流水和费率仅留痕

    def test_same_period_updates_instead_of_creating(self):
        self._post({"project_code": "U001", "period": "2026-01", "planned_amount": "100"})
        r = self._post({"project_code": "U001", "period": "2026-01", "planned_amount": "200"})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["created"])
        self.assertEqual(m.PaymentStage.objects.filter(project=self.project).count(), 1)
        self.assertEqual(m.PaymentStage.objects.get(period_key="2026-01").planned_amount, D("200"))

    def test_quarter_cycle(self):
        self.project.usage_cycle = "quarter"
        self.project.save()
        self.assertEqual(self._post({"project_code": "U001", "period": "2026-Q1",
                                     "planned_amount": "100"}).status_code, 201)
        self.assertEqual(m.PaymentStage.objects.get(period_key="2026-Q1").planned_date, dt.date(2026, 3, 31))
        self.assertEqual(self._post({"project_code": "U001", "period": "2026-01",
                                     "planned_amount": "100"}).status_code, 400)

    def test_quarter_q4_crosses_year(self):
        self.project.usage_cycle = "quarter"
        self.project.save()
        r = self._post({"project_code": "U001", "period": "2026-Q4", "planned_amount": "100"})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(m.PaymentStage.objects.get(period_key="2026-Q4").planned_date, dt.date(2026, 12, 31))

    def test_api_never_posts_income(self):
        """接口只写计划侧，不产生任何收益流水。"""
        self._post({"project_code": "U001", "period": "2026-01", "business_amount": "1000000", "rate": "0.02"})
        self.assertFalse(m.AccountEntry.objects.exists())

    def test_update_without_metering_clears_trace(self):
        """覆盖时未传流水/费率，会清空原留痕（避免留下与新金额对不上的旧依据）。"""
        self._post({"project_code": "U001", "period": "2026-01", "business_amount": "1000000", "rate": "0.02"})
        self._post({"project_code": "U001", "period": "2026-01", "planned_amount": "18000"})
        stage = m.PaymentStage.objects.get(period_key="2026-01")
        self.assertEqual(stage.planned_amount, D("18000"))
        self.assertIsNone(stage.business_amount)
        self.assertIsNone(stage.rate)

    def test_rejects_bad_key_and_disabled(self):
        payload = {"project_code": "U001", "period": "2026-01", "planned_amount": "100"}
        self.assertEqual(self._post(payload, key="wrong").status_code, 403)
        cfg = m.SystemSetting.get()
        cfg.usage_api_enabled = False
        cfg.save()
        self.assertEqual(self._post(payload).status_code, 403)
        self.assertEqual(m.PaymentStage.objects.count(), 0)

    def test_rejects_non_usage_project_and_unknown_project(self):
        m.Project.objects.create(code="F001", name="固定项目", rule=self.dev, contract_amount=D("100"))
        self.assertEqual(self._post({"project_code": "F001", "period": "2026-01",
                                     "planned_amount": "100"}).status_code, 400)
        self.assertEqual(self._post({"project_code": "NOPE", "period": "2026-01",
                                     "planned_amount": "100"}).status_code, 404)

    def test_rejects_period_with_received(self):
        m.PaymentStage.objects.create(project=self.project, seq=1, period_key="2026-01",
                                      planned_amount=D("100"), received_amount=D("100"),
                                      received_date=dt.date(2026, 2, 1))
        r = self._post({"project_code": "U001", "period": "2026-01", "planned_amount": "200"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(m.PaymentStage.objects.get(period_key="2026-01").planned_amount, D("100"))

    def test_rejects_invalid_payloads(self):
        for payload in (
            {"project_code": "U001", "period": "2026-01"},  # 缺金额
            {"project_code": "U001", "period": "2026-01", "planned_amount": "-1"},
            {"project_code": "U001", "period": "2026-01", "planned_amount": "1.234"},
            {"project_code": "U001", "period": "2026-01", "business_amount": "100", "rate": "2"},
            {"project_code": "U001", "period": "2026-13", "planned_amount": "100"},
            {"project_code": "U001", "period": "2026-01", "planned_amount": "100",
             "planned_date": "2026/02/01"},
        ):
            self.assertEqual(self._post(payload).status_code, 400, payload)
        self.assertEqual(m.PaymentStage.objects.count(), 0)
        self.assertEqual(self.client.get(self.url).status_code, 405)

    def test_failure_is_logged(self):
        self._post({"project_code": "NOPE", "period": "2026-01", "planned_amount": "100"})
        log = m.UsageApiLog.objects.first()
        self.assertEqual((log.result, log.status_code), ("error", 404))


class UsagePageRenderTest(TestCase):
    """带额度、含未认领角色的随量项目页面要能正常渲染。"""

    def setUp(self):
        self.gl = User.objects.create_user("gl", password="x")
        self.gl.groups.add(Group.objects.create(name="GL"))
        self.client.force_login(self.gl)
        dev = m.Rule.objects.get(name="软件研发")
        zs = m.Partner.objects.create(name="张三", identity="GP", share_ratio=D("0.4"))
        self.project = m.Project.objects.create(code="U001", name="随量项目", rule=dev,
                                                contract_amount=D("1000000"), billing_mode="usage",
                                                usage_cycle="month", contribution_priority_amount=D("50000"))
        m.ProjectAssignment.objects.create(project=self.project, role=dev.roles.get(name="销售和回款"),
                                           partner=zs)
        m.PaymentStage.objects.create(project=self.project, seq=1, name="2026-01", period_key="2026-01",
                                      source="api", planned_amount=D("20000"), business_amount=D("1000000"),
                                      rate=D("0.02"), received_amount=D("60000"),
                                      received_date=dt.date(2026, 2, 1))

    def test_pages_render(self):
        pk = self.project.pk
        for url in (reverse("project_list"), reverse("project_list") + f"?panel=detail&pk={pk}",
                    reverse("project_list") + f"?panel=payment&pk={pk}",
                    reverse("project_list") + f"?panel=edit&pk={pk}", reverse("settings")):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_key_generated_once(self):
        r = self.client.post(reverse("settings"), {"action": "usage_api", "usage_api_enabled": "on"})
        self.assertEqual(r.status_code, 200)
        key = r.context["new_key"]
        self.assertTrue(key)
        self.assertEqual(m.SystemSetting.get().usage_api_key, key)
        r = self.client.post(reverse("settings"), {"action": "usage_api", "usage_api_enabled": "on"})
        self.assertEqual(r.status_code, 302)  # 不勾选重新生成就不再换密钥
        self.assertEqual(m.SystemSetting.get().usage_api_key, key)
