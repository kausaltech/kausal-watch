from typing import TYPE_CHECKING

from django.apps import AppConfig
from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.utils import translation
from django.utils.translation import gettext, gettext_lazy as _

import sentry_sdk

if TYPE_CHECKING:
    from actions.models import Plan


def create_site_general_content(sender, **kwargs):
    from .models import SiteGeneralContent

    plan = kwargs['instance']
    if SiteGeneralContent.objects.filter(plan=plan).exists():
        return

    obj = SiteGeneralContent(plan=plan)
    obj.site_title = plan.name
    obj.owner_name = plan.organization.name

    with translation.override(plan.primary_language):
        obj.official_name_description = gettext('According to the action plan')
    obj.github_api_repository = 'https://github.com/kausaltech/kausal-watch'
    obj.github_ui_repository = 'https://github.com/kausaltech/kausal-watch-ui'
    obj.save()


def _supersession_chain(plan: Plan) -> list[Plan]:
    """Return the plans connected to `plan` by supersession, either way and at any distance (`plan` too)."""
    found = {plan.pk: plan}
    queue = [plan]
    while queue:
        current = queue.pop()
        neighbours = list(current.superseded_plans.all())
        if current.superseded_by is not None:
            neighbours.append(current.superseded_by)
        for neighbour in neighbours:
            if neighbour.pk not in found:  # Also stops at a cycle
                found[neighbour.pk] = neighbour
                queue.append(neighbour)
    return list(found.values())


def _plans_showing_terms_of(plan: Plan) -> list[Plan]:
    """Return the plan, its related plans and the plans connected to it by supersession."""
    plans = {related.pk: related for related in plan.get_all_related_plans(inclusive=True)}
    plans.update((connected.pk, connected) for connected in _supersession_chain(plan))
    return list(plans.values())


def invalidate_plan_caches(sender, instance, **kwargs):
    """
    Make the GraphQL cache forget a plan whose terms or site settings changed, and its related plans.

    Admin requests already invalidate the active plan after every write (`aplans.middleware`);
    this covers the other writers, such as Celery tasks and the shell, and the plans whose cached
    responses can include this plan's terms and settings: its related plans (`allRelatedPlans`)
    and the plans it supersedes or is superseded by (`supersededPlans`, `supersedingPlans`).
    `instance` is a `PlanTerm` or the plan's `SiteGeneralContent`, which holds its term presets.
    """
    from actions.models import Plan

    from .models import PlanTerm

    if isinstance(instance, PlanTerm) and PlanTerm.plan.is_cached(instance):  # type: ignore[attr-defined]
        instance.plan.clear_term_cache()
    plan_id = instance.plan_id
    # Once per plan and transaction, however many of its terms the transaction changes. A
    # callback of a rolled-back savepoint is dropped from `run_on_commit`, so it is not counted.
    connection = transaction.get_connection()
    pending = (callback for _sids, callback, _robust in connection.run_on_commit if not getattr(callback, 'done', True))
    if any(getattr(callback, 'invalidated_plan_id', None) == plan_id for callback in pending):
        return

    def invalidate() -> None:
        invalidate.done = True  # type: ignore[attr-defined]
        # The plan is gone if the row was deleted because the plan was
        plan = Plan.objects.qs.filter(pk=plan_id).first()
        if plan is None:
            return
        # A failure must not fail a request whose changes are already committed, and one plan's
        # failure (e.g. Redis gone while notifying) must not keep the others stale
        try:
            plans = _plans_showing_terms_of(plan)
        except Exception as e:
            sentry_sdk.capture_exception(e)
            plans = [plan]
        for related_plan in plans:
            try:
                related_plan.invalidate_cache()
            except Exception as e:
                sentry_sdk.capture_exception(e)

    invalidate.invalidated_plan_id = plan_id  # type: ignore[attr-defined]
    invalidate.done = False  # type: ignore[attr-defined]
    transaction.on_commit(invalidate)


class ContentConfig(AppConfig):
    """Plan website titles, ownership details, and general introductory content."""

    name = 'content'
    verbose_name = _('Content')

    def ready(self):
        from actions.models import Plan

        post_save.connect(
            create_site_general_content,
            sender=Plan,
            dispatch_uid='create_site_general_content',
        )

        from .models import PlanTerm, SiteGeneralContent

        for signal in (post_save, post_delete):
            signal.connect(
                invalidate_plan_caches,
                sender=PlanTerm,
                dispatch_uid=f'invalidate_plan_cache_on_term_change_{signal is post_save}',
            )
        for signal in (post_save, post_delete):
            signal.connect(
                invalidate_plan_caches,
                sender=SiteGeneralContent,
                dispatch_uid=f'invalidate_plan_cache_on_site_settings_change_{signal is post_save}',
            )
