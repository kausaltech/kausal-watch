from __future__ import annotations

import datetime
import typing
from abc import ABC, abstractmethod
from enum import Enum

from django.contrib.auth import REDIRECT_FIELD_NAME
from django.db.models import Q
from django.urls import reverse
from django.utils.http import urlencode
from django.utils.translation import gettext_lazy as _, pgettext

from markupsafe import Markup

from content.terms import admin_term_gettext_lazy, admin_term_pgettext

if typing.TYPE_CHECKING:
    from django_stubs_ext import StrPromise

    from access_requests.models import AccessRequest
    from actions.models import Action, ActionTask, Plan
    from actions.models.features import PlanFeatures
    from actions.models.public_user import PublicUser
    from feedback.models import UserFeedback
    from indicators.models import Indicator

    from . import NotificationObject
    from .engine import NotificationEngine
    from .models import ManuallyScheduledNotificationTemplate
    from .recipients import NotificationRecipient

MINIMUM_NOTIFICATION_PERIOD = 5  # days


class Notification(ABC):
    type: NotificationType
    plan: Plan
    obj: NotificationObject
    # Whether the email is themed with the plan's notification base template.
    uses_plan_theme: typing.ClassVar[bool] = True

    def __init__(self, type_: NotificationType, plan: Plan, obj: NotificationObject):
        self.type = type_
        self.plan = plan
        self.obj = obj

    def get_context(self):
        # Implement in subclass
        raise NotImplementedError()

    def mark_sent(self, recipient: NotificationRecipient, now=None):
        if now is None:
            now = self.plan.now_in_local_timezone()
        recipient.create_sent_notification(self.obj, sent_at=now, type=self.type.identifier)

    def notification_last_sent_datetime(self, recipient: NotificationRecipient | None = None) -> datetime.datetime | None:
        notifications = self.obj.sent_notifications.filter(type=self.type.identifier)
        if recipient:
            notifications = notifications.recipient(recipient)
        last_notification = notifications.order_by('-sent_at').first()
        if last_notification is None:
            return None
        return last_notification.sent_at

    def days_since_notification_last_sent(self, recipient: NotificationRecipient | None = None, now=None) -> int | None:
        last_notification_sent_at = self.notification_last_sent_datetime(recipient)
        if last_notification_sent_at is None:
            return None
        if now is None:
            now = self.plan.now_in_local_timezone()
        return (now - last_notification_sent_at).days

    def get_content_blocks(self, base_template, template) -> dict[str, Markup]:
        cb_qs = base_template.content_blocks.filter(Q(template__isnull=True) | Q(template=template))
        return {cb.identifier: Markup(cb.content) for cb in cb_qs}  # noqa: S704

    def get_identifier(self) -> str | None:
        return None

    @classmethod
    @abstractmethod
    def get_default_intro_text(cls) -> str | None:
        """
        Return None if this notification type does not need a default text.

        When initializing the default notification templates, otherwise return a string.
        """
        pass

    @classmethod
    def get_default_subject(cls) -> str | None:
        """
        Default subject seeded when a template row is created.

        Override to provide a specific default; otherwise the verbose_name is
        used. Both `initialize_notifications` (per-plan seeding) and the
        migration that back-fills existing plans read from here.
        """
        return None

    @classmethod
    def is_enabled_for(cls, features: PlanFeatures) -> bool:  # noqa: ARG003
        """
        Whether this notification type is enabled by the given PlanFeatures.

        Override to gate a notification behind a plan feature flag. The
        transition-detecting signal compares this against a pre-save snapshot.
        """
        return True

    @classmethod
    @abstractmethod
    def get_verbose_name(cls) -> StrPromise:
        pass


class DeadlinePassedNotification(Notification):
    def __init__(self, type: NotificationType, plan: Plan, obj, days_late: int):
        super().__init__(type, plan, obj)
        self.days_late = days_late

    def generate_notifications(self, engine: NotificationEngine, recipients: typing.Sequence[NotificationRecipient], now=None):
        if now is None:
            now = self.plan.now_in_local_timezone()
        for recipient in recipients:
            days = self.days_since_notification_last_sent(recipient, now=now)
            if days is not None:
                if days < MINIMUM_NOTIFICATION_PERIOD:
                    # We don't want to remind too often
                    continue
                if self.days_late not in (1, 7) and self.days_late % 30 != 0:
                    # If we have reminded about this before, let's only
                    # send a reminder if it's late one day, a week or 30, 60, 90... days
                    continue
            else:
                # If we have never reminded about this, send a notification
                # no matter how many days are left.
                pass

            engine.queue_notification(self, recipient)


