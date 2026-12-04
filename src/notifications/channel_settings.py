"""The account's notification table: per notification type, whether it arrives by email, in the inbox, or both."""

from __future__ import annotations

from functools import cached_property
from typing import TYPE_CHECKING, Any

from django import forms
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from wagtail.admin.views.account import BaseSettingsPanel, notifications_tab
from wagtail.models import GroupApprovalTask

from kausal_common.users import user_or_bust

from actions.models import ActionContactPerson, Plan
from notifications.inbox import inbox_enabled
from notifications.models import InboxNotification, NotificationPreference
from notifications.preferences import email_by_default, write_back_to_wagtail_switches

if TYPE_CHECKING:
    from collections.abc import Sequence

    from django.db.models import QuerySet
    from django.forms import BoundField
    from django.http import HttpRequest
    from django.utils.functional import Promise

    from people.models import Person
    from users.models import User

Type = InboxNotification.Type

REVIEWER_ROWS: list[tuple[InboxNotification.Type, Promise]] = [
    (Type.ACTION_SUBMITTED, _('Waiting for my review')),
    (Type.ACTION_WITHDRAWN, _('Withdrawn from my review')),
]
SUBMITTER_ROWS: list[tuple[InboxNotification.Type, Promise]] = [
    (Type.ACTION_SUBMISSION_RECEIVED, _('My submission was received')),
    (Type.ACTION_CHANGES_REQUESTED, _('Changes requested on my submission')),
    (Type.ACTION_APPROVED, _('My submission was approved')),
]


MODERATED = Q(features__moderation_workflow__isnull=False)


def _reviews_actions(user: User, person: Person) -> bool:
    if person.general_admin_plans.filter(MODERATED).exists():
        return True
    moderators = ActionContactPerson.objects.filter(ActionContactPerson.moderators_q(), person=person)
    if moderators.filter(action__plan__features__moderation_workflow__isnull=False).exists():
        return True
    group_tasks = GroupApprovalTask.objects.filter(active=True, groups__in=user.groups.all())
    group_plans = Plan.objects.filter(MODERATED, features__moderation_workflow__workflow_tasks__task__in=group_tasks)
    return _has_role_in(person, group_plans)


def _has_role_in(person: Person, plans: QuerySet[Plan]) -> bool:
    return (
        person.general_admin_plans.filter(pk__in=plans).exists()
        or person.contact_for_actions.filter(plan__in=plans).exists()
        or person.organization_plan_admins.filter(plan__in=plans).exists()
    )


def rows_for(user: User) -> list[tuple[InboxNotification.Type, Promise]]:
    """Return the notification types the user can receive, by their roles in plans with moderation."""
    person = user.get_corresponding_person()
    rows: list[tuple[InboxNotification.Type, Promise]] = []
    if person is not None and _reviews_actions(user, person):
        rows += REVIEWER_ROWS
    moderated_plans = Plan.objects.filter(MODERATED)
    if user.is_superuser and moderated_plans.exists():
        rows += SUBMITTER_ROWS
    elif person is not None and _has_role_in(person, moderated_plans):
        rows += SUBMITTER_ROWS
    return rows


def inbox_visible_for_user(user: User) -> bool:
    """Tell whether the user has notifications in their inbox, or can get one that applies to them with In app on."""
    if not inbox_enabled():
        return False
    cached = getattr(user, '_inbox_visible', None)
    if cached is not None:
        return cached
    visible = InboxNotification.objects.filter(recipient=user).unarchived().exists()
    if not visible:
        kinds = [kind for kind, _label in rows_for(user)]
        switched_off = NotificationPreference.objects.filter(user=user, kind__in=kinds, in_app=False).count()
        visible = len(kinds) > switched_off
    user._inbox_visible = visible  # type: ignore[attr-defined]
    return visible


def inbox_visible(request: HttpRequest) -> bool:
    return inbox_visible_for_user(user_or_bust(request.user))


class NotificationChannelsForm(forms.Form):
    def __init__(self, *args: Any, user: User, rows: Sequence[tuple[InboxNotification.Type, Promise]], **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.user = user
        self.kinds = [kind for kind, _label in rows]
        preferences = {p.kind: p for p in NotificationPreference.objects.filter(user=user, kind__in=self.kinds)}
        self.rows: list[tuple[Promise, BoundField, BoundField]] = []
        for kind, label in rows:
            preference = preferences.get(kind)
            default = {'email': email_by_default(user, kind), 'in_app': True}
            for channel, channel_label in (('email', _('Email')), ('in_app', _('In app'))):
                field_label = f'{label}: {channel_label}'
                self.fields[f'{kind}-{channel}'] = forms.BooleanField(
                    required=False,
                    initial=getattr(preference, channel) if preference else default[channel],
                    label=field_label,
                    widget=forms.CheckboxInput(attrs={'aria-label': field_label}),
                )
            self.rows.append((label, self[f'{kind}-email'], self[f'{kind}-in_app']))

    def save(self) -> None:
        for kind in self.kinds:
            NotificationPreference.objects.update_or_create(
                user=self.user,
                kind=kind,
                defaults={
                    'email': self.cleaned_data[f'{kind}-email'],
                    'in_app': self.cleaned_data[f'{kind}-in_app'],
                },
            )
        write_back_to_wagtail_switches(self.user, {kind: self.cleaned_data[f'{kind}-email'] for kind in self.kinds})


class NotificationChannelsPanel(BaseSettingsPanel):
    name = 'notification-channels'
    title = _('How you are notified')
    help_text = _('Choose for each kind of notification whether you get it by email, in the inbox, or both.')
    tab = notifications_tab
    order = 90
    template_name = 'notifications/account/notification_channels.html'

    @cached_property
    def rows(self) -> list[tuple[InboxNotification.Type, Promise]]:
        return rows_for(self.user)

    def get_form(self) -> NotificationChannelsForm:
        kwargs: dict[str, Any] = {'user': self.user, 'rows': self.rows, 'prefix': self.name}
        if self.request.method == 'POST':
            return NotificationChannelsForm(self.request.POST, **kwargs)
        return NotificationChannelsForm(**kwargs)

    def is_active(self) -> bool:
        return inbox_enabled() and bool(self.rows)
