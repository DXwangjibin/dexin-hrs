from django.urls import path

from . import views as v

urlpatterns = [
    path("", v.Home.as_view(), name="home"),
    path("partners/", v.PartnerList.as_view(), name="partner_list"),
    path("partners/new/", v.PartnerCreate.as_view(), name="partner_create"),
    path("partners/<int:pk>/", v.PartnerUpdate.as_view(), name="partner_edit"),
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
]
