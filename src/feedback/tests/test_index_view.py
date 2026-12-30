from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from django.urls import reverse

import pytest

from feedback.models import UserFeedback
from feedback.tests.factories import UserFeedbackFactory

if TYPE_CHECKING:
    from django.test import Client

    from actions.models import Plan
    from people.models import Person

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    ('is_processed', 'badge', 'button'),
    [
        (False, '<span class="kw-attention"><span class="w-status">Unprocessed</span></span>', 'Mark as processed'),
        (True, '<span class="w-status w-status--live">Processed</span>', 'Mark as unprocessed'),
    ],
)
def test_status_of_feedback(
    client: Client, plan: Plan, plan_admin_person: Person, is_processed: bool, badge: str, button: str
) -> None:
    assert plan_admin_person.user is not None
    client.force_login(plan_admin_person.user)
    UserFeedbackFactory.create(plan=plan, is_processed=is_processed)

    response = client.get(reverse('wagtailsnippets_feedback_userfeedback:list'))

    html = ' '.join(response.content.decode().split()).replace('> ', '>').replace(' <', '<')
    assert badge in html
    assert f'{button}</a>' in html
    assert 'Inspect</a>' in html
    # The button is in the menu of the row instead of standing next to the name
    rows = html.split('<tbody>')[1].split('</tbody>')[0]
    assert 'button-secondary' not in rows
    # Feedback can't be edited
    assert 'Edit</a>' not in rows


def test_no_red_dot_for_users_who_cannot_process_feedback(client: Client, plan: Plan, action_contact_person: Person) -> None:
    assert action_contact_person.user is not None
    client.force_login(action_contact_person.user)
    UserFeedbackFactory.create(plan=plan)

    response = client.get(reverse('wagtailsnippets_feedback_userfeedback:list'))

    html = response.content.decode()
    assert 'Unprocessed' in html
    assert 'kw-attention' not in html


@pytest.mark.parametrize(
    ('value', 'label', 'shown', 'hidden'),
    [('false', 'Unprocessed', 'New idea', 'Old idea'), ('true', 'Processed', 'Old idea', 'New idea')],
)
def test_filter_by_status(
    client: Client, plan: Plan, plan_admin_person: Person, value: str, label: str, shown: str, hidden: str
) -> None:
    assert plan_admin_person.user is not None
    client.force_login(plan_admin_person.user)
    UserFeedbackFactory.create(plan=plan, comment='New idea')
    UserFeedbackFactory.create(plan=plan, comment='Old idea', is_processed=True)

    response = client.get(reverse('wagtailsnippets_feedback_userfeedback:list'), {'is_processed': value})

    html = response.content.decode()
    assert shown in html
    assert hidden not in html
    # The filter in use, which is shown above the list
    assert [(f.field_label, f.value) for f in response.context['active_filters']] == [('Status', label)]


def test_filter_by_date(client: Client, plan: Plan, plan_admin_person: Person) -> None:
    assert plan_admin_person.user is not None
    client.force_login(plan_admin_person.user)
    old = UserFeedbackFactory.create(plan=plan, comment='Old idea')
    UserFeedback.objects.filter(pk=old.pk).update(created_at=datetime(2024, 1, 15, 12, 0, tzinfo=UTC))
    same_day = UserFeedbackFactory.create(plan=plan, comment='Same day idea')
    UserFeedback.objects.filter(pk=same_day.pk).update(created_at=datetime(2024, 1, 16, 12, 0, tzinfo=UTC))

    response = client.get(reverse('wagtailsnippets_feedback_userfeedback:list'), {'created_at__gte': '2024-01-16'})

    html = response.content.decode()
    assert 'Same day idea' in html
    assert 'Old idea' not in html
    assert [(f.field_label, f.value) for f in response.context['active_filters']] == [('Created after', 'Jan. 16, 2024')]
