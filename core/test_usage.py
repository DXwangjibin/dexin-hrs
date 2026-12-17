"""随量收费项目与「优先贡献分配额度」的测试。

额度口径：项目级累计回款先到先得；额度内回款全部归贡献收益（不扣人员工资），
超出部分回归贡献收益与分红收益的比例机制；额度内未认领的角色金额暂挂，不进股东池。
"""
import datetime as dt
from decimal import Decimal as D
from io import StringIO
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.db.models import Sum
from django.test import TestCase
from django.urls import reverse

from . import forms as f
from . import models as m
from . import services as svc
from . import usage_sync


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
            "action": "save", "name": "随量项目", "rule": self.dev.pk,
            "contract_amount": "100000", "intermediary_fee": "0", "sign_date": "",
            "billing_mode": "usage", "usage_cycle": "month", "contribution_priority_amount": "50000",
            "stages-TOTAL_FORMS": "1", "stages-INITIAL_FORMS": "0",
            "stages-MIN_NUM_FORMS": "0", "stages-MAX_NUM_FORMS": "1000",
            "stages-0-name": "", "stages-0-planned_amount": "0",
            "stages-0-planned_date": "", "stages-0-received_amount": "0", "stages-0-received_date": "",
        }
        data.update(over)
        return self.client.post(reverse("project_list"), data)

    def test_usage_project_skips_planned_total_check(self):
        """随量项目不要求各阶段计划金额合计等于合同额。"""
        self._post()
        p = m.Project.objects.get(name="随量项目")
        self.assertEqual(p.code, "P001")  # 项目编号由系统自动生成
        self.assertEqual(p.billing_mode, "usage")
        self.assertEqual(p.contribution_priority_amount, D("50000"))

    def test_fixed_project_still_requires_planned_total(self):
        self._post(billing_mode="fixed")
        self.assertFalse(m.Project.objects.exists())

    def test_usage_project_has_no_contract_amount(self):
        """随量计量项目没有合同额概念：提交里带不带合同额都能创建，落库一律为 0。"""
        self._post(contract_amount="0")
        p = m.Project.objects.get(name="随量项目")
        self.assertEqual(p.billing_mode, "usage")
        self.assertEqual(p.contract_amount, D("0"))
        self._post(contract_amount="100000", name="随量项目二")
        p2 = m.Project.objects.get(name="随量项目二")
        self.assertEqual(p2.contract_amount, D("0"))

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

    def test_usage_project_has_no_received_cap(self):
        """随量计量项目按业务流水计费，没有合同额上限：到账合计超过任何金额都允许（固定合同才有上限）。"""
        p = m.Project.objects.create(code="U004", name="随量项目", rule=self.dev, contract_amount=D("0"),
                                     billing_mode="usage")
        s = m.PaymentStage.objects.create(project=p, seq=1, planned_amount=D("500"))
        form = f.PaymentForm({"stage": s.pk, "received_amount": "1200", "received_date": "2026-03-01"}, project=p)
        self.assertTrue(form.is_valid(), form.errors)

    def _usage_form(self, **over):
        data = {"code": "U005", "name": "随量项目", "rule": self.dev.pk, "contract_amount": "100000",
                "intermediary_fee": "0", "sign_date": "", "billing_mode": "usage", "usage_cycle": "month"}
        data.update(over)
        return f.ProjectForm(data)

    def test_url_must_be_http(self):
        form = self._usage_form(usage_api_url="ftp://ext/usage", usage_rate="0.02")
        self.assertFalse(form.is_valid())
        self.assertIn("http", str(form.errors))

    def test_url_requires_rate(self):
        form = self._usage_form(usage_api_url="https://ext/usage", usage_rate="")
        self.assertFalse(form.is_valid())
        self.assertIn("随量比例", str(form.errors))

    def test_manual_only_project_needs_no_url(self):
        """接口未连通时可以只做手工补录：不填接口地址也能保存。"""
        form = self._usage_form()
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().usage_amount_path, "business_amount")

    def test_token_encrypted_and_kept_when_blank(self):
        p = m.Project.objects.create(code="U006", name="随量项目", rule=self.dev, contract_amount=D("100000"),
                                     billing_mode="usage", usage_api_url="https://ext/usage", usage_rate=D("0.02"))
        p.usage_api_token = "secret"
        p.save()
        self.assertNotIn("secret", p.usage_api_token_enc)  # 落库是密文
        form = f.ProjectForm({"code": "U006", "name": "随量项目", "rule": self.dev.pk,
                              "contract_amount": "100000", "intermediary_fee": "0", "sign_date": "",
                              "billing_mode": "usage"}, instance=p)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().usage_api_token, "secret")  # 留空表示不修改
        form = f.ProjectForm({"code": "U006", "name": "随量项目", "rule": self.dev.pk,
                              "contract_amount": "100000", "intermediary_fee": "0", "sign_date": "",
                              "billing_mode": "usage", "clear_usage_token": "on"}, instance=p)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().usage_api_token, "")  # 勾选清除


