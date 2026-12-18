"""Following a notification email's link marks the recipient's inbox notification read."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import pytest

from actions.tests import action_admin_helpers as h
from actions.tests.factories import ActionFactory, PlanFactory
from notifications.models import InboxNotification, NotificationPreference

if TYPE_CHECKING:
    from django.core.mail import EmailMessage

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


def link_in_email_to(mailoutbox: list[EmailMessage], user: User, action: Action) -> str:
    (email,) = [email for email in mailoutbox if email.to == [user.email] and 'submitted for approval' in email.subject]
    match = re.search(rf'{re.escape(h.edit_url(action))}\S*', str(email.body))
    assert match is not None
    return match.group(0)


def submit(client, editor: User, action: Action) -> None:
    h.post_edit(client, editor, action, 'submit', name='Draft name')


def test_email_link_carries_the_recipients_notification(client, mailoutbox, action, editor, moderator):
    submit(client, editor, action)

    notification = InboxNotification.objects.get(recipient=moderator, type=Type.ACTION_SUBMITTED)
    assert link_in_email_to(mailoutbox, moderator, action) == f'{h.edit_url(action)}?notification={notification.pk}'


def test_no_parameter_without_an_inbox_notification(client, mailoutbox, action, editor, moderator):
    NotificationPreference.objects.create(user=moderator, kind=Type.ACTION_SUBMITTED, email=True, in_app=False)

    submit(client, editor, action)

    assert link_in_email_to(mailoutbox, moderator, action) == h.edit_url(action)


def test_following_the_link_marks_the_notification_read(client, mailoutbox, action, editor, moderator):
    submit(client, editor, action)
    link = link_in_email_to(mailoutbox, moderator, action)
    client.force_login(moderator)

    client.get(link)

    assert not InboxNotification.objects.filter(recipient=moderator).unread().exists()


def test_someone_elses_notification_is_left_unread(client, mailoutbox, action, editor, moderator):
    submit(client, editor, action)
    link = link_in_email_to(mailoutbox, moderator, action)
    client.force_login(h.make_plan_admin(action.plan))

    client.get(link)

    assert InboxNotification.objects.filter(recipient=moderator).unread().exists()


def test_a_deleted_notification_leaves_the_link_working(client, mailoutbox, action, editor, moderator):
    submit(client, editor, action)
    link = link_in_email_to(mailoutbox, moderator, action)
    InboxNotification.objects.filter(recipient=moderator).delete()
    client.force_login(moderator)

    assert client.get(link).status_code == 200


def test_links_outside_sending_are_unchanged(client, action, moderator):
    client.force_login(moderator)

    html = client.get(h.index_url()).content.decode()

    assert 'notification=' not in html


def test_changes_requested_email_link_carries_the_notification(client, mailoutbox, action, editor, moderator):
    submit(client, editor, action)
    mailoutbox.clear()

    h.post_workflow_action(client, moderator, action, 'reject', {'comment': 'Please fix the name'})

    notification = InboxNotification.objects.get(recipient=editor, type=Type.ACTION_CHANGES_REQUESTED)
    (email,) = [email for email in mailoutbox if email.to == [editor.email]]
    assert f'{h.edit_url(action)}?notification={notification.pk}' in email.body
