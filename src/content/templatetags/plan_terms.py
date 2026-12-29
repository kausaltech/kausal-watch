"""
Template filter for messages with plan-term placeholders (`[[action]]`, `[[action:pl]]`).

`{% translate %}` and `{% blocktranslate %}` return the placeholders as they are; pass the result
through `plan_terms` to fill in the term of the active admin plan (or the default term):

    {% blocktranslate asvar message %}…[[action:pl]]…{% endblocktranslate %}{{ message|plan_terms }}

A page about another plan's object passes that plan: `{{ message|plan_terms:action.plan }}`.

`plan_terms_json` gives the admin's React client the forms it fills into its own messages:
`planTerms: {{ active_plan|plan_terms_json }},`.

The term is filled in after the block's variables, so a `[[action]]` typed into a substituted value
(an action name, say) is replaced too.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from django import template
from django.utils import translation
from django.utils.safestring import SafeData, mark_safe

from content.terms import Concept, current_admin_plan, default_term, render_admin_terms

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


# Characters that would let a JSON value end the <script> element or start markup in it
_SCRIPT_ESCAPES = {ord('<'): '\\u003C', ord('>'): '\\u003E', ord('&'): '\\u0026', 0x2028: '\\u2028', 0x2029: '\\u2029'}


@register.filter(is_safe=True)
def plan_terms_json(plan: Plan | None | str) -> str:
    """
    Return the forms of every concept's term, as a JavaScript object literal for a `<script>`.

    `{"action": {"sg": "project", "pl": "projects"}, "action_task": {...}, ...}` in the active
    language, fallbacks applied. Without a plan (a template variable that is not set gives ''),
    the active admin plan's terms, else the default terms.
    """
    from actions.models import Plan

    if not isinstance(plan, Plan):
        plan = current_admin_plan()
    language = translation.get_language() or (plan.primary_language if plan is not None else 'en')
    terms = {
        str(concept): (plan.get_term(concept, language) if plan is not None else default_term(concept, language)).all_forms()
        for concept in Concept
    }
    return mark_safe(json.dumps(terms, ensure_ascii=False).translate(_SCRIPT_ESCAPES))  # noqa: S308
