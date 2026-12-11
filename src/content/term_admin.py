"""
The term form in the plan's site settings: each concept's term in each plan language.

Only superusers (Kausal staff) see and change it (plan decision D8). Leaving every form of a
concept empty in a language removes the plan's own term there, so the plan's preset applies again.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from django import forms
from django.conf import settings
from django.db import transaction
from django.utils.safestring import mark_safe
from django.utils.translation import get_language_info, gettext
from wagtail.admin.panels import ObjectList, Panel

from admin_site.forms import WatchAdminModelForm
from content.models import PlanTerm, SiteGeneralContent, validate_form_value
from content.terms import (
    MAX_FORM_LENGTH,
    PRESET_FIELDS,
    PRESETS,
    Concept,
    TermForms,
    base_language,
    form_specs,
    is_audited_language,
    needs_compound_warning,
    normalize_language,
    preset_term,
    preview_sentences,
    render_term_tokens,
)

if TYPE_CHECKING:
    from actions.models.plan import Plan


def term_field_name(concept: Concept, language: str, form: str) -> str:
    return f'term__{concept}__{normalize_language(language)}__{form}'


def plan_languages(plan: Plan) -> list[str]:
    return [plan.primary_language, *(lang for lang in plan.other_languages or [] if lang != plan.primary_language)]


def language_name(language: str) -> str:
    """Return the name of a language: ours from the settings (which has 'German (Switzerland)'), else Django's."""
    names = {normalize_language(code): name for code, name in settings.LANGUAGES}
    if normalize_language(language) in names:
        return str(names[normalize_language(language)])
    try:
        return str(get_language_info(normalize_language(language))['name_translated'])
    except KeyError:
        return language


def compound_warning() -> str:
    return gettext(
        '"%(value)s" has a lower-case word before the last word. Its ending may have to change '
        'after an article ("alle …"), which a stored form cannot do. Prefer a compound noun.'
    )


def _without_line_breaks(value: str) -> str:
    return value.replace('\r', '').replace('\n', '')