class UsageSyncTest(TestCase):
    """向周边系统拉取应收款：只写计划侧，手工优先，永不覆盖。"""

    def setUp(self):
        self.dev = m.Rule.objects.get(name="软件研发")
        self.project = m.Project.objects.create(
            code="U001", name="随量项目", rule=self.dev, contract_amount=D("1000000"),
            billing_mode="usage", usage_cycle="month", usage_api_url="https://ext.example.com/usage",
            usage_rate=D("0.02"), usage_amount_path="business_amount", usage_sync_enabled=True)

    def _patch_request(self, body='{"business_amount": 1000000}', status=200, error=None):
        """替换底层 HTTP 请求，返回记录调用参数的字典。"""
        calls = {}

        def _request(url, headers):
            calls["url"], calls["headers"] = url, headers
            if error is not None:
                raise usage_sync.SyncError(error)
            return status, body, 12

        patcher = mock.patch.object(usage_sync, "_request", new=_request)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_pull_creates_stage_with_rate(self):
        calls = self._patch_request()
        log = usage_sync.sync_project(self.project, "2026-01")
        stage = m.PaymentStage.objects.get(project=self.project, period_key="2026-01")
        self.assertEqual(log.result, m.UsageSyncLog.Result.OK)
        self.assertEqual(stage.planned_amount, D("20000.00"))  # 100 万 × 2%
        self.assertEqual(stage.planned_date, dt.date(2026, 1, 31))
        self.assertEqual(stage.name, "2026-01")
        self.assertEqual(stage.source, m.PaymentStage.Source.PULL)
        self.assertEqual((stage.business_amount, stage.rate), (D("1000000"), D("0.02")))
        self.assertIn("project_code=U001", calls["url"])
        self.assertIn("period=2026-01", calls["url"])
        self.assertIsNotNone(self.project.usage_last_sync_at)

    def test_pull_updates_same_period(self):
        self._patch_request()
        usage_sync.sync_project(self.project, "2026-01")
        self._patch_request(body='{"business_amount": 500000}')
        usage_sync.sync_project(self.project, "2026-01")
        self.assertEqual(m.PaymentStage.objects.filter(project=self.project).count(), 1)
        self.assertEqual(m.PaymentStage.objects.get(period_key="2026-01").planned_amount, D("10000.00"))

    def test_field_path_mapping(self):
        self.project.usage_amount_path = "data.business_amount"
        self.project.save()
        self._patch_request(body='{"code": 0, "data": {"business_amount": "1000000"}}')
        usage_sync.sync_project(self.project, "2026-01")
        self.assertEqual(m.PaymentStage.objects.get(period_key="2026-01").planned_amount, D("20000.00"))

    def test_auth_headers(self):
        self.project.usage_api_auth = m.Project.UsageAuth.API_KEY
        self.project.usage_api_token = "secret"
        self.project.save()
        calls = self._patch_request()
        usage_sync.sync_project(self.project, "2026-01")
        self.assertEqual(calls["headers"].get("X-API-Key"), "secret")

        self.project.usage_api_auth = m.Project.UsageAuth.BEARER
        self.project.save()
        calls = self._patch_request()
        usage_sync.sync_project(self.project, "2026-02")
        self.assertEqual(calls["headers"].get("Authorization"), "Bearer secret")

    def test_manual_stage_is_never_overwritten(self):
        """手工补录优先：拉取跳过该期间，不改任何数据。"""
        m.PaymentStage.objects.create(project=self.project, seq=1, period_key="2026-01",
                                      planned_amount=D("12345"), source=m.PaymentStage.Source.MANUAL)
        log = usage_sync.sync_project(self.project, "2026-01")
        stage = m.PaymentStage.objects.get(period_key="2026-01")
        self.assertEqual(log.result, m.UsageSyncLog.Result.SKIPPED)
        self.assertEqual((stage.planned_amount, stage.source), (D("12345"), m.PaymentStage.Source.MANUAL))

    def test_received_period_is_skipped(self):
        m.PaymentStage.objects.create(project=self.project, seq=1, period_key="2026-01",
                                      planned_amount=D("100"), received_amount=D("100"),
                                      received_date=dt.date(2026, 2, 1))
        log = usage_sync.sync_project(self.project, "2026-01")
        self.assertEqual(log.result, m.UsageSyncLog.Result.SKIPPED)
        self.assertEqual(m.PaymentStage.objects.get(period_key="2026-01").planned_amount, D("100"))

    def test_settled_quarter_is_skipped(self):
        m.DividendSettlement.objects.create(year=2026, quarter=1, pool=D("0"), expenses=D("0"),
                                            result=D("0"), distributed=D("0"))
        log = usage_sync.sync_project(self.project, "2026-01")
        self.assertEqual(log.result, m.UsageSyncLog.Result.SKIPPED)
        self.assertFalse(m.PaymentStage.objects.exists())

    def test_pull_never_touches_received_or_income(self):
        """拉取只写计划侧：不产生收益流水，不改到账金额。"""
        self._patch_request()
        usage_sync.sync_project(self.project, "2026-01")
        stage = m.PaymentStage.objects.get(period_key="2026-01")
        self.assertFalse(m.AccountEntry.objects.exists())
        self.assertEqual((stage.received_amount, stage.received_date), (D("0"), None))

    def test_failures_are_logged_and_change_nothing(self):
        for kwargs in (
            {"body": "not json"},
            {"body": '{"amount": 1}'},                      # 字段路径取不到
            {"body": '{"business_amount": "abc"}'},         # 不是数字
            {"body": '{"business_amount": -1}'},            # 负数
            {"status": 500, "body": "{}"},                  # 非 2xx
            {"error": "请求失败：超时"},                      # 网络错误
        ):
            self._patch_request(**kwargs)
            log = usage_sync.sync_project(self.project, "2026-01")
            self.assertEqual(log.result, m.UsageSyncLog.Result.ERROR, kwargs)
        self.assertFalse(m.PaymentStage.objects.exists())

    def test_period_must_match_cycle(self):
        self._patch_request()
        log = usage_sync.sync_project(self.project, "2026-Q1")  # 按月项目传季度
        self.assertEqual(log.result, m.UsageSyncLog.Result.ERROR)
        self.assertFalse(m.PaymentStage.objects.exists())

    def test_missing_url_is_reported(self):
        self.project.usage_api_url = ""
        self.project.save()
        log = usage_sync.sync_project(self.project, "2026-01")
        self.assertEqual(log.result, m.UsageSyncLog.Result.ERROR)
        self.assertIn("接口地址", log.message)

    def test_request_uses_timeout_and_get(self):
        """真实走一遍 urllib：只允许 http/https，带超时。"""
        captured = {}

        class _Resp:
            status = 200

            def read(self):
                return b'{"business_amount": 1000000}'

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=None):
            captured["url"], captured["timeout"] = req.full_url, timeout
            return _Resp()

        with mock.patch.object(usage_sync.urllib.request, "urlopen", new=fake_urlopen):
            result = usage_sync.fetch_usage(self.project, "2026-01")
        self.assertEqual(result.amount, D("1000000"))
        self.assertEqual(captured["timeout"], usage_sync.TIMEOUT)

    def test_scheduled_syncs_only_enabled_projects(self):
        other = m.Project.objects.create(code="U002", name="不参与定时", rule=self.dev,
                                         contract_amount=D("100000"), billing_mode="usage",
                                         usage_api_url="https://ext.example.com/usage", usage_rate=D("0.02"))
        self._patch_request()
        logs = usage_sync.sync_enabled_projects(today=dt.date(2026, 3, 15))
        self.assertEqual([lg.project_id for lg in logs], [self.project.pk])
        self.assertEqual(logs[0].period_key, "2026-02")  # 上一自然月
        self.assertFalse(m.PaymentStage.objects.filter(project=other).exists())

    def test_command_scheduled(self):
        self._patch_request()
        out = StringIO()
        call_command("sync_usage", "--scheduled", stdout=out)
        self.assertIn("共处理 1 个项目", out.getvalue())
        self.assertTrue(m.PaymentStage.objects.filter(period_key=svc.previous_period("month")).exists())

    def test_manual_edit_turns_pulled_stage_into_manual(self):
        """人工改过的阶段自动变成手工维护，之后不再被拉取覆盖。"""
        self._patch_request()
        usage_sync.sync_project(self.project, "2026-01")
        stage = m.PaymentStage.objects.get(period_key="2026-01")
        form = f.StageForm({"seq": stage.seq, "name": stage.name, "planned_amount": "999",
                            "planned_date": "", "received_amount": "0", "received_date": "",
                            "period_key": stage.period_key}, instance=stage)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        stage.refresh_from_db()
        self.assertEqual(stage.source, m.PaymentStage.Source.MANUAL)
        log = usage_sync.sync_project(self.project, "2026-01")
        self.assertEqual(log.result, m.UsageSyncLog.Result.SKIPPED)
        self.assertEqual(m.PaymentStage.objects.get(period_key="2026-01").planned_amount, D("999"))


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
                                                usage_cycle="month", contribution_priority_amount=D("50000"),
                                                usage_api_url="https://ext.example.com/usage",
                                                usage_rate=D("0.02"))
        m.ProjectAssignment.objects.create(project=self.project, role=dev.roles.get(name="销售和回款"),
                                           partner=zs)
        m.PaymentStage.objects.create(project=self.project, seq=1, name="2026-01", period_key="2026-01",
                                      source=m.PaymentStage.Source.PULL, planned_amount=D("20000"),
                                      business_amount=D("1000000"), rate=D("0.02"),
                                      received_amount=D("60000"), received_date=dt.date(2026, 2, 1))

    def test_pages_render(self):
        pk = self.project.pk
        for url in (reverse("project_list"), reverse("project_list") + f"?panel=detail&pk={pk}",
                    reverse("project_list") + f"?panel=payment&pk={pk}",
                    reverse("project_list") + f"?panel=edit&pk={pk}", reverse("settings")):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_inbound_api_is_gone(self):
        self.assertEqual(self.client.post("/api/v1/usage/").status_code, 404)
