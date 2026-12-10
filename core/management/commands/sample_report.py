"""在临时数据库里装入样例数据并打印计算结果：python manage.py sample_report"""
import datetime as dt

from django.core.management.base import BaseCommand
from django.db import transaction

from core import sample
from core import services as svc
from core.models import DividendSettlement


class Rollback(Exception):
    pass


def name(x):
    return str(x)


class Command(BaseCommand):
    help = "用样例数据演示分配计算（不保存数据）"

    def handle(self, *args, **opts):
        try:
            with transaction.atomic():
                self.report(sample.load())
                raise Rollback
        except Rollback:
            pass

    def report(self, data):
        w = self.stdout.write
        for project in data["projects"]:
            r = svc.project_report(project)
            w(f"\n## 项目 {project}（{project.rule}，合同额 {project.contract_amount}，居间费 {project.intermediary_fee}）")
            for row in r["stages"]:
                bd = row["breakdown"]
                w(f"- {row['stage']} 到账 {row['stage'].received_amount}（{row['stage'].received_date}）"
                  f" 基数 {bd.base}，股东池 {bd.shareholder_pool}")
                for rs in bd.roles:
                    who = "，".join(f"{name(p)} {a}" for p, a in rs.partners)
                    extra = f"（扣工资 {rs.salary_deduct}）" if rs.salary_deduct else ""
                    w(f"    {rs.role.name} {rs.gross}{extra} → {who}")
            for pp in r["partners"]:
                w(f"  {pp['partner']}: 贡献收益 {pp['contribution']}，分红参考 {pp['dividend_est']}，合计 {pp['total']}"
                  f"（合同预期：贡献 {pp['expected_contribution']}，分红参考 {pp['expected_dividend']}）")
        w("\n## 季度分红")
        for st in DividendSettlement.objects.order_by("year", "quarter"):
            w(f"- {st}: 股东池 {st.pool} - 固定费用 {st.expenses} = 结余 {st.result}；"
              f"公司账户承担 {st.company_covered}，留存 {st.retained}，分给合伙人 {st.distributed}")
            for e in st.accountentry_set.all():
                w(f"    {e.partner} {e.amount}")
        w(f"公司账户：初始 10000.00，期末余额 {svc.company_balance()}")
        w("\n## 合伙人账户（2026-01-01 至 2026-06-30）")
        for p in data["partners"]:
            r = svc.partner_report(p, dt.date(2026, 1, 1), dt.date(2026, 6, 30))
            by = "，".join(f"{k.code} {v}" for k, v in r["by_project"].items()) or "无"
            wd = sum(r["withdrawals"].values())
            w(f"- {p}: 贡献收益 {r['contribution']}（{by}），分红收益 {r['dividend']}，收益合计 {r['income_total']}；"
              f"社保公积金扣款 {r['social_deduct']}，已提取 {wd}；余额 {r['closing']}"
              + ("（预支）" if r["closing"] < 0 else ""))
