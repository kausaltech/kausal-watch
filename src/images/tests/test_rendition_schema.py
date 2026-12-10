from __future__ import annotations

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
