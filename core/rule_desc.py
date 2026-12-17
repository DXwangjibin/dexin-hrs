"""分配规则描述引擎：把一条分配规则讲成「三层」文字，供各页面复用。

用户口径（2026-12-18 定版）——读者只要顺着三步看就能算清楚：

    ① 分配基数 → 先分给「贡献人」和「全体股东」（股东池）
       例：合同额（基数）→ 贡献人 20%、全体股东 80%（贡献人:全体股东 = 20:80）
    ② 贡献人的 20% → 分给各贡献角色（角色比例）
       例：A 角色 10%、B 角色 10%（= 占基数比例，合计 20%）
    ③ 每个角色内部 → 分给成员（角色内占比折算回占基数比例）
       例：A 角色 10% 里 张三:李四 = 8%:2%（角色内占比 80%:20%）

本模块只输出结构化数据（步骤/要点/示例），不依赖请求、不写库；
`describe_project(project)` 是页面入口，其他页面如需文字说明可直接调用。
"""
from decimal import Decimal, ROUND_HALF_UP

from . import models as m

ZERO = Decimal(0)


def _d(v) -> Decimal:
    return Decimal(v) if v is not None else ZERO


def fmt_pct(ratio) -> str:
    """0.2 → 20%；0.0833 → 8.33%（去掉无意义的尾零）。"""
    v = (_d(ratio) * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    s = format(v.normalize(), "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return f"{s}%"


def fmt_amount(v) -> str:
    return f"{_d(v).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):,.2f}"


def describe_project(project, *, assignments=None, salary_total=None) -> dict:
    """生成分配规则的三层描述（结构化数据，模板可直接渲染）。

    返回:
        contrib_pct / company_pct: 第一层比例文字（如 "20%" / "80%")
        split: [{"label", "pct"(数字), "text"}] 供画分配条
        steps: [{"no": "①", "title", "lines": [...]}, ...] 三层说明
        per_100: {"prefix", "items": [{"who", "amount"}]} 每 100 元到账的去向示例
        notes: [str] 补充说明（取整等）
    """
    rule = project.rule
    if assignments is None:
        assignments = list(
            project.assignments.filter(status=m.ProjectAssignment.Status.CONFIRMED)
            .select_related("partner", "role").order_by("id")
        )
    if salary_total is None:
        salary_total = sum((s.amount for s in project.salaries.all()), ZERO)
    roles = list(rule.roles.all().order_by("id"))
    company = _d(rule.shareholder_ratio)
    contrib = sum((_d(r.ratio) for r in roles), ZERO)
    cap = _d(project.contribution_priority_amount)
    received = sum((s.received_amount for s in project.stages.exclude(received_date=None)), ZERO)
    cap_used = min(received, cap) if cap > 0 else ZERO
    cap_left = max(cap - cap_used, ZERO)
    salary_roles = [r for r in roles if r.includes_salary]

    # ---- 第一层：分配基数 → 贡献人 / 公司 ----
    if project.billing_mode == m.Project.BillingMode.USAGE:
        base_line = "分配基数 = 每期到账金额（随量项目无合同额，到账全额计入）"
    else:
        base_line = f"分配基数 = 合同额 {fmt_amount(project.contract_amount)}"
        if rule.deduct_intermediary and project.intermediary_fee:
            base_line += f"（已扣居间费 {fmt_amount(project.intermediary_fee)}，基数 {fmt_amount(project.base_amount)}）"
        if project.contract_amount:
            factor = project.base_amount / project.contract_amount
            if factor != 1:
                base_line += f"，到账按 {fmt_pct(factor)} 折算计入"

    step1 = [base_line + "。",
             f"基数分两方：贡献人 {fmt_pct(contrib)} ｜ 全体股东 {fmt_pct(company)}"
             f"（贡献人:全体股东 = {fmt_pct(contrib)}:{fmt_pct(company)}）。"]
    if cap > 0:
        step1.append(
            f"优先贡献分配额度 {fmt_amount(cap)}：累计回款在额度内 100% 归贡献人（不扣人员工资）；"
            f"额满后按 贡献人 {fmt_pct(contrib)} : 全体股东 {fmt_pct(company)} 分。"
            f"已用 {fmt_amount(cap_used)}，剩余 {fmt_amount(cap_left)}。")
    step1.append("归全体股东的部分进入股东池，按季度扣除固定费用后按持股比例分红。")

    # ---- 第二层：贡献人部分 → 各角色 ----
    if roles:
        role_list_txt = "、".join(f"{r.name} {fmt_pct(r.ratio)}" for r in roles)
        step2 = [f"贡献人部分按角色比例分给各角色：{role_list_txt}（合计 {fmt_pct(contrib)}）。"]
        if company > 0 or contrib > 0:
            step2[0] = step2[0].rstrip("。") + "，即各角色占分配基数的比例。"
        if cap > 0 and contrib > 0:
            within_txt = "、".join(f"{r.name} {fmt_pct(_d(r.ratio) / contrib)}" for r in roles)
            step2.append(f"优先额度内的回款按角色比例分：{within_txt}（按比例折算成 100%）。")
        if salary_roles:
            step2.append(
                f"含人员工资的角色（{'、'.join(r.name for r in salary_roles)}）"
                f"先扣截止到账日累计登记工资 {fmt_amount(salary_total)}，余额再分给成员。")
    else:
        step2 = ["该分配规则还没有配置贡献角色。"]

    # ---- 第三层：角色内部 → 成员 ----
    step3 = []
    per100_items = []
    merged_to_pool = ZERO
    pending_note = False
    for role in roles:
        members = [a for a in assignments if a.role_id == role.id]
        used = sum((_d(a.percent) for a in members), ZERO)
        pending = project.assignments.filter(role=role, status=m.ProjectAssignment.Status.PENDING).count()
        if not members:
            tip = ("暂无成员认领：额度外部分并入股东池，额度内部分暂挂待认领"
                   if cap > 0 else "暂无成员认领：该角色金额并入股东池")
            if pending:
                tip += f"（另有 {pending} 条申请待审批）"
            step3.append(f"{role.name} {fmt_pct(role.ratio)} —— {tip}。")
            merged_to_pool += _d(role.ratio)
            pending_note = pending_note or cap > 0
            continue
        norm = used > 0 and used < 1
        parts = []
        for a in members:
            weight = (_d(a.percent) / used) if used > 0 else ZERO
            overall = _d(role.ratio) * weight
            parts.append(f"{a.partner.name} {fmt_pct(overall)}（角色内 {fmt_pct(a.percent)}）")
            per100_items.append({"who": a.partner.name, "amount": fmt_amount(overall * 100)})
        line = f"{role.name} {fmt_pct(role.ratio)} → " + "、".join(parts)
        if norm:
            line += f"；已确认占比合计 {fmt_pct(used)}，不足 100% 按占比归一化分满"
        if pending:
            line += f"；另有 {pending} 条申请待审批"
        step3.append(line + "。")
    if not roles:
        step3 = ["无角色可分。"]
    company_share = company + merged_to_pool
    per100_items.append({"who": "全体股东" if merged_to_pool <= 0
                         else "全体股东（含未认领角色并入）", "amount": fmt_amount(company_share * 100)})

    notes = ["金额四舍五入到分，尾差计入同一角色最后一名成员。"]
    if pending_note:
        notes.append("未认领角色的暂挂金额，认领确认后自动补记。")

    return {
        "contrib_pct": fmt_pct(contrib),
        "company_pct": fmt_pct(company),
        "split": [
            {"label": "贡献人", "pct": float(contrib * 100), "text": fmt_pct(contrib)},
            {"label": "全体股东", "pct": float(company * 100), "text": fmt_pct(company)},
        ],
        "steps": [
            {"no": "①", "title": "分配基数先分给谁", "lines": step1},
            {"no": "②", "title": f"贡献人的 {fmt_pct(contrib)} 怎么分给角色", "lines": step2},
            {"no": "③", "title": "每个角色内部怎么分给成员", "lines": step3},
        ],
        "per_100": {
            "prefix": "额满后每 100 元回款：" if cap > 0 else "每 100 元回款：",
            "items": per100_items,
        },
        "notes": notes,
    }
