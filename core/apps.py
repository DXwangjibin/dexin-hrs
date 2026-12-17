from django.apps import AppConfig


class CoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "core"

    def ready(self):
        # 审计日志：模型保存/删除与登录/退出的信号在这里注册
        from . import audit

        audit.connect()