class SiteGeneralContentForm(WatchAdminModelForm[SiteGeneralContent]):
    """The site settings form, with the term fields added for superusers."""

    term_fields_shown: bool

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        user = getattr(self, 'for_user', None)
        self.term_fields_shown = bool(self.plan is not None and user is not None and user.is_superuser)
        if not self.term_fields_shown:
            return
        assert self.plan is not None
        existing = {(row.concept, normalize_language(row.language)): row for row in self.plan.terms.all()}
        for language in plan_languages(self.plan):
            for concept in Concept:
                row = existing.get((str(concept), normalize_language(language)))
                for spec in form_specs(language).values():
                    self.fields[term_field_name(concept, language, spec.name)] = forms.CharField(
                        label=f'{concept.label} ({spec.label}, {language})',
                        required=False,
                        # Not stripped and without a max_length validator: `_clean_term` checks a
                        # form, and only if the term changed (see `term_changed`)
                        strip=False,
                        widget=forms.TextInput(attrs={'maxlength': MAX_FORM_LENGTH}),
                        initial=row.forms.get(spec.name, '') if row is not None else '',
                        # Post back the value the page showed, so that saving touches only the
                        # terms the user changed (see `save_terms`)
                        show_hidden_initial=True,
                    )

    def entered_forms(self, concept: Concept, language: str) -> dict[str, str]:
        """Return the forms entered for a concept and language (bound data, else the stored ones)."""
        result = {}
        for name in form_specs(language):
            bound = self[term_field_name(concept, language, name)]
            value = bound.value() or ''
            result[name] = value.strip() if isinstance(value, str) else ''
        return result

    def clean(self):
        cleaned_data = super().clean()
        if not self.term_fields_shown:
            return cleaned_data
        assert self.plan is not None
        stored = {(row.concept, normalize_language(row.language)): row for row in PlanTerm.objects.filter(plan=self.plan)}
        for language in plan_languages(self.plan):
            for concept in Concept:
                if not self.term_changed(concept, language):
                    continue
                if self.changed_since_shown(concept, language, stored.get((str(concept), normalize_language(language)))):
                    field_name = term_field_name(concept, language, next(iter(form_specs(language))))
                    self.add_error(
                        field_name,
                        gettext('Someone else has changed this term since you opened the page. Reload the page to see it.'),
                    )
                    continue
                self._clean_term(concept, language)
        return cleaned_data

    def changed_since_shown(self, concept: Concept, language: str, row: PlanTerm | None) -> bool:
        """Tell whether the stored term differs from the one the page showed (its hidden initial values)."""
        stored = row.forms if row is not None else {}
        for name in form_specs(language):
            bound = self[term_field_name(concept, language, name)]
            shown = bound.field.widget.value_from_datadict(self.data, self.files, bound.html_initial_name) or ''
            if shown != (stored.get(name) or ''):
                return True
        return False

    def term_changed(self, concept: Concept, language: str) -> bool:
        """
        Tell whether a form of the term was changed on this page.

        Unchanged terms are neither validated nor saved: a stored term the form would not accept
        (one with only a singular, say) must not block an unrelated edit, and someone else may
        have changed the term since the page was shown.
        """
        return any(self._form_changed(term_field_name(concept, language, name)) for name in form_specs(language))

    def _form_changed(self, field_name: str) -> bool:
        if field_name not in self.changed_data:
            return False
        # A browser drops line breaks from a text input's value, though not from the hidden input
        # with the initial value; a stored form with one (written some other way) is not an edit
        bound = self[field_name]
        initial = bound.field.widget.value_from_datadict(self.data, self.files, bound.html_initial_name) or ''
        submitted = bound.data or ''
        return _without_line_breaks(submitted) != _without_line_breaks(initial)

    def _submitted(self, concept: Concept, language: str, name: str) -> str:
        """
        Return a form as submitted, without the spaces around it.

        Only spaces: a line break or other control character must reach `validate_form_value`,
        rather than make a form that consists of it look empty.
        """
        return (self.cleaned_data.get(term_field_name(concept, language, name)) or '').strip(' ')

    def _clean_term(self, concept: Concept, language: str) -> None:
        names = list(form_specs(language))
        values = {name: self._submitted(concept, language, name) for name in names}
        if not any(values.values()):
            return
        for name, value in values.items():
            field_name = term_field_name(concept, language, name)
            if not value:
                self.add_error(field_name, gettext('Enter every form, or leave them all empty to use the preset.'))
                continue
            for error in validate_form_value(value):
                self.add_error(field_name, error)

    def save(self, commit=True):
        instance = super().save(commit=commit)
        if commit and self.term_fields_shown:
            self.save_terms()
        return instance

    @transaction.atomic
    def save_terms(self) -> None:
        assert self.plan is not None
        existing = {(row.concept, normalize_language(row.language)): row for row in PlanTerm.objects.filter(plan=self.plan)}
        for language in plan_languages(self.plan):
            for concept in Concept:
                if not self.term_changed(concept, language):
                    continue
                row = existing.get((str(concept), normalize_language(language)))
                values = {name: self._submitted(concept, language, name) for name in form_specs(language)}
                if not any(values.values()):
                    if row is not None:
                        row.delete()
                    continue
                if row is None:
                    row = PlanTerm(plan=self.plan, concept=str(concept), language=language)
                elif row.forms == values:
                    continue
                row.forms = values
                row.review_status = PlanTerm.ReviewStatus.REVIEWED
                row.full_clean()
                row.save()
        self.plan.clear_term_cache()


@dataclass
class TermRow:
    concept: Concept
    fields: list[forms.BoundField]
    previews: list[dict[str, str]]
    fallback_label: str
    warnings: list[str] = field(default_factory=list)


@dataclass
class LanguageBlock:
    language: str
    name: str
    audited: bool
    form_labels: list[str]
    rows: list[TermRow]


def _base_language_code(plan: Plan, language: str) -> str | None:
    """Return the plan language a regional variant falls back to ('de' for 'de-CH'), if any."""
    base = base_language(language)
    if base == normalize_language(language):
        return None
    return next((code for code in plan_languages(plan) if normalize_language(code) == base), None)


def _stored_base_forms(plan: Plan, concept: Concept, language: str) -> dict[str, str]:
    """Return the stored term of the base language of a regional variant ({} if none)."""
    base = base_language(language)
    if base == normalize_language(language):
        return {}
    row = next(
        (row for row in plan.terms.all() if row.concept == concept and normalize_language(row.language) == base),
        None,
    )
    return dict(row.forms) if row is not None else {}


