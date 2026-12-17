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
import re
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
ONE = Decimal("1")

# 随量计量项目的期间格式：按月 YYYY-MM，按季 YYYY-Qn
MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
QUARTER_RE = re.compile(r"^(\d{4})-Q([1-4])$")


def q2(x: Decimal) -> Decimal:
    return Decimal(x).quantize(CENT, rounding=ROUND_HALF_UP)


def period_pattern(cycle: str):
    """计量周期对应的期间正则。"""
    return MONTH_RE if cycle == Project.UsageCycle.MONTH else QUARTER_RE


def period_end(period: str) -> dt.date:
    """期间最后一天（按月取月末，按季取季末，Q4 跨年由 quarter_range 处理）。"""
    year = int(period[:4])
    if MONTH_RE.match(period):
        month = int(period[5:7])
        ny, nm = (year + 1, 1) if month == 12 else (year, month + 1)
        return dt.date(ny, nm, 1) - dt.timedelta(days=1)
    return quarter_range(year, int(period[-1]))[1]


def previous_period(cycle: str, today: dt.date | None = None) -> str:
    """上一个完整期间：按月取上一自然月，按季取上一季度。"""
    today = today or dt.date.today()
    if cycle == Project.UsageCycle.MONTH:
        d = today.replace(day=1) - dt.timedelta(days=1)
        return f"{d.year}-{d.month:02d}"
    quarter = (today.month - 1) // 3 + 1
    year, quarter = (today.year - 1, 4) if quarter == 1 else (today.year, quarter - 1)
    return f"{year}-Q{quarter}"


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
    priority: Decimal = ZERO  # 其中来自“优先贡献分配额度”内的金额（不扣人员工资）


@dataclass
class StageBreakdown:
    stage: PaymentStage
    base: Decimal
    shareholder_pool: Decimal
    roles: list[RoleShare]
    unallocated: Decimal = ZERO  # 无人认领的角色金额（额度外部分），已并入 shareholder_pool
    within_base: Decimal = ZERO  # 分配基数中落在优先贡献分配额度内的部分
    beyond_base: Decimal = ZERO  # 分配基数中超出额度、按比例机制分配的部分
    pending_claim: Decimal = ZERO  # 额度内无人认领、暂挂待认领的金额（不进股东池）


def _role_gross(project: Project, received: Decimal, ratio: Decimal) -> Decimal:
    return q2(received * _base_factor(project) * ratio)


def _base_factor(project: Project) -> Decimal:
    """到账金额折算分配基数的系数（摊居间费用）。

    随量计量项目没有合同额和居间费，到账金额本身就是分配基数（系数 1）；
    固定合同项目按（合同额 - 居间费）/ 合同额折算，合同额为 0 时不折算。
    """
    if project.billing_mode == Project.BillingMode.USAGE:
        return ONE
    return (project.base_amount / project.contract_amount) if project.contract_amount else ZERO


def _cap_within_base(project: Project, cap: Decimal) -> Decimal:
    """优先贡献分配额度内部分的分配基数：固定合同额度不超过合同额，随量没有合同额直接用额度。"""
    if cap <= ZERO:
        return ZERO
    limit = cap if project.billing_mode == Project.BillingMode.USAGE else min(project.contract_amount, cap)
    return q2(limit * _base_factor(project))


def _cap_allocations(project: Project, stages: list[PaymentStage]) -> dict:
    """按到账顺序给每个已到账阶段分配（额度内, 额度外）金额。

    优先贡献分配额度按项目累计回款先到先得：前面阶段用掉的额度不再重复享受。
    额度为 0（默认）时全部算额度外，与原有比例机制完全一致。
    """
    cap = project.contribution_priority_amount or ZERO
    out, used = {}, ZERO
    for s in stages:
        received = s.received_amount if s.received_date else ZERO
        within = min(received, max(ZERO, cap - used)) if cap > ZERO else ZERO
        used += within
        out[s.pk] = (within, received - within)
    return out


