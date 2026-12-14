from __future__ import annotations

import datetime
import logging
import typing
from email.utils import formataddr
from typing import TYPE_CHECKING, Any, ClassVar, Self, cast

import reversion
from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.db.models.query import QuerySet
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from modelcluster.fields import ParentalKey
from modelcluster.models import ClusterableModel
from modelcluster.queryset import FakeQuerySet
from wagtail.fields import RichTextField
from wagtail.models import RevisionMixin

from wagtail_color_panel.fields import ColorField

from kausal_common.models.rich_text import RichTextEditorCompatibleMixin
from kausal_common.models.types import ModelManager

from aplans.utils import PlanRelatedModel, PlanRelatedModelWithRevision

from content.terms import admin_term_gettext_lazy
from people.models import Person

from .notifications import NotificationType

if typing.TYPE_CHECKING:
    from collections.abc import Sequence

    from modelcluster.fields import PK

    from kausal_common.models.types import FK, RevMany

    from actions.models.plan import Plan
    from admin_site.models import Client
    from admin_site.permissions import PlanRelatedPermissionPolicy, PlanSpecificSingletonModelSuperuserPermissionPolicy
    from users.models import User

    from .recipients import EmailRecipient, NotificationRecipient


DEFAULT_FONT_FAMILY = (
    '-apple-system, BlinkMacSystemFont, avenir next, avenir, segoe ui, helvetica neue, helvetica, '
    'Ubuntu, roboto, noto, arial, sans-serif'
)
# Used when a base template has no brand color, so the header and buttons still have a background.
DEFAULT_BRAND_DARK_COLOR = '#1b4d3e'
DEFAULT_LANG = settings.LANGUAGES[0][0]
logger = logging.getLogger('aplans.notifications')


ACTION_NOTIFICATION_TYPES = {
    NotificationType.TASK_LATE,
    NotificationType.TASK_DUE_SOON,
    NotificationType.ACTION_NOT_UPDATED,
    NotificationType.NOT_ENOUGH_TASKS,
}


INDICATOR_NOTIFICATION_TYPES = {
    NotificationType.UPDATED_INDICATOR_VALUES_LATE,
    NotificationType.UPDATED_INDICATOR_VALUES_DUE_SOON,
}


def notification_type_choice_builder(include_manual: bool = False):
    for val in NotificationType:
        if val == NotificationType.MANUALLY_SCHEDULED and not include_manual:
            continue
        yield (val.identifier, val.verbose_name)


@reversion.register()
class NotificationSettings(ClusterableModel, PlanRelatedModelWithRevision):
    plan = models.OneToOneField(
        'actions.Plan',
        on_delete=models.CASCADE,
        related_name='notification_settings',
        verbose_name=_('plan'),
    )
    notifications_enabled = models.BooleanField(
        default=False,
        verbose_name=_('notifications enabled'),
        help_text=_('Should notifications be sent?'),
    )
    send_at_time = models.TimeField(
        default=datetime.time(9, 0),
        verbose_name=_('notification sending time'),
        help_text=_('The local time of day when notifications are sent'),
    )

    class Meta:
        verbose_name = _('notification settings')
        verbose_name_plural = _('notification settings')

    @classmethod
    def permission_policy(cls) -> PlanSpecificSingletonModelSuperuserPermissionPolicy:
        from admin_site.permissions import PlanSpecificSingletonModelSuperuserPermissionPolicy

        # TODO: Commit history looks like this viewset was meant to be open for
        # plan admins, but due to a bug was really open only for superusers.
        # Restrict access to superusers to keep the functionality same for now.
        # Check in the future if this viewset should be opened up for plan
        # admins.
        return PlanSpecificSingletonModelSuperuserPermissionPolicy(cls)

    def __str__(self):
        return str(self.plan)


class SentNotificationQuerySet(QuerySet['SentNotification']):
    def recipient(self, recipient: NotificationRecipient):
        return recipient.filter_sent_notifications(self)