class TaskLateNotification(DeadlinePassedNotification):
    obj: ActionTask

    def __init__(self, plan: Plan, task: ActionTask, days_late: int):
        super().__init__(NotificationType.TASK_LATE, plan, task, days_late)

    def get_context(self):
        return dict(task=self.obj.get_notification_context(self.plan), days_late=self.days_late)

    @classmethod
    def get_default_intro_text(cls) -> str:
        return admin_term_pgettext(
            'task_late',
            # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
            'This is an automatic reminder about updating your tasks in the plan. There is a task whose deadline '
            'has passed. Affected [[action:pl]] are shown as late until you mark the task as done and fill in some '
            'details.',
        )

    @classmethod
    def get_verbose_name(cls) -> StrPromise:
        return _('Task is late')


class UpdatedIndicatorValuesLateNotification(DeadlinePassedNotification):
    obj: Indicator

    def __init__(self, plan: Plan, indicator: Indicator, days_late: int):
        super().__init__(NotificationType.UPDATED_INDICATOR_VALUES_LATE, plan, indicator, days_late)

    def get_context(self):
        return dict(indicator=self.obj.get_notification_context(self.plan), days_late=self.days_late)

    @classmethod
    def get_verbose_name(cls) -> StrPromise:
        return _('Updated indicator values are late')

    @classmethod
    def get_default_intro_text(cls) -> str:
        return pgettext(
            'updated_indicator_values_late',
            'This is an automatic '
            'reminder about updating indicator details in the action '
            'plan.  The deadline for updating the indicator values has '
            'passed. Please go and update the indicator with the latest '
            'values.',
        )


class DeadlineSoonNotification(Notification):
    def __init__(self, type: NotificationType, plan: Plan, obj, days_left: int):
        super().__init__(type, plan, obj)
        self.days_left = days_left

    def generate_notifications(self, engine: NotificationEngine, recipients: typing.Sequence[NotificationRecipient], now=None):
        if now is None:
            now = self.plan.now_in_local_timezone()
        for recipient in recipients:
            days = self.days_since_notification_last_sent(recipient, now=now)
            if days is not None:
                if days < MINIMUM_NOTIFICATION_PERIOD:
                    # We don't want to remind too often
                    continue
                if self.days_left not in (1, 7, 30):
                    # If we have reminded about this before, let's only
                    # send a reminder if it's tomorrow, in a week or in a month
                    continue
            else:
                # If we have never reminded about this, send a notification
                # no matter how many days are left.
                pass

            engine.queue_notification(self, recipient)


class TaskDueSoonNotification(DeadlineSoonNotification):
    obj: ActionTask

    def __init__(self, plan: Plan, task: ActionTask, days_left: int):
        super().__init__(NotificationType.TASK_DUE_SOON, plan, task, days_left)

    def get_context(self):
        return dict(task=self.obj.get_notification_context(self.plan), days_left=self.days_left)

    @classmethod
    def get_verbose_name(cls) -> StrPromise:
        return _('Task is due soon')

    @classmethod
    def get_default_intro_text(cls) -> str:
        return admin_term_pgettext(
            'task_due_soon',
            # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
            'This is an automatic reminder about updating your tasks in the plan. There is a task with a deadline '
            'approaching. Please remember to mark the task as done as soon as it has been completed. After the '
            'deadline has passed, the affected [[action:pl]] will be marked as late. You can edit the task details from '
            'the link below.',
        )


class UpdatedIndicatorValuesDueSoonNotification(DeadlineSoonNotification):
    obj: Indicator

    def __init__(self, plan: Plan, indicator: Indicator, days_left: int):
        super().__init__(NotificationType.UPDATED_INDICATOR_VALUES_DUE_SOON, plan, indicator, days_left)

    def get_context(self):
        return dict(indicator=self.obj.get_notification_context(self.plan), days_left=self.days_left)

    @classmethod
    def get_verbose_name(cls) -> StrPromise:
        return _('Updated indicator values are due soon')

    @classmethod
    def get_default_intro_text(cls) -> str:
        return pgettext(
            'updated_indicator_values_due_soon',
            'This is an automatic '
            'reminder about updating indicator details in the action '
            'plan.  The deadline for updating the indicator values is '
            'approaching. Please go and update the indicator with the '
            'latest values.',
        )


