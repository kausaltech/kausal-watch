"""
Plan terminology: the words a plan uses for "action", "task", "indicator" and "organization".

A plan's term for a concept is a set of named forms (and, later, attributes) per language. Messages
refer to a form with a placeholder that names the concept: `[[action]]` is the singular
(nominative), `[[action:pl]]` the plural. The names are `action`, `task`, `indicator` and
`organization` (`PLACEHOLDER_CONCEPTS`), and one message can use several of them. A name without a
prefix is always a term: any other kind of placeholder must get a prefix (`[[field.identifier]]`).

Where the forms come from, in order:

1. a `PlanTerm` row for the plan, concept and language (entered by Kausal staff);
2. otherwise the plan's preset for the concept (`SiteGeneralContent.action_term` etc.), whose forms
   are translated strings in this module.

Forms are stored and rendered in mid-sentence case; only the first character is upper-cased, and
only when the placeholder starts a sentence.

See kausaltech/kausal-specifications#22 for the design.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import TYPE_CHECKING, cast

from django.utils import translation
from django.utils.functional import lazy
from django.utils.translation import gettext_lazy as _, pgettext_lazy

import sentry_sdk

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

    from django_stubs_ext import StrOrPromise, StrPromise

    from actions.models.plan import Plan


class Concept(StrEnum):
    ACTION = 'action'
    ACTION_TASK = 'action_task'
    INDICATOR = 'indicator'
    ORGANIZATION = 'organization'

    @property
    def label(self) -> StrOrPromise:
        return CONCEPT_LABELS[self]


CONCEPT_LABELS: dict[Concept, StrOrPromise] = {
    Concept.ACTION: pgettext_lazy('term concept', 'Action'),
    Concept.ACTION_TASK: pgettext_lazy('term concept', 'Task'),
    Concept.INDICATOR: pgettext_lazy('term concept', 'Indicator'),
    Concept.ORGANIZATION: pgettext_lazy('term concept', 'Organization'),
}


@dataclass(frozen=True)
class FormSpec:
    """A named grammatical form of a term, and the form to use when a term does not have it."""

    name: str
    label: StrOrPromise
    fallback: str | None = None


SINGULAR = 'sg'
PLURAL = 'pl'
DEFAULT_FORM = SINGULAR

_BASE_FORMS = (
    FormSpec(SINGULAR, _('Singular')),
    FormSpec(PLURAL, _('Plural'), fallback=SINGULAR),
)

# The forms a term has in each language. A language that is not listed uses 'default'; a regional
# variant ('de-ch') that is not listed uses its base language ('de'). When a string in some
# language needs a further form (Swedish `def.pl`, German `pl.weak`), add it to that language's
# list with a fallback; existing terms then keep working through the fallback.
FORMS: dict[str, tuple[FormSpec, ...]] = {
    'default': _BASE_FORMS,
}

# The attributes a term has in each language (e.g. a grammatical gender). None yet.
ATTRIBUTES: dict[str, tuple[str, ...]] = {
    'default': (),
}

# Languages whose strings have been audited for custom terms. Terms can be set for other
# languages too, but the admin warns that their grammar has not been checked.
AUDITED_LANGUAGES = frozenset({'fi', 'de', 'en'})

# Characters a form may not contain: they would be taken for markup, a placeholder or a
# `%`/`str.format` field in the message the form is inserted into.
FORBIDDEN_FORM_CHARACTERS = frozenset('<>[]{}%')
MAX_FORM_LENGTH = 60


def normalize_language(language: str) -> str:
    """Return the language code in Django's form ('de-ch'), whatever form it was given in ('de_CH', 'de-CH')."""
    return language.replace('_', '-').lower()


def base_language(language: str) -> str:
    return normalize_language(language).split('-')[0]


def _lookup_by_language[T](table: Mapping[str, T], language: str) -> T:
    language = normalize_language(language)
    if language in table:
        return table[language]
    base = base_language(language)
    if base in table:
        return table[base]
    return table['default']


