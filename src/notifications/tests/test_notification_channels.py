"""The account's choice per notification type between email and the inbox, and how moderation follows it."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.contrib.auth.models import Group
from django.urls import reverse
from wagtail.users.models import UserProfile

import pytest
from bs4 import BeautifulSoup

from actions.tests import action_admin_helpers as h
from actions.tests.factories import ActionFactory, PlanFactory
from notifications.channel_settings import NotificationChannelsForm, rows_for
from notifications.models import InboxNotification, NotificationPreference
from users.tests.factories import UserFactory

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


def choose(user: User, kind: InboxNotification.Type, *, email: bool = True, in_app: bool = True) -> None:
    NotificationPreference.objects.create(user=user, kind=kind, email=email, in_app=in_app)


def emailed(mailoutbox: list[EmailMessage]) -> list[str]:
    return sorted(address for email in mailoutbox for address in email.to)


def inbox_of(user: User) -> list[InboxNotification.Type]:
    return [InboxNotification.Type(n.type) for n in InboxNotification.objects.filter(recipient=user)]


def submit(client, user: User, action: Action):
    return h.post_edit(client, user, action, 'submit', name='Draft name')


class TestModerationFollowsTheChoice:
    @pytest.fixture(autouse=True)
    def no_confirmation(self, editor):
        # Keeps the submitter's confirmation out of the way of the events these tests are about
        choose(editor, Type.ACTION_SUBMISSION_RECEIVED, email=False, in_app=False)

    def test_without_a_choice_both_channels(self, client, mailoutbox, action, editor, moderator):
        submit(client, editor, action)

        assert emailed(mailoutbox) == [moderator.email]
        assert inbox_of(moderator) == [Type.ACTION_SUBMITTED]

    def test_email_off_leaves_the_inbox(self, client, mailoutbox, action, editor, moderator):
        choose(moderator, Type.ACTION_SUBMITTED, email=False)

        submit(client, editor, action)

        assert emailed(mailoutbox) == []
        assert inbox_of(moderator) == [Type.ACTION_SUBMITTED]

    def test_inbox_off_leaves_the_email(self, client, mailoutbox, action, editor, moderator):
        choose(moderator, Type.ACTION_SUBMITTED, in_app=False)

        submit(client, editor, action)

        assert emailed(mailoutbox) == [moderator.email]
        assert inbox_of(moderator) == []

    def test_both_off_sends_nothing(self, client, mailoutbox, action, editor, moderator):
        choose(moderator, Type.ACTION_SUBMITTED, email=False, in_app=False)

        submit(client, editor, action)

        assert emailed(mailoutbox) == []
        assert inbox_of(moderator) == []

    def test_a_choice_applies_only_to_its_type(self, client, mailoutbox, action, editor, moderator):
        choose(moderator, Type.ACTION_APPROVED, email=False, in_app=False)

        submit(client, editor, action)

        assert emailed(mailoutbox) == [moderator.email]

    def test_without_a_choice_the_earlier_wagtail_switch_decides_the_email(self, client, mailoutbox, action, editor, moderator):
        profile = UserProfile.get_for_user(moderator)
        profile.submitted_notifications = False
        profile.save()

        submit(client, editor, action)

        assert emailed(mailoutbox) == []
        assert inbox_of(moderator) == [Type.ACTION_SUBMITTED]

    def test_a_saved_choice_overrides_the_earlier_wagtail_switch(self, client, mailoutbox, action, editor, moderator):
        profile = UserProfile.get_for_user(moderator)
        profile.submitted_notifications = False
        profile.save()
        choose(moderator, Type.ACTION_SUBMITTED, email=True)

        submit(client, editor, action)

        assert emailed(mailoutbox) == [moderator.email]

    def test_changes_requested(self, client, mailoutbox, action, editor, moderator):
        choose(editor, Type.ACTION_CHANGES_REQUESTED, email=False)
        submit(client, editor, action)
        mailoutbox.clear()

        h.post_workflow_action(client, moderator, action, 'reject', {'comment': 'Please fix the name'})

        assert emailed(mailoutbox) == []
        assert InboxNotification.objects.get(recipient=editor).comment == 'Please fix the name'

    def test_approval(self, client, mailoutbox, action, editor, moderator):
        choose(editor, Type.ACTION_APPROVED, in_app=False)
        submit(client, editor, action)
        mailoutbox.clear()

        h.post_workflow_action(client, moderator, action, 'approve')

        assert emailed(mailoutbox) == [editor.email]
        assert inbox_of(editor) == []

    def test_withdrawal(self, client, mailoutbox, action, editor, moderator):
        choose(moderator, Type.ACTION_WITHDRAWN, email=False)
        submit(client, editor, action)
        mailoutbox.clear()

        h.post_edit(client, editor, action, 'cancel-workflow')

        assert emailed(mailoutbox) == []
        assert Type.ACTION_WITHDRAWN in inbox_of(moderator)

    def test_without_the_moderation_ui_the_choice_is_ignored(self, client, settings, mailoutbox, action, editor, moderator):
        settings.ENABLE_ACTION_MODERATION_UI = False
        choose(moderator, Type.ACTION_SUBMITTED, email=False)

        submit(client, editor, action)

        # Without the inbox, every choice is ignored, so the submitter's confirmation is emailed too
        assert emailed(mailoutbox) == sorted([moderator.email, editor.email])
        assert inbox_of(moderator) == []


ALL_KINDS = [
    Type.ACTION_SUBMITTED,
    Type.ACTION_WITHDRAWN,
    Type.ACTION_SUBMISSION_RECEIVED,
    Type.ACTION_CHANGES_REQUESTED,
    Type.ACTION_APPROVED,
]


class TestRows:
    def test_editor_sees_only_their_submissions(self, editor):
        assert [kind for kind, _ in rows_for(editor)] == [
            Type.ACTION_SUBMISSION_RECEIVED,
            Type.ACTION_CHANGES_REQUESTED,
            Type.ACTION_APPROVED,
        ]

    def test_moderator_sees_all(self, moderator):
        assert [kind for kind, _ in rows_for(moderator)] == ALL_KINDS

    def test_plan_admin_sees_all(self, plan):
        assert [kind for kind, _ in rows_for(h.make_plan_admin(plan))] == ALL_KINDS

    def test_user_without_roles_sees_none(self):
        assert rows_for(UserFactory.create()) == []

    def test_review_group_member_with_a_role_in_the_plan_reviews(self, plan, action):
        group = Group.objects.create(name='Reviewers')
        h.add_group_step(plan, group)
        member = h.make_contact_person(action)
        outsider = h.make_plan_admin(PlanFactory.create())
        for user in (member, outsider):
            user.groups.add(group)

        assert [kind for kind, _ in rows_for(member)] == ALL_KINDS
        assert rows_for(outsider) == []

    def test_roles_in_a_plan_without_moderation_count_for_nothing(self):
        action = ActionFactory.create(plan=PlanFactory.create())
        assert rows_for(h.make_contact_person(action)) == []
        assert rows_for(h.make_moderator(action)) == []
        assert rows_for(h.make_plan_admin(action.plan)) == []


class TestSettingsPage:
    def test_saving_sets_the_matching_wagtail_switches(self, moderator):
        rows = rows_for(moderator)
        data = {f'{kind}-{channel}': 'on' for kind, _ in rows for channel in ('email', 'in_app')}
        del data[f'{Type.ACTION_SUBMITTED}-email']
        del data[f'{Type.ACTION_CHANGES_REQUESTED}-email']
        form = NotificationChannelsForm(data, user=moderator, rows=rows)
        assert form.is_valid()

        form.save()

        profile = UserProfile.get_for_user(moderator)
        assert (profile.submitted_notifications, profile.rejected_notifications, profile.approved_notifications) == (
            False,
            False,
            True,
        )

    def test_saving_leaves_switches_of_rows_not_shown(self, editor):
        rows = [(kind, label) for kind, label in rows_for(editor) if kind != Type.ACTION_APPROVED]
        data = {f'{kind}-{channel}': '' for kind, _ in rows for channel in ('email', 'in_app')}
        form = NotificationChannelsForm(data, user=editor, rows=rows)
        assert form.is_valid()

        form.save()

        assert UserProfile.get_for_user(editor).approved_notifications is True

    def test_email_starts_from_the_earlier_wagtail_switch(self, editor):
        profile = UserProfile.get_for_user(editor)
        profile.rejected_notifications = False
        profile.save()

        form = NotificationChannelsForm(user=editor, rows=rows_for(editor))

        assert form.fields[f'{Type.ACTION_CHANGES_REQUESTED}-email'].initial is False
        assert form.fields[f'{Type.ACTION_CHANGES_REQUESTED}-in_app'].initial is True
        assert form.fields[f'{Type.ACTION_APPROVED}-email'].initial is True

    @pytest.mark.parametrize('inbox', [True, False], ids=['with_inbox', 'without_inbox'])
    def test_replaced_wagtail_switches_are_hidden_with_the_inbox(self, client, settings, plan, inbox):
        settings.ENABLE_ACTION_MODERATION_UI = inbox
        client.force_login(h.make_superuser(plan))

        content = client.get(reverse('wagtailadmin_account')).content.decode()

        for switch in ('submitted', 'approved', 'rejected'):
            assert (f'name="notifications-{switch}_notifications"' in content) is not inbox
        assert 'name="notifications-updated_comments_notifications"' in content

    def test_shows_the_table(self, client, editor):
        client.force_login(editor)

        content = client.get(reverse('wagtailadmin_account')).content.decode()

        assert 'How you are notified' in content
        assert 'Changes requested on my submission' in content
        assert 'Waiting for my review' not in content
        assert 'aria-label="Changes requested on my submission: Email"' in content

    def test_hidden_without_the_moderation_ui(self, client, settings, editor):
        settings.ENABLE_ACTION_MODERATION_UI = False
        client.force_login(editor)

        assert 'How you are notified' not in client.get(reverse('wagtailadmin_account')).content.decode()

    def test_form_defaults_to_both_and_saves_the_choice(self, editor):
        rows = rows_for(editor)
        form = NotificationChannelsForm(user=editor, rows=rows)
        assert all(field.initial for field in form.fields.values())

        data = {f'{kind}-{channel}': 'on' for kind, _ in rows for channel in ('email', 'in_app')}
        del data[f'{Type.ACTION_APPROVED}-email']
        form = NotificationChannelsForm(data, user=editor, rows=rows)
        assert form.is_valid()
        form.save()

        approved = NotificationPreference.objects.get(user=editor, kind=Type.ACTION_APPROVED)
        assert (approved.email, approved.in_app) == (False, True)
        assert NotificationChannelsForm(user=editor, rows=rows).fields[f'{Type.ACTION_APPROVED}-email'].initial is False


def account_form_data(html: bytes) -> dict[str, str]:
    """Return what submitting the account page unchanged would post."""
    page = BeautifulSoup(html, 'html.parser')
    data: dict[str, str] = {}
    for field in page.select('form input, form select, form textarea'):
        name = str(field.get('name') or '')
        field_type = field.get('type')
        if not name or field_type == 'file':
            continue
        if field_type == 'checkbox':
            if field.has_attr('checked'):
                data[name] = str(field.get('value') or 'on')
        elif field.name == 'select':
            option = field.select_one('option[selected]') or field.select_one('option')
            data[name] = str(option.get('value') or '') if option else ''
        else:
            data[name] = str(field.get('value') or '')
    return data


def test_saving_the_account_page_stores_the_choice(client, editor):
    client.force_login(editor)
    data = account_form_data(client.get(reverse('wagtailadmin_account')).content)
    del data[f'notification-channels-{Type.ACTION_APPROVED}-email']

    response = client.post(reverse('wagtailadmin_account'), data)

    assert response.status_code == 302
    approved = NotificationPreference.objects.get(user=editor, kind=Type.ACTION_APPROVED)
    assert (approved.email, approved.in_app) == (False, True)
