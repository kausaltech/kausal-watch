"""The comment in an action's status panel while it waits for the changes a reviewer requested."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from actions.tests import action_admin_helpers as h
from actions.tests.factories import ActionFactory, PlanFactory

if TYPE_CHECKING:
    from actions.models import Action, Plan
    from users.models import User

pytestmark = pytest.mark.django_db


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


def edit_page(client, user: User, action: Action) -> str:
    response = h.get_edit_page(client, user, action)
    assert response.status_code == 200
    return response.content.decode()


def request_changes(client, editor: User, moderator: User, action: Action, comment: str) -> None:
    h.post_edit(client, editor, action, 'submit', name='Draft name')
    h.post_workflow_action(client, moderator, action, 'reject', {'comment': comment})


OPENS_STATUS_PANEL = "dispatchEvent(new Event('open'))"


def test_status_panel_shows_the_comment_and_who_requested_it(client, action, editor, moderator):
    request_changes(client, editor, moderator, action, 'Please fix the name')

    html = edit_page(client, editor, action)

    assert 'changes-requested__comment' in html
    assert 'Please fix the name' in html
    assert '<span class="w-sr-only">Comment: </span>' in html
    assert f'by {moderator.get_full_name()}' in html


def test_without_a_comment_only_who_requested_it(client, action, editor, moderator):
    request_changes(client, editor, moderator, action, '')

    html = edit_page(client, editor, action)

    assert 'changes-requested__comment' not in html
    assert 'icon-comment ' not in html
    assert f'by {moderator.get_full_name()}' in html


def test_status_panel_opens_by_itself(client, action, editor, moderator):
    request_changes(client, editor, moderator, action, 'Please fix the name')

    assert OPENS_STATUS_PANEL in edit_page(client, editor, action)


def test_gone_after_resubmitting(client, action, editor, moderator):
    request_changes(client, editor, moderator, action, 'Please fix the name')

    h.post_edit(client, editor, action, 'submit', name='Fixed name')

    html = edit_page(client, editor, action)
    assert 'changes-requested__comment' not in html
    assert OPENS_STATUS_PANEL not in html


def test_not_shown_while_in_review(client, action, editor):
    h.post_edit(client, editor, action, 'submit', name='Draft name')

    html = edit_page(client, editor, action)
    assert 'changes-requested__comment' not in html
    assert OPENS_STATUS_PANEL not in html


def test_not_shown_without_the_moderation_ui(client, settings, action, editor, moderator):
    request_changes(client, editor, moderator, action, 'Please fix the name')
    settings.ENABLE_ACTION_MODERATION_UI = False

    html = edit_page(client, editor, action)
    assert 'changes-requested__comment' not in html
    assert OPENS_STATUS_PANEL not in html
