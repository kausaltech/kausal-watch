from __future__ import annotations

from django.core.cache import caches
from django.db import connection
from django.test.utils import CaptureQueriesContext

import pytest

from images.tests.factories import AplansImageFactory

pytestmark = pytest.mark.django_db

QUERY = """
    query($plan: ID!) {
        planActions(plan: $plan) {
            id
            image { id rendition(size: "300x200") { src width height } }
        }
    }
"""


def test_action_image_renditions_survive_repeated_queries(graphql_client_query_data, plan, action_factory):
    """The renditions' prefetch is built for each query; a shared one would break on the second."""
    image = AplansImageFactory.create()
    action_factory.create(plan=plan, image=image)
    action_factory.create(plan=plan, image=image)
    for _i in range(3):
        data = graphql_client_query_data(QUERY, variables={'plan': plan.identifier})
        renditions = [action['image']['rendition'] for action in data['planActions']]
        assert len(renditions) == 2
        # Not the ids: a rendition's id is made up anew whenever it is resolved.
        sources = {(r['src'], r['width'], r['height']) for r in renditions}
        assert len(sources) == 1


def test_plan_image_batches_existing_selected_renditions(graphql_client_query_data, plan):
    image = AplansImageFactory.create()
    plan.image = image
    plan.save(update_fields=['image'])
    small = image.get_rendition('fill-200x150-c50')
    wide = image.get_rendition('max-640x480')
    caches['renditions'].clear()
    query = """
        query($id: ID!, $size: String!) {
            plan(id: $id) { image { ...Renditions } }
        }
        fragment Renditions on Image {
            small: rendition(size: $size) { width height }
            wide: rendition(crop: false, size: "640x480") { width height }
            skipped: rendition(size: "invalid") @skip(if: true) { width }
        }
    """

    for expected_queries in (1, 0):
        with CaptureQueriesContext(connection) as ctx:
            data = graphql_client_query_data(query, variables={'id': plan.identifier, 'size': '200x150'})
        queries = [q for q in ctx if 'FROM "images_aplansrendition"' in q['sql']]
        assert len(queries) == expected_queries
        assert data['plan']['image'] == {
            'small': {'width': small.width, 'height': small.height},
            'wide': {'width': wide.width, 'height': wide.height},
        }
