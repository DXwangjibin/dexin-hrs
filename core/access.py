"""登录账号与数据可见范围。

四档权限（2026-12-11 定版）：
- admin（GL 组或超级管理员）：查看和编辑全部，独占「基础设置」（人员管理、分配规则、系统参数）
- GP（普通合伙人）：查看全部，可编辑业务数据（项目管理、回款管理、固定费用、月度结算、季度分红、账户）
- LP（有限合伙人）：查看全部，只读
- 非合伙人（Staff）：默认只看自己的账户和贡献（系统参数“非合伙人可查看全部数据”可放开）
- 未关联人员的普通账号：只能看到“未关联”提示
"""
from django.core.exceptions import PermissionDenied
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

# 菜单权限目录：固定菜单（一级分组 → [(url_name, 显示名称)]），权限只决定这些页面能否看到/访问
MENU_GROUPS = (
    ("我的", (("my_account", "我的主页"),)),
    ("公司", (
        ("company_list", "公司账户"),
        ("rule_list", "分配规则"),
        ("partner_list", "人员管理"),
        ("expense_list", "固定费用"),
        ("monthly_settlement", "贡献结算"),
        ("settlements", "股东分红"),
    )),
    ("项目", (
        ("project_list", "项目管理"),
        ("project_view", "项目查询"),
        ("payment_list", "回款管理"),
        ("payment_view", "回款查询"),
    )),
    ("报表", (
        ("report_partners", "人员收益表"),
        ("report_projects", "项目分配表"),
        ("account_list", "人员账目表"),
    )),
    ("系统", (
        ("settings", "系统参数"),
        ("permission_list", "权限设置"),
        ("audit_log", "审计日志"),
    )),
)
MENU_LABELS = {name: label for _, items in MENU_GROUPS for name, label in items}
MENU_URL_NAMES = frozenset(MENU_LABELS)
_MENU_GROUP_KEYS = {"我的": "mine", "公司": "company", "项目": "project", "报表": "report", "系统": "system"}

# 权限设置默认角色与菜单模板（2026-12-17 定版）：
# ADMIN：没有“我的”，其他全部；GP：没有“系统”，其他全部；
# LP：我的 + 查询相关页面；STUFF：我的 + 查询相关页面（不含分红相关报表页）。
SYSTEM_MENUS = frozenset({"settings", "permission_list", "audit_log"})
QUERY_MENUS = frozenset({"project_view", "payment_view", "report_partners", "report_projects", "account_list"})
DIVIDEND_QUERY_MENUS = frozenset({"report_partners", "report_projects", "account_list"})
ROLE_LABELS = {"ADMIN": "ADMIN", "GP": "GP", "LP": "LP", "STUFF": "STUFF"}
ROLE_MENUS = {
    "ADMIN": MENU_URL_NAMES - {"my_account"},
    "GP": MENU_URL_NAMES - SYSTEM_MENUS,
    "LP": frozenset({"my_account"}) | QUERY_MENUS,
    "STUFF": frozenset({"my_account", "project_view", "payment_view"}),
}


def role_of(user) -> str:
    """权限设置用的四档默认角色：ADMIN / GP / LP / STUFF。"""
    if not user.is_authenticated:
        return ""
    if user.is_superuser or is_gl(user):
        return "ADMIN"
    p = person_of(user)
    if p is not None:
        if p.identity == "GP":
            return "GP"
        if p.identity == "LP":
            return "LP"
    return "STUFF"


def is_gl(user) -> bool:
    """管理员（admin）：超级管理员或 GL 组。

    可编辑全部数据，并独占「基础设置」（人员管理、分配规则、系统参数）。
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


def default_menus(user) -> set:
    """按四档默认角色（ADMIN/GP/LP/STUFF）给出的默认菜单集合。"""
    if not user.is_authenticated:
        return set()
    return set(ROLE_MENUS[role_of(user)])


def allowed_menus(user) -> set:
    """用户实际可访问的菜单：角色默认模板与管理员勾选（未配置按默认）取交集。

    非 ADMIN 角色「我的主页」始终可用（登录落地页）；ADMIN 默认没有「我的」。
    菜单权限不会越过页面本身的角色守卫（如系统页面仍仅 ADMIN 可进）。
    """
    if not user.is_authenticated:
        return set()
    role = role_of(user)
    base = default_menus(user)
    if user.is_superuser:
        return base
    from django.core.exceptions import ObjectDoesNotExist

    from .models import MenuPermission

    try:
        perm = user.menu_permission
    except ObjectDoesNotExist:
        perm = None
    if perm is not None and perm.menus is not None:
        selected = {x for x in perm.menus if isinstance(x, str)}
        base = base & selected
    if role != "ADMIN":
        base = set(base) | {"my_account"}
    return base


def menu_state(user) -> dict:
    """模板用：每个菜单项是否可见（menu_ok）与每个一级分组是否有可见项（menu_groups）。"""
    allowed = allowed_menus(user)
    ok = {name: (name in allowed) for name in MENU_URL_NAMES}
    groups = {}
    for group, items in MENU_GROUPS:
        groups[_MENU_GROUP_KEYS[group]] = any(name in allowed for name, _ in items)
    return {"menu_ok": ok, "menu_groups": groups}


def first_allowed_menu(user) -> str:
    """按菜单顺序取第一个可访问的菜单 url_name（登录落地页；ADMIN 默认无“我的”）。"""
    allowed = allowed_menus(user)
    for _, items in MENU_GROUPS:
        for name, _label in items:
            if name in allowed:
                return name
    return "my_account"


class EditPageGuard:
    """管理页访问闸门：require_edit=True 时只有 admin/GP（can_edit）可进入。

    理念：菜单/页面固定，权限只决定能否访问某个页面；页面内部不再按角色变形。
    管理页 require_edit=True；对应的只读查询页用 as_view(require_edit=False) 关闭闸门。
    """

    require_edit = True

    def dispatch(self, request, *args, **kwargs):
        if self.require_edit and not can_edit(request.user):
            raise PermissionDenied("该管理页面仅管理员或 GP 可访问")
        return super().dispatch(request, *args, **kwargs)


class AccessMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from . import audit

        audit.bind(request)
        try:
            return self._handle(request)
        finally:
            audit.unbind()

    def _handle(self, request):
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
                # 非合伙人默认只看自己的账户；其默认菜单里的只读查询页（项目查询/回款查询）允许访问
                if not (name in MENU_URL_NAMES and name in allowed_menus(user)):
                    from django.contrib import messages

                    messages.info(request, "您当前只能查看自己的账户；如需查看全部数据，请联系 GL 开通。")
                    return redirect("my_account")
            if scope(user) == OWN and name == "ledger_export" and (not p or match.kwargs.get("pk") != p.pk):
                return HttpResponseForbidden("只能导出自己的流水")
            # 菜单权限配置：管理员收回了本角色原本可见的菜单 → 禁止直接输入 URL 访问
            if name in MENU_URL_NAMES and name in default_menus(user) and name not in allowed_menus(user):
                from django.contrib import messages

                messages.warning(request, "该菜单未开通给您，请联系管理员在“权限设置”中调整。")
                return redirect("my_account")
        return self.get_response(request)
