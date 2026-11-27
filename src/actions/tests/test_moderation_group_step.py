"""Who is emailed at a moderation step reviewed by a user group: only the group's members from the action's plan."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.contrib.auth.models import Group

import pytest

from actions.tests import action_admin_helpers as h
from actions.tests.factories import ActionFactory, PlanFactory

if TYPE_CHECKING:
    from django.core.mail import EmailMessage

    from actions.models import Action, Plan
    from users.models import User

pytestmark = pytest.mark.django_db


@pytest.fixture
def plan() -> Plan:
    plan = PlanFactory.create()
    h.enable_moderation(plan)
    return plan


@pytest.fixture
def action(plan) -> Action:
    return ActionFactory.create(plan=plan)


@pytest.fixture
def editor(action) -> User:
    return h.make_contact_person(action)


@pytest.fixture
def moderator(action) -> User:
    return h.make_moderator(action)


@pytest.fixture
def group(plan) -> Group:
    group = Group.objects.create(name='Reviewers')
    h.add_group_step(plan, group)
    return group


@pytest.fixture
def plan_admin(plan, group) -> User:
    user = h.make_plan_admin(plan)
    user.groups.add(group)
    return user


def recipients(mailoutbox: list[EmailMessage]) -> list[str]:
    return sorted(address for email in mailoutbox for address in email.to)


def reach_group_step(client, editor: User, moderator: User, action: Action) -> None:
    h.post_edit(client, editor, action, 'submit', name='Draft name')
    h.post_workflow_action(client, moderator, action, 'approve')


def test_group_step_emails_only_members_from_the_actions_plan(client, mailoutbox, action, editor, moderator, group, plan_admin):
    other_plan_admin = h.make_plan_admin(PlanFactory.create())
    other_plan_admin.groups.add(group)
    other_moderator = h.make_moderator(action)
    h.post_edit(client, editor, action, 'submit', name='Draft name')
    mailoutbox.clear()

    h.post_workflow_action(client, moderator, action, 'approve')

    assert recipients(mailoutbox) == [plan_admin.email]
    assert other_moderator.email not in recipients(mailoutbox)


def test_withdrawal_at_a_group_step_emails_the_steps_reviewers(client, mailoutbox, action, editor, moderator, plan_admin):
    reach_group_step(client, editor, moderator, action)
    mailoutbox.clear()

    h.post_edit(client, editor, action, 'cancel-workflow')

    assert recipients(mailoutbox) == [plan_admin.email]