def stage_breakdown(stage: PaymentStage) -> StageBreakdown:
    project = stage.project
    rule = project.rule
    received = stage.received_amount if stage.received_date else ZERO
    factor = _base_factor(project)
    base = q2(received * factor)

    # 已到账阶段按（到账日期, 序号）排序：额度累计与工资累计都按这个顺序
    ordered = list(project.stages.exclude(received_date=None).order_by("received_date", "seq"))
    prior = [s for s in ordered if (s.received_date, s.seq) < (stage.received_date, stage.seq)] if stage.received_date else []
    alloc = _cap_allocations(project, ordered)
    within, beyond = alloc.get(stage.pk, (ZERO, received))

    within_base = q2(within * factor)
    beyond_base = q2(beyond * factor)
    # 额度内回款全部归贡献收益，股东池只按额度外部分计算
    pool = _role_gross(project, beyond, rule.shareholder_ratio)

    roles = []
    role_list = list(rule.roles.all().order_by("id"))
    # 额度内按角色比例归一化拆分：角色比例合计不足 1 时也能把额度内金额分满
    within_parts = dict((r.id, amt) for r, amt in split(within_base, [(r, r.ratio) for r in role_list]))
    within_unassigned = within_base - sum(within_parts.values(), ZERO)  # 角色比例合计为 0 时无处可去
    assignments = list(project.assignments.filter(status=ProjectAssignment.Status.CONFIRMED)
                       .select_related("partner", "role"))
    for role in role_list:
        priority = within_parts.get(role.id, ZERO)
        gross = _role_gross(project, beyond, role.ratio)
        deduct = ZERO
        if role.includes_salary and stage.received_date:
            # 额度内不扣人员工资：累计扣除只按各阶段“额度外”部分计算
            salaries = ProjectSalary.objects.filter(project=project, date__lte=stage.received_date)
            cum_salary = salaries.aggregate(s=Sum("amount"))["s"] or ZERO
            prev_gross = sum(
                (_role_gross(project, alloc.get(s.pk, (ZERO, s.received_amount))[1], role.ratio) for s in prior), ZERO
            )
            prev_net = max(ZERO, prev_gross - cum_salary)
            now_net = max(ZERO, prev_gross + gross - cum_salary)
            deduct = gross - (now_net - prev_net)
        net = priority + gross - deduct
        weights = [(a.partner, a.percent) for a in assignments if a.role_id == role.id]
        roles.append(RoleShare(role, priority + gross, deduct, net, split(net, weights), priority))
    # 还没人认领（或申请未确认）的角色金额不流失：
    # 额度外部分并入股东池，季度结算时一起分红；额度内部分暂挂，认领确认后重算补记
    unallocated = sum((rs.net - rs.priority for rs in roles if not rs.partners), ZERO)
    pending_claim = within_unassigned + sum((rs.priority for rs in roles if not rs.partners), ZERO)
    return StageBreakdown(stage, base, pool + unallocated, roles, unallocated,
                          within_base=within_base, beyond_base=beyond_base, pending_claim=pending_claim)


@transaction.atomic
def repost_project(project: Project) -> list[AccountEntry]:
    """重算项目所有阶段的贡献收益（只追加差额）。

    额度累计和工资累计都依赖阶段先后，改额度、改阶段或改分工后需要整体重算。
    未到账阶段也要过一遍：把到账清零的阶段冲回原有流水。
    """
    stages = sorted(project.stages.all(), key=lambda s: (s.received_date or dt.date.min, s.seq))
    entries = []
    for stage in stages:
        entries += post_stage(stage)
    return entries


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
    """本季固定费用合计：只统计已落库数据（手工录入的费用 + 已做月度计提的社保公积金）。

    未做月度计提的月份不计入（计提在「固定费用」页按月执行后才生成费用），
    与结算确认（settle_quarter）取数口径完全一致，预览即所得。
    """
    start, end = quarter_range(year, quarter)
    return q2(FixedExpense.objects.filter(date__range=(start, end)).aggregate(s=Sum("amount"))["s"] or ZERO)