if TYPE_CHECKING:

    class SentNotificationManager(ModelManager['SentNotification', SentNotificationQuerySet]):
        pass

else:
    SentNotificationManager = ModelManager.from_queryset(SentNotificationQuerySet)


class SentNotification(models.Model):
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey('content_type', 'object_id')

    sent_at = models.DateTimeField()
    type = models.CharField(
        verbose_name=_('type'),
        choices=notification_type_choice_builder(include_manual=True),
        max_length=100,
    )
    person = models.ForeignKey(Person, on_delete=models.CASCADE, related_name='notifications', blank=True, null=True)
    email = models.EmailField(
        blank=True,
        help_text=_('Set if the notification was sent to an email address instead of a person'),
    )

    objects = SentNotificationManager()

    class Meta:
        default_manager_name = 'objects'
        constraints = [
            models.CheckConstraint(
                condition=((Q(person__isnull=True) & ~Q(email='')) | (Q(person__isnull=False) & Q(email=''))),
                name='person_xor_email',
            ),
        ]

    def __str__(self):
        return '%s: %s -> %s' % (self.content_object, self.type, self.person)


class BaseTemplateManager(models.Manager['BaseTemplate']):
    def get_by_natural_key(self, plan_identifier: str):
        return self.get(plan__identifier=plan_identifier)


class IndirectPlanRelatedModel(PlanRelatedModel):
    class Meta:
        abstract = True

    @classmethod
    def filter_by_plan[QS: QuerySet[Any] = QuerySet[Any]](cls, plan: Plan, qs: QS) -> QS:
        return qs.filter(base__plan=plan)


@reversion.register()
class BaseTemplate(ClusterableModel, PlanRelatedModelWithRevision):
    plan: models.OneToOneField[Plan] = models.OneToOneField(
        'actions.Plan',
        on_delete=models.CASCADE,
        related_name='notification_base_template',
        verbose_name=_('plan'),
    )
    from_name = models.CharField(verbose_name=_('Email From name'), null=True, blank=True, max_length=200)
    from_address = models.EmailField(verbose_name=_('Email From address'), null=True, blank=True)
    reply_to = models.CharField(verbose_name=_('Email Reply-To address'), null=True, blank=True, max_length=200)

    brand_dark_color = ColorField(verbose_name=_('Brand dark color'), blank=True, default='', max_length=30)
    logo = models.ForeignKey(
        'images.AplansImage',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
    )
    font_family = models.CharField(
        verbose_name=_('Font family'),
        null=True,
        blank=True,
        max_length=200,
        help_text=_('Leave empty unless custom font required by customer'),
    )
    font_css_url = models.URLField(
        verbose_name=_('Font CSS style URL'),
        null=True,
        blank=True,
        help_text=_('Leave empty unless custom font required by customer'),
    )

    objects = BaseTemplateManager()

    # Type annotations for related models etc.
    templates: RevMany[AutomaticNotificationTemplate]
    manually_scheduled_notification_templates: RevMany[ManuallyScheduledNotificationTemplate]
    content_blocks: RevMany[ContentBlock]

    class Meta:
        verbose_name = _('base template')
        verbose_name_plural = _('base templates')

    @classmethod
    def permission_policy(cls) -> PlanRelatedPermissionPolicy:
        from admin_site.permissions import PlanRelatedPermissionPolicy

        return PlanRelatedPermissionPolicy(cls)

    def __str__(self):
        return str(self.plan)

    def natural_key(self):
        return (self.plan.identifier,)

    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        if update_fields is not None:
            # Membership checks would consume a one-shot iterable before modelcluster sees it
            update_fields = kwargs['update_fields'] = list(update_fields)
        if self.pk is None:
            return super().save(*args, **kwargs)
        if update_fields is None or {'templates', 'content_blocks'} <= set(update_fields):
            self._drop_content_blocks_of_removed_templates()
        return super().save(*args, **kwargs)

    def _drop_content_blocks_of_removed_templates(self) -> None:
        """
        Drop the unsaved content blocks whose template is not among the unsaved templates.

        Saving commits the templates before the content blocks, and committing the templates deletes
        every template of this base that is not among them. The database cascade deletes the content
        blocks of a deleted template, but they would then be saved again with a dangling template, and
        the whole save would fail. Blocks that the admin form did not include, e.g., ones that someone
        else added after the form was loaded, are among the unsaved ones too.

        Only relations with unsaved changes are committed, so there is nothing to do otherwise.
        """
        templates = self.templates.all()
        blocks = self.content_blocks.all()
        if not isinstance(templates, FakeQuerySet) or not isinstance(blocks, FakeQuerySet):
            return
        kept_template_pks = {template.pk for template in templates}
        orphans = [block for block in blocks if block.template_id is not None and block.template_id not in kept_template_pks]
        if not orphans:
            return
        # Leave blocks pointing to another base's template for `ContentBlock.save()` to reject
        foreign_template_pks = set(
            AutomaticNotificationTemplate.objects
            .filter(pk__in={block.template_id for block in orphans})
            .exclude(base=self)
            .values_list('pk', flat=True)
        )
        self.content_blocks.remove(*(block for block in orphans if block.template_id not in foreign_template_pks))

    def _get_font_family_with_fallback(self) -> str:
        font_family = self._get_font_family()
        if not font_family:
            return DEFAULT_FONT_FAMILY
        return f'{font_family}, {DEFAULT_FONT_FAMILY}'

    def _get_font_family(self) -> str | None:
        # Double quotes would end the MJML attribute the value is rendered into
        if self.font_family is None:
            return None
        return self.font_family.replace('"', "'")

    def get_notification_context(self):
        return dict(
            theme=dict(
                brand_dark_color=self.brand_dark_color or DEFAULT_BRAND_DARK_COLOR,
                font_family=self._get_font_family(),
                font_family_with_fallback=self._get_font_family_with_fallback(),
                font_css_url=self.font_css_url,
                link_in_brand_bg_color='#ffffff',
            )
        )

    def get_from_email(self):
        from_address = self.from_address or settings.DEFAULT_FROM_EMAIL
        from_name = self.from_name or settings.DEFAULT_FROM_NAME
        return formataddr((from_name, from_address))


