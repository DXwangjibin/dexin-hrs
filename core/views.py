import datetime as dt
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.db import transaction
from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.views import View
from django.views.generic import CreateView, DeleteView, DetailView, ListView, TemplateView, UpdateView

from . import forms as f
from . import models as m
from . import services as svc
from .access import is_gl




class GLRequired(LoginRequiredMixin, UserPassesTestMixin):
    """GL（或超级管理员）才能编辑，其他合伙人只读。"""

    def test_func(self):
        return is_gl(self.request.user)


class Home(LoginRequiredMixin, TemplateView):
    """仪表盘：只读汇总，不写数据。"""

    template_name = "core/home.html"

    def get_context_data(self, **kw):
        ctx = super().get_context_data(**kw)
        received = m.PaymentStage.objects.exclude(received_date=None).aggregate(s=Sum("received_amount"))["s"] or 0
        contract = m.Project.objects.aggregate(s=Sum("contract_amount"))["s"] or 0
        today = dt.date.today()
        year, quarter = today.year, (today.month - 1) // 3 + 1
        people = list(m.Partner.objects.filter(active=True).order_by("id"))
        balances = [(p, svc.balance(p)) for p in people]
        max_abs = max([abs(b) for _, b in balances] or [0]) or 1
        projects = (m.Project.objects.select_related("rule")
                    .annotate(got=Sum("stages__received_amount", filter=Q(stages__received_date__isnull=False)))
                    .order_by("-id")[:8])
        ctx.update(
            partners=len(people),
            projects=m.Project.objects.count(),
            received=received,
            contract_total=contract,
            pending=contract - received,
            company_balance=svc.company_balance(),
            year=year, quarter=quarter,
            q=svc.preview_quarter(year, quarter),
            balances=[{"partner": p, "balance": b, "bar": int(abs(b) * 100 / max_abs)} for p, b in balances],
            balance_total=sum((b for _, b in balances), Decimal(0)),
            project_rows=projects,
            upcoming=m.PaymentStage.objects.filter(received_date=None).select_related("project")
                     .order_by("planned_date", "id")[:6],
            settlements=m.DividendSettlement.objects.filter(reversed=False).order_by("-year", "-quarter")[:4],
        )
        return ctx


# ---------------------------------------------------------------- 通用列表/表单


class SimpleList(LoginRequiredMixin, ListView):
    template_name = "core/list.html"
    title = ""
    columns: list[tuple[str, str]] = []  # (属性, 表头)
    create_url = edit_url = None

    def get_context_data(self, **kw):
        ctx = super().get_context_data(**kw)
        rows = []
        for obj in ctx["object_list"]:
            cells = []
            for attr, _ in self.columns:
                val = getattr(obj, f"get_{attr}_display", None)
                val = val() if val else getattr(obj, attr)
                cells.append("✓" if val is True else "" if val in (False, None) else val)
            url = reverse(self.edit_url, args=[obj.pk]) if self.edit_url and self.can_edit(obj) else None
            rows.append({"cells": cells, "url": url})
        kinds = [self.column_kind(attr, [r["cells"][i] for r in rows]) for i, (attr, _) in enumerate(self.columns)]
        for r in rows:
            r["cells"] = list(zip(r["cells"], kinds))
        ctx.update(title=self.title, headers=list(zip([h for _, h in self.columns], kinds)), rows=rows,
                   create_url=reverse(self.create_url) if self.create_url else None)
        return ctx

    def can_edit(self, obj):
        return True

    def column_kind(self, attr, values):
        """显示格式：money 金额（右对齐千分位）、pct 比例、空=普通文本。"""
        try:
            field = self.model._meta.get_field(attr)
        except Exception:
            field = None
        if field is not None and getattr(field, "decimal_places", None) is not None:
            return "pct" if field.decimal_places > 2 else "money"
        if any(isinstance(v, Decimal) for v in values):
            return "money"
        return ""


class SimpleForm(GLRequired):
    template_name = "core/form.html"
    title = ""

    def get_context_data(self, **kw):
        ctx = super().get_context_data(**kw)
        ctx["title"] = self.title
        return ctx

    def form_valid(self, form):
        messages.success(self.request, "已保存")
        return super().form_valid(form)


# 人员
class PartnerList(SimpleList):
    model = m.Partner
    title = "人员管理"
    columns = [("name", "姓名"), ("identity", "身份"), ("share_ratio", "持股份额"), ("receives_dividend", "参与分红"),
               ("insured", "公司参保"), ("social_base", "社保实际基数"), ("fund_base", "公积金实际基数"),
               ("email", "邮箱"), ("login_name", "登录账号"), ("active", "在职")]
    create_url, edit_url = "partner_create", "partner_edit"

    def get_queryset(self):
        qs = m.Partner.objects.select_related("user").order_by("-active", "id")
        for p in qs:
            p.login_name = (p.user.username + ("" if p.user.is_active else "（已停用）")) if p.user else "未开通"
        return qs
    ordering = ("-active", "id")


