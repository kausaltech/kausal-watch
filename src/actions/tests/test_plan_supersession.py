"""Supersession of plans: no cycles, and the traversals survive the ones older data may have."""

from __future__ import annotations

from django.core.exceptions import ValidationError

import pytest

from actions.models import Plan
from actions.tests.factories import PlanFactory

pytestmark = pytest.mark.django_db


def test_a_plan_cannot_be_superseded_by_itself():
    plan = PlanFactory.create()
    plan.superseded_by = plan
    assert plan.supersession_makes_a_cycle()
    with pytest.raises(ValidationError) as excinfo:
        plan.clean()
    assert 'superseded_by' in excinfo.value.message_dict


def test_a_plan_cannot_be_superseded_by_a_plan_it_supersedes():
    old = PlanFactory.create()
    new = PlanFactory.create()
    old.superseded_by = new
    old.save()
    new.superseded_by = old
    assert new.supersession_makes_a_cycle()


def test_a_chain_is_no_cycle():
    old, current, newest = PlanFactory.create(), PlanFactory.create(), PlanFactory.create()
    Plan.objects.filter(pk=old.pk).update(superseded_by=current)
    Plan.objects.filter(pk=current.pk).update(superseded_by=newest)
    old.refresh_from_db()
    current.refresh_from_db()
    assert not old.supersession_makes_a_cycle()
    assert set(newest.get_superseded_plans(recursive=True)) == {old, current}
    assert old.get_superseding_plans(recursive=True) == [current, newest]


def test_traversals_stop_at_a_stored_cycle():
    first, second = PlanFactory.create(), PlanFactory.create()
    Plan.objects.filter(pk=first.pk).update(superseded_by=second)
    Plan.objects.filter(pk=second.pk).update(superseded_by=first)
    first.refresh_from_db()
    # Each plan of the cycle supersedes the other, so the plan itself is among those it supersedes
    assert set(first.get_superseded_plans(recursive=True)) == {first, second}
    assert first.get_superseding_plans(recursive=True) == [second]

    Plan.objects.filter(pk=first.pk).update(superseded_by=first)
    first.refresh_from_db()
    assert set(first.get_superseded_plans(recursive=True)) == {first, second}
    assert first.get_superseding_plans(recursive=True) == []
