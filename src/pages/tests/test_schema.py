from __future__ import annotations

from typing import TYPE_CHECKING

from wagtail.models import PageViewRestriction

import pytest

from aplans.cache import PlanSpecificCache

from pages.models import ActionListPage, StaticPage

if TYPE_CHECKING:
    from actions.models import Plan

pytestmark = pytest.mark.django_db

PLAN_PAGE_QUERY = """
    query($plan: ID!, $path: String!) {
      planPage(plan: $plan, path: $path) {
        id
      }
    }
"""


def test_plan_page_path_with_nul_byte_returns_null(graphql_client_query_data, plan_with_pages):
    data = graphql_client_query_data(
        PLAN_PAGE_QUERY,
        variables={'plan': plan_with_pages.identifier, 'path': '/foo\x00bar'},
    )
    assert data == {'planPage': None}


def test_plan_page_root_path_returns_page(graphql_client_query_data, plan_with_pages):
    data = graphql_client_query_data(
        PLAN_PAGE_QUERY,
        variables={'plan': plan_with_pages.identifier, 'path': '/'},
    )
    assert data == {'planPage': {'id': str(plan_with_pages.root_page.id)}}


@pytest.mark.parametrize('parent_visibility', ['public', 'unpublished', 'private'])
def test_targeted_action_list_page_lookup(plan_with_pages: Plan, django_assert_num_queries, parent_visibility: str):
    root = plan_with_pages.root_page
    page = root.get_children().type(ActionListPage).get().specific
    parent = StaticPage(title='Section', live=parent_visibility != 'unpublished')
    root.add_child(instance=parent)
    page.move(parent, pos='last-child')
    if parent_visibility == 'private':
        PageViewRestriction._default_manager.create(page=parent, restriction_type=PageViewRestriction.LOGIN)

    expected_id = page.pk if parent_visibility == 'public' else None
    cold_cache = PlanSpecificCache(plan_with_pages)
    assert getattr(cold_cache.action_list_page, 'pk', None) == expected_id
    assert 'visible_pages' not in cold_cache.__dict__
    with django_assert_num_queries(0):
        assert getattr(cold_cache.action_list_page, 'pk', None) == expected_id

    warm_cache = PlanSpecificCache(plan_with_pages)
    pages = warm_cache.visible_pages
    expected = next((p for p in pages if isinstance(p, ActionListPage)), None)
    assert getattr(expected, 'pk', None) == expected_id
    with django_assert_num_queries(0):
        assert warm_cache.action_list_page is expected
