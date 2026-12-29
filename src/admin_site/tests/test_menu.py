"""The line between the groups of items in a sidebar submenu."""

from __future__ import annotations

from wagtail.admin.menu import MenuItem

import pytest

from admin_site.menu import SEPARATED_MENU_ITEM_CLASS, GroupedMenu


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
