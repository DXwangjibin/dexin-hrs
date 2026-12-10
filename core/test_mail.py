import datetime as dt

from django.contrib.auth.models import Group, User
from django.core import mail
from django.test import TestCase
from django.urls import reverse

from . import mailer, sample
from .models import StatementLog, SystemSetting


class MailTest(TestCase):
    def setUp(self):
        self.d = sample.load()
        self.zs, self.ls, self.ww, self.xz = self.d["partners"]
        self.zs.email, self.ls.email = "zs@example.com", "ls@example.com"
        self.zs.save()
        self.ls.save()
        self.gl = User.objects.create_user("gl", password="x")
        self.gl.groups.add(Group.objects.create(name="GL"))

    def test_password_encrypted_and_not_rendered(self):
        self.client.force_login(self.gl)
        data = {"partner_base": "7000", "staff_base": "5000", "social_company_rate": "0.26",
                "social_personal_rate": "0.1", "fund_company_rate": "0.1", "fund_personal_rate": "0.1",
                "retain_ratio": "0", "smtp_host": "smtp.example.com", "smtp_port": "465", "smtp_security": "ssl",
                "smtp_user": "hr@example.com", "smtp_password": "s3cret-code", "smtp_from": "hr@example.com",
                "statement_cc": "", "statement_day": "5"}
        self.client.post(reverse("settings"), data)
        cfg = SystemSetting.get()
        self.assertNotIn("s3cret-code", cfg.smtp_password_enc)
        self.assertEqual(cfg.smtp_password, "s3cret-code")
        self.assertNotContains(self.client.get(reverse("settings")), "s3cret-code")
        # 留空不修改
        data["smtp_password"] = ""
        self.client.post(reverse("settings"), data)
        self.assertEqual(SystemSetting.get().smtp_password, "s3cret-code")
        self.assertEqual(mailer.smtp_config()["source"], "系统参数")

    def test_statement_content_and_no_duplicates(self):
        logs = mailer.send_statements(2026, 6)
        self.assertEqual(len(logs), 2)
        self.assertEqual(len(mail.outbox), 2)
        msg = [x for x in mail.outbox if x.to == ["zs@example.com"]][0]
        self.assertIn("2026年6月", msg.subject)
        html = msg.alternatives[0][0]
        self.assertIn("-13144.00", html)  # 期末余额
        self.assertIn("已预支", html)
        self.assertTrue(msg.attachments[0][0].endswith(".xlsx"))
        self.assertEqual(mailer.send_statements(2026, 6), [])  # 不重复发
        self.assertEqual(len(mailer.send_statements(2026, 6, force=True)), 2)

    def test_scheduled_run(self):
        self.assertIsNone(mailer.scheduled_run(dt.date(2026, 7, 4)))
        logs = mailer.scheduled_run(dt.date(2026, 7, 5))
        self.assertEqual({(x.year, x.month) for x in logs}, {(2026, 6)})
        self.assertEqual(mailer.scheduled_run(dt.date(2026, 7, 6)), [])
        self.assertEqual(StatementLog.objects.filter(ok=True).count(), 2)

    def test_pages(self):
        self.client.force_login(self.gl)
        self.assertEqual(self.client.get(reverse("statements")).status_code, 200)
        self.client.post(reverse("statements"), {"year": 2026, "month": 5, "partner": [self.ls.pk]})
        self.assertEqual([m.to for m in mail.outbox], [["ls@example.com"]])
        self.client.post(reverse("test_email"), {"to": "x@example.com"})
        self.assertEqual(mail.outbox[-1].subject, "【德信收益分配】测试邮件")
