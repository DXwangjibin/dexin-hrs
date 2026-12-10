"""第 3 步：季度结算、合伙人账户、报表与导出。"""
import calendar
import datetime as dt
from decimal import Decimal, InvalidOperation

from django import forms
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View

from . import excel
from . import mailer
from . import models as m
from . import services as svc
from .views import GLRequired, is_gl

K = m.AccountEntry.Kind


def _int(v, default):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _date(v, default):
    try:
        return dt.date.fromisoformat(v)
    except (TypeError, ValueError):
        return default


def _last_quarter(today):
    q = (today.month - 1) // 3 + 1
    return (today.year, q - 1) if q > 1 else (today.year - 1, 4)


# ---------------------------------------------------------------- 季度结算


class SettlementPage(LoginRequiredMixin, View):
    def get(self, request):
        y0, q0 = _last_quarter(dt.date.today())
        year, quarter = _int(request.GET.get("year"), y0), _int(request.GET.get("quarter"), q0)
        preview = None
        if request.GET.get("preview") and 1 <= quarter <= 4:
            if is_gl(request.user) and not m.DividendSettlement.objects.filter(
                year=year, quarter=quarter, reversed=False
            ).exists():
                for month in range(3 * quarter - 2, 3 * quarter + 1):  # 先生成本季社保费用
                    svc.post_monthly_social(year, month)
            preview = svc.preview_quarter(year, quarter)
        settlements = m.DividendSettlement.objects.order_by("-year", "-quarter", "-id")
        return render(request, "core/settlements.html", {
            "title": "季度结算", "year": year, "quarter": quarter, "preview": preview, "settlements": settlements,
            "settled": m.DividendSettlement.objects.filter(year=year, quarter=quarter, reversed=False).exists(),
        })


class SettleAction(GLRequired, View):
    def post(self, request):
        year, quarter = _int(request.POST.get("year"), 0), _int(request.POST.get("quarter"), 0)
        if not 1 <= quarter <= 4:
            messages.error(request, "季度不正确")
            return redirect("settlements")
        _, end = svc.quarter_range(year, quarter)
        if end >= dt.date.today():
            messages.error(request, f"{year}Q{quarter} 还没结束，不能结算")
            return redirect("settlements")
        try:
            with transaction.atomic():
                for month in range(3 * quarter - 2, 3 * quarter + 1):
                    svc.post_monthly_social(year, month)
                st = svc.settle_quarter(year, quarter)
        except ValueError as e:
            messages.error(request, str(e))
        else:
            messages.success(request, f"{st} 已结算，分给合伙人 {st.distributed}")
        return redirect(f"/settlements/?year={year}&quarter={quarter}")


class ReverseAction(GLRequired, View):
    def post(self, request, pk):
        st = get_object_or_404(m.DividendSettlement, pk=pk)
        try:
            svc.reverse_settlement(st)
        except ValueError as e:
            messages.error(request, str(e))
        else:
            messages.success(request, f"{st} 已冲正，可修改数据后重新结算")
        return redirect("settlements")


# ---------------------------------------------------------------- 账户


class AccountList(LoginRequiredMixin, View):
    def get(self, request):
        today = dt.date.today()
        start = _date(request.GET.get("start"), dt.date(today.year, 1, 1))
        end = _date(request.GET.get("end"), today)
        data = svc.partners_summary(start, end)
        return render(request, "core/accounts.html", {"title": "合伙人账户", **data})


