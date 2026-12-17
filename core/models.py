"""收益分配系统数据模型。

金额统一用 Decimal（元，保留 2 位），比例用 Decimal（0.5 表示 50%）。
"""
import re
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import IntegrityError, models, transaction
from django.db.models import Max
from django.utils import timezone

MONEY = dict(max_digits=14, decimal_places=2)
RATIO = dict(max_digits=7, decimal_places=4)
# 比例类取值 0 到 1（写成小数）；金额分“不能为负”和“必须大于 0”两档
RATE = dict(RATIO, validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("1"))])
NON_NEGATIVE = [MinValueValidator(Decimal("0"))]
POSITIVE = [MinValueValidator(Decimal("0.01"))]

# 项目编号：P001 ~ P999，系统自动顺延
PROJECT_CODE_RE = re.compile(r"^P(\d{3})$")
PROJECT_CODE_MAX = 999


class SystemSetting(models.Model):
    """系统参数（单条记录），GL 可在页面修改。"""

    partner_base = models.DecimalField("合伙人社保公积金基数", **MONEY, default=Decimal("7000"), validators=NON_NEGATIVE)
    staff_base = models.DecimalField("非合伙人社保公积金基数", **MONEY, default=Decimal("5000"), validators=NON_NEGATIVE)
    social_company_rate = models.DecimalField("社保公司比例", **RATE, default=Decimal("0.26"))
    social_personal_rate = models.DecimalField("社保个人比例", **RATE, default=Decimal("0.10"))
    fund_company_rate = models.DecimalField("公积金公司比例", **RATE, default=Decimal("0.10"))
    fund_personal_rate = models.DecimalField("公积金个人比例", **RATE, default=Decimal("0.10"))
    retain_ratio = models.DecimalField(
        "盈利季度留存比例", **RATE, default=Decimal("0"), help_text="留存到公司账户，0 表示全额分红"
    )
    staff_can_view_all = models.BooleanField(
        "非合伙人可查看全部数据", default=False, help_text="不勾选时，非合伙人登录后只能看自己的账户和贡献"
    )

    # 邮件（留空则使用 .env 中的 HRS_EMAIL_* 配置）
    smtp_host = models.CharField("SMTP 服务器", max_length=100, blank=True, help_text="如 smtp.exmail.qq.com")
    smtp_port = models.PositiveIntegerField("SMTP 端口", null=True, blank=True, help_text="SSL 一般 465，TLS 一般 587")
    smtp_security = models.CharField(
        "加密方式", max_length=4, choices=[("ssl", "SSL"), ("tls", "STARTTLS"), ("none", "不加密")], default="ssl"
    )
    smtp_user = models.CharField("SMTP 账号", max_length=100, blank=True)
    smtp_password_enc = models.TextField("SMTP 授权码（加密）", blank=True, editable=False)
    smtp_from = models.CharField("发件人", max_length=150, blank=True, help_text="如 公司名 系统名 <hr@example.com>")
    statement_cc = models.CharField("对账表抄送", max_length=300, blank=True, help_text="多个用逗号分隔")
    statement_day = models.PositiveSmallIntegerField("每月发送日", default=5)

    class Meta:
        verbose_name = verbose_name_plural = "系统参数"

    def __str__(self):
        return "系统参数"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get(cls) -> "SystemSetting":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @property
    def smtp_password(self) -> str:
        from .crypto import decrypt

        return decrypt(self.smtp_password_enc)

    @smtp_password.setter
    def smtp_password(self, value: str):
        from .crypto import encrypt

        self.smtp_password_enc = encrypt(value) if value else ""

    @property
    def social_self_rate(self) -> Decimal:
        """提高基数时社保超额部分个人承担比例 = 公司比例 + 个人比例。"""
        return self.social_company_rate + self.social_personal_rate

    @property
    def fund_self_rate(self) -> Decimal:
        return self.fund_company_rate + self.fund_personal_rate


