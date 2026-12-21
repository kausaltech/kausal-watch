from __future__ import annotations

from typing import Any, cast

from django.urls import reverse

import pytest

from actions.tests.factories import PlanFactory
from content.models import PlanTerm, SiteGeneralContent
from content.term_admin import SiteGeneralContentForm, term_field_name
from content.terms import Concept
from people.tests.factories import PersonFactory
from users.tests.factories import UserFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def plan():
    return PlanFactory.create(primary_language='de', other_languages=['fi'])


def _form_class() -> type[SiteGeneralContentForm]:
    viewset: Any = SiteGeneralContent.snippet_viewset  # type: ignore[attr-defined]
    return viewset.get_form_class(for_update=True)


def _form(plan, user, changes: dict[str, str] | None = None) -> SiteGeneralContentForm:
    """Return the form bound to the current values, with `changes` applied."""
    form_class = _form_class()
    sgc = plan.general_content
    unbound = form_class(instance=sgc, plan=plan, for_user=user)
    data = {}
    for name in unbound.fields:
        value = unbound[name].value()
        if value not in (None, ''):  # an empty rich text value is not valid Draftail input
            data[name] = value
        if unbound.fields[name].show_hidden_initial:  # as the browser posts it back
            data[unbound[name].html_initial_name] = unbound[name].initial or ''
    data.update(changes or {})
    return form_class(data, instance=sgc, plan=plan, for_user=user)


def _field(concept: Concept, language: str, form: str) -> str:
    return term_field_name(concept, language, form)


def test_term_fields_are_only_for_superusers(plan, superuser):
    plan_admin = PersonFactory.create(general_admin_plans=[plan]).user
    assert not _form_class()(instance=plan.general_content, plan=plan, for_user=plan_admin).term_fields_shown
    form = _form_class()(instance=plan.general_content, plan=plan, for_user=superuser)
    assert form.term_fields_shown
    assert _field(Concept.ACTION, 'fi', 'pl') in form.fields


def test_only_concepts_with_rewritten_strings_are_offered(plan, superuser):
    # A stored term of a concept the form does not offer survives saving the form
    PlanTerm.objects.create(plan=plan, concept=Concept.INDICATOR, language='fi', forms={'sg': 'KPI', 'pl': 'KPI:t'})
    form = _form(plan, superuser, {_field(Concept.ACTION, 'de', 'sg'): 'Projekt', _field(Concept.ACTION, 'de', 'pl'): 'Projekte'})
    for concept in (Concept.ACTION_TASK, Concept.INDICATOR, Concept.ORGANIZATION):
        assert _field(concept, 'fi', 'sg') not in form.fields
    assert form.is_valid(), form.errors
    form.save()
    assert set(PlanTerm.objects.filter(plan=plan).values_list('concept', 'language')) == {('action', 'de'), ('indicator', 'fi')}
    assert PlanTerm.objects.get(plan=plan, concept='indicator').forms == {'sg': 'KPI', 'pl': 'KPI:t'}
    plan.refresh_from_db()
    assert plan.get_term(Concept.INDICATOR, 'fi').plural == 'KPI:t'


def test_saving_creates_updates_and_deletes_terms(plan, superuser):
    form = _form(
        plan,
        superuser,
        {
            _field(Concept.ACTION, 'de', 'sg'): 'Projekt',
            _field(Concept.ACTION, 'de', 'pl'): 'Projekte',
            _field(Concept.ACTION, 'fi', 'sg'): 'hanke',
            _field(Concept.ACTION, 'fi', 'pl'): 'hankkeet',
        },
    )
    assert form.is_valid(), form.errors
    form.save()
    rows = {(row.concept, row.language): row.forms for row in PlanTerm.objects.filter(plan=plan)}
    assert rows == {('action', 'de'): {'sg': 'Projekt', 'pl': 'Projekte'}, ('action', 'fi'): {'sg': 'hanke', 'pl': 'hankkeet'}}
    assert plan.get_term(Concept.ACTION, 'de').plural == 'Projekte'

    # The stored values come back as initial values; emptying a concept removes its term
    unbound = _form_class()(instance=plan.general_content, plan=plan, for_user=superuser)
    assert unbound[_field(Concept.ACTION, 'de', 'sg')].value() == 'Projekt'
    form = _form(plan, superuser, {_field(Concept.ACTION, 'fi', 'sg'): '', _field(Concept.ACTION, 'fi', 'pl'): ''})
    assert form.is_valid(), form.errors
    form.save()
    assert set(PlanTerm.objects.filter(plan=plan).values_list('concept', 'language')) == {('action', 'de')}


