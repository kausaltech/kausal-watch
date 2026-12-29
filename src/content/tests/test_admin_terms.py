"""Messages without a plan at hand: the `admin_term_*` helpers and the `plan_terms` template filter."""

from __future__ import annotations

import json

from django.db import connection
from django.template import Context, Template
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import translation

import pytest
from wagtail_localize.models import StringSegment, StringTranslation, Translation, TranslationSource

from actions.action_admin import ActionViewSet
from actions.models import Action
from actions.tests.factories import ActionContactFactory, ActionFactory, PlanFactory
from actions.wagtail_hooks import register_bulk_approve_menu_item
from content.models import PlanTerm, SiteGeneralContent
from content.terms import admin_term_gettext, admin_term_gettext_lazy, admin_terms_for, current_admin_plan
from copying.views import PlanCopyForm
from notifications.forms import NotificationPreferencesForm
from notifications.management.commands.initialize_notifications import initialize_notification_templates
from notifications.models import ActionContactPersonNotificationPreferences, AutomaticNotificationTemplate, ContentBlock
from pages.models import ActionListPage

pytestmark = pytest.mark.django_db

# Passed as variables, so that `makemessages` leaves these test messages out of the catalogs
CHOOSE = 'Choose [[action]]'
OF_THE_PLAN = '[[action:pl]] of the plan'
BARE = '[[action]]'


def _plan_with_term(sg: str = 'project', pl: str = 'projects', language: str = 'en'):
    plan = PlanFactory.create(primary_language=language, other_languages=[])
    PlanTerm.objects.create(plan=plan, concept='action', language=language, forms={'sg': sg, 'pl': pl})
    return plan


class TestAdminTermGettext:
    def test_default_term_without_a_plan(self):
        assert current_admin_plan() is None
        with translation.override('en'):
            assert admin_term_gettext(CHOOSE) == 'Choose action'
            assert admin_term_gettext(OF_THE_PLAN) == 'Actions of the plan'

    def test_plan_given_with_admin_terms_for(self):
        plan = _plan_with_term()
        message = admin_term_gettext_lazy(OF_THE_PLAN)
        with translation.override('en'):
            with admin_terms_for(plan):
                assert current_admin_plan() == plan
                assert str(message) == 'Projects of the plan'
            # Lazy messages fill in the term each time they are shown
            assert str(message) == 'Actions of the plan'

    def test_no_capital_for_names(self):
        plan = _plan_with_term()
        with translation.override('en'), admin_terms_for(plan):
            assert admin_term_gettext(BARE, capitalize=False) == 'project'
            assert str(Action._meta.verbose_name) == 'project'
            assert str(Action._meta.verbose_name_plural) == 'projects'

    def test_model_name_is_lower_case_by_default(self):
        with translation.override('en'):
            assert str(Action._meta.verbose_name) == 'action'


class TestPlanTermsFilter:
    def _render(self, source: str, **context) -> str:
        return Template('{% load i18n plan_terms %}' + source).render(Context(context))

    def test_fills_in_the_term(self):
        plan = _plan_with_term()
        with translation.override('en'), admin_terms_for(plan):
            assert self._render('{% translate "Back to [[action:pl]]" as m %}{{ m|plan_terms }}') == 'Back to projects'

    def test_escapes_the_term_in_markup(self):
        plan = _plan_with_term(sg='R&D', pl='R&Ds')
        source = (
            '{% blocktranslate asvar m with name=name %}<i>{{ name }}</i>: [[action]]{% endblocktranslate %}{{ m|plan_terms }}'
        )
        with translation.override('en'), admin_terms_for(plan):
            assert self._render(source, name='<b>') == '<i>&lt;b&gt;</i>: R&amp;D'

    def test_escapes_plain_text_as_usual(self):
        plan = _plan_with_term(sg='R&D', pl='R&Ds')
        with translation.override('en'), admin_terms_for(plan):
            assert self._render('{% translate "Choose [[action]]" as m %}{{ m|plan_terms }}') == 'Choose R&amp;D'


