"""Which inbox notifications an action's moderation creates."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.contrib.auth.models import Group

import pytest

from actions.tests import action_admin_helpers as h
from actions.tests.factories import ActionFactory, PlanFactory
from notifications.inbox_views import notification_message
from notifications.models import InboxNotification

if TYPE_CHECKING:
    from actions.models import Action, Plan
    from users.models import User

pytestmark = pytest.mark.django_db

Type = InboxNotification.Type


@pytest.fixture(autouse=True)
def moderation_ui(settings):
    settings.ENABLE_ACTION_MODERATION_UI = True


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


def inbox() -> list[tuple[str, InboxNotification.Type]]:
    return sorted((n.recipient.email, InboxNotification.Type(n.type)) for n in InboxNotification.objects.all())


def submit(client, user: User, action: Action):
    return h.post_edit(client, user, action, 'submit', name='Draft name')


def test_submission_notifies_the_actions_moderators(client, plan, action, editor, moderator):
    h.make_plan_admin(plan)

    submit(client, editor, action)

    assert inbox() == sorted([(moderator.email, Type.ACTION_SUBMITTED), (editor.email, Type.ACTION_SUBMISSION_RECEIVED)])
    notification = InboxNotification.objects.get(type=Type.ACTION_SUBMITTED)
    assert notification.content_object == action
    assert notification.plan == plan
    assert notification.actor == editor


def test_requesting_changes_notifies_the_submitter_with_the_comment(client, action, editor, moderator):
    submit(client, editor, action)
    InboxNotification.objects.all().delete()

    h.post_workflow_action(client, moderator, action, 'reject', {'comment': 'Please fix the name'})

    assert inbox() == [(editor.email, Type.ACTION_CHANGES_REQUESTED)]
    assert InboxNotification.objects.get().comment == 'Please fix the name'


def test_approval_notifies_the_submitter(client, action, editor, moderator):
    submit(client, editor, action)
    InboxNotification.objects.all().delete()

    h.post_workflow_action(client, moderator, action, 'approve')

    assert inbox() == [(editor.email, Type.ACTION_APPROVED)]


def test_cancelling_notifies_the_actions_moderators(client, action, editor, moderator):
    submit(client, editor, action)
    InboxNotification.objects.all().delete()

    h.post_edit(client, editor, action, 'cancel-workflow')

    assert inbox() == [(moderator.email, Type.ACTION_WITHDRAWN)]


def test_actor_gets_no_review_request_for_their_own_submission(client, action, moderator):
    submit(client, moderator, action)

    assert inbox() == [(moderator.email, Type.ACTION_SUBMISSION_RECEIVED)]


def test_nothing_is_created_without_the_moderation_ui(client, settings, action, editor, moderator):
    settings.ENABLE_ACTION_MODERATION_UI = False

    submit(client, editor, action)

    assert inbox() == []


def test_group_step_reaches_only_members_who_can_edit_the_action(client, plan, action, editor, moderator):
    group = Group.objects.create(name='Reviewers')
    h.add_group_step(plan, group)
    plan_admin = h.make_plan_admin(plan)
    other_plan_admin = h.make_plan_admin(PlanFactory.create())
    for user in (plan_admin, other_plan_admin, moderator):
        user.groups.add(group)
    submit(client, editor, action)
    InboxNotification.objects.all().delete()

    h.post_workflow_action(client, moderator, action, 'approve')

    assert inbox() == [(plan_admin.email, Type.ACTION_SUBMITTED)]


def test_submission_names_the_submitter_and_the_step(client, action, editor, moderator):
    submit(client, editor, action)

    notification = InboxNotification.objects.get(recipient=moderator)
    assert notification.submitter == editor
    assert notification.step_name == 'Moderation step 0'
    assert notification_message(notification) == (
        f'"{action}", submitted by {editor.get_full_name()}, is waiting for your review at step "Moderation step 0".'
    )


def test_group_step_names_the_original_submitter(client, plan, action, editor, moderator):
    group = Group.objects.create(name='Reviewers')
    h.add_group_step(plan, group)
    plan_admin = h.make_plan_admin(plan)
    plan_admin.groups.add(group)
    submit(client, editor, action)

    h.post_workflow_action(client, moderator, action, 'approve')

    notification = InboxNotification.objects.get(recipient=plan_admin)
    assert notification.submitter == editor
    assert notification.step_name == 'Group step'


def test_changes_requested_names_who_and_at_which_step(client, action, editor, moderator):
    submit(client, editor, action)

    h.post_workflow_action(client, moderator, action, 'reject', {'comment': 'Please fix the name'})

    notification = InboxNotification.objects.get(recipient=editor, type=Type.ACTION_CHANGES_REQUESTED)
    assert notification_message(notification) == (
        f'{moderator.get_full_name()} requested changes to "{action}" at step "Moderation step 0".'
    )


def test_submitter_gets_a_confirmation_at_the_first_step_only(client, plan, action, editor, moderator):
    group = Group.objects.create(name='Reviewers')
    h.add_group_step(plan, group)
    submit(client, editor, action)
    confirmation = InboxNotification.objects.get(recipient=editor, type=Type.ACTION_SUBMISSION_RECEIVED)
    assert notification_message(confirmation) == f'"{action}" was received and is waiting for review at step "Moderation step 0".'

    h.post_workflow_action(client, moderator, action, 'approve')

    assert InboxNotification.objects.filter(recipient=editor, type=Type.ACTION_SUBMISSION_RECEIVED).count() == 1


def test_confirmation_arrives_read(client, action, editor, moderator):
    submit(client, editor, action)

    confirmation = InboxNotification.objects.get(recipient=editor, type=Type.ACTION_SUBMISSION_RECEIVED)
    assert confirmation.read_at is not None
    assert not InboxNotification.objects.filter(recipient=editor).unread().exists()
    assert InboxNotification.objects.filter(recipient=moderator).unread().exists()