def _fallback_term(form: SiteGeneralContentForm, plan: Plan, concept: Concept, language: str) -> tuple[TermForms, str]:
    """
    Return the term that applies in `language` while it has no term of its own, and a label for it.

    That is the base language's custom term ('de' for 'de-CH'), as entered on this page if the
    base language is one of the plan's, otherwise as stored; failing that, the plan's preset. The
    same order as `Plan.get_term()`. The page's script recomputes it as the fields change.
    """
    base_code = _base_language_code(plan, language)
    if base_code is not None:
        base_forms = form.entered_forms(concept, base_code)
    else:
        base_forms = _stored_base_forms(plan, concept, language)
    if any(base_forms.values()):
        term = TermForms(concept=concept, language=normalize_language(language), forms=base_forms, is_custom=True)
        label = gettext('Term for %(language)s: %(forms)s') % {
            'language': base_code or base_language(language),
            'forms': ' / '.join(term.all_forms().values()),
        }
        return term, label
    preset = preset_term(concept, _selected_preset(form, concept), language)
    return preset, gettext('Preset: %(preset)s') % {'preset': ' / '.join(preset.all_forms().values())}


def _selected_preset(form: SiteGeneralContentForm, concept: Concept) -> str:
    """Return the preset selected on the page (the stored one if the page has no valid choice)."""
    field_name = PRESET_FIELDS[concept]
    if field_name in form.fields:
        value = form[field_name].value()
        if value in PRESETS[concept]:
            return value
    return getattr(form.instance, field_name)


def _script_data(form: SiteGeneralContentForm, plan: Plan) -> dict[str, Any]:
    """Return what the page's script needs to recompute previews and fallbacks as fields change."""
    languages = plan_languages(plan)
    return {
        'rows': [
            {
                'concept': str(concept),
                'language': language,
                'base': _base_language_code(plan, language),
                'storedBase': _stored_base_forms(plan, concept, language),
            }
            for language in languages
            for concept in Concept
        ],
        'presets': {
            language: {
                str(concept): {preset: preset_term(concept, preset, language).all_forms() for preset in PRESETS[concept]}
                for concept in Concept
            }
            for language in languages
        },
        'presetFields': {str(concept): field_name for concept, field_name in PRESET_FIELDS.items()},
        'labels': {
            'term': gettext('Term for %(language)s: %(forms)s'),
            'preset': gettext('Preset: %(preset)s'),
            'compound': compound_warning(),
        },
    }


class PlanTermsPanel(Panel):
    """One block per plan language with the term of each concept, a preview and warnings."""

    class BoundPanel(Panel.BoundPanel[Any, Any, Any]):
        template_name = 'content/plan_terms_panel.html'

        def is_shown(self) -> bool:
            return bool(getattr(self.form, 'term_fields_shown', False)) and super().is_shown()

        def get_context_data(self, parent_context=None):
            ctx = super().get_context_data(parent_context) or {}
            form: SiteGeneralContentForm = self.form
            assert form.plan is not None
            ctx['languages'] = [self._language_block(form, form.plan, language) for language in plan_languages(form.plan)]
            ctx['script_data'] = _script_data(form, form.plan)
            return ctx

        def _language_block(self, form: SiteGeneralContentForm, plan: Plan, language: str) -> LanguageBlock:
            rows = []
            for concept in Concept:
                entered = form.entered_forms(concept, language)
                fallback, fallback_label = _fallback_term(form, plan, concept, language)
                if any(entered.values()):
                    term = TermForms(concept=concept, language=normalize_language(language), forms=entered, is_custom=True)
                else:
                    term = fallback
                previews = [
                    {'template': sentence, 'text': render_term_tokens(sentence, term)} for sentence in preview_sentences(language)
                ]
                warnings = [
                    compound_warning() % {'value': value}
                    for value in entered.values()
                    if value and needs_compound_warning(language, value)
                ]
                fields = [form[term_field_name(concept, language, name)] for name in form_specs(language)]
                rows.append(
                    TermRow(concept=concept, fields=fields, previews=previews, fallback_label=fallback_label, warnings=warnings)
                )
            return LanguageBlock(
                language=language,
                name=language_name(language),
                audited=is_audited_language(language),
                form_labels=[str(spec.label) for spec in form_specs(language).values()],
                rows=rows,
            )


class SiteSettingsObjectList(ObjectList):
    """
    The Site settings edit handler, leaving the term fields to `PlanTermsPanel`.

    Wagtail renders every form field that no panel claims after the panels, and a panel can only
    claim model fields. The term fields would be rendered a second time, and the browser would
    submit the second copy's unchanged value, losing the edit made in the panel.
    """

    class BoundPanel(ObjectList.BoundPanel):
        def render_missing_fields(self):
            rendered_fields = self.panel.get_form_options().get('fields', [])
            return mark_safe(  # noqa: S308 - bound fields render escaped HTML
                ''.join(
                    str(self.form[name])
                    for name in self.form.fields
                    if name not in rendered_fields and not name.startswith('term__')
                )
            )