def form_specs(language: str) -> dict[str, FormSpec]:
    """Return the forms a term has in `language`, by name, singular first."""
    return {spec.name: spec for spec in _lookup_by_language(FORMS, language)}


def attribute_names(language: str) -> tuple[str, ...]:
    return _lookup_by_language(ATTRIBUTES, language)


def is_audited_language(language: str) -> bool:
    return base_language(language) in AUDITED_LANGUAGES


# Presets, in mid-sentence case. The keys are the values of the `SiteGeneralContent.*_term`
# choices, which say which preset a plan uses.
PRESETS: dict[Concept, dict[str, dict[str, StrOrPromise]]] = {
    Concept.ACTION: {
        'action': {
            SINGULAR: pgettext_lazy('term action sg', 'action'),
            PLURAL: pgettext_lazy('term action pl', 'actions'),
        },
        'strategy': {
            SINGULAR: pgettext_lazy('term action sg', 'strategy'),
            PLURAL: pgettext_lazy('term action pl', 'strategies'),
        },
        'case_study': {
            SINGULAR: pgettext_lazy('term action sg', 'case study'),
            PLURAL: pgettext_lazy('term action pl', 'case studies'),
        },
    },
    Concept.ACTION_TASK: {
        'task': {
            SINGULAR: pgettext_lazy('term action_task sg', 'task'),
            PLURAL: pgettext_lazy('term action_task pl', 'tasks'),
        },
        'milestone': {
            SINGULAR: pgettext_lazy('term action_task sg', 'milestone'),
            PLURAL: pgettext_lazy('term action_task pl', 'milestones'),
        },
    },
    Concept.INDICATOR: {
        'indicator': {
            SINGULAR: pgettext_lazy('term indicator sg', 'indicator'),
            PLURAL: pgettext_lazy('term indicator pl', 'indicators'),
        },
        'measure': {
            SINGULAR: pgettext_lazy('term indicator sg', 'measure'),
            PLURAL: pgettext_lazy('term indicator pl', 'measures'),
        },
    },
    Concept.ORGANIZATION: {
        'organization': {
            SINGULAR: pgettext_lazy('term organization sg', 'organization'),
            PLURAL: pgettext_lazy('term organization pl', 'organizations'),
        },
        'division': {
            SINGULAR: pgettext_lazy('term organization sg', 'division'),
            PLURAL: pgettext_lazy('term organization pl', 'divisions'),
        },
    },
}

DEFAULT_PRESETS: dict[Concept, str] = {
    Concept.ACTION: 'action',
    Concept.ACTION_TASK: 'task',
    Concept.INDICATOR: 'indicator',
    Concept.ORGANIZATION: 'organization',
}

# The `SiteGeneralContent` field that holds a plan's preset for each concept
PRESET_FIELDS: dict[Concept, str] = {
    Concept.ACTION: 'action_term',
    Concept.ACTION_TASK: 'action_task_term',
    Concept.INDICATOR: 'indicator_term',
    Concept.ORGANIZATION: 'organization_term',
}


