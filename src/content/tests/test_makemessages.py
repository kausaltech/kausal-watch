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
a = term_gettext('Choose [[T]]', plan)
b = term_pgettext('menu', 'Open', plan)
c = term_ngettext('One [[T]]', '%(count)s [[T:pl]]', count, plan)
d = term_pgettext_lazy('heading', 'Lazy [[T]]', plan, concept='indicator')
e = term_gettext('Concept [[T]]', plan, concept='indicator')
f = term_npgettext('list', 'One [[T]] item', '%(count)s [[T:pl]] items', count, plan, concept='indicator')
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
    assert 'msgid "Choose [[T]]"' in pot
    assert 'msgctxt "menu"\nmsgid "Open"' in pot
    assert 'msgid "One [[T]]"\nmsgid_plural "%(count)s [[T:pl]]"' in pot
    assert 'msgctxt "heading"\nmsgid "Lazy [[T]]"' in pot
    assert '"indicator"' not in pot  # The concept is not a context
    assert 'msgid "Concept [[T]]"' in pot
    assert 'msgctxt "list"\nmsgid "One [[T]] item"\nmsgid_plural "%(count)s [[T:pl]] items"' in pot
