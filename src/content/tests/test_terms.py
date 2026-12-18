from __future__ import annotations

from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.utils import translation

import pytest

from actions.models import Plan
from actions.tests.factories import PlanFactory
from content.models import PlanTerm, SiteGeneralContent
from content.terms import (
    Concept,
    TermForms,
    default_term,
    needs_compound_warning,
    preset_term,
    render_term_tokens,
    term_gettext,
    term_ngettext,
    term_pgettext,
)
from notifications.mjml import make_jinja_environment

pytestmark = pytest.mark.django_db


def _term(sg: str = 'hanke', pl: str | None = 'hankkeet', language='fi', concept=Concept.ACTION) -> TermForms:
    return TermForms(concept=concept, language=language, forms={'sg': sg, 'pl': pl} if pl else {'sg': sg})


def _plan(primary_language='fi', other_languages=None, action_term='action'):
    plan = PlanFactory.create(primary_language=primary_language, other_languages=other_languages or [])
    SiteGeneralContent.objects.filter(plan=plan).update(action_term=action_term)
    plan.refresh_from_db()
    return plan


class TestRenderTermTokens:
    @pytest.mark.parametrize(
        ('text', 'expected'),
        [
            ('Valitse [[T]]', 'Valitse hanke'),
            ('Vapautetut [[T:pl]]: 5', 'Vapautetut hankkeet: 5'),
            ('[[T:pl]]', 'Hankkeet'),
            ('  [[T]] on myöhässä', '  Hanke on myöhässä'),
            ('Valmis. [[T]] on myöhässä', 'Valmis. Hanke on myöhässä'),
            ('Ensimmäinen rivi,\n[[T]]', 'Ensimmäinen rivi,\nHanke'),
            ('<strong>[[T]]</strong>: 3', '<strong>Hanke</strong>: 3'),
            ('Luokittelu: [[T:pl]] ja mittarit', 'Luokittelu: hankkeet ja mittarit'),
            ('Ei paikkamerkkiä', 'Ei paikkamerkkiä'),
            # A quoted placeholder names a label or page title
            ('Oletuksen voi asettaa sivulla "[[T:pl]]".', 'Oletuksen voi asettaa sivulla "Hankkeet".'),
            ("Sivu '[[T:pl]]'", "Sivu 'Hankkeet'"),
            ("Hankkeen '%(action)s' [[T]]", "Hankkeen '%(action)s' hanke"),
            ('Merkit [[X]] ja [[T:pl', 'Merkit [[X]] ja [[T:pl'),
        ],
    )
    def test_renders_forms_and_capitalizes_only_at_sentence_start(self, text, expected):
        assert render_term_tokens(text, _term()) == expected

    def test_capitalizes_only_the_first_character(self):
        term = _term(sg='eKPI', pl='eKPI:t')
        assert render_term_tokens('[[T]] ja [[T:pl]]', term) == 'EKPI ja eKPI:t'

    def test_missing_plural_falls_back_to_singular(self):
        assert render_term_tokens('Kaikki [[T:pl]]', _term(sg='KPI', pl=None)) == 'Kaikki KPI'

    def test_unknown_form_renders_singular_and_reports(self):
        with patch('content.terms.sentry_sdk.capture_message') as capture:
            assert render_term_tokens('Tillbaka till [[T:def.pl]]', _term(language='sv')) == 'Tillbaka till hanke'
        capture.assert_called_once()

    def test_percent_and_braces_in_the_message_survive(self):
        rendered = render_term_tokens('%(count)d [[T:pl]] {name}', _term(language='de', sg='Projekt', pl='Projekte'))
        assert rendered % {'count': 3} == '3 Projekte {name}'


