from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from core import sample
from core.templatetags.ui import amount, money, pct


class UiFilterTests(TestCase):
    def test_money_format(self):
        self.assertEqual(money(Decimal("1234567.5")), "1,234,567.50")
        self.assertIn("amt-neg", money(Decimal("-13144")))
        self.assertIn("-13,144.00", money(Decimal("-13144")))
        self.assertEqual(amount(0), "0.00")
        self.assertEqual(pct(Decimal("0.4000")), "40%")

    def test_dashboard_renders(self):
        sample.load()
        User.objects.create_superuser("admin", password="x")
        self.client.login(username="admin", password="x")
        r = self.client.get(reverse("home"))
        self.assertContains(r, "各合伙人账户余额")
        self.assertContains(r, "项目回款情况")
