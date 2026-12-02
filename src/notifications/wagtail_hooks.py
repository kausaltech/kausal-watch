from __future__ import annotations

from typing import TYPE_CHECKING

from django.templatetags.static import static
from django.urls import path, reverse
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from wagtail import hooks
from wagtail.admin.menu import MenuItem
from wagtail.admin.site_summary import SummaryItem
from wagtail.admin.ui.sidebar import LinkMenuItem as LinkMenuItemComponent

from kausal_common.users import user_or_bust

from . import wagtail_admin as wagtail_admin  # noqa: PLC0414
from .channel_settings import NotificationChannelsPanel, inbox_visible
from .inbox import inbox_enabled
from .inbox_views import (
    UNREAD_COUNT_CAP,
    InboxView,
    delete_all_read_view,
    delete_view,
    inbox_link_label,
    mark_all_read_view,
    mark_read_view,
    open_view,
    unread_count,
    unread_count_view,
    unread_label,
)

if TYPE_CHECKING:
    from django.http import HttpRequest

    from laces.typing import RenderContext


@hooks.register('register_admin_urls')
def register_inbox_urls():
    return [
        path('inbox/', InboxView.as_view(), name='notifications_inbox'),
        path('inbox/unread-count/', unread_count_view, name='notifications_inbox_unread_count'),
        path('inbox/<int:pk>/open/', open_view, name='notifications_inbox_open'),
        path('inbox/mark-all-read/', mark_all_read_view, name='notifications_inbox_mark_all_read'),
        path('inbox/<int:pk>/mark-read/', mark_read_view, name='notifications_inbox_mark_read'),
        path('inbox/<int:pk>/delete/', delete_view, name='notifications_inbox_delete'),
        path('inbox/delete-read/', delete_all_read_view, name='notifications_inbox_delete_read'),
    ]


class InboxMenuItem(MenuItem):
    def is_shown(self, request: HttpRequest) -> bool:
        return inbox_visible(request)

    def render_component(self, request: HttpRequest) -> LinkMenuItemComponent:
        count = unread_count(user_or_bust(request.user))
        attrs = {**self.attrs, 'data-inbox-link': '', 'data-inbox-count-url': reverse('notifications_inbox_unread_count')}
        attrs['aria-label'] = inbox_link_label(count)
        if count:
            attrs['data-inbox-unread'] = ''
            attrs['title'] = unread_label(count)
        return LinkMenuItemComponent(
            self.name, self.label, self.url, icon_name=self.icon_name, classname=self.classname, attrs=attrs
        )


@hooks.register('register_admin_menu_item')
def register_inbox_menu_item():
    return InboxMenuItem(_('Inbox'), reverse('notifications_inbox'), icon_name='fontawesome-bell-regular', order=1)


@hooks.register('insert_global_admin_js')
def inbox_js():
    if not inbox_enabled():
        return ''
    return format_html('<script src="{}" defer></script>', static('notifications/js/inbox.js'))


@hooks.register('insert_global_admin_css')
def inbox_css():
    if not inbox_enabled():
        return ''
    return format_html('<link rel="stylesheet" href="{}">', static('notifications/css/inbox.css'))


class UnreadNotificationsSummaryItem(SummaryItem):
    # After the indicators and actions
    order = 200
    template_name = 'notifications/site_summary/unread_notifications.html'

    def __init__(self, request: HttpRequest, count: int):
        super().__init__(request)
        self.count = count

    def get_context_data(self, parent_context: RenderContext) -> RenderContext:  # type: ignore[override]
        return {
            'count': min(self.count, UNREAD_COUNT_CAP),
            'capped': self.count > UNREAD_COUNT_CAP,
            'inbox_url': reverse('notifications_inbox'),
        }


# Runs after the admin site's own hook, which removes Wagtail's summary items
@hooks.register('construct_homepage_summary_items', order=1001)
def add_unread_notifications_summary_item(request: HttpRequest, items: list[SummaryItem]) -> None:
    if not inbox_visible(request):
        return
    count = unread_count(user_or_bust(request.user))
    if count:
        items.append(UnreadNotificationsSummaryItem(request, count))


@hooks.register('register_account_settings_panel')
def register_notification_channels_panel(request, user, profile):
    return NotificationChannelsPanel(request, user, profile)