class TestPlanGetTerm:
    def test_preset_is_used_without_own_term(self):
        plan = _plan(action_term='strategy')
        term = plan.get_term(Concept.ACTION, 'fi')
        assert (term.singular, term.plural, term.is_custom) == ('strategia', 'strategiat', False)

    def test_preset_follows_the_requested_language(self):
        plan = _plan(action_term='strategy')
        assert plan.get_term(Concept.ACTION, 'de').plural == 'Strategien'
        assert plan.get_term(Concept.ACTION, 'en').plural == 'strategies'

    def test_default_language_is_the_active_one(self):
        plan = _plan()
        with translation.override('fi'):
            assert plan.get_term(Concept.ACTION_TASK).plural == 'tehtävät'

    def test_own_term_wins_over_preset(self):
        plan = _plan(action_term='strategy')
        PlanTerm.objects.create(plan=plan, concept='action', language='fi', forms={'sg': 'hanke', 'pl': 'hankkeet'})
        plan.clear_term_cache()
        term = plan.get_term(Concept.ACTION, 'fi')
        assert (term.singular, term.plural, term.is_custom) == ('hanke', 'hankkeet', True)
        # Other languages and concepts keep their presets
        assert plan.get_term(Concept.ACTION, 'en').singular == 'strategy'
        assert plan.get_term(Concept.INDICATOR, 'fi').singular == 'mittari'

    def test_regional_variant_uses_base_language_term(self):
        plan = _plan(primary_language='de', other_languages=['de-CH'])
        PlanTerm.objects.create(plan=plan, concept='action', language='de', forms={'sg': 'Projekt', 'pl': 'Projekte'})
        assert plan.get_term(Concept.ACTION, 'de-CH').plural == 'Projekte'

    def test_variant_term_wins_over_base_language_term(self):
        plan = _plan(primary_language='de', other_languages=['de-CH'])
        PlanTerm.objects.create(plan=plan, concept='action', language='de', forms={'sg': 'Projekt', 'pl': 'Projekte'})
        PlanTerm.objects.create(plan=plan, concept='action', language='de-CH', forms={'sg': 'Vorhaben', 'pl': 'Vorhaben'})
        assert plan.get_term(Concept.ACTION, 'de-ch').singular == 'Vorhaben'

    def test_unknown_preset_falls_back_to_default(self):
        plan = _plan(action_term='no_such_preset')
        with patch('content.terms.sentry_sdk.capture_message') as capture:
            assert plan.get_term(Concept.ACTION, 'en').singular == 'action'
        capture.assert_called_once()

    def test_language_without_our_catalog_keeps_its_old_wording(self):
        # Wagtail translates the old capitalised labels ("Tasks" is a workflow term) into French;
        # our catalogs have no French, so the preset falls back to those.
        assert preset_term(Concept.ACTION_TASK, 'task', 'fr').plural == 'tâches'

    def test_default_term(self):
        assert default_term(Concept.ORGANIZATION, 'fi').plural == 'organisaatiot'


# Passed as variables, so that `makemessages` does not put these test messages in the catalogs
CHOOSE = 'Choose [[T]]'
OF_THE_PLAN = '[[T:pl]] of the plan'
ONE = 'One [[T]]'
MANY = '%(n)d [[T:pl]]'
PRESET_CONTEXT = 'term action sg'
PRESET = 'action'


class TestTermGettext:
    def test_fills_in_the_plans_term(self):
        plan = _plan(action_term='strategy')
        with translation.override('en'):
            assert term_gettext(CHOOSE, plan) == 'Choose strategy'
            assert term_gettext(OF_THE_PLAN, plan, concept=Concept.ACTION_TASK) == 'Tasks of the plan'

    def test_ngettext(self):
        plan = _plan(other_languages=['en'])
        PlanTerm.objects.create(plan=plan, concept='action', language='en', forms={'sg': 'project', 'pl': 'projects'})
        with translation.override('en'):
            assert term_ngettext(ONE, MANY, 2, plan) % {'n': 2} == '2 projects'

    def test_pgettext_looks_the_message_up_in_its_context(self):
        plan = _plan()
        with translation.override('fi'):
            assert term_pgettext(PRESET_CONTEXT, PRESET, plan) == 'toimenpide'


class TestPlanTermModel:
    def _row(self, forms, language='fi', attributes=None):
        return PlanTerm(plan=_plan(), concept='action', language=language, forms=forms, attributes=attributes or {})

    def test_valid(self):
        self._row({'sg': 'hanke', 'pl': 'hankkeet'}).full_clean()

    def test_plural_may_be_left_out(self):
        self._row({'sg': 'KPI'}).full_clean()

    @pytest.mark.parametrize(
        'forms',
        [
            {'pl': 'hankkeet'},
            {'sg': ''},
            {'sg': 'hanke', 'def.pl': 'hankkeet'},
            {'sg': 'han%ke'},
            {'sg': '[[T]]'},
            {'sg': '<b>hanke</b>'},
            {'sg': ' hanke'},
            {'sg': 'x' * 61},
            {'sg': 'han\x0bke'},
            {'sg': 'han\nke'},
            {'sg': 'han\u2028ke'},
            {'sg': '=hanke'},
            {'sg': '-hanke'},
            ['hanke'],
        ],
    )
    def test_invalid_forms(self, forms):
        with pytest.raises(ValidationError):
            self._row(forms).full_clean()

    def test_unknown_attribute(self):
        with pytest.raises(ValidationError):
            self._row({'sg': 'hanke'}, attributes={'gender': 'm'}).full_clean()

    def test_saving_invalidates_the_plan_cache(self, django_capture_on_commit_callbacks):
        plan = _plan()
        before = plan.cache_invalidated_at
        with django_capture_on_commit_callbacks(execute=True):
            row = PlanTerm.objects.create(plan=plan, concept='action', language='fi', forms={'sg': 'hanke'})
        plan.refresh_from_db()
        assert plan.cache_invalidated_at > before

        before = plan.cache_invalidated_at
        with django_capture_on_commit_callbacks(execute=True):
            row.delete()
        plan.refresh_from_db()
        assert plan.cache_invalidated_at > before


