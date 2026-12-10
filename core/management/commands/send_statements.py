"""发送月度收益对账表。

  python manage.py send_statements --scheduled      # 定时任务每天跑：到每月发送日才发上月
  python manage.py send_statements 2026 11          # 手动发指定月份
  python manage.py send_statements 2026 11 --force  # 重发
"""
import datetime as dt

from django.core.management.base import BaseCommand

from core import mailer


class Command(BaseCommand):
    help = "发送月度收益对账表邮件"

    def add_arguments(self, parser):
        parser.add_argument("year", nargs="?", type=int)
        parser.add_argument("month", nargs="?", type=int)
        parser.add_argument("--scheduled", action="store_true", help="按系统参数“每月发送日”判断是否发送")
        parser.add_argument("--force", action="store_true", help="已发送过也重发")

    def handle(self, year=None, month=None, scheduled=False, force=False, **_):
        if scheduled:
            logs = mailer.scheduled_run()
            if logs is None:
                self.stdout.write("今天未到发送日，跳过")
                return
        else:
            if not (year and month):
                year, month = mailer.previous_month(dt.date.today())
            logs = mailer.send_statements(year, month, force=force)
        for log in logs:
            self.stdout.write(f"{log.partner} <{log.email}> {'成功' if log.ok else '失败：' + log.error}")
        self.stdout.write(f"共处理 {len(logs)} 人")