class WithdrawForm(forms.Form):
    date = forms.DateField(label="日期", widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    kind = forms.ChoiceField(label="类型", choices=[(k.value, k.label) for k in (K.PAY_SALARY, K.PAY_EXIT, K.PAY_REIMBURSE, K.PAY_DIVIDEND)])
    amount = forms.DecimalField(label="金额", min_value=Decimal("0.01"), decimal_places=2)
    note = forms.CharField(label="说明", required=False)


class AdjustForm(forms.Form):
    date = forms.DateField(label="日期", widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    amount = forms.DecimalField(label="金额（正数入账，负数出账）", decimal_places=2)
    note = forms.CharField(label="说明")


class AccountDetail(LoginRequiredMixin, View):
    def get(self, request, pk, form=None, adjust=None):
        partner = get_object_or_404(m.Partner, pk=pk)
        start = _date(request.GET.get("start"), None)
        end = _date(request.GET.get("end"), None)
        return render(request, "core/account_detail.html", {
            "title": f"{partner} 的账户", "partner": partner, "ledger": svc.ledger(partner, start, end),
            "start": start, "end": end, "balance": svc.balance(partner),
            "form": form or WithdrawForm(initial={"date": dt.date.today()}),
            "adjust": adjust or AdjustForm(initial={"date": dt.date.today()}),
        })

    def post(self, request, pk):
        if not is_gl(request.user):
            return HttpResponseForbidden("只读用户不能录入")
        partner = get_object_or_404(m.Partner, pk=pk)
        if request.POST.get("action") == "adjust":
            adjust = AdjustForm(request.POST)
            if adjust.is_valid():
                d = adjust.cleaned_data
                m.AccountEntry.objects.create(partner=partner, date=d["date"], kind=K.ADJUST,
                                              amount=d["amount"], note=d["note"])
                messages.success(request, "已录入调整")
                return redirect("account_detail", pk)
            return self.get(request, pk, adjust=adjust)
        form = WithdrawForm(request.POST)
        if form.is_valid():
            d = form.cleaned_data
            svc.withdraw(partner, d["date"], d["kind"], d["amount"], d["note"])
            messages.success(request, "已录入提取")
            return redirect("account_detail", pk)
        return self.get(request, pk, form=form)


class MonthlyWithdraw(GLRequired, View):
    """按月批量录入实际支出（工资、退出资款、报销、分红）。"""

    kinds = [K.PAY_SALARY, K.PAY_EXIT, K.PAY_REIMBURSE, K.PAY_DIVIDEND]

    def period(self, request):
        today = dt.date.today()
        year = _int(request.GET.get("year") or request.POST.get("year"), today.year)
        month = _int(request.GET.get("month") or request.POST.get("month"), today.month)
        month = min(max(month, 1), 12)
        return year, month, dt.date(year, month, calendar.monthrange(year, month)[1])

    def get(self, request, errors=None):
        year, month, last = self.period(request)
        start = dt.date(year, month, 1)
        people = list(m.Partner.objects.filter(active=True).order_by("id"))
        rows = []
        for p in people:
            done = {k: -sum(e.amount for e in p.entries.filter(kind=k, date__range=(start, last))) for k in self.kinds}
            rows.append({"partner": p, "balance": svc.balance(p), "done": [done[k] for k in self.kinds]})
        return render(request, "core/monthly_withdraw.html", {
            "title": "月度支出录入", "year": year, "month": month, "date": last, "rows": rows,
            "kinds": [k.label.replace("提取-", "") for k in self.kinds], "kind_keys": [k.value for k in self.kinds],
            "errors": errors or [],
        })

    def post(self, request):
        year, month, last = self.period(request)
        date = _date(request.POST.get("date"), last)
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
        messages.success(request, f"已录入 {len(entries)} 笔支出")
        return redirect(f"/withdrawals/monthly/?year={year}&month={month}")


# ---------------------------------------------------------------- 报表


class ProjectReport(LoginRequiredMixin, View):
    def get(self, request):
        data = svc.projects_summary()
        if request.GET.get("export"):
            return excel.response(excel.projects_workbook(data), "项目收益分配.xlsx")
        return render(request, "core/report_projects.html", {"title": "项目维度报表", **data})


class PartnerReport(LoginRequiredMixin, View):
    def get(self, request):
        today = dt.date.today()
        start = _date(request.GET.get("start"), dt.date(today.year, 1, 1))
        end = _date(request.GET.get("end"), today)
        data = svc.partners_summary(start, end)
        if request.GET.get("export"):
            return excel.response(excel.partners_workbook(data), f"合伙人收益_{start}_{end}.xlsx")
        return render(request, "core/report_partners.html", {"title": "合伙人维度报表", **data})


class LedgerExport(LoginRequiredMixin, View):
    def get(self, request, pk):
        partner = get_object_or_404(m.Partner, pk=pk)
        start = _date(request.GET.get("start"), None)
        end = _date(request.GET.get("end"), None)
        return excel.response(excel.ledger_workbook(partner, svc.ledger(partner, start, end)), f"{partner}_账户流水.xlsx")


# ---------------------------------------------------------------- 邮件


class TestEmail(GLRequired, View):
    def post(self, request):
        to = (request.POST.get("to") or "").strip()
        if not to:
            messages.error(request, "请填写收件邮箱")
        else:
            try:
                mailer.send_test(to)
            except Exception as e:  # noqa: BLE001
                messages.error(request, f"发送失败：{e}")
            else:
                messages.success(request, f"测试邮件已发送到 {to}，请查收")
        return redirect("settings")


class StatementPage(LoginRequiredMixin, View):
    def get(self, request):
        y, mth = mailer.previous_month(dt.date.today())
        year, month = _int(request.GET.get("year"), y), _int(request.GET.get("month"), mth)
        return render(request, "core/statements.html", {
            "title": "对账表邮件", "year": year, "month": month, "smtp": mailer.smtp_config(),
            "cfg": m.SystemSetting.get(),
            "people": m.Partner.objects.filter(active=True).order_by("id"),
            "logs": m.StatementLog.objects.select_related("partner")[:100],
        })

    def post(self, request):
        if not is_gl(request.user):
            return HttpResponseForbidden("只读用户不能发送")
        year, month = _int(request.POST.get("year"), 0), _int(request.POST.get("month"), 0)
        if not (2000 < year < 2100 and 1 <= month <= 12):
            messages.error(request, "年月不正确")
            return redirect("statements")
        ids = [int(x) for x in request.POST.getlist("partner") if x.isdigit()]
        logs = mailer.send_statements(year, month, force=bool(request.POST.get("force")), partner_ids=ids or None)
        ok = sum(1 for x in logs if x.ok)
        (messages.success if ok == len(logs) else messages.error)(
            request, f"{year}年{month}月对账表：成功 {ok} 人，失败 {len(logs) - ok} 人" + ("（已发送过的已跳过）" if not logs else ""))
        return redirect(f"/statements/?year={year}&month={month}")
