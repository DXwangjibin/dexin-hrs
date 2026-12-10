import datetime as dt
from decimal import Decimal

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.forms import inlineformset_factory

from . import models as m
from .services import quarter_settled



class StyledMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for f in self.fields.values():
            if isinstance(f.widget, forms.DateInput):
                f.widget = forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
                f.input_formats = ["%Y-%m-%d"]


class PartnerForm(StyledMixin, forms.ModelForm):
    class Meta:
        model = m.Partner
        fields = ["name", "identity", "share_ratio", "receives_dividend", "insured", "social_base", "fund_base",
                  "email", "active"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["active"].help_text = "取消“在职”会同时停用该人员的登录账号"

    def clean(self):
        data = super().clean()
        if data.get("identity") == m.Partner.Identity.STAFF and (data.get("share_ratio") or data.get("receives_dividend")):
            raise ValidationError("非合伙人不能持股或参与分红")
        return data


    def save(self, commit=True):
        obj = super().save(commit)
        if commit and obj.user_id and not obj.active and obj.user.is_active:
            obj.user.is_active = False  # 人员离职时同时停用登录账号
            obj.user.save(update_fields=["is_active"])
        return obj


class RuleForm(forms.ModelForm):
    class Meta:
        model = m.Rule
        fields = ["name", "deduct_intermediary", "shareholder_ratio"]


class BaseRoleFormSet(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        total = sum(
            (f.cleaned_data["ratio"] for f in self.forms if f.cleaned_data and not f.cleaned_data.get("DELETE")),
            Decimal(0),
        )
        share = self.instance.shareholder_ratio or Decimal(0)
        if total + share != 1:
            raise ValidationError(f"股东比例 {share} + 角色比例合计 {total} 应等于 1")


RoleFormSet = inlineformset_factory(
    m.Rule, m.RuleRole, formset=BaseRoleFormSet, fields=["name", "ratio", "includes_salary"], extra=1
)


class ProjectForm(StyledMixin, forms.ModelForm):
    class Meta:
        model = m.Project
        fields = ["code", "name", "rule", "contract_amount", "intermediary_fee", "sign_date"]

    def clean(self):
        data = super().clean()
        if data.get("intermediary_fee") and data.get("contract_amount") is not None:
            if data["intermediary_fee"] > data["contract_amount"]:
                raise ValidationError("居间费不能大于合同额")
        return data


class StageForm(StyledMixin, forms.ModelForm):
    class Meta:
        model = m.PaymentStage
        fields = ["seq", "name", "planned_amount", "planned_date", "received_amount", "received_date"]

    def clean(self):
        data = super().clean()
        if data.get("received_amount") and not data.get("received_date"):
            raise ValidationError("填写了到账金额，请填写到账日期")
        if data.get("received_date") and not data.get("received_amount"):
            raise ValidationError("填写了到账日期，请填写到账金额")
        return data


class BaseStageFormSet(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        live = [f for f in self.forms if f.cleaned_data and not f.cleaned_data.get("DELETE")]
        for f in self.forms:
            if f.cleaned_data.get("DELETE") and f.instance.pk and f.instance.accountentry_set.exists():
                raise ValidationError(f"第{f.instance.seq}期已有过账记录，不能删除（可把到账金额改为 0 冲回）。")
        contract = self.instance.contract_amount
        planned = sum((f.cleaned_data["planned_amount"] for f in live), Decimal(0))
        if contract is not None and live and planned != contract:
            raise ValidationError(f"各阶段计划金额合计 {planned} 应等于合同额 {contract}")
        received = sum((f.cleaned_data.get("received_amount") or 0 for f in live), Decimal(0))
        if contract is not None and received > contract:
            raise ValidationError(f"到账合计 {received} 超过合同额 {contract}")
        for f in live:
            # 表单校验后 instance 已被新值覆盖，从数据库取原值
            old = m.PaymentStage.objects.filter(pk=f.instance.pk).first() if f.instance.pk else None
            new_amt, new_date = f.cleaned_data.get("received_amount") or 0, f.cleaned_data.get("received_date")
            if old and (old.received_amount, old.received_date) == (new_amt, new_date):
                continue
            dates = {d for d in (old.received_date if old else None, new_date) if d}
            if any(quarter_settled(d) for d in dates):
                raise ValidationError(f"第{f.cleaned_data['seq']}期到账所在季度已分红结算，请先冲正该季度")


StageFormSet = inlineformset_factory(m.Project, m.PaymentStage, form=StageForm, formset=BaseStageFormSet, extra=1)


class ProjectMemberForm(forms.Form):
    """项目成员：选角色、人员和角色内占比，用于“成员”页增减成员。"""

    role = forms.ModelChoiceField(label="角色", queryset=m.RuleRole.objects.none())
    partner = forms.ModelChoiceField(label="人员", queryset=m.Partner.objects.filter(active=True))
    percent = forms.DecimalField(
        label="角色内占比", max_digits=7, decimal_places=4, help_text="填小数，0.6 表示 60%"
    )

    def __init__(self, *args, project=None, **kwargs):
        super().__init__(*args, **kwargs)
        if project is not None:
            self.fields["role"].queryset = project.rule.roles.all()
            self.fields["role"].label_from_instance = lambda r: f"{r.name}（角色比例 {r.ratio}）"

    def clean_percent(self):
        percent = self.cleaned_data["percent"]
        if not Decimal(0) < percent <= Decimal(1):
            raise ValidationError("角色内占比应大于 0 且不超过 1（0.6 表示 60%）")
        return percent


class FixedExpenseForm(StyledMixin, forms.ModelForm):
    class Meta:
        model = m.FixedExpense
        fields = ["date", "category", "amount", "note"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.pk:
            self.initial.setdefault("date", dt.date.today())

    def clean(self):
        data = super().clean()
        for d in {self.instance.date if self.instance.pk else None, data.get("date")}:
            if d and quarter_settled(d):
                raise ValidationError("该季度已分红结算，不能新增或修改费用，请先冲正该季度")
        return data


class CompanyEntryForm(StyledMixin, forms.ModelForm):
    class Meta:
        model = m.CompanyEntry
        fields = ["date", "kind", "amount", "note"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        k = m.CompanyEntry.Kind
        self.fields["kind"].choices = [(k.INITIAL, k.INITIAL.label), (k.ADJUST, k.ADJUST.label)]
        if not self.instance.pk:
            self.initial.setdefault("date", dt.date.today())


class SystemSettingForm(forms.ModelForm):
    """常规参数：社保公积金、留存比例、查看权限。"""

    class Meta:
        model = m.SystemSetting
        fields = ["partner_base", "staff_base", "social_company_rate", "social_personal_rate",
                  "fund_company_rate", "fund_personal_rate", "retain_ratio", "staff_can_view_all"]


class EmailSettingForm(forms.ModelForm):
    """邮件设置：SMTP 与对账表发送，与常规参数分开保存。"""

    smtp_password = forms.CharField(
        label="SMTP 授权码", required=False, widget=forms.PasswordInput(render_value=False),
        help_text="加密保存，不回显；留空表示不修改",
    )
    clear_password = forms.BooleanField(label="清除已保存的授权码", required=False)

    class Meta:
        model = m.SystemSetting
        fields = ["smtp_host", "smtp_port", "smtp_security", "smtp_user", "smtp_from", "statement_cc",
                  "statement_day"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.smtp_password_enc:
            self.fields["smtp_password"].help_text = "已保存（加密，不回显）；留空表示不修改"
        self.fields["smtp_from"].help_text = f"如 {settings.COMPANY_NAME} {settings.SYSTEM_NAME} <hr@example.com>"

    def clean_statement_day(self):
        d = self.cleaned_data["statement_day"]
        if not 1 <= d <= 28:
            raise ValidationError("请填写 1 到 28")
        return d

    def save(self, commit=True):
        obj = super().save(commit=False)
        if self.cleaned_data.get("clear_password"):
            obj.smtp_password = ""
        elif self.cleaned_data.get("smtp_password"):
            obj.smtp_password = self.cleaned_data["smtp_password"]
        if commit:
            obj.save()
        return obj


# ---------------------------------------------------------------- 参与角色：发起项目


class ProjectInitiateForm(StyledMixin, forms.ModelForm):
    """参与角色发起项目：只填基本信息和付款计划，到账由管理角色登记。"""

    class Meta:
        model = m.Project
        fields = ["code", "name", "rule", "contract_amount", "intermediary_fee", "sign_date"]


class StagePlanForm(StyledMixin, forms.ModelForm):
    class Meta:
        model = m.PaymentStage
        fields = ["seq", "name", "planned_amount", "planned_date"]


class BaseStagePlanFormSet(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        live = [f for f in self.forms if f.cleaned_data and not f.cleaned_data.get("DELETE")]
        contract = self.instance.contract_amount
        planned = sum((f.cleaned_data["planned_amount"] for f in live), Decimal(0))
        if contract is not None and live and planned != contract:
            raise ValidationError(f"各阶段计划金额合计 {planned} 应等于合同额 {contract}")


StagePlanFormSet = inlineformset_factory(
    m.Project, m.PaymentStage, form=StagePlanForm, formset=BaseStagePlanFormSet, extra=1
)
