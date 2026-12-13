"""随量收费项目的计量回传接口（对外开放）。

外部系统按月或按季把「业务流水 + 费率」（或直接算好的计划付款金额）回传过来，
系统据此创建或更新对应期间的付款阶段「计划付款金额」。

只写计划侧，不触发贡献收益过账：分配仍以实际到账金额为准，到账由 GL 在项目管理里登记。
鉴权用 X-API-Key，密钥加密存在系统参数里；每次调用（成功和失败）都写 UsageApiLog。
"""
from __future__ import annotations

import datetime as dt
import hmac
import json
import re
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Max
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import models as m
from .services import q2, quarter_range

MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
QUARTER_RE = re.compile(r"^(\d{4})-Q([1-4])$")
CENT = Decimal("0.01")
RATE_QUANTUM = Decimal("0.0001")  # 费率按 4 位小数存（0.02 表示 2%）
MAX_AMOUNT = Decimal("999999999999.99")  # 与 MONEY 的 max_digits=14 对齐


def _log(request, project, period_key, body, status, result, message=""):
    ip = request.META.get("HTTP_X_FORWARDED_FOR") or request.META.get("REMOTE_ADDR") or ""
    m.UsageApiLog.objects.create(
        source_ip=ip.split(",")[0].strip()[:64], project=project, period_key=(period_key or "")[:16],
        request_body=(body or "")[:4000], status_code=status, result=result, message=(message or "")[:300],
    )


def _error(request, status, message, project=None, period_key="", body=""):
    _log(request, project, period_key, body, status, "error", message)
    return JsonResponse({"ok": False, "error": message}, status=status)


def _authorized(request) -> bool:
    cfg = m.SystemSetting.get()
    if not cfg.usage_api_enabled:
        return False
    key = cfg.usage_api_key
    given = request.headers.get("X-API-Key") or ""
    return bool(key) and hmac.compare_digest(given, key)


def _decimal(value, field: str, quantum: Decimal = CENT) -> Decimal | None:
    """把入参转成 Decimal；None/空串表示未提供。小数位数不能超过 quantum。"""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field} 不是数字")
    try:
        num = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f"{field} 不是数字")
    if not num.is_finite():
        raise ValueError(f"{field} 不是数字")
    if num != num.quantize(quantum):
        digits = -quantum.as_tuple().exponent
        raise ValueError(f"{field} 最多 {digits} 位小数")
    if abs(num) > MAX_AMOUNT:
        raise ValueError(f"{field} 超出金额范围")
    return num


def _period_end(period: str, cycle: str) -> dt.date:
    """期间最后一天，作为缺省的计划付款日期。"""
    year = int(period[:4])
    if cycle == m.Project.UsageCycle.MONTH:
        month = int(period[5:7])
        ny, nm = (year + 1, 1) if month == 12 else (year, month + 1)
        return dt.date(ny, nm, 1) - dt.timedelta(days=1)
    # 季度的起止复用分配引擎的 quarter_range，Q4 跨年由它处理
    return quarter_range(year, int(period[-1]))[1]


@csrf_exempt
@require_POST
def usage_report(request):
    raw = request.body.decode("utf-8", "replace")
    if not _authorized(request):
        return _error(request, 403, "接口未启用或密钥无效", body=raw)
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        return _error(request, 400, "请求体不是合法的 JSON", body=raw)
    if not isinstance(data, dict):
        return _error(request, 400, "请求体必须是 JSON 对象", body=raw)

    code = str(data.get("project_code") or "").strip()
    period = str(data.get("period") or "").strip().upper()
    project = m.Project.objects.filter(code=code).first() if code else None
    if project is None:
        return _error(request, 404, f"项目编号 {code or '(空)'} 不存在", period_key=period, body=raw)
    if project.billing_mode != m.Project.BillingMode.USAGE:
        return _error(request, 400, "该项目不是随量计量项目，不能回传计量数据", project, period, raw)

    cycle = project.usage_cycle
    pattern = MONTH_RE if cycle == m.Project.UsageCycle.MONTH else QUARTER_RE
    if not pattern.match(period):
        want = "YYYY-MM" if cycle == m.Project.UsageCycle.MONTH else "YYYY-Qn"
        return _error(request, 400, f"期间格式应为 {want}（该项目{project.get_usage_cycle_display()}计量）",
                      project, period, raw)

    try:
        planned = _decimal(data.get("planned_amount"), "planned_amount")
        business = _decimal(data.get("business_amount"), "business_amount")
        rate = _decimal(data.get("rate"), "rate", RATE_QUANTUM)
    except ValueError as exc:
        return _error(request, 400, str(exc), project, period, raw)
    if planned is None and (business is None or rate is None):
        return _error(request, 400, "请提供 planned_amount，或同时提供 business_amount 和 rate",
                      project, period, raw)
    if planned is not None and planned < 0:
        return _error(request, 400, "planned_amount 不能为负", project, period, raw)
    if business is not None and business < 0:
        return _error(request, 400, "business_amount 不能为负", project, period, raw)
    if rate is not None and not Decimal(0) <= rate <= Decimal(1):
        return _error(request, 400, "rate 应在 0 到 1 之间（0.02 表示 2%）", project, period, raw)
    if planned is None:  # 只传了流水和费率：由系统算计划付款金额
        planned = q2(business * rate)

    planned_date = None
    if data.get("planned_date"):
        try:
            planned_date = dt.date.fromisoformat(str(data["planned_date"]))
        except ValueError:
            return _error(request, 400, "planned_date 格式应为 YYYY-MM-DD", project, period, raw)
    else:
        planned_date = _period_end(period, cycle)

    name = str(data.get("name") or "").strip()[:100] or period
    existing = m.PaymentStage.objects.filter(project=project, period_key=period).first()
    if existing and (existing.received_date or existing.received_amount):
        return _error(request, 409, "该期间已登记到账，不能再修改计划金额", project, period, raw)

    created = existing is None
    with transaction.atomic():
        stage = existing
        if stage is None:
            seq = (m.PaymentStage.objects.filter(project=project).aggregate(s=Max("seq"))["s"] or 0) + 1
            stage = m.PaymentStage(project=project, seq=seq, period_key=period)
        stage.name = name
        stage.planned_amount = planned
        stage.planned_date = planned_date
        stage.source = m.PaymentStage.Source.API
        stage.business_amount = business
        stage.rate = rate
        stage.save()

    status = 201 if created else 200
    _log(request, project, period, raw, status, "ok", f"第{stage.seq}期 计划付款金额 {planned}")
    return JsonResponse({
        "ok": True, "project_code": project.code, "period": period, "stage_seq": stage.seq,
        "planned_amount": str(stage.planned_amount),
        "planned_date": stage.planned_date.isoformat() if stage.planned_date else None,
        "business_amount": str(business) if business is not None else None,
        "rate": str(rate) if rate is not None else None,
        "created": created,
    }, status=status)
