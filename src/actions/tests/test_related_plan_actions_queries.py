from __future__ import annotations

from django.db import connection
from django.test.utils import CaptureQueriesContext

import pytest

pytestmark = pytest.mark.django_db

QUERY = """
    query($plan: ID!) {
        relatedPlanActions(plan: $plan) {
            id
            plan {
                id
                hideActionIdentifiers
                actionImplementationPhases { id identifier }
                generalContent { id }
                image { id }
            }
        }
    }
"""


def test_plan_fields_are_not_queried_per_action(graphql_client_query_data, plan_factory, action_factory):
    """The actions of one plan share its instance, so the plan's relations are loaded once per plan."""

    def count_queries(actions_per_plan: int) -> int:
        parent = plan_factory()
        for _i in range(2):
            child = plan_factory()
            parent.related_plans.add(child)
            for _j in range(actions_per_plan):
                action_factory(plan=child)
        with CaptureQueriesContext(connection) as ctx:
            data = graphql_client_query_data(QUERY, variables={'plan': parent.identifier})
        assert len(data['relatedPlanActions']) == 2 * actions_per_plan
        return len(ctx)

    few = count_queries(1)
    many = count_queries(5)
    assert many == few, f'{many} queries for five actions per plan against {few} for one'