class Partner(models.Model):
    """人员：合伙人（GP/LP）和非合伙人贡献人（员工等）。

    非合伙人只有贡献收益，不参与分红（持股份额为 0）。所有人员都有收益账户。
    """

    class Identity(models.TextChoices):
        GP = "GP", "普通合伙人(GP)"
        LP = "LP", "有限合伙人(LP)"
        STAFF = "STAFF", "非合伙人"

    name = models.CharField("姓名", max_length=50, unique=True)
    user = models.OneToOneField(
        "auth.User", null=True, blank=True, on_delete=models.SET_NULL, verbose_name="登录账号",
        help_text="关联后此人登录可看到自己的账户",
    )
    share_ratio = models.DecimalField("持股份额", **RATE, default=0, help_text="0.2 表示 20%")
    identity = models.CharField("身份", max_length=5, choices=Identity.choices)
    email = models.EmailField("邮箱", blank=True)
    insured = models.BooleanField("公司参保", default=True, help_text="公司为其缴纳社保公积金，按人头自动计入固定费用")
    social_base = models.DecimalField(
        "社保实际基数", **MONEY, null=True, blank=True, help_text="留空=公司标准基数（合伙人 7000，非合伙人 5000）"
    )
    fund_base = models.DecimalField("公积金实际基数", **MONEY, null=True, blank=True, help_text="留空=公司标准基数")
    receives_dividend = models.BooleanField("参与分红", default=True, help_text="控制 LP 等是否参与季度分红")
    must_change_password = models.BooleanField("下次登录须改密码", default=False, editable=False)
    active = models.BooleanField("在职", default=True)

    class Meta:
        verbose_name = verbose_name_plural = "人员"

    def __str__(self):
        return self.name

    @property
    def is_partner(self) -> bool:
        return self.identity != self.Identity.STAFF

    @property
    def company_base(self) -> Decimal:
        """公司承担的社保公积金基数。"""
        cfg = SystemSetting.get()
        return cfg.partner_base if self.is_partner else cfg.staff_base

    def clean(self):
        from django.core.exceptions import ValidationError

        if not self.is_partner and (self.share_ratio or self.receives_dividend):
            raise ValidationError("非合伙人不能持股或参与分红")


class Rule(models.Model):
    """分配规则，例如软件研发、系统运维。"""

    name = models.CharField("分配规则", max_length=50, unique=True)
    deduct_intermediary = models.BooleanField("基数扣除居间费", default=True)
    shareholder_ratio = models.DecimalField("全体股东比例", **RATE, default=Decimal("0.5"))

    class Meta:
        verbose_name = verbose_name_plural = "分配规则"

    def __str__(self):
        return self.name


class RuleRole(models.Model):
    """规则下的贡献人角色及比例，例如“销售和回款 10%”。"""

    rule = models.ForeignKey(Rule, on_delete=models.CASCADE, related_name="roles", verbose_name="规则")
    name = models.CharField("角色", max_length=50)
    ratio = models.DecimalField("比例", **RATE)
    includes_salary = models.BooleanField(
        "含人员工资", default=False, help_text="勾选后该角色金额先扣除项目登记的人员工资，余额再分给贡献人"
    )

    class Meta:
        verbose_name = verbose_name_plural = "规则角色"
        unique_together = ("rule", "name")

    def __str__(self):
        return f"{self.rule.name}-{self.name}"


