from django.conf import settings

from .access import ALL, can_edit, is_gl, menu_state, person_of, scope


# 一级菜单（分组）：我的 / 公司 / 项目 / 报表 / 系统；url_name → 所属分组
SECTIONS = {
    "my_account": "我的",
    "company_list": "公司", "rule_list": "公司", "partner_list": "公司", "account_list": "公司",
    "expense_list": "公司", "monthly_settlement": "公司", "settlements": "公司",
    "company_view": "公司", "settlement_view": "公司",
    "project_list": "项目", "project_view": "项目",
    "payment_list": "项目", "payment_view": "项目",
    "report_partners": "报表", "report_projects": "报表", "account_view": "报表", "project_accounts": "报表",
    "settings": "系统", "audit_log": "系统", "permission_list": "系统",
}


def roles(request):
    user = request.user
    brand = {"company_name": settings.COMPANY_NAME, "system_name": settings.SYSTEM_NAME,
             "short_name": settings.SHORT_NAME}
    if not user.is_authenticated:
        return {"is_gl": False, "can_edit": False, "menu_ok": {}, "menu_groups": {}, **brand}
    gl = is_gl(user)
    edit = can_edit(user)
    match = getattr(request, "resolver_match", None)
    section = SECTIONS.get(match.url_name if match else "", "")
    return {
        "is_gl": gl, "can_edit": edit, "me": person_of(user),
        "can_view_all": scope(user) == ALL,
        "section": section, **menu_state(user), **brand,
    }