class NotificationTemplateManager[M: NotificationTemplate](ModelManager[M, QuerySet['NotificationTemplate']]):
    def get_by_natural_key(self, base: tuple[str, ...], type_: str):
        return self.get(base__plan__identifier=base[0], type=type_)


class NotificationTemplate(IndirectPlanRelatedModel, RevisionMixin):
    base: ParentalKey[BaseTemplate, BaseTemplate]

    type = models.CharField(
        verbose_name=_('type'),
        choices=notification_type_choice_builder(include_manual=False),
        max_length=100,
    )
    subject = models.CharField(
        verbose_name=_('subject'),
        max_length=200,
        help_text=_('Subject for email notifications'),
    )
    custom_email = models.EmailField(
        blank=True,
        verbose_name=_('custom email address'),
        help_text=_('Email address used when "send to custom email address" is checked'),
    )
    send_to_plan_admins = models.BooleanField(verbose_name=_('send to plan admins'), default=True)
    send_to_custom_email = models.BooleanField(verbose_name=_('send to custom email address'), default=False)

    objects = NotificationTemplateManager()

    class Meta:
        abstract = True

    def __str__(self):
        for val in NotificationType:
            if val.identifier == self.type:
                return str(val.verbose_name)
        return 'N/A'

    def natural_key(self):
        return (self.base.natural_key(), self.type)

    setattr(natural_key, 'dependencies', ['notifications.BaseTemplate'])  # noqa: B010

    def clean(self):
        if not self.custom_email and self.send_to_custom_email:
            raise ValidationError({
                'send_to_custom_email': _('This can only be set if a custom email address is defined'),
            })
        if self.custom_email and not self.send_to_custom_email:
            raise ValidationError({
                'send_to_custom_email': _('If a custom email address is defined, this must be set'),
            })

    @property
    def concerns_action(self):
        return self.type in (t.identifier for t in ACTION_NOTIFICATION_TYPES)

    @property
    def concerns_indicator(self):
        return self.type in (t.identifier for t in INDICATOR_NOTIFICATION_TYPES)

    def get_recipients(
        self,
        action_contacts: dict[int, Sequence[NotificationRecipient]],
        indicator_contacts: dict[int, Sequence[NotificationRecipient]],
        plan_admins: Sequence[NotificationRecipient],
        organization_plan_admins: dict[int, Sequence[NotificationRecipient]],
        action=None,
        indicator=None,
    ) -> Sequence[NotificationRecipient]:
        raise NotImplementedError('Implement in subclass')

    def get_email_recipient(self) -> EmailRecipient | None:
        from .recipients import EmailRecipient

        if not self.custom_email:
            return None
        plan = self.base.plan
        client_plan = plan.clients.first()
        client: Client | None = None
        if client_plan:
            client = client_plan.client
        else:
            admin = plan.general_admins.first()
            if admin:
                client = admin.get_admin_client()
        assert client
        return EmailRecipient(email=cast('str', self.custom_email), client=client)


