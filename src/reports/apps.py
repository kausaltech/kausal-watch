from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class ReportsConfig(AppConfig):
    """Reporting periods, report definitions, and snapshots of actions and indicators."""

    name = 'reports'
    verbose_name = _('Reports')