def _dividend_partners():
    return list(
        Partner.objects.filter(active=True, receives_dividend=True, share_ratio__gt=0)
        .exclude(identity=Partner.Identity.STAFF)
        .order_by("id")
    )


def company_balance(until: dt.date | None = None) -> Decimal:
    """公司账户净额（与「公司账户」页的全口径资金流水一致）：

    = 项目回款（全额入账）− 贡献分配（发给个人的贡献收益）− 固定费用 − 股东分红
      + 公司手工/结算流水（初始余额、调整、弥补、留存）。

    口径（用户 2026-12-18 裁定）：股东工资/提取来自个人贡献所得，不是公司账户支出；
    分红与固定费用是公司账户支出。余额为负即“前期亏损”（垫付未收回），分红时优先弥补。
    """
    stage_qs = PaymentStage.objects.exclude(received_date=None)
    contrib_qs = AccountEntry.objects.filter(kind=AccountEntry.Kind.CONTRIBUTION)
    divid_qs = AccountEntry.objects.filter(kind=AccountEntry.Kind.DIVIDEND)
    fixed_qs = FixedExpense.objects.all()
    if until:
        stage_qs = stage_qs.filter(received_date__lte=until)
        contrib_qs = contrib_qs.filter(date__lte=until)
        divid_qs = divid_qs.filter(date__lte=until)
        fixed_qs = fixed_qs.filter(date__lte=until)
    receipts = stage_qs.aggregate(s=Sum("received_amount"))["s"] or ZERO
    contributed = contrib_qs.aggregate(s=Sum("amount"))["s"] or ZERO
    dividends = divid_qs.aggregate(s=Sum("amount"))["s"] or ZERO
    fixed = fixed_qs.aggregate(s=Sum("amount"))["s"] or ZERO
    # 已冲正结算的流水（原流水 + 反向流水）整体不计：否则冲正后重新结算时对不上
    qs = CompanyEntry.objects.exclude(settlement__reversed=True)
    if until:
        # 结算产生的弥补/留存流水不论日期都计入：先结算后面的季度、再补结算前面的季度时，
        # 公司余额已被后面的季度用掉，不能重复计算。
        qs = qs.filter(Q(date__lte=until) | Q(settlement__isnull=False))
    manual = qs.aggregate(s=Sum("amount"))["s"] or ZERO
    return q2(receipts - contributed - fixed - dividends + manual)


def prior_deficit(end: dt.date) -> Decimal:
    """前期亏损：截至某时点公司账户负余额（垫付/亏损未收回部分）。

    用户口径（2026-12-18）：分红 = 当期收入 − 当期支出 − 前期亏损；
    前期亏损就是公司账户余额小于零的部分，分红前先弥补。
    注意：结算某季时应传「上季末」日期——当季的收入/支出属于当期损益，
    不能既进当期结余又算进前期亏损（否则重复扣减）。
    """
    return max(ZERO, -company_balance(end))


