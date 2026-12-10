"""Add the inbox to the user menu at the bottom of the admin sidebar."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from wagtail.admin.ui import sidebar

from notifications.channel_settings import inbox_visible_for_user

if TYPE_CHECKING:
    from wagtail.admin.menu import MenuItem

    from users.models import User


class InboxAccountMenuModule(sidebar.MainMenuModule):
    """Wagtail's sidebar menu, with the inbox first in the user menu for those who have one."""

    def __init__(self, menu_items: list[MenuItem], account_menu_items: list[MenuItem], user: User):
        if user.is_authenticated and inbox_visible_for_user(user):
            inbox = sidebar.LinkMenuItem(
                'inbox', _('Inbox'), reverse('notifications_inbox'), icon_name='fontawesome-bell-regular'
            )
            account_menu_items = [inbox, *account_menu_items]
        super().__init__(menu_items, account_menu_items, user)


def add_inbox_to_account_menu() -> None:
    # Wagtail builds its user menu in a template tag without a hook; it looks up this class when it renders
    sidebar.MainMenuModule = InboxAccountMenuModule  # type: ignore[misc]
