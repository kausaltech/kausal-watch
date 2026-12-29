import re
from random import randrange

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import translation
from django.utils.html import escape
from django.utils.translation import pgettext

from actions.models import Plan
from content.terms import admin_term_pgettext, admin_terms_for
from notifications.models import AutomaticNotificationTemplate, BaseTemplate, ContentBlock, NotificationType

ALPHANUM = 'abcdefghijklmnopqrstuvwxyz0123456789'


def generate_draftail_block_key():
    return ''.join(ALPHANUM[randrange(0, len(ALPHANUM))] for _ in range(5))  # noqa: S311


def split_into_draftail_paragraphs(s):
    return '\n'.join(
        f'<p data-block-key="{generate_draftail_block_key()}">{escape(x.strip())}</p>' for x in re.split(r'\n\n+', s.strip())
    )


def seed_template_for_type(base_template, notification_type: NotificationType) -> None:
    """Idempotently create the AutomaticNotificationTemplate and intro block for a type."""
    if notification_type == NotificationType.MANUALLY_SCHEDULED:
        return

    # The texts are copied into the plan's templates, so they get the plan's term
    with translation.override(base_template.plan.primary_language), admin_terms_for(base_template.plan):
        defaults = {'subject': notification_type.default_subject}
        template, _created = AutomaticNotificationTemplate.objects.get_or_create(
            base=base_template, type=notification_type.identifier, defaults=defaults
        )
        default_intro_text = notification_type.default_intro_text
        if default_intro_text:
            ContentBlock.objects.get_or_create(
                template=template,
                identifier='intro',
                base=base_template,
                defaults={'content': split_into_draftail_paragraphs(default_intro_text)},
            )


def _create_templates_for_plan(plan) -> None:
    base_template_defaults = {
        'from_name': plan.name,
        'from_address': settings.DEFAULT_FROM_EMAIL,
        'reply_to': None,
        'logo_id': None,
        'font_family': None,
        'font_css_url': None,
    }
    base_template, _created = BaseTemplate.objects.get_or_create(plan=plan, defaults=base_template_defaults)
    for notification_type in NotificationType:
        if not notification_type.is_enabled_for(plan.features):
            continue
        seed_template_for_type(base_template, notification_type)

    default_shared_texts = {
        'motivation': admin_term_pgettext(
            'motivation',
            # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
            'Thank you for keeping the plan updated. Up-to-date information about how the [[action:pl]] are progressing '
            'is essential for us to achieve our goals.',
        ),
        'outro': pgettext(
            'outro',
            'If you are having difficulties using the action '
            'plan watch platform, please send an email to the '
            'administrators of the action plan.\n\n'
            'Thank you for taking part in implementing the action plan!\n\n'
            'Kind regards,\nthe action plan administrators',
        ),
    }

    for block_type in ['motivation', 'outro']:
        ContentBlock.objects.get_or_create(
            template=None,
            identifier=block_type,
            base=base_template,
            defaults={'content': split_into_draftail_paragraphs(default_shared_texts.get(block_type))},
        )


def initialize_notification_templates(
    plan_identifier=None,
):
    plan = Plan.objects.get(identifier=plan_identifier)
    locale = plan.primary_language
    with translation.override(locale), admin_terms_for(plan):
        _create_templates_for_plan(plan)


class Command(BaseCommand):
    help = 'Initializes the email notification templates to a good value'

    def add_arguments(self, parser):
        parser.add_argument('--plan', type=str, help='Identifier of the action plan')

    def handle(self, *args, **options):
        if not options['plan']:
            raise CommandError('No plan supplied')

        initialize_notification_templates(
            plan_identifier=options['plan'],
        )