@transaction.atomic
def settle_quarter(year: int, quarter: int, retained: Decimal | None = None) -> DividendSettlement:
    """季度分红结算（股东分红）。

    分红金额 = 当期收入（股东池）− 当期支出（固定费用）− 前期亏损（如有）。
    - 前期亏损 = 公司账户负余额（如 -30000 的垫付），当期结余先弥补、剩余才分红；
      弥补金额记公司账户入账（余额回升），记在结算记录的 company_covered 上。
    - 结余为正：弥补前期亏损后，留存公司（GP 录入的保留金额；未录入时按系统参数
      “留存比例”），其余按持股份额分红。
    - 结余为负（含弥补前亏损仍为负）：本期不分红，也不让股东分摊负数——
      实际垫付的亏损体现在公司账户余额上，由以后季度收入优先弥补。
    """
    # 结算的全局互斥点：MySQL 不支持带条件的唯一索引（models.py 的 uniq_active_settlement
    # 只在 SQLite 生效），而结算要先算快照再写多张流水，两个人同时点会各算一遍、重复分红。
    # 锁系统参数这一唯一行即可串行化；SQLite 无行锁，select_for_update 会被自动忽略。
    SystemSetting.get()
    SystemSetting.objects.select_for_update().get(pk=1)
    if DividendSettlement.objects.filter(year=year, quarter=quarter, reversed=False).exists():
        raise ValueError(f"{year}Q{quarter} 已结算，如需重算请先冲正")
    start, end = quarter_range(year, quarter)
    pool, expenses = quarter_pool(year, quarter), quarter_expenses(year, quarter)
    result = pool - expenses
    # 前期亏损按上季末的公司账户余额计：当季回款/贡献分配/固定费用属于当期损益，
    # 已包含在 result 里，不能再进前期亏损（否则重复扣减）
    recovery = min(result, prior_deficit(start - dt.timedelta(days=1))) if result > 0 else ZERO
    distributable = result - recovery
    manual_retained = q2(retained) if retained is not None else None
    retained = distributed = ZERO
    if distributable > 0:
        retained = (q2(min(max(manual_retained, ZERO), distributable)) if manual_retained is not None
                    else q2(distributable * SystemSetting.get().retain_ratio))
        distributed = distributable - retained
    st = DividendSettlement.objects.create(
        year=year, quarter=quarter, pool=pool, expenses=expenses, result=result,
        retained=retained, company_covered=recovery, distributed=distributed,
    )
    # 弥补前期亏损与留存不写公司流水：全口径公司账户余额里，回款流入已天然弥补亏损、
    # 未分配部分天然留存（见 company_balance），再记一遍会重复计算。
    if distributed:
        for partner, amt in split(distributed, [(p, p.share_ratio) for p in _dividend_partners()]):
            AccountEntry.objects.create(
                partner=partner, date=end, kind=AccountEntry.Kind.DIVIDEND, amount=amt,
                settlement=st, note=f"{st} 分红",
            )
    return st


@transaction.atomic
def reverse_settlement(st: DividendSettlement, date: dt.date | None = None) -> None:
    """冲正季度分红：合伙人和公司账户都追加反向流水，标记已冲正，之后可重新结算。

    反向流水默认记在该季度最后一天（与原流水同日），这样该季度的对账表、年度报表里
    原分红与冲正相互抵消，不会在冲正当月留下一笔不属于当月的负分红。
    """
    if st.reversed:
        raise ValueError("已冲正")
    date = date or quarter_range(st.year, st.quarter)[1]
    # 条件更新做一次原子占位：并发点两次“冲正”时只有第一个请求能把 reversed 从 False 改成
    # True，另一个在这里拿不到行数，就不会再写一遍反向流水（MySQL 与 SQLite 行为一致）。
    if not DividendSettlement.objects.filter(pk=st.pk, reversed=False).update(reversed=True):
        raise ValueError("已冲正")
    st.reversed = True
    for e in list(st.accountentry_set.all()):
        AccountEntry.objects.create(partner=e.partner, date=date, kind=e.kind, amount=-e.amount,
                                    settlement=st, note=f"{st} 分红冲正")
    for e in list(st.companyentry_set.all()):
        CompanyEntry.objects.create(date=date, kind=CompanyEntry.Kind.ADJUST, amount=-e.amount,
                                    settlement=st, note=f"{st} 冲正")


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


def monthly_social_amounts() -> tuple[Decimal, Decimal, int]:
    """按在册参保人员，公司每月应列支的社保费、公积金及参保人数。"""
    people = list(Partner.objects.filter(active=True))
    social = sum((company_social_cost(p)[0] for p in people), ZERO)
    fund = sum((company_social_cost(p)[1] for p in people), ZERO)
    return social, fund, sum(1 for p in people if p.insured)


