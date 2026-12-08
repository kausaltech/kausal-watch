from __future__ import annotations

from django.urls import reverse

import pytest

from actions.tests.factories import PlanFactory
from indicators.tests.factories import IndicatorFactory

pytestmark = pytest.mark.django_db


def _autocomplete(client) -> list[str]:
    response = client.get(reverse('indicator-autocomplete'))
    assert response.status_code == 200
    return [result['text'] for result in response.json()['results']]


def test_offers_indicators_of_the_plan_and_its_related_plans(plan, plan_admin_user, client):
    parent = PlanFactory.create(organization=plan.organization)
    plan.parent = parent
    plan.save()
    sibling = PlanFactory.create(organization=plan.organization, parent=parent)
    related = PlanFactory.create()
    plan.related_plans.add(related)
    unrelated_same_org = PlanFactory.create(organization=plan.organization)

    own = IndicatorFactory.create(name='Own', organization=plan.organization, plans=[plan])
    from_parent = IndicatorFactory.create(name='Parent', organization=plan.organization, plans=[parent])
    from_sibling = IndicatorFactory.create(name='Sibling', organization=plan.organization, plans=[sibling])
    from_related = IndicatorFactory.create(name='Related', organization=related.organization, plans=[related])
    IndicatorFactory.create(name='Unrelated', organization=plan.organization, plans=[unrelated_same_org])
    IndicatorFactory.create(name='No plan', organization=plan.organization, plans=[])
    client.force_login(plan_admin_user)

    labels = _autocomplete(client)

    assert sorted(labels) == sorted(str(i) for i in (own, from_parent, from_sibling, from_related))