@dataclass(frozen=True)
class TermForms:
    """
    The forms of one concept's term in one language.

    Returned for custom terms and presets alike, so callers need not care where a term comes from.
    """

    concept: Concept
    language: str
    forms: Mapping[str, str]
    attributes: Mapping[str, str] = field(default_factory=dict)
    is_custom: bool = False

    def get(self, name: str = DEFAULT_FORM) -> str:
        """
        Return the form `name`, following the language's fallbacks if the term does not have it.

        An unknown form name is reported to Sentry and gives the default form; this never raises,
        because the name comes from a translation, not from code.
        """
        specs = form_specs(self.language)
        if name not in specs:
            sentry_sdk.capture_message(
                'Unknown term form in message',
                level='warning',
                extras={'form': name, 'concept': str(self.concept), 'language': self.language},
            )
            name = DEFAULT_FORM
        seen: set[str] = set()
        current: str | None = name
        while current is not None and current not in seen:
            value = self.forms.get(current)
            if value:
                return value
            seen.add(current)
            current = specs[current].fallback if current in specs else None
        return self.forms.get(DEFAULT_FORM, '')

    def html_escaped(self) -> TermForms:
        """Return the term with its forms HTML-escaped, for filling it into markup."""
        from django.utils.html import escape

        return replace(self, forms={name: escape(value) for name, value in self.forms.items()})

    def all_forms(self) -> dict[str, str]:
        """Return every form the language has, fallbacks applied, in the language's order."""
        return {name: self.get(name) for name in form_specs(self.language)}

    def label(self, name: str = DEFAULT_FORM) -> str:
        """Return the form `name` for use on its own, as a heading or label: first character upper-cased."""
        return capitalize_first(self.get(name))

    @property
    def singular(self) -> str:
        return self.get(SINGULAR)

    @property
    def plural(self) -> str:
        return self.get(PLURAL)


# The capitalised labels the presets had before plan terms existed, as (msgctxt, msgid) per form.
# A language without a catalog of ours (e.g. French) still got some of them translated from
# Wagtail's or Django's catalogs ("Tasks" is a Wagtail workflow term); `preset_term` falls back
# to them so that such plans keep their wording. Looked up at runtime only, so they are not
# extracted into our catalogs.
LEGACY_PRESET_LABELS: dict[str, dict[str, tuple[str | None, str]]] = {
    'action': {SINGULAR: ('Action model', 'Action'), PLURAL: ('Action model', 'Actions')},
    'strategy': {SINGULAR: (None, 'Strategy'), PLURAL: (None, 'Strategies')},
    'case_study': {SINGULAR: (None, 'Case study'), PLURAL: (None, 'Case studies')},
    'task': {SINGULAR: (None, 'Task'), PLURAL: (None, 'Tasks')},
    'milestone': {SINGULAR: (None, 'Milestone'), PLURAL: (None, 'Milestones')},
    'indicator': {SINGULAR: (None, 'Indicator'), PLURAL: (None, 'Indicators')},
    'measure': {SINGULAR: (None, 'Measure'), PLURAL: (None, 'Measures')},
    'organization': {SINGULAR: (None, 'Organization'), PLURAL: (None, 'Organizations')},
    'division': {SINGULAR: (None, 'Division'), PLURAL: (None, 'Divisions')},
}


def _legacy_preset_form(preset: str, form: str, language: str) -> str | None:
    """Return the translated legacy label of a preset form in mid-sentence case, if there is one."""
    msgctxt, msgid = LEGACY_PRESET_LABELS[preset][form]
    label = translation.pgettext(msgctxt, msgid) if msgctxt else translation.gettext(msgid)
    if label == msgid:
        return None
    if base_language(language) == 'de':  # German nouns keep their capital letter
        return label
    return label[:1].lower() + label[1:]


def preset_term(concept: Concept, preset: str | None, language: str) -> TermForms:
    """Return the forms of a preset in `language`; an unknown preset gives the concept's default."""
    presets = PRESETS[concept]
    if preset not in presets:
        if preset is not None:
            sentry_sdk.capture_message('Unknown term preset', level='warning', extras={'concept': str(concept), 'preset': preset})
        preset = DEFAULT_PRESETS[concept]
    language = normalize_language(language)
    with translation.override(None):
        source = {name: str(value) for name, value in presets[preset].items()}
    forms = {}
    with translation.override(language):
        for name, value in presets[preset].items():
            translated = str(value)
            if translated == source[name] and base_language(language) != 'en':
                # Not translated in our catalog; keep what the plan showed before plan terms existed
                translated = _legacy_preset_form(preset, name, language) or translated
            forms[name] = translated
    return TermForms(concept=concept, language=language, forms=forms)