class AutomaticNotificationTemplate(NotificationTemplate):
    base: PK[BaseTemplate] = ParentalKey(BaseTemplate, on_delete=models.CASCADE, related_name='templates', editable=False)

    class ContactPersonFallbackChain(models.TextChoices):
        DO_NOT_SEND = '', _('Do not send to contact persons')
        CONTACT_PERSONS = 'cp', _('Send to contact persons')
        CONTACT_PERSONS_THEN_ORG_ADMINS = 'cp-oa', _('Send to contact persons; fallback: organization admins')
        CONTACT_PERSONS_THEN_ORG_ADMINS_THEN_PLAN_ADMINS = (
            'cp-oa-pa',
            _(
                'Send to contact persons; fallback: organization admins, plan admins',
            ),
        )

    send_to_contact_persons = models.CharField(
        max_length=50,
        verbose_name=_('send to contact persons'),
        blank=True,
        choices=ContactPersonFallbackChain.choices,
    )

    # Type annotations for related models etc.
    content_blocks: RevMany[ContentBlock]

    def clean(self):
        if self.send_to_contact_persons and not self.concerns_action and not self.concerns_indicator:
            raise ValidationError({
                'send_to_contact_persons': _('Notifications of this type cannot be sent to contact persons'),
            })
        super().clean()

    def get_recipients(
        self,
        action_contacts: dict[int, Sequence[NotificationRecipient]],
        indicator_contacts: dict[int, Sequence[NotificationRecipient]],
        plan_admins: Sequence[NotificationRecipient],
        organization_plan_admins: dict[int, Sequence[NotificationRecipient]],
        action=None,
        indicator=None,
    ) -> Sequence[NotificationRecipient]:
        recipients: list[NotificationRecipient] = []
        if self.send_to_plan_admins:
            recipients += plan_admins
        if self.send_to_custom_email:
            recipient = self.get_email_recipient()
            if not recipient:
                raise Exception(f'There is no custom email recipient for notifications of type {self.type}')
            recipients += [recipient]
        if self.send_to_contact_persons:
            recipients += self._get_contact_person_recipients(
                action_contacts,
                indicator_contacts,
                organization_plan_admins,
                plan_admins,
                action,
                indicator,
            )
        return recipients

    def _get_contact_person_recipients(
        self,
        action_contacts,
        indicator_contacts,
        organization_plan_admins,
        plan_admins,
        action,
        indicator,
    ) -> list[NotificationRecipient]:
        recipients = []
        fall_back_to_org_admins = self.send_to_contact_persons in (
            self.ContactPersonFallbackChain.CONTACT_PERSONS_THEN_ORG_ADMINS,
            self.ContactPersonFallbackChain.CONTACT_PERSONS_THEN_ORG_ADMINS_THEN_PLAN_ADMINS,
        )
        fall_back_to_plan_admins = (
            self.send_to_contact_persons == self.ContactPersonFallbackChain.CONTACT_PERSONS_THEN_ORG_ADMINS_THEN_PLAN_ADMINS
        )

        if self.concerns_action:
            if not action:
                raise Exception(f'Notifications of type {self.type} must refer to an action')
            recipients += action_contacts.get(action.id, [])
            if not recipients and fall_back_to_org_admins:
                org_ids = {p.organization_id for p in action.responsible_parties.all()}
                org_ids.add(action.primary_org_id)
                opa_lists = (organization_plan_admins.get(org_id, []) for org_id in org_ids)
                recipients += {recipient for opas in opa_lists for recipient in opas}
                if not recipients and fall_back_to_plan_admins:
                    recipients += plan_admins

        if self.concerns_indicator:
            if not indicator:
                raise Exception(f'Notifications of type {self.type} must refer to an indicator')
            recipients += indicator_contacts.get(indicator.id, [])
            if not recipients and fall_back_to_org_admins:
                recipients += organization_plan_admins.get(indicator.organization_id, [])
                if not recipients and fall_back_to_plan_admins:
                    recipients += plan_admins

        return recipients

    class Meta(NotificationTemplate.Meta):
        ordering = ('type', 'subject')
        verbose_name = _('notification template')
        verbose_name_plural = _('notification templates')
        unique_together = (('base', 'type'),)
        constraints = [
            models.CheckConstraint(
                condition=(
                    (Q(custom_email='') & Q(send_to_custom_email=False)) | (~Q(custom_email='') & Q(send_to_custom_email=True))
                ),
                name='custom_email_iff_send_to_custom_email',
            ),
        ]


