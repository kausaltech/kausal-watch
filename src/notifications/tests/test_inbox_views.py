from __future__ import annotations

from typing import TYPE_CHECKING

from django.urls import reverse

import pytest

from actions.tests import action_admin_helpers as h
from actions.tests.factories import ActionFactory, PlanFactory
from admin_site.tests.factories import ClientPlanFactory
from notifications.inbox import notify
from notifications.inbox_views import UNREAD_COUNT_CAP
from notifications.models import InboxNotification, NotificationPreference
from people.tests.factories import PersonFactory
from users.tests.factories import UserFactory

if TYPE_CHECKING:
    from actions.models import Action
    from users.models import User

pytestmark = pytest.mark.django_db

Type = InboxNotification.Type


@pytest.fixture(autouse=True)
def moderation_ui(settings):
    settings.ENABLE_ACTION_MODERATION_UI = True


@pytest.fixture
def action() -> Action:
    plan = PlanFactory.create()
    h.enable_moderation(plan)
    return ActionFactory.create(plan=plan)


@pytest.fixture
def moderator(action) -> User:
    return h.make_moderator(action)


@pytest.fixture
def editor(action) -> User:
    return h.make_contact_person(action)


def sidebar_props(html: str) -> str:
    """Return the data of the admin sidebar, which holds the user menu."""
    start = html.index('id="wagtail-sidebar-props"')
    return html[start : html.index('</script>', start)]


def notify_moderator(action: Action, moderator: User, editor: User, **kwargs) -> InboxNotification:
    [notification] = notify([moderator], Type.ACTION_SUBMITTED, action, plan=action.plan, actor=editor, **kwargs)
    return notification


def test_unread_count(client, action, moderator, editor):
    notify_moderator(action, moderator, editor)
    client.force_login(moderator)

    data = client.get(reverse('notifications_inbox_unread_count')).json()

    assert data == {'count': 1, 'capped': False, 'label': '1 new notification'}


def test_unread_count_is_capped(client, action, moderator, editor):
    for _ in range(UNREAD_COUNT_CAP + 1):
        notify_moderator(action, moderator, editor)
    client.force_login(moderator)

    data = client.get(reverse('notifications_inbox_unread_count')).json()

    assert data['count'] == UNREAD_COUNT_CAP
    assert data['capped'] is True


def test_inbox_lists_only_own_notifications(client, action, moderator, editor):
    notify_moderator(action, moderator, editor, comment='Have a look')
    notify([editor], Type.ACTION_APPROVED, action, plan=action.plan, actor=moderator)
    client.force_login(moderator)

    response = client.get(reverse('notifications_inbox'))

    assert response.status_code == 200
    assert [n.type for n, _ in response.context['rows']] == [Type.ACTION_SUBMITTED]
    content = response.content.decode()
    assert f'&quot;{action}&quot; is waiting for your review.' in content
    assert 'Have a look' in content


@pytest.mark.parametrize(
    ('kind', 'step_name', 'expected'),
    [
        (Type.ACTION_CHANGES_REQUESTED, 'Review', 'Changes were requested to &quot;{action}&quot; at step &quot;Review&quot;.'),
        (Type.ACTION_APPROVED, '', '&quot;{action}&quot; was approved.'),
        (Type.ACTION_WITHDRAWN, '', '&quot;{action}&quot; was withdrawn from review.'),
    ],
)
def test_messages_leave_out_an_unknown_person(client, action, editor, kind, step_name, expected):
    notify([editor], kind, action, plan=action.plan, actor=None, step_name=step_name)
    client.force_login(editor)

    content = client.get(reverse('notifications_inbox')).content.decode()

    assert expected.format(action=action) in content


def test_opening_marks_read_and_redirects_to_the_action(client, action, moderator, editor):
    notification = notify_moderator(action, moderator, editor)
    client.force_login(moderator)

    response = client.get(reverse('notifications_inbox_open', args=[notification.pk]))

    assert response.status_code == 302
    assert response.url == h.edit_url(action)
    notification.refresh_from_db()
    assert notification.read_at is not None


