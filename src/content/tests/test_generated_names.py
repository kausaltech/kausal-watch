"""
Names that Django and Wagtail would otherwise make up from class and field names.

A model without `verbose_name` is called by its class name split into words ("action dependency
relationship"), and a form field without `label` by its field name ("Action list filter section").
Such names are English in every language and never show the plan's term, and Wagtail shows them,
for example, as the labels of inline panel items and in "... with this ... already exists" errors.
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path

from django import forms
from django.apps import apps
from django.db.models import Model
from django.utils import translation

import pytest

from actions.blocks.mixins import ActionListPageBlockFormMixin
from actions.models import ActionDependencyRelationship, ActionDependencyRole
from actions.models.action import ActionModeratorApprovalTask
from actions.tests.factories import PlanFactory
from content.models import PlanTerm
from content.term_admin import EDITABLE_CONCEPTS
from content.terms import Concept, admin_terms_for

REPO_ROOT = Path(__file__).resolve().parents[3]

# How each concept appears in class names and in field names
CLASS_NAME_WORDS: dict[Concept, str] = {
    Concept.ACTION: 'Action',
    Concept.ACTION_TASK: 'Task',
    Concept.INDICATOR: 'Indicator',
    Concept.ORGANIZATION: 'Organization',
}

# Models that the admin never names, so a made-up name does no harm
MODELS_WITHOUT_A_SHOWN_NAME = {
    # Only in the REST API
    'actions.ActionDecisionLevel',
    # Its form labels its fields itself
    'notifications.ActionContactPersonNotificationPreferences',
    # Has no admin; the print layout is set elsewhere
    'reports.ReportActionPrintLayoutCustomization',
}


def _is_ours(obj: type) -> bool:
    try:
        path = Path(inspect.getfile(obj)).resolve()
    except TypeError:
        return False
    return path.is_relative_to(REPO_ROOT) and '.venv' not in path.parts and 'tests' not in path.parts


def _class_name_words() -> list[str]:
    return [CLASS_NAME_WORDS[concept] for concept in EDITABLE_CONCEPTS]


def _many_to_many_through_models() -> set[type[Model]]:
    throughs: set[type[Model]] = set()
    for model in apps.get_models():
        for field in model._meta.many_to_many:
            through = getattr(field.remote_field, 'through', None)
            if isinstance(through, type) and issubclass(through, Model):
                throughs.add(through)
    return throughs


def _subclasses[C](cls: type[C]) -> set[type[C]]:
    found: set[type[C]] = set()
    for sub in cls.__subclasses__():
        found.add(sub)
        found |= _subclasses(sub)
    return found


def test_models_named_after_a_term_have_their_own_name():
    # The intermediate model of a many-to-many field is never named in the admin
    throughs = _many_to_many_through_models()
    unnamed = []
    for model in apps.get_models():
        if not _is_ours(model) or model in throughs:
            continue
        if not any(word in model.__name__ for word in _class_name_words()):
            continue
        if model._meta.label in MODELS_WITHOUT_A_SHOWN_NAME:
            continue
        missing = [attr for attr in ('verbose_name', 'verbose_name_plural') if attr not in model._meta.original_attrs]
        if missing:
            unnamed.append(f'{model._meta.label}: {", ".join(missing)}')
    assert unnamed == [], 'Give these models a term-aware name with `admin_term_gettext_lazy()`'


def test_form_fields_named_after_a_term_have_their_own_label():
    field_name_words = re.compile('|'.join(word.lower() for word in _class_name_words()))
    unlabelled = [
        f'{form_class.__module__}.{form_class.__qualname__}.{name}'
        for form_class in _subclasses(forms.BaseForm)
        if _is_ours(form_class)
        for name, field in getattr(form_class, 'declared_fields', {}).items()
        if field.label is None and field_name_words.search(name)
    ]
    assert unlabelled == [], 'Give these form fields a term-aware label with `admin_term_gettext_lazy()`'


@pytest.mark.django_db
class TestNamesGetThePlansTerm:
    @pytest.fixture
    def plan(self):
        plan = PlanFactory.create(primary_language='en', other_languages=[])
        PlanTerm.objects.create(plan=plan, concept='action', language='en', forms={'sg': 'project', 'pl': 'projects'})
        return plan

    def test_model_names(self, plan):
        with translation.override('en'), admin_terms_for(plan):
            assert str(ActionDependencyRelationship._meta.verbose_name) == 'dependency (projects)'
            assert str(ActionDependencyRole._meta.verbose_name_plural) == 'dependency roles (projects)'
            assert str(ActionModeratorApprovalTask.get_verbose_name()) == 'Moderator approval task (projects)'

    def test_form_labels(self, plan):
        fields = ActionListPageBlockFormMixin.base_fields
        with translation.override('en'), admin_terms_for(plan):
            assert str(fields['action_list_filter_section'].label) == 'Filters on the list page (projects)'
            assert str(fields['action_detail_content_section'].label) == 'Content of the details page (project)'


def test_form_choices_follow_the_active_language():
    choices = dict(ActionListPageBlockFormMixin.base_fields['action_list_filter_section'].choices)  # type: ignore[attr-defined]
    with translation.override('fi'):
        assert str(choices['primary_filters']) == 'ensisijaisissa suotimissa'
    with translation.override('en'):
        assert str(choices['primary_filters']) == 'in primary filters'
