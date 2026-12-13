"""随量计量项目：向周边系统拉取应收款（业务流水）。

只写计划侧（PaymentStage.planned_amount / business_amount / rate），不碰 received_*，
因此**不影响任何已入账分配**；回款金额仍由 GL 在页面登记。

接口不通时，GL 可在项目编辑面板手工补录计划金额：手工阶段（source=manual）永远不会被拉取覆盖。
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from . import models as m
from .services import ZERO, period_end, period_pattern, previous_period, q2, quarter_settled

TIMEOUT = 30  # 秒，沿用 SMTP 的超时惯例
MAX_BODY = 4000  # 响应内容落库上限


class SyncError(Exception):
    """拉取失败（配置缺失、网络、非 2xx、响应不合法等），由调用方记日志。"""


@dataclass
class FetchResult:
    amount: Decimal
    url: str
    status: int
    body: str
    elapsed_ms: int


def target_url(project: m.Project, period: str) -> str:
    """本系统发起的请求地址：GET {地址}?project_code={项目编号}&period={期间}。"""
    base = (project.usage_api_url or "").strip()
    query = urllib.parse.urlencode({"project_code": project.code, "period": period})
    return f"{base}{'&' if '?' in base else '?'}{query}"


def auth_headers(project: m.Project) -> dict:
    token = project.usage_api_token
    if project.usage_api_auth == m.Project.UsageAuth.API_KEY and token:
        return {"X-API-Key": token}
    if project.usage_api_auth == m.Project.UsageAuth.BEARER and token:
        return {"Authorization": f"Bearer {token}"}
    return {}


def _request(url: str, headers: dict) -> tuple[int, str, int]:
    """发起 GET，返回（状态码, 响应原文, 耗时毫秒）。只允许 http/https。"""
    if not url.startswith(("http://", "https://")):
        raise SyncError("项目没有配置有效的周边系统接口地址（需以 http:// 或 https:// 开头）")
    req = urllib.request.Request(url, headers={"Accept": "application/json", **headers})
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            status = resp.status
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise SyncError(f"接口返回 HTTP {exc.code}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SyncError(f"请求失败：{exc}")
    elapsed = int((time.monotonic() - started) * 1000)
    if not 200 <= status < 300:
        raise SyncError(f"接口返回 HTTP {status}")
    return status, body, elapsed


def _dig(data, path: str):
    """按点号路径从响应里取值，如 data.business_amount。"""
    cur = data
    for part in (path or "").split("."):
        if not part:
            continue
        if not isinstance(cur, dict) or part not in cur:
            raise SyncError(f"响应里没有字段 {path}")
        cur = cur[part]
    return cur


def _extract(project: m.Project, body: str) -> Decimal:
    try:
        data = json.loads(body)
    except ValueError:
        raise SyncError("响应不是合法的 JSON")
    path = project.usage_amount_path or "business_amount"
    raw = _dig(data, path)
    try:
        amount = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        raise SyncError(f"字段 {path} 不是数字：{raw}")
    if not amount.is_finite() or amount < 0:
        raise SyncError(f"字段 {path} 的值不合法：{raw}")
    return amount


def fetch_usage(project: m.Project, period: str) -> FetchResult:
    """拉取某期间的业务流水。失败抛 SyncError。"""
    url = target_url(project, period)
    status, body, elapsed = _request(url, auth_headers(project))
    return FetchResult(_extract(project, body), url, status, body, elapsed)


def _log(project, period, url, status, elapsed, body, result, message):
    return m.UsageSyncLog.objects.create(
        project=project, period_key=(period or "")[:16], target_url=(url or "")[:300],
        http_status=status, elapsed_ms=elapsed, request_query=(url.split("?", 1)[1] if "?" in (url or "") else "")[:300],
        response_body=(body or "")[:MAX_BODY], result=result, message=(message or "")[:300],
    )


def _skip_reason(stage, period: str) -> str | None:
    """这个期间不该被拉取覆盖的原因；None 表示可以写入。"""
    if stage is not None and stage.source == m.PaymentStage.Source.MANUAL:
        return "该期间已手工补录，不覆盖手工数据"
    if stage is not None and (stage.received_date or stage.received_amount):
        return "该期间已登记到账，不改计划金额"
    if quarter_settled(period_end(period)):
        return "该期间所在季度已分红结算"
    return None


def sync_project(project: m.Project, period: str) -> m.UsageSyncLog:
    """把某期间的应收款从周边系统拉下来写进付款阶段的计划金额。

    只写计划侧，不调用 post_stage / repost_project：分配只认实际到账金额。
    """
    period = (period or "").strip().upper()
    if not period_pattern(project.usage_cycle).match(period):
        return _log(project, period, "", None, None, "", m.UsageSyncLog.Result.ERROR,
                    f"期间格式与项目计量周期（{project.get_usage_cycle_display()}）不符")
    url = target_url(project, period)
    stage = m.PaymentStage.objects.filter(project=project, period_key=period).first()
    reason = _skip_reason(stage, period)
    if reason:
        return _log(project, period, url, None, None, "", m.UsageSyncLog.Result.SKIPPED, reason)

    started = time.monotonic()
    try:
        status, body, elapsed = _request(url, auth_headers(project))
        amount = _extract(project, body)
    except SyncError as exc:
        return _log(project, period, url, None, int((time.monotonic() - started) * 1000), "",
                    m.UsageSyncLog.Result.ERROR, str(exc))

    with transaction.atomic():
        # 项目行锁串行化同一项目的并发同步（SQLite 无行锁，会被自动忽略，与季度结算一致）
        m.Project.objects.select_for_update().get(pk=project.pk)
        stage = m.PaymentStage.objects.filter(project=project, period_key=period).first()
        reason = _skip_reason(stage, period)  # 拿到锁后复查，避免与手工补录撞车
        if reason:
            return _log(project, period, url, status, elapsed, body, m.UsageSyncLog.Result.SKIPPED, reason)
        planned = q2(amount * (project.usage_rate or ZERO))
        created = stage is None
        if created:
            seq = (m.PaymentStage.objects.filter(project=project).aggregate(s=Max("seq"))["s"] or 0) + 1
            stage = m.PaymentStage(project=project, seq=seq, period_key=period,
                                   name=period, planned_date=period_end(period))
        elif not stage.planned_date:
            stage.planned_date = period_end(period)
        stage.planned_amount = planned
        stage.business_amount = amount
        stage.rate = project.usage_rate
        stage.source = m.PaymentStage.Source.PULL
        stage.save()
        project.usage_last_sync_at = timezone.now()
        project.usage_last_sync_result = f"{period} 计划付款金额 {planned}"[:200]
        project.save(update_fields=["usage_last_sync_at", "usage_last_sync_result"])

    return _log(project, period, url, status, elapsed, body, m.UsageSyncLog.Result.OK,
                f"第{stage.seq}期 计划付款金额 {planned}（业务流水 {amount} × 比例 {project.usage_rate}）")


def sync_enabled_projects(today=None) -> list[m.UsageSyncLog]:
    """定时任务入口：对所有启用定时拉取的随量项目拉取上一个完整期间。

    单个项目失败只记日志，不影响其他项目。
    """
    logs = []
    projects = m.Project.objects.filter(
        billing_mode=m.Project.BillingMode.USAGE, usage_sync_enabled=True
    ).order_by("id")
    for project in projects:
        logs.append(sync_project(project, previous_period(project.usage_cycle, today)))
    return logs
