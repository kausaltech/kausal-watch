from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.contrib import messages
from django.core.paginator import Paginator
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _, gettext_lazy, ngettext
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView
from wagtail.admin.admin_url_finder import AdminURLFinder
from wagtail.admin.views.generic.base import WagtailAdminTemplateMixin

from kausal_common.users import user_or_bust

from notifications.inbox import inbox_enabled
from notifications.models import InboxNotification, InboxNotificationQuerySet

if TYPE_CHECKING:
    from django.db.models import Model
    from django.http import HttpRequest, HttpResponse, HttpResponseBase
    from django.utils.functional import Promise

    from users.models import User

UNREAD_COUNT_CAP = 99
PAGE_SIZE = 20


def unread_count(user: User) -> int:
    """Return the number of unread notifications, counting at most one past the cap."""
    return InboxNotification.objects.filter(recipient=user).unread()[: UNREAD_COUNT_CAP + 1].count()


def new_notifications_label(count: int) -> str:
    if count > UNREAD_COUNT_CAP:
        return _('More than %(count)d new notifications') % {'count': UNREAD_COUNT_CAP}
    return ngettext('%(count)d new notification', '%(count)d new notifications', count) % {'count': count}


def _name(user: User | None) -> str:
    if user is None:
        return ''
    return user.get_full_name() or user.email


_T = InboxNotification.Type
# Each type's sentence, keyed by whether the step is known; types without a step variant fall back to the other
MESSAGES: dict[tuple[InboxNotification.Type, bool], Promise] = {
    (_T.ACTION_SUBMITTED, True): gettext_lazy(
        '"%(title)s", submitted by %(submitter)s, is waiting for your review at step "%(step)s".'
    ),
    (_T.ACTION_SUBMITTED, False): gettext_lazy('"%(title)s", submitted by %(submitter)s, is waiting for your review.'),
    (_T.ACTION_SUBMISSION_RECEIVED, True): gettext_lazy('"%(title)s" was received and is waiting for review at step "%(step)s".'),
    (_T.ACTION_SUBMISSION_RECEIVED, False): gettext_lazy('"%(title)s" was received and is waiting for review.'),
    (_T.ACTION_CHANGES_REQUESTED, True): gettext_lazy('%(actor)s requested changes to "%(title)s" at step "%(step)s".'),
    (_T.ACTION_CHANGES_REQUESTED, False): gettext_lazy('%(actor)s requested changes to "%(title)s".'),
    (_T.ACTION_APPROVED, False): gettext_lazy('%(actor)s approved "%(title)s".'),
    (_T.ACTION_WITHDRAWN, True): gettext_lazy('%(actor)s withdrew "%(title)s" from review at step "%(step)s".'),
    (_T.ACTION_WITHDRAWN, False): gettext_lazy('%(actor)s withdrew "%(title)s" from review.'),
}
# Whom each type's sentence names
NAMED_PERSON: dict[InboxNotification.Type, str] = {
    _T.ACTION_SUBMITTED: 'submitter',
    _T.ACTION_CHANGES_REQUESTED: 'actor',
    _T.ACTION_APPROVED: 'actor',
    _T.ACTION_WITHDRAWN: 'actor',
}
# The same sentences for when that person is unknown, such as a deleted user
NAMELESS_MESSAGES: dict[tuple[InboxNotification.Type, bool], Promise] = {
    (_T.ACTION_SUBMITTED, False): gettext_lazy('"%(title)s" is waiting for your review.'),
    (_T.ACTION_CHANGES_REQUESTED, True): gettext_lazy('Changes were requested to "%(title)s" at step "%(step)s".'),
    (_T.ACTION_CHANGES_REQUESTED, False): gettext_lazy('Changes were requested to "%(title)s".'),
    (_T.ACTION_APPROVED, False): gettext_lazy('"%(title)s" was approved.'),
    (_T.ACTION_WITHDRAWN, True): gettext_lazy('"%(title)s" was withdrawn from review at step "%(step)s".'),
    (_T.ACTION_WITHDRAWN, False): gettext_lazy('"%(title)s" was withdrawn from review.'),
}


def _batch_message(notification: InboxNotification) -> str | None:
    others = len(notification.items) - 1
    params = {'title': notification.object_title, 'count': others, 'submitter': _name(notification.submitter)}
    kind = _T(notification.type)
    if kind == _T.ACTION_SUBMITTED and notification.submitter is not None:
        return (
            ngettext(
                '"%(title)s" and %(count)d other, submitted by %(submitter)s, are waiting for your review.',
                '"%(title)s" and %(count)d others, submitted by %(submitter)s, are waiting for your review.',
                others,
            )
            % params
        )
    if kind == _T.ACTION_SUBMITTED:
        return (
            ngettext(
                '"%(title)s" and %(count)d other are waiting for your review.',
                '"%(title)s" and %(count)d others are waiting for your review.',
                others,
            )
            % params
        )
    if kind == _T.ACTION_SUBMISSION_RECEIVED:
        return (
            ngettext(
                '"%(title)s" and %(count)d other were received and are waiting for review.',
                '"%(title)s" and %(count)d others were received and are waiting for review.',
                others,
            )
            % params
        )
    return None