@transaction.atomic
def post_monthly_social(year: int, month: int) -> list[AccountEntry]:
    """月度社保公积金处理（可重复执行）：

    1. 按在册参保人头自动生成公司列支的社保费、公积金两条固定费用（所在季度已结算则不再改动）。
    2. 合伙人超额自担部分从个人账户扣除，只追加差额。两者口径分开，不重复。
    """
    # 与季度结算共用系统参数这一行做互斥：个人扣款是“先读已记金额、再补差额”，
    # 两个请求同时执行会各补一遍。SQLite 无行锁，select_for_update 会被自动忽略。
    SystemSetting.get()
    SystemSetting.objects.select_for_update().get(pk=1)
    date = dt.date(year, month, 1)
    people = list(Partner.objects.filter(active=True))
    if not quarter_settled(date):
        FixedExpense.objects.filter(date=date, auto=True).delete()
        social, fund, n = monthly_social_amounts()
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


def assignment_shares(project: Project) -> list[dict]:
    """项目分工的真实占比：每个已确认分工实际分到的金额 ÷ 项目分配基数。

    「角色内占比」只是同一角色内部的拆分权重（两人各 50% 不代表各拿项目的一半），
    真实占比还要乘上角色比例，并按分配引擎的口径处理：
    - 优先贡献额度内的部分按角色比例归一化分给各角色；
    - 同一角色内按角色内占比拆分，合计不足 1 时由已确认成员分满（与 stage_breakdown 一致）。

    按合同额全部回款的预期口径计算、不扣人员工资，因此不随到账进度变化。
    随量计量项目没有合同额、不存在“全部回款”的预期，各列为 0。
    """
    base = project.base_amount
    cap = project.contribution_priority_amount or ZERO
    within_base = _cap_within_base(project, cap) if base else ZERO
    beyond_base = base - within_base
    role_list = list(project.rule.roles.all().order_by("id"))
    within_parts = dict((r.id, amt) for r, amt in split(within_base, [(r, r.ratio) for r in role_list]))
    rows = []
    for role in role_list:
        members = list(project.assignments.filter(role=role, status=ProjectAssignment.Status.CONFIRMED)
                       .select_related("partner").order_by("id"))
        if not members:
            continue
        role_amount = q2(beyond_base * role.ratio) + within_parts.get(role.id, ZERO)
        for a, amt in split(role_amount, [(a, a.percent) for a in members]):
            rows.append({"assignment": a, "amount": amt,
                         "ratio": (amt / base) if base else ZERO})
    return rows


