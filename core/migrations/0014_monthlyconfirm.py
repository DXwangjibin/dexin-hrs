from django.db import migrations, models
import django.utils.timezone
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0013_rename_biztype_to_rule"),
    ]

    operations = [
        migrations.CreateModel(
            name="MonthlyConfirm",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("year", models.PositiveSmallIntegerField(verbose_name="年")),
                ("month", models.PositiveSmallIntegerField(verbose_name="月")),
                ("receipts", models.DecimalField(decimal_places=2, max_digits=14, verbose_name="当期回款")),
                ("expenses", models.DecimalField(decimal_places=2, max_digits=14, verbose_name="当期费用")),
                ("distributable", models.DecimalField(decimal_places=2, max_digits=14, verbose_name="可分配金额")),
                ("contribution", models.DecimalField(decimal_places=2, max_digits=14, verbose_name="贡献分配合计")),
                ("confirmed_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to="auth.user", verbose_name="确认人")),
                ("confirmed_at", models.DateTimeField(default=django.utils.timezone.now, verbose_name="确认时间")),
            ],
            options={
                "verbose_name": "月度分配确认",
                "verbose_name_plural": "月度分配确认",
                "ordering": ("-year", "-month"),
            },
        ),
        migrations.AddConstraint(
            model_name="monthlyconfirm",
            constraint=models.UniqueConstraint(fields=("year", "month"), name="uniq_monthly_confirm"),
        ),
    ]
