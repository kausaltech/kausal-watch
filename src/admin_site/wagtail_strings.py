"""
Strings of Wagtail that we translate ourselves, as Wagtail lacks the translation in some of our languages.

They are listed here only for `makemessages`, which would otherwise drop them from our catalogs. Our translations win
over Wagtail's. Leave a translation empty if Wagtail has a good one.

The model name can only be used in its basic form, so translations need to work without inflecting it.
"""

from __future__ import annotations

from django.utils.translation import gettext_noop

WAGTAIL_STRINGS = [
    gettext_noop('No %(model_name)s match your query.'),
    gettext_noop('There are no %(model_name)s to display.'),
    gettext_noop('There are no %(model_name)s to display. Why not <a href="%(add_url)s">add one</a>?'),
]
