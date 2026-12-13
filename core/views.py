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
from django.db.models import Q, Sum, ProtectedError
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
from django.views.generic import TemplateView

from . import forms as f
from . import models as m
from . import services as svc
from . import usage_sync
from .access import OWN, can_edit, is_gl, person_of, scope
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
    """基础设置（人员与账号、分配规则、系统参数）仅 admin 可改。"""
    if not is_gl(request.user):
        raise PermissionDenied


def _require_edit(request):
    """业务数据（项目与回款、固定费用、月度结算、季度分红、账户）：admin 或 GP 可改。"""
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
        "assignments": project.assignments.filter(status=S.CONFIRMED).select_related("role", "partner"),
        "pending_claims": project.assignments.filter(status=S.PENDING).select_related("role", "partner"),
        "progress": list(project.progress.all()[:50]),
        "roles": project.rule.roles.all(),
        "salaries": project.salaries.all(),
        "sync_logs": list(project.usage_sync_logs.all()[:10]),
        "can_manage": bool(can_edit(request.user) or (me and project.initiator_id == me.id)),
        "any_locked": any(r["locked"] for r in report["stages"]),
    }


# ---------------------------------------------------------------- 收益看板


class Home(LoginRequiredMixin, TemplateView):
    """收益看板：全员收益排行、本季分红预估、余额与回款，只读汇总。"""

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
            ranking=svc.income_ranking(dt.date(year, 1, 1), dt.date(year, 12, 31)),
            smtp_missing=is_gl(self.request.user) and not mailer_ok(),
            no_email=m.Partner.objects.filter(active=True, email="").count(),
        )
        return ctx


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
            "title": "人员与账号", "rows": self._rows(request), "panel": panel, "object": obj,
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
    """分配规则：列表 + 内联的主从表编辑面板（业务类型 + 贡献人角色），删除在页内确认。"""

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
                messages.error(request, "要删除的业务类型不存在")
            elif m.Project.objects.filter(rule=obj).exists():
                messages.error(request, f"业务类型“{obj}”已被项目使用，不能删除")
                return redirect(f"{reverse('rule_list')}?panel=edit&pk={obj.pk}")
            else:
                obj.delete()
                messages.success(request, "已删除业务类型")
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
        rows = []
        for r in m.Rule.objects.prefetch_related("roles"):
            r.roles_text = "，".join(f"{x.name} {pct(x.ratio)}" + ("（含工资）" if x.includes_salary else "")
                                    for x in r.roles.all())
            rows.append(r)
        return render(request, self.template_name, {
            "title": "分配规则", "rows": rows, "panel": panel, "object": obj, "form": form,
            "formsets": formsets or [],
            "hint": "修改规则后，已过账的项目在下次保存时按新规则重算并追加差额。"
                    "股东比例 + 各角色比例合计应等于 1（比例填小数，0.1 表示 10%）。",
        })


# ---------------------------------------------------------------- 项目管理


class ProjectPage(LoginRequiredMixin, View):
    """项目管理：列表（含付款阶段从表）+ 内联的新建/编辑、成员、详情、删除面板。"""

    template_name = "core/project_list.html"

    def get(self, request):
        return self._render(request)

    def post(self, request):
        _require_edit(request)
        action = request.POST.get("action") or "save"
        pk = request.POST.get("pk") or ""
        obj = get_object_or_404(m.Project.objects.select_related("rule"), pk=pk) if pk.isdigit() else None
        if action == "save":
            return self._save(request, obj)
        if obj is None:
            messages.error(request, "请先选择要操作的项目")
            return redirect("project_list")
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
            return redirect("project_list")
        return self._members(request, obj, action)

    def _save(self, request, obj):
        form = f.ProjectForm(request.POST, instance=obj)
        fs = f.StageFormSet(request.POST, instance=obj or m.Project(), prefix="stages")
        if form.is_valid():
            inst = form.save(commit=False)
            fs.instance = inst
            if fs.is_valid():
                with transaction.atomic():
                    inst.save()
                    form.save_m2m()
                    fs.save()
                    svc.repost_project(inst)
                messages.success(request, "已保存")
                return redirect("project_list")
        return self._render(request, form=form, formsets=[("付款阶段", fs)],
                            panel="edit" if obj else "new", obj=obj)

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
            return redirect("project_list")
        return self._render(request, form=form, panel="payment", obj=project)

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
        gl = can_edit(request.user)
        panel = panel or request.GET.get("panel") or ""
        pk = request.GET.get("pk") or ""
        if pk.isdigit() and obj is None and panel in ("edit", "members", "detail", "delete", "payment"):
            obj = get_object_or_404(m.Project.objects.select_related("rule"), pk=pk)
        if panel in ("new", "edit", "members", "delete", "payment") and not gl:
            panel, obj = "", None
        if panel not in ("new", "edit", "members", "detail", "delete", "payment"):
            panel, obj = "", None
        if panel == "new":
            obj = None

        qs = m.Project.objects.select_related("rule").prefetch_related("stages").order_by("-id")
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
            rows.append({
                "project": project, "stages": stages,
                "received": sum((s.received_amount for s in stages if s.received_date), Decimal(0)),
            })

        ctx = {"title": "项目与回款" if gl else "项目一览", "rows": rows, "q": q, "panel": panel, "object": obj,
               "filters": [
                   {"name": "q", "label": "项目编号或名称", "type": "text", "value": q},
                   {"name": "rule", "label": "业务类型", "type": "select", "value": rule,
                    "options": [(str(r.pk), r.name) for r in m.Rule.objects.order_by("name")]},
                   {"name": "billing", "label": "项目", "type": "select", "value": billing,
                    "options": [(m.Project.BillingMode.FIXED, "固定项目"),
                                (m.Project.BillingMode.USAGE, "随量项目")]},
               ]}
        if panel in ("new", "edit"):
            if form is None:
                form = f.ProjectForm(instance=obj)
                formsets = [("付款阶段", f.StageFormSet(instance=obj or m.Project(), prefix="stages"))]
            ctx.update(form=form, formsets=formsets or [],
                       sync_default_period=svc.previous_period(obj.usage_cycle) if obj else "",
                       hint="项目编号由系统自动生成（P001 起顺延），阶段序号按行顺序自动编号，不需要填写。"
                            "阶段填写到账日期和金额后，保存即自动计算并记入贡献人账户；修改后再保存会追加差额。"
                            "项目成员在本页的“成员”面板里增减。")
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
            ctx.update(payment_form=form or f.PaymentForm(project=obj),
                       hint="选择付款阶段，填写该阶段的实际到账金额和日期；保存后自动重算并记入贡献人账户。"
                            "到账合计不能超过合同额，已结算季度的到账需先冲正该季度。")
        return render(request, self.template_name, ctx)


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
            if scope(request.user) != OWN:  # 未关联人员的管理员，首页直接进收益看板
                return redirect("home")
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


