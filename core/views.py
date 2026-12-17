"""页面视图。

约定：左侧主菜单是唯一入口，一个菜单对应一个页面；新增、编辑、详情、成员、删除
都以内联面板（?panel=…）的形式放在所属页面里，页面之间不再互相跳转。
"""
import datetime as dt
import re
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth import views as auth_views
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q, ProtectedError
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View

from . import forms as f
from . import models as m
from . import rule_desc
from . import services as svc
from . import usage_sync
from .access import (EditPageGuard, MENU_GROUPS, OWN, allowed_menus, can_edit, default_menus, first_allowed_menu,
                     is_gl, person_of, role_of, scope)
from .templatetags.ui import pct


# ---------------------------------------------------------------- 通用小工具


def mailer_ok() -> bool:
    from .mailer import smtp_config

    return bool(smtp_config().get("host"))


def _parse_date(v):
    try:
        return dt.date.fromisoformat(v)
    except (TypeError, ValueError):
        return None


def _int(v, default=None):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _require_gl(request):
    """基础设置（人员管理、分配规则、系统参数）仅 admin 可改。"""
    if not is_gl(request.user):
        raise PermissionDenied


def _require_edit(request):
    """业务数据（项目管理、回款管理、固定费用、月度结算、季度分红、账户）：admin 或 GP 可改。"""
    if not can_edit(request.user):
        raise PermissionDenied


def _back(request, default):
    """动作完成后回到发起它的页面，不跳到别的页面。"""
    nxt = (request.POST.get("next") or "").strip()
    # 只接受站内相对地址：拒绝 //host、带协议的地址，以及浏览器会当成 //host 的 /\host；
    # 含控制字符（如制表符）的地址也一律拒绝
    if nxt and not any(ord(c) < 32 or c == "\\" for c in nxt) \
            and url_has_allowed_host_and_scheme(nxt, allowed_hosts=None):
        return nxt
    return reverse(default)


def _period(request):
    today = dt.date.today()
    return (_parse_date(request.GET.get("start")) or dt.date(today.year, 1, 1),
            _parse_date(request.GET.get("end")) or today)


