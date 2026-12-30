from __future__ import annotations

from typing import TYPE_CHECKING

from django.apps import apps
from wagtail import hooks
from wagtail.blocks import BaseStreamBlock, ListBlock
from wagtail.fields import StreamField

import pytest

from admin_site.block_icons import DEFAULT_ICON, FIELD_ICONS

if TYPE_CHECKING:
    from collections.abc import Iterator

    from wagtail.blocks import Block

STREAM_FIELDS = [
    pytest.param(field, id=f'{model.__name__}.{field.name}')
    for model in apps.get_models()
    for field in model._meta.local_fields
    if isinstance(field, StreamField)
]


def _stream_children(block: Block, path: str = '') -> Iterator[tuple[str, Block]]:
    """Return the blocks shown with an icon: those in stream blocks and list blocks, on any level."""
    if isinstance(block, ListBlock):
        yield f'{path}[]', block.child_block
        yield from _stream_children(block.child_block, f'{path}[]')
    for name, child in getattr(block, 'child_blocks', {}).items():
        child_path = f'{path}.{name}'
        if isinstance(block, BaseStreamBlock):
            yield child_path, child
        yield from _stream_children(child, child_path)


@pytest.fixture(scope='module')
def registered_icons() -> set[str]:
    icons: list[str] = []
    for hook in hooks.get_hooks('register_icons'):
        icons = hook(icons)
    return {template.rpartition('/')[2].removesuffix('.svg') for template in icons}


@pytest.mark.parametrize('field', STREAM_FIELDS)
def test_blocks_have_icons(field: StreamField, registered_icons: set[str]):
    icons = {path: child.meta.icon for path, child in _stream_children(field.stream_block)}
    assert icons
    # Set `icon` in the block's `Meta`, or add the block to `FIELD_ICONS`
    assert [path for path, icon in icons.items() if icon == DEFAULT_ICON] == []
    assert set(icons.values()) <= registered_icons


def test_field_icons_are_registered(registered_icons: set[str]):
    assert set(FIELD_ICONS.values()) <= registered_icons
