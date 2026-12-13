from django.conf import settings

from .access import ALL, can_edit, is_gl, person_of, scope


SECTIONS = {
    "project_list": "日常维护", "expense_list": "日常维护", "monthly_settlement": "日常维护", "settlements": "日常维护",
    "account_list": "账户", "company_list": "账户", "project_accounts": "账户",
    "report_partners": "报表", "report_projects": "报表",
    "partner_list": "基础设置", "rule_list": "基础设置", "settings": "基础设置",
}


def roles(request):
    user = request.user
    brand = {"company_name": settings.COMPANY_NAME, "system_name": settings.SYSTEM_NAME,
             "short_name": settings.SHORT_NAME}
    if not user.is_authenticated:
        return {"is_gl": False, "can_edit": False, **brand}
    gl = is_gl(user)
    edit = can_edit(user)
    match = getattr(request, "resolver_match", None)
    section = SECTIONS.get(match.url_name if match else "", "")
    # 非编辑账号（LP / 非合伙人）看到的是只读版页面，分组名改为“全员查询”
    if section and not edit and section != "报表":
        section = "全员查询"
    return {
        "is_gl": gl, "can_edit": edit, "me": person_of(user),
        "can_view_all": scope(user) == ALL, "section": section, **brand,
    }