def test_partial_and_invalid_terms_are_rejected(plan, superuser):
    form = _form(
        plan,
        superuser,
        {
            _field(Concept.ACTION, 'de', 'sg'): 'Projekt',
            _field(Concept.ACTION, 'fi', 'sg'): 'han%ke',
            _field(Concept.ACTION, 'fi', 'pl'): 'hankkeet',
        },
    )
    assert not form.is_valid()
    assert _field(Concept.ACTION, 'de', 'pl') in form.errors
    assert _field(Concept.ACTION, 'fi', 'sg') in form.errors
    assert not PlanTerm.objects.filter(plan=plan).exists()


def test_superuser_edit_page_shows_the_terms_panel(client, plan, superuser):
    client.force_login(superuser)
    superuser.selected_admin_plan = plan
    superuser.save()
    PlanTerm.objects.create(
        plan=plan, concept='action', language='de', forms={'sg': 'strategisches Ziel', 'pl': 'strategische Ziele'}
    )
    url = reverse('wagtailsnippets_content_sitegeneralcontent:edit', args=[plan.general_content.pk])
    response = client.get(url)
    assert response.status_code == 200
    html = response.content.decode()
    assert 'data-plan-terms' in html
    # Once each: a second copy after the panel would be submitted instead of the one edited
    assert html.count('name="term__action__de__sg"') == 1
    assert html.count('name="initial-term__action__de__sg"') == 1  # what the page showed, for save_terms
    assert 'Strategische Ziele' in html  # preview of a sentence that starts with the plural
    # The warning for an adjective + noun term (D3), in whichever admin language is active
    assert 'compound noun' in html or 'zusammengesetztes Substantiv' in html


def test_plan_admin_edit_page_has_no_terms_panel(client, plan):
    user = UserFactory.create()
    PersonFactory.create(user=user, general_admin_plans=[plan])
    client.force_login(user)
    url = reverse('wagtailsnippets_content_sitegeneralcontent:edit', args=[plan.general_content.pk])
    response = client.get(url)
    assert response.status_code == 200
    assert 'data-plan-terms' not in response.content.decode()


def test_stale_form_keeps_terms_it_did_not_change(plan, superuser):
    """A form opened before another superuser added a term must not delete that term on save."""
    stale_data = {**_form(plan, superuser).data, 'site_title': 'New title'}
    PlanTerm.objects.create(plan=plan, concept='action', language='de', forms={'sg': 'Projekt', 'pl': 'Projekte'})
    form = _form_class()(stale_data, instance=plan.general_content, plan=plan, for_user=superuser)
    assert form.is_valid(), form.errors
    form.save()
    assert PlanTerm.objects.filter(plan=plan, concept='action', language='de').exists()


def test_regional_variant_previews_the_base_language_term(plan, superuser):
    from content.term_admin import PlanTermsPanel

    plan.other_languages = ['de-CH']
    plan.save()
    PlanTerm.objects.create(plan=plan, concept='action', language='de', forms={'sg': 'Projekt', 'pl': 'Projekte'})
    form = _form_class()(instance=plan.general_content, plan=plan, for_user=superuser)
    panel = PlanTermsPanel().bind_to_model(SiteGeneralContent)
    bound = panel.get_bound_panel(instance=plan.general_content, form=form, request=None)
    blocks = {block.language: block for block in bound.get_context_data()['languages']}
    action_row = blocks['de-CH'].rows[0]
    assert 'Projekt / Projekte' in action_row.fallback_label
    assert any('Projekte' in preview['text'] for preview in action_row.previews)
    data = bound.get_context_data()['script_data']
    assert {'concept': 'action', 'language': 'de-CH', 'base': 'de'} in data['rows']
    assert data['presets']['de-CH']['action']['strategy'] == {'sg': 'Strategie', 'pl': 'Strategien'}
    assert data['presetFields']['action'] == 'action_term'


def test_preview_uses_the_preset_selected_on_the_page(plan, superuser):
    from content.term_admin import PlanTermsPanel

    data = {**_form(plan, superuser).data, 'action_term': 'strategy'}
    form = _form_class()(data, instance=plan.general_content, plan=plan, for_user=superuser)
    panel = PlanTermsPanel().bind_to_model(SiteGeneralContent)
    bound = panel.get_bound_panel(instance=plan.general_content, form=form, request=None)
    blocks = {block.language: block for block in bound.get_context_data()['languages']}
    action_row = blocks[plan.primary_language].rows[0]
    assert 'Preset:' in action_row.fallback_label or 'Vorlage' in action_row.fallback_label
    assert any('trateg' in preview['text'] for preview in action_row.previews)


