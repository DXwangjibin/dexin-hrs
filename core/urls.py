from django.urls import path

from . import api_usage
from . import views as v
from . import views_finance as fv

# 一个菜单一个页面；新增/编辑/详情/成员/删除都是页内面板（?panel=…），
# 下面带 pk 的地址只是表单提交的动作地址，提交后回到原页面。
urlpatterns = [
    path("", v.MyAccount.as_view(), name="my_account"),
    path("dashboard/", v.Home.as_view(), name="home"),

    # 对外接口：随量收费项目的计量回传（X-API-Key 鉴权，不走会话登录）
    path("api/v1/usage/", api_usage.usage_report, name="api_usage"),

    # 档案
    path("partners/", v.PartnerPage.as_view(), name="partner_list"),
    path("projects/", v.ProjectPage.as_view(), name="project_list"),
    path("expenses/", v.ExpensePage.as_view(), name="expense_list"),
    path("rules/", v.RulePage.as_view(), name="rule_list"),

    # 账户
    path("accounts/company/", v.CompanyAccount.as_view(), name="company_list"),
    path("accounts/projects/", v.ProjectAccounts.as_view(), name="project_accounts"),
    path("accounts/", fv.AccountPage.as_view(), name="account_list"),
    path("accounts/<int:pk>/export/", fv.LedgerExport.as_view(), name="ledger_export"),

    # 结算
    path("settlement/monthly/", fv.MonthlySettlement.as_view(), name="monthly_settlement"),
    path("settlements/", fv.SettlementPage.as_view(), name="settlements"),

    # 报表
    path("reports/projects/", fv.ProjectReport.as_view(), name="report_projects"),
    path("reports/partners/", fv.PartnerReport.as_view(), name="report_partners"),

    # 系统
    path("settings/", v.SettingPage.as_view(), name="settings"),

    # 页内动作（POST），提交后回到发起页面
    path("assignments/<int:pk>/decide/", v.AssignmentDecision.as_view(), name="assignment_decide"),
    path("projects/<int:pk>/progress/", v.ProjectProgressCreate.as_view(), name="project_progress"),
    path("projects/<int:pk>/approve/", v.ProjectApproveView.as_view(), name="project_approve"),
]