class Project(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "草稿"
        PENDING = "pending", "待审核"
        ACTIVE = "active", "进行中"
        DONE = "done", "已完结"
        ARCHIVED = "archived", "已归档"

    class BillingMode(models.TextChoices):
        FIXED = "fixed", "固定合同"
        USAGE = "usage", "随量计量"

    class UsageCycle(models.TextChoices):
        MONTH = "month", "按月"
        QUARTER = "quarter", "按季"

    class UsageAuth(models.TextChoices):
        NONE = "none", "不认证"
        API_KEY = "api_key", "X-API-Key"
        BEARER = "bearer", "Bearer Token"

    code = models.CharField(
        "项目编号", max_length=50, unique=True, blank=True, editable=False,
        help_text="系统自动编号（P001 起顺延），保存时自动生成，不接受人工填写"
    )
    name = models.CharField("项目名称", max_length=200)
    rule = models.ForeignKey(Rule, on_delete=models.PROTECT, verbose_name="分配规则")
    contract_amount = models.DecimalField("合同额", **MONEY, validators=[MinValueValidator(0)])
    intermediary_fee = models.DecimalField("居间费", **MONEY, default=0, validators=[MinValueValidator(0)])
    sign_date = models.DateField("签订日期", null=True, blank=True)
    initiator = models.ForeignKey(
        Partner, null=True, blank=True, on_delete=models.SET_NULL, related_name="initiated_projects",
        verbose_name="发起人", help_text="在“我的账户”发起项目的人员；历史项目可为空"
    )
    status = models.CharField("状态", max_length=10, choices=Status.choices, default=Status.ACTIVE)
    billing_mode = models.CharField(
        "收费模式", max_length=10, choices=BillingMode.choices, default=BillingMode.FIXED,
        help_text="随量计量项目按业务流水比率收费，应收款由本系统向周边系统拉取，不预先维护回款阶段"
    )
    usage_cycle = models.CharField(
        "计量周期", max_length=10, choices=UsageCycle.choices, default=UsageCycle.MONTH,
        help_text="随量计量项目的拉取周期：按月或按季"
    )
    contribution_priority_amount = models.DecimalField(
        "优先贡献分配额度", **MONEY, default=Decimal("0"), validators=NON_NEGATIVE,
        help_text="项目级累计回款额度：额度内回款全部归贡献收益（不扣人员工资），超出部分回归比例机制；0 表示不启用"
    )

    # 随量计量项目：对外接口与随量比例（固定合同项目留空）
    usage_api_url = models.CharField(
        "周边系统接口地址", max_length=300, blank=True,
        help_text="本系统按 GET {地址}?project_code={项目编号}&period={期间} 拉取业务流水"
    )
    usage_api_auth = models.CharField(
        "接口认证方式", max_length=10, choices=UsageAuth.choices, default=UsageAuth.NONE
    )
    usage_api_token_enc = models.TextField("接口凭据（加密）", blank=True, editable=False)
    usage_rate = models.DecimalField(
        "随量比例", **RATE, default=Decimal("0"), help_text="0.02 表示 2%；计划付款金额 = 业务流水 × 比例"
    )
    usage_amount_path = models.CharField(
        "业务流水字段路径", max_length=100, blank=True, default="business_amount",
        help_text="响应 JSON 里取业务流水的字段路径，点号分隔，如 data.business_amount"
    )
    usage_sync_enabled = models.BooleanField(
        "参与定时拉取", default=False, help_text="勾选后由定时任务按期自动拉取；不勾选只能手动同步或手工补录"
    )
    usage_last_sync_at = models.DateTimeField("最近同步时间", null=True, blank=True, editable=False)
    usage_last_sync_result = models.CharField("最近同步结果", max_length=200, blank=True, editable=False)

    class Meta:
        verbose_name = verbose_name_plural = "项目"

    def __str__(self):
        return f"{self.code} {self.name}"

    @classmethod
    def next_code(cls) -> str:
        """下一个项目编号：P001 起顺延，取现有最大编号 +1；用满 P999 后拒绝新建。"""
        used = [
            int(matched.group(1))
            for code in cls.objects.values_list("code", flat=True)
            if (matched := PROJECT_CODE_RE.match((code or "").strip()))
        ]
        nxt = (max(used) + 1) if used else 1
        if nxt > PROJECT_CODE_MAX:
            raise ValidationError("项目编号已用完（P001-P999），请先归档或删除不再使用的项目")
        return f"P{nxt:03d}"

    def save(self, *args, **kwargs):
        """项目编号由系统自动生成：P001 起顺延，不接受人工填写。"""
        if self.code:
            return super().save(*args, **kwargs)
        # 并发新建可能撞号：撞唯一约束就重新取号再试
        for _ in range(5):
            self.code = self.next_code()
            try:
                with transaction.atomic():
                    return super().save(*args, **kwargs)
            except IntegrityError:
                self.code = ""
        raise ValidationError("项目编号生成冲突，请重试")

    @property
    def base_amount(self) -> Decimal:
        """分配基数：合同额，或合同额 - 居间费。"""
        if self.rule.deduct_intermediary:
            return self.contract_amount - self.intermediary_fee
        return self.contract_amount

    @property
    def usage_api_token(self) -> str:
        from .crypto import decrypt

        return decrypt(self.usage_api_token_enc)

    @usage_api_token.setter
    def usage_api_token(self, value: str):
        from .crypto import encrypt

        self.usage_api_token_enc = encrypt(value) if value else ""


class PaymentStage(models.Model):
    """项目付款阶段（从表）。实际到账后才参与分配。"""

    class Source(models.TextChoices):
        MANUAL = "manual", "手工维护"
        PULL = "pull", "接口拉取"

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="stages", verbose_name="项目")
    seq = models.PositiveSmallIntegerField(
        "阶段序号", editable=False, help_text="系统按行顺序自动编号（1、2、3…），不接受人工填写"
    )
    name = models.CharField("阶段名称", max_length=100, blank=True)
    planned_amount = models.DecimalField("计划付款金额", **MONEY, validators=NON_NEGATIVE)
    planned_date = models.DateField("计划付款日期", null=True, blank=True)
    received_amount = models.DecimalField("实际到账金额", **MONEY, default=0, validators=NON_NEGATIVE)
    received_date = models.DateField("实际到账日期", null=True, blank=True)
    period_key = models.CharField(
        "计量期间", max_length=16, blank=True, default="", db_index=True,
        help_text="随量计量项目的期间标识，如 2026-01 或 2026-Q1；固定合同阶段留空"
    )
    source = models.CharField("来源", max_length=10, choices=Source.choices, default=Source.MANUAL)
    business_amount = models.DecimalField(
        "业务流水", **MONEY, null=True, blank=True, validators=NON_NEGATIVE, help_text="从周边系统拉取到的计量依据，仅留痕"
    )
    rate = models.DecimalField("费率", **RATE, null=True, blank=True, help_text="0.02 表示 2%，仅留痕")

    class Meta:
        verbose_name = verbose_name_plural = "付款阶段"
        ordering = ("project", "seq")
        unique_together = ("project", "seq")

    def __str__(self):
        return f"{self.project.code}-第{self.seq}期"

    def save(self, *args, **kwargs):
        """阶段序号由系统自动编号：未指定时取本项目最大序号 +1。"""
        if self.seq is None:
            top = PaymentStage.objects.filter(project_id=self.project_id).aggregate(s=Max("seq"))["s"] or 0
            self.seq = top + 1
        super().save(*args, **kwargs)