def default_term(concept: Concept, language: str | None = None) -> TermForms:
    """Return the term used when there is no plan to ask, in `language` (default: the active language)."""
    return preset_term(concept, None, language or translation.get_language() or 'en')


def term_lookup(plan: Plan | None, language: str | None = None, *, escape: bool = False) -> Callable[[Concept], TermForms]:
    """
    Return a function giving `plan`'s term for a concept, or the default term if there is no plan.

    With `escape`, the forms are HTML-escaped, for inserting them into markup.
    """

    def get_term(concept: Concept) -> TermForms:
        term = plan.get_term(concept, language) if plan is not None else default_term(concept, language)
        return term.html_escaped() if escape else term

    return get_term


# --- Rendering ---------------------------------------------------------------------------------

# The names of the concepts in placeholders; the same as in the public UI's messages (`{taskTerm}`)
PLACEHOLDER_CONCEPTS: dict[str, Concept] = {
    'action': Concept.ACTION,
    'task': Concept.ACTION_TASK,
    'indicator': Concept.INDICATOR,
    'organization': Concept.ORGANIZATION,
    # The placeholder for actions before placeholders named their concept. Remove it when no
    # branch of this repository or the extensions uses it any more (plan phase 4.4).
    'T': Concept.ACTION,
}

TERM_TOKEN_RE = re.compile(r'\[\[(T|[a-z_]+)(?::([a-z.]+))?\]\]')
# What may come right before a placeholder that starts a sentence: nothing but whitespace and
# markup since the start of the message, the last line break, or sentence-ending punctuation.
# A placeholder starts a sentence, or opens a quotation: one that quotes a label or page title
# ('set on the page "[[action:pl]]"'), which starts upper-case
_SENTENCE_START_RE = re.compile(r'(?:(?:^|\n|[.!?]\s)(?:\s|<[^>]*>)*|(?:^|\s)["„“«»\u2018\'])$')


def _starts_sentence(text_before: str) -> bool:
    return _SENTENCE_START_RE.search(text_before) is not None


def capitalize_first(value: str) -> str:
    """Upper-case the first character and leave the rest as entered ('KPI', 'hiilineutraali tavoite')."""
    return value[:1].upper() + value[1:]


def _placeholder_value(match: re.Match[str], get_term: Callable[[Concept], TermForms]) -> str | None:
    """Return the form a placeholder stands for, or None (reported to Sentry) if its concept is unknown."""
    name, form = match.groups()
    concept = PLACEHOLDER_CONCEPTS.get(name)
    if concept is None:
        sentry_sdk.capture_message('Unknown term concept in message', level='warning', extras={'placeholder': match.group(0)})
        return None
    return get_term(concept).get(form or DEFAULT_FORM)


def render_term_tokens(text: str, get_term: Callable[[Concept], TermForms], *, capitalize: bool = True) -> str:
    """
    Replace the term placeholders in `text` with the forms of the terms that `get_term` returns.

    A placeholder that starts a sentence gets an upper-case first character, unless `capitalize`
    is false (for model and field names, which are lower case by convention). A placeholder with an
    unknown concept stays as it is: the name comes from a translation, so this never raises.
    """
    if '[[' not in text:
        return text

    parts: list[str] = []
    pos = 0
    for match in TERM_TOKEN_RE.finditer(text):
        before = text[pos : match.start()]
        parts.append(before)
        value = _placeholder_value(match, get_term)
        if value is None:
            value = match.group(0)
        elif capitalize and _starts_sentence(text[: match.start()]):
            value = capitalize_first(value)
        parts.append(value)
        pos = match.end()
    parts.append(text[pos:])
    return ''.join(parts)


def _lookup_override(plan: Plan, message: str, context: str, language: str) -> str | None:
    """
    Return the plan's own wording for a message, if it has one.

    Reserved for per-plan message overrides (plan phase 7); there are none yet.
    """
    return None


