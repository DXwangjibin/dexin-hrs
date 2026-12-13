"""向周边系统拉取随量计量项目的应收款（业务流水）。

  python manage.py sync_usage --scheduled                       # 定时任务：对启用定时拉取的项目拉上一期间
  python manage.py sync_usage --project U001                    # 手动同步某项目的上一期间
  python manage.py sync_usage --project U001 --period 2026-01   # 指定期间

只写计划付款金额，不影响已入账分配；回款金额仍由 GL 在页面登记。
"""
from django.core.management.base import BaseCommand, CommandError

from core import models as m
from core import usage_sync
from core.services import previous_period

LABEL = {m.UsageSyncLog.Result.OK: "成功", m.UsageSyncLog.Result.ERROR: "失败", m.UsageSyncLog.Result.SKIPPED: "跳过"}


class Command(BaseCommand):
    help = "向周边系统拉取随量计量项目的应收款（业务流水）"

    def add_arguments(self, parser):
        parser.add_argument("--scheduled", action="store_true", help="对所有启用定时拉取的随量项目拉取上一期间")
        parser.add_argument("--project", help="只同步指定项目编号")
        parser.add_argument("--period", help="指定期间，如 2026-01 或 2026-Q1；缺省取上一期间")

    def handle(self, scheduled=False, project=None, period=None, **_):
        if scheduled:
            logs = usage_sync.sync_enabled_projects()
        elif project:
            obj = m.Project.objects.filter(code=project).first()
            if obj is None:
                raise CommandError(f"项目编号 {project} 不存在")
            if obj.billing_mode != m.Project.BillingMode.USAGE:
                raise CommandError(f"项目 {project} 不是随量计量项目")
            logs = [usage_sync.sync_project(obj, period or previous_period(obj.usage_cycle))]
        else:
            raise CommandError("请指定 --scheduled 或 --project")
        for log in logs:
            self.stdout.write(f"{log.project} {log.period_key} {LABEL.get(log.result, log.result)}：{log.message}")
        self.stdout.write(f"共处理 {len(logs)} 个项目")