class NotEnoughTasksNotification(Notification):
    obj: Action

    def __init__(self, plan: Plan, action: Action):
        super().__init__(NotificationType.NOT_ENOUGH_TASKS, plan, action)

    def get_context(self):
        return dict(action=self.obj.get_notification_context(self.plan))

    def generate_notifications(self, engine: NotificationEngine, recipients: typing.Sequence[NotificationRecipient], now=None):
        if now is None:
            now = self.plan.now_in_local_timezone()
        for recipient in recipients:
            days_since = self.days_since_notification_last_sent(recipient, now=now)
            if days_since is not None and days_since < 30:
                # We don't want to remind too often
                continue

            engine.queue_notification(self, recipient)

    @classmethod
    def get_verbose_name(cls) -> StrPromise:
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        return admin_term_gettext_lazy('[[action]]: not enough in-progress tasks')

    @classmethod
    def get_default_intro_text(cls) -> str:
        return admin_term_pgettext(
            'not_enough_tasks',
            # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
            'This is an automatic reminder about updating the details in the plan. You can see on the plan watch '
            'site what has already been done to further the [[action:pl]] and what has been planned for the future. '
            'This means that all [[action:pl]] should preferably have at least one upcoming task within the next year. '
            'Please add tasks that show what the next planned steps are.',
        )


class ActionNotUpdatedNotification(Notification):
    obj: Action

    def __init__(self, plan: Plan, action: Action):
        super().__init__(NotificationType.ACTION_NOT_UPDATED, plan, action)

    def get_context(self):
        return dict(action=self.obj.get_notification_context(self.plan), last_updated_at=self.obj.updated_at)

    def generate_notifications(self, engine: NotificationEngine, recipients: typing.Sequence[NotificationRecipient], now=None):
        if now is None:
            now = self.plan.now_in_local_timezone()
        for recipient in recipients:
            days_since = self.days_since_notification_last_sent(recipient, now=now)
            if days_since is not None and days_since < 30:
                # We don't want to remind too often
                continue

            engine.queue_notification(self, recipient)

    @classmethod
    def get_verbose_name(cls) -> StrPromise:
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        return admin_term_gettext_lazy('[[action]]: metadata has not been updated recently')

    @classmethod
    def get_default_intro_text(cls) -> str:
        return admin_term_pgettext(
            'action_not_updated',
            # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
            'This is an automatic reminder about updating the details in the plan. You can see on the plan watch '
            'site what has already been done to further the [[action:pl]] and what has been planned for the future. '
            'It is already six months since the [[action]] was last updated. Please go and update it with the latest '
            'information. You can add an upcoming task at the same time.',
        )


class UserFeedbackReceivedNotification(Notification):
    def __init__(self, plan: Plan, user_feedback: UserFeedback):
        super().__init__(NotificationType.USER_FEEDBACK_RECEIVED, plan, user_feedback)

    def get_context(self):
        return {'user_feedback': self.obj}

    def generate_notifications(self, engine: NotificationEngine, recipients: typing.Sequence[NotificationRecipient], now=None):
        if now is None:
            now = self.plan.now_in_local_timezone()
        # Send user feedback received notifications only if they haven't been sent yet to anybody
        if self.days_since_notification_last_sent(now=now) is None:
            for recipient in recipients:
                engine.queue_notification(self, recipient)

    @classmethod
    def get_verbose_name(cls) -> StrPromise:
        return _('User feedback received')

    @classmethod
    def get_default_intro_text(cls) -> str:
        return pgettext(
            'user_feedback_received',
            'A user has submitted feedback.',
        )


class PledgeParticipantSignupNotification(Notification):
    obj: PublicUser

    def __init__(self, plan: Plan, public_user: PublicUser):
        super().__init__(NotificationType.PLEDGE_PARTICIPANT_SIGNUP, plan, public_user)

    def get_context(self):
        return {
            'email': self.obj.email,
            'signed_up_at': self.obj.email_verified_at or self.obj.created_at,
            'marketing_opted_in': self.obj.marketing_consented_at is not None,
            'admin_path': reverse('wagtailsnippets_actions_publicuser:list'),
        }

    def generate_notifications(
        self,
        engine: NotificationEngine,
        recipients: typing.Sequence[NotificationRecipient],
        now=None,
    ):
        if now is None:
            now = self.plan.now_in_local_timezone()
        # Send once per participant, ever: skip if any recipient has already
        # been notified about this sign-up.
        if self.days_since_notification_last_sent(now=now) is not None:
            return
        for recipient in recipients:
            engine.queue_notification(self, recipient)

    @classmethod
    def get_verbose_name(cls) -> StrPromise:
        return _('Pledge participant signed up')

    @classmethod
    def get_default_intro_text(cls) -> None:
        return None

    @classmethod
    def get_default_subject(cls) -> str:
        return pgettext('pledge_participant_signup', 'New pledge sign-ups')

    @classmethod
    def is_enabled_for(cls, features: PlanFeatures) -> bool:
        return features.enable_community_engagement


