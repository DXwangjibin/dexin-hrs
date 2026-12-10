"""样例数据：用于测试和给用户核对计算口径。"""
import datetime as dt
from decimal import Decimal as D

from . import services as svc
from .models import AccountEntry, CompanyEntry, FixedExpense, Partner, PaymentStage, Project, ProjectAssignment, ProjectSalary, Rule


def load():
    CompanyEntry.objects.create(date=dt.date(2025, 12, 31), kind="initial", amount=D("10000"), note="初始余额")
    zs = Partner.objects.create(name="张三", identity="GP", share_ratio=D("0.4"), social_base=D("10000"))
    ls = Partner.objects.create(name="李四", identity="GP", share_ratio=D("0.3"))
    ww = Partner.objects.create(name="王五", identity="LP", share_ratio=D("0.3"))
    xz = Partner.objects.create(name="员工小赵", identity="STAFF", receives_dividend=False, social_base=D("6000"))

    dev = Rule.objects.get(name="软件研发")
    ops = Rule.objects.get(name="系统运维")

    p1 = Project.objects.create(code="P001", name="某软件研发项目", rule=dev,
                                contract_amount=D("100000"), intermediary_fee=D("10000"))
    s11 = PaymentStage.objects.create(project=p1, seq=1, name="首付款", planned_amount=D("60000"),
                                      received_amount=D("60000"), received_date=dt.date(2026, 1, 15))
    s12 = PaymentStage.objects.create(project=p1, seq=2, name="验收款", planned_amount=D("40000"),
                                      received_amount=D("40000"), received_date=dt.date(2026, 4, 10))
    ProjectAssignment.objects.create(project=p1, role=dev.roles.get(name="销售和回款"), partner=zs)
    rd = dev.roles.get(name="研发测试和实施")
    ProjectAssignment.objects.create(project=p1, role=rd, partner=ls, percent=D("0.6"))
    ProjectAssignment.objects.create(project=p1, role=rd, partner=xz, percent=D("0.4"))

    p2 = Project.objects.create(code="P002", name="某运维项目", rule=ops, contract_amount=D("50000"))
    s21 = PaymentStage.objects.create(project=p2, seq=1, name="年度运维费", planned_amount=D("50000"),
                                      received_amount=D("50000"), received_date=dt.date(2026, 2, 20))
    ProjectAssignment.objects.create(project=p2, role=ops.roles.get(name="回款"), partner=ww)
    ProjectAssignment.objects.create(project=p2, role=ops.roles.get(name="日常运维"), partner=ls)
    ProjectSalary.objects.create(project=p2, date=dt.date(2026, 2, 1), amount=D("8000"), note="运维人员工资")

    FixedExpense.objects.create(date=dt.date(2026, 3, 31), category="rent", amount=D("5000"), note="Q1 房租等")
    FixedExpense.objects.create(date=dt.date(2026, 6, 30), category="rent", amount=D("8000"), note="Q2 房租等")

    for s in (s11, s21, s12):
        svc.post_stage(s)
    for m in range(1, 7):
        svc.post_monthly_social(2026, m)
    svc.settle_quarter(2026, 1)
    svc.settle_quarter(2026, 2)
    svc.withdraw(zs, dt.date(2026, 1, 31), AccountEntry.Kind.PAY_SALARY, D("20000"), "1 月工资")
    return {"partners": (zs, ls, ww, xz), "projects": (p1, p2)}