def notification_message(notification: InboxNotification) -> str:
    if notification.items and (message := _batch_message(notification)) is not None:
        return message
    params = {
        'actor': _name(notification.actor),
        'submitter': _name(notification.submitter),
        'title': notification.object_title,
        'step': notification.step_name,
    }
    kind = _T(notification.type)
    person = NAMED_PERSON.get(kind)
    sentences = NAMELESS_MESSAGES if person and getattr(notification, person) is None else MESSAGES
    message = sentences.get((kind, bool(notification.step_name))) or sentences.get((kind, False))
    if message is None:
        return notification.object_title
    return str(message) % params


def _require_inbox() -> None:
    if not inbox_enabled():
        raise Http404


def unread_count_view(request: HttpRequest) -> JsonResponse:
    _require_inbox()
    count = unread_count(user_or_bust(request.user))
    return JsonResponse({
        'count': min(count, UNREAD_COUNT_CAP),
        'capped': count > UNREAD_COUNT_CAP,
        'label': new_notifications_label(count),
    })


class InboxView(WagtailAdminTemplateMixin, TemplateView):
    template_name = 'notifications/inbox.html'
    page_title = _('Inbox')
    header_icon = 'fontawesome-bell-regular'

    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        _require_inbox()
        return super().dispatch(request, *args, **kwargs)

    def get_page_title(self) -> str:
        return _('Inbox')

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        ctx = super().get_context_data(**kwargs)
        user = user_or_bust(self.request.user)
        notifications = InboxNotification.objects.filter(recipient=user).unarchived().select_related('actor', 'plan')
        page_obj = Paginator(notifications, PAGE_SIZE).get_page(self.request.GET.get('p'))
        ctx['page_obj'] = page_obj
        ctx['rows'] = [(n, notification_message(n)) for n in page_obj]
        ctx['has_unread'] = notifications.unread().exists()
        ctx['has_read'] = notifications.filter(read_at__isnull=False).exists()
        return ctx


def open_view(request: HttpRequest, pk: int) -> HttpResponse:
    _require_inbox()
    user = user_or_bust(request.user)
    notification = get_object_or_404(InboxNotification, pk=pk, recipient=user)
    if notification.read_at is None:
        notification.read_at = timezone.now()
        notification.save(update_fields=['read_at'])
    if notification.items:
        item = next((i for i in notification.items if str(i['id']) == request.GET.get('item')), None)
        if item is None:
            raise Http404
        obj, title = _item_object(notification, item['id']), item['title']
    else:
        obj, title = notification.content_object, notification.object_title
    url = AdminURLFinder(user).get_edit_url(obj) if obj is not None else None
    if url is None:
        messages.warning(request, _('"%(title)s" is no longer available.') % {'title': title})
        return redirect('notifications_inbox')
    return redirect(url)


def _item_object(notification: InboxNotification, pk: int) -> Model | None:
    if notification.content_type is None:
        return None
    model = notification.content_type.model_class()
    if model is None:
        return None
    return model._default_manager.filter(pk=pk).first()


def _back_to_inbox(request: HttpRequest) -> HttpResponse:
    page = request.POST.get('p', '')
    url = reverse('notifications_inbox')
    return redirect(f'{url}?p={page}' if page.isdigit() else url)


def _own_notifications(request: HttpRequest) -> InboxNotificationQuerySet:
    _require_inbox()
    return InboxNotification.objects.filter(recipient=user_or_bust(request.user))


@require_POST
def mark_all_read_view(request: HttpRequest) -> HttpResponse:
    _own_notifications(request).unread().update(read_at=timezone.now())
    return _back_to_inbox(request)


@require_POST
def mark_read_view(request: HttpRequest, pk: int) -> HttpResponse:
    _own_notifications(request).filter(pk=pk, read_at__isnull=True).update(read_at=timezone.now())
    return _back_to_inbox(request)


@require_POST
def delete_view(request: HttpRequest, pk: int) -> HttpResponse:
    _own_notifications(request).filter(pk=pk).delete()
    return _back_to_inbox(request)


@require_POST
def delete_all_read_view(request: HttpRequest) -> HttpResponse:
    _own_notifications(request).filter(read_at__isnull=False).delete()
    return _back_to_inbox(request)