class TestPlanTermsJsonFilter:
    def _render(self, source: str, **context) -> dict:
        return json.loads(Template('{% load plan_terms %}' + source).render(Context(context)))

    def test_gives_every_concept_of_the_plan(self):
        plan = _plan_with_term()
        with translation.override('en'):
            terms = self._render('{{ plan|plan_terms_json }}', plan=plan)
        assert terms['action'] == {'sg': 'project', 'pl': 'projects'}
        assert set(terms) == {'action', 'action_task', 'indicator', 'organization'}
        assert terms['indicator'] == {'sg': 'indicator', 'pl': 'indicators'}

    def test_without_a_plan_uses_the_active_admin_plan(self):
        plan = _plan_with_term()
        with translation.override('en'), admin_terms_for(plan):
            assert self._render('{{ missing|plan_terms_json }}')['action']['sg'] == 'project'

    def test_without_any_plan_uses_the_default_terms(self):
        with translation.override('fi'):
            assert self._render('{{ missing|plan_terms_json }}')['action'] == {'sg': 'toimenpide', 'pl': 'toimenpiteet'}

    def test_cannot_end_the_script_element(self):
        # Form validation refuses `<`; the filter must not depend on that
        plan = _plan_with_term(sg='</script><b>R&D', pl='R&Ds')
        with translation.override('en'):
            source = Template('{% load plan_terms %}{{ plan|plan_terms_json }}').render(Context({'plan': plan}))
        assert not set('<>&') & set(source)
        assert json.loads(source)['action']['sg'] == '</script><b>R&D'


def test_admin_shows_the_plans_term(plan_with_pages, plan_admin_user, client):
    PlanTerm.objects.create(plan=plan_with_pages, concept='action', language='en', forms={'sg': 'project', 'pl': 'projects'})
    client.force_login(plan_admin_user)
    response = client.get(reverse('wagtailsnippets_actions_action:list'))
    content = response.content.decode()
    assert response.status_code == 200
    assert 'Projects' in content


def test_action_list_page_gets_the_plans_term(plan):
    SiteGeneralContent.objects.filter(plan=plan).update(action_term='strategy')
    plan.refresh_from_db()
    plan.create_default_site()
    page = plan.root_page.get_children().type(ActionListPage).get()
    with translation.override(plan.primary_language):
        assert page.title == plan.get_term('action').label('pl')


def test_notification_texts_get_the_plans_term():
    plan = _plan_with_term()
    initialize_notification_templates(plan_identifier=plan.identifier)
    template = AutomaticNotificationTemplate.objects.get(base__plan=plan, type='not_enough_tasks')
    assert template.subject == 'Project: not enough in-progress tasks'
    intro = ContentBlock.objects.get(template=template, identifier='intro')
    assert 'all projects should preferably have' in intro.content
    assert '[[' not in intro.content
    motivation = ContentBlock.objects.get(base__plan=plan, template=None, identifier='motivation')
    assert 'how the projects are progressing' in motivation.content


def test_translated_action_list_pages_get_the_term_of_their_language(plan, django_capture_on_commit_callbacks):
    plan.other_languages = ['fi']
    plan.save()
    english = {'sg': 'project', 'pl': 'projects'}
    PlanTerm.objects.create(plan=plan, concept='action', language=plan.primary_language, forms=english)
    PlanTerm.objects.create(plan=plan, concept='action', language='fi', forms={'sg': 'T&copy;-hanke', 'pl': 'T&copy;-hankkeet'})
    plan.clear_term_cache()
    # Wagtail Localize publishes the translations' first revisions on commit, which must not undo the titles
    with django_capture_on_commit_callbacks(execute=True):
        plan.create_default_site()
    primary_page = plan.root_page.get_children().type(ActionListPage).get()
    pages = [page.specific for page in primary_page.get_translations(inclusive=True)]
    assert {page.locale.language_code: (page.title, page.live) for page in pages} == {
        plan.primary_language: ('Projects', True),
        'fi': ('T&copy;-hankkeet', True),
    }
    fi_page = next(page for page in pages if page.locale.language_code == 'fi')
    assert fi_page.get_latest_revision_as_object().title == 'T&copy;-hankkeet'

    # Syncing the translation, as Wagtail Localize does when the primary page changes, keeps the title
    source = TranslationSource.objects.get_for_instance(primary_page)
    source.update_from_db()
    with django_capture_on_commit_callbacks(execute=True):
        Translation.objects.get(source=source, target_locale=fi_page.locale).save_target(publish=True)
    fi_page.refresh_from_db()
    assert fi_page.title == 'T&copy;-hankkeet'