class PartnerCreate(SimpleForm, CreateView):
    model, form_class, title = m.Partner, f.PartnerForm, "新增人员"
    success_url = reverse_lazy("partner_list")


class PartnerUpdate(SimpleForm, UpdateView):
    model, form_class, title = m.Partner, f.PartnerForm, "编辑人员"
    success_url = reverse_lazy("partner_list")

    def get_context_data(self, **kw):
        ctx = super().get_context_data(**kw)
        u = self.object.user
        ctx["account_panel"] = {
            "user": u, "is_gl": bool(u and is_gl(u)),
            "suggest": self.object.email.split("@")[0] if self.object.email else "",
        }
        return ctx


# 固定费用
class ExpenseList(SimpleList):
    model = m.FixedExpense
    title = "固定费用"
    columns = [("date", "日期"), ("category", "类别"), ("amount", "金额"), ("note", "说明"), ("auto", "系统生成")]
    create_url, edit_url = "expense_create", "expense_edit"
    ordering = ("-date", "-id")

    def can_edit(self, obj):
        return not obj.auto and not svc.quarter_settled(obj.date)


class ExpenseCreate(SimpleForm, CreateView):
    model, form_class, title = m.FixedExpense, f.FixedExpenseForm, "新增固定费用"
    success_url = reverse_lazy("expense_list")


class ExpenseUpdate(SimpleForm, UpdateView):
    form_class, title = f.FixedExpenseForm, "编辑固定费用"
    success_url = reverse_lazy("expense_list")
    delete_url = "expense_delete"

    def get_queryset(self):
        return m.FixedExpense.objects.filter(auto=False)

    def get_context_data(self, **kw):
        ctx = super().get_context_data(**kw)
        ctx["delete_url"] = reverse("expense_delete", args=[self.object.pk])
        return ctx


class ExpenseDelete(GLRequired, DeleteView):
    template_name = "core/confirm_delete.html"
    success_url = reverse_lazy("expense_list")

    def get_queryset(self):
        return m.FixedExpense.objects.filter(auto=False)

    def form_valid(self, form):
        if svc.quarter_settled(self.object.date):
            messages.error(self.request, "该季度已分红结算，不能删除")
            return redirect("expense_list")
        return super().form_valid(form)


# 公司账户
class CompanyList(SimpleList):
    model = m.CompanyEntry
    title = "公司账户"
    columns = [("date", "日期"), ("kind", "类型"), ("amount", "金额"), ("note", "说明")]
    create_url = "company_create"
    ordering = ("-date", "-id")

    def get_context_data(self, **kw):
        ctx = super().get_context_data(**kw)
        ctx["summary_label"], ctx["summary_value"] = "当前余额", svc.company_balance()
        ctx["hint"] = "公司账户流水只增不改。录入初始余额，或用“调整”追加更正。"
        return ctx


class CompanyCreate(SimpleForm, CreateView):
    model, form_class, title = m.CompanyEntry, f.CompanyEntryForm, "公司账户录入"
    success_url = reverse_lazy("company_list")


# 系统参数
class SettingUpdate(SimpleForm, UpdateView):
    form_class, title = f.SystemSettingForm, "系统参数"
    success_url = reverse_lazy("settings")

    def get_object(self, queryset=None):
        return m.SystemSetting.get()

    def get_context_data(self, **kw):
        ctx = super().get_context_data(**kw)
        o = self.object
        ctx["hint"] = (f"提高缴费基数时，超额部分个人承担：社保 {o.social_self_rate}，公积金 {o.fund_self_rate}"
                       "（= 公司比例 + 个人比例）。SMTP 服务器留空则使用服务器 .env 中的配置。")
        ctx["test_email"] = True
        return ctx


# ---------------------------------------------------------------- 规则（主从表）


class RuleList(SimpleList):
    model = m.Rule
    title = "规则管理"
    columns = [("name", "业务类型"), ("deduct_intermediary", "基数扣居间费"), ("shareholder_ratio", "全体股东比例"),
               ("roles_text", "贡献人角色")]
    create_url, edit_url = "rule_create", "rule_edit"

    def get_queryset(self):
        qs = m.Rule.objects.prefetch_related("roles")
        for r in qs:
            r.roles_text = "，".join(f"{x.name} {x.ratio}" + ("（含工资）" if x.includes_salary else "")
                                    for x in r.roles.all())
        return qs


