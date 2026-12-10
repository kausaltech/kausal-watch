from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from kausal_common.strawberry.perf_profiler import ENABLE_ENV_VAR, RESULTS_KEY

if TYPE_CHECKING:
    from actions.models.plan import Plan

pytestmark = pytest.mark.django_db

QUERY = """
    query($plan: ID!) {
        plan(id: $plan) {
            id
            actions { id identifier }
        }
    }
"""


@pytest.mark.parametrize('profiled', [True, False])
def test_profile_in_response_extensions(
    graphql_client_query, monkeypatch: pytest.MonkeyPatch, plan: Plan, action_factory, profiled: bool
):
    if profiled:
        monkeypatch.setenv(ENABLE_ENV_VAR, '1')
    else:
        monkeypatch.delenv(ENABLE_ENV_VAR, raising=False)
    for _ in range(3):
        action_factory.create(plan=plan)

    response = graphql_client_query(QUERY, variables=dict(plan=plan.identifier))
    assert 'errors' not in response
    assert len(response['data']['plan']['actions']) == 3
    if not profiled:
        assert RESULTS_KEY not in response.get('extensions', {})
        return

    report = response['extensions'][RESULTS_KEY]
    fields = {f['path']: f for f in report['fields']}
    assert report['totalQueries'] == report['outsideResolvers']['queries'] + sum(f['queries'] for f in report['fields'])
    assert fields['plan']['totalQueries'] >= fields['plan.actions']['totalQueries'] > 0


def test_profiled_operation_bypasses_cache(graphql_client_query, monkeypatch: pytest.MonkeyPatch, plan: Plan, action_factory):
    monkeypatch.setenv(ENABLE_ENV_VAR, '1')
    action_factory.create(plan=plan)
    headers = {'X-Cache-Plan-Identifier': plan.identifier}
    first = graphql_client_query(QUERY, variables=dict(plan=plan.identifier), headers=headers)
    second = graphql_client_query(QUERY, variables=dict(plan=plan.identifier), headers=headers)
    queries_first = {f['path']: f['queries'] for f in first['extensions'][RESULTS_KEY]['fields']}
    queries_second = {f['path']: f['queries'] for f in second['extensions'][RESULTS_KEY]['fields']}
    assert queries_first
    # A cached response would repeat the first profile, timings included, or have none.
    assert queries_second == queries_first
    assert second['extensions'][RESULTS_KEY] != first['extensions'][RESULTS_KEY]
