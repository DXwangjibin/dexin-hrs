"""季度结算、月度结算、合伙人账户、报表与导出。

约定同 views.py：一个菜单一个页面，录入/冲正/发送等动作都在本页内联，页面之间不跳转。
"""
import calendar
import datetime as dt
from decimal import Decimal, InvalidOperation

from django import forms
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import transaction
from django.db.models import Sum
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from . import excel
from . import forms as core_forms
from . import mailer
from . import models as m
from . import services as svc
from .access import can_edit
from .views import _int, _parse_date, _require_edit

K = m.AccountEntry.Kind


def _last_quarter(today):
    q = (today.month - 1) // 3 + 1
    return (today.year, q - 1) if q > 1 else (today.year - 1, 4)


def _back_to(page, **params):
    qs = "&".join(f"{k}={v}" for k, v in params.items() if v is not None)
    return f"{reverse(page)}?{qs}" if qs else reverse(page)


def _locked(date, request) -> bool:
    """日期所在季度已分红结算时，账户不能再手工记提取、调整或冲正。返回 True 并已写入提示。"""
    if not svc.quarter_settled(date):
        return False
    label = f"{date.year} 年第 {(date.month - 1) // 3 + 1} 季度"
    messages.error(request, f"{label}已分红结算，账户不能再手工记账；如需更正请先在“季度分红”冲正该季度")
    return True


# ---------------------------------------------------------------- 季度结算


class SettlementPage(LoginRequiredMixin, View):
    """季度结算：预览、确认结算、冲正都在本页完成。"""

    def get(self, request):
        y0, q0 = _last_quarter(dt.date.today())
        year, quarter = _int(request.GET.get("year"), y0), _int(request.GET.get("quarter"), q0)
        preview = None
        if request.GET.get("preview") and 2000 <= year <= 2100 and 1 <= quarter <= 4:
            # 预览不写库：社保公积金费用在 preview_quarter 里按当前在册人员现算，
            # 确认结算时才正式生成。GET 请求不做事写操作，也避免被诱导访问时改动数据。
            preview = svc.preview_quarter(year, quarter)
        year_ok = 2000 <= year <= 2100
        settlements = m.DividendSettlement.objects.order_by("-year", "-quarter", "-id")
        return render(request, "core/settlements.html", {
            "title": "季度分红", "year": year if year_ok else y0, "quarter": quarter, "preview": preview,
            "settlements": settlements,
            "settled": m.DividendSettlement.objects.filter(year=year, quarter=quarter, reversed=False).exists(),
        })

    def post(self, request):
        _require_edit(request)
        action = request.POST.get("action") or ""
        if action == "reverse":
            st = get_object_or_404(m.DividendSettlement, pk=request.POST.get("pk"))
            try:
                svc.reverse_settlement(st)
            except ValueError as e:
                messages.error(request, str(e))
            else:
                messages.success(request, f"{st} 已冲正，可修改数据后重新结算")
            return redirect("settlements")
        year, quarter = _int(request.POST.get("year"), 0), _int(request.POST.get("quarter"), 0)
        if not (2000 <= year <= 2100 and 1 <= quarter <= 4):
            messages.error(request, "年份或季度不正确")
            return redirect("settlements")
        _, end = svc.quarter_range(year, quarter)
        if end >= dt.date.today():
            messages.error(request, f"{year}Q{quarter} 还没结束，不能结算")
            return redirect(_back_to("settlements", year=year, quarter=quarter))
        try:
            with transaction.atomic():
                for month in range(3 * quarter - 2, 3 * quarter + 1):
                    svc.post_monthly_social(year, month)
                st = svc.settle_quarter(year, quarter)
        except ValueError as e:
            messages.error(request, str(e))
        else:
            messages.success(request, f"{st} 已结算，分给合伙人 {st.distributed}")
        return redirect(_back_to("settlements", year=year, quarter=quarter))


# ---------------------------------------------------------------- 人员账户