class UsageSyncLog(models.Model):
    """向周边系统拉取计量数据的调用记录（成功、失败、跳过都记，便于排查与对账）。"""

    class Result(models.TextChoices):
        OK = "ok", "成功"
        ERROR = "error", "失败"
        SKIPPED = "skipped", "跳过"

    created_at = models.DateTimeField("同步时间", auto_now_add=True)
    project = models.ForeignKey(
        Project, null=True, blank=True, on_delete=models.SET_NULL, related_name="usage_sync_logs", verbose_name="项目"
    )
    period_key = models.CharField("计量期间", max_length=16, blank=True)
    target_url = models.CharField("目标地址", max_length=300, blank=True)
    http_status = models.PositiveSmallIntegerField("HTTP 状态码", null=True, blank=True)
    elapsed_ms = models.PositiveIntegerField("耗时（毫秒）", null=True, blank=True)
    request_query = models.CharField("请求参数", max_length=300, blank=True)
    response_body = models.TextField("响应内容", blank=True)
    result = models.CharField("结果", max_length=10, choices=Result.choices, default=Result.OK)
    message = models.CharField("说明", max_length=300, blank=True)

    class Meta:
        verbose_name = verbose_name_plural = "计量拉取记录"
        ordering = ("-created_at", "-id")

    def __str__(self):
        return f"{self.created_at:%Y-%m-%d %H:%M} {self.project or '-'} {self.period_key} {self.result}"


