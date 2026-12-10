"""邮件发送：SMTP 连接（系统参数优先，.env 兜底）和月度收益对账表。"""
import calendar
import datetime as dt
from io import BytesIO

from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection
from django.template.loader import render_to_string
from django.utils.html import strip_tags

from . import excel
from . import services as svc
from .models import Partner, StatementLog, SystemSetting


def smtp_config() -> dict:
    """当前生效的 SMTP 配置。页面填写了服务器就用页面配置，否则用 .env。"""
    cfg = SystemSetting.get()
    if cfg.smtp_host:
        return {
            "host": cfg.smtp_host, "port": cfg.smtp_port or (465 if cfg.smtp_security == "ssl" else 587),
            "username": cfg.smtp_user, "password": cfg.smtp_password,
            "use_ssl": cfg.smtp_security == "ssl", "use_tls": cfg.smtp_security == "tls",
            "from_email": cfg.smtp_from or cfg.smtp_user,
            "cc": [x.strip() for x in cfg.statement_cc.split(",") if x.strip()],
            "source": "系统参数",
        }
    return {
        "host": settings.EMAIL_HOST, "port": settings.EMAIL_PORT, "username": settings.EMAIL_HOST_USER,
        "password": settings.EMAIL_HOST_PASSWORD, "use_ssl": settings.EMAIL_USE_SSL,
        "use_tls": settings.EMAIL_USE_TLS, "from_email": settings.DEFAULT_FROM_EMAIL,
        "cc": settings.HRS_STATEMENT_CC, "source": ".env",
    }


def connection():
    c = smtp_config()
    if not c["host"]:
        # 没配置 SMTP：沿用 settings.EMAIL_BACKEND（开发时为控制台输出，测试时为内存）
        return get_connection(), c
    return get_connection(
        "django.core.mail.backends.smtp.EmailBackend", host=c["host"], port=c["port"], username=c["username"],
        password=c["password"], use_ssl=c["use_ssl"], use_tls=c["use_tls"], timeout=30,
    ), c


def send_test(to: str) -> None:
    conn, c = connection()
    EmailMultiAlternatives(
        f"【{settings.SYSTEM_NAME}】测试邮件",
        f"这是一封来自 {settings.COMPANY_NAME} {settings.SYSTEM_NAME} 的测试邮件，"
        f"SMTP 配置来源：{c['source']}，服务器：{c['host'] or '未配置'}。",
        c["from_email"], [to], connection=conn,
    ).send()


def month_range(year: int, month: int):
    return dt.date(year, month, 1), dt.date(year, month, calendar.monthrange(year, month)[1])


def previous_month(today: dt.date):
    return (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)


def build_statement(partner: Partner, year: int, month: int) -> EmailMultiAlternatives:
    start, end = month_range(year, month)
    month_rep = svc.partner_report(partner, start, end)
    ytd = svc.partner_report(partner, dt.date(year, 1, 1), end)
    led = svc.ledger(partner, start, end)
    ctx = {"partner": partner, "year": year, "month": month, "m": month_rep, "ytd": ytd, "ledger": led,
           "site_url": settings.HRS_SITE_URL, "company_name": settings.COMPANY_NAME,
           "system_name": settings.SYSTEM_NAME}
    html = render_to_string("core/email/statement.html", ctx)
    msg = EmailMultiAlternatives(
        f"【{settings.COMPANY_NAME}】{partner} {year}年{month}月收益对账表", strip_tags(html))
    msg.attach_alternative(html, "text/html")
    buf = BytesIO()
    excel.ledger_workbook(partner, led).save(buf)
    msg.attach(f"{partner}_{year}{month:02d}_账户流水.xlsx", buf.getvalue(),
               "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    return msg


def send_statements(year: int, month: int, force=False, partner_ids=None) -> list[StatementLog]:
    """给每位在职且有邮箱的人员发送对账表。已成功发送过的跳过（force=True 时重发）。"""
    conn, c = connection()
    people = Partner.objects.filter(active=True).exclude(email="")
    if partner_ids:
        people = people.filter(pk__in=partner_ids)
    logs = []
    for p in people.order_by("id"):
        if not force and StatementLog.objects.filter(partner=p, year=year, month=month, ok=True).exists():
            continue
        msg = build_statement(p, year, month)
        msg.from_email, msg.to, msg.cc, msg.connection = c["from_email"], [p.email], c["cc"], conn
        try:
            msg.send()
            logs.append(StatementLog.objects.create(partner=p, year=year, month=month, email=p.email, ok=True))
        except Exception as e:  # noqa: BLE001  记录失败原因，继续发下一位
            logs.append(StatementLog.objects.create(partner=p, year=year, month=month, email=p.email,
                                                    ok=False, error=str(e)[:1000]))
    return logs


def scheduled_run(today: dt.date | None = None) -> list[StatementLog] | None:
    """每天由定时任务调用：到了“每月发送日”就发上月对账表；当天之后再跑也会补发未成功的。"""
    today = today or dt.date.today()
    if today.day < SystemSetting.get().statement_day:
        return None
    return send_statements(*previous_month(today))
