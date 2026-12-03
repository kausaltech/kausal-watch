"""Who receives which email when an action goes through moderation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.contrib.auth.models import Group
from wagtail.users.models import UserProfile

import pytest

from actions.tests import action_admin_helpers as h
from actions.tests.factories import ActionFactory, PlanFactory

if TYPE_CHECKING:
    from django.core.mail import EmailMessage

    from actions.models import Action, Plan
    from users.models import User

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True, params=[False, True], ids=['without_inbox', 'with_inbox'])
def moderation_ui(request, settings) -> bool:
    settings.ENABLE_ACTION_MODERATION_UI = request.param
    return request.param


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


def recipients(mailoutbox: list[EmailMessage]) -> list[str]:
    return sorted(address for email in mailoutbox for address in email.to)


def submit(client, user: User, action: Action):
    return h.post_edit(client, user, action, 'submit', name='Draft name')


def test_submission_emails_the_actions_moderators(client, mailoutbox, moderation_ui, plan, action, editor, moderator):
    h.make_plan_admin(plan)

    submit(client, editor, action)

    # The moderators' review request, and with the moderation UI the submitter's confirmation
    expected = [moderator.email, editor.email] if moderation_ui else [moderator.email]
    assert recipients(mailoutbox) == sorted(expected)


def test_requesting_changes_emails_the_submitter(client, mailoutbox, action, editor, moderator):
    submit(client, editor, action)
    mailoutbox.clear()

    h.post_workflow_action(client, moderator, action, 'reject', {'comment': 'Please fix the name'})

    assert recipients(mailoutbox) == [editor.email]
    assert 'Please fix the name' in mailoutbox[0].body


def test_approval_emails_the_submitter(client, mailoutbox, action, editor, moderator):
    submit(client, editor, action)
    mailoutbox.clear()

    h.post_workflow_action(client, moderator, action, 'approve')

    assert recipients(mailoutbox) == [editor.email]


def test_cancelling_emails_the_actions_moderators(client, mailoutbox, action, editor, moderator):
    submit(client, editor, action)
    mailoutbox.clear()

    h.post_edit(client, editor, action, 'cancel-workflow')

    assert recipients(mailoutbox) == [moderator.email]


def switch_off(user: User, notification: str) -> None:
    profile = UserProfile.get_for_user(user)
    setattr(profile, f'{notification}_notifications', False)
    profile.save()


def test_submitted_switch_stops_the_submission_email(client, mailoutbox, moderation_ui, action, editor, moderator):
    switch_off(moderator, 'submitted')

    submit(client, editor, action)

    # Only the submitter's confirmation is left, which needs the moderation UI
    assert recipients(mailoutbox) == ([editor.email] if moderation_ui else [])


def test_submitted_switch_stops_the_withdrawal_email(client, mailoutbox, action, editor, moderator):
    submit(client, editor, action)
    switch_off(moderator, 'submitted')
    mailoutbox.clear()

    h.post_edit(client, editor, action, 'cancel-workflow')

    assert recipients(mailoutbox) == []


def test_rejected_switch_stops_the_changes_requested_email(client, mailoutbox, action, editor, moderator):
    submit(client, editor, action)
    switch_off(editor, 'rejected')
    mailoutbox.clear()

    h.post_workflow_action(client, moderator, action, 'reject', {'comment': 'Please fix the name'})

    assert recipients(mailoutbox) == []


def test_approved_switch_stops_the_approval_email(client, mailoutbox, action, editor, moderator):
    submit(client, editor, action)
    switch_off(editor, 'approved')
    mailoutbox.clear()

    h.post_workflow_action(client, moderator, action, 'approve')

    assert recipients(mailoutbox) == []


def test_approval_with_a_comment_emails_the_comment(client, mailoutbox, plan, action, editor):
    group = Group.objects.create(name='Reviewers')
    plan.features.moderation_workflow.workflow_tasks.all().delete()
    h.add_group_step(plan, group)
    plan_admin = h.make_plan_admin(plan)
    plan_admin.groups.add(group)
    submit(client, editor, action)
    mailoutbox.clear()

    h.post_workflow_action(client, plan_admin, action, 'approve', {'comment': 'Nicely done'})

    assert recipients(mailoutbox) == [editor.email]
    assert 'with a comment' in mailoutbox[0].subject + mailoutbox[0].body
    assert 'Nicely done' in mailoutbox[0].body
