"""The account's notification table: per notification type, whether it arrives by email, in the inbox, or both."""

from __future__ import annotations

from functools import cached_property
from typing import TYPE_CHECKING, Any

from django import forms
from django.utils.translation import gettext_lazy as _
from wagtail.admin.views.account import BaseSettingsPanel, notifications_tab

from actions.models import ActionContactPerson
from notifications.inbox import inbox_enabled
from notifications.models import InboxNotification, NotificationPreference

if TYPE_CHECKING:
    from collections.abc import Sequence

    from django.forms import BoundField
    from django.utils.functional import Promise

    from users.models import User

Type = InboxNotification.Type

REVIEWER_ROWS: list[tuple[InboxNotification.Type, Promise]] = [
    (Type.ACTION_SUBMITTED, _('An action is waiting for my review')),
    (Type.ACTION_WITHDRAWN, _('An action waiting for my review was withdrawn')),
]
SUBMITTER_ROWS: list[tuple[InboxNotification.Type, Promise]] = [
    (Type.ACTION_CHANGES_REQUESTED, _('Changes were requested on an action I submitted')),
    (Type.ACTION_APPROVED, _('An action I submitted was approved')),
]


def _reviews_actions(user: User) -> bool:
    person = user.get_corresponding_person()
    if person is None:
        return False
    if person.general_admin_plans.exists():
        return True
    if ActionContactPerson.objects.filter(ActionContactPerson.moderators_q(), person=person).exists():
        return True
    return user.groups.filter(groupapprovaltask__active=True).exists()


def _edits_actions(user: User) -> bool:
    person = user.get_corresponding_person()
    if person is None:
        return False
    return person.general_admin_plans.exists() or person.contact_for_actions.exists() or person.organization_plan_admins.exists()


def rows_for(user: User) -> list[tuple[InboxNotification.Type, Promise]]:
    """Return the notification types the user can receive, by their roles across their plans."""
    if user.is_superuser:
        return REVIEWER_ROWS + SUBMITTER_ROWS
    rows: list[tuple[InboxNotification.Type, Promise]] = []
    if _reviews_actions(user):
        rows += REVIEWER_ROWS
    if _edits_actions(user):
        rows += SUBMITTER_ROWS
    return rows


class NotificationChannelsForm(forms.Form):
    def __init__(self, *args: Any, user: User, rows: Sequence[tuple[InboxNotification.Type, Promise]], **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.user = user
        self.kinds = [kind for kind, _label in rows]
        preferences = {p.kind: p for p in NotificationPreference.objects.filter(user=user, kind__in=self.kinds)}
        self.rows: list[tuple[Promise, BoundField, BoundField]] = []
        for kind, label in rows:
            preference = preferences.get(kind)
            for channel, channel_label in (('email', _('Email')), ('in_app', _('In app'))):
                field_label = f'{label}: {channel_label}'
                self.fields[f'{kind}-{channel}'] = forms.BooleanField(
                    required=False,
                    initial=getattr(preference, channel) if preference else True,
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
