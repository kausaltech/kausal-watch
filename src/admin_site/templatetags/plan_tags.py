from __future__ import annotations

from typing import TYPE_CHECKING, TypedDict

from django import template
from django.utils.translation import gettext as _

from aplans.utils import RestrictedVisibilityModel

from actions.models.plan import Plan

if TYPE_CHECKING:
    from kausal_common.users import UserOrAnon

register = template.Library()


class PlanStatusContext(TypedDict):
    status_class: str
    status_label: str
    tooltip: str
    is_internal: bool
    internal_tooltip: str


STATUS_CLASSES = {
    Plan.LiveState.NOT_LIVE: 'w-status--not-live',
    Plan.LiveState.LIVE: 'w-status--live',
    Plan.LiveState.SCHEDULED: 'w-status--scheduled',
}


@register.filter
def is_scheduled(plan: Plan) -> bool:
    return plan.live_state == Plan.LiveState.SCHEDULED


@register.filter
def parent_visible_for(plan: Plan, user: UserOrAnon) -> Plan | None:
    """Return the parent of the plan, unless there is none or the user may not see it."""
    parent = plan.parent
    if parent is None or not parent.is_visible_for_user(user):
        return None
    return parent


@register.inclusion_tag('admin_site/plan_status.html')
def plan_status(plan: Plan) -> PlanStatusContext:
    """Show whether the site of the plan has launched, as a badge."""
    state = plan.live_state
    return {
        'status_class': STATUS_CLASSES[state],
        'status_label': str(state.label),
        'tooltip': plan.live_state_description,
        # Flag internal-visibility plans with a small crossed-out eye beside the status badge — internal
        # is a visibility concept, so it reads naturally next to the site status.
        'is_internal': plan.visibility == RestrictedVisibilityModel.VisibilityState.INTERNAL,
        'internal_tooltip': _('This plan is internal: only signed-in users may read it.'),
    }
