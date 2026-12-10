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


def invalidate_plan_cache_on_term_change(sender, instance, **kwargs):
    """
    Make the GraphQL cache forget a plan whose terms changed.

    Admin requests already do this after every write (`aplans.middleware`); this covers the other
    writers, such as Celery tasks and the shell.
    """
    plan = instance.plan
    plan.clear_term_cache()
    transaction.on_commit(plan.invalidate_cache)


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

        from .models import PlanTerm

        for signal in (post_save, post_delete):
            signal.connect(
                invalidate_plan_cache_on_term_change,
                sender=PlanTerm,
                dispatch_uid=f'invalidate_plan_cache_on_term_change_{signal is post_save}',
            )