class ManuallyScheduledNotificationTemplate(RichTextEditorCompatibleMixin, NotificationTemplate):
    type = models.CharField(
        verbose_name=_('type'),
        max_length=100,
        default=NotificationType.MANUALLY_SCHEDULED.identifier,
        db_default=NotificationType.MANUALLY_SCHEDULED.identifier,
        editable=False,
    )
    base: ParentalKey[BaseTemplate, BaseTemplate] = ParentalKey(
        BaseTemplate,
        on_delete=models.CASCADE,
        related_name='manually_scheduled_notification_templates',
        editable=False,
    )
    date = models.DateField(null=False, blank=False)  # Must be interpreted as local to the plan timezone
    content = RichTextField(verbose_name=_('content'), help_text=_('The content of the notification'))

    sent_notifications = GenericRelation('notifications.SentNotification', related_query_name='manually_scheduled_notifications')

    send_to_action_contact_persons = models.BooleanField(
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name=admin_term_gettext_lazy('send to contact persons ([[T:pl]])'),
        default=True,
    )
    send_to_indicator_contact_persons = models.BooleanField(verbose_name=_('send to indicator contact persons'), default=True)
    send_to_organization_admins = models.BooleanField(verbose_name=_('send to organization admins'), default=True)

    class Meta(NotificationTemplate.Meta):
        ordering = ('date', 'subject')
        verbose_name = _('scheduled notification')
        verbose_name_plural = _('scheduled notifications')
        unique_together = (('base', 'date', 'subject'),)
        constraints = [
            models.CheckConstraint(
                condition=(
                    (Q(custom_email='') & Q(send_to_custom_email=False)) | (~Q(custom_email='') & Q(send_to_custom_email=True))
                ),
                name='custom_email_iff_send_to_custom_email_the_sequel',
            ),
        ]

    def clean(self):
        # In practice this should not be called, it's only a safeguard if future admin UIs expose the type
        if self.type != NotificationType.MANUALLY_SCHEDULED.identifier:
            raise ValidationError({
                'type': _('The type must be "%(t)s".') % {'t': NotificationType.MANUALLY_SCHEDULED.value},
            })
        super().clean()

    def get_recipients(
        self,
        action_contacts: dict[int, Sequence[NotificationRecipient]],
        indicator_contacts: dict[int, Sequence[NotificationRecipient]],
        plan_admins: Sequence[NotificationRecipient],
        organization_plan_admins: dict[int, Sequence[NotificationRecipient]],
        action=None,
        indicator=None,
    ) -> Sequence[NotificationRecipient]:
        recipients: list[NotificationRecipient] = []
        if self.send_to_plan_admins:
            recipients += plan_admins
        if self.send_to_action_contact_persons:
            for item in action_contacts.values():
                recipients.extend(item)
        if self.send_to_indicator_contact_persons:
            for item in indicator_contacts.values():
                recipients.extend(item)
        if self.send_to_organization_admins:
            for item in organization_plan_admins.values():
                recipients.extend(item)
        if self.send_to_custom_email:
            recipient = self.get_email_recipient()
            if not recipient:
                raise Exception(f'There is no custom email recipient for notifications of type {self.type}')
            recipients += [recipient]
        return recipients


