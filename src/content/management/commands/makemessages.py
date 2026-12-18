"""Django's `makemessages`, also extracting the messages passed to the plan-term gettext helpers."""

from __future__ import annotations

from django.core.management.commands import makemessages

# xgettext keyword specs: the argument positions of the message, its plural, and its context (`c`)
TERM_KEYWORDS = [
    *(f'--keyword={name}:1' for name in ('term_gettext', 'term_gettext_lazy', 'admin_term_gettext', 'admin_term_gettext_lazy')),
    *(
        f'--keyword={name}:1c,2'
        for name in ('term_pgettext', 'term_pgettext_lazy', 'admin_term_pgettext', 'admin_term_pgettext_lazy')
    ),
    *(f'--keyword={name}:1,2' for name in ('term_ngettext', 'term_ngettext_lazy', 'admin_term_ngettext')),
    *(f'--keyword={name}:1c,2,3' for name in ('term_npgettext', 'term_npgettext_lazy')),
]


class Command(makemessages.Command):
    xgettext_options = [*makemessages.Command.xgettext_options, *TERM_KEYWORDS]