def my_project_share(project: Project, partner: Partner) -> dict:
    """本人在单个项目里的收益占回款比例，并给出**从分配规则正向推演**的过程。

    推演链条（每期）：到账金额 × 分配基数系数 = 分配基数
    → 分配基数 × 角色比例 = 角色金额（额度内按角色比例归一化、不扣工资；额度外扣人员工资）
    → 角色金额 × 我在该角色的生效占比（我的角色内占比 ÷ 该角色已确认成员占比合计）= 我分得。
    「角色内占比」只是同一角色内部的拆分权重，单独看回答不了“我能拿多少”，
    必须乘上角色比例和分配基数系数才折算成占回款的统一口径。
    """
    factor = _base_factor(project)
    cap = project.contribution_priority_amount or ZERO
    confirmed = list(project.assignments.filter(status=ProjectAssignment.Status.CONFIRMED)
                     .select_related("role", "partner").order_by("id"))
    weight_total = defaultdict(lambda: ZERO)
    for a in confirmed:
        weight_total[a.role_id] += a.percent
    mine_roles = {a.role_id: a for a in confirmed if a.partner_id == partner.id}

    posted = defaultdict(lambda: ZERO)
    for stage_id, s in (AccountEntry.objects.filter(partner=partner, stage__project=project,
                                                    kind=AccountEntry.Kind.CONTRIBUTION)
                        .values("stage_id").annotate(s=Sum("amount")).values_list("stage_id", "s")):
        posted[stage_id] = s or ZERO

    rows, received, mine, posted_total = [], ZERO, ZERO, ZERO
    for stage in project.stages.exclude(received_date=None).order_by("received_date", "seq"):
        bd = stage_breakdown(stage)
        parts = []
        for rs in bd.roles:
            a = mine_roles.get(rs.role.id)
            if a is None:
                continue
            total = weight_total[rs.role.id] or ZERO
            amt = sum((x for p, x in rs.partners if p.id == partner.id), ZERO)
            parts.append({
                "role": rs.role, "role_ratio": rs.role.ratio, "percent": a.percent,
                "weight_total": total, "effective": (a.percent / total) if total else ZERO,
                "priority": rs.priority, "beyond": rs.gross - rs.priority,
                "deduct": rs.salary_deduct, "net": rs.net, "amount": amt,
                "product": factor * rs.role.ratio * ((a.percent / total) if total else ZERO),
            })
        got = sum((p["amount"] for p in parts), ZERO)
        rows.append({"stage": stage, "received": stage.received_amount, "base": bd.base,
                     "within": bd.within_base, "beyond": bd.beyond_base,
                     "parts": parts, "mine": got, "posted": posted.get(stage.pk, ZERO),
                     "ratio": (got / stage.received_amount) if stage.received_amount else ZERO})
        received += stage.received_amount
        mine += got
        posted_total += posted.get(stage.pk, ZERO)

    out = {"contract": project.contract_amount, "intermediary": project.intermediary_fee,
           "base_amount": project.base_amount, "factor": factor, "cap": cap,
           "received": received, "mine": mine, "posted": posted_total,
           "ratio": (mine / received) if received else ZERO, "rows": rows,
           "expected": None}
    if not rows and project.contract_amount:
        # 还没有到账阶段：按合同额全部回款推演预期占比（与 assignment_shares 一致，不扣人员工资）
        role_list = list(project.rule.roles.all().order_by("id"))
        within_base = q2(min(project.contract_amount, cap) * factor) if cap > ZERO else ZERO
        beyond_base = project.base_amount - within_base
        within_parts = dict((r.id, amt) for r, amt in split(within_base, [(r, r.ratio) for r in role_list]))
        parts, exp_mine = [], ZERO
        for role in role_list:
            a = mine_roles.get(role.id)
            if a is None:
                continue
            members = [x for x in confirmed if x.role_id == role.id]
            total = weight_total[role.id] or ZERO
            role_amount = q2(beyond_base * role.ratio) + within_parts.get(role.id, ZERO)
            amt = dict((x.partner_id, v) for x, v in split(role_amount, [(x, x.percent) for x in members])).get(
                partner.id, ZERO)
            parts.append({"role": role, "role_ratio": role.ratio, "percent": a.percent,
                          "weight_total": total, "effective": (a.percent / total) if total else ZERO,
                          "priority": within_parts.get(role.id, ZERO),
                          "beyond": q2(beyond_base * role.ratio), "deduct": ZERO,
                          "net": role_amount, "amount": amt,
                          "product": factor * role.ratio * ((a.percent / total) if total else ZERO)})
            exp_mine += amt
        out["expected"] = {"received": project.contract_amount, "mine": exp_mine,
                           "ratio": (exp_mine / project.contract_amount) if project.contract_amount else ZERO,
                           "within_base": within_base, "beyond_base": beyond_base,
                           "parts": parts}
    return out