class WithdrawForm(forms.Form):
    date = forms.DateField(label="日期", widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    kind = forms.ChoiceField(label="类型", choices=[(k.value, k.label) for k in (K.PAY_SALARY, K.PAY_EXIT, K.PAY_REIMBURSE, K.PAY_DIVIDEND)])
    amount = forms.DecimalField(label="金额", min_value=Decimal("0.01"), decimal_places=2)
    note = forms.CharField(label="说明", required=False)


class AdjustForm(forms.Form):
    date = forms.DateField(label="日期", widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    amount = forms.DecimalField(label="金额（正数入账，负数出账）", decimal_places=2)
    note = forms.CharField(label="说明")


class AccountPage(LoginRequiredMixin, View):
    """人员账户：总账（期初 / 当期进账 / 当期支出 / 期末）与明细账。

    明细账里选一个人，页内直接看流水、录入提取、录入调整、冲正和导出，不再跳到个人账户页。
    """

    def get(self, request, form=None, adjust=None):
        today = dt.date.today()
        start = _parse_date(request.GET.get("start")) or dt.date(today.year, 1, 1)
        end = _parse_date(request.GET.get("end")) or today
        tab = request.GET.get("tab") or "summary"
        data = svc.partners_summary(start, end)
        kinds = [K.PAY_SALARY, K.PAY_EXIT, K.PAY_REIMBURSE, K.PAY_DIVIDEND]
        adj = dict(m.AccountEntry.objects.filter(date__range=(start, end), kind=K.ADJUST)
                   .values_list("partner_id").annotate(s=Sum("amount")))
        for r in data["rows"]:
            a = adj.get(r["partner"].id, Decimal(0))
            r["in_adjust"] = a if a > 0 else Decimal(0)
            r["out_adjust"] = -a if a < 0 else Decimal(0)
            r["out_social"] = -r["social_deduct"]
            r["withdraw_cells"] = [-r["withdrawals"][k] for k in kinds]
            r["in_total"] = r["contribution"] + r["dividend"] + r["in_adjust"]
            r["out_total"] = r["out_social"] + sum(r["withdraw_cells"], Decimal(0)) + r["out_adjust"]
        people = list(m.Partner.objects.order_by("-active", "id"))
        pid = request.GET.get("person")
        selected = next((p for p in people if pid and pid.isdigit() and p.pk == int(pid)), None)
        if selected is None:
            selected = next((p for p in people if p.active), people[0] if people else None)
        led = svc.ledger(selected, start, end) if selected else {"opening": Decimal(0), "rows": [], "closing": Decimal(0)}
        detail, in_total, out_total = [], Decimal(0), Decimal(0)
        for r in led["rows"]:
            e = r["entry"]
            detail.append({"entry": e, "balance": r["balance"],
                           "in": e.amount if e.amount > 0 else None, "out": -e.amount if e.amount < 0 else None})
            if e.amount > 0:
                in_total += e.amount
            else:
                out_total -= e.amount
        return render(request, "core/accounts_people.html", {
            "title": "人员账户", "tab": tab, "kinds": kinds, "people": people, "selected": selected,
            "opening": led["opening"], "closing": led["closing"], "in_total": in_total, "out_total": out_total,
            "detail": detail,
            "balance": svc.balance(selected) if selected else Decimal(0),
            "form": form or WithdrawForm(initial={"date": today}),
            "adjust": adjust or AdjustForm(initial={"date": today}),
            "selector": ({"name": "person", "label": "人员", "options": people,
                          "selected": selected.pk if selected else None} if tab == "detail" else None),
            **data})

    def post(self, request):
        if not can_edit(request.user):
            return HttpResponseForbidden("只读用户不能录入")
        partner = get_object_or_404(m.Partner, pk=request.POST.get("person"))
        back = _back_to("account_list", tab="detail", person=partner.pk)
        action = request.POST.get("action") or ""
        if action == "reverse":
            eid = request.POST.get("entry") or ""
            entry = m.AccountEntry.objects.filter(pk=eid, partner=partner).first() if eid.isdigit() else None
            if entry is None:
                messages.error(request, "要冲正的流水不存在")
                return redirect(back)
            if entry.settlement_id and not entry.settlement.reversed:
                messages.error(request, "这笔流水来自季度分红结算，请在“季度分红”页冲正该季度，不能单独冲正")
                return redirect(back)
            if _locked(entry.date, request):
                return redirect(back)
            m.AccountEntry.objects.create(
                partner=partner, date=dt.date.today(), kind=K.ADJUST, amount=-entry.amount,
                note=f"冲正 {entry.date:%Y-%m-%d} {entry.get_kind_display()} {entry.amount}")
            messages.success(request, "已冲正该笔流水：原流水保留，另追加一笔反向调整")
            return redirect(back)
        if action == "adjust":
            adjust = AdjustForm(request.POST)
            if adjust.is_valid():
                d = adjust.cleaned_data
                if _locked(d["date"], request):
                    return redirect(back)
                m.AccountEntry.objects.create(partner=partner, date=d["date"], kind=K.ADJUST,
                                              amount=d["amount"], note=d["note"])
                messages.success(request, "已录入调整")
                return redirect(back)
            return self.get(request, adjust=adjust)
        form = WithdrawForm(request.POST)
        if form.is_valid():
            d = form.cleaned_data
            if _locked(d["date"], request):
                return redirect(back)
            svc.withdraw(partner, d["date"], d["kind"], d["amount"], d["note"])
            messages.success(request, "已录入提取")
            return redirect(back)
        return self.get(request, form=form)


# ---------------------------------------------------------------- 月度结算


class MonthlySettlement(LoginRequiredMixin, View):
    """月度结算：当期回款、当期费用、当期分配三块都在本页内联完成，对账邮件收进工具栏弹窗。"""

    kinds = [K.PAY_SALARY, K.PAY_EXIT, K.PAY_REIMBURSE, K.PAY_DIVIDEND]

    def period(self, request):
        today = dt.date.today()
        year = _int(request.GET.get("year") or request.POST.get("year"), today.year)
        month = _int(request.GET.get("month") or request.POST.get("month"), today.month)
        year = min(max(year, 2000), 2100)  # 超范围年份（如 0）会让后面的日期计算抛异常
        month = min(max(month, 1), 12)
        return year, month, dt.date(year, month, calendar.monthrange(year, month)[1])

    def get(self, request, errors=None, expense_form=None, open_expense=False):
        year, month, last = self.period(request)
        start = dt.date(year, month, 1)
        today = dt.date.today()
        zero = Decimal(0)
        people = list(m.Partner.objects.filter(active=True).order_by("id"))
        rows, done_totals = [], [zero] * len(self.kinds)
        for p in people:
            entries = list(p.entries.filter(date__range=(start, last)))
            done = {k: -sum((e.amount for e in entries if e.kind == k), zero) for k in self.kinds}
            for i, k in enumerate(self.kinds):
                done_totals[i] += done[k]
            rows.append({
                "partner": p, "balance": svc.balance(p),
                "income": svc.q2(sum((e.amount for e in entries if e.kind in svc.INCOME_KINDS), zero)),
                "done": [done[k] for k in self.kinds],
            })
        # 当期回款：本月实际到账的阶段，按分配规则拆出归股东、归贡献人金额
        receipts = []
        for stage in (m.PaymentStage.objects.filter(received_date__range=(start, last))
                      .select_related("project__rule").order_by("received_date", "project__code", "seq")):
            bd = svc.stage_breakdown(stage)
            receipts.append({
                "stage": stage, "received": stage.received_amount, "base": bd.base,
                "pool": bd.shareholder_pool,
                "contribution": svc.q2(sum((amt for rs in bd.roles for _, amt in rs.partners), zero)),
                "pending": bd.pending_claim,
            })
        receipt_totals = {k: sum((r[k] for r in receipts), zero)
                          for k in ("received", "base", "pool", "contribution", "pending")}
        expenses = list(m.FixedExpense.objects.filter(date__range=(start, last)).order_by("date", "id"))
        expense_total = sum((e.amount for e in expenses), zero)
        y, mth = mailer.previous_month(today)
        return render(request, "core/monthly_settlement.html", {
            "title": "月度结算", "year": year, "month": month, "date": last, "rows": rows,
            "kinds": [k.label.replace("提取-", "") for k in self.kinds],
            "kind_keys": [k.value for k in self.kinds],
            "done_totals": done_totals,
            "income_total": sum((r["income"] for r in rows), zero),
            "balance_total": sum((r["balance"] for r in rows), zero),
            "receipts": receipts, "receipt_totals": receipt_totals,
            "has_pending": any(r["pending"] for r in receipts),
            "expenses": expenses, "expense_total": expense_total,
            "distributable": receipt_totals["received"] - expense_total,
            # 当月费用超过当月回款时，把超出部分单独给出：页面要说明这部分由股东池/公司账户承担，
            # 否则「当期可分配金额」出现负数会被误读成算错了
            "expense_over": max(zero, expense_total - receipt_totals["received"]),
            "expense_form": expense_form or core_forms.FixedExpenseForm(
                initial={"date": today if start <= today <= last else last}),
            "open_expense": open_expense,
            "errors": errors or [],
            "social_done": any(e.auto for e in expenses),
            "settled": svc.quarter_settled(start),
            "mail_year": _int(request.GET.get("mail_year"), y),
            "mail_month": min(max(_int(request.GET.get("mail_month"), mth), 1), 12),
            "smtp": mailer.smtp_config(), "cfg": m.SystemSetting.get(),
            "mail_people": m.Partner.objects.filter(active=True).order_by("id"),
            "logs": m.StatementLog.objects.select_related("partner")[:100],
        })

    def post(self, request):
        if not can_edit(request.user):
            return HttpResponseForbidden("只读用户不能录入")
        action = request.POST.get("action") or ""
        year, month, last = self.period(request)
        start = dt.date(year, month, 1)
        back = _back_to("monthly_settlement", year=year, month=month)
        if action == "social":
            if svc.quarter_settled(start):
                messages.error(request, f"{year}年{month}月所在季度已结算，不能再计提，需先冲正该季度")
                return redirect(back)
            svc.post_monthly_social(year, month)
            messages.success(request, f"已预提 {year}年{month}月社保公积金")
            return redirect(back)
        if action == "statements":
            mail_year, mail_month = _int(request.POST.get("mail_year"), 0), _int(request.POST.get("mail_month"), 0)
            mail_back = _back_to("monthly_settlement", year=year, month=month,
                                 mail_year=mail_year, mail_month=mail_month)
            if not (2000 < mail_year < 2100 and 1 <= mail_month <= 12):
                messages.error(request, "年月不正确")
                return redirect(mail_back)
            ids = [int(x) for x in request.POST.getlist("partner") if x.isdigit()]
            logs = mailer.send_statements(mail_year, mail_month, force=bool(request.POST.get("force")),
                                          partner_ids=ids or None)
            if not logs:
                messages.info(request, f"{mail_year}年{mail_month}月对账表：没有需要发送的人员"
                                       "（已发送过的不重复发；如需重发请勾选“已发送过的也重发”）")
                return redirect(mail_back)
            ok = sum(1 for x in logs if x.ok)
            (messages.success if ok == len(logs) else messages.error)(
                request, f"{mail_year}年{mail_month}月对账表：成功 {ok} 人，失败 {len(logs) - ok} 人")
            return redirect(mail_back)
        if action == "expense":
            # 固定费用录入：只收所选月份内的费用，避免录进别的月份、本页表格看不到
            form = core_forms.FixedExpenseForm(request.POST)
            if form.is_valid():
                if not (start <= form.cleaned_data["date"] <= last):
                    form.add_error("date", f"费用日期应在 {year}年{month}月 内")
                else:
                    obj = form.save()
                    messages.success(request, f"已录入固定费用：{obj.get_category_display()} {obj.amount}")
                    return redirect(back)
            return self.get(request, expense_form=form, open_expense=True)
        # 当期分配：录入本月实际发给每人的金额，保存后从个人账户扣减
        date = _parse_date(request.POST.get("date")) or last
        if _locked(date, request):
            return redirect(back)
        entries, errors = [], []
        for p in m.Partner.objects.filter(active=True):
            for k in self.kinds:
                raw = (request.POST.get(f"{p.pk}-{k.value}") or "").strip()
                if not raw:
                    continue
                try:
                    amt = Decimal(raw)
                except InvalidOperation:
                    errors.append(f"{p} {k.label} 金额格式不对：{raw}")
                    continue
                if amt <= 0:
                    errors.append(f"{p} {k.label} 金额应大于 0")
                    continue
                entries.append((p, k, amt))
        if errors:
            return self.get(request, errors=errors)
        note = request.POST.get("note", "") or f"{year}-{month:02d} 实际支出"
        with transaction.atomic():
            for p, k, amt in entries:
                svc.withdraw(p, date, k, amt, note)
        messages.success(request, f"已录入 {len(entries)} 笔当期分配")
        return redirect(back)


# ---------------------------------------------------------------- 报表


class ProjectReport(LoginRequiredMixin, View):
    """项目收益报表：默认按项目整体汇总，?view=stage 切换为分阶段展示。"""

    def get(self, request):
        by_stage = request.GET.get("view") == "stage"
        data = svc.projects_summary()
        if request.GET.get("export"):
            return excel.response(excel.projects_workbook(data, by_stage=by_stage), "项目收益分配.xlsx")
        n = len(data["people"])
        col_totals = [{k: sum((r["cells"][i][k] for r in data["rows"]), Decimal(0))
                       for k in ("contribution", "dividend_est", "total")} for i in range(n)]
        totals = {
            "contract": sum((r["project"].contract_amount for r in data["rows"]), Decimal(0)),
            "received": sum((r["received"] for r in data["rows"]), Decimal(0)),
            "planned": sum((r["planned_total"] for r in data["rows"]), Decimal(0)),
            "base": sum((r["base_total"] for r in data["rows"]), Decimal(0)),
            "pool": sum((r["pool_total"] for r in data["rows"]), Decimal(0)),
        }
        rules = sorted({r["project"].rule.name for r in data["rows"]})
        me = getattr(request.user, "partner", None)
        ids = [p.pk for p in data["people"]]
        me_index = str(ids.index(me.pk)) if me and me.pk in ids else "-1"
        return render(request, "core/report_projects.html",
                      {"title": "项目收益报表", "by_stage": by_stage, "col_totals": col_totals,
                       "totals": totals, "rules": rules, "me_index": me_index, **data})


class PartnerReport(LoginRequiredMixin, View):
    """人员收益报表：项目收益报表的转置——每人一行的各项目收益，不分阶段。"""

    def get(self, request):
        data = svc.people_summary()
        if request.GET.get("export"):
            return excel.response(excel.people_workbook(data), "人员收益分配.xlsx")
        col_totals = [{k: sum((r["cells"][i][k] for r in data["rows"]), Decimal(0))
                       for k in ("contribution", "dividend_est", "total")} for i in range(len(data["projects"]))]
        # 账户实得 = 已入账贡献收益 + 季度结算后实发分红（扣过固定费用），与个人主页一致
        actual = {r["partner"].id: r for r in svc.income_ranking()["rows"]}
        for r in data["rows"]:
            a = actual.get(r["partner"].id)
            r["actual_dividend"] = a["dividend"] if a else Decimal(0)
            r["actual"] = a["total"] if a else Decimal(0)
        grand = {k: sum((r[k] for r in data["rows"]), Decimal(0))
                 for k in ("contribution", "dividend_est", "total", "actual_dividend", "actual")}
        return render(request, "core/report_partners.html",
                      {"title": "人员收益报表", "col_totals": col_totals, "grand": grand, **data})


class LedgerExport(LoginRequiredMixin, View):
    def get(self, request, pk):
        partner = get_object_or_404(m.Partner, pk=pk)
        start = _parse_date(request.GET.get("start"))
        end = _parse_date(request.GET.get("end"))
        return excel.response(excel.ledger_workbook(partner, svc.ledger(partner, start, end)), f"{partner}_账户流水.xlsx")
