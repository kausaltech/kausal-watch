from __future__ import annotations

import re
from pathlib import Path

from django.template.loader import render_to_string
from wagtail import hooks

import pytest

from admin_site.tabler_icons import COMMON_CORNER, STROKE_WIDTH, STROKE_WIDTH_OVERRIDES, TABLER_ICONS, get_icon_path


@pytest.fixture(scope='module')
def registered_icons() -> set[str]:
    icons: list[str] = []
    for hook in hooks.get_hooks('register_icons'):
        icons = hook(icons)
    return {Path(template).stem for template in icons}


@pytest.mark.parametrize('name', TABLER_ICONS)
def test_icon_is_registered_and_exists_in_tabler(name: str, registered_icons: set[str]):
    # Fails if an update of Wagtail or Tabler removes or renames an icon
    assert name in registered_icons
    assert get_icon_path(TABLER_ICONS[name]).is_file()


@pytest.mark.parametrize(
    ('name', 'fill', 'stroke_width'),
    [
        ('bin', 'none', STROKE_WIDTH),
        ('dots-horizontal', 'none', STROKE_WIDTH_OVERRIDES['dots-horizontal']),
        ('success', 'currentColor', None),
    ],
)
def test_icon_is_converted_for_wagtail(name: str, fill: str, stroke_width: str | None):
    svg = render_to_string(f'wagtailadmin/icons/{name}.svg')
    tag = re.match(r'<svg [^>]*>', svg)
    assert tag is not None
    attributes = dict(re.findall(r'([\w-]+)="([^"]*)"', tag[0]))
    assert attributes['id'] == f'icon-{name}'
    assert attributes['viewBox'] == '2 2 20 20'
    assert attributes['fill'] == fill
    assert attributes.get('stroke-width') == stroke_width
    assert not attributes.keys() & {'class', 'width', 'height'}


def test_common_icon_has_a_corner_behind_the_plain_icon():
    plain = render_to_string('wagtailadmin/icons/kausal-indicator.svg')
    common = render_to_string('wagtailadmin/icons/kausal-common-indicator.svg')
    shapes = re.findall(r'<path [^>]*>', plain)
    assert shapes
    assert re.findall(r'<path [^>]*>', common) == [*shapes, COMMON_CORNER]


def test_other_icons_come_from_the_template_directories():
    assert 'wagtail' not in TABLER_ICONS
    assert 'id="icon-wagtail' in render_to_string('wagtailadmin/icons/wagtail.svg')