def project_report(project: Project, people: list[Partner] | None = None) -> dict:
    """项目维度：各阶段回款、股东池、各人贡献收益和分红收益参考（股东池按持股折算，未扣固定费用）。

    expected_* 为按合同额全部回款计算的预期分配（不扣人员工资），实际按阶段到账计算。

    people 缺省为在职人员；项目收益报表会传入包含离职人员的名单，见 projects_summary。
    """
    partners = list(Partner.objects.filter(active=True).order_by("id")) if people is None else people
    div_partners = _dividend_partners()
    expected = defaultdict(lambda: {"expected_contribution": ZERO, "expected_dividend": ZERO})
    base = project.base_amount
    cap = project.contribution_priority_amount or ZERO
    # 合同预期按合同额全部回款计算：额度内部分全部归贡献（不扣人员工资），额度外按比例机制。
    # 随量计量项目没有合同额、不存在“全部回款”的预期，合同预期各列为 0。
    has_contract = project.billing_mode != Project.BillingMode.USAGE
    within_base = _cap_within_base(project, cap) if has_contract else ZERO
    beyond_base = base - within_base
    expected_pool = q2(beyond_base * project.rule.shareholder_ratio)
    role_list = list(project.rule.roles.all().order_by("id"))
    within_parts = dict((r.id, amt) for r, amt in split(within_base, [(r, r.ratio) for r in role_list]))
    for role in role_list:
        weights = [(a.partner, a.percent) for a in project.assignments.filter(
            role=role, status=ProjectAssignment.Status.CONFIRMED).select_related("partner")]
        beyond_gross = q2(beyond_base * role.ratio)
        parts = split(beyond_gross, weights)
        for p, amt in parts:
            expected[p.id]["expected_contribution"] += amt
        if not parts:  # 无人认领的角色金额并入股东池
            expected_pool += beyond_gross
        # 额度内无人认领的部分暂挂待认领，不进股东池
        for p, amt in split(within_parts.get(role.id, ZERO), weights):
            expected[p.id]["expected_contribution"] += amt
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


def preview_quarter(year: int, quarter: int, retained: Decimal | None = None) -> dict:
    """结算前预览，不写数据。已结算的季度返回结算记录。

    retained：GP 录入的公司保留金额；None 时按系统参数留存比例计算（结余为正才留存）。
    """
    st = DividendSettlement.objects.filter(year=year, quarter=quarter, reversed=False).first()
    if st:
        shares = [(e.partner, e.amount) for e in st.accountentry_set.select_related("partner").order_by("partner_id")]
        return {"year": year, "quarter": quarter, "pool": st.pool, "expenses": st.expenses, "result": st.result,
                "retained": st.retained, "company_covered": st.company_covered, "distributed": st.distributed,
                "shares": shares,
                "company_before": company_balance(quarter_range(year, quarter)[1])}
    start, end = quarter_range(year, quarter)
    pool, expenses = quarter_pool(year, quarter), quarter_expenses(year, quarter)
    result = pool - expenses
    # 前期亏损按上季末余额计（当季收支属于当期损益，见 settle_quarter）
    prior = prior_deficit(start - dt.timedelta(days=1))
    recovery = min(result, prior) if result > 0 else ZERO
    distributable = result - recovery
    manual_retained, retained, distributed = retained, ZERO, ZERO
    if distributable > 0:
        retained = q2(min(max(manual_retained, ZERO), distributable)) if manual_retained is not None else q2(distributable * SystemSetting.get().retain_ratio)
        distributed = distributable - retained
    shares = split(distributed, [(p, p.share_ratio) for p in _dividend_partners()]) if distributed > 0 else []
    return {"year": year, "quarter": quarter, "pool": pool, "expenses": expenses, "result": result,
            "retained": retained, "company_covered": recovery, "distributed": distributed, "shares": shares,
            "prior_deficit": prior, "company_before": company_balance(end)}


def projects_summary() -> dict:
    """项目维度汇总：每个项目 × 每人（贡献收益、分红收益参考）。

    每个项目行还带 stages（分阶段明细）：每阶段同样按人给出贡献收益、分红收益参考和合计，
    供报表切换「项目整体 / 分阶段」视图；未到账阶段金额为 0。
    """
    # 在职人员全部列出；离职人员若仍在某个项目的已确认分工里，也要列出——否则他们的
    # 贡献收益不进报表合计，报表与账户流水对不上。离职人员排在后面。
    assigned = ProjectAssignment.objects.filter(status=ProjectAssignment.Status.CONFIRMED).values("partner")
    people = list(Partner.objects.filter(Q(active=True) | Q(id__in=assigned)).order_by("-active", "id"))
    rows = []
    for project in Project.objects.select_related("rule").order_by("code"):
        rep = project_report(project, people)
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
