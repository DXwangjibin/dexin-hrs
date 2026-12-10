from django.urls import path

from . import views as v
from . import views_finance as fv

urlpatterns = [
    path("", v.Home.as_view(), name="home"),
    path("partners/", v.PartnerList.as_view(), name="partner_list"),
    path("partners/new/", v.PartnerCreate.as_view(), name="partner_create"),
    path("partners/<int:pk>/", v.PartnerUpdate.as_view(), name="partner_edit"),
    path("partners/<int:pk>/account/", v.PartnerAccount.as_view(), name="partner_account"),
    path("me/", v.MyAccount.as_view(), name="my_account"),
    path("rules/", v.RuleList.as_view(), name="rule_list"),
    path("rules/new/", v.RuleEdit.as_view(), name="rule_create"),
    path("rules/<int:pk>/", v.RuleEdit.as_view(), name="rule_edit"),
    path("projects/", v.ProjectList.as_view(), name="project_list"),
    path("projects/new/", v.ProjectEdit.as_view(), name="project_create"),
    path("projects/<int:pk>/", v.ProjectDetail.as_view(), name="project_detail"),
    path("projects/<int:pk>/edit/", v.ProjectEdit.as_view(), name="project_edit"),
    path("projects/<int:pk>/delete/", v.ProjectDelete.as_view(), name="project_delete"),
    path("expenses/", v.ExpenseList.as_view(), name="expense_list"),
    path("expenses/new/", v.ExpenseCreate.as_view(), name="expense_create"),
    path("expenses/<int:pk>/", v.ExpenseUpdate.as_view(), name="expense_edit"),
    path("expenses/<int:pk>/delete/", v.ExpenseDelete.as_view(), name="expense_delete"),
    path("company/", v.CompanyList.as_view(), name="company_list"),
    path("company/new/", v.CompanyCreate.as_view(), name="company_create"),
    path("settings/", v.SettingUpdate.as_view(), name="settings"),
    path("settings/test-email/", fv.TestEmail.as_view(), name="test_email"),
    path("statements/", fv.StatementPage.as_view(), name="statements"),
    path("settlements/", fv.SettlementPage.as_view(), name="settlements"),
    path("settlements/settle/", fv.SettleAction.as_view(), name="settle"),
    path("settlements/<int:pk>/reverse/", fv.ReverseAction.as_view(), name="settlement_reverse"),
    path("accounts/", fv.AccountList.as_view(), name="account_list"),
    path("accounts/<int:pk>/", fv.AccountDetail.as_view(), name="account_detail"),
    path("accounts/<int:pk>/export/", fv.LedgerExport.as_view(), name="ledger_export"),
    path("withdrawals/monthly/", fv.MonthlyWithdraw.as_view(), name="monthly_withdraw"),
    path("reports/projects/", fv.ProjectReport.as_view(), name="report_projects"),
    path("reports/partners/", fv.PartnerReport.as_view(), name="report_partners"),
]