def _render(message: str, plan: Plan, *, capitalize: bool = True) -> str:
    language = translation.get_language() or plan.primary_language
    return render_term_tokens(message, term_lookup(plan, language), capitalize=capitalize)


# The context, if any, comes first, as in Django's `pgettext`, so that `makemessages` can tell it from
# the message (see `content.management.commands.makemessages`).


def term_gettext(message: str, plan: Plan) -> str:
    """
    Translate `message` and fill in the plan's terms.

    The plan is required: there is no "current plan", so code that has no plan to hand cannot use
    a plan's terms by accident.
    """
    return term_pgettext('', message, plan)


def term_pgettext(context: str, message: str, plan: Plan, *, capitalize: bool = True) -> str:
    """Like `term_gettext`, for a message with a context."""
    language = translation.get_language() or plan.primary_language
    override = _lookup_override(plan, message, context, language)
    if override is not None:
        translated = override
    elif context:
        translated = translation.pgettext(context, message)
    else:
        translated = translation.gettext(message)
    return _render(translated, plan, capitalize=capitalize)


def term_ngettext(singular: str, plural: str, number: int, plan: Plan) -> str:
    """Like `term_gettext`, for a message with singular and plural variants chosen by `number`."""
    return term_npgettext('', singular, plural, number, plan)


def term_npgettext(context: str, singular: str, plural: str, number: int, plan: Plan) -> str:
    """Like `term_ngettext`, for a message with a context."""
    if context:
        translated = translation.npgettext(context, singular, plural, number)
    else:
        translated = translation.ngettext(singular, plural, number)
    return _render(translated, plan)


term_gettext_lazy = lazy(term_gettext, str)
term_pgettext_lazy = lazy(term_pgettext, str)
term_ngettext_lazy = lazy(term_ngettext, str)
term_npgettext_lazy = lazy(term_npgettext, str)


# --- Messages without a plan at hand -----------------------------------------------------------
#
# Labels and help texts of models, fields, blocks and admin menus are defined when the code is
# loaded, long before there is a plan. The `admin_term_*` helpers fill in the term when the message
# is shown: in an admin request, the term of the user's active admin plan (the plan the admin
# shows); anywhere else (Celery, management commands, the public API) the default term. This is
# the only place where the term comes from "the current plan" (or one set with `admin_terms_for`);
# code that has a plan passes it to `term_gettext` and friends instead.


_plan_override: ContextVar[Plan | None] = ContextVar('plan_terms_override', default=None)


@contextmanager
def admin_terms_for(plan: Plan) -> Generator[None]:
    """
    Make the `admin_term_*` helpers use `plan`'s term in this block.

    For code that turns such messages into a plan's data outside of that plan's admin, such as
    the notification texts copied into a new plan.
    """
    token = _plan_override.set(plan)
    try:
        yield
    finally:
        _plan_override.reset(token)


def current_admin_plan() -> Plan | None:
    """
    Return the plan given to `admin_terms_for`, or the active admin plan of the request.

    `AdminMiddleware` sets the active admin plan on every request of a staff user, not only on
    admin pages: the admin's own scripts use the REST API, and their labels should match the admin.
    """
    from aplans.context_vars import get_admin_cache_from_context

    plan = _plan_override.get()
    if plan is not None:
        return plan
    cache = get_admin_cache_from_context()
    return cache.plan if cache is not None else None


def admin_term_gettext(message: str, *, capitalize: bool = True) -> str:
    """Translate `message` and fill in the term of the active admin plan, or the default term."""
    return admin_term_pgettext('', message, capitalize=capitalize)


def admin_term_pgettext(context: str, message: str, *, capitalize: bool = True) -> str:
    """Like `admin_term_gettext`, for a message with a context."""
    plan = current_admin_plan()
    if plan is not None:
        return term_pgettext(context, message, plan, capitalize=capitalize)
    translated = translation.pgettext(context, message) if context else translation.gettext(message)
    return render_term_tokens(translated, term_lookup(None), capitalize=capitalize)


