"""Regression tests for fields that queried the database once per object of a listing."""

from __future__ import annotations

from django.db import connection
from django.test.utils import CaptureQueriesContext

import pytest

from actions.models import AttributeType
from actions.models.features import OrderBy
from actions.tests.factories import (
    ActionFactory,
    AttributeChoiceFactory,
    AttributeTypeChoiceOptionFactory,
    AttributeTypeFactory,
    CategoryFactory,
    CategoryIconFactory,
    CategoryLevelFactory,
    CategoryTypeFactory,
    PlanFactory,
)
from indicators.tests.factories import ActionIndicatorFactory, IndicatorFactory

pytestmark = pytest.mark.django_db

CATEGORIES_QUERY = """
    query($plan: ID!) {
        planCategories(plan: $plan) {
            id
            level { id }
            type { levels { id } }
            iconImage { id }
            iconSvgUrl
            indicatorRelationships { id }
            attributes {
                __typename
                type { choiceOptions { id } }
            }
        }
    }
"""

ACTIONS_QUERY = """
    query($plan: ID!) {
        planActions(plan: $plan) {
            id
            relatedIndicators {
                id
                indicator { id name }
            }
        }
    }
"""


def _create_categories(count: int):
    plan = PlanFactory.create()
    category_type = CategoryTypeFactory.create(plan=plan)
    levels = [CategoryLevelFactory.create(type=category_type) for _i in range(2)]
    attribute_type = AttributeTypeFactory.create(scope=category_type, format=AttributeType.AttributeFormat.ORDERED_CHOICE)
    option = AttributeTypeChoiceOptionFactory.create(type=attribute_type)
    root = CategoryFactory.create(type=category_type, common=None)
    for _i in range(count):
        category = CategoryFactory.create(type=category_type, parent=root, common=None)
        CategoryIconFactory.create(category=category)
        AttributeChoiceFactory.create(content_object=category, type=attribute_type, choice=option)
    return plan, root, levels


def test_category_fields_are_not_queried_per_category(graphql_client_query_data):
    def count_queries(categories: int) -> int:
        plan, _root, _levels = _create_categories(categories)
        with CaptureQueriesContext(connection) as ctx:
            data = graphql_client_query_data(CATEGORIES_QUERY, variables={'plan': plan.identifier})
        assert len(data['planCategories']) == categories + 1
        return len(ctx)

    few = count_queries(1)
    many = count_queries(4)
    assert many == few, f'{many} queries for four categories against {few} for one'


def test_category_level_follows_depth(graphql_client_query_data):
    plan, root, levels = _create_categories(1)
    data = graphql_client_query_data(CATEGORIES_QUERY, variables={'plan': plan.identifier})
    level_by_category = {cat['id']: cat['level']['id'] for cat in data['planCategories']}
    child_ids = [cat_id for cat_id in level_by_category if cat_id != str(root.pk)]
    assert level_by_category[str(root.pk)] == str(levels[0].pk)
    assert [level_by_category[cat_id] for cat_id in child_ids] == [str(levels[1].pk)]
    for cat in data['planCategories']:
        assert [lv['id'] for lv in cat['type']['levels']] == [str(lv.pk) for lv in levels]


def test_category_icon_is_resolved_from_prefetched_icons(graphql_client_query_data):
    plan, _root, _levels = _create_categories(2)
    data = graphql_client_query_data(CATEGORIES_QUERY, variables={'plan': plan.identifier})
    with_icon = [cat for cat in data['planCategories'] if cat['iconImage'] is not None]
    assert len(with_icon) == 2


def _create_actions(count: int, ordering: OrderBy = OrderBy.NONE):
    plan = PlanFactory.create()
    plan.features.indicator_ordering = ordering
    plan.features.save()
    for i in range(count):
        action = ActionFactory.create(plan=plan)
        # Created in reverse alphabetical order, so that ordering by name differs from creation order
        for name in ('Beta', 'Alpha'):
            indicator = IndicatorFactory.create(organization=plan.organization, name=f'{name} {i}')
            ActionIndicatorFactory.create(action=action, indicator=indicator)
    return plan


def test_related_indicators_are_not_queried_per_action(graphql_client_query_data):
    def count_queries(actions: int) -> int:
        plan = _create_actions(actions)
        with CaptureQueriesContext(connection) as ctx:
            data = graphql_client_query_data(ACTIONS_QUERY, variables={'plan': plan.identifier})
        assert len(data['planActions']) == actions
        assert all(len(action['relatedIndicators']) == 2 for action in data['planActions'])
        return len(ctx)

    few = count_queries(1)
    many = count_queries(4)
    assert many == few, f'{many} queries for four actions against {few} for one'


def test_related_indicators_follow_plan_ordering(graphql_client_query_data):
    plan = _create_actions(2, ordering=OrderBy.NAME)
    data = graphql_client_query_data(ACTIONS_QUERY, variables={'plan': plan.identifier})
    for action in data['planActions']:
        names = [ri['indicator']['name'] for ri in action['relatedIndicators']]
        assert names == sorted(names)
