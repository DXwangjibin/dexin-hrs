"""登录账号与数据可见范围。

四档权限（2026-12-11 定版）：
- admin（GL 组或超级管理员）：查看和编辑全部，独占「基础设置」（人员与账号、分配规则、系统参数）
- GP（普通合伙人）：查看全部，可编辑业务数据（项目与回款、固定费用、月度结算、季度分红、账户）
- LP（有限合伙人）：查看全部，只读
- 非合伙人（Staff）：默认只看自己的账户和贡献（系统参数“非合伙人可查看全部数据”可放开）
- 未关联人员的普通账号：只能看到“未关联”提示
"""
from django.http import HttpResponseForbidden
from django.shortcuts import redirect
from django.urls import resolve, reverse
from django.urls.exceptions import Resolver404

ALL, OWN = "all", "own"

# 首次登录强制改密码时允许访问的页面
PASSWORD_ALLOWED = {"password_change", "password_change_done", "logout", "login"}
# 只能看自己的账号允许访问的页面：只有“我的账户”，以及它页内表单用到的动作地址
OWN_ALLOWED = PASSWORD_ALLOWED | {
    "my_account", "ledger_export", "assignment_decide", "project_progress",
}


def is_gl(user) -> bool:
    """管理员（admin）：超级管理员或 GL 组。

    可编辑全部数据，并独占「基础设置」（人员与账号、分配规则、系统参数）。
    """
    return user.is_authenticated and (user.is_superuser or user.groups.filter(name="GL").exists())


def person_of(user):
    if not user.is_authenticated:
        return None
    return getattr(user, "partner", None)


def is_gp(user) -> bool:
    """普通合伙人（GP）：执行事务，可编辑业务数据。"""
    if not user.is_authenticated or is_gl(user):
        return False
    p = person_of(user)
    if p is None or not p.active:
        return False
    from .models import Partner

    return p.identity == Partner.Identity.GP


def can_edit(user) -> bool:
    """可编辑业务数据（项目与回款、固定费用、月度结算、季度分红、账户）：admin 或 GP。

    LP 与非合伙人只读。基础设置不在此列，那三页仅 admin 可用。
    """
    return is_gl(user) or is_gp(user)


def scope(user) -> str:
    if is_gl(user):
        return ALL
    p = person_of(user)
    if p is None or not p.active:
        return OWN
    if p.is_partner:
        return ALL
    from .models import SystemSetting

    return ALL if SystemSetting.get().staff_can_view_all else OWN


class AccessMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = request.user
        if user.is_authenticated and not request.path.startswith(("/static/", "/admin/")):
            try:
                match = resolve(request.path_info)
            except Resolver404:
                return self.get_response(request)
            name = match.url_name
            p = person_of(user)
            if p and p.must_change_password and name not in PASSWORD_ALLOWED:
                return redirect("password_change")
            if scope(user) == OWN and name not in OWN_ALLOWED:
                from django.contrib import messages

                messages.info(request, "您当前只能查看自己的账户；如需查看全部数据，请联系 GL 开通。")
                return redirect("my_account")
            if scope(user) == OWN and name == "ledger_export" and (not p or match.kwargs.get("pk") != p.pk):
                return HttpResponseForbidden("只能导出自己的流水")
        return self.get_response(request)