class TestEmailTemplates:
    def test_trans_blocks_get_the_plans_term(self):
        plan = _plan(action_term='strategy')
        with translation.override('en'):
            env = make_jinja_environment(plan)
            rendered = env.from_string('{% trans name=name %}[[T]] {{ name }}: all [[T:pl]]{% endtrans %}').render(
                name='[[T]] in a name stays'
            )
        assert rendered == 'Strategy [[T]] in a name stays: all strategies'

    def test_term_is_escaped_for_the_markup(self):
        plan = _plan(other_languages=['en'])
        PlanTerm.objects.create(plan=plan, concept='action', language='en', forms={'sg': 'R&D &copy;', 'pl': 'R&Ds'})
        with translation.override('en'):
            env = make_jinja_environment(plan)
            assert env.from_string('{% trans %}All [[T:pl]]: [[T]]{% endtrans %}').render() == 'All R&amp;Ds: R&amp;D &amp;copy;'

    def test_without_plan_the_default_term_is_used(self):
        with translation.override('en'):
            env = make_jinja_environment()
            assert env.from_string('{% trans %}All [[T:pl]]{% endtrans %}').render() == 'All actions'

    def test_concept_can_be_chosen(self):
        plan = _plan()
        with translation.override('fi'):
            env = make_jinja_environment(plan, Concept.ACTION_TASK)
            assert env.from_string('{% trans %}[[T:pl]]{% endtrans %}').render() == 'Tehtävät'


@pytest.mark.parametrize(
    ('language', 'value', 'expected'),
    [
        ('de', 'strategisches Ziel', True),
        ('de-CH', 'strategisches Ziel', True),
        ('de', 'Strategieziel', False),
        ('de', 'KPI-Ziel', False),
        ('de', 'Ziel A', False),
        ('fi', 'strateginen tavoite', False),
    ],
)
def test_compound_warning(language, value, expected):
    assert needs_compound_warning(language, value) is expected


