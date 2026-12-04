"""Send a notification to each recipient by email, in the inbox, or both, as they have chosen."""

from __future__ import annotations

from typing import TYPE_CHECKING

from notifications.inbox import inbox_enabled, notify
from notifications.models import NotificationPreference
from notifications.preferences import email_by_default

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from django.db.models import Model

    from actions.models import Plan
    from notifications.models import InboxNotification
    from users.models import User


def dispatch(
    kind: InboxNotification.Type,
    recipients: Iterable[User],
    *,
    send_email: Callable[[Sequence[User]], object],
    obj: Model,
    plan: Plan | None = None,
    actor: User | None = None,
    comment: str = '',
    submitter: User | None = None,
    step_name: str = '',
) -> None:
    """
    Notify the recipients through the channels they have chosen for this kind of notification.

    `send_email` sends the email to the users it is given. Without the inbox, every recipient gets the email.
    """
    recipients = list(recipients)
    if not inbox_enabled():
        if recipients:
            send_email(recipients)
        return
    preferences = {
        preference.user_id: preference for preference in NotificationPreference.objects.filter(user__in=recipients, kind=kind)
    }
    in_app = [user for user in recipients if (p := preferences.get(user.pk)) is None or p.in_app]
    # Without a choice in the settings table, the email follows the user's earlier Wagtail switch
    by_email = [user for user in recipients if (p.email if (p := preferences.get(user.pk)) else email_by_default(user, kind))]
    if in_app:
        notify(in_app, kind, obj, plan=plan, actor=actor, comment=comment, submitter=submitter, step_name=step_name)
    if by_email:
        send_email(by_email)
