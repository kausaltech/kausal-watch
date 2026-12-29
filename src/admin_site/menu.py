from __future__ import annotations

from bisect import bisect_right
from copy import copy
from typing import TYPE_CHECKING

from django.urls import reverse
from wagtail.admin.menu import Menu, MenuItem

from kausal_common.users import user_or_bust

if TYPE_CHECKING:
    from collections.abc import Sequence

    from django.http.request import HttpRequest
    from wagtail.admin.ui.sidebar import MenuItem as MenuItemComponent

    from actions.models.plan import Plan


# Draws a line above the menu item
SEPARATED_MENU_ITEM_CLASS = 'sidebar-menu-item__link--separated'


class GroupedMenu(Menu):
    """
    A menu with a line between its groups of items.

    The groups are shown in the given order, and the items of each group by their `order`. A group whose
    items are all hidden from the user leaves no line behind.
    """

    def __init__(self, groups: Sequence[Sequence[MenuItem]]):
        super().__init__(items=[item for group in groups for item in group])
        self.groups = groups

    def render_component(self, request: HttpRequest) -> list[MenuItemComponent]:
        shown_items = self.menu_items_for_request(request)
        components: list[MenuItemComponent] = []
        for group in self.groups:
            items = sorted((item for item in group if item in shown_items), key=lambda item: item.order)
            group_components = [item.render_component(request) for item in items]
            if components and group_components:
                # Menu items are shared between requests, so set the class on the component and not on the item
                first = group_components[0]
                first.classname = f'{first.classname} {SEPARATED_MENU_ITEM_CLASS}'.strip()
            components.extend(group_components)
        return components


def separate_menu_items(items: list[MenuItem], group_starts: Sequence[int]) -> None:
    """
    Add a line between groups of items, for a menu whose items come from hooks.

    `items` are the items shown to the user, as passed to Wagtail's `construct_…_menu` hooks. A new group
    starts at each `order` value in `group_starts`, which must be ascending.
    """
    previous_group: int | None = None
    for item in sorted(items, key=lambda item: item.order):
        group = bisect_right(group_starts, item.order)
        if previous_group is not None and group != previous_group:
            # Menu items are shared between requests, so change a copy
            separated_item = copy(item)
            separated_item.classname = f'{item.classname} {SEPARATED_MENU_ITEM_CLASS}'.strip()
            items[items.index(item)] = separated_item
        previous_group = group


class PlanSpecificSingletonModelMenuItem(MenuItem):
    """
    Represent a menu item for models with one instance per action plan.

    Since there's only one instance of the model, the user is directed
    straight to the edit view (instead of the index view).
    """

    def __init__(self, view_set, order):
        self.view_set = view_set

        super().__init__(
            label=view_set.menu_label,
            url='',  # This is set in render_component
            name=view_set.menu_name,
            icon_name=view_set.icon,
            order=order,
        )

    def get_one_to_one_field(self, plan: Plan):
        # Implement in subclass
        raise NotImplementedError()

    def render_component(self, request: HttpRequest):
        # When clicking the menu item, use the edit view instead of the index view.
        link_menu_item = super().render_component(request)
        plan = user_or_bust(request.user).get_active_admin_plan()
        field = self.get_one_to_one_field(plan)
        link_menu_item.url = reverse(self.view_set.get_url_name('edit'), kwargs={'pk': field.pk})
        return link_menu_item

    def is_shown(self, request: HttpRequest):
        user = user_or_bust(request.user)
        if user.is_superuser:
            return True
        plan = user.get_active_admin_plan(required=False)
        if plan is None:
            return False
        field = self.get_one_to_one_field(plan)
        return self.view_set.permission_policy.user_has_permission_for_instance(user, 'change', field)