def test_notification_preferences_use_each_actions_plan():
    active_plan = _plan_with_term()
    other_plan = _plan_with_term(sg='strategy', pl='strategies')
    contact = ActionContactFactory.create(action=ActionFactory.create(plan=other_plan))
    ActionContactPersonNotificationPreferences.objects.create(action_contact_person=contact)
    with translation.override('en'), admin_terms_for(active_plan):
        form = NotificationPreferencesForm(person=contact.person)
        labels = [str(field.label) for field in form.fields.values()]
    assert f"Strategy '{contact.action}': general notifications" in labels


def test_copy_form_uses_the_copied_plans_term(superuser):
    active_plan = _plan_with_term()
    source_plan = _plan_with_term(sg='strategy', pl='strategies')
    with translation.override('en'), admin_terms_for(active_plan):
        form = PlanCopyForm(source_plan.pk, superuser)
    assert form.fields['supersede_original_actions'].label == 'Supersede original strategies'


def test_notification_preferences_load_each_plans_terms_once():
    plan = _plan_with_term(sg='strategy', pl='strategies')
    person = ActionContactFactory.create(action=ActionFactory.create(plan=plan)).person

    def query_count() -> int:
        for contact in person.actioncontactperson_set.all():
            ActionContactPersonNotificationPreferences.objects.get_or_create(action_contact_person=contact)
        with CaptureQueriesContext(connection) as queries:
            form = NotificationPreferencesForm(person=person)
            [str(field.label) for field in form.fields.values()]
        return len(queries)

    one_action = query_count()
    for _i in range(3):
        ActionContactFactory.create(action=ActionFactory.create(plan=plan), person=person)
    assert query_count() == one_action


def test_seeded_notification_texts_escape_the_term():
    plan = _plan_with_term(sg='R&D', pl='R&Ds')
    initialize_notification_templates(plan_identifier=plan.identifier)
    motivation = ContentBlock.objects.get(base__plan=plan, template=None, identifier='motivation')
    assert 'how the R&amp;Ds are progressing' in motivation.content


def test_menu_items_named_after_the_term_keep_a_fixed_name():
    # Wagtail names a menu item after its label unless told otherwise; the plan's term may be another item's label
    plan = _plan_with_term(sg='indicator', pl='indicators')
    with translation.override('en'), admin_terms_for(plan):
        assert ActionViewSet().get_menu_item().name == 'actions'
        assert register_bulk_approve_menu_item().name == 'bulk-approve'


def test_adding_a_language_keeps_edited_list_page_titles(plan, django_capture_on_commit_callbacks):
    plan.other_languages = ['fi']
    plan.save()
    with django_capture_on_commit_callbacks(execute=True):
        plan.create_default_site()
    primary_page = plan.root_page.get_children().type(ActionListPage).get()
    fi_page = primary_page.get_translations().get(locale__language_code='fi').specific
    # Edit the title as Wagtail Localize's translation editor does: in the title segment's translation
    source = TranslationSource.objects.get_for_instance(primary_page)
    title_segment = StringSegment.objects.get(source=source, context__path='title')
    StringTranslation.objects.filter(translation_of=title_segment.string, locale=fi_page.locale).update(data='Omat toimenpiteet')
    with django_capture_on_commit_callbacks(execute=True):
        Translation.objects.get(source=source, target_locale=fi_page.locale).save_target(publish=True)
    fi_page.refresh_from_db()
    assert fi_page.title == 'Omat toimenpiteet'

    plan.other_languages = ['fi', 'sv']
    plan.save()
    with django_capture_on_commit_callbacks(execute=True):
        plan.create_default_pages()
    fi_page.refresh_from_db()
    assert fi_page.title == 'Omat toimenpiteet'
    assert primary_page.get_translations().filter(locale__language_code='sv').exists()
