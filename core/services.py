"""分配计算引擎。

口径（待用户确认的假设见 docs/rules.md）：
- 按阶段实际到账金额分配；居间费按到账比例摊到各阶段。
- 阶段基数 = 到账金额 × (项目基数 / 合同额)。
- 股东池 = 阶段基数 × 股东比例，季度汇总扣除固定费用后按持股份额分红；亏损先由公司账户承担。
- 角色金额 = 阶段基数 × 角色比例，按项目分工的角色内占比分给合伙人。
- “含人员工资”角色：先累计扣除项目人员工资，余额再分。
- 社保/公积金超出公司承担基数的部分，按个人承担比例每月从账户扣除（合伙人和非合伙人相同）。
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import Q, Sum

from .models import (
    AccountEntry,
    CompanyEntry,
    DividendSettlement,
    FixedExpense,
    Partner,
    PaymentStage,
    Project,
    ProjectAssignment,
    ProjectSalary,
    SystemSetting,
)

CENT = Decimal("0.01")
ZERO = Decimal("0")


def q2(x: Decimal) -> Decimal:
    return Decimal(x).quantize(CENT, rounding=ROUND_HALF_UP)


def split(amount: Decimal, weights: list[tuple[object, Decimal]]) -> list[tuple[object, Decimal]]:
    """按权重拆分金额，四舍五入误差计入最后一人，保证合计不变。"""
    total_w = sum((w for _, w in weights), ZERO)
    if not weights or total_w == 0:
        return []
    out, used = [], ZERO
    for i, (key, w) in enumerate(weights):
        part = amount - used if i == len(weights) - 1 else q2(amount * w / total_w)
        used += part
        out.append((key, part))
    return out


def quarter_range(year: int, quarter: int) -> tuple[dt.date, dt.date]:
    start = dt.date(year, 3 * quarter - 2, 1)
    end = dt.date(year + 1, 1, 1) if quarter == 4 else dt.date(year, 3 * quarter + 1, 1)
    return start, end - dt.timedelta(days=1)


# ---------------------------------------------------------------- 阶段分配


@dataclass
class RoleShare:
    role: object
    gross: Decimal
    salary_deduct: Decimal
    net: Decimal
    partners: list[tuple[Partner, Decimal]] = field(default_factory=list)


@dataclass
class StageBreakdown:
    stage: PaymentStage
    base: Decimal
    shareholder_pool: Decimal
    roles: list[RoleShare]
    unallocated: Decimal = ZERO  # 无人认领的角色金额，已并入 shareholder_pool


def _role_gross(project: Project, received: Decimal, ratio: Decimal) -> Decimal:
    if project.contract_amount == 0:
        return ZERO
    return q2(received * project.base_amount / project.contract_amount * ratio)


def stage_breakdown(stage: PaymentStage) -> StageBreakdown:
    project = stage.project
    rule = project.rule
    received = stage.received_amount if stage.received_date else ZERO
    base = q2(received * project.base_amount / project.contract_amount) if project.contract_amount else ZERO
    pool = _role_gross(project, received, rule.shareholder_ratio)

    # 本阶段之前（含同日更早序号）已到账的阶段，用于工资的累计扣除
    prior = [
        s
        for s in project.stages.exclude(received_date=None)
        if (s.received_date, s.seq) < (stage.received_date, stage.seq)
    ] if stage.received_date else []

    roles = []
    assignments = list(project.assignments.filter(status=ProjectAssignment.Status.CONFIRMED)
                       .select_related("partner", "role"))
    for role in rule.roles.all().order_by("id"):
        gross = _role_gross(project, received, role.ratio)
        deduct = ZERO
        if role.includes_salary and stage.received_date:
            salaries = ProjectSalary.objects.filter(project=project, date__lte=stage.received_date)
            cum_salary = salaries.aggregate(s=Sum("amount"))["s"] or ZERO
            prev_gross = sum((_role_gross(project, s.received_amount, role.ratio) for s in prior), ZERO)
            prev_net = max(ZERO, prev_gross - cum_salary)
            now_net = max(ZERO, prev_gross + gross - cum_salary)
            deduct = gross - (now_net - prev_net)
        net = gross - deduct
        weights = [(a.partner, a.percent) for a in assignments if a.role_id == role.id]
        roles.append(RoleShare(role, gross, deduct, net, split(net, weights)))
    # 还没人认领（或申请未确认）的角色金额不流失，并入股东池，季度结算时一起分红
    unallocated = sum((rs.net for rs in roles if not rs.partners), ZERO)
    return StageBreakdown(stage, base, pool + unallocated, roles, unallocated)


@transaction.atomic
def post_stage(stage: PaymentStage) -> list[AccountEntry]:
    """把阶段的贡献收益记入合伙人账户。

    只追加不修改：按（合伙人, 角色）比较应记金额与已记金额，差额追加一条流水。
    因此可重复执行；阶段金额或分工更正后再执行一次即自动冲正。
    """
    target = defaultdict(lambda: ZERO)
    if stage.received_date:
        for rs in stage_breakdown(stage).roles:
            for partner, amt in rs.partners:
                target[(partner.id, rs.role.id)] += amt
    posted = defaultdict(lambda: ZERO)
    for e in AccountEntry.objects.filter(stage=stage, kind=AccountEntry.Kind.CONTRIBUTION):
        posted[(e.partner_id, e.role_id)] += e.amount
    entries = []
    for key in sorted(set(target) | set(posted)):
        diff = target[key] - posted[key]
        if diff:
            partner_id, role_id = key
            entries.append(AccountEntry.objects.create(
                partner_id=partner_id, role_id=role_id, stage=stage,
                date=stage.received_date or dt.date.today(),
                kind=AccountEntry.Kind.CONTRIBUTION, amount=diff,
                note=f"{stage}" + ("" if not posted[key] else " 更正差额"),
            ))
    return entries


# ---------------------------------------------------------------- 季度分红


def quarter_pool(year: int, quarter: int) -> Decimal:
    start, end = quarter_range(year, quarter)
    stages = PaymentStage.objects.filter(received_date__range=(start, end)).select_related("project__rule")
    return sum((stage_breakdown(s).shareholder_pool for s in stages), ZERO)


def quarter_expenses(year: int, quarter: int) -> Decimal:
    start, end = quarter_range(year, quarter)
    return q2(FixedExpense.objects.filter(date__range=(start, end)).aggregate(s=Sum("amount"))["s"] or ZERO)


def _dividend_partners():
    return list(
        Partner.objects.filter(active=True, receives_dividend=True, share_ratio__gt=0)
        .exclude(identity=Partner.Identity.STAFF)
        .order_by("id")
    )


def company_balance(until: dt.date | None = None) -> Decimal:
    qs = CompanyEntry.objects.all()
    if until:
        qs = qs.filter(date__lte=until)
    return q2(qs.aggregate(s=Sum("amount"))["s"] or ZERO)


@transaction.atomic
def settle_quarter(year: int, quarter: int) -> DividendSettlement:
    """季度分红结算。

    季度结余 = 股东池 - 固定费用。
    - 结余为正：按系统参数“留存比例”留存到公司账户（默认 0），其余按持股份额分红。
    - 结余为负：先由公司账户余额承担；公司余额不够时，差额按持股份额记为合伙人负数分红。
      即只要公司账户不出现负数，就不从合伙人账户扣。
    """
    if DividendSettlement.objects.filter(year=year, quarter=quarter, reversed=False).exists():
        raise ValueError(f"{year}Q{quarter} 已结算，如需重算请先冲正")
    _, end = quarter_range(year, quarter)
    pool, expenses = quarter_pool(year, quarter), quarter_expenses(year, quarter)
    result = pool - expenses
    retained = covered = ZERO
    if result > 0:
        retained = q2(result * SystemSetting.get().retain_ratio)
    elif result < 0:
        covered = min(-result, max(ZERO, company_balance(end)))
    distributed = result - retained + covered
    st = DividendSettlement.objects.create(
        year=year, quarter=quarter, pool=pool, expenses=expenses, result=result,
        retained=retained, company_covered=covered, distributed=distributed,
    )
    if retained:
        CompanyEntry.objects.create(date=end, kind=CompanyEntry.Kind.RETAIN, amount=retained,
                                    settlement=st, note=f"{st} 留存")
    if covered:
        CompanyEntry.objects.create(date=end, kind=CompanyEntry.Kind.LOSS, amount=-covered,
                                    settlement=st, note=f"{st} 承担亏损")
    if distributed:
        for partner, amt in split(distributed, [(p, p.share_ratio) for p in _dividend_partners()]):
            AccountEntry.objects.create(
                partner=partner, date=end, kind=AccountEntry.Kind.DIVIDEND, amount=amt,
                settlement=st, note=f"{st} 分红" + ("（公司余额不足，分摊亏损）" if amt < 0 else ""),
            )
    return st


@transaction.atomic
def reverse_settlement(st: DividendSettlement, date: dt.date | None = None) -> None:
    """冲正季度分红：合伙人和公司账户都追加反向流水，标记已冲正，之后可重新结算。"""
    if st.reversed:
        raise ValueError("已冲正")
    date = date or dt.date.today()
    for e in list(st.accountentry_set.all()):
        AccountEntry.objects.create(partner=e.partner, date=date, kind=e.kind, amount=-e.amount,
                                    settlement=st, note=f"{st} 分红冲正")
    for e in list(st.companyentry_set.all()):
        CompanyEntry.objects.create(date=date, kind=CompanyEntry.Kind.ADJUST, amount=-e.amount,
                                    settlement=st, note=f"{st} 冲正")
    st.reversed = True
    st.save(update_fields=["reversed"])


# ---------------------------------------------------------------- 社保公积金


def social_self_cost(partner: Partner) -> Decimal:
    """实际基数超过公司标准基数时，超额部分个人承担的月金额（合伙人、非合伙人同一规则）。"""
    if not partner.insured:
        return ZERO
    cfg, base = SystemSetting.get(), partner.company_base
    social = max(ZERO, (partner.social_base or base) - base) * cfg.social_self_rate
    fund = max(ZERO, (partner.fund_base or base) - base) * cfg.fund_self_rate
    return q2(social + fund)


def company_social_cost(person: Partner) -> tuple[Decimal, Decimal]:
    """公司为某人列支的月社保费、公积金（按公司标准基数）。"""
    if not person.insured:
        return ZERO, ZERO
    base = person.company_base
    cfg = SystemSetting.get()
    return q2(base * cfg.social_company_rate), q2(base * cfg.fund_company_rate)


def quarter_settled(date: dt.date) -> bool:
    return DividendSettlement.objects.filter(year=date.year, quarter=(date.month - 1) // 3 + 1, reversed=False).exists()


@transaction.atomic
def post_monthly_social(year: int, month: int) -> list[AccountEntry]:
    """月度社保公积金处理（可重复执行）：

    1. 按在册参保人头自动生成公司列支的社保费、公积金两条固定费用（所在季度已结算则不再改动）。
    2. 合伙人超额自担部分从个人账户扣除，只追加差额。两者口径分开，不重复。
    """
    date = dt.date(year, month, 1)
    people = list(Partner.objects.filter(active=True))
    if not quarter_settled(date):
        FixedExpense.objects.filter(date=date, auto=True).delete()
        social = sum((company_social_cost(p)[0] for p in people), ZERO)
        fund = sum((company_social_cost(p)[1] for p in people), ZERO)
        n = sum(1 for p in people if p.insured)
        for label, amt in (("社保费", social), ("公积金", fund)):
            if amt:
                FixedExpense.objects.create(
                    date=date, category=FixedExpense.Category.SOCIAL, amount=amt, auto=True,
                    note=f"{year}-{month:02d} 公司列支{label}（{n} 人，自动生成）",
                )
    out = []
    for p in people:
        target = -social_self_cost(p)
        posted = AccountEntry.objects.filter(
            partner=p, kind=AccountEntry.Kind.SOCIAL_DEDUCT, date=date
        ).aggregate(s=Sum("amount"))["s"] or ZERO
        if target != posted:
            out.append(AccountEntry.objects.create(
                partner=p, date=date, kind=AccountEntry.Kind.SOCIAL_DEDUCT, amount=target - posted,
                note=f"{year}-{month:02d} 社保公积金超额个人承担" + (" 更正差额" if posted else ""),
            ))
    return out


# ---------------------------------------------------------------- 账户与报表


def withdraw(partner: Partner, date: dt.date, kind: str, amount: Decimal, note: str = "") -> AccountEntry:
    """录入实际支出（工资/退出资款/报销/分红），金额填正数，记为出账。"""
    if kind not in AccountEntry.WITHDRAW_KINDS:
        raise ValueError("不是提取类型")
    return AccountEntry.objects.create(partner=partner, date=date, kind=kind, amount=-abs(amount), note=note)


def balance(partner: Partner, until: dt.date | None = None) -> Decimal:
    qs = partner.entries.all()
    if until:
        qs = qs.filter(date__lte=until)
    return q2(qs.aggregate(s=Sum("amount"))["s"] or ZERO)


def project_report(project: Project) -> dict:
    """项目维度：各阶段回款、股东池、各人贡献收益和分红收益参考（股东池按持股折算，未扣固定费用）。

    expected_* 为按合同额全部回款计算的预期分配（不扣人员工资），实际按阶段到账计算。
    """
    partners = list(Partner.objects.filter(active=True).order_by("id"))
    div_partners = _dividend_partners()
    expected = defaultdict(lambda: {"expected_contribution": ZERO, "expected_dividend": ZERO})
    base = project.base_amount
    expected_pool = q2(base * project.rule.shareholder_ratio)
    for role in project.rule.roles.all():
        weights = [(a.partner, a.percent) for a in project.assignments.filter(
            role=role, status=ProjectAssignment.Status.CONFIRMED).select_related("partner")]
        parts = split(q2(base * role.ratio), weights)
        for p, amt in parts:
            expected[p.id]["expected_contribution"] += amt
        if not parts:  # 无人认领的角色金额并入股东池
            expected_pool += q2(base * role.ratio)
    for p, amt in split(expected_pool, [(p, p.share_ratio) for p in div_partners]):
        expected[p.id]["expected_dividend"] += amt
    rows = []
    totals = defaultdict(lambda: {"contribution": ZERO, "dividend_est": ZERO})
    for stage in project.stages.all():
        bd = stage_breakdown(stage)
        contrib = defaultdict(lambda: ZERO)
        for rs in bd.roles:
            for p, amt in rs.partners:
                contrib[p.id] += amt
        est = dict((p.id, a) for p, a in split(bd.shareholder_pool, [(p, p.share_ratio) for p in div_partners]))
        for p in partners:
            totals[p.id]["contribution"] += contrib[p.id]
            totals[p.id]["dividend_est"] += est.get(p.id, ZERO)
        rows.append({"stage": stage, "breakdown": bd, "contribution": dict(contrib), "dividend_est": est})
    per_partner = [
        {"partner": p, **totals[p.id], "total": totals[p.id]["contribution"] + totals[p.id]["dividend_est"],
         **expected[p.id]}
        for p in partners
    ]
    return {"project": project, "stages": rows, "partners": per_partner}


def partner_report(partner: Partner, start: dt.date, end: dt.date) -> dict:
    """合伙人维度：期间内各项目贡献收益、分红收益、扣款、提取、期末余额。"""
    qs = partner.entries.filter(date__range=(start, end)).select_related("stage__project")
    by_project = defaultdict(lambda: ZERO)
    sums = defaultdict(lambda: ZERO)
    for e in qs:
        sums[e.kind] += e.amount
        if e.kind == AccountEntry.Kind.CONTRIBUTION:
            by_project[e.stage.project] += e.amount
    contribution = sums[AccountEntry.Kind.CONTRIBUTION]
    dividend = sums[AccountEntry.Kind.DIVIDEND]
    return {
        "partner": partner,
        "opening": balance(partner, start - dt.timedelta(days=1)),
        "by_project": dict(by_project),
        "contribution": contribution,
        "dividend": dividend,
        "income_total": contribution + dividend,
        "social_deduct": sums[AccountEntry.Kind.SOCIAL_DEDUCT],
        "withdrawals": {k: sums[k] for k in AccountEntry.WITHDRAW_KINDS},
        "closing": balance(partner, end),
    }


# ---------------------------------------------------------------- 结算预览与汇总报表


def preview_quarter(year: int, quarter: int) -> dict:
    """结算前预览，不写数据。已结算的季度返回结算记录。"""
    st = DividendSettlement.objects.filter(year=year, quarter=quarter, reversed=False).first()
    if st:
        shares = [(e.partner, e.amount) for e in st.accountentry_set.select_related("partner").order_by("partner_id")]
        return {"year": year, "quarter": quarter, "pool": st.pool, "expenses": st.expenses, "result": st.result,
                "retained": st.retained, "company_covered": st.company_covered, "distributed": st.distributed,
                "shares": shares, "company_before": company_balance(quarter_range(year, quarter)[1])
                + st.company_covered - st.retained}
    _, end = quarter_range(year, quarter)
    pool, expenses = quarter_pool(year, quarter), quarter_expenses(year, quarter)
    result = pool - expenses
    retained = covered = ZERO
    if result > 0:
        retained = q2(result * SystemSetting.get().retain_ratio)
    elif result < 0:
        covered = min(-result, max(ZERO, company_balance(end)))
    distributed = result - retained + covered
    shares = split(distributed, [(p, p.share_ratio) for p in _dividend_partners()]) if distributed else []
    return {"year": year, "quarter": quarter, "pool": pool, "expenses": expenses, "result": result,
            "retained": retained, "company_covered": covered, "distributed": distributed, "shares": shares,
            "company_before": company_balance(end)}


def projects_summary() -> dict:
    """项目维度汇总：每个项目 × 每人（贡献收益、分红收益参考）。

    每个项目行还带 stages（分阶段明细）：每阶段同样按人给出贡献收益、分红收益参考和合计，
    供报表切换「项目整体 / 分阶段」视图；未到账阶段金额为 0。
    """
    people = list(Partner.objects.filter(active=True).order_by("id"))
    rows = []
    for project in Project.objects.select_related("rule").order_by("code"):
        rep = project_report(project)
        received = sum((s["stage"].received_amount for s in rep["stages"] if s["stage"].received_date), ZERO)
        cells = {r["partner"].id: r for r in rep["partners"]}
        stage_rows = []
        for s in rep["stages"]:
            stage_cells = [
                {"contribution": s["contribution"].get(p.id, ZERO),
                 "dividend_est": s["dividend_est"].get(p.id, ZERO),
                 "total": s["contribution"].get(p.id, ZERO) + s["dividend_est"].get(p.id, ZERO)}
                for p in people
            ]
            stage_rows.append({
                "stage": s["stage"], "breakdown": s["breakdown"], "cells": stage_cells,
                "contribution": sum((c["contribution"] for c in stage_cells), ZERO),
                "dividend_est": sum((c["dividend_est"] for c in stage_cells), ZERO),
            })
        rows.append({"project": project, "received": received, "cells": [cells[p.id] for p in people],
                     "contribution": sum((c["contribution"] for c in cells.values()), ZERO),
                     "dividend_est": sum((c["dividend_est"] for c in cells.values()), ZERO),
                     "planned_total": sum((s["stage"].planned_amount for s in stage_rows), ZERO),
                     "base_total": sum((s["breakdown"].base for s in stage_rows), ZERO),
                     "pool_total": sum((s["breakdown"].shareholder_pool for s in stage_rows), ZERO),
                     "stages": stage_rows})
    return {"people": people, "rows": rows}


def people_summary() -> dict:
    """人员维度汇总：项目收益报表的转置——每人一行的各项目贡献收益、分红收益参考和合计。

    与 projects_summary 是同一组数据，只是把「行=项目、列=人」翻成「行=人、列=项目」；
    不分阶段（列已经按项目展开，再拆阶段会列太多）。
    """
    data = projects_summary()
    people, projects = data["people"], [r["project"] for r in data["rows"]]
    rows = []
    for i, p in enumerate(people):
        cells = [r["cells"][i] for r in data["rows"]]
        contribution = sum((c["contribution"] for c in cells), ZERO)
        dividend_est = sum((c["dividend_est"] for c in cells), ZERO)
        rows.append({"partner": p, "cells": cells, "contribution": contribution,
                     "dividend_est": dividend_est, "total": contribution + dividend_est})
    return {"projects": projects, "rows": rows}


def partners_summary(start: dt.date, end: dt.date) -> dict:
    """合伙人维度汇总：每人（各项目贡献收益、分红收益、扣款、提取、余额）。"""
    people = list(Partner.objects.order_by("-active", "id"))
    reports = [partner_report(p, start, end) for p in people]
    projects = sorted({prj for r in reports for prj in r["by_project"]}, key=lambda x: x.code)
    for r in reports:
        r["project_cells"] = [r["by_project"].get(prj, ZERO) for prj in projects]
        r["withdraw_total"] = sum(r["withdrawals"].values(), ZERO)
    return {"start": start, "end": end, "projects": projects, "rows": reports}


def ledger(partner: Partner, start: dt.date | None = None, end: dt.date | None = None) -> dict:
    """账户流水（带滚动余额）。"""
    opening = balance(partner, start - dt.timedelta(days=1)) if start else ZERO
    qs = partner.entries.select_related("stage__project", "role").order_by("date", "id")
    if start:
        qs = qs.filter(date__gte=start)
    if end:
        qs = qs.filter(date__lte=end)
    run, rows = opening, []
    in_total = out_total = ZERO
    for e in qs:
        run += e.amount
        rows.append({"entry": e, "balance": run})
        if e.amount > 0:
            in_total += e.amount
        else:
            out_total -= e.amount
    return {"opening": opening, "rows": rows, "closing": run, "in_total": in_total, "out_total": out_total}


# ---------------------------------------------------------------- 个人主页：收益趋势与全员占比

INCOME_KINDS = (AccountEntry.Kind.CONTRIBUTION, AccountEntry.Kind.DIVIDEND)


def _month_add(year: int, month: int, delta: int) -> tuple[int, int]:
    n = year * 12 + month - 1 + delta
    return n // 12, n % 12 + 1


def income_ranking(start: dt.date | None = None, end: dt.date | None = None) -> dict:
    """全员收益排行：期间内已入账的贡献收益 + 分红收益（与账户流水口径一致，不含提取和扣款）。

    在职人员全部列出；离职人员期间内有收益才列出。share 为占全员收益合计的比例。
    """
    qs = AccountEntry.objects.filter(kind__in=INCOME_KINDS)
    if start:
        qs = qs.filter(date__gte=start)
    if end:
        qs = qs.filter(date__lte=end)
    sums = defaultdict(lambda: {AccountEntry.Kind.CONTRIBUTION: ZERO, AccountEntry.Kind.DIVIDEND: ZERO})
    for pid, kind, s in qs.values_list("partner_id", "kind").annotate(s=Sum("amount")).values_list(
            "partner_id", "kind", "s"):
        sums[pid][kind] = s or ZERO
    people = Partner.objects.filter(Q(active=True) | Q(id__in=list(sums))).order_by("id")
    rows = []
    for p in people:
        c, d = sums[p.id][AccountEntry.Kind.CONTRIBUTION], sums[p.id][AccountEntry.Kind.DIVIDEND]
        rows.append({"partner": p, "contribution": c, "dividend": d, "total": c + d})
    rows.sort(key=lambda r: (-r["total"], r["partner"].id))
    total = sum((r["total"] for r in rows), ZERO)
    contribution = sum((r["contribution"] for r in rows), ZERO)
    dividend = sum((r["dividend"] for r in rows), ZERO)
    top = max([r["total"] for r in rows] + [ZERO])
    for i, r in enumerate(rows):
        r["rank"] = i + 1
        if i and r["total"] == rows[i - 1]["total"]:
            r["rank"] = rows[i - 1]["rank"]  # 并列名次
        r["share"] = (r["total"] / total) if total > 0 else ZERO
        r["bar"] = int(max(r["total"], ZERO) * 100 / top) if top > 0 else 0
    return {"rows": rows, "total": total, "contribution": contribution, "dividend": dividend,
            "average": q2(total / len(rows)) if rows else ZERO}


def my_position(ranking: dict, partner: Partner) -> dict | None:
    """本人在排行中的位置：名次、占比、与前一名的差距、贡献/分红各自占比。"""
    rows = ranking["rows"]
    idx = next((i for i, r in enumerate(rows) if r["partner"].id == partner.id), None)
    if idx is None:
        return None
    me = rows[idx]
    ahead = next((r for r in reversed(rows[:idx]) if r["total"] > me["total"]), None)
    behind = rows[idx + 1] if idx + 1 < len(rows) else None

    def part(mine, all_):
        return (mine / all_) if all_ > 0 and mine > 0 else ZERO

    return {
        **me, "count": len(rows),
        "gap_ahead": (ahead["total"] - me["total"]) if ahead else None,
        "lead": (me["total"] - behind["total"]) if (behind and idx == 0) else None,
        "contribution_share": part(me["contribution"], ranking["contribution"]),
        "dividend_share": part(me["dividend"], ranking["dividend"]),
        "vs_average": me["total"] - ranking["average"],
    }


def monthly_income(partner: Partner | None, months: int = 12, end: dt.date | None = None) -> list[dict]:
    """最近 N 个月每月入账收益（贡献、分红）。partner=None 时返回全员人均（在职人数）。"""
    end = end or dt.date.today()
    y0, m0 = _month_add(end.year, end.month, -(months - 1))
    start = dt.date(y0, m0, 1)
    ny, nm = _month_add(end.year, end.month, 1)
    month_end = dt.date(ny, nm, 1) - dt.timedelta(days=1)  # 含当月月底前入账（如季末分红）
    qs = AccountEntry.objects.filter(kind__in=INCOME_KINDS, date__gte=start, date__lte=month_end)
    if partner is not None:
        qs = qs.filter(partner=partner)
    buckets = defaultdict(lambda: {AccountEntry.Kind.CONTRIBUTION: ZERO, AccountEntry.Kind.DIVIDEND: ZERO})
    for e in qs.only("date", "kind", "amount"):
        buckets[(e.date.year, e.date.month)][e.kind] += e.amount
    if partner is not None:
        n = 1
    else:  # 与排行口径一致：在职人员 + 期间内有收益的离职人员
        n = max(1, Partner.objects.filter(Q(active=True) | Q(id__in=qs.values("partner_id"))).distinct().count())
    out = []
    for i in range(months):
        y, mth = _month_add(y0, m0, i)
        b = buckets[(y, mth)]
        c, d = q2(b[AccountEntry.Kind.CONTRIBUTION] / n), q2(b[AccountEntry.Kind.DIVIDEND] / n)
        out.append({"year": y, "month": mth, "label": f"{mth}月", "contribution": c, "dividend": d, "total": c + d})
    return out
