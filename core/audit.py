"""审计日志的自动记录：谁在什么时候做了什么。

覆盖两类动作：
- 登录 / 退出（django.contrib.auth 信号）
- 关键业务数据的新增 / 修改 / 删除（模型 post_save / post_delete 信号），
  修改只记录有实际变化的字段（旧值 → 新值）

工作方式：AccessMiddleware 在每个请求进入时把 request 绑定到线程局部变量，
信号里由此取到当前用户；没有用户上下文（迁移、种子数据、计量同步等命令行任务）
不记日志。系统自动写入的记录（计量拉取、对账表发送）与审计表本身不在审计范围。
"""
import logging
import threading

from django.contrib.auth.signals import user_logged_in, user_logged_out
from django.db.models.signals import post_delete, post_save, pre_save

from .models import (
    AccountEntry,
    AuditLog,
    CompanyEntry,
    DividendSettlement,
    FixedExpense,
    MonthlyConfirm,
    Partner,
    PaymentStage,
    Project,
    ProjectAssignment,
    ProjectProgress,
    ProjectSalary,
    Rule,
    RuleRole,
    SystemSetting,
)

logger = logging.getLogger(__name__)

_local = threading.local()

# 需要审计的模型；不含 UsageSyncLog / StatementLog（系统任务写入，无操作人）
AUDITED = (
    SystemSetting, Partner, Rule, RuleRole, Project, PaymentStage,
    ProjectAssignment, ProjectProgress, ProjectSalary, FixedExpense,
    DividendSettlement, CompanyEntry, MonthlyConfirm, AccountEntry,
)


def bind(request):
    """每个请求进入时调用（AccessMiddleware），供信号取当前用户与 IP。"""
    _local.request = request


def unbind():
    _local.request = None


def current_request():
    return getattr(_local, "request", None)


def _user():
    req = current_request()
    if req is None:
        return None
    u = getattr(req, "user", None)
    return u if (u is not None and u.is_authenticated) else None


def _ip():
    req = current_request()
    if req is None:
        return None
    # 生产在 nginx 后面，优先取转发链里第一个地址
    fwd = req.META.get("HTTP_X_FORWARDED_FOR", "")
    if fwd:
        return fwd.split(",")[0].strip() or None
    return req.META.get("REMOTE_ADDR") or None


def _display_name(user):
    """操作人快照：优先人员姓名，其次登录账号。"""
    p = getattr(user, "partner", None)
    return p.name if p else user.get_username()


def _value_display(instance, field, raw):
    """把字段原始值转成给人看的文本（FK 显示名称，枚举显示中文）。"""
    if raw is None or raw == "":
        return "空"
    if field.many_to_one:
        try:
            return str(getattr(instance, field.name))
        except field.related_model.DoesNotExist:  # pragma: no cover
            return str(raw)
    if field.choices:
        return dict(field.choices).get(raw, raw)
    return raw


def _diff(instance):
    """对比数据库里的旧记录，返回 [(字段名, 旧值, 新值), …]；无变化返回 []。"""
    old = type(instance).objects.filter(pk=instance.pk).first()
    if old is None:  # pragma: no cover
        return None
    changes = []
    for f in instance._meta.concrete_fields:
        if f.primary_key or getattr(f, "auto_now", False) or getattr(f, "auto_now_add", False):
            continue
        a, b = f.value_from_object(old), f.value_from_object(instance)
        if a != b:
            changes.append((f.verbose_name, _value_display(old, f, a), _value_display(instance, f, b)))
    return changes


def write(action, model_name, obj_repr, note="", user=None):
    """写一条审计日志；操作人未知或写入失败都不影响业务流程。

    user 不传时取当前请求的登录用户；登录/退出信号里由参数直接给出。
    """
    user = user or _user()
    if user is None:
        return
    try:
        AuditLog.objects.create(
            user=user, user_name=_display_name(user), action=action,
            model=model_name[:20], obj=str(obj_repr)[:200], note=note[:1000], ip=_ip(),
        )
    except Exception:  # noqa: BLE001  审计失败不能拖垮业务请求
        logger.exception("写入审计日志失败：%s %s %s", action, model_name, obj_repr)


def _on_pre_save(sender, instance, **kwargs):
    if sender not in AUDITED or instance._state.adding or _user() is None:
        instance._audit_diff = None
        return
    instance._audit_diff = _diff(instance)


def _on_post_save(sender, instance, created, **kwargs):
    if sender not in AUDITED:
        return
    if created:
        write(AuditLog.Action.CREATE, sender._meta.verbose_name, instance)
    else:
        diff = getattr(instance, "_audit_diff", None)
        if diff:  # 内容没变的保存不记，避免噪音
            note = "；".join(f"{name}：{a} → {b}" for name, a, b in diff)
            write(AuditLog.Action.UPDATE, sender._meta.verbose_name, instance, note)


def _on_post_delete(sender, instance, **kwargs):
    if sender not in AUDITED:
        return
    write(AuditLog.Action.DELETE, sender._meta.verbose_name, instance)


def _on_login(sender, request, user, **kwargs):
    bind(request)
    # 测试客户端等场景 request.user 可能未赋值，直接用信号给出的 user
    write(AuditLog.Action.LOGIN, "系统", user.get_username(), "登录成功", user=user)


def _on_logout(sender, request, user, **kwargs):
    if user is None:
        return
    bind(request)
    write(AuditLog.Action.LOGOUT, "系统", user.get_username(), "退出登录", user=user)


def connect():
    pre_save.connect(_on_pre_save)
    post_save.connect(_on_post_save)
    post_delete.connect(_on_post_delete)
    user_logged_in.connect(_on_login)
    user_logged_out.connect(_on_logout)