# ---------------------------------------------------------------- 公司账户 / 项目账户


class CompanyAccount(LoginRequiredMixin, View):
    """公司账户：总账（期初 / 当期进账 / 当期支出 / 期末）与明细账；录入初始余额/调整在本页内联。"""

    def get(self, request, form=None, panel=None):
        start, end = _period(request)
        tab = request.GET.get("tab") or "summary"
        K = m.CompanyEntry.Kind
        qs = m.CompanyEntry.objects.select_related("settlement")
        opening = sum((e.amount for e in qs.filter(date__lt=start)), Decimal(0))
        period = list(qs.filter(date__range=(start, end)).order_by("date", "id"))

        def pos(kind):
            return sum((e.amount for e in period if e.kind == kind and e.amount > 0), Decimal(0))

        def neg(kind):
            return sum((-e.amount for e in period if e.kind == kind and e.amount < 0), Decimal(0))

        in_initial, in_retain, in_adjust = pos(K.INITIAL), pos(K.RETAIN), pos(K.ADJUST)
        out_loss = neg(K.LOSS)
        out_other = neg(K.ADJUST) + neg(K.INITIAL) + neg(K.RETAIN)
        total_in, total_out = in_initial + in_retain + in_adjust, out_loss + out_other
        rows, run = [], opening
        for e in period:
            run += e.amount
            rows.append({
                "entry": e, "balance": run,
                "in": e.amount if e.amount > 0 else None, "out": -e.amount if e.amount < 0 else None,
                "source": f"结算自动（{e.settlement}）" if e.settlement_id else "手工录入",
            })
        panel = panel or request.GET.get("panel") or ""
        if panel != "new" or not can_edit(request.user):
            panel = ""
        if panel and form is None:
            form = f.CompanyEntryForm()
        return render(request, "core/accounts_company.html", {
            "title": "公司账户", "tab": tab, "start": start, "end": end, "panel": panel, "form": form,
            "opening": opening, "closing": opening + total_in - total_out,
            "in_initial": in_initial, "in_retain": in_retain, "in_adjust": in_adjust,
            "out_loss": out_loss, "out_other": out_other, "total_in": total_in, "total_out": total_out,
            "rows": rows, "balance": svc.company_balance(),
        })

    def post(self, request):
        _require_edit(request)
        form = f.CompanyEntryForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, "已保存")
            return redirect("company_list")
        return self.get(request, form=form, panel="new")


class ProjectAccounts(LoginRequiredMixin, View):
    """项目账户：总账（每个项目一行）与明细账（选一个项目，按阶段记进账与分配）。"""

    def get(self, request):
        start, end = _period(request)
        tab = request.GET.get("tab") or "summary"
        projects = list(m.Project.objects.select_related("rule").order_by("code"))
        summary = []
        for p in projects:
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
        return redirect("my_account")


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

    def form_invalid(self, form):
        key = _fail_key(form)
        try:
            cache.set(key, self._fails(key) + 1, LOGIN_WINDOW)
        except Exception:  # noqa: BLE001
            pass
        return super().form_invalid(form)
