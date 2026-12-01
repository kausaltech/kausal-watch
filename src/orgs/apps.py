from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class OrgsConfig(AppConfig):
    """Organizations, departments, their hierarchies, and plan-specific details."""

    name = 'orgs'
    verbose_name = _('Organizations')
