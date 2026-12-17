from django.urls import path

from . import views as v
from . import views_finance as fv

# 一个菜单一个页面；新增/编辑/详情/成员/删除都是页内面板（?panel=…），
# 下面带 pk 的地址只是表单提交的动作地址，提交后回到原页面。
urlpatterns = [
    path("", v.MyAccount.as_view(), name="my_account"),

    # 档案
    path("partners/", v.PartnerPage.as_view(), name="partner_list"),
    path("projects/", v.ProjectPage.as_view(), name="project_list"),
    path("projects/view/", v.ProjectViewPage.as_view(), name="project_view"),
    path("payments/", v.PaymentPage.as_view(), name="payment_list"),
    path("payments/view/", v.PaymentViewPage.as_view(), name="payment_view"),
    path("expenses/", v.ExpensePage.as_view(), name="expense_list"),
    path("rules/", v.RulePage.as_view(), name="rule_list"),

    # 账户
    path("accounts/company/", v.CompanyAccount.as_view(), name="company_list"),
    path("accounts/company/view/", v.CompanyViewPage.as_view(), name="company_view"),
    path("accounts/projects/", v.ProjectAccounts.as_view(), name="project_accounts"),
    path("accounts/", fv.AccountPage.as_view(), name="account_list"),
    path("accounts/<int:pk>/export/", fv.LedgerExport.as_view(), name="ledger_export"),

    # 结算
    path("settlement/monthly/", fv.MonthlySettlement.as_view(), name="monthly_settlement"),
    path("settlements/", fv.SettlementPage.as_view(), name="settlements"),
    path("settlements/view/", fv.SettlementViewPage.as_view(), name="settlement_view"),

    # 报表
    path("reports/projects/", fv.ProjectReport.as_view(), name="report_projects"),
    path("reports/partners/", fv.PartnerReport.as_view(), name="report_partners"),

    # 系统
    path("settings/", v.SettingPage.as_view(), name="settings"),
    path("permissions/", v.PermissionPage.as_view(), name="permission_list"),
    path("audit/", v.AuditPage.as_view(), name="audit_log"),

    # 页内动作（POST），提交后回到发起页面
    path("assignments/<int:pk>/decide/", v.AssignmentDecision.as_view(), name="assignment_decide"),
    path("projects/<int:pk>/progress/", v.ProjectProgressCreate.as_view(), name="project_progress"),
    path("projects/<int:pk>/approve/", v.ProjectApproveView.as_view(), name="project_approve"),
]