def test_opening_a_notification_from_another_plan_switches_to_it(client):
    active_plan, other_plan = PlanFactory.create(), PlanFactory.create()
    for plan in (active_plan, other_plan):
        ClientPlanFactory.create(plan=plan)
        h.enable_moderation(plan)
    user = UserFactory.create(selected_admin_plan=active_plan)
    PersonFactory.create(user=user, general_admin_plans=[active_plan, other_plan])
    action = ActionFactory.create(plan=other_plan)
    [notification] = notify([user], Type.ACTION_SUBMITTED, action, plan=other_plan)
    client.force_login(user)

    response = client.get(reverse('notifications_inbox_open', args=[notification.pk]))
    assert response.url == h.edit_url(action)
    response = client.get(response.url)
    response = client.get(response.url)

    assert response.url == h.edit_url(action)
    assert client.get(response.url).status_code == 200
    user.refresh_from_db()
    assert user.get_active_admin_plan() == other_plan


def test_opening_a_deleted_object_says_it_is_gone(client, action, moderator, editor):
    other_action = ActionFactory.create(plan=action.plan)
    notification = notify_moderator(other_action, moderator, editor)
    title = str(other_action)
    other_action.delete()
    client.force_login(moderator)

    response = client.get(reverse('notifications_inbox_open', args=[notification.pk]), follow=True)

    assert response.redirect_chain[-1][0] == reverse('notifications_inbox')
    assert h.message_texts(response) == [f'"{title}" is no longer available.']


def test_cannot_open_someone_elses_notification(client, action, moderator, editor):
    notification = notify_moderator(action, moderator, editor)
    client.force_login(editor)

    response = client.get(reverse('notifications_inbox_open', args=[notification.pk]))

    assert response.status_code == 404


def test_mark_all_read(client, action, moderator, editor):
    notify_moderator(action, moderator, editor)
    notify_moderator(action, moderator, editor)
    client.force_login(moderator)

    client.post(reverse('notifications_inbox_mark_all_read'))

    assert not InboxNotification.objects.filter(recipient=moderator).unread().exists()


def test_front_page_and_sidebar_show_unread(client, action, moderator, editor):
    notify_moderator(action, moderator, editor)
    client.force_login(moderator)

    content = client.get(reverse('wagtailadmin_home')).content.decode()

    assert 'Unread notifications' in content
    assert '<span class="inbox-summary__count" aria-hidden="true">1</span>' in content
    assert 'data-inbox-unread' in content
    assert '1 new notification' in content
    assert '"inbox"' in sidebar_props(content)


def test_nothing_shown_without_unread(client, action, moderator):
    client.force_login(moderator)

    content = client.get(reverse('wagtailadmin_home')).content.decode()

    assert 'Unread notifications' not in content
    assert 'data-inbox-unread' not in content
    assert 'data-inbox-link' in content
    assert '"inbox"' in sidebar_props(content)


def test_inbox_is_off_without_the_moderation_ui(client, settings, moderator):
    settings.ENABLE_ACTION_MODERATION_UI = False
    client.force_login(moderator)

    assert client.get(reverse('notifications_inbox')).status_code == 404
    assert client.get(reverse('notifications_inbox_unread_count')).status_code == 404
    content = client.get(reverse('wagtailadmin_home')).content.decode()
    assert 'data-inbox-link' not in content
    assert '"inbox"' not in sidebar_props(content)


def test_mark_one_read(client, action, moderator, editor):
    first = notify_moderator(action, moderator, editor)
    second = notify_moderator(action, moderator, editor)
    client.force_login(moderator)

    response = client.post(reverse('notifications_inbox_mark_read', args=[first.pk]), {'p': '1'})

    assert response.url == reverse('notifications_inbox') + '?p=1'
    assert list(InboxNotification.objects.filter(recipient=moderator).unread()) == [second]


