"""项目编号改为系统自动编号（P001-P999），阶段序号改为系统按行自动编号（1..n）。

存量数据一并重编：项目按 id 升序重新取号，阶段按项目内 (seq, id) 升序重排为 1..n。
重编分两步走（先写临时值再落正式值），避免撞唯一约束。
"""
from django.db import migrations, models

TEMP_PREFIX = "__renumber__"
SEQ_TEMP_BASE = 10000


def renumber(apps, schema_editor):
    Project = apps.get_model("core", "Project")
    PaymentStage = apps.get_model("core", "PaymentStage")

    projects = list(Project.objects.order_by("id"))
    if len(projects) > 999:
        raise RuntimeError(f"现有项目 {len(projects)} 个，超过 P001-P999 的编号容量，请先归档或删除多余项目")

    # 项目编号：先全部改成不会冲突的临时值，再按 id 升序落 P001、P002…
    for project in projects:
        Project.objects.filter(pk=project.pk).update(code=f"{TEMP_PREFIX}{project.pk}")
    for i, project in enumerate(projects, start=1):
        Project.objects.filter(pk=project.pk).update(code=f"P{i:03d}")

    # 阶段序号：项目内按 (seq, id) 升序重排为 1..n
    for project in projects:
        stages = list(PaymentStage.objects.filter(project_id=project.pk).order_by("seq", "id"))
        for i, stage in enumerate(stages, start=1):
            PaymentStage.objects.filter(pk=stage.pk).update(seq=SEQ_TEMP_BASE + i)
        for i, stage in enumerate(stages, start=1):
            PaymentStage.objects.filter(pk=stage.pk).update(seq=i)


def noop(apps, schema_editor):
    """旧编号无法还原（编号已重编），回滚时不做数据处理。"""


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0010_remove_systemsetting_usage_api_enabled_and_more"),
    ]

    operations = [
        migrations.AlterField(
            model_name="paymentstage",
            name="seq",
            field=models.PositiveSmallIntegerField(
                editable=False,
                help_text="系统按行顺序自动编号（1、2、3…），不接受人工填写",
                verbose_name="阶段序号",
            ),
        ),
        migrations.AlterField(
            model_name="project",
            name="code",
            field=models.CharField(
                blank=True,
                editable=False,
                help_text="系统自动编号（P001 起顺延），保存时自动生成，不接受人工填写",
                max_length=50,
                unique=True,
                verbose_name="项目编号",
            ),
        ),
        migrations.RunPython(renumber, noop),
    ]
