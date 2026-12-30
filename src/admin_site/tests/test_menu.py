"""The line between the groups of items in a sidebar submenu."""

from __future__ import annotations

from wagtail.admin.menu import MenuItem, admin_menu, settings_menu

import pytest

from admin_site.menu import SEPARATED_MENU_ITEM_CLASS, GroupedMenu, separate_menu_items
from admin_site.tests.factories import ClientPlanFactory


class HiddenMenuItem(MenuItem):
    def is_shown(self, request):
        return False


def _item(label: str, order: int = 1, classname: str = '') -> MenuItem:
    return MenuItem(label, f'/{label}/', order=order, classname=classname)


def _hidden(label: str) -> MenuItem:
    return HiddenMenuItem(label, f'/{label}/')


def _render(menu: GroupedMenu, rf) -> list[tuple[str, bool]]:
    components = menu.render_component(rf.get('/admin/'))
    return [(str(c.label), SEPARATED_MENU_ITEM_CLASS in c.classname.split()) for c in components]


@pytest.mark.parametrize(
    ('groups', 'expected'),
    [
        pytest.param(
            [[_item('a'), _item('b')], [_item('c'), _item('d')]],
            [('a', False), ('b', False), ('c', True), ('d', False)],
            id='line-above-second-group',
        ),
        pytest.param([[_item('a')], [_hidden('b'), _item('c')]], [('a', False), ('c', True)], id='first-item-hidden'),
        pytest.param([[_hidden('a')], [_item('b')]], [('b', False)], id='nothing-above'),
        pytest.param([[_item('a')], [_hidden('b')], [_item('c')]], [('a', False), ('c', True)], id='middle-group-hidden'),
        pytest.param([[_item('a', 9)], [_item('c', 2), _item('b', 1)]], [('a', False), ('b', True), ('c', False)], id='order'),
    ],
)
def test_line_is_above_the_first_shown_item_of_a_group(rf, groups, expected):
    menu = GroupedMenu(groups)
    assert _render(menu, rf) == expected
    # The items are reused in the next request
    assert _render(menu, rf) == expected


def test_line_keeps_the_classes_of_the_item(rf):
    menu = GroupedMenu([[_item('a')], [_item('b', classname='custom')]])
    [_, component] = menu.render_component(rf.get('/admin/'))
    assert component.classname == f'custom {SEPARATED_MENU_ITEM_CLASS}'


@pytest.mark.parametrize(
    ('orders', 'separated'),
    [
        pytest.param([1, 2, 10, 11, 20], [10, 20], id='each-group'),
        pytest.param([20, 11, 1], [11, 20], id='unsorted-and-first-item-missing'),
        pytest.param([1, 20], [20], id='middle-group-missing'),
        pytest.param([10, 11], [], id='nothing-above'),
        pytest.param([], [], id='empty'),
    ],
)
def test_separate_menu_items(orders, separated):
    original = [_item(str(order), order) for order in orders]
    items = list(original)
    separate_menu_items(items, group_starts=[10, 20])
    assert [item.order for item in items] == orders
    assert sorted(item.order for item in items if item.classname == SEPARATED_MENU_ITEM_CLASS) == separated
    # The items are reused in the next request
    assert not any(item.classname for item in original)


@pytest.mark.django_db
def test_settings_menu_groups(client, plan_with_pages, superuser):
    ClientPlanFactory.create(plan=plan_with_pages)
    client.force_login(superuser)
    request = client.get('/admin/account/').wsgi_request
    components = settings_menu.render_component(request)
    separated = [str(c.label) for c in components if SEPARATED_MENU_ITEM_CLASS in c.classname]
    assert separated == ['Plan', 'Locales', 'Fields (Action)']


@pytest.mark.django_db
@pytest.mark.parametrize(('user_fixture', 'expected'), [('superuser', 'Clients'), ('plan_admin_user', 'Plans')])
def test_main_menu_groups(client, request, plan_with_pages, user_fixture, expected):
    ClientPlanFactory.create(plan=plan_with_pages)
    client.force_login(request.getfixturevalue(user_fixture))
    components = admin_menu.render_component(client.get('/admin/account/').wsgi_request)
    separated = [str(c.label) for c in components if SEPARATED_MENU_ITEM_CLASS in c.classname]
    assert separated == [expected]