class ProjectAssignment(models.Model):
    """项目分工：某角色由哪些合伙人承担，各占多少。"""

    class Status(models.TextChoices):
        PENDING = "pending", "申请中"
        CONFIRMED = "confirmed", "已确认"
        REJECTED = "rejected", "已拒绝"
        WITHDRAWN = "withdrawn", "已撤回"

    class Source(models.TextChoices):
        ASSIGNED = "assigned", "管理员指派"
        CLAIM = "claim", "本人申请"

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="assignments", verbose_name="项目")
    role = models.ForeignKey(RuleRole, on_delete=models.PROTECT, verbose_name="角色")
    partner = models.ForeignKey(Partner, on_delete=models.PROTECT, verbose_name="贡献人")
    percent = models.DecimalField("角色内占比", **RATE, default=Decimal("1"))
    status = models.CharField("状态", max_length=10, choices=Status.choices, default=Status.CONFIRMED)
    source = models.CharField("来源", max_length=10, choices=Source.choices, default=Source.ASSIGNED)
    note = models.CharField("备注", max_length=200, blank=True)
    created_at = models.DateTimeField("申请时间", default=timezone.now)
    confirmed_by = models.ForeignKey(
        "auth.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="confirmed_assignments",
        verbose_name="确认人"
    )

    class Meta:
        verbose_name = verbose_name_plural = "项目分工"
        unique_together = ("project", "role", "partner")


class ProjectProgress(models.Model):
    """项目进展记录：发起人或管理员按时间线登记。"""

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="progress", verbose_name="项目")
    date = models.DateField("日期")
    content = models.CharField("进展", max_length=300)
    milestone = models.BooleanField("里程碑", default=False)
    author = models.ForeignKey("auth.User", null=True, blank=True, on_delete=models.SET_NULL, verbose_name="记录人")
    created_at = models.DateTimeField("记录时间", auto_now_add=True)

    class Meta:
        verbose_name = verbose_name_plural = "项目进展"
        ordering = ("-date", "-id")


class ProjectSalary(models.Model):
    """项目人员工资（从“含人员工资”角色金额中扣除）。"""

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="salaries", verbose_name="项目")
    date = models.DateField("日期")
    amount = models.DecimalField("金额", **MONEY, validators=POSITIVE)
    note = models.CharField("说明", max_length=200, blank=True)

    class Meta:
        verbose_name = verbose_name_plural = "项目人员工资"


class FixedExpense(models.Model):
    """公司固定费用，逐条录入，季度分红时扣除。"""

    class Category(models.TextChoices):
        TAX = "tax", "税金"
        RENT = "rent", "房租水电"
        SOCIAL = "social", "人员社保公积金"
        TRAVEL = "travel", "差旅费"
        OFFICE = "office", "办公费用"
        OTHER = "other", "其他"

    date = models.DateField("日期")
    category = models.CharField("类别", max_length=10, choices=Category.choices)
    amount = models.DecimalField("金额", **MONEY, validators=POSITIVE)
    note = models.CharField("说明", max_length=200, blank=True)
    auto = models.BooleanField("系统生成", default=False, editable=False)

    class Meta:
        verbose_name = verbose_name_plural = "固定费用"