class MasterDetailView(GLRequired, View):
    """主表 + 若干从表的通用编辑页。"""

    template_name = "core/master_detail.html"
    model = form_class = None
    title = ""
    formsets: list[tuple[str, str, object]] = []  # (key, 标题, FormSet)

    def get_object(self, pk):
        return get_object_or_404(self.model, pk=pk) if pk else None

    def formset_kwargs(self, obj):
        return {}

    def build(self, obj, data=None):
        form = self.form_class(data, instance=obj)
        sets = []
        for key, label, fs in self.formsets:
            sets.append((label, fs(data, instance=obj or self.model(), prefix=key, **self.formset_kwargs(obj))))
        return form, sets

    def render_page(self, obj, form, sets):
        return render(self.request, self.template_name,
                      {"title": self.title, "object": obj, "form": form, "formsets": sets,
                       **self.extra_context_for(obj)})

    def extra_context_for(self, obj):
        return {}

    def get(self, request, pk=None):
        obj = self.get_object(pk)
        return self.render_page(obj, *self.build(obj))

    def post(self, request, pk=None):
        obj = self.get_object(pk)
        form, sets = self.build(obj, request.POST)
        if form.is_valid():
            # 从表校验依赖主表字段（如合同额），先把主表的新值放到 instance 上
            inst = form.save(commit=False)
            for _, fs in sets:
                fs.instance = inst
            if all(fs.is_valid() for _, fs in sets):
                with transaction.atomic():
                    inst.save()
                    form.save_m2m()
                    for _, fs in sets:
                        fs.save()
                    self.after_save(inst)
                messages.success(request, "已保存")
                return redirect(self.success_url(inst))
        return self.render_page(obj, form, sets)

    def after_save(self, obj):
        pass

    def success_url(self, obj):
        return reverse(self.list_url)


class RuleEdit(MasterDetailView):
    model, form_class, title = m.Rule, f.RuleForm, "编辑规则"
    formsets = [("roles", "贡献人角色", f.RoleFormSet)]
    list_url = "rule_list"

    def extra_context_for(self, obj):
        return {"hint": "修改规则后，已过账的项目在下次保存时按新规则重算并追加差额。"}


# ---------------------------------------------------------------- 项目（主从表）


class ProjectList(SimpleList):
    model = m.Project
    title = "项目管理"
    columns = [("code", "项目编号"), ("name", "项目名称"), ("rule", "业务类型"), ("contract_amount", "合同额"),
               ("intermediary_fee", "居间费"), ("received", "已到账"), ("sign_date", "签订日期")]
    create_url, edit_url = "project_create", "project_detail"

    def get_queryset(self):
        qs = m.Project.objects.select_related("rule").annotate(received=Sum("stages__received_amount"))
        q = self.request.GET.get("q")
        if q:
            qs = qs.filter(Q(code__icontains=q) | Q(name__icontains=q))
        return qs.order_by("-id")


class ProjectEdit(MasterDetailView):
    model, form_class, title = m.Project, f.ProjectForm, "编辑项目"
    formsets = [
        ("stages", "付款阶段", f.StageFormSet),
        ("assign", "项目分工", f.AssignmentFormSet),
        ("salary", "项目人员工资（从含工资角色中扣除）", f.SalaryFormSet),
    ]

    def build(self, obj, data=None):
        form = self.form_class(data, instance=obj)
        rule = obj.rule if obj else None
        if data and form.is_valid():
            rule = form.cleaned_data["rule"]
        sets = []
        for key, label, fs in self.formsets:
            kw = {"rule": rule} if key == "assign" else {}
            sets.append((label, fs(data, instance=obj or self.model(), prefix=key, **kw)))
        return form, sets

    def extra_context_for(self, obj):
        return {"hint": "阶段填写到账日期和金额后，保存即自动计算并记入贡献人账户；修改后再保存会追加差额。"
                        "新建项目时先选业务类型并保存，再填写分工。"}

    def after_save(self, project):
        for stage in project.stages.all():
            svc.post_stage(stage)

    def success_url(self, obj):
        return reverse("project_detail", args=[obj.pk])


class ProjectDetail(LoginRequiredMixin, DetailView):
    model = m.Project
    template_name = "core/project_detail.html"

    def get_context_data(self, **kw):
        ctx = super().get_context_data(**kw)
        ctx["report"] = svc.project_report(self.object)
        ctx["assignments"] = self.object.assignments.select_related("role", "partner")
        ctx["salaries"] = self.object.salaries.all()
        received = sum((r["stage"].received_amount for r in ctx["report"]["stages"] if r["stage"].received_date), Decimal(0))
        ctx["received"], ctx["pending"] = received, self.object.contract_amount - received
        return ctx


