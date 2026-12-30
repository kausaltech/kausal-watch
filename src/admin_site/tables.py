from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.utils.translation import gettext as _
from wagtail.admin.ui.tables import Column

if TYPE_CHECKING:
    from django.db.models import Model


class YesNoBadgeColumn(Column):
    """Show a boolean as a badge. Wagtail's `BooleanColumn` has a red cross, which looks like an error."""

    cell_template_name = 'admin_site/tables/yes_no_badge_cell.html'

    def get_cell_context_data(self, instance: Model, parent_context: dict[str, Any]) -> dict[str, Any]:
        context = super().get_cell_context_data(instance, parent_context)
        context['is_true'] = bool(context['value'])
        context['value'] = _('Yes') if context['is_true'] else _('No')
        return context