class ContentBlockManager[M: ContentBlock](ModelManager[M, QuerySet['ContentBlock']]):
    def get_by_natural_key(self, base, template, identifier):
        return self.get(
            base=base,
            template=template,
            identifier=identifier,
        )


class ContentBlock(RichTextEditorCompatibleMixin, models.Model):
    content = RichTextField(verbose_name=_('content'), help_text=_('HTML content for the block'))

    base_id: int
    base: FK[BaseTemplate] = ParentalKey(BaseTemplate, on_delete=models.CASCADE, related_name='content_blocks', editable=False)
    template_id: int | None
    template: FK[AutomaticNotificationTemplate | None] = models.ForeignKey(
        AutomaticNotificationTemplate,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='content_blocks',
        verbose_name=_('template'),
        help_text=_('Do not set if content block is used in multiple templates'),
    )
    identifier = models.CharField(
        max_length=50,
        verbose_name=_('identifier'),
        choices=(
            ('intro', _('Introduction block')),
            ('motivation', _('Motivation block')),
            ('outro', _('Contact information block')),
        ),
    )

    objects = ContentBlockManager()

    class Meta:
        ordering = ('base', 'identifier')
        verbose_name = _('content block')
        verbose_name_plural = _('content blocks')
        unique_together = (('base', 'template', 'identifier'),)

    def __str__(self):
        parts = []
        if self.template is not None:
            parts.append(self.template.get_type_display())
        parts.append(self.get_identifier_display())
        return ': '.join(parts)

    def save(self, *args, **kwargs):
        if self.template is not None and self.template.base != self.base:
            raise Exception('Mismatch between template base and content block base')
        return super().save(*args, **kwargs)

    def natural_key(self):
        return (self.base, self.template, self.identifier)

    setattr(natural_key, 'dependencies', ['notifications.BaseTemplate', 'notifications.AutomaticNotificationTemplate'])  # noqa: B010


class GeneralPlanAdminNotificationPreferences(models.Model):
    general_plan_admin = models.OneToOneField(
        'actions.GeneralPlanAdmin',
        related_name='notification_preferences',
        on_delete=models.CASCADE,
    )
    receive_feedback_notifications = models.BooleanField(
        verbose_name=_('receive feedback notifications'),
        default=True,
    )

    def __str__(self) -> str:
        return str(self.general_plan_admin)


class ActionContactPersonNotificationPreferences(models.Model):
    action_contact_person = models.OneToOneField(
        'actions.ActionContactPerson',
        related_name='notification_preferences',
        on_delete=models.CASCADE,
    )
    receive_general_action_notifications = models.BooleanField(
        # Translators: no word for "action" on purpose, as plans use their own word.
        verbose_name=_('receive general notifications'),
        default=True,
    )
    receive_action_feedback_notifications = models.BooleanField(
        # Translators: no word for "action" on purpose, as plans use their own word.
        verbose_name=_('receive feedback notifications'),
        default=True,
    )

    def __str__(self) -> str:
        return str(self.action_contact_person)