class ProjectDelete(GLRequired, DeleteView):
    model = m.Project
    template_name = "core/confirm_delete.html"
    success_url = reverse_lazy("project_list")

    def form_valid(self, form):
        if m.AccountEntry.objects.filter(stage__project=self.object).exists():
            messages.error(self.request, "项目已有过账记录，不能删除。")
            return redirect("project_detail", self.object.pk)
        return super().form_valid(form)


# ---------------------------------------------------------------- 登录账号管理


def _random_password() -> str:
    import secrets
    import string

    alphabet = string.ascii_letters + string.digits
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(10))
        if any(c.isdigit() for c in pw) and any(c.isalpha() for c in pw):
            return pw


class PartnerAccount(GLRequired, View):
    """GL 为人员创建账号、重置密码、停用/启用、设置 GL 权限。"""

    def post(self, request, pk):
        from django.contrib.auth.models import Group, User

        person = get_object_or_404(m.Partner, pk=pk)
        action = request.POST.get("action")
        u = person.user
        back = redirect("partner_edit", pk)
        if action == "create":
            if u:
                messages.error(request, "该人员已有登录账号")
                return back
            username = (request.POST.get("username") or "").strip()
            if not username:
                messages.error(request, "请填写登录用户名")
                return back
            if User.objects.filter(username=username).exists():
                messages.error(request, f"用户名 {username} 已被使用")
                return back
            pw = _random_password()
            u = User.objects.create_user(username, email=person.email, password=pw, first_name=person.name)
            person.user, person.must_change_password = u, True
            person.save(update_fields=["user", "must_change_password"])
            messages.success(request, f"已创建账号 {username}，初始密码：{pw}（只显示这一次，请转告本人，首次登录须修改）")
        elif not u:
            messages.error(request, "该人员还没有登录账号")
        elif action == "reset":
            pw = _random_password()
            u.set_password(pw)
            u.save()
            person.must_change_password = True
            person.save(update_fields=["must_change_password"])
            messages.success(request, f"{u.username} 的新密码：{pw}（只显示这一次，下次登录须修改）")
        elif action == "toggle_active":
            if u == request.user:
                messages.error(request, "不能停用自己的账号")
                return back
            u.is_active = not u.is_active
            u.save(update_fields=["is_active"])
            messages.success(request, f"账号 {u.username} 已{'启用' if u.is_active else '停用'}")
        elif action == "toggle_gl":
            gl, _ = Group.objects.get_or_create(name="GL")
            if u.groups.filter(pk=gl.pk).exists():
                if u == request.user:
                    messages.error(request, "不能取消自己的 GL 权限")
                    return back
                u.groups.remove(gl)
                messages.success(request, f"已取消 {person} 的 GL 权限")
            else:
                u.groups.add(gl)
                messages.success(request, f"已授予 {person} GL 权限（可编辑全部数据）")
        return back


class MyAccount(LoginRequiredMixin, View):
    """我的账户：本人余额、流水、各项目贡献。"""

    def get(self, request):
        from .access import person_of

        p = person_of(request.user)
        if p is None:
            return render(request, "core/my_account.html", {"title": "我的账户", "partner": None})
        start = _parse_date(request.GET.get("start"))
        end = _parse_date(request.GET.get("end"))
        rep = svc.partner_report(p, dt.date(2000, 1, 1), dt.date.today())
        return render(request, "core/my_account.html", {
            "title": "我的账户", "partner": p, "ledger": svc.ledger(p, start, end), "start": start, "end": end,
            "balance": svc.balance(p), "rep": rep, "withdraw_total": sum(rep["withdrawals"].values()),
        })


def _parse_date(v):
    try:
        return dt.date.fromisoformat(v)
    except (TypeError, ValueError):
        return None


class PasswordChange(LoginRequiredMixin, View):
    """修改密码；首次登录或被重置后强制进入此页。"""

    def get(self, request, form=None):
        from django.contrib.auth.forms import PasswordChangeForm

        from .access import person_of

        p = person_of(request.user)
        return render(request, "registration/password_change.html", {
            "title": "修改密码", "form": form or PasswordChangeForm(request.user),
            "forced": bool(p and p.must_change_password),
        })

    def post(self, request):
        from django.contrib.auth import update_session_auth_hash
        from django.contrib.auth.forms import PasswordChangeForm

        from .access import person_of

        form = PasswordChangeForm(request.user, request.POST)
        if not form.is_valid():
            return self.get(request, form)
        form.save()
        update_session_auth_hash(request, form.user)
        p = person_of(request.user)
        if p and p.must_change_password:
            p.must_change_password = False
            p.save(update_fields=["must_change_password"])
        messages.success(request, "密码已修改")
        return redirect("home")
