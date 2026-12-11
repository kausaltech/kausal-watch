"""Django's `makemessages`, also extracting the messages passed to the plan-term gettext helpers."""

from __future__ import annotations

from django.core.management.commands import makemessages

# xgettext keyword specs: the argument positions of the message, the plural and the context
# (`c`), and the argument count for which a spec applies (`t`).
TERM_KEYWORDS = [
    *(f'--keyword={name}:1' for name in ('term_gettext', 'term_gettext_lazy')),
    *(f'--keyword={name}:1,3c,3t' for name in ('term_gettext', 'term_gettext_lazy')),
    *(f'--keyword={name}:1,2' for name in ('term_ngettext', 'term_ngettext_lazy')),
    *(f'--keyword={name}:1,2,5c,5t' for name in ('term_ngettext', 'term_ngettext_lazy')),
]


class Command(makemessages.Command):
    xgettext_options = [*makemessages.Command.xgettext_options, *TERM_KEYWORDS]
