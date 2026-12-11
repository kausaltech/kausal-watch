from django.apps import AppConfig
from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.utils import translation
from django.utils.translation import gettext, gettext_lazy as _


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


def invalidate_plan_caches(sender, instance, **kwargs):
    """
    Make the GraphQL cache forget a plan whose terms or site settings changed, and its related plans.

    Admin requests already invalidate the active plan after every write (`aplans.middleware`);
    this covers the other writers, such as Celery tasks and the shell, and the related plans, whose
    cached responses can include this plan's terms and settings (`allRelatedPlans`). `instance` is
    a `PlanTerm` or the plan's `SiteGeneralContent`, which holds its term presets.
    """
    from actions.models import Plan

    from .models import PlanTerm, SiteGeneralContent

    if isinstance(instance, SiteGeneralContent) and kwargs.get('created'):
        return  # A new plan's settings; nothing can have been cached with them
    if isinstance(instance, PlanTerm) and PlanTerm.plan.is_cached(instance):  # type: ignore[attr-defined]
        instance.plan.clear_term_cache()
    plan_id = instance.plan_id

    def invalidate() -> None:
        # The plan is gone if the row was deleted because the plan was
        plan = Plan.objects.qs.filter(pk=plan_id).first()
        if plan is None:
            return
        for related_plan in plan.get_all_related_plans(inclusive=True):
            related_plan.invalidate_cache()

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
        post_save.connect(
            invalidate_plan_caches,
            sender=SiteGeneralContent,
            dispatch_uid='invalidate_plan_cache_on_site_settings_change',
        )