class TestCacheInvalidation:
    def test_deleting_a_plan_with_terms_succeeds(self, django_capture_on_commit_callbacks):
        plan = _plan()
        PlanTerm.objects.create(plan=plan, concept='action', language='fi', forms={'sg': 'hanke'})
        with django_capture_on_commit_callbacks(execute=True):
            plan.delete()

    def test_term_change_invalidates_related_plans(self, django_capture_on_commit_callbacks):
        parent = _plan()
        child = PlanFactory.create(parent=parent)
        parent.refresh_from_db()
        before = parent.cache_invalidated_at
        with django_capture_on_commit_callbacks(execute=True):
            PlanTerm.objects.create(plan=child, concept='action', language='fi', forms={'sg': 'hanke'})
        parent.refresh_from_db()
        assert parent.cache_invalidated_at > before

    def test_preset_change_invalidates_related_plans(self, django_capture_on_commit_callbacks):
        parent = _plan()
        child = PlanFactory.create(parent=parent)
        parent.refresh_from_db()
        before = parent.cache_invalidated_at
        general_content = child.general_content
        general_content.action_term = 'strategy'
        with django_capture_on_commit_callbacks(execute=True):
            general_content.save()
        parent.refresh_from_db()
        assert parent.cache_invalidated_at > before

    def test_deleting_site_settings_invalidates_the_plan(self, django_capture_on_commit_callbacks):
        plan = _plan()
        plan.refresh_from_db()
        before = plan.cache_invalidated_at
        with django_capture_on_commit_callbacks(execute=True):
            SiteGeneralContent.objects.filter(plan=plan).delete()
        plan.refresh_from_db()
        assert plan.cache_invalidated_at > before

    def test_terms_of_a_language_the_plan_no_longer_has_are_ignored(self):
        plan = _plan(other_languages=['de'])
        PlanTerm.objects.create(plan=plan, concept='action', language='de', forms={'sg': 'Projekt', 'pl': 'Projekte'})
        plan.other_languages = []
        plan.save()
        plan.clear_term_cache()
        assert not plan.get_term(Concept.ACTION, 'de').is_custom

    def test_one_related_plan_failing_does_not_keep_the_others_stale(self, django_capture_on_commit_callbacks):
        parent = _plan()
        child = PlanFactory.create(parent=parent)
        parent.refresh_from_db()
        before = parent.cache_invalidated_at
        original = Plan.invalidate_cache

        def invalidate_cache(self):
            if self.pk == child.pk:
                raise ConnectionError('Redis is gone')
            return original(self)

        with (
            patch.object(Plan, 'invalidate_cache', invalidate_cache),
            patch('content.apps.sentry_sdk.capture_exception') as capture,
            django_capture_on_commit_callbacks(execute=True),
        ):
            PlanTerm.objects.create(plan=child, concept='action', language='fi', forms={'sg': 'hanke'})
        capture.assert_called_once()
        parent.refresh_from_db()
        assert parent.cache_invalidated_at > before

    def test_term_change_invalidates_superseding_and_superseded_plans(self, django_capture_on_commit_callbacks):
        old = _plan()
        current = _plan()
        newest = _plan()
        Plan.objects.filter(pk=old.pk).update(superseded_by=current)
        Plan.objects.filter(pk=current.pk).update(superseded_by=newest)
        before = {plan.pk: Plan.objects.get(pk=plan.pk).cache_invalidated_at for plan in (old, newest)}
        with django_capture_on_commit_callbacks(execute=True):
            PlanTerm.objects.create(plan=current, concept='action', language='fi', forms={'sg': 'hanke'})
        for plan in (old, newest):
            assert Plan.objects.get(pk=plan.pk).cache_invalidated_at > before[plan.pk]

    def test_supersession_is_followed_past_related_plans(self, django_capture_on_commit_callbacks):
        first, second, third = _plan(), _plan(), _plan()
        Plan.objects.filter(pk=first.pk).update(superseded_by=second)
        Plan.objects.filter(pk=second.pk).update(superseded_by=third)
        first.related_plans.add(second)
        before = Plan.objects.get(pk=third.pk).cache_invalidated_at
        with django_capture_on_commit_callbacks(execute=True):
            PlanTerm.objects.create(plan=first, concept='action', language='fi', forms={'sg': 'hanke'})
        assert Plan.objects.get(pk=third.pk).cache_invalidated_at > before

    def test_a_supersession_cycle_does_not_stop_the_invalidation(self, django_capture_on_commit_callbacks):
        plan = _plan()
        Plan.objects.filter(pk=plan.pk).update(superseded_by=plan)
        plan.refresh_from_db()
        before = plan.cache_invalidated_at
        with django_capture_on_commit_callbacks(execute=True):
            PlanTerm.objects.create(plan=plan, concept='action', language='fi', forms={'sg': 'hanke'})
        plan.refresh_from_db()
        assert plan.cache_invalidated_at > before

    def test_one_invalidation_per_plan_and_transaction(self, django_capture_on_commit_callbacks):
        plan = _plan(other_languages=['en'])
        with django_capture_on_commit_callbacks() as callbacks:
            for concept in ('action', 'indicator'):
                for language in ('fi', 'en'):
                    PlanTerm.objects.create(plan=plan, concept=concept, language=language, forms={'sg': 'x'})
        assert len(callbacks) == 1

    def test_refresh_from_db_forgets_cached_terms(self):
        plan = _plan()
        assert not plan.get_term(Concept.ACTION, 'fi').is_custom
        PlanTerm.objects.create(plan=Plan.objects.get(pk=plan.pk), concept='action', language='fi', forms={'sg': 'hanke'})
        plan.refresh_from_db()
        assert plan.get_term(Concept.ACTION, 'fi').singular == 'hanke'


class TestPlanTermLanguage:
    def test_language_is_stored_in_iso_spelling(self):
        row = PlanTerm.objects.create(plan=_plan(), concept='action', language='de-ch', forms={'sg': 'Projekt'})
        row.refresh_from_db()
        assert row.language == 'de-CH'

    def test_one_row_per_language_whatever_the_spelling(self):
        from django.db import IntegrityError, transaction

        plan = _plan()
        PlanTerm.objects.create(plan=plan, concept='action', language='de-CH', forms={'sg': 'Projekt'})
        with pytest.raises(IntegrityError), transaction.atomic():
            PlanTerm.objects.bulk_create([PlanTerm(plan=plan, concept='action', language='de-ch', forms={'sg': 'Vorhaben'})])

    def test_unsupported_language_written_directly_is_reported(self):
        with patch('content.models.sentry_sdk.capture_message') as capture:
            PlanTerm.objects.create(plan=_plan(), concept='action', language='fii', forms={'sg': 'hanke'})
        capture.assert_called_once()

    def test_unsupported_language_is_rejected(self):
        with pytest.raises(ValidationError):
            PlanTerm(plan=_plan(), concept='action', language='english', forms={'sg': 'project'}).full_clean()
