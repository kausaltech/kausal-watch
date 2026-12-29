"""Sending drafts for review, publishing them and moving actions through GraphQL."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.contrib.contenttypes.models import ContentType
from django.urls import reverse
from wagtail.models import WorkflowState

import pytest

from kausal_common.strawberry.mutations import OP_INFO_FRAGMENT

from actions.drafts import UNCHANGED, ActionChanges, AttributeChange, save_action_changes
from actions.models import Action, ActionContactPerson, AttributeType, Plan
from actions.models.attributes import AttributeText
from actions.tests import action_admin_helpers as h
from actions.tests.factories import ActionContactFactory, ActionFactory, AttributeTypeFactory, PlanFactory
from audit_logging.models import PlanScopedModelLogEntry
from content.models import PlanTerm
from notifications.models import InboxNotification

if TYPE_CHECKING:
    from datetime import datetime

    from users.models import User

pytestmark = pytest.mark.django_db

SUBMIT = (
    """
    mutation($planId: ID!, $actionIds: [ID!]!) {
        action {
            submitActionsForReview(planId: $planId, actionIds: $actionIds) {
                ... on SubmitActionsResult { ids }
                ... OpInfo
            }
        }
    }
"""
    + OP_INFO_FRAGMENT
)

PUBLISH = (
    """
    mutation($planId: ID!, $actionIds: [ID!]!) {
        action {
            publishActions(planId: $planId, actionIds: $actionIds) {
                ... on PublishActionsResult { ids notPublished { actionId attributeTypeIds } }
                ... OpInfo
            }
        }
    }
"""
    + OP_INFO_FRAGMENT
)

MOVE = (
    """
    mutation($planId: ID!, $actionId: ID!, $afterActionId: ID) {
        action {
            moveAction(planId: $planId, actionId: $actionId, afterActionId: $afterActionId) {
                ... on MoveActionResult { id }
                ... OpInfo
            }
        }
    }
