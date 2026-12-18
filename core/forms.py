import datetime as dt
from decimal import Decimal

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.forms import inlineformset_factory

from . import models as m
from .services import MONTH_RE, QUARTER_RE, quarter_settled
from .templatetags.ui import pct


class AutoSeqStageFormSetMixin:
    """阶段序号由系统按行顺序自动编号（1、2、3…），表单里不再出现该字段。

    保存时先把库里已有阶段整体挪到临时序号，再按提交的行顺序落最终序号，
    重排或删除中间行都不会撞 (project, seq) 唯一约束。
    """

    # 重排时临时序号起点，避开 1..n 的正式序号
    SEQ_TEMP_BASE = 10000

    def _live_forms(self):
        return [f for f in self.forms if f.cleaned_data and not f.cleaned_data.get("DELETE")]

    def save(self, commit=True):
        live = self._live_forms()
        if not commit:
            for i, form in enumerate(live, start=1):
                form.instance.seq = i
            return super().save(commit=False)
        with transaction.atomic():
            # 1) 现有阶段整体挪到临时序号，腾出 1..n（项目还没落库时没有存量阶段）
            if self.instance.pk:
                existing = list(m.PaymentStage.objects.filter(project=self.instance).order_by("pk"))
                for i, stage in enumerate(existing, start=1):
                    m.PaymentStage.objects.filter(pk=stage.pk).update(seq=self.SEQ_TEMP_BASE + i)
            # 2) 按提交行顺序赋最终序号，交由 formset 落库（新增、修改、删除）
            for i, form in enumerate(live, start=1):
                form.instance.seq = i
            result = super().save(commit=True)
            # 3) 未改动的行不会被 formset 保存，这里统一按行顺序回写；表单外的残留行顺延
            ordered = [f.instance.pk for f in live if f.instance.pk]
            rest = list(
                m.PaymentStage.objects.filter(project=self.instance)
                .exclude(pk__in=ordered).order_by("pk").values_list("pk", flat=True)
            )
            for i, pk in enumerate(ordered + rest, start=1):
                m.PaymentStage.objects.filter(pk=pk).update(seq=i)
            for i, form in enumerate(live, start=1):
                form.instance.seq = i
            return result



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
            raise ValidationError(f"该分配规则已被已结算季度的到账使用，不能修改比例（{LOCKED_QUARTER_MSG}）")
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
            raise ValidationError(f"该分配规则已被已结算季度的到账使用，不能修改角色或比例（{LOCKED_QUARTER_MSG}）")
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
    """项目表单基类：通用字段与校验。按合同类型拆出 FixedProjectForm / UsageProjectForm 两个子类。"""

    usage_api_token = forms.CharField(
        label="接口凭据", required=False, widget=forms.PasswordInput(render_value=False),
        help_text="加密保存，不回显；留空表示不修改",
    )
    clear_usage_token = forms.BooleanField(label="清除已保存的接口凭据", required=False)

    class Meta:
        model = m.Project
        fields = ["name", "rule", "contract_amount", "intermediary_fee", "sign_date",
                  "billing_mode", "usage_cycle", "contribution_priority_amount",
                  "usage_api_url", "usage_api_auth", "usage_rate", "usage_amount_path", "usage_sync_enabled"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # 兼容不带新字段的提交（老页面、脚本、并行会话的测试）：缺失时沿用项目原值。
        # 子类只保留各自合同类型的字段，循环里先判断字段是否存在。
        for name in ("billing_mode", "usage_cycle", "contribution_priority_amount",
                     "usage_api_url", "usage_api_auth", "usage_rate", "usage_amount_path", "usage_sync_enabled"):
            if name in self.fields:
                self.fields[name].required = False
        if self.instance.usage_api_token_enc:
            self.fields["usage_api_token"].help_text = "已保存（加密，不回显）；留空表示不修改"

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
            data["contribution_priority_amount"] = Decimal("0")  # 页面里主动清空 = 关闭优先贡献分配额度
        url = (data.get("usage_api_url") or "").strip()
        data["usage_api_url"] = url
        if not data.get("usage_amount_path"):
            data["usage_amount_path"] = "business_amount"
        if url and not url.startswith(("http://", "https://")):
            raise ValidationError("周边系统接口地址必须以 http:// 或 https:// 开头")
        if url and not data.get("usage_rate"):
            raise ValidationError("填写了周边系统接口地址，请同时填写随量比例（0.02 表示 2%）")
        if data.get("intermediary_fee") and data.get("contract_amount") is not None:
            if data["intermediary_fee"] > data["contract_amount"]:
                raise ValidationError("居间费不能大于合同额")
        # 合同额、居间费、分配规则、优先贡献分配额度都会改变已到账阶段的分配；已结算季度锁定后不能再动。
        # 只检查本表单实际包含的字段（随量表单没有合同额/居间费）。
        locked = [n for n in ("rule", "contract_amount", "intermediary_fee", "contribution_priority_amount")
                  if n in self.fields]
        if self.instance.pk and _in_settled_quarter(_settled_dates(self.instance.stages)) and any(
            data.get(name) != getattr(self.instance, name) for name in locked
        ):
            raise ValidationError(
                f"项目有到账阶段{LOCKED_QUARTER_MSG}（不能修改合同额、居间费、分配规则或优先贡献分配额度）"
            )
        return data

    def save(self, commit=True):
        obj = super().save(commit=False)
        if self.cleaned_data.get("clear_usage_token"):
            obj.usage_api_token = ""
        elif self.cleaned_data.get("usage_api_token"):
            obj.usage_api_token = self.cleaned_data["usage_api_token"]
        if commit:
            obj.save()
        return obj


class FixedProjectForm(ProjectForm):
    """固定合同项目：填合同额、居间费和付款阶段明细（各阶段计划合计等于合同额）。"""

    class Meta(ProjectForm.Meta):
        fields = ["name", "rule", "contract_amount", "intermediary_fee", "sign_date"]


class UsageProjectForm(ProjectForm):
    """随量计量合同项目：不设合同额和居间费，按业务流水 × 随量比例计费，应收款由本系统向周边系统拉取。"""

    class Meta(ProjectForm.Meta):
        fields = ["name", "rule", "sign_date", "contribution_priority_amount",
                  "usage_cycle", "usage_rate", "usage_amount_path",
                  "usage_api_url", "usage_api_auth", "usage_sync_enabled"]

    def save(self, commit=True):
        obj = super().save(commit=False)
        # 随量项目没有合同额概念：新建时置 0（分配引擎对随量不再使用合同额），编辑时保留原值不动
        if obj.contract_amount is None:
            obj.contract_amount = Decimal("0")
        if commit:
            obj.save()
        return obj


class StageForm(StyledMixin, forms.ModelForm):
    class Meta:
        model = m.PaymentStage
        fields = ["name", "planned_amount", "planned_date", "received_amount", "received_date", "period_key"]

    def clean(self):
        data = super().clean()
        if data.get("received_amount") and not data.get("received_date"):
            raise ValidationError("填写了到账金额，请填写到账日期")
        if data.get("received_date") and not data.get("received_amount"):
            raise ValidationError("填写了到账日期，请填写到账金额")
        return data

    def save(self, commit=True):
        obj = super().save(commit=False)
        # 人工改过的阶段一律视为手工维护：拉取永远不覆盖手工数据
        if obj.pk and self.changed_data:
            obj.source = m.PaymentStage.Source.MANUAL
        if commit:
            obj.save()
        return obj


class BaseStageFormSet(AutoSeqStageFormSetMixin, forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        live = [f for f in self.forms if f.cleaned_data and not f.cleaned_data.get("DELETE")]
        # 阶段序号由系统按行顺序编号，报错信息里的“第几期”按提交行顺序算
        row_no = {id(f): i for i, f in enumerate(live, start=1)}
        for f in self.forms:
            if f.cleaned_data.get("DELETE") and f.instance.pk and f.instance.accountentry_set.exists():
                raise ValidationError(f"第{f.instance.seq}期已有过账记录，不能删除（可把到账金额改为 0 冲回）。")
        contract = self.instance.contract_amount
        planned = sum((f.cleaned_data["planned_amount"] for f in live), Decimal(0))
        # 随量计量项目的应收款由本系统按业务流水计费，没有合同额，不校验计划合计与到账上限
        usage = self.instance.billing_mode == m.Project.BillingMode.USAGE
        if contract is not None and live and not usage and planned != contract:
            raise ValidationError(f"各阶段计划金额合计 {planned} 应等于合同额 {contract}")
        received = sum((f.cleaned_data.get("received_amount") or 0 for f in live), Decimal(0))
        if contract is not None and not usage and received > contract:
            raise ValidationError(f"到账合计 {received} 超过合同额 {contract}")
        if usage:
            # 手工补录要标明期间，拉取据此识别并跳过该期间
            pattern = MONTH_RE if self.instance.usage_cycle == m.Project.UsageCycle.MONTH else QUARTER_RE
            want = "YYYY-MM" if self.instance.usage_cycle == m.Project.UsageCycle.MONTH else "YYYY-Qn"
            seen = {}
            for f in live:
                key = (f.cleaned_data.get("period_key") or "").strip().upper()
                if not key:
                    continue
                if not pattern.match(key):
                    raise ValidationError(f"第{row_no[id(f)]}期的计量期间格式应为 {want}")
                if key in seen:
                    raise ValidationError(f"计量期间 {key} 重复（第{seen[key]}期和第{row_no[id(f)]}期）")
                seen[key] = row_no[id(f)]
        for f in live:
            # 表单校验后 instance 已被新值覆盖，从数据库取原值
            old = m.PaymentStage.objects.filter(pk=f.instance.pk).first() if f.instance.pk else None
            new_amt, new_date = f.cleaned_data.get("received_amount") or 0, f.cleaned_data.get("received_date")
            if old and (old.received_amount, old.received_date) == (new_amt, new_date):
                continue
            dates = {d for d in (old.received_date if old else None, new_date) if d}
            if any(quarter_settled(d) for d in dates):
                raise ValidationError(f"第{row_no[id(f)]}期到账所在季度已分红结算，请先冲正该季度")


StageFormSet = inlineformset_factory(m.Project, m.PaymentStage, form=StageForm, formset=BaseStageFormSet, extra=1)


class PaymentForm(StyledMixin, forms.Form):
    """快速登记回款：录入本次实际到账金额和日期。

    传入 fixed_stage 时为“按回款提示执行回款”：项目与阶段已由提示确定，只填金额与日期。
    """

    stage = forms.ModelChoiceField(label="付款阶段", queryset=m.PaymentStage.objects.none())
    received_amount = forms.DecimalField(
        label="到账金额", max_digits=14, decimal_places=2, min_value=Decimal("0.01")
    )
    received_date = forms.DateField(label="到账日期")

    def __init__(self, *args, project=None, fixed_stage=None, **kwargs):
        super().__init__(*args, **kwargs)
        if project is not None:
            self.project = project
            self.fields["stage"].queryset = project.stages.all()
            self.fields["stage"].label_from_instance = lambda s: (
                f"第{s.seq}期{s.name or ''}（计划 {s.planned_amount}，已到账 {s.received_amount}）"
            )
            self.initial.setdefault("received_date", dt.date.today())
        if fixed_stage is not None:
            self.fixed_stage = fixed_stage
            self.fields["stage"].queryset = m.PaymentStage.objects.filter(pk=fixed_stage.pk)
            self.fields["stage"].widget = forms.HiddenInput()
            self.initial.setdefault("stage", fixed_stage.pk)
            if fixed_stage.received_date:  # 编辑已有回款记录：初值取当前到账值
                self.initial["received_amount"] = fixed_stage.received_amount
                self.initial["received_date"] = fixed_stage.received_date
            else:  # 按回款提示登记下一待回款阶段：金额默认填入计划未收余额
                remaining = fixed_stage.planned_amount - fixed_stage.received_amount
                if remaining > 0:
                    self.initial.setdefault("received_amount", remaining)

    def clean(self):
        data = super().clean()
        stage, date, amount = data.get("stage"), data.get("received_date"), data.get("received_amount")
        if stage is not None and date is not None:
            if quarter_settled(date) or (stage.received_date and quarter_settled(stage.received_date)):
                raise ValidationError("到账日期所在季度已分红结算，请先到“季度分红”冲正该季度")
            project = getattr(self, "project", None)
            # 上限校验只针对固定合同项目；随量计量按业务流水计费，没有合同额上限
            if project is not None and amount is not None \
                    and project.billing_mode != m.Project.BillingMode.USAGE:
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


class ProjectPaymentForm(StyledMixin, forms.Form):
    """工具栏“新增回款”：人工选择项目后登记到账，用于系统没有提醒的回款。

    固定合同：必须选择该项目的付款阶段（按阶段回款）；
    随量合同：填计量期间（随量回款），期间已有阶段则复用，没有则按本次到账金额新建回款阶段。
    """

    project = forms.ModelChoiceField(label="项目", queryset=m.Project.objects.none())
    stage = forms.ModelChoiceField(label="付款阶段（固定合同）", queryset=m.PaymentStage.objects.none(), required=False)
    period_key = forms.CharField(
        label="计量期间（随量合同）", max_length=16, required=False,
        help_text="如 2026-11（按月）或 2026-Q1（按季）；期间已有阶段自动匹配，没有则新建回款阶段",
    )
    received_amount = forms.DecimalField(
        label="到账金额", max_digits=14, decimal_places=2, min_value=Decimal("0.01")
    )
    received_date = forms.DateField(label="到账日期")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["project"].queryset = m.Project.objects.order_by("code")
        self.fields["stage"].queryset = (m.PaymentStage.objects.select_related("project")
                                         .order_by("project__code", "seq"))
        self.fields["stage"].label_from_instance = lambda s: (
            f"{s.project.code} {s.project.name} · 第{s.seq}期{s.name or ''}"
            f"（计划 {s.planned_amount}，已到账 {s.received_amount}）"
        )
        self.initial.setdefault("received_date", dt.date.today())

    def clean(self):
        data = super().clean()
        project, stage = data.get("project"), data.get("stage")
        date, amount = data.get("received_date"), data.get("received_amount")
        period = (data.get("period_key") or "").strip()
        data["period_key"] = period
        if project is None:
            return data
        if project.billing_mode == m.Project.BillingMode.USAGE:
            data["stage"] = None
            if not period:
                raise ValidationError("随量合同请填写计量期间（如 2026-11 或 2026-Q1）")
            existing = project.stages.filter(period_key=period).first()
            if existing and existing.received_date and quarter_settled(existing.received_date):
                raise ValidationError("该期间回款所在季度已分红结算，请先到“季度分红”冲正该季度")
            if existing is None and date is not None and quarter_settled(date):
                raise ValidationError("到账日期所在季度已分红结算，请先到“季度分红”冲正该季度")
            return data
        data["period_key"] = ""
        if stage is None:
            raise ValidationError("固定合同请选择该项目的付款阶段")
        if stage.project_id != project.pk:
            raise ValidationError("付款阶段不属于所选项目，请重新选择")
        if date is not None:
            if quarter_settled(date) or (stage.received_date and quarter_settled(stage.received_date)):
                raise ValidationError("到账日期所在季度已分红结算，请先到“季度分红”冲正该季度")
            if stage.project.billing_mode != m.Project.BillingMode.USAGE and amount is not None:
                others = (stage.project.stages.exclude(pk=stage.pk)
                          .aggregate(s=Sum("received_amount"))["s"] or Decimal(0))
                total = others + amount
                if total > stage.project.contract_amount:
                    raise ValidationError(f"到账合计 {total} 超过合同额 {stage.project.contract_amount}")
        return data

    def save(self):
        project = self.cleaned_data["project"]
        amount, date = self.cleaned_data["received_amount"], self.cleaned_data["received_date"]
        if project.billing_mode == m.Project.BillingMode.USAGE:
            period = self.cleaned_data["period_key"]
            stage = project.stages.filter(period_key=period).first()
            if stage is None:
                stage = m.PaymentStage(project=project, period_key=period, planned_amount=amount,
                                       name=f"{period} 随量回款")
            stage.received_amount = amount
            stage.received_date = date
            stage.save()
            return stage
        stage = self.cleaned_data["stage"]
        stage.received_amount = amount
        stage.received_date = date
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
            self.fields["role"].label_from_instance = lambda r: f"{r.name}（到账金额的 {pct(r.ratio)}）"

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

    usage_api_token = forms.CharField(
        label="接口凭据", required=False, widget=forms.PasswordInput(render_value=False),
        help_text="加密保存，不回显；留空表示不填写",
    )

    class Meta:
        model = m.Project
        fields = ["name", "rule", "contract_amount", "intermediary_fee", "sign_date",
                  "billing_mode", "usage_cycle", "contribution_priority_amount",
                  "usage_api_url", "usage_api_auth", "usage_rate", "usage_amount_path", "usage_sync_enabled"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ("billing_mode", "usage_cycle", "contribution_priority_amount",
                     "usage_api_url", "usage_api_auth", "usage_rate", "usage_amount_path", "usage_sync_enabled"):
            self.fields[name].required = False
        # 合同额、居间费只对固定合同有意义：随量发起时不填，由 clean 统一置 0
        self.fields["contract_amount"].required = False
        self.fields["intermediary_fee"].required = False

    def clean(self):
        data = super().clean()
        if not data.get("billing_mode"):
            data["billing_mode"] = m.Project.BillingMode.FIXED
        if not data.get("usage_cycle"):
            data["usage_cycle"] = m.Project.UsageCycle.MONTH
        if data.get("contribution_priority_amount") is None:
            data["contribution_priority_amount"] = Decimal("0")
        url = (data.get("usage_api_url") or "").strip()
        data["usage_api_url"] = url
        if not data.get("usage_amount_path"):
            data["usage_amount_path"] = "business_amount"
        if url and not url.startswith(("http://", "https://")):
            raise ValidationError("周边系统接口地址必须以 http:// 或 https:// 开头")
        if url and not data.get("usage_rate"):
            raise ValidationError("填写了周边系统接口地址，请同时填写随量比例（0.02 表示 2%）")
        if data.get("billing_mode") == m.Project.BillingMode.USAGE:
            # 随量计量项目没有合同额和居间费概念：按业务流水 × 随量比例计费
            data["contract_amount"] = Decimal("0")
            data["intermediary_fee"] = data.get("intermediary_fee") or Decimal("0")
        else:
            if not data.get("contract_amount"):
                raise ValidationError("请填写合同额")
            data["intermediary_fee"] = data.get("intermediary_fee") or Decimal("0")
            if data.get("intermediary_fee") and data["intermediary_fee"] > data["contract_amount"]:
                raise ValidationError("居间费不能大于合同额")
        return data

    def save(self, commit=True):
        obj = super().save(commit=False)
        if self.cleaned_data.get("usage_api_token"):
            obj.usage_api_token = self.cleaned_data["usage_api_token"]
        if commit:
            obj.save()
        return obj


class StagePlanForm(StyledMixin, forms.ModelForm):
    class Meta:
        model = m.PaymentStage
        fields = ["name", "planned_amount", "planned_date"]


class BaseStagePlanFormSet(AutoSeqStageFormSetMixin, forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        live = [f for f in self.forms if f.cleaned_data and not f.cleaned_data.get("DELETE")]
        contract = self.instance.contract_amount
        planned = sum((f.cleaned_data["planned_amount"] for f in live), Decimal(0))
        # 随量计量项目的应收款由本系统拉取，发起时不需要预先维护计划
        if self.instance.billing_mode == m.Project.BillingMode.USAGE:
            return
        if contract is not None and live and planned != contract:
            raise ValidationError(f"各阶段计划金额合计 {planned} 应等于合同额 {contract}")


StagePlanFormSet = inlineformset_factory(
    m.Project, m.PaymentStage, form=StagePlanForm, formset=BaseStagePlanFormSet, extra=1
)