def test_delete_one(client, action, moderator, editor):
    deleted = notify_moderator(action, moderator, editor)
    kept = notify_moderator(action, moderator, editor)
    client.force_login(moderator)

    client.post(reverse('notifications_inbox_delete', args=[deleted.pk]))

    rows = client.get(reverse('notifications_inbox')).context['rows']
    assert [n for n, _ in rows] == [kept]


def test_delete_all_read_keeps_unread(client, action, moderator, editor):
    read = notify_moderator(action, moderator, editor)
    unread = notify_moderator(action, moderator, editor)
    client.force_login(moderator)
    client.post(reverse('notifications_inbox_mark_read', args=[read.pk]))

    client.post(reverse('notifications_inbox_delete_read'))

    assert list(InboxNotification.objects.filter(recipient=moderator)) == [unread]


def test_cannot_change_someone_elses_notification(client, action, moderator, editor):
    notification = notify_moderator(action, moderator, editor)
    client.force_login(editor)

    client.post(reverse('notifications_inbox_mark_read', args=[notification.pk]))
    client.post(reverse('notifications_inbox_delete', args=[notification.pk]))
    client.post(reverse('notifications_inbox_delete_read'))

    notification.refresh_from_db()
    assert notification.read_at is None


def test_read_and_unread_look_different(client, action, moderator, editor):
    read = notify_moderator(action, moderator, editor)
    notify_moderator(action, moderator, editor)
    client.force_login(moderator)
    client.post(reverse('notifications_inbox_mark_read', args=[read.pk]))

    content = client.get(reverse('notifications_inbox')).content.decode()

    assert content.count('inbox__item--unread') == 1
    assert content.count('inbox__item--read') == 1
    assert content.count('aria-label="Delete"') == 2
    assert content.count('aria-label="Mark as read"') == 1
    assert content.count('aria-describedby="inbox-message-') == 3


def test_no_inbox_without_moderation(client):
    action = ActionFactory.create(plan=PlanFactory.create())
    user = h.make_moderator(action)
    client.force_login(user)

    assert 'data-inbox-link' not in client.get(reverse('wagtailadmin_home')).content.decode()


def test_no_inbox_with_in_app_switched_off_everywhere(client, action, moderator):
    for kind in InboxNotification.Type:
        NotificationPreference.objects.create(user=moderator, kind=kind, in_app=False)
    client.force_login(moderator)

    assert 'data-inbox-link' not in client.get(reverse('wagtailadmin_home')).content.decode()


def test_inbox_stays_with_in_app_on_for_one_type(client, action, moderator):
    for kind in InboxNotification.Type:
        NotificationPreference.objects.create(user=moderator, kind=kind, in_app=kind == Type.ACTION_APPROVED)
    client.force_login(moderator)

    assert 'data-inbox-link' in client.get(reverse('wagtailadmin_home')).content.decode()


def test_existing_notifications_keep_the_inbox(client, action, moderator, editor):
    notify_moderator(action, moderator, editor)
    for kind in InboxNotification.Type:
        NotificationPreference.objects.create(user=moderator, kind=kind, in_app=False)
    client.force_login(moderator)

    assert 'data-inbox-link' in client.get(reverse('wagtailadmin_home')).content.decode()

    InboxNotification.objects.filter(recipient=moderator).delete()

    assert 'data-inbox-link' not in client.get(reverse('wagtailadmin_home')).content.decode()


def test_existing_notifications_keep_the_inbox_without_a_role(client, action, editor):
    outsider = h.make_plan_admin(PlanFactory.create())
    notify([outsider], Type.ACTION_SUBMITTED, action, plan=action.plan, actor=editor)
    client.force_login(outsider)

    assert 'data-inbox-link' in client.get(reverse('wagtailadmin_home')).content.decode()
