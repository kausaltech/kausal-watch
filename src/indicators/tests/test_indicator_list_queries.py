from __future__ import annotations

from django.db import connection
from django.test.utils import CaptureQueriesContext

import pytest

from indicators.tests.factories import (
    CommonIndicatorNormalizatorFactory,
    DimensionCategoryFactory,
    IndicatorFactory,
    IndicatorGoalFactory,
    IndicatorValueFactory,
)

pytestmark = pytest.mark.django_db

QUERY = """
    query($plan: ID!, $dimensions: Boolean!) {
        planIndicators(plan: $plan) {
            id
            common { id normalizations { unit { id name } normalizer { id name } } }
            values(includeDimensions: $dimensions) { id date value categories { id } }
            goals { id value }
            plans { id identifier }
        }
    }
"""


@pytest.mark.parametrize('include_dimensions', [False, True])
def test_indicator_list_queries_do_not_grow_with_indicators(graphql_client_query_data, plan_factory, include_dimensions: bool):
    """The indicators' values, goals, plans and normalizations are loaded once for the whole list."""

    def count_queries(indicator_count: int) -> int:
        plan = plan_factory()
        category = DimensionCategoryFactory.create()
        for _i in range(indicator_count):
            indicator = IndicatorFactory.create(plans=[plan])
            CommonIndicatorNormalizatorFactory.create(normalizable=indicator.common)
            IndicatorValueFactory.create(indicator=indicator)
            IndicatorValueFactory.create(indicator=indicator, categories=[category])
            IndicatorGoalFactory.create(indicator=indicator)
        with CaptureQueriesContext(connection) as ctx:
            data = graphql_client_query_data(QUERY, variables={'plan': plan.identifier, 'dimensions': include_dimensions})
        indicators = data['planIndicators']
        assert len(indicators) == indicator_count
        for indicator in indicators:
            category_counts = sorted(len(v['categories']) for v in indicator['values'])
            # Without dimensions, the value with a category is left out.
            assert category_counts == ([0, 1] if include_dimensions else [0])
            assert len(indicator['goals']) == 1
            assert [p['identifier'] for p in indicator['plans']] == [plan.identifier]
            assert len(indicator['common']['normalizations']) == 1
        return len(ctx)

    few = count_queries(1)
    many = count_queries(4)
    assert many == few, f'{many} queries for four indicators against {few} for one'
