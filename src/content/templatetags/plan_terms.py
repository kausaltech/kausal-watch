"""
Template filter for messages with plan-term placeholders (`[[T]]`, `[[T:pl]]`).

`{% translate %}` and `{% blocktranslate %}` return the placeholders as they are; pass the result
through `plan_terms` to fill in the term of the active admin plan (or the default term):

    {% blocktranslate asvar message %}…[[T:pl]]…{% endblocktranslate %}{{ message|plan_terms }}

A page about another plan's object passes that plan: `{{ message|plan_terms:action.plan }}`.

The term is filled in after the block's variables, so a `[[T]]` typed into a substituted value
(an action name, say) is replaced too.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django import template
from django.utils.safestring import SafeData, mark_safe

from content.terms import render_admin_terms

if TYPE_CHECKING:
    from actions.models import Plan

register = template.Library()


@register.filter(is_safe=True)
def plan_terms(value: object, plan: Plan | None = None) -> str:
    text = str(value)
    if isinstance(value, SafeData):
        # Markup from `blocktranslate`, whose variables are already escaped: escape the term too
        return mark_safe(render_admin_terms(text, plan=plan, escape=True))  # noqa: S308
    return render_admin_terms(text, plan=plan)