class AccessRequestsReceivedNotification(Notification):
    """Tells plan admins about access requests that arrived since the last digest."""

    obj: AccessRequest
    # The digest is about the admin interface, so it carries the admin's branding, not the plan's.
    uses_plan_theme = False

    def __init__(self, plan: Plan, access_request: AccessRequest, waiting_count: int):
        super().__init__(NotificationType.ACCESS_REQUESTS_RECEIVED, plan, access_request)
        self.waiting_count = waiting_count

    def get_context(self):
        return {
            'email': self.obj.email,
            'first_name': self.obj.first_name,
            'last_name': self.obj.last_name,
            'requested_at': self.obj.created_at,
            'waiting_count': self.waiting_count,
            'admin_path': self._review_path(),
        }

    def _review_path(self) -> str:
        # The requests are listed on the dashboard of the admin's active plan, so switch to this one first.
        change_plan = reverse('change-admin-plan', kwargs={'plan_id': self.plan.pk})
        return f'{change_plan}?{urlencode({REDIRECT_FIELD_NAME: reverse("wagtailadmin_home")})}'

    def generate_notifications(
        self,
        engine: NotificationEngine,
        recipients: typing.Sequence[NotificationRecipient],
        now=None,
    ):
        if now is None:
            now = self.plan.now_in_local_timezone()
        # Each request is announced once, to everyone at the same time.
        if self.days_since_notification_last_sent(now=now) is not None:
            return
        for recipient in recipients:
            engine.queue_notification(self, recipient)

    @classmethod
    def get_verbose_name(cls) -> StrPromise:
        return _('Access requests received')

    @classmethod
    def get_default_intro_text(cls) -> None:
        return None

    @classmethod
    def get_default_subject(cls) -> str:
        return pgettext('access_requests_received', 'New access requests')

    @classmethod
    def is_enabled_for(cls, features: PlanFeatures) -> bool:
        return features.enable_access_requests


class ManuallyScheduledNotification(Notification):
    obj: ManuallyScheduledNotificationTemplate

    def __init__(self, plan: Plan, template: ManuallyScheduledNotificationTemplate):
        super().__init__(NotificationType.MANUALLY_SCHEDULED, plan, template)

    def get_context(self):
        return {'content': self.obj.content}

    def generate_notifications(self, engine: NotificationEngine, recipients: typing.Sequence[NotificationRecipient], now=None):
        if now is None:
            now = self.plan.now_in_local_timezone()
        trigger_datetime = datetime.datetime.combine(
            self.obj.date,
            datetime.datetime.min.time(),
        ).replace(tzinfo=self.plan.tzinfo)

        last_sent = self.notification_last_sent_datetime()
        if last_sent is None:
            notification_has_been_rescheduled = False
        else:
            notification_has_been_rescheduled = trigger_datetime > last_sent

        if now < trigger_datetime:
            return
        if last_sent is not None and not notification_has_been_rescheduled:
            # The notification has already been sent
            return
        for recipient in recipients:
            engine.queue_notification(self, recipient)

    def get_identifier(self) -> str | None:
        return f'{self.obj.date.isoformat()}-{self.obj.subject}'

    def get_content_blocks(self, base_template, template) -> dict[str, Markup]:
        cb_qs = base_template.content_blocks.filter(template__isnull=True)
        result = {cb.identifier: Markup(cb.content) for cb in cb_qs}  # noqa: S704
        result['intro'] = template.content
        return result

    @classmethod
    def get_verbose_name(cls) -> StrPromise:
        return _('Manually scheduled notification')

    @classmethod
    def get_default_intro_text(cls) -> None:
        return None

    def __str__(self):
        return f'ManuallyScheduledNotification(date={self.obj.date.isoformat()}, subject="{self.obj.subject}")'


class NotificationType(Enum):
    TASK_LATE = TaskLateNotification
    TASK_DUE_SOON = TaskDueSoonNotification
    ACTION_NOT_UPDATED = ActionNotUpdatedNotification
    NOT_ENOUGH_TASKS = NotEnoughTasksNotification
    UPDATED_INDICATOR_VALUES_LATE = UpdatedIndicatorValuesLateNotification
    UPDATED_INDICATOR_VALUES_DUE_SOON = UpdatedIndicatorValuesDueSoonNotification
    USER_FEEDBACK_RECEIVED = UserFeedbackReceivedNotification
    PLEDGE_PARTICIPANT_SIGNUP = PledgeParticipantSignupNotification
    ACCESS_REQUESTS_RECEIVED = AccessRequestsReceivedNotification
    MANUALLY_SCHEDULED = ManuallyScheduledNotification

    @property
    def identifier(self) -> str:
        return self.name.lower()

    @property
    def default_intro_text(self):
        return self.value.get_default_intro_text()

    @property
    def default_subject(self) -> str:
        return self.value.get_default_subject() or str(self.value.get_verbose_name())

    def is_enabled_for(self, features: PlanFeatures) -> bool:
        return self.value.is_enabled_for(features)

    @property
    def verbose_name(self):
        return self.value.get_verbose_name()