def admin_term_ngettext(singular: str, plural: str, number: int) -> str:
    """Like `admin_term_gettext`, for a message with singular and plural variants chosen by `number`."""
    plan = current_admin_plan()
    if plan is not None:
        return term_ngettext(singular, plural, number, plan)
    translated = translation.ngettext(singular, plural, number)
    return render_term_tokens(translated, term_lookup(None))


_admin_term_gettext_lazy = lazy(admin_term_gettext, str)
_admin_term_pgettext_lazy = lazy(admin_term_pgettext, str)


def admin_term_gettext_lazy(message: str, *, capitalize: bool = True) -> StrPromise:
    """Like `admin_term_gettext`, but evaluated each time the message is shown."""
    return cast('StrPromise', _admin_term_gettext_lazy(message, capitalize=capitalize))


def admin_term_pgettext_lazy(context: str, message: str, *, capitalize: bool = True) -> StrPromise:
    """Like `admin_term_pgettext`, but evaluated each time the message is shown."""
    return cast('StrPromise', _admin_term_pgettext_lazy(context, message, capitalize=capitalize))


def render_admin_terms(text: str, *, plan: Plan | None = None, escape: bool = False) -> str:
    """
    Fill in the term placeholders of an already translated `text` (e.g. from a template).

    Uses the terms of `plan`, else of the active admin plan, else the default terms. With `escape`,
    the forms are HTML-escaped, for inserting them into markup.
    """
    if plan is None:
        plan = current_admin_plan()
    language = translation.get_language() or (plan.primary_language if plan is not None else 'en')
    return render_term_tokens(text, term_lookup(plan, language, escape=escape))


# --- Admin support -----------------------------------------------------------------------------

# Sentences in which the term form shows a new term, to judge whether it reads well. Taken from the
# rewritten strings (plan phase 4), plus constructions known to be risky for some terms. Not
# translated: each list is in its own language. A sentence may only use the placeholder of its own
# concept; the page's script fills in every placeholder with the term being edited.
ACTION_PREVIEW_SENTENCES: dict[str, tuple[str, ...]] = {
    'default': ('[[action]]', '[[action:pl]]', '…: [[action]]', '…: [[action:pl]]'),
    'en': (
        '[[action:pl]]',
        'Choose [[action]]',
        '[[action]]: not enough in-progress tasks',
        'Supersede original [[action:pl]]',
        '[[action]] is late',
        'Implement [[action]]',
    ),
    'fi': (
        '[[action:pl]]',
        'Valitse [[action]]',
        'Vapautetut [[action:pl]]: 5',
        'Korvaa alkuperäiset [[action:pl]]',
        '[[action]] on myöhässä',
    ),
    'de': (
        '[[action:pl]]',
        'Auswahl: [[action]]',
        'Aktive [[action:pl]]',
        'Kann alle [[action:pl]] verwalten',
        '5 [[action:pl]] freigegeben.',
    ),
}


# By concept; add a concept's sentences when its strings are rewritten and its term can be edited
PREVIEW_SENTENCES: dict[Concept, dict[str, tuple[str, ...]]] = {
    Concept.ACTION: ACTION_PREVIEW_SENTENCES,
}


def preview_sentences(concept: Concept, language: str) -> tuple[str, ...]:
    return _lookup_by_language(PREVIEW_SENTENCES[concept], language)


def needs_compound_warning(language: str, value: str) -> bool:
    """
    Tell whether a German term of several words has a lower-case word before the last one.

    Such a word is usually an adjective (*strategisches Ziel*), whose ending changes after an
    article or determiner ("alle strategischen Ziele"); the forms we store cannot express that, so
    a compound (*Strategieziel*) is the safer choice (plan decision D3).
    """
    if base_language(language) != 'de':
        return False
    words = value.split()
    return len(words) > 1 and any(word[:1].islower() for word in words[:-1])
