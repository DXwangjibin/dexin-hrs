"""登录账号与数据可见范围。

- GL（GL 组或超级管理员）：查看和编辑全部
- 合伙人（GP/LP）：查看全部，只读
- 非合伙人：默认只看自己的账户和贡献（系统参数“非合伙人可查看全部数据”可放开）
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
    return user.is_authenticated and (user.is_superuser or user.groups.filter(name="GL").exists())


def person_of(user):
    if not user.is_authenticated:
        return None
    return getattr(user, "partner", None)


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