"""
    + OP_INFO_FRAGMENT
)


@pytest.fixture
def plan() -> Plan:
    plan = PlanFactory.create()
    h.enable_moderation(plan)
    return plan


@pytest.fixture
def run(graphql_client_query, client):
    def run(user: User, mutation: str, field: str, **variables: Any) -> dict[str, Any]:
        client.force_login(user)
        response = graphql_client_query(mutation, variables=variables)
        assert 'errors' not in response, response['errors']
        return response['data']['action'][field]

    return run


def save(user: User, action: Action, **changes: Any) -> None:
    save_action_changes(user, action.plan, [ActionChanges(action.pk, UNCHANGED, **changes)])


def live(action: Action) -> Action:
    return Action.objects.get(pk=action.pk)


def test_editor_sends_drafts_for_review(plan, run):
    first = ActionFactory.create(plan=plan)
    second = ActionFactory.create(plan=plan)
    editor = h.make_contact_person(first)
    ActionContactPerson.objects.create(action=second, person=editor.person, role='editor')
    save(editor, first, fields={'name': 'First'})
    save(editor, second, fields={'name': 'Second'})

    result = run(editor, SUBMIT, 'submitActionsForReview', planId=plan.identifier, actionIds=[first.pk, second.pk])

    assert result['ids'] == [str(first.pk), str(second.pk)]
    assert live(first).workflow_in_progress
    assert live(second).workflow_in_progress


def test_submit_rejects_the_batch_if_one_action_cannot_be_sent(plan, run):
    changed = ActionFactory.create(plan=plan)
    unchanged = ActionFactory.create(plan=plan)
    editor = h.make_contact_person(changed)
    ActionContactPerson.objects.create(action=unchanged, person=editor.person, role='editor')
    save(editor, changed, fields={'name': 'Changed'})

    result = run(editor, SUBMIT, 'submitActionsForReview', planId=plan.identifier, actionIds=[changed.pk, unchanged.pk])

    assert result['messages'][0]['kind'] == 'VALIDATION'
    assert not live(changed).workflow_in_progress


def test_resubmitting_after_changes_were_requested_resumes_the_workflow(plan, run):
    action = ActionFactory.create(plan=plan)
    editor = h.make_contact_person(action)
    save(editor, action, fields={'name': 'First try'})
    run(editor, SUBMIT, 'submitActionsForReview', planId=plan.identifier, actionIds=[action.pk])
    state = live(action).current_workflow_state
    assert state is not None
    task_state = state.current_task_state
    assert task_state is not None
    task_state.task.specific.on_action(task_state, h.make_moderator(action), 'reject')
    save(editor, action, fields={'name': 'Second try'})

    run(editor, SUBMIT, 'submitActionsForReview', planId=plan.identifier, actionIds=[action.pk])

    states = WorkflowState.objects.filter(base_content_type=ContentType.objects.get_for_model(Action), object_id=str(action.pk))
    assert states.count() == 1
    assert live(action).workflow_in_progress


def test_only_publishers_publish(plan, run):
    action = ActionFactory.create(plan=plan, name='Live')
    editor = h.make_contact_person(action)
    save(editor, action, fields={'name': 'Draft'})

    result = run(editor, PUBLISH, 'publishActions', planId=plan.identifier, actionIds=[action.pk])
    assert result['messages'][0]['kind'] == 'PERMISSION'
    assert live(action).name == 'Live'

    result = run(h.plan_admin_for(action), PUBLISH, 'publishActions', planId=plan.identifier, actionIds=[action.pk])
    assert result['ids'] == [str(action.pk)]
    assert live(action).name == 'Draft'
    assert not live(action).has_unpublished_changes


def test_publish_commits_the_draft_attribute_values(plan, run):
    action = ActionFactory.create(plan=plan)
    text = AttributeTypeFactory.create(
        scope=plan, object_content_type=ContentType.objects.get_for_model(Action), format=AttributeType.AttributeFormat.TEXT
    )
    admin = h.plan_admin_for(action)
    save(admin, action, attributes=[AttributeChange(text.pk, text='Published')])

    run(admin, PUBLISH, 'publishActions', planId=plan.identifier, actionIds=[action.pk])

    assert AttributeText.objects.get(type=text, object_id=action.pk).text == 'Published'
    assert not live(action).has_unpublished_changes


def test_publish_leaves_out_a_draft_with_fields_the_publisher_may_not_publish(plan, run):
    action = ActionFactory.create(plan=plan)
    other = ActionFactory.create(plan=plan)
    admins_only = AttributeTypeFactory.create(
        scope=plan,
        object_content_type=ContentType.objects.get_for_model(Action),
        format=AttributeType.AttributeFormat.TEXT,
        instances_editable_by=AttributeType.EditableBy.PLAN_ADMINS,
    )
    admin = h.plan_admin_for(action)
    save(admin, action, fields={'name': 'Drafted'}, attributes=[AttributeChange(admins_only.pk, text='By an admin')])
    save(admin, other, fields={'name': 'Other drafted'})
    moderator = h.make_moderator(action)
    ActionContactFactory.create(action=other, person=moderator.person, role=ActionContactPerson.Role.MODERATOR)

    result = run(moderator, PUBLISH, 'publishActions', planId=plan.identifier, actionIds=[action.pk, other.pk])

    assert result['ids'] == [str(other.pk)]
    assert result['notPublished'] == [{'actionId': str(action.pk), 'attributeTypeIds': [str(admins_only.pk)]}]
    assert live(action).has_unpublished_changes
    assert live(action).get_latest_revision_as_object().name == 'Drafted'
    assert not AttributeText.objects.filter(type=admins_only, object_id=action.pk).exists()
    assert live(other).name == 'Other drafted'


def order_of(plan: Plan) -> list[int]:
    return list(plan.actions.order_by('order').values_list('pk', flat=True))


def test_move_action_changes_the_live_order(plan, run):
    first, second, third = (ActionFactory.create(plan=plan) for _ in range(3))
    moderator = h.make_moderator(third)
    ActionContactPerson.objects.create(action=second, person=moderator.person, role='moderator')
    save(moderator, third, fields={'name': 'Drafted'})

    run(moderator, MOVE, 'moveAction', planId=plan.identifier, actionId=third.pk, afterActionId=first.pk)

    assert order_of(plan) == [first.pk, third.pk, second.pk]
    assert live(third).get_latest_revision_as_object().name == 'Drafted'


def test_move_action_needs_the_right_to_change_it(plan, run):
    first, second = (ActionFactory.create(plan=plan) for _ in range(2))
    editor = h.make_contact_person(first)

    result = run(editor, MOVE, 'moveAction', planId=plan.identifier, actionId=second.pk, afterActionId=None)

    assert result['messages'][0]['kind'] == 'PERMISSION'


def test_moving_needs_no_moderation(plan, run):
    first, second = (ActionFactory.create(plan=plan) for _ in range(2))
    editor = h.make_contact_person(second)
    ActionContactPerson.objects.create(action=first, person=editor.person, role='editor')

    result = run(editor, MOVE, 'moveAction', planId=plan.identifier, actionId=second.pk, afterActionId=None)

    assert result['messages'][0]['kind'] == 'PERMISSION'
    assert order_of(plan) == [first.pk, second.pk]


def test_moving_may_not_shift_an_action_the_user_may_not_change(run):
    plan = PlanFactory.create()
    first, second, third = (ActionFactory.create(plan=plan) for _ in range(3))
    editor = h.make_contact_person(first)
    ActionContactPerson.objects.create(action=third, person=editor.person, role='editor')

    refused = run(editor, MOVE, 'moveAction', planId=plan.identifier, actionId=first.pk, afterActionId=third.pk)
    run(editor, MOVE, 'moveAction', planId=plan.identifier, actionId=third.pk, afterActionId=second.pk)

    assert refused['messages'][0]['kind'] == 'PERMISSION'
    assert order_of(plan) == [first.pk, second.pk, third.pk]


def test_moving_logs_an_edit_of_each_shifted_action(run):
    plan = PlanFactory.create()
    first, second, third, fourth = (ActionFactory.create(plan=plan) for _ in range(4))
    admin = h.make_plan_admin(plan)

    run(admin, MOVE, 'moveAction', planId=plan.identifier, actionId=first.pk, afterActionId=third.pk)

    edited = PlanScopedModelLogEntry.objects.filter(action='wagtail.edit', content_type=ContentType.objects.get_for_model(Action))
    assert sorted(int(pk) for pk in edited.values_list('object_id', flat=True)) == sorted([first.pk, second.pk, fourth.pk])


@pytest.fixture
def two_drafts(plan) -> tuple[Action, Action, User]:
    first = ActionFactory.create(plan=plan, name='First')
    second = ActionFactory.create(plan=plan, name='Second')
    editor = h.make_contact_person(first)
    ActionContactPerson.objects.create(action=second, person=editor.person, role='editor')
    save(editor, first, fields={'name': 'First draft'})
    save(editor, second, fields={'name': 'Second draft'})
    return first, second, editor


def test_a_batch_gives_each_recipient_one_notification(settings, mailoutbox, plan, run, two_drafts):
    settings.ENABLE_ACTION_MODERATION_UI = True
    first, second, editor = two_drafts
    both = h.make_moderator(first)
    ActionContactPerson.objects.create(action=second, person=both.person, role='moderator')
    only_second = h.make_moderator(second)

    run(editor, SUBMIT, 'submitActionsForReview', planId=plan.identifier, actionIds=[first.pk, second.pk])

    notifications = {n.recipient: n for n in InboxNotification.objects.all()}
    assert set(notifications) == {editor, both, only_second}
    assert notifications[editor].type == InboxNotification.Type.ACTION_SUBMISSION_RECEIVED
    assert [i['id'] for i in notifications[editor].items] == [first.pk, second.pk]
    assert notifications[both].type == InboxNotification.Type.ACTION_SUBMITTED
    assert [i['id'] for i in notifications[both].items] == [first.pk, second.pk]
    assert notifications[only_second].object_id == str(second.pk)
    assert notifications[only_second].items == []
    assert sorted(m.to[0] for m in mailoutbox) == sorted([editor.email, both.email, only_second.email])
    email = next(m for m in mailoutbox if m.to == [both.email])
    assert f'notification={notifications[both].pk}' in email.body
    assert email.body.count('/actions/') >= 2


def test_batch_emails_use_the_plan_word_for_actions(settings, mailoutbox, plan, run, two_drafts):
    settings.ENABLE_ACTION_MODERATION_UI = True
    first, second, editor = two_drafts
    reviewer = h.make_moderator(first)
    ActionContactPerson.objects.create(action=second, person=reviewer.person, role='moderator')
    forms = {'sg': 'project', 'pl': 'projects'}
    PlanTerm.objects.create(plan=plan, concept='action', language=plan.primary_language, forms=forms)

    run(editor, SUBMIT, 'submitActionsForReview', planId=plan.identifier, actionIds=[first.pk, second.pk])

    for user in (editor, reviewer):
        [email] = [m for m in mailoutbox if m.to == [user.email]]
        assert '2 projects' in email.subject
        assert '2 projects' in email.body


def test_a_single_action_is_notified_as_from_the_form(settings, mailoutbox, plan, run):
    settings.ENABLE_ACTION_MODERATION_UI = True
    action = ActionFactory.create(plan=plan)
    editor = h.make_contact_person(action)
    moderator = h.make_moderator(action)
    save(editor, action, fields={'name': 'Draft'})

    run(editor, SUBMIT, 'submitActionsForReview', planId=plan.identifier, actionIds=[action.pk])

    notification = InboxNotification.objects.get(recipient=moderator)
    assert notification.object_id == str(action.pk)
    assert notification.items == []


def test_a_batch_notification_opens_each_listed_action(settings, client, plan, run, two_drafts):
    settings.ENABLE_ACTION_MODERATION_UI = True
    first, second, editor = two_drafts
    moderator = h.make_moderator(first)
    ActionContactPerson.objects.create(action=second, person=moderator.person, role='moderator')
    run(editor, SUBMIT, 'submitActionsForReview', planId=plan.identifier, actionIds=[first.pk, second.pk])
    notification = InboxNotification.objects.get(recipient=moderator)
    client.force_login(moderator)

    inbox = client.get(reverse('notifications_inbox')).content.decode()
    opened = client.get(reverse('notifications_inbox_open', args=[notification.pk]) + f'?item={second.pk}')

    assert 'and 1 other' in inbox
    assert opened.status_code == 302
    assert f'/{second.pk}/' in opened['Location']
    assert client.get(reverse('notifications_inbox_open', args=[notification.pk])).status_code == 404


def invalidated_at(plan: Plan) -> datetime:
    return Plan.objects.get(pk=plan.pk).cache_invalidated_at


@pytest.mark.parametrize('operation', ['publish', 'move'])
def test_publishing_and_moving_clear_the_public_cache(plan, run, operation, django_capture_on_commit_callbacks):
    first = ActionFactory.create(plan=plan)
    second = ActionFactory.create(plan=plan)
    admin = h.make_plan_admin(plan)
    save(admin, first, fields={'name': 'Draft'})
    before = invalidated_at(plan)

    with django_capture_on_commit_callbacks(execute=True):
        if operation == 'publish':
            run(admin, PUBLISH, 'publishActions', planId=plan.identifier, actionIds=[first.pk])
        else:
            run(admin, MOVE, 'moveAction', planId=plan.identifier, actionId=first.pk, afterActionId=second.pk)

    assert invalidated_at(plan) > before
