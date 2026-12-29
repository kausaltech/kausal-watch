"""The project's `makemessages` extracts the messages passed to the plan-term gettext helpers."""

from __future__ import annotations

import shutil
import subprocess
from typing import TYPE_CHECKING

import pytest

from content.management.commands.makemessages import Command

if TYPE_CHECKING:
    from pathlib import Path

SOURCE = """
a = term_gettext('Choose [[action]]', plan)
b = term_pgettext('menu', 'Open', plan)
c = term_ngettext('One [[action]]', '%(count)s [[action:pl]]', count, plan)
d = term_pgettext_lazy('heading', 'Lazy [[indicator]]', plan)
e = term_npgettext('list', 'One [[action]] item', '%(count)s [[action:pl]] items', count, plan)
"""


@pytest.mark.skipif(shutil.which('xgettext') is None, reason='xgettext is not installed')
def test_term_helpers_are_extracted(tmp_path: Path):
    source = tmp_path / 'example.py'
    source.write_text(SOURCE)
    result = subprocess.run(  # noqa: S603
        ['xgettext', '-L', 'Python', '-o', '-', *Command.xgettext_options, str(source)],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    pot = result.stdout
    assert 'msgid "Choose [[action]]"' in pot
    assert 'msgctxt "menu"\nmsgid "Open"' in pot
    assert 'msgid "One [[action]]"\nmsgid_plural "%(count)s [[action:pl]]"' in pot
    assert 'msgctxt "heading"\nmsgid "Lazy [[indicator]]"' in pot
    assert 'msgctxt "list"\nmsgid "One [[action]] item"\nmsgid_plural "%(count)s [[action:pl]] items"' in pot
