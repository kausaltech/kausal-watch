from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class NotificationsConfig(AppConfig):
    """Email notification templates, schedules, delivery history, and recipient preferences."""

    name = 'notifications'
    verbose_name = _('Notifications')

    def ready(self) -> None:
        from django.core.checks import register

        from . import signals  # noqa: F401
        from .checks import check_admin_base_url

        register(check_admin_base_url, deploy=True)
