"""
The icons of the admin UI, taken from the npm package `@tabler/icons`.

Wagtail refers to icons by its own names and gets each one from the template `wagtailadmin/icons/<name>.svg`. The template
loader here serves Tabler's files as those templates, so that we needn't keep copies of them. It does the same for the
icons of wagtail-localize. Icons that aren't in `TABLER_ICONS` come from the template directories as usual.

A new icon must also be registered in the `register_icons` hook.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, override

from django.conf import settings
from django.template import Origin, TemplateDoesNotExist
from django.template.loaders.base import Loader as BaseLoader

if TYPE_CHECKING:
    from collections.abc import Iterator

# Our name for the icon -> Tabler's name, as in https://tabler.io/icons. Prefix the name with `filled/` for a filled icon.
# The prefix `common/` draws a corner behind an outline icon. It's for things that are shared between plans.
TABLER_ICONS = {
    # Wagtail's icons
    'arrow-down': 'chevron-down',
    'arrow-left': 'chevron-left',
    'arrow-right': 'chevron-right',
    'arrow-right-full': 'arrow-right',
    'arrow-up': 'chevron-up',
    'bars': 'menu-2',
    'bin': 'trash',
    'bold': 'bold',
    'breadcrumb-expand': 'chevrons-right',
    'calendar': 'calendar',
    'calendar-alt': 'calendar-month',
    'calendar-check': 'calendar-check',
    'check': 'check',
    'circle-check': 'circle-check',
    'circle-plus': 'circle-plus',
    'circle-xmark': 'circle-x',
    'clipboard-list': 'clipboard-list',
    'code': 'code',
    'cog': 'settings',
    'cogs': 'settings',
    'collapse-down': 'chevrons-down',
    'collapse-up': 'chevrons-up',
    'comment': 'message-dots',
    'comment-add': 'message-plus',
    'comment-add-reversed': 'message-plus',
    'copy': 'copy',
    'cross': 'x',
    'crosshairs': 'focus-2',
    'cut': 'cut',
    'date': 'calendar-event',
    'decimal': 'decimal',
    'desktop': 'device-desktop',
    'doc-empty': 'file',
    'doc-empty-inverse': 'filled/file',
    'doc-full': 'file-text',
    'doc-full-inverse': 'file-text',
    'dots-horizontal': 'dots',
    'download': 'download',
    'draft': 'file-pencil',
    'edit': 'pencil',
    'error': 'filled/circle-x',
    'expand-right': 'arrow-bar-right',
    'folder': 'folder',
    'folder-inverse': 'folder',
    'folder-open-1': 'folders',
    'folder-open-inverse': 'folder-open',
    'form': 'list-details',
    'glasses': 'eyeglass',
    'globe': 'world',
    'grid': 'layout-grid',
    'grip': 'grip-vertical',
    'group': 'users',
    'h1': 'h-1',
    'h2': 'h-2',
    'h3': 'h-3',
    'h4': 'h-4',
    'h5': 'h-5',
    'h6': 'h-6',
    'help': 'help-circle',
    'history': 'history',
    'home': 'home',
    'image': 'photo',
    'info-circle': 'info-circle',
    'italic': 'italic',
    'key': 'key',
    'keyboard': 'keyboard',
    'link': 'link',
    'link-external': 'external-link',
    'list-ol': 'list-numbers',
    'list-ul': 'list',
    'lock': 'lock',
    'lock-open': 'lock-open',
    'login': 'login-2',
    'logout': 'logout',
    'mail': 'mail',
    'media': 'player-play',
    'minus': 'minus',
    'mobile-alt': 'device-mobile',
    'no-view': 'eye-off',
    'openquote': 'quote-open',
    'order': 'sort-ascending-numbers',
    'order-down': 'arrow-down',
    'order-up': 'arrow-up',
    'password': 'key',
    'pick': 'star',
    'pilcrow': 'pilcrow',
    'placeholder': 'circle-chevron-down',
    'plus': 'plus',
    'plus-inverse': 'circle-plus',
    'radio-empty': 'circle',
    'radio-full': 'filled/circle',
    'redirect': 'corner-up-right',
    'regex': 'regex',
    'resubmit': 'arrows-right-left',
    'rotate': 'refresh',
    'search': 'search',
    'site': 'world',
    'sliders': 'adjustments-horizontal',
    'snippet': 'leaf',
    'spinner': 'loader-2',
    'strikethrough': 'strikethrough',
    'subscript': 'subscript',
    'success': 'filled/circle-check',
    'superscript': 'superscript',
    'table': 'table',
    'tablet-alt': 'device-tablet',
    'tag': 'tag',
    'tasks': 'git-branch',
    'thumbtack': 'pin',
    'thumbtack-crossed': 'pinned-off',
    'tick-inverse': 'square-check',
    'time': 'clock',
    'title': 'heading',
    'upload': 'upload',
    'user': 'user-circle',
    'view': 'eye',
    'warning': 'alert-triangle',
    # Icons of wagtail-localize
    'wagtail-localize-convert': 'refresh',
    'wagtail-localize-language': 'language',
    # Our own
    'fontawesome-bars-progress': 'layout-list',
    'fontawesome-bell': 'bell',
    'fontawesome-bell-regular': 'bell',
    'fontawesome-chart-area': 'chart-area',
    'fontawesome-chart-line': 'chart-line',
    'fontawesome-chart-pie': 'chart-pie',
    'fontawesome-chart-simple': 'chart-bar',
    'fontawesome-envelope-open-regular': 'mail-opened',
    'fontawesome-link-slash': 'unlink',
    'fontawesome-rotate-left': 'arrow-back-up',
    'kausal-accessibility': 'accessible',
    'kausal-action': 'briefcase',
    'kausal-attribute': 'tag',
    'kausal-calculation': 'calculator',
    'kausal-cards': 'layout-cards',
    'kausal-category': 'category',
    'kausal-causal-chain': 'route',
    'kausal-client': 'building-community',
    'kausal-common-category': 'common/category',
    'kausal-common-indicator': 'common/gauge',
    'kausal-comparison': 'arrows-diff',
    'kausal-contact': 'address-book',
    'kausal-continuous': 'infinity',
    'kausal-dataset': 'database',
    'kausal-dependencies': 'affiliate',
    'kausal-description': 'align-left',
    'kausal-dimension': 'cube',
    'kausal-document-library': 'files',
    'kausal-features': 'toggle-right',
    'kausal-field-customization': 'pencil-cog',
    'kausal-form-field': 'forms',
    'kausal-hero': 'layout-navbar',
    'kausal-identifier': 'hash',
    'kausal-image-library': 'library-photo',
    'kausal-indicator': 'gauge',
    'kausal-level': 'stack-2',
    'kausal-map': 'map-pin',
    'kausal-merge': 'git-merge',
    'kausal-notification-settings': 'bell-cog',
    'kausal-organization': 'sitemap',
    'kausal-outcome': 'chart-dots-3',
    'kausal-phase': 'timeline',
    'kausal-plan': 'map',
    'kausal-pledge': 'heart-handshake',
    'kausal-progress': 'progress',
    'kausal-quantity': 'scale',
    'kausal-report': 'report',
    'kausal-report-template': 'template',
    'kausal-section': 'section',
    'kausal-site-settings': 'world-cog',
    'kausal-spreadsheet': 'table',
    'kausal-status': 'flag',
    'kausal-target': 'target-arrow',
    'kausal-tasks': 'list-check',
    'kausal-tree': 'list-tree',
    'kausal-tree-map': 'chart-treemap',
    'kausal-trend': 'trending-up',
    'kausal-unit': 'ruler-2',
    'kausal-workflow-task': 'checklist',
}

# Tabler's icons are 24 units wide with at least 2 empty units on each side. Without them, the icons are as big as Wagtail's.
VIEW_BOX = '2 2 20 20'

# Line width of outline icons; Tabler's own is 2. The React views set theirs in `utils/icons.tsx` of the extensions.
STROKE_WIDTH = '1.25'
# With thin lines the dots become tiny rings, which are easy to miss although they open an important menu
STROKE_WIDTH_OVERRIDES = {'dots-horizontal': '2.5'}

# The icon with the prefix `common/` is smaller, to leave room for the corner at the top left.
COMMON_PREFIX = 'common/'
COMMON_SCALE = 0.78
COMMON_OFFSET = 5.1
COMMON_CORNER = '<path d="M3 15v-10a2 2 0 0 1 2 -2h10"/>'

_TEMPLATE_NAME = re.compile(r'(?:wagtailadmin|wagtail_localize)/icons/([\w-]+)\.svg')
_SVG_TAG = re.compile(r'<svg\b[^>]*>')
_STROKE_WIDTH = re.compile(r'(?<=\sstroke-width=")[^"]*')
_SVG_CONTENT = re.compile(r'(<svg\b[^>]*>)(.*)(</svg>)', re.DOTALL)
_UNWANTED_ATTRIBUTES = re.compile(r'\s(?:xmlns|class|width|height|viewBox)="[^"]*"')


def get_icon_path(tabler_name: str) -> Path:
    tabler_name = tabler_name.removeprefix(COMMON_PREFIX)
    if '/' not in tabler_name:
        tabler_name = f'outline/{tabler_name}'
    return Path(settings.TABLER_ICONS_DIR) / f'{tabler_name}.svg'


def convert_icon(name: str, svg: str) -> str:
    """
    Make Tabler's SVG file suitable for Wagtail.

    Wagtail refers to the icon by its `id` and sets the size and the color in CSS. The attributes `fill` and `stroke` must
    stay, as they separate outline icons from filled ones. Tabler's class `icon` must go, as Wagtail's rules for it would
    fill outline icons.
    """

    def convert_tag(match: re.Match[str]) -> str:
        attributes = _UNWANTED_ATTRIBUTES.sub('', match[0].removeprefix('<svg').removesuffix('>'))
        attributes = _STROKE_WIDTH.sub(STROKE_WIDTH_OVERRIDES.get(name, STROKE_WIDTH), attributes)
        attributes = ' '.join(attributes.split())
        return f'<svg id="icon-{name}" xmlns="http://www.w3.org/2000/svg" viewBox="{VIEW_BOX}" {attributes}>'

    return _SVG_TAG.sub(convert_tag, svg, count=1)


def add_common_corner(svg: str) -> str:
    """Shrink the icon and draw a corner behind it, like in the usual icon for copying."""
    # Scaling makes the lines thinner, too
    stroke_width = round(float(STROKE_WIDTH) / COMMON_SCALE, 2)
    group = f'<g transform="translate({COMMON_OFFSET} {COMMON_OFFSET}) scale({COMMON_SCALE})" stroke-width="{stroke_width}">'
    return _SVG_CONTENT.sub(rf'\1{group}\2</g>{COMMON_CORNER}\3', svg, count=1)


class Loader(BaseLoader):
    """Template loader for the icons in `TABLER_ICONS`."""

    @override
    def get_template_sources(self, template_name: str) -> Iterator[Origin]:
        match = _TEMPLATE_NAME.fullmatch(template_name)
        if match is None or match[1] not in TABLER_ICONS:
            return
        path = get_icon_path(TABLER_ICONS[match[1]])
        yield Origin(name=str(path), template_name=template_name, loader=self)

    def get_contents(self, origin: Origin) -> str:
        assert isinstance(origin.template_name, str)
        try:
            svg = Path(origin.name).read_text(encoding='utf-8')
        except FileNotFoundError as e:
            raise TemplateDoesNotExist(origin) from e
        name = Path(origin.template_name).stem
        svg = convert_icon(name, svg)
        if TABLER_ICONS[name].startswith(COMMON_PREFIX):
            svg = add_common_corner(svg)
        return svg