class DividendSettlement(models.Model):
    """季度分红结算记录。结算后生成账户流水并锁定。"""

    year = models.PositiveSmallIntegerField("年")
    quarter = models.PositiveSmallIntegerField("季度")
    pool = models.DecimalField("股东池", **MONEY)
    expenses = models.DecimalField("固定费用", **MONEY)
    result = models.DecimalField("季度结余", **MONEY, help_text="股东池 - 固定费用")
    retained = models.DecimalField("留存公司", **MONEY, default=0)
    company_covered = models.DecimalField("公司账户承担亏损", **MONEY, default=0)
    distributed = models.DecimalField("分给合伙人", **MONEY, help_text="负数表示公司余额不足，由合伙人按持股承担")
    reversed = models.BooleanField("已冲正", default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = verbose_name_plural = "季度分红结算"
        constraints = [
            models.UniqueConstraint(
                fields=["year", "quarter"], condition=models.Q(reversed=False), name="uniq_active_settlement"
            )
        ]

    def __str__(self):
        return f"{self.year}Q{self.quarter}"


class CompanyEntry(models.Model):
    """公司账户流水，只增不改。余额 = 合计，用于承担季度亏损。"""

    class Kind(models.TextChoices):
        INITIAL = "initial", "初始余额"
        RETAIN = "retain", "季度留存"
        LOSS = "loss", "承担季度亏损"
        ADJUST = "adjust", "调整"

    date = models.DateField("日期")
    kind = models.CharField("类型", max_length=10, choices=Kind.choices)
    amount = models.DecimalField("金额", **MONEY)  # 承担亏损为负数，不能限制为正
    settlement = models.ForeignKey(
        DividendSettlement, null=True, blank=True, on_delete=models.PROTECT, verbose_name="来源分红"
    )
    note = models.CharField("说明", max_length=200, blank=True)

    class Meta:
        verbose_name = verbose_name_plural = "公司账户流水"
        ordering = ("date", "id")


class MonthlyConfirm(models.Model):
    """月度贡献分配确认单：确认当月收支结果与各人应得金额，归档锁定。

    贡献收益在回款登记时已实时计入个人账户；本确认单是对当月分配结果的确认存档，
    确认后如需调整数据，先取消确认。分红（股东池）在“季度分红”里处理，与本单无关。
    """

    year = models.PositiveSmallIntegerField("年")
    month = models.PositiveSmallIntegerField("月")
    receipts = models.DecimalField("当期回款", **MONEY)
    expenses = models.DecimalField("当期费用", **MONEY)
    distributable = models.DecimalField("可分配金额", **MONEY)
    contribution = models.DecimalField("贡献分配合计", **MONEY)
    confirmed_by = models.ForeignKey(
        "auth.User", null=True, blank=True, on_delete=models.SET_NULL, verbose_name="确认人"
    )
    confirmed_at = models.DateTimeField("确认时间", default=timezone.now)

    class Meta:
        verbose_name = verbose_name_plural = "月度分配确认"
        ordering = ("-year", "-month")
        constraints = [
            models.UniqueConstraint(fields=["year", "month"], name="uniq_monthly_confirm"),
        ]

    def __str__(self):
        return f"{self.year}年{self.month:02d}月 分配确认"


class StatementLog(models.Model):
    """对账表发送记录，避免重复发送。"""

    partner = models.ForeignKey(Partner, on_delete=models.CASCADE, verbose_name="人员")
    year = models.PositiveSmallIntegerField("年")
    month = models.PositiveSmallIntegerField("月")
    email = models.CharField("收件邮箱", max_length=200)
    ok = models.BooleanField("成功", default=False)
    error = models.TextField("错误", blank=True)
    sent_at = models.DateTimeField("发送时间", auto_now_add=True)

    class Meta:
        verbose_name = verbose_name_plural = "对账表发送记录"
        ordering = ("-sent_at",)


class AccountEntry(models.Model):
    """合伙人账户流水，只增不改。入账为正，出账为负。余额 = 流水合计，负数表示预支。

    更正历史数据时追加冲正/差额流水，不修改或删除已有流水。
    """

    class Kind(models.TextChoices):
        CONTRIBUTION = "contribution", "贡献收益"
        DIVIDEND = "dividend", "分红收益"
        SOCIAL_DEDUCT = "social_deduct", "社保公积金超额扣款"
        PAY_SALARY = "pay_salary", "提取-工资"
        PAY_EXIT = "pay_exit", "提取-退出资款"
        PAY_REIMBURSE = "pay_reimburse", "提取-报销"
        PAY_DIVIDEND = "pay_dividend", "提取-分红"
        ADJUST = "adjust", "调整"

    WITHDRAW_KINDS = {Kind.PAY_SALARY, Kind.PAY_EXIT, Kind.PAY_REIMBURSE, Kind.PAY_DIVIDEND}

    partner = models.ForeignKey(Partner, on_delete=models.PROTECT, related_name="entries", verbose_name="合伙人")
    date = models.DateField("日期")
    kind = models.CharField("类型", max_length=20, choices=Kind.choices)
    amount = models.DecimalField("金额", **MONEY)  # 出账为负数，不能限制为正
    stage = models.ForeignKey(PaymentStage, null=True, blank=True, on_delete=models.PROTECT, verbose_name="来源阶段")
    role = models.ForeignKey(RuleRole, null=True, blank=True, on_delete=models.PROTECT, verbose_name="来源角色")
    settlement = models.ForeignKey(
        DividendSettlement, null=True, blank=True, on_delete=models.PROTECT, verbose_name="来源分红"
    )
    note = models.CharField("说明", max_length=200, blank=True)

    class Meta:
        verbose_name = verbose_name_plural = "账户流水"
        ordering = ("date", "id")


class MenuPermission(models.Model):
    """用户菜单权限：为每个账号单独分配可见/可访问的菜单页面。

    menus 为 None 表示未配置，按角色默认菜单；为列表时是管理员显式勾选的菜单 url_name。
    与角色权限取交集：角色本来就无权访问的菜单不会被放开。
    """

    user = models.OneToOneField(
        "auth.User", on_delete=models.CASCADE, related_name="menu_permission", verbose_name="登录账号"
    )
    menus = models.JSONField("允许的菜单", null=True, blank=True, default=None)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        verbose_name = verbose_name_plural = "权限设置"

    def __str__(self):
        return f"{self.user.get_username()} 的菜单权限"


class AuditLog(models.Model):
    """审计日志：谁在什么时候做了什么。

    由 core/audit.py 的模型信号自动写入（登录/退出、关键业务数据的新增/修改/删除），
    页面只读，不提供手工录入与删除。
    """

    class Action(models.TextChoices):
        CREATE = "create", "新增"
        UPDATE = "update", "修改"
        DELETE = "delete", "删除"
        LOGIN = "login", "登录"
        LOGOUT = "logout", "退出"

    at = models.DateTimeField("时间", auto_now_add=True, db_index=True)
    user = models.ForeignKey(
        "auth.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="audit_logs",
        verbose_name="操作人",
    )
    user_name = models.CharField("操作人", max_length=100)  # 快照：账号停用/删除后仍可追溯
    action = models.CharField("动作", max_length=8, choices=Action.choices, db_index=True)
    model = models.CharField("对象类型", max_length=20, db_index=True)
    obj = models.CharField("对象", max_length=200)
    note = models.TextField("详情", blank=True)  # 修改类记录变更字段：旧值 → 新值
    ip = models.GenericIPAddressField("IP", null=True, blank=True)

    class Meta:
        verbose_name = verbose_name_plural = "审计日志"
        ordering = ("-at", "-id")

    def __str__(self):
        return f"{self.at:%Y-%m-%d %H:%M} {self.user_name} {self.get_action_display()} {self.obj}"
