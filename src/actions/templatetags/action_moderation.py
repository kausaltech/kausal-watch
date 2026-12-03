from __future__ import annotations

from typing import Any

from django import template

from actions.action_admin import changes_requested as changes_requested_details
from actions.models import Action

register = template.Library()


@register.simple_tag
def changes_requested(obj: object) -> dict[str, Any] | None:
    """Return who requested changes to an action, when and why, if it is waiting for them."""
    if not isinstance(obj, Action):
        return None
    return changes_requested_details(obj)