class InboxNotificationQuerySet(QuerySet['InboxNotification']):
    def unread(self) -> Self:
        return self.filter(read_at__isnull=True, archived_at__isnull=True)

    def unarchived(self) -> Self:
        return self.filter(archived_at__isnull=True)


class InboxNotification(models.Model):
    """A notification in a user's inbox in the admin."""

    class Type(models.TextChoices):
        ACTION_SUBMITTED = 'action_submitted', _('Waiting for review')
        ACTION_SUBMISSION_RECEIVED = 'action_submission_received', _('Submission received')
        ACTION_CHANGES_REQUESTED = 'action_changes_requested', _('Changes requested')
        ACTION_APPROVED = 'action_approved', _('Approved')
        ACTION_WITHDRAWN = 'action_withdrawn', _('Withdrawn from review')

    recipient: FK[User] = models.ForeignKey(
        'users.User', on_delete=models.CASCADE, related_name='inbox_notifications', verbose_name=_('recipient')
    )
    plan: FK[Plan | None] = models.ForeignKey(
        'actions.Plan', on_delete=models.CASCADE, null=True, blank=True, related_name='+', verbose_name=_('plan')
    )
    type = models.CharField(max_length=50, choices=Type.choices, verbose_name=_('type'))
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, null=True, blank=True)
    object_id = models.CharField(max_length=255, blank=True)
    content_object = GenericForeignKey('content_type', 'object_id')
    # The object's title when the notification was created, for when the object no longer exists
    object_title = models.CharField(max_length=1000, blank=True)
    # For a notification about several objects of the content type: each one's ID and title, as `object_title`
    items = models.JSONField(default=list, blank=True, verbose_name=_('items'))
    actor: FK[User | None] = models.ForeignKey(
        'users.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+', verbose_name=_('actor')
    )
    comment = models.TextField(blank=True, verbose_name=_('comment'))
    # The moderation's submitter and step when the notification was created, as both move on
    submitter: FK[User | None] = models.ForeignKey(
        'users.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='+', verbose_name=_('submitter')
    )
    step_name = models.CharField(max_length=255, blank=True, verbose_name=_('step'))
    created_at = models.DateTimeField(default=timezone.now, verbose_name=_('created at'))
    read_at = models.DateTimeField(null=True, blank=True, verbose_name=_('read at'))
    archived_at = models.DateTimeField(null=True, blank=True, verbose_name=_('archived at'))

    objects: ClassVar[InboxNotificationQuerySet] = InboxNotificationQuerySet.as_manager()  # type: ignore[assignment]

    class Meta:
        ordering = ('-created_at', '-pk')
        verbose_name = _('inbox notification')
        verbose_name_plural = _('inbox notifications')
        indexes = [
            models.Index(
                fields=['recipient'],
                condition=Q(read_at__isnull=True, archived_at__isnull=True),
                name='inbox_unread_by_recipient',
            ),
            models.Index(fields=['recipient', '-created_at'], name='inbox_by_recipient_newest'),
        ]

    def __str__(self) -> str:
        return f'{self.get_type_display()}: {self.object_title} -> {self.recipient}'


class NotificationPreference(models.Model):
    """A user's channels for one notification type; without a row, both channels are on."""

    user: FK[User] = models.ForeignKey(
        'users.User', on_delete=models.CASCADE, related_name='notification_preferences', verbose_name=_('user')
    )
    kind = models.CharField(max_length=50, choices=InboxNotification.Type.choices, verbose_name=_('notification'))
    email = models.BooleanField(default=True, verbose_name=_('email'))
    in_app = models.BooleanField(default=True, verbose_name=_('in app'))

    objects: ClassVar[models.Manager[Self]]

    class Meta:
        verbose_name = _('notification preference')
        verbose_name_plural = _('notification preferences')
        constraints = [
            models.UniqueConstraint(fields=['user', 'kind'], name='unique_notification_preference_per_user_and_kind'),
        ]

    def __str__(self) -> str:
        return f'{self.user}: {self.kind}'