def project_detail_ctx(request, project):
    """项目详情（阶段分配、各人收益、分工、工资、进展），供“项目管理”和“我的账户”内联复用。"""
    S = m.ProjectAssignment.Status
    me = person_of(request.user)
    report = svc.project_report(project)
    received = sum((r["stage"].received_amount for r in report["stages"] if r["stage"].received_date), Decimal(0))
    settled = {(s.year, s.quarter) for s in m.DividendSettlement.objects.filter(reversed=False)}
    for row in report["stages"]:
        d = row["stage"].received_date
        row["locked"] = bool(d and (d.year, (d.month - 1) // 3 + 1) in settled)
    cap = project.contribution_priority_amount or Decimal(0)
    salaries = list(project.salaries.all())
    salary_total = sum((s.amount for s in salaries), Decimal(0))
    confirmed = list(project.assignments.filter(status=S.CONFIRMED).select_related("role", "partner").order_by("id"))
    pending_list = list(project.assignments.filter(status=S.PENDING).select_related("role", "partner"))
    share_map = {x["assignment"].pk: x for x in svc.assignment_shares(project)}
    roles_list = list(project.rule.roles.all().order_by("id"))
    rule_roles, rule_members = [], []
    for role in roles_list:
        members = [a for a in confirmed if a.role_id == role.id]
        used = sum((a.percent for a in members), Decimal(0))
        rows = []
        for a in members:
            sh = share_map.get(a.pk, {})
            weight = (a.percent / used) if used else Decimal(0)
            row = {"assignment": a, "weight": weight,
                   "amount": sh.get("amount", Decimal(0)), "ratio": sh.get("ratio", Decimal(0))}
            rows.append(row)
            rule_members.append({"partner": a.partner, "role": role, "percent": a.percent, "weight": weight,
                                 "role_ratio": role.ratio, "ratio": row["ratio"], "amount": row["amount"]})
        rule_roles.append({"role": role, "members": rows, "used": used,
                           "unassigned": max(Decimal(0), Decimal(1) - used),
                           "pending_count": sum(1 for x in pending_list if x.role_id == role.id)})
    if project.billing_mode == m.Project.BillingMode.USAGE:
        base_factor = Decimal(1)
    else:
        base_factor = (project.base_amount / project.contract_amount) if project.contract_amount else Decimal(0)
    return {
        "project": project, "report": report, "received": received,
        "pending": project.contract_amount - received,
        # 优先贡献分配额度按项目累计回款计算：已用 = 累计到账在额度内的部分
        "priority_cap": cap,
        "priority_used": min(received, cap),
        "priority_left": max(Decimal(0), cap - received),
        "pending_claim_total": sum((r["breakdown"].pending_claim for r in report["stages"]), Decimal(0)),
        # 项目分工按分配规则算出的真实占比（占分配基数），不再显示容易误解的“角色内占比”
        "assignment_rows": svc.assignment_shares(project),
        "assignments": confirmed,
        "pending_claims": pending_list,
        "progress": list(project.progress.all()[:50]),
        "payments": list(project.stages.exclude(received_date=None).order_by("-received_date", "-seq")),
        "roles": project.rule.roles.all(),
        "salaries": salaries, "salary_total": salary_total, "base_factor": base_factor,
        "rule_roles": rule_roles, "rule_members": rule_members,
        # 三层分配规则叙述（分配基数→贡献人/公司→角色→成员），描述引擎统一生成
        "rule_digest": rule_desc.describe_project(project, assignments=confirmed, salary_total=salary_total),
        # 分配规则说明只写当前项目涉及的因素（不涉及人员工资/额度时不显示）
        "rule_has_salary": any(r.includes_salary for r in roles_list),
        "rule_has_unclaimed": any(not rr["members"] for rr in rule_roles),
        "base_factor_full": base_factor == 1,
        "rule_card_col": 12 // (2 + (1 if cap else 0) + (1 if any(r.includes_salary for r in roles_list) else 0)),
        "sync_logs": list(project.usage_sync_logs.all()[:10]),
        "can_manage": bool(can_edit(request.user) or (me and project.initiator_id == me.id)),
        "any_locked": any(r["locked"] for r in report["stages"]),
    }


# ---------------------------------------------------------------- 人员管理


def _random_password() -> str:
    import secrets
    import string

    alphabet = string.ascii_letters + string.digits
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(10))
        if any(c.isdigit() for c in pw) and any(c.isalpha() for c in pw):
            return pw


class PartnerPage(LoginRequiredMixin, View):
    """人员管理：列表 + 内联的新增/编辑面板（含登录账号开通、重置、停用、GL 权限）。"""

    template_name = "core/partner_list.html"

    def get(self, request):
        return self._render(request)

    def post(self, request):
        _require_gl(request)
        action = request.POST.get("action") or "save"
        pk = request.POST.get("pk") or ""
        obj = get_object_or_404(m.Partner, pk=pk) if pk.isdigit() else None
        if action == "save":
            form = f.PartnerForm(request.POST, instance=obj)
            if form.is_valid():
                form.save()
                messages.success(request, "已保存")
                return redirect("partner_list")
            return self._render(request, form=form, panel="edit" if obj else "new", obj=obj)
        if obj is None:
            messages.error(request, "请先选择要操作的人员")
            return redirect("partner_list")
        self._account_action(request, obj, action)
        return redirect(f"{reverse('partner_list')}?panel=edit&pk={obj.pk}")

    def _account_action(self, request, person, action):
        from django.contrib.auth.models import Group, User

        u = person.user
        if action == "create":
            if u:
                messages.error(request, "该人员已有登录账号")
                return
            username = (request.POST.get("username") or "").strip()
            if not username:
                messages.error(request, "请填写登录用户名")
                return
            if not re.fullmatch(r"[A-Za-z0-9_.@-]{2,30}", username):
                # 用户名会显示在页面和确认提示里，限定字符集可避免引号等字符破坏页面
                messages.error(request, "登录用户名只能是 2 到 30 位的字母、数字或 _ . @ -")
                return
            if User.objects.filter(username=username).exists():
                messages.error(request, f"用户名 {username} 已被使用")
                return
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
                return
            u.is_active = not u.is_active
            u.save(update_fields=["is_active"])
            messages.success(request, f"账号 {u.username} 已{'启用' if u.is_active else '停用'}")
        elif action == "toggle_gl":
            gl, _ = Group.objects.get_or_create(name="GL")
            if u.groups.filter(pk=gl.pk).exists():
                if u == request.user:
                    messages.error(request, "不能取消自己的 GL 权限")
                    return
                u.groups.remove(gl)
                messages.success(request, f"已取消 {person} 的 GL 权限")
            else:
                u.groups.add(gl)
                messages.success(request, f"已授予 {person} GL 权限（可编辑全部数据）")

    def _rows(self, request):
        qs = m.Partner.objects.select_related("user")
        if request.GET.get("identity"):
            qs = qs.filter(identity=request.GET["identity"])
        if request.GET.get("active") in ("1", "0"):
            qs = qs.filter(active=request.GET["active"] == "1")
        qs = qs.order_by("-active", "id")
        for p in qs:
            p.login_name = (p.user.username + ("" if p.user.is_active else "（已停用）")) if p.user else "未开通"
        return qs

    def _render(self, request, form=None, panel=None, obj=None):
        gl = is_gl(request.user)
        panel = panel or request.GET.get("panel") or ""
        pk = request.GET.get("pk") or ""
        if panel == "edit" and pk.isdigit() and obj is None:
            obj = get_object_or_404(m.Partner, pk=pk)
        if panel not in ("new", "edit") or not gl:
            panel, obj = "", None
        account_panel = None
        if obj is not None:
            u = obj.user
            account_panel = {"user": u, "is_gl": bool(u and is_gl(u)),
                             "suggest": obj.email.split("@")[0] if obj.email else ""}
        if panel and form is None:
            form = f.PartnerForm(instance=obj)
        return render(request, self.template_name, {
            "title": "人员管理", "rows": self._rows(request), "panel": panel, "object": obj,
            "form": form, "account_panel": account_panel,
            "filters": [
                {"name": "identity", "label": "身份", "type": "select", "value": request.GET.get("identity", ""),
                 "options": [(i.value, i.label) for i in m.Partner.Identity]},
                {"name": "active", "label": "在职", "type": "select", "value": request.GET.get("active", ""),
                 "options": [("1", "在职"), ("0", "离职")]},
            ],
        })


# ---------------------------------------------------------------- 固定费用


class ExpensePage(LoginRequiredMixin, View):
    """固定费用：列表 + 内联的新增/编辑面板，删除在页内确认。"""

    template_name = "core/expense_list.html"

    def get(self, request):
        return self._render(request)

    def post(self, request):
        _require_edit(request)
        action = request.POST.get("action") or "save"
        if action == "social":
            # 计提社保：按月在册参保人员自动生成公司列支的社保公积金费用（原“月度结算”功能）
            raw = (request.POST.get("month") or "").strip()
            try:
                year, month = int(raw[:4]), int(raw[5:7])
                dt.date(year, month, 1)
            except (ValueError, IndexError):
                messages.error(request, "计提月份不正确")
                return redirect("expense_list")
            if svc.quarter_settled(dt.date(year, month, 1)):
                messages.error(request, f"{year}年{month}月所在季度已分红结算，不能再计提，需先冲正该季度")
                return redirect("expense_list")
            svc.post_monthly_social(year, month)
            messages.success(request, f"已预提 {year}年{month}月社保公积金")
            return redirect("expense_list")
        pk = request.POST.get("pk") or ""
        obj = get_object_or_404(m.FixedExpense, pk=pk) if pk.isdigit() else None
        if action == "delete":
            if obj is None:
                messages.error(request, "要删除的费用不存在")
            elif obj.auto:
                messages.error(request, "系统生成的社保公积金费用不能手工删除")
            elif svc.quarter_settled(obj.date):
                messages.error(request, "该季度已分红结算，不能删除")
            else:
                obj.delete()
                messages.success(request, "已删除该费用")
            return redirect("expense_list")
        if obj is not None and obj.auto:
            messages.error(request, "系统生成的社保公积金费用不能手工修改")
            return redirect("expense_list")
        form = f.FixedExpenseForm(request.POST, instance=obj)
        if form.is_valid():
            form.save()
            messages.success(request, "已保存")
            return redirect("expense_list")
        return self._render(request, form=form, panel="edit" if obj else "new", obj=obj)

    def _settled(self):
        if not hasattr(self, "_settled_quarters"):  # 一次查完，避免每行查一次
            self._settled_quarters = {(s.year, s.quarter) for s in m.DividendSettlement.objects.filter(reversed=False)}
        return self._settled_quarters

    def lock_reason(self, obj):
        if obj.auto:
            return "系统生成"
        if (obj.date.year, (obj.date.month - 1) // 3 + 1) in self._settled():
            return "已结算锁定"
        return None

    def _rows(self, request):
        qs = m.FixedExpense.objects.all()
        if request.GET.get("category"):
            qs = qs.filter(category=request.GET["category"])
        start, end = _parse_date(request.GET.get("start")), _parse_date(request.GET.get("end"))
        if start:
            qs = qs.filter(date__gte=start)
        if end:
            qs = qs.filter(date__lte=end)
        gl = can_edit(request.user)
        rows = []
        for obj in qs.order_by("-date", "-id"):
            rows.append({"obj": obj, "locked": self.lock_reason(obj) if gl else None})
        return rows

    def _render(self, request, form=None, panel=None, obj=None):
        gl = can_edit(request.user)
        panel = panel or request.GET.get("panel") or ""
        pk = request.GET.get("pk") or ""
        if panel == "edit" and pk.isdigit() and obj is None:
            obj = get_object_or_404(m.FixedExpense, pk=pk)
        if panel not in ("new", "edit") or not gl:
            panel, obj = "", None
        if panel == "edit" and obj is not None and obj.auto:
            panel, obj = "", None
        if panel and form is None:
            form = f.FixedExpenseForm(instance=obj)
        return render(request, self.template_name, {
            "title": "固定费用", "rows": self._rows(request), "panel": panel, "object": obj, "form": form,
            "hint": ("系统生成的社保公积金费用不能手工修改。所在季度已结算的费用已锁定，"
                     "需要修改请先到“季度结算”冲正该季度。"),
            "filters": [
                {"name": "category", "label": "类别", "type": "select", "value": request.GET.get("category", ""),
                 "options": [(c.value, c.label) for c in m.FixedExpense.Category]},
                {"name": "start", "label": "起始日期", "type": "date", "value": request.GET.get("start", "")},
                {"name": "end", "label": "截止日期", "type": "date", "value": request.GET.get("end", "")},
            ],
        })


# ---------------------------------------------------------------- 分配规则


class RulePage(LoginRequiredMixin, View):
    """分配规则：列表 + 内联的主从表编辑面板（分配规则 + 贡献人角色），删除在页内确认。"""

    template_name = "core/rule_list.html"

    def get(self, request):
        return self._render(request)

    def post(self, request):
        _require_gl(request)
        action = request.POST.get("action") or "save"
        pk = request.POST.get("pk") or ""
        obj = get_object_or_404(m.Rule, pk=pk) if pk.isdigit() else None
        if action == "delete":
            if obj is None:
                messages.error(request, "要删除的分配规则不存在")
            elif m.Project.objects.filter(rule=obj).exists():
                messages.error(request, f"分配规则“{obj}”已被项目使用，不能删除")
                return redirect(f"{reverse('rule_list')}?panel=edit&pk={obj.pk}")
            else:
                obj.delete()
                messages.success(request, "已删除分配规则")
            return redirect("rule_list")
        form = f.RuleForm(request.POST, instance=obj)
        fs = f.RoleFormSet(request.POST, instance=obj or m.Rule(), prefix="roles")
        if form.is_valid():
            inst = form.save(commit=False)
            fs.instance = inst
            if fs.is_valid():
                try:
                    with transaction.atomic():
                        inst.save()
                        form.save_m2m()
                        fs.save()
                except ProtectedError:
                    messages.error(request, "有角色已被项目的分工或过账记录引用，不能删除；可以把它的新比例设为 0")
                else:
                    messages.success(request, "已保存")
                    return redirect("rule_list")
        return self._render(request, form=form, formsets=[("贡献人角色", fs)],
                            panel="edit" if obj else "new", obj=obj)

    def _render(self, request, form=None, formsets=None, panel=None, obj=None):
        gl = is_gl(request.user)
        panel = panel or request.GET.get("panel") or ""
        pk = request.GET.get("pk") or ""
        if panel == "edit" and pk.isdigit() and obj is None:
            obj = get_object_or_404(m.Rule, pk=pk)
        if panel not in ("new", "edit") or not gl:
            panel, obj = "", None
        if panel and form is None:
            form = f.RuleForm(instance=obj)
            formsets = [("贡献人角色", f.RoleFormSet(instance=obj or m.Rule(), prefix="roles"))]
        q = (request.GET.get("q") or "").strip()
        qs = m.Rule.objects.prefetch_related("roles")
        if q:
            qs = qs.filter(name__icontains=q)
        rows = []
        for r in qs:
            r.roles_text = "，".join(f"{x.name} {pct(x.ratio)}" + ("（含工资）" if x.includes_salary else "")
                                    for x in r.roles.all())
            rows.append(r)
        return render(request, self.template_name, {
            "title": "分配规则", "rows": rows, "panel": panel, "object": obj, "form": form,
            "formsets": formsets or [], "q": q,
            "filters": [{"name": "q", "label": "规则名称", "type": "text", "value": q}],
            "hint": "修改规则后，已过账的项目在下次保存时按新规则重算并追加差额。"
                    "股东比例 + 各角色比例合计应等于 1（比例填小数，0.1 表示 10%）。",
        })


# ---------------------------------------------------------------- 项目管理


class ProjectPage(LoginRequiredMixin, EditPageGuard, View):
    """项目管理（管理页）：固定可编辑，仅 admin/GP 可进入。

    页面内容由类属性固定，不随访问者角色变形。只读查询页（ProjectViewPage）
    复用同一套渲染与动作，只关掉写操作并改用只读模板。
    """

    template_name = "core/project_list.html"
    list_url_name = "project_list"
    title = "项目管理"
    readonly = False
    allowed_panels = ("new", "new_fixed", "new_usage", "edit", "members", "detail", "delete", "payment")

    def get(self, request):
        return self._render(request)

    def _row_extra(self, request, project, stages):
        """子类可覆盖：为列表行追加补充字段（默认无）。"""
        return {}

    @staticmethod
    def _reminder_stage(project):
        """回款提示阶段：下一未到账阶段（有计划日期优先，按日期、序号排序）。"""
        unpaid = [s for s in project.stages.all() if not s.received_date]
        return min(unpaid, key=lambda s: (s.planned_date is None, s.planned_date or dt.date.max, s.seq),
                   default=None)

    def post(self, request):
        _require_edit(request)
        action = request.POST.get("action") or "save"
        if action == "payment_new":
            return self._payment_new(request)
        pk = request.POST.get("pk") or ""
        obj = get_object_or_404(m.Project.objects.select_related("rule"), pk=pk) if pk.isdigit() else None
        if action == "save":
            return self._save(request, obj)
        if obj is None:
            messages.error(request, "请先选择要操作的项目")
            return redirect(self.list_url_name)
        if action == "payment":
            return self._payment(request, obj)
        if action == "sync":
            return self._sync(request, obj)
        if action == "delete":
            if m.AccountEntry.objects.filter(stage__project=obj).exists():
                messages.error(request, "项目已有过账记录，不能删除。")
            else:
                obj.delete()
                messages.success(request, "已删除项目")
            return redirect(self.list_url_name)
        return self._members(request, obj, action)

    def _save(self, request, obj):
        # 按合同类型路由到各自的表单：提交带 mode（新面板），老提交按项目或 billing_mode 兜底
        mode = (request.POST.get("mode") or "").strip()
        if mode not in dict(m.Project.BillingMode.choices):
            mode = obj.billing_mode if obj else (request.POST.get("billing_mode") or m.Project.BillingMode.FIXED)
        form = (f.UsageProjectForm if mode == m.Project.BillingMode.USAGE else f.FixedProjectForm)(
            request.POST, instance=obj)
        fs = f.StageFormSet(request.POST, instance=obj or m.Project(), prefix="stages") \
            if mode == m.Project.BillingMode.FIXED else None
        if form.is_valid():
            inst = form.save(commit=False)
            inst.billing_mode = mode
            if fs is not None:
                fs.instance = inst
                if not fs.is_valid():
                    return self._render(request, form=form, formsets=[("付款阶段", fs)],
                                        panel="edit" if obj else "new_fixed", obj=obj)
            with transaction.atomic():
                inst.save()
                form.save_m2m()
                if fs is not None:
                    fs.save()
                # 固定项目的合同额/居间费、随量项目的优先额度都会影响分配，统一重算
                svc.repost_project(inst)
            messages.success(request, "已保存")
            return redirect(self.list_url_name)
        return self._render(request, form=form, formsets=[("付款阶段", fs)] if fs is not None else [],
                            panel="edit" if obj else f"new_{mode}", obj=obj)

    def _payment(self, request, project):
        form = f.PaymentForm(request.POST, project=project)
        if form.is_valid():
            with transaction.atomic():
                stage = form.save()
                # 优先贡献分配额度按累计回款分配，改某一期到账会影响后面阶段，整体重算
                svc.repost_project(stage.project)
            messages.success(request,
                             f"已登记 {stage.project.code} 第{stage.seq}期回款 "
                             f"{form.cleaned_data['received_amount']:,.2f}，贡献收益已重算")
            return redirect(self.list_url_name)
        return self._render(request, form=form, panel="payment", obj=project)

    def _payment_new(self, request):
        """工具栏“新增回款”：人工选项目与阶段后登记到账（用于系统没有提醒的回款）。"""
        form = f.ProjectPaymentForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                stage = form.save()
                svc.repost_project(stage.project)
            messages.success(request,
                             f"已登记 {stage.project.code} 第{stage.seq}期回款 "
                             f"{form.cleaned_data['received_amount']:,.2f}，贡献收益已重算")
            return redirect(self.list_url_name)
        return self._render(request, form=form, panel="payment_new")

    def _sync(self, request, project):
        """随量项目：立即向周边系统拉取某期间的应收款（只写计划付款金额）。"""
        if project.billing_mode != m.Project.BillingMode.USAGE:
            messages.error(request, "只有随量计量项目才能向周边系统拉取应收款")
            return self._render(request, panel="edit", obj=project)
        period = (request.POST.get("period") or "").strip() or svc.previous_period(project.usage_cycle)
        log = usage_sync.sync_project(project, period)
        if log.result == m.UsageSyncLog.Result.OK:
            messages.success(request, f"已同步 {project.code} {log.period_key}：{log.message}")
        elif log.result == m.UsageSyncLog.Result.SKIPPED:
            messages.info(request, f"{project.code} {log.period_key} 未同步：{log.message}")
        else:
            messages.error(request, f"{project.code} {log.period_key} 同步失败：{log.message}")
        return self._render(request, panel="edit", obj=project)

    def _members(self, request, project, action):
        S = m.ProjectAssignment.Status
        if any(svc.quarter_settled(s.received_date) for s in project.stages.exclude(received_date=None)):
            messages.error(request, "该项目已到账阶段所在季度已结算，需先冲正该季度才能调整成员")
            return self._render(request, panel="members", obj=project)
        if action == "member_remove":
            member = project.assignments.filter(pk=request.POST.get("assignment")).first()
            if member is None:
                messages.error(request, "成员不存在")
            else:
                label = f"{member.partner}（{member.role.name}）"
                with transaction.atomic():
                    member.delete()
                    svc.repost_project(project)
                messages.success(request, f"已移除成员 {label}，已到账阶段的分配已重算")
            return self._render(request, panel="members", obj=project)
        form = f.ProjectMemberForm(request.POST, project=project)
        if not form.is_valid():
            return self._render(request, panel="members", obj=project, member_form=form)
        role, partner, percent = form.cleaned_data["role"], form.cleaned_data["partner"], form.cleaned_data["percent"]
        old = project.assignments.filter(role=role, partner=partner).first()
        if old and old.status == S.CONFIRMED:
            messages.error(request, f"{partner} 已在角色“{role.name}”中")
            return self._render(request, panel="members", obj=project, member_form=form)
        used = sum((a.percent for a in project.assignments.filter(role=role, status=S.CONFIRMED)), Decimal(0))
        if used + percent > Decimal(1):
            messages.error(request, f"角色“{role.name}”已分配 {used}，加上本次 {percent} 不得超过 1")
            return self._render(request, panel="members", obj=project, member_form=form)
        with transaction.atomic():
            if old:  # 申请中/已拒绝/已撤回的记录直接改为已确认
                old.percent, old.status = percent, S.CONFIRMED
                old.source, old.confirmed_by = m.ProjectAssignment.Source.ASSIGNED, request.user
                old.save()
            else:
                m.ProjectAssignment.objects.create(
                    project=project, role=role, partner=partner, percent=percent, status=S.CONFIRMED,
                    source=m.ProjectAssignment.Source.ASSIGNED, confirmed_by=request.user,
                )
            svc.repost_project(project)
        messages.success(request, f"已添加成员 {partner}（{role.name} {percent}），已到账阶段的分配已重算")
        return self._render(request, panel="members", obj=project)

    def _render(self, request, form=None, formsets=None, panel=None, obj=None, member_form=None):
        panel = panel or request.GET.get("panel") or ""
        pk = request.GET.get("pk") or ""
        if panel not in self.allowed_panels:
            panel, obj = "", None
        if pk.isdigit() and obj is None and panel and panel != "new":
            obj = get_object_or_404(m.Project.objects.select_related("rule"), pk=pk)
        if panel == "new":
            obj = None

        qs = m.Project.objects.select_related("rule").prefetch_related("stages", "rule__roles").order_by("-id")
        q = (request.GET.get("q") or "").strip()
        if q:
            qs = qs.filter(Q(code__icontains=q) | Q(name__icontains=q))
        rule = request.GET.get("rule") or ""
        if rule.isdigit():
            qs = qs.filter(rule_id=int(rule))
        billing = request.GET.get("billing") or ""
        if billing in dict(m.Project.BillingMode.choices):
            qs = qs.filter(billing_mode=billing)
        rows = []
        for project in qs:
            stages = list(project.stages.all())
            # 实际分配比例（公司:贡献）：公司=全体股东比例，贡献=各角色比例合计
            company_pct = (project.rule.shareholder_ratio or Decimal(0)) * Decimal(100)
            contrib_pct = sum((r.ratio for r in project.rule.roles.all()), Decimal(0)) * Decimal(100)
            row = {
                "project": project, "stages": stages,
                "received": sum((s.received_amount for s in stages if s.received_date), Decimal(0)),
                "rule_company_pct": company_pct, "rule_contrib_pct": contrib_pct,
            }
            row.update(self._row_extra(request, project, stages))
            rows.append(row)

        ctx = {"title": self.title, "readonly": self.readonly, "rows": rows, "q": q, "panel": panel, "object": obj,
               "filters": [
                   {"name": "q", "label": "项目编号或名称", "type": "text", "value": q},
                   {"name": "rule", "label": "分配规则", "type": "select", "value": rule,
                    "options": [(str(r.pk), r.name) for r in m.Rule.objects.order_by("name")]},
                   {"name": "billing", "label": "项目", "type": "select", "value": billing,
                    "options": [(m.Project.BillingMode.FIXED, "固定项目"),
                                (m.Project.BillingMode.USAGE, "随量项目")]},
               ]}
        if panel in ("new", "new_fixed", "new_usage", "edit"):
            if form is None:
                if obj is not None:
                    mode = obj.billing_mode
                elif panel == "new_usage":
                    mode = m.Project.BillingMode.USAGE
                elif panel == "new_fixed":
                    mode = m.Project.BillingMode.FIXED
                else:
                    mode = ""  # panel=new：先选择合同类型
            else:  # 校验失败回显：按提交的 mode（新面板）或项目原值
                mode = (request.POST.get("mode") or getattr(obj, "billing_mode", None)
                        or request.POST.get("billing_mode") or m.Project.BillingMode.FIXED)
            if mode:
                if form is None:
                    form = (f.UsageProjectForm if mode == m.Project.BillingMode.USAGE
                            else f.FixedProjectForm)(instance=obj)
                    if mode == m.Project.BillingMode.FIXED:
                        formsets = [("付款阶段", f.StageFormSet(instance=obj or m.Project(), prefix="stages"))]
                if mode == m.Project.BillingMode.USAGE:
                    hint = ("随量项目没有合同额和居间费：收款 = 业务流水 × 随量比例，由周边系统按期拉取；"
                            "项目编号自动生成（P001 起顺延）。")
                else:
                    hint = ("项目编号自动生成（P001 起顺延），阶段序号按行顺序自动编号；"
                            "各阶段计划金额合计应等于合同额，到账后自动记入贡献人账户。")
                ctx.update(form=form, formsets=formsets or [], form_mode=mode,
                           sync_default_period=svc.previous_period(obj.usage_cycle) if obj else "", hint=hint)
        elif panel == "members" and obj is not None:
            S = m.ProjectAssignment.Status
            members = list(obj.assignments.filter(status=S.CONFIRMED).select_related("role", "partner"))
            roles = []
            for role in obj.rule.roles.all():
                used = sum((a.percent for a in members if a.role_id == role.id), Decimal(0))
                roles.append({"role": role, "used": used, "left": Decimal(1) - used})
            ctx.update(members=members, roles=roles, member_form=member_form or f.ProjectMemberForm(project=obj),
                       hint="角色内占比填小数（0.6 表示 60%）；同一角色的占比合计不得超过 1，未分配的部分并入股东池。"
                            "增减成员后自动重算已到账阶段的分配。")
        elif panel == "detail" and obj is not None:
            ctx.update(project_detail_ctx(request, obj))
        elif panel == "payment" and obj is not None:
            fixed_stage = self._reminder_stage(obj)
            if form is None:
                form = (f.PaymentForm(project=obj, fixed_stage=fixed_stage) if fixed_stage
                        else f.PaymentForm(project=obj))
            hint = ("按回款提示登记下一待回款阶段：金额默认填入计划未收余额，可修改；保存后自动重算贡献人账户。"
                    if fixed_stage else
                    "该项目所有阶段均已到账，如为更正可选阶段修改；保存后自动重算贡献人账户。")
            ctx.update(payment_form=form, fixed_stage=fixed_stage, hint=hint)
        elif panel == "payment_new" and self.list_url_name == "payment_list":
            ctx.update(payment_new_form=form or f.ProjectPaymentForm(),
                       hint="人工录入项目与付款阶段后登记到账金额和日期，用于系统没有提醒的回款（如补录、临时来款）；"
                            "保存后自动重算贡献人账户。")
        return render(request, self.template_name, ctx)


class PaymentPage(ProjectPage):
    """回款管理（管理页）：标准回款记录管理（增删改查），仅 admin/GP 可进入。

    工具栏“新增回款”人工选项目与阶段登记到账；行内“编辑”改到账金额/日期，“删除”清空到账。
    """

    template_name = "core/payment_list.html"
    list_url_name = "payment_list"
    title = "回款管理"
    allowed_panels = ("payment", "payment_new")

    def _render(self, request, form=None, formsets=None, panel=None, obj=None, member_form=None):
        panel = panel or request.GET.get("panel") or ""
        pk = request.GET.get("pk") or ""
        if panel not in self.allowed_panels:
            panel, obj = "", None
        if pk.isdigit() and obj is None and panel == "payment":
            obj = get_object_or_404(m.Project.objects.select_related("rule"), pk=pk)
        start = _parse_date(request.GET.get("start"))
        end = _parse_date(request.GET.get("end"))
        q = (request.GET.get("q") or "").strip()
        billing = request.GET.get("billing") or ""
        stages = (m.PaymentStage.objects.exclude(received_date=None)
                  .select_related("project", "project__rule")
                  .order_by("-received_date", "project__code", "-seq"))
        if start:
            stages = stages.filter(received_date__gte=start)
        if end:
            stages = stages.filter(received_date__lte=end)
        if q:
            stages = stages.filter(Q(project__code__icontains=q) | Q(project__name__icontains=q))
        if billing in dict(m.Project.BillingMode.choices):
            stages = stages.filter(project__billing_mode=billing)
        rows, total = [], Decimal(0)
        seen_projects = {}
        for s in stages:
            rows.append({"stage": s, "project": s.project})
            total += s.received_amount
            seen_projects.setdefault(s.project_id, s.project)
        details = [{"project": p, "detail": project_detail_ctx(request, p)} for p in seen_projects.values()]
        ctx = {
            "title": self.title, "readonly": self.readonly, "panel": panel, "object": obj,
            "rows": rows, "total": total, "count": len(rows), "start": start, "end": end,
            "details": details,
            "filters": [
                {"name": "q", "label": "项目编号或名称", "type": "text", "value": q},
                {"name": "billing", "label": "项目类型", "type": "select", "value": billing,
                 "options": [(m.Project.BillingMode.FIXED, "固定合同"),
                             (m.Project.BillingMode.USAGE, "随量计量")]},
            ],
        }
        if panel == "payment" and obj is not None:
            fixed_stage = None
            stage_param = request.GET.get("stage") or ""
            if stage_param.isdigit():
                fixed_stage = obj.stages.filter(pk=int(stage_param)).first()
            if fixed_stage is None:
                fixed_stage = self._reminder_stage(obj)
            if form is None:
                form = (f.PaymentForm(project=obj, fixed_stage=fixed_stage) if fixed_stage
                        else f.PaymentForm(project=obj))
            editing = bool(fixed_stage and fixed_stage.received_date)
            hint = ("编辑回款记录：修改该阶段的到账金额和到账日期，保存后自动重算贡献人账户。"
                    if editing else
                    ("按回款提示登记下一待回款阶段：金额默认填入计划未收余额，可修改；保存后自动重算贡献人账户。"
                     if fixed_stage else "该项目所有阶段均已到账，如为更正可选阶段修改；保存后自动重算贡献人账户。"))
            ctx.update(payment_form=form, fixed_stage=fixed_stage, editing=editing, hint=hint)
        elif panel == "payment_new":
            projects_meta = []
            for p in m.Project.objects.prefetch_related("stages").order_by("code"):
                projects_meta.append({
                    "id": p.pk, "mode": p.billing_mode,
                    "stages": [{"id": s.pk,
                                "label": f"第{s.seq}期{s.name or ''}（计划 {s.planned_amount}，已到账 {s.received_amount}）"}
                               for s in p.stages.all()],
                })
            ctx.update(payment_new_form=form or f.ProjectPaymentForm(),
                       payment_projects=projects_meta,
                       hint="固定合同：选项目后选择付款阶段录入到账金额与日期（按阶段回款）；"
                            "随量合同：选项目后填写计量期间（如 2026-11 / 2026-Q1）录入到账（随量回款），"
                            "期间已有阶段自动匹配，没有则按本次金额新建回款阶段；保存后自动重算贡献人账户。")
        return render(request, self.template_name, ctx)

    def post(self, request):
        action = request.POST.get("action") or ""
        if action == "payment_delete":
            _require_edit(request)
            pk = request.POST.get("stage") or ""
            stage = get_object_or_404(m.PaymentStage.objects.select_related("project"),
                                      pk=pk) if pk.isdigit() else None
            if stage is None:
                messages.error(request, "要删除的回款记录不存在")
            elif stage.received_date and svc.quarter_settled(stage.received_date):
                messages.error(request, "该回款所在季度已分红结算，需先到“股东分红”冲正后才能删除")
            else:
                with transaction.atomic():
                    stage.received_amount = Decimal(0)
                    stage.received_date = None
                    stage.save(update_fields=["received_amount", "received_date"])
                    svc.repost_project(stage.project)
                messages.success(request, f"已删除 {stage.project.code} 第{stage.seq}期回款记录，贡献收益已重算")
            return redirect(self.list_url_name)
        if action not in ("payment", "payment_new"):
            return redirect(self.list_url_name)
        return super().post(request)


class ReadOnlyPageMixin:
    """只读查询页：固定只读、关闭管理闸门、禁止一切写操作。

    页面内容由类属性固定（readonly），不随访问者角色变化；角色差异只体现在
    菜单里能否看到该页入口。
    """

    require_edit = False
    readonly = True
    allowed_panels = ()

    def post(self, request, *args, **kwargs):
        return HttpResponseForbidden("只读查询页不接受修改")


class ProjectViewPage(ReadOnlyPageMixin, ProjectPage):
    """项目查询：固定只读的项目列表（对应菜单“项目查询”）。"""

    list_url_name = "project_view"
    title = "项目查询"

    def _row_extra(self, request, project, stages):
        # 只读页无面板机制，详情以行内弹窗展示
        return {"detail": project_detail_ctx(request, project)}


class PaymentViewPage(LoginRequiredMixin, ReadOnlyPageMixin, View):
    """回款查询：固定只读的回款记录查询页（每个已到账的付款阶段一条记录）。

    支持按到账日期区间、项目关键字、项目类型筛选；只读、不接受任何写操作。
    """

    def get(self, request):
        start, end = _period(request)
        q = (request.GET.get("q") or "").strip()
        billing = request.GET.get("billing") or ""
        stages = (m.PaymentStage.objects.exclude(received_date=None)
                  .filter(received_date__gte=start, received_date__lte=end)
                  .select_related("project", "project__rule")
                  .order_by("-received_date", "project__code", "-seq"))
        if q:
            stages = stages.filter(Q(project__code__icontains=q) | Q(project__name__icontains=q))
        if billing in dict(m.Project.BillingMode.choices):
            stages = stages.filter(project__billing_mode=billing)
        rows = []
        total = Decimal(0)
        seen_projects = {}
        for s in stages:
            rows.append({"stage": s, "project": s.project})
            total += s.received_amount
            seen_projects.setdefault(s.project_id, s.project)
        details = [{"project": p, "detail": project_detail_ctx(request, p)} for p in seen_projects.values()]
        return render(request, "core/payment_view.html", {
            "title": "回款查询", "start": start, "end": end, "rows": rows,
            "total": total, "count": len(rows), "details": details,
            "filters": [
                {"name": "q", "label": "项目编号或名称", "type": "text", "value": q},
                {"name": "billing", "label": "项目类型", "type": "select", "value": billing,
                 "options": [(m.Project.BillingMode.FIXED, "固定合同"),
                             (m.Project.BillingMode.USAGE, "随量计量")]},
            ],
        })


class ProjectProgressCreate(LoginRequiredMixin, View):
    """发起人或 GL 登记项目进展（页内表单提交，提交后回到原页面）。"""

    def post(self, request, pk):
        project = get_object_or_404(m.Project, pk=pk)
        me = person_of(request.user)
        if not (can_edit(request.user) or (me and project.initiator_id == me.id)):
            return HttpResponseForbidden("只有项目发起人或管理员/GP 可以登记进展")
        content = (request.POST.get("content") or "").strip()
        if not content:
            messages.error(request, "请填写进展内容")
        else:
            m.ProjectProgress.objects.create(
                project=project, date=_parse_date(request.POST.get("date")) or dt.date.today(),
                content=content[:300], milestone=bool(request.POST.get("milestone")), author=request.user)
            messages.success(request, "已登记进展")
        return redirect(_back(request, "project_list"))


# ---------------------------------------------------------------- 项目参与动作（POST 后回到原页面）


class AssignmentDecision(LoginRequiredMixin, View):
    """审批或撤回角色申请：发起人/GL 可通过或拒绝，申请人可撤回。"""

    def post(self, request, pk):
        a = get_object_or_404(m.ProjectAssignment.objects.select_related("project", "role", "partner"), pk=pk)
        me = person_of(request.user)
        action = request.POST.get("action")
        back = redirect(_back(request, "my_account"))
        S = m.ProjectAssignment.Status
        if action == "withdraw":
            if not me or a.partner_id != me.id:
                return HttpResponseForbidden("只能撤回自己的申请")
            if a.status != S.PENDING:
                messages.error(request, "只有申请中的记录可以撤回")
                return back
            a.status = S.WITHDRAWN
            a.save(update_fields=["status"])
            messages.success(request, "已撤回申请")
            return back
        if not (can_edit(request.user) or (me and a.project.initiator_id == me.id)):
            return HttpResponseForbidden("只有项目发起人或管理员/GP 可以审批")
        if a.status != S.PENDING:
            messages.error(request, "该申请已处理")
            return back
        if action == "reject":
            a.status, a.confirmed_by = S.REJECTED, request.user
            a.save(update_fields=["status", "confirmed_by"])
            messages.success(request, f"已拒绝 {a.partner} 的申请")
            return back
        if action != "approve":
            messages.error(request, "未知操作")
            return back
        confirmed = sum((x.percent for x in a.project.assignments.filter(role=a.role, status=S.CONFIRMED)), Decimal(0))
        if confirmed + a.percent != Decimal(1):
            messages.error(request, f"角色“{a.role.name}”已确认占比 {confirmed}，加上本次 {a.percent} 合计必须等于 1，"
                                    "请先让申请人调整或由 GL 在编辑面板调整后再通过")
            return back
        if any(svc.quarter_settled(s.received_date) for s in a.project.stages.exclude(received_date=None)):
            messages.error(request, "该项目已到账阶段所在季度已结算，需先冲正该季度才能调整分工")
            return back
        a.status, a.confirmed_by = S.CONFIRMED, request.user
        a.save(update_fields=["status", "confirmed_by"])
        svc.repost_project(a.project)
        messages.success(request, f"已通过 {a.partner} 的申请，分工已生效并重算已到账阶段的分配")
        return back


class ProjectApproveView(LoginRequiredMixin, View):
    """管理员或 GP 审核发起人提交的项目，或调整项目状态（页内表单提交，提交后回到原页面）。"""

    def post(self, request, pk):
        if not can_edit(request.user):
            raise PermissionDenied
        project = get_object_or_404(m.Project, pk=pk)
        S = m.Project.Status
        new = {"approve": S.ACTIVE, "done": S.DONE, "archive": S.ARCHIVED, "reopen": S.ACTIVE}.get(
            request.POST.get("action"))
        if new is None:
            messages.error(request, "未知操作")
        else:
            project.status = new
            project.save(update_fields=["status"])
            messages.success(request, f"项目状态已改为“{project.get_status_display()}”")
        return redirect(_back(request, "project_list"))


# ---------------------------------------------------------------- 我的账户


class MyAccount(LoginRequiredMixin, View):
    """我的账户（默认主页）：余额与流水、我的项目（页内看分配）、可申请加入的项目、
    我的申请、待我审批；发起项目也在本页内联。"""

    template_name = "core/my_account.html"

    def get(self, request):
        return self._render(request)

    def post(self, request):
        action = request.POST.get("action") or ""
        if action == "initiate":
            return self._initiate(request)
        if action == "apply":
            return self._apply(request)
        messages.error(request, "未知操作")
        return redirect("my_account")

    def _initiate(self, request):
        p = person_of(request.user)
        if p is None:
            messages.error(request, "当前账号没有关联人员，无法发起项目")
            return redirect("my_account")
        form = f.ProjectInitiateForm(request.POST)
        inst = m.Project()
        if form.is_valid():
            inst = form.save(commit=False)
            inst.initiator, inst.status = p, m.Project.Status.PENDING
        fs = f.StagePlanFormSet(request.POST, instance=inst, prefix="stages")
        if form.is_valid() and fs.is_valid():
            with transaction.atomic():
                inst.save()
                fs.instance = inst
                fs.save()
            messages.success(request, f"已发起项目 {inst.code}，等待 GL 审核")
            return redirect("my_account")
        return self._render(request, panel="initiate", init_form=form, init_fs=fs)

    def _apply(self, request):
        p = person_of(request.user)
        pk = request.POST.get("project") or ""
        project = m.Project.objects.select_related("rule").filter(pk=pk).first() if pk.isdigit() else None
        back = redirect("my_account")
        if p is None or project is None:
            messages.error(request, "当前账号没有关联人员，无法申请")
            return back
        if project.status != m.Project.Status.ACTIVE:
            messages.error(request, "该项目当前不接受申请")
            return back
        if project.initiator_id == p.id:
            messages.error(request, "这是你自己发起的项目")
            return back
        role_id = request.POST.get("role") or ""
        role = project.rule.roles.filter(pk=role_id).first() if role_id.isdigit() else None
        if role is None:
            messages.error(request, "请选择角色")
            return back
        try:
            percent = Decimal(request.POST.get("percent") or "0")
        except InvalidOperation:
            percent = Decimal(0)
        if not Decimal(0) < percent <= Decimal(1):
            messages.error(request, "角色内占比应大于 0 且不超过 1（0.6 表示 60%）")
            return back
        S = m.ProjectAssignment.Status
        a = m.ProjectAssignment.objects.filter(project=project, partner=p, role=role).first()
        if a and a.status in (S.PENDING, S.CONFIRMED):
            messages.error(request, "该角色你已经申请过或已确认")
            return back
        note = (request.POST.get("note") or "")[:200]
        if a:
            a.status, a.source, a.percent, a.note, a.confirmed_by = S.PENDING, m.ProjectAssignment.Source.CLAIM, percent, note, None
            a.save()
        else:
            m.ProjectAssignment.objects.create(project=project, partner=p, role=role, percent=percent,
                                               status=S.PENDING, source=m.ProjectAssignment.Source.CLAIM, note=note)
        messages.success(request, f"已申请加入 {project.code}（{role.name}），等待发起人确认")
        return back

    TABS = ("overview", "projects", "ledger", "rank")

    def _render(self, request, panel=None, init_form=None, init_fs=None):
        p = person_of(request.user)
        panel = panel or request.GET.get("panel") or ""
        if p is None:
            return render(request, self.template_name, {"title": "我的主页", "partner": None, "panel": ""})
        today = dt.date.today()
        start = _parse_date(request.GET.get("start"))
        end = _parse_date(request.GET.get("end"))
        tab = request.GET.get("tab") if request.GET.get("tab") in self.TABS else ""
        if not tab:
            tab = "ledger" if (start or end) else ("projects" if panel else "overview")
        year_end = dt.date(today.year, 12, 31)  # 季度分红记在季末，提前结算时日期可能晚于今天
        rep = svc.partner_report(p, dt.date(2000, 1, 1), max(today, year_end))
        year_rep = svc.partner_report(p, dt.date(today.year, 1, 1), year_end)
        S = m.ProjectAssignment.Status
        mine = list(p.projectassignment_set.select_related("project__rule", "role").order_by("-id"))
        joined = {a.project_id for a in mine if a.status in (S.PENDING, S.CONFIRMED)}
        initiated = set(m.Project.objects.filter(initiator=p).values_list("id", flat=True))
        mine_ids = joined | initiated
        my_projects = []
        for prj in m.Project.objects.filter(id__in=mine_ids).select_related("rule").order_by("-id"):
            my_projects.append({
                "project": prj, "initiator": prj.initiator_id == p.id,
                "roles": [a for a in mine if a.project_id == prj.id and a.status in (S.PENDING, S.CONFIRMED)],
                "progress": prj.progress.first(), "contribution": rep["by_project"].get(prj, Decimal(0)),
                # 统一口径占比：我的贡献收益 ÷ 项目累计回款（“角色内占比”只是角色内部拆分权重）
                "share": svc.my_project_share(prj, p),
            })
        open_projects = list(
            m.Project.objects.filter(status=m.Project.Status.ACTIVE)
            .exclude(id__in=mine_ids).select_related("rule").prefetch_related("rule__roles").order_by("-id")
        )
        for prj in open_projects:
            prj.role_list = list(prj.rule.roles.all())
        my_requests = [a for a in mine if a.status in (S.PENDING, S.REJECTED, S.WITHDRAWN)]
        to_review = list(m.ProjectAssignment.objects.filter(project__initiator=p, status=S.PENDING)
                         .select_related("project", "role", "partner"))

        # 收益来源（按项目，累计贡献收益）
        sources = sorted(((prj, amt) for prj, amt in rep["by_project"].items() if amt), key=lambda x: -x[1])
        src_max = max([abs(a) for _, a in sources] or [0]) or 1

        # 近 12 个月收益趋势：本人 vs 全员人均
        trend = svc.monthly_income(p, 12, today)
        avg = svc.monthly_income(None, 12, today)
        # 正值画在零轴上方，负值（亏损分摊）画在零轴下方
        pos_peak = max([max(max(t["contribution"], 0) + max(t["dividend"], 0), a["total"], Decimal(0))
                        for t, a in zip(trend, avg)] or [0])
        neg_peak = max([-min(t["dividend"], 0) - min(t["contribution"], 0) for t in trend] or [0])
        scale = (pos_peak + neg_peak) or 1
        chart = {"pos": int(pos_peak * 100 / scale) if pos_peak else (0 if neg_peak else 100),
                 "neg": int(neg_peak * 100 / scale)}
        for t, a in zip(trend, avg):
            t["h_c"] = int(max(t["contribution"], 0) * 100 / (pos_peak or 1))
            t["h_d"] = int(max(t["dividend"], 0) * 100 / (pos_peak or 1))
            t["h_neg"] = int((-min(t["dividend"], 0) - min(t["contribution"], 0)) * 100 / (neg_peak or 1))
            t["avg"] = a["total"]
            t["h_avg"] = int(max(a["total"], 0) * 100 / (pos_peak or 1))

        # 我在全员中（激励）：本年 / 累计
        rng = "all" if request.GET.get("range") == "all" else "year"
        ranking = svc.income_ranking(None if rng == "all" else dt.date(today.year, 1, 1), max(today, year_end))
        pos = svc.my_position(ranking, p)
        anonymous = scope(request.user) == OWN  # 只看本人的账号：其他人匿名显示
        for r in ranking["rows"]:
            r["me"] = r["partner"].id == p.id
            r["label"] = r["partner"].name if (r["me"] or not anonymous) else f"成员 {r['rank']}"
        year_ranking = ranking if rng == "year" else svc.income_ranking(dt.date(today.year, 1, 1), year_end)
        year_pos = pos if rng == "year" else svc.my_position(year_ranking, p)

        ctx = {
            "title": "我的主页", "partner": p, "ledger": svc.ledger(p, start, end), "start": start, "end": end,
            "balance": svc.balance(p), "rep": rep, "year_rep": year_rep, "year": today.year,
            "withdraw_total": -sum(rep["withdrawals"].values()),
            "my_projects": my_projects, "open_projects": open_projects, "my_requests": my_requests,
            "to_review": to_review, "panel": panel, "tab": tab,
            "sources": [{"project": prj, "amount": a, "bar": int(abs(a) * 100 / src_max)} for prj, a in sources[:6]],
            "trend": trend, "chart": chart, "ranking": ranking, "pos": pos, "range": rng, "anonymous": anonymous,
            "year_pos": year_pos,
            "pending_count": len(to_review) + sum(1 for a in my_requests if a.status == S.PENDING),
        }
        if panel == "initiate":
            ctx["init_form"] = init_form or f.ProjectInitiateForm()
            ctx["init_fs"] = init_fs or f.StagePlanFormSet(instance=m.Project(), prefix="stages")
        elif panel == "detail":
            pk = request.GET.get("pk") or ""
            prj = m.Project.objects.select_related("rule").filter(pk=pk).first() if pk.isdigit() else None
            if prj is None:
                ctx["panel"] = ""
            elif scope(request.user) == OWN and prj.id not in mine_ids:
                messages.error(request, "只能查看自己发起或参与的项目")
                ctx["panel"] = ""
            else:
                ctx.update(project_detail_ctx(request, prj))
        return render(request, self.template_name, ctx)


# ---------------------------------------------------------------- 系统参数


class SettingPage(LoginRequiredMixin, View):
    """系统参数：常规参数、邮件设置、发送测试邮件，都在本页内联提交。"""

    template_name = "core/settings.html"

    def get(self, request, form=None, email_form=None):
        _require_gl(request)
        o = m.SystemSetting.get()
        return render(request, self.template_name, {
            "title": "系统参数",
            "form": form or f.SystemSettingForm(instance=o),
            "email_form": email_form or f.EmailSettingForm(instance=o),
            "hint": (f"提高缴费基数时，超额部分个人承担：社保 {o.social_self_rate}，公积金 {o.fund_self_rate}"
                     "（= 公司比例 + 个人比例）。"),
        })

    def post(self, request):
        _require_gl(request)
        o = m.SystemSetting.get()
        action = request.POST.get("action") or "general"
        if action == "email":
            email_form = f.EmailSettingForm(request.POST, instance=o)
            if email_form.is_valid():
                email_form.save()
                messages.success(request, "已保存邮件设置")
                return redirect("settings")
            return self.get(request, email_form=email_form)
        if action == "test_email":
            to = (request.POST.get("to") or "").strip()
            if not to:
                messages.error(request, "请填写收件邮箱")
            else:
                from . import mailer

                try:
                    info = mailer.send_test(to)
                except Exception as e:  # noqa: BLE001
                    messages.error(request, f"发送失败：{e}")
                else:
                    if not info["sent"]:
                        messages.error(request, "测试邮件未能发送：SMTP 服务器没有接收")
                    elif not info["is_smtp"]:
                        messages.warning(
                            request,
                            "未配置 SMTP 服务器：邮件只写入服务端日志，并未真正发出。"
                            "请先填写并保存“邮件设置”后再测试。",
                        )
                    else:
                        messages.success(
                            request,
                            f"测试邮件已通过 {info['host']}（{info['source']}）发送到 {to}，"
                            f"Message-ID：{info['message_id']}，请查收",
                        )
            return redirect("settings")
        form = f.SystemSettingForm(request.POST, instance=o)
        if form.is_valid():
            form.save()
            messages.success(request, "已保存常规参数")
            return redirect("settings")
        return self.get(request, form=form)


class AuditPage(LoginRequiredMixin, View):
    """审计日志：只读列表，自动记录登录/退出与关键业务数据的增删改（core/audit.py）。"""

    template_name = "core/audit_log.html"

    def get(self, request):
        _require_gl(request)
        logs = m.AuditLog.objects.all()
        action = request.GET.get("action") or ""
        model = request.GET.get("model") or ""
        q = (request.GET.get("q") or "").strip()
        start = _parse_date(request.GET.get("start"))
        end = _parse_date(request.GET.get("end"))
        if action:
            logs = logs.filter(action=action)
        if model:
            logs = logs.filter(model=model)
        if q:
            logs = logs.filter(Q(user_name__icontains=q) | Q(obj__icontains=q) | Q(note__icontains=q))
        if start:
            logs = logs.filter(at__date__gte=start)
        if end:
            logs = logs.filter(at__date__lte=end)
        models_used = list(
            m.AuditLog.objects.order_by("model").values_list("model", flat=True).distinct()
        )
        filters = [
            {"name": "action", "label": "动作", "type": "select", "value": action,
             "options": m.AuditLog.Action.choices},
            {"name": "model", "label": "对象类型", "type": "select", "value": model,
             "options": [(x, x) for x in models_used]},
            {"name": "q", "label": "操作人 / 对象 / 详情", "type": "text", "value": q},
            {"name": "start", "label": "开始日期", "type": "date", "value": request.GET.get("start") or ""},
            {"name": "end", "label": "结束日期", "type": "date", "value": request.GET.get("end") or ""},
        ]
        return render(request, self.template_name, {
            "title": "审计日志",
            "rows": logs[:500],  # 与其他列表页一致不分页，只展示最近 500 条，用筛选条件缩小范围
            "filters": filters,
        })


# ---------------------------------------------------------------- 权限设置


class PermissionPage(LoginRequiredMixin, View):
    """权限设置（仅 admin）：为每个登录账号分配可访问的菜单页面。

    只控制固定菜单的可见与页面访问；业务数据的编辑权限、数据范围仍按角色与系统参数。
    """

    template_name = "core/permission_list.html"

    def get(self, request):
        _require_gl(request)
        return self._render(request)

    def post(self, request):
        _require_gl(request)
        from django.contrib.auth.models import User

        pk = request.POST.get("pk") or ""
        u = get_object_or_404(User, pk=pk) if pk.isdigit() else None
        if u is None:
            messages.error(request, "请先选择要设置的用户")
            return redirect("permission_list")
        if u.is_superuser:
            messages.error(request, "超级管理员始终拥有全部菜单权限，无需配置")
            return redirect("permission_list")
        action = request.POST.get("action") or "save"
        if action == "reset":
            m.MenuPermission.objects.filter(user=u).delete()
            messages.success(request, f"已将 {u.get_username()} 恢复为按角色默认菜单权限")
            return redirect("permission_list")
        role_menus = default_menus(u)
        chosen = sorted({x for x in request.POST.getlist("menus") if x in role_menus})
        m.MenuPermission.objects.update_or_create(user=u, defaults={"menus": chosen})
        messages.success(request, f"已保存 {u.get_username()} 的菜单权限（{len(chosen)} 项）")
        return redirect("permission_list")

    @staticmethod
    def _role_label(u, person):
        """权限设置页展示的角色名：ADMIN / GP / LP / STUFF。"""
        return role_of(u)

    def _render(self, request):
        from django.contrib.auth.models import User

        rows = []
        perms = {mp.user_id: mp for mp in m.MenuPermission.objects.all()}
        for u in User.objects.select_related("partner").order_by("id"):
            person = getattr(u, "partner", None)
            mp = perms.get(u.pk)
            allowed = allowed_menus(u)
            role_menus = default_menus(u)
            rows.append({
                "user": u, "person": person, "role": self._role_label(u, person),
                "custom": bool(mp and mp.menus is not None), "is_super": u.is_superuser,
                "allowed": allowed, "role_menus": role_menus,
                "allowed_labels": [label for _, items in MENU_GROUPS for name, label in items if name in allowed],
            })
        panel = request.GET.get("panel") or ""
        target, groups_ui = None, []
        if panel == "perm" and (request.GET.get("pk") or "").isdigit():
            target = next((r for r in rows if r["user"].pk == int(request.GET["pk"])), None)
            if target is None:
                panel = ""
        if target:
            tu = target["user"]
            role_menus, eff = default_menus(tu), allowed_menus(tu)
            for gname, items in MENU_GROUPS:
                g_items = []
                for name, label in items:
                    if target["is_super"]:
                        g_items.append({"name": name, "label": label, "checked": name in eff,
                                        "disabled": True, "note": "超级管理员"})
                    elif name == "my_account" and name in role_menus:
                        g_items.append({"name": name, "label": label, "checked": True,
                                        "disabled": True, "note": "登录即可见"})
                    else:
                        ok_role = name in role_menus
                        g_items.append({"name": name, "label": label,
                                        "checked": (name in eff) if ok_role else False,
                                        "disabled": not ok_role,
                                        "note": "" if ok_role else "当前角色不可用"})
                groups_ui.append({"name": gname, "items": g_items})
        return render(request, self.template_name, {
            "title": "权限设置", "rows": rows, "panel": panel if target else "",
            "target": target if target else None, "groups_ui": groups_ui,
        })


# ---------------------------------------------------------------- 公司账户 / 项目账户


class CompanyAccount(LoginRequiredMixin, EditPageGuard, View):
    """公司账户（管理页）：当前余额 + 全口径入出记录（项目回款/固定费用/股东分红/月结分配等）。"""

    title = "公司账户"
    readonly = False

    def get(self, request, form=None, panel=None):
        # 全口径资金流水：入账＝项目回款、手工初始余额/调整、弥补前期亏损；出账＝固定费用、
        # 贡献分配（发给个人的贡献收益——股东/员工的工资等提取来自个人贡献所得，属个人
        # 账户内部流转，不在公司账户重复计支出）、股东分红、手工调整。
        # 季度结算的留存/弥补是内部结转（已体现在全口径余额里），不再重复计入。
        events = []

        def add(date, event, summary, inflow=Decimal(0), outflow=Decimal(0), seq=0, pk=0):
            events.append({"date": date, "event": event, "summary": summary,
                           "in": inflow, "out": outflow, "_sort": (date, seq, pk)})

        for s in (m.PaymentStage.objects.exclude(received_date=None)
                  .select_related("project").order_by("received_date", "project__code", "seq")):
            stage_name = f"第{s.seq}期" + (f" {s.name}" if s.name else "")
            add(s.received_date, "项目回款", f"{s.project.code} {s.project.name} · {stage_name}",
                inflow=s.received_amount, seq=1, pk=s.pk)
        for e in m.FixedExpense.objects.order_by("date", "id"):
            summary = e.get_category_display() + (f" · {e.note}" if e.note else "")
            add(e.date, "固定费用", summary, outflow=e.amount, seq=2, pk=e.pk)
        for st in (m.DividendSettlement.objects.filter(reversed=False, distributed__gt=0)
                   .order_by("year", "quarter")):
            end = svc.quarter_range(st.year, st.quarter)[1]
            add(end, "股东分红", f"{st.year}Q{st.quarter} 季度分红（分给合伙人）",
                outflow=st.distributed, seq=3, pk=st.pk)
        # 贡献分配：回款中分给个人的贡献收益是公司账户出账
        for e in (m.AccountEntry.objects.filter(kind=m.AccountEntry.Kind.CONTRIBUTION)
                  .select_related("partner").order_by("date", "id")):
            summary = f"{e.partner} · 贡献收益" + (f" · {e.note}" if e.note else "")
            add(e.date, "贡献分配", summary,
                inflow=-e.amount if e.amount < 0 else Decimal(0),
                outflow=e.amount if e.amount > 0 else Decimal(0), seq=4, pk=e.pk)
        # 手工录入的公司账户流水（初始余额/调整等）；季度结算自动生成的流水不重复计入
        for e in m.CompanyEntry.objects.filter(settlement__isnull=True).order_by("date", "id"):
            add(e.date, e.get_kind_display(), e.note or e.get_kind_display(),
                inflow=e.amount if e.amount > 0 else Decimal(0),
                outflow=-e.amount if e.amount < 0 else Decimal(0), seq=0, pk=e.pk)
        events.sort(key=lambda x: x["_sort"])
        # 工具栏检索：事件类型 / 摘要关键字 / 起止日期；余额在过滤后的流水上重新累计
        q = (request.GET.get("q") or "").strip()
        kind = request.GET.get("kind") or ""
        start = _parse_date(request.GET.get("start"))
        end = _parse_date(request.GET.get("end"))
        if kind:
            events = [e for e in events if e["event"] == kind]
        if q:
            ql = q.lower()
            events = [e for e in events if ql in e["summary"].lower() or ql in e["event"].lower()]
        if start:
            events = [e for e in events if e["date"] >= start]
        if end:
            events = [e for e in events if e["date"] <= end]
        run = Decimal(0)
        total_in = total_out = Decimal(0)
        rows = []
        for ev in events:
            run += ev["in"] - ev["out"]
            total_in += ev["in"]
            total_out += ev["out"]
            rows.append({**ev, "balance": run})
        panel = panel or request.GET.get("panel") or ""
        if panel != "new" or self.readonly:
            panel = ""
        if panel and form is None:
            form = f.CompanyEntryForm()
        return render(request, "core/accounts_company.html", {
            "title": self.title, "readonly": self.readonly,
            "panel": panel, "form": form,
            "rows": rows, "balance": run, "total_in": total_in, "total_out": total_out,
            "filters": [
                {"name": "kind", "label": "事件", "type": "select", "value": kind,
                 "options": [(k, k) for k in ("项目回款", "固定费用", "贡献分配", "股东分红",
                                              "初始余额", "季度留存", "承担季度亏损", "调整")]},
                {"name": "q", "label": "摘要关键字", "type": "text", "value": q},
                {"name": "start", "label": "起始日期", "type": "date", "value": request.GET.get("start", "")},
                {"name": "end", "label": "截止日期", "type": "date", "value": request.GET.get("end", "")},
            ],
        })

    def post(self, request):
        _require_edit(request)
        form = f.CompanyEntryForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, "已保存")
            return redirect("company_list")
        return self.get(request, form=form, panel="new")


class CompanyViewPage(ReadOnlyPageMixin, CompanyAccount):
    """公司账户查询：固定只读（对应菜单“账户查询”）。"""

    title = "账户查询"


def _project_ledger_summary(start, end):
    """项目账户总账：每个项目在期间内的期初余额、进账与支出（股东池/贡献人分配/人员工资）。

    “回款查询”的总账 TAB 与“项目账户”共用同一份汇总口径。
    """
    summary = []
    for p in m.Project.objects.select_related("rule").order_by("code"):
        opening = in_amt = out_pool = out_contrib = out_salary = Decimal(0)
        for s in p.stages.exclude(received_date=None).order_by("received_date", "seq"):
            bd = svc.stage_breakdown(s)
            contrib = sum((rs.net for rs in bd.roles if rs.partners), Decimal(0))
            salary = sum((rs.salary_deduct for rs in bd.roles), Decimal(0))
            if s.received_date < start:
                opening += s.received_amount - bd.shareholder_pool - contrib - salary
            elif s.received_date <= end:
                in_amt += s.received_amount
                out_pool += bd.shareholder_pool
                out_contrib += contrib
                out_salary += salary
        summary.append({
            "project": p, "opening": opening, "in_amt": in_amt, "out_pool": out_pool,
            "out_contrib": out_contrib, "out_salary": out_salary,
            "closing": opening + in_amt - out_pool - out_contrib - out_salary,
        })
    return summary


class ProjectAccounts(LoginRequiredMixin, View):
    """项目账户：总账（每个项目一行）与明细账（选一个项目，按阶段记进账与分配）。"""

    def get(self, request):
        start, end = _period(request)
        tab = request.GET.get("tab") or "summary"
        projects = list(m.Project.objects.select_related("rule").order_by("code"))
        summary = _project_ledger_summary(start, end)
        # 明细账：选中的项目，默认第一个有到账的项目
        pid = request.GET.get("project")
        selected = next((p for p in projects if pid and pid.isdigit() and p.pk == int(pid)), None)
        if selected is None:
            selected = next((p for p in projects if p.stages.exclude(received_date=None).exists()),
                            projects[0] if projects else None)
        detail, opening, in_total, out_total = [], Decimal(0), Decimal(0), Decimal(0)
        if selected:
            for s in selected.stages.exclude(received_date=None).order_by("received_date", "seq"):
                bd = svc.stage_breakdown(s)
                contrib = sum((rs.net for rs in bd.roles if rs.partners), Decimal(0))
                salary = sum((rs.salary_deduct for rs in bd.roles), Decimal(0))
                out = bd.shareholder_pool + contrib + salary
                if s.received_date < start:
                    opening += s.received_amount - out
                elif s.received_date <= end:
                    in_total += s.received_amount
                    out_total += out
                    detail.append({"stage": s, "pool": bd.shareholder_pool, "contrib": contrib, "salary": salary,
                                   "unallocated": bd.unallocated, "in": s.received_amount, "out": out})
            run = opening
            for row in detail:
                run += row["in"] - row["out"]
                row["balance"] = run
        return render(request, "core/accounts_projects.html", {
            "title": "项目账户", "tab": tab, "start": start, "end": end, "summary": summary, "detail": detail,
            "opening": opening, "in_total": in_total, "out_total": out_total,
            "closing": opening + in_total - out_total,
            "selector": ({"name": "project", "label": "项目", "options": projects,
                          "selected": selected.pk if selected else None} if tab == "detail" else None),
            "selected": selected,
        })


# ---------------------------------------------------------------- 修改密码


class PasswordChange(LoginRequiredMixin, View):
    """修改密码；首次登录或被重置后强制进入此页。"""

    def get(self, request, form=None):
        from django.contrib.auth.forms import PasswordChangeForm

        p = person_of(request.user)
        return render(request, "registration/password_change.html", {
            "title": "修改密码", "form": form or PasswordChangeForm(request.user),
            "forced": bool(p and p.must_change_password),
        })

    def post(self, request):
        from django.contrib.auth import update_session_auth_hash
        from django.contrib.auth.forms import PasswordChangeForm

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
        # 没有「我的」菜单的角色（ADMIN）改密后落到其第一个可用菜单
        return redirect("my_account" if "my_account" in allowed_menus(request.user)
                        else first_allowed_menu(request.user))


# ---------------------------------------------------------------- 登录限速

# 同一个用户名连续失败这么多次后，暂停登录 LOGIN_WINDOW 秒，防止在线反复猜密码
LOGIN_MAX_FAILS = 10
LOGIN_WINDOW = 10 * 60


def _fail_key(form) -> str:
    # 登录按用户名不区分大小写匹配，计数也按不区分大小写归并
    return "login-fails:" + ((form.data.get("username") or "").strip().casefold())[:150]


class LoginView(auth_views.LoginView):
    """Django 登录视图加失败限速。系统经公网域名开放，不能让人对一个账号无限次试密码。

    计数存在本进程缓存里，服务重启后清零；缓存不可用时退回不限速，不影响正常登录。
    """

    def _fails(self, key):
        try:
            return cache.get(key, 0) or 0
        except Exception:  # noqa: BLE001  缓存故障不影响登录
            return 0

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx.setdefault("locked_minutes", 0)
        return ctx

    def post(self, request, *args, **kwargs):
        form = self.get_form()
        if self._fails(_fail_key(form)) >= LOGIN_MAX_FAILS:
            # 不写进表单错误：表单一旦有错误，页面会显示“用户名或密码错误”
            return self.render_to_response(self.get_context_data(form=form, locked_minutes=LOGIN_WINDOW // 60))
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        try:
            cache.delete(_fail_key(form))
        except Exception:  # noqa: BLE001
            pass
        return super().form_valid(form)

    def get_success_url(self):
        url = super().get_success_url()
        user = self.request.user
        # 默认落地页是“我的主页”；没有该菜单的角色（如 ADMIN）落到其第一个可用菜单
        if url == reverse("my_account") and "my_account" not in allowed_menus(user):
            return reverse(first_allowed_menu(user))
        return url

    def form_invalid(self, form):
        key = _fail_key(form)
        try:
            cache.set(key, self._fails(key) + 1, LOGIN_WINDOW)
        except Exception:  # noqa: BLE001
            pass
        return super().form_invalid(form)
