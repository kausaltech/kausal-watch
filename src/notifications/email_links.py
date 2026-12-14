"""
Link each email recipient to their own inbox notification, so that following the email's link marks it read.

While the dispatch sends a notification's emails, it makes each recipient's inbox notification available here; link
builders add it to the recipient's link to the notification's object. The link itself never depends on it: if the
notification is gone, or belongs to someone else, the parameter is ignored.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from wagtail.admin.admin_url_finder import AdminURLFinder

from notifications.inbox import inbox_enabled
from notifications.models import InboxNotification

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from django.db.models import Model
    from django.http import HttpRequest, HttpResponse

    from users.models import User

PARAM = 'notification'

_notifications: ContextVar[dict[int, InboxNotification] | None] = ContextVar('inbox_email_links', default=None)


@contextmanager
def linking_to(notifications: Iterable[InboxNotification]) -> Iterator[None]:
    """Within the block, links built for a notification's recipient carry their notification."""
    token = _notifications.set({notification.recipient_id: notification for notification in notifications})
    try:
        yield
    finally:
        _notifications.reset(token)


def with_notification_param(url: str, user: User | None, obj: Model) -> str:
    """Add the user's notification about `obj` to `url`, if a notification's emails are being sent."""
    notifications = _notifications.get()
    if not notifications or user is None:
        return url
    notification = notifications.get(user.pk)
    if notification is None:
        return url
    in_items = any(item['id'] == obj.pk for item in notification.items)
    if notification.object_id != str(obj.pk) and not in_items:
        return url
    if notification.content_type_id != ContentType.objects.get_for_model(obj).pk:
        return url
    separator = '&' if '?' in url else '?'
    return f'{url}{separator}{PARAM}={notification.pk}'


class RecipientLinkFinder:
    """
    Build links in a notification email for whichever recipient it is being rendered for.

    Put in an email's context as `admin_url_finder`, which Wagtail's `admin_edit_url` tag then uses. Like a finder
    without a user it skips the permission check, as the recipients are not logged in; it adds the recipient's
    notification, which it finds through the `user` that the email's sending loop sets for each recipient.
    """

    def __init__(self, context: dict[str, Any]):
        self.context = context
        self.finder = AdminURLFinder(None)

    def get_edit_url(self, instance: Model) -> str | None:
        url = self.finder.get_edit_url(instance)
        if url is None:
            return None
        return with_notification_param(url, self.context.get('user'), instance)


class MarkReadFromEmailLinkMiddleware:
    """Mark the notification named in the URL read, if it is the user's own."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]):
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        value = request.GET.get(PARAM, '')
        if value.isdigit() and request.user.is_authenticated and inbox_enabled():
            InboxNotification.objects.filter(pk=int(value), recipient=request.user, read_at__isnull=True).update(
                read_at=timezone.now()
            )
        return self.get_response(request)
