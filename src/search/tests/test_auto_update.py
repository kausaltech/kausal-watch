"""Saving a model updates its search index only when the save can change what is indexed."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

from actions.models import Action, Plan
from actions.tests.factories import ActionFactory, PlanFactory
from indicators.models import Indicator
from indicators.tests.factories import IndicatorFactory
from pages.models import StaticPage
from people.tests.factories import PersonFactory
from search.auto_update import index_update_fields

if TYPE_CHECKING:
    from django.db.models import Model

pytestmark = pytest.mark.django_db


class Reindexed:
    """The objects sent to the search index since the last `clear()`, as (model name, pk) pairs."""

    def __init__(self, task: MagicMock):
        self.task = task

    def __call__(self) -> list[tuple[str, str]]:
        return [(call.args[1], call.args[2]) for call in self.task.enqueue.call_args_list]

    def clear(self) -> None:
        self.task.reset_mock()


@pytest.fixture
def reindexed():
    task = MagicMock()
    with patch('modelsearch.signal_handlers.insert_or_update_object_task', task):
        yield Reindexed(task)


def entry(obj: Model) -> tuple[str, str]:
    return (str(obj._meta.model_name), str(obj.pk))


class TestIndexUpdateFields:
    def test_search_fields_are_included_by_name_and_column(self):
        fields = index_update_fields(Action)
        assert fields is not None
        assert {'name', 'identifier', 'official_name', 'description', 'plan', 'plan_id', 'visibility'} <= fields

    def test_translations_are_included(self):
        fields = index_update_fields(Action)
        assert fields is not None
        assert 'i18n' in fields

    def test_visibility_is_included_when_it_decides_what_is_indexed(self):
        fields = index_update_fields(Indicator)
        assert fields is not None
        assert 'visibility' in fields

    def test_updated_at_is_not_indexed(self):
        fields = index_update_fields(Action)
        assert fields is not None
        assert 'updated_at' not in fields

    def test_a_computed_search_field_makes_every_save_count(self):
        # A page's plan is worked out from the page tree, so any save might change it
        assert index_update_fields(StaticPage) is None

    def test_related_fields_count_by_their_relation(self):
        fields = index_update_fields(Plan)
        assert fields is not None
        assert {'organization', 'organization_id'} <= fields


class TestAction:
    @pytest.mark.parametrize(
        'update_fields',
        [
            ['latest_revision', 'has_unpublished_changes'],
            ['completion'],
            ['locked', 'locked_by', 'locked_at'],
            ['updated_at'],
        ],
    )
    def test_save_of_unindexed_fields_is_not_reindexed(self, reindexed, update_fields):
        action = ActionFactory.create()
        reindexed.clear()

        action.save(update_fields=update_fields)

        assert entry(action) not in reindexed()

    @pytest.mark.parametrize('update_fields', [None, ['name'], ['i18n'], ['visibility'], ['plan'], ['completion', 'name']])
    def test_save_that_can_change_the_index_is_reindexed(self, reindexed, update_fields):
        action = ActionFactory.create()
        reindexed.clear()

        action.save(update_fields=update_fields)

        assert entry(action) in reindexed()


class TestPlan:
    def test_cache_invalidation_is_not_reindexed(self, reindexed):
        plan = PlanFactory.create()
        reindexed.clear()

        plan.invalidate_cache()

        assert entry(plan) not in reindexed()

    def test_full_save_is_reindexed(self, reindexed):
        plan = PlanFactory.create()
        reindexed.clear()

        plan.save()

        assert entry(plan) in reindexed()


class TestPerson:
    def test_save_of_an_unindexed_field_is_not_reindexed(self, reindexed):
        person = PersonFactory.create()
        reindexed.clear()

        person.save(update_fields=['email'])

        assert entry(person) not in reindexed()

    def test_save_of_an_indexed_field_is_reindexed(self, reindexed):
        person = PersonFactory.create()
        reindexed.clear()

        person.save(update_fields=['first_name'])

        assert entry(person) in reindexed()


class TestIndicator:
    # Indicator's save handler is wrapped in the bulk-write guard of `indicators.search_indexing`
    def test_save_of_an_indexed_field_is_reindexed_once(self, reindexed):
        indicator = IndicatorFactory.create()
        reindexed.clear()

        indicator.save(update_fields=['name'])

        assert reindexed() == [entry(indicator)]

    def test_save_of_an_unindexed_field_is_not_reindexed(self, reindexed):
        indicator = IndicatorFactory.create()
        reindexed.clear()

        indicator.save(update_fields=['identifier'])

        assert entry(indicator) not in reindexed()
