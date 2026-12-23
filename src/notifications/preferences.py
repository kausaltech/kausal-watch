"""Where a user's email choice for each kind of notification comes from until they save the settings table."""

from __future__ import annotations

from typing import TYPE_CHECKING

from wagtail.admin.forms.account import NotificationPreferencesForm
from wagtail.admin.views.account import NotificationsSettingsPanel
from wagtail.users.models import UserProfile

from notifications.inbox import inbox_enabled
from notifications.models import InboxNotification

if TYPE_CHECKING:
    from users.models import User

Type = InboxNotification.Type

# The switch on Wagtail's user profile that governed each kind's email before the settings table
WAGTAIL_SWITCHES: dict[InboxNotification.Type, str] = {
    Type.ACTION_SUBMITTED: 'submitted',
    Type.ACTION_WITHDRAWN: 'submitted',
    Type.ACTION_SUBMISSION_RECEIVED: 'submitted',
    Type.ACTION_CHANGES_REQUESTED: 'rejected',
    Type.ACTION_APPROVED: 'approved',
}


# The row whose email choice is written back to each switch, so that page moderation emails follow the table too
SWITCH_SET_FROM: dict[str, InboxNotification.Type] = {
    'submitted': Type.ACTION_SUBMITTED,
    'rejected': Type.ACTION_CHANGES_REQUESTED,
    'approved': Type.ACTION_APPROVED,
}


def write_back_to_wagtail_switches(user: User, email_choices: dict[InboxNotification.Type, bool]) -> None:
    """Set the user's Wagtail switches from their email choices in the settings table."""
    profile = UserProfile.get_for_user(user)
    changed = []
    for switch, kind in SWITCH_SET_FROM.items():
        if kind not in email_choices:
            continue
        field = f'{switch}_notifications'
        if getattr(profile, field) != email_choices[kind]:
            setattr(profile, field, email_choices[kind])
            changed.append(field)
    if changed:
        profile.save(update_fields=changed)


def email_by_default(user: User, kind: InboxNotification.Type) -> bool:
    """Tell whether the user gets the kind by email when they have not chosen in the settings table."""
    switch = WAGTAIL_SWITCHES.get(kind)
    if switch is None:
        return True
    return getattr(UserProfile.get_for_user(user), f'{switch}_notifications')


class WatchNotificationPreferencesForm(NotificationPreferencesForm):
    """Wagtail's notification switches, without those the settings table replaces while the inbox is on."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not inbox_enabled():
            return
        for switch in set(WAGTAIL_SWITCHES.values()):
            self.fields.pop(f'{switch}_notifications', None)


def hide_replaced_wagtail_switches() -> None:
    # Wagtail's notifications panel is built in, not added by a hook
    NotificationsSettingsPanel.form_class = WatchNotificationPreferencesForm  # type: ignore[assignment]
