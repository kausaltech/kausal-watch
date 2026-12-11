"""
Plan terminology: the words a plan uses for "action", "task", "indicator" and "organization".

A plan's term for a concept is a set of named forms (and, later, attributes) per language. Messages
refer to a form with a placeholder: `[[T]]` is the singular (nominative), `[[T:pl]]` the plural.
Which concept `T` stands for is given by the code that renders the message (`concept=...`).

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
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

from django.utils import translation
from django.utils.functional import lazy
from django.utils.translation import gettext_lazy as _, pgettext_lazy

import sentry_sdk

if TYPE_CHECKING:
    from collections.abc import Mapping

    from django_stubs_ext import StrOrPromise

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


# --- Rendering ---------------------------------------------------------------------------------

TERM_TOKEN_RE = re.compile(r'\[\[T(?::([a-z.]+))?\]\]')
# What may come right before a placeholder that starts a sentence: nothing but whitespace and
# markup since the start of the message, the last line break, or sentence-ending punctuation.
_SENTENCE_START_RE = re.compile(r'(?:^|\n|[.!?]\s)(?:\s|<[^>]*>)*$')


def _starts_sentence(text_before: str) -> bool:
    return _SENTENCE_START_RE.search(text_before) is not None


def capitalize_first(value: str) -> str:
    """Upper-case the first character and leave the rest as entered ('KPI', 'hiilineutraali tavoite')."""
    return value[:1].upper() + value[1:]


def render_term_tokens(text: str, term: TermForms) -> str:
    """Replace the term placeholders in `text` with the forms of `term`."""
    if '[[' not in text:
        return text

    parts: list[str] = []
    pos = 0
    for match in TERM_TOKEN_RE.finditer(text):
        before = text[pos : match.start()]
        parts.append(before)
        value = term.get(match.group(1) or DEFAULT_FORM)
        if _starts_sentence(text[: match.start()]):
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


def _render(message: str, plan: Plan, concept: Concept | str) -> str:
    language = translation.get_language() or plan.primary_language
    return render_term_tokens(message, plan.get_term(Concept(concept), language))


# The context, if any, comes first and the concept is keyword-only, as in Django's `pgettext`, so
# that `makemessages` can tell the message and its context from the other arguments (see
# `content.management.commands.makemessages`).


def term_gettext(message: str, plan: Plan, *, concept: Concept | str = Concept.ACTION) -> str:
    """
    Translate `message` and fill in the plan's term for `concept`.

    The plan is required: there is no "current plan", so code that has no plan to hand cannot use
    a plan's term by accident.
    """
    return term_pgettext('', message, plan, concept=concept)


def term_pgettext(context: str, message: str, plan: Plan, *, concept: Concept | str = Concept.ACTION) -> str:
    """Like `term_gettext`, for a message with a context."""
    language = translation.get_language() or plan.primary_language
    override = _lookup_override(plan, message, context, language)
    if override is not None:
        translated = override
    elif context:
        translated = translation.pgettext(context, message)
    else:
        translated = translation.gettext(message)
    return _render(translated, plan, concept)


def term_ngettext(singular: str, plural: str, number: int, plan: Plan, *, concept: Concept | str = Concept.ACTION) -> str:
    """Like `term_gettext`, for a message with singular and plural variants chosen by `number`."""
    return term_npgettext('', singular, plural, number, plan, concept=concept)


def term_npgettext(
    context: str, singular: str, plural: str, number: int, plan: Plan, *, concept: Concept | str = Concept.ACTION
) -> str:
    """Like `term_ngettext`, for a message with a context."""
    if context:
        translated = translation.npgettext(context, singular, plural, number)
    else:
        translated = translation.ngettext(singular, plural, number)
    return _render(translated, plan, concept)


term_gettext_lazy = lazy(term_gettext, str)
term_pgettext_lazy = lazy(term_pgettext, str)
term_ngettext_lazy = lazy(term_ngettext, str)
term_npgettext_lazy = lazy(term_npgettext, str)


# --- Admin support -----------------------------------------------------------------------------

# Sentences in which the term form shows a new term, to judge whether it reads well. Taken from the
# rewritten strings (plan phase 4), plus constructions known to be risky for some terms. Not
# translated: each list is in its own language.
PREVIEW_SENTENCES: dict[str, tuple[str, ...]] = {
    'default': ('[[T]]', '[[T:pl]]', '…: [[T]]', '…: [[T:pl]]'),
    'en': (
        '[[T:pl]]',
        'Choose [[T]]',
        '[[T]]: not enough in-progress tasks',
        'Supersede original [[T:pl]]',
        '[[T]] is late',
        'Implement [[T]]',
    ),
    'fi': (
        '[[T:pl]]',
        'Valitse [[T]]',
        'Vapautetut [[T:pl]]: 5',
        'Korvaa alkuperäiset [[T:pl]]',
        '[[T]] on myöhässä',
    ),
    'de': (
        '[[T:pl]]',
        'Auswahl: [[T]]',
        'Aktive [[T:pl]]',
        'Kann alle [[T:pl]] verwalten',
        '5 [[T:pl]] freigegeben.',
    ),
}


def preview_sentences(language: str) -> tuple[str, ...]:
    return _lookup_by_language(PREVIEW_SENTENCES, language)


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