def test_unchanged_singular_only_term_does_not_block_other_edits(plan, superuser):
    """A stored term without a plural (it falls back to the singular) must not block saving the page."""
    PlanTerm.objects.create(plan=plan, concept='action', language=plan.primary_language, forms={'sg': 'Projekt'})
    data = {**_form(plan, superuser).data, 'site_title': 'New title'}
    form = _form_class()(data, instance=plan.general_content, plan=plan, for_user=superuser)
    assert form.is_valid(), form.errors
    form.save()
    assert PlanTerm.objects.get(plan=plan, concept='action').forms == {'sg': 'Projekt'}


def test_unchanged_overlong_term_does_not_block_other_edits(plan, superuser):
    PlanTerm.objects.create(plan=plan, concept='action', language='de', forms={'sg': 'x' * 61, 'pl': 'y' * 61})
    form = _form(plan, superuser, {'site_title': 'New title'})
    assert form.is_valid(), form.errors


def test_forms_of_only_line_breaks_are_refused_not_taken_for_empty(plan, superuser):
    PlanTerm.objects.create(plan=plan, concept='action', language='de', forms={'sg': 'Projekt', 'pl': 'Projekte'})
    form = _form(plan, superuser, {_field(Concept.ACTION, 'de', 'sg'): '\n', _field(Concept.ACTION, 'de', 'pl'): '\r\n'})
    assert not form.is_valid()
    assert PlanTerm.objects.filter(plan=plan, concept='action').exists()


def test_spaces_around_a_form_are_dropped(plan, superuser):
    form = _form(
        plan, superuser, {_field(Concept.ACTION, 'de', 'sg'): ' Projekt ', _field(Concept.ACTION, 'de', 'pl'): 'Projekte'}
    )
    assert form.is_valid(), form.errors
    form.save()
    assert PlanTerm.objects.get(plan=plan, concept='action').forms == {'sg': 'Projekt', 'pl': 'Projekte'}


def test_language_names_come_from_settings_for_languages_django_does_not_know():
    from content.term_admin import language_name

    assert language_name('mww') != 'mww'
    assert language_name('so') != 'so'


def test_stored_line_break_dropped_by_the_browser_is_not_an_edit(plan, superuser):
    forms = {'sg': 'Work\npackage', 'pl': 'Work\npackages'}
    PlanTerm.objects.create(plan=plan, concept='action', language='de', forms=forms)
    # The browser posts the text inputs' values without the line breaks, the hidden initial ones as they are
    changes = {_field(Concept.ACTION, 'de', name): value.replace('\n', '') for name, value in forms.items()}
    form = _form(plan, superuser, {**changes, 'site_title': 'New title'})
    assert form.is_valid(), form.errors
    form.save()
    assert PlanTerm.objects.get(plan=plan, concept='action').forms == forms


def test_regional_language_names():
    from content.term_admin import language_name

    assert language_name('de-CH') != language_name('de')


def test_a_term_changed_since_the_page_was_shown_is_refused(plan, superuser):
    PlanTerm.objects.create(plan=plan, concept='action', language='de', forms={'sg': 'Projekt', 'pl': 'Projekte'})
    first = _form(plan, superuser, {_field(Concept.ACTION, 'de', 'sg'): '', _field(Concept.ACTION, 'de', 'pl'): ''})
    second = _form(plan, superuser, {_field(Concept.ACTION, 'de', 'sg'): 'Vorhaben'})
    assert first.is_valid(), first.errors
    first.save()  # Back to the preset
    assert not second.is_valid()
    assert _field(Concept.ACTION, 'de', 'sg') in second.errors
    assert not PlanTerm.objects.filter(plan=plan, concept='action').exists()


def test_editing_a_term_on_the_page_saves_it(client, plan, superuser):
    """Submit the edit page's form as a browser would, with one term changed."""
    import lxml.html

    superuser.selected_admin_plan = plan
    superuser.save()
    client.force_login(superuser)
    PlanTerm.objects.create(plan=plan, concept='action', language='de', forms={'sg': 'Projekt', 'pl': 'Projekte'})
    url = reverse('wagtailsnippets_content_sitegeneralcontent:edit', args=[plan.general_content.pk])
    page = cast('lxml.html.HtmlElement', lxml.html.fromstring(client.get(url).content))
    form = next(f for f in page.forms if f.get('action') == url or f.find('.//*[@data-plan-terms]') is not None)
    # The last of several fields with the same name wins, as in Django
    data: dict[str, Any] = dict(form.form_values())
    data[_field(Concept.ACTION, 'de', 'pl')] = 'Projektliste'
    response = client.post(url, data)
    assert response.status_code in (200, 302)
    assert PlanTerm.objects.get(plan=plan, concept='action').forms == {'sg': 'Projekt', 'pl': 'Projektliste'}
