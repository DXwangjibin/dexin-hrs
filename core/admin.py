from django.conf import settings
from django.contrib import admin

from . import models as m

admin.site.site_header = f"{settings.COMPANY_NAME} · {settings.SYSTEM_NAME}"
admin.site.site_title = settings.SYSTEM_NAME
admin.site.index_title = "数据管理"


@admin.register(m.Partner)
class PartnerAdmin(admin.ModelAdmin):
    list_display = ("name", "identity", "share_ratio", "receives_dividend", "insured", "social_base", "fund_base", "active")


class RuleRoleInline(admin.TabularInline):
    model = m.RuleRole
    extra = 0


@admin.register(m.Rule)
class RuleAdmin(admin.ModelAdmin):
    list_display = ("name", "deduct_intermediary", "shareholder_ratio")
    inlines = [RuleRoleInline]


class StageInline(admin.TabularInline):
    model = m.PaymentStage
    extra = 1


class AssignmentInline(admin.TabularInline):
    model = m.ProjectAssignment
    extra = 1


class SalaryInline(admin.TabularInline):
    model = m.ProjectSalary
    extra = 0


@admin.register(m.Project)
class ProjectAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "rule", "contract_amount", "intermediary_fee", "sign_date")
    list_filter = ("rule",)
    search_fields = ("code", "name")
    inlines = [StageInline, AssignmentInline, SalaryInline]


@admin.register(m.FixedExpense)
class FixedExpenseAdmin(admin.ModelAdmin):
    list_display = ("date", "category", "amount", "auto", "note")
    list_filter = ("category",)


@admin.register(m.DividendSettlement)
class SettlementAdmin(admin.ModelAdmin):
    list_display = ("__str__", "pool", "expenses", "result", "retained", "company_covered", "distributed", "reversed")


@admin.register(m.AccountEntry)
class AccountEntryAdmin(admin.ModelAdmin):
    list_display = ("date", "partner", "kind", "amount", "note")
    list_filter = ("partner", "kind")


@admin.register(m.CompanyEntry)
class CompanyEntryAdmin(admin.ModelAdmin):
    list_display = ("date", "kind", "amount", "note")


@admin.register(m.SystemSetting)
class SystemSettingAdmin(admin.ModelAdmin):
    list_display = ("__str__", "partner_base", "staff_base", "social_company_rate", "social_personal_rate",
                    "fund_company_rate", "fund_personal_rate", "retain_ratio")

    def has_add_permission(self, request):
        return not m.SystemSetting.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        if "smtp_from" in form.base_fields:
            form.base_fields["smtp_from"].help_text = f"如 {settings.COMPANY_NAME} {settings.SYSTEM_NAME} <hr@example.com>"
        return form


@admin.register(m.MenuPermission)
class MenuPermissionAdmin(admin.ModelAdmin):
    list_display = ("user", "menus", "updated_at")
