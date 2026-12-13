import datetime as dt
from decimal import Decimal

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Sum
from django.forms import inlineformset_factory

from . import models as m
from .services import quarter_settled
from .templatetags.ui import pct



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


LOCKED_QUARTER_MSG = "所在季度已分红结算，请先到“季度分红”冲正该季度再修改"


def _in_settled_quarter(dates) -> bool:
    return any(quarter_settled(d) for d in dates if d)


class RuleForm(forms.ModelForm):
    class Meta:
        model = m.Rule
        fields = ["name", "deduct_intermediary", "shareholder_ratio"]

    def clean(self):
        data = super().clean()
        # 规则比例会改变所有使用该规则项目的分配；已结算季度用过的规则不能再改比例
        if self.instance.pk and _in_settled_quarter(_settled_dates(m.PaymentStage.objects.filter(project__rule=self.instance))) \
                and {"deduct_intermediary", "shareholder_ratio"} & set(self.changed_data):
            raise ValidationError(f"该业务类型已被已结算季度的到账使用，不能修改比例（{LOCKED_QUARTER_MSG}）")
        return data


def _settled_dates(qs):
    return qs.exclude(received_date=None).values_list("received_date", flat=True)


class BaseRoleFormSet(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        for f in self.forms:
            # 被分工或过账记录引用的角色受外键保护，直接删除会抛 ProtectedError；在表单层给出可读提示
            if f.cleaned_data.get("DELETE") and f.instance.pk and (
                m.ProjectAssignment.objects.filter(role_id=f.instance.pk).exists()
                or m.AccountEntry.objects.filter(role_id=f.instance.pk).exists()
            ):
                raise ValidationError(
                    f"角色“{f.instance.name}”已被项目分工或过账记录引用，不能删除；可以不再使用它，或把比例改为 0"
                )
        if self.instance.pk and _in_settled_quarter(_settled_dates(m.PaymentStage.objects.filter(project__rule=self.instance))) \
                and any(f.cleaned_data.get("DELETE") or f.changed_data for f in self.forms if f.cleaned_data):
            raise ValidationError(f"该业务类型已被已结算季度的到账使用，不能修改角色或比例（{LOCKED_QUARTER_MSG}）")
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
        fields = ["code", "name", "rule", "contract_amount", "intermediary_fee", "sign_date",
                  "billing_mode", "usage_cycle", "contribution_priority_amount"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # 兼容不带新字段的提交（老页面、脚本、并行会话的测试）：缺失时沿用项目原值
        for name in ("billing_mode", "usage_cycle", "contribution_priority_amount"):
            self.fields[name].required = False

    def clean(self):
        data = super().clean()
        if not data.get("billing_mode"):
            data["billing_mode"] = getattr(self.instance, "billing_mode", None) or m.Project.BillingMode.FIXED
        if not data.get("usage_cycle"):
            data["usage_cycle"] = getattr(self.instance, "usage_cycle", None) or m.Project.UsageCycle.MONTH
        if "contribution_priority_amount" not in self.data:
            # 提交里没有这个字段（老页面、脚本）：沿用项目原值，不能悄悄把额度清零
            data["contribution_priority_amount"] = (
                getattr(self.instance, "contribution_priority_amount", None) or Decimal("0")
            )
        elif data.get("contribution_priority_amount") is None:
            data["contribution_priority_amount"] = Decimal("0")  # 页面里主动清空 = 关闭优先额度
        if data.get("intermediary_fee") and data.get("contract_amount") is not None:
            if data["intermediary_fee"] > data["contract_amount"]:
                raise ValidationError("居间费不能大于合同额")
        if data.get("billing_mode") == m.Project.BillingMode.USAGE and not data.get("contract_amount"):
            raise ValidationError("随量计量项目的合同额请填预估上限（大于 0）：到账合计不能超过它")
        # 合同额、居间费、业务类型、贡献优先额度都会改变已到账阶段的分配；已结算季度锁定后不能再动
        if self.instance.pk and _in_settled_quarter(_settled_dates(self.instance.stages)) and any(
            data.get(name) != getattr(self.instance, name)
            for name in ("rule", "contract_amount", "intermediary_fee", "contribution_priority_amount")
        ):
            raise ValidationError(
                f"项目有到账阶段{LOCKED_QUARTER_MSG}（不能修改合同额、居间费、业务类型或贡献优先额度）"
            )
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
        # 随量计量项目的计划金额由外部系统按期回传，不要求合计等于合同额（合同额只是预估上限）
        usage = self.instance.billing_mode == m.Project.BillingMode.USAGE
        if contract is not None and live and not usage and planned != contract:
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


class PaymentForm(StyledMixin, forms.Form):
    """快速登记回款：选一个付款阶段，录入本次实际到账金额和日期。"""

    stage = forms.ModelChoiceField(label="付款阶段", queryset=m.PaymentStage.objects.none())
    received_amount = forms.DecimalField(
        label="到账金额", max_digits=14, decimal_places=2, min_value=Decimal("0.01")
    )
    received_date = forms.DateField(label="到账日期")

    def __init__(self, *args, project=None, **kwargs):
        super().__init__(*args, **kwargs)
        if project is not None:
            self.project = project
            self.fields["stage"].queryset = project.stages.all()
            self.fields["stage"].label_from_instance = lambda s: (
                f"第{s.seq}期{s.name or ''}（计划 {s.planned_amount}，已到账 {s.received_amount}）"
            )
            self.initial.setdefault("received_date", dt.date.today())

    def clean(self):
        data = super().clean()
        stage, date, amount = data.get("stage"), data.get("received_date"), data.get("received_amount")
        if stage is not None and date is not None:
            if quarter_settled(date) or (stage.received_date and quarter_settled(stage.received_date)):
                raise ValidationError("到账日期所在季度已分红结算，请先到“季度分红”冲正该季度")
            project = getattr(self, "project", None)
            if project is not None and amount is not None:
                others = project.stages.exclude(pk=stage.pk).aggregate(s=Sum("received_amount"))["s"] or Decimal(0)
                total = others + amount
                if total > project.contract_amount:
                    raise ValidationError(f"到账合计 {total} 超过合同额 {project.contract_amount}")
        return data

    def save(self):
        stage = self.cleaned_data["stage"]
        stage.received_amount = self.cleaned_data["received_amount"]
        stage.received_date = self.cleaned_data["received_date"]
        stage.save(update_fields=["received_amount", "received_date"])
        return stage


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
            self.fields["role"].label_from_instance = lambda r: f"{r.name}（角色比例 {pct(r.ratio)}）"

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


class UsageApiSettingForm(forms.ModelForm):
    """计量回传接口：启用开关与密钥生成。密钥加密保存，明文只在生成时显示一次。"""

    regenerate_key = forms.BooleanField(
        label="重新生成密钥", required=False,
        help_text="勾选后生成新密钥，旧密钥立即失效；明文只显示一次，请立刻复制给外部系统",
    )

    class Meta:
        model = m.SystemSetting
        fields = ["usage_api_enabled"]


# ---------------------------------------------------------------- 参与角色：发起项目


class ProjectInitiateForm(StyledMixin, forms.ModelForm):
    """参与角色发起项目：只填基本信息和付款计划，到账由管理角色登记。"""

    class Meta:
        model = m.Project
        fields = ["code", "name", "rule", "contract_amount", "intermediary_fee", "sign_date",
                  "billing_mode", "usage_cycle", "contribution_priority_amount"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ("billing_mode", "usage_cycle", "contribution_priority_amount"):
            self.fields[name].required = False

    def clean(self):
        data = super().clean()
        if not data.get("billing_mode"):
            data["billing_mode"] = m.Project.BillingMode.FIXED
        if not data.get("usage_cycle"):
            data["usage_cycle"] = m.Project.UsageCycle.MONTH
        if data.get("contribution_priority_amount") is None:
            data["contribution_priority_amount"] = Decimal("0")
        if data.get("intermediary_fee") and data.get("contract_amount") is not None:
            if data["intermediary_fee"] > data["contract_amount"]:
                raise ValidationError("居间费不能大于合同额")
        if data.get("billing_mode") == m.Project.BillingMode.USAGE and not data.get("contract_amount"):
            raise ValidationError("随量计量项目的合同额请填预估上限（大于 0）：到账合计不能超过它")
        return data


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
        # 随量计量项目的阶段由外部系统按期回传，发起时不需要预先维护计划
        if self.instance.billing_mode == m.Project.BillingMode.USAGE:
            return
        if contract is not None and live and planned != contract:
            raise ValidationError(f"各阶段计划金额合计 {planned} 应等于合同额 {contract}")


StagePlanFormSet = inlineformset_factory(
    m.Project, m.PaymentStage, form=StagePlanForm, formset=BaseStagePlanFormSet, extra=1
)
