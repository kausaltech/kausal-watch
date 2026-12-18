"""The action table's flows end to end through GraphQL: save drafts, submit them, moderate and publish them."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from wagtail.admin.utils import get_user_display_name

import pytest

from kausal_common.strawberry.mutations import OP_INFO_FRAGMENT

from actions.models import Action, ActionContactPerson
from actions.tests import action_admin_helpers as h
from actions.tests.factories import ActionFactory, ActionTaskFactory, PlanFactory

if TYPE_CHECKING:
    from actions.models import Plan
    from users.models import User

pytestmark = pytest.mark.django_db

TABLE = """
query($plan: ID!, $version: ActionTableVersion!) {
    actionTable(plan: $plan, version: $version) {
        id latestRevisionId name hasUnsentChanges inReview readOnlyReason canChange canSubmit canPublish
        lastEditedBy lastEditedByMe submittedBy submittedByMe
        tasks { id name }
    }
}
"""

UPDATE = (
    """
    mutation($planId: ID!, $actions: [ActionUpdateInput!]!) {
        action {
            updateActions(planId: $planId, actions: $actions) {
                ... on BulkUpdateActionsResult { ids outdatedIds }
                ... OpInfo
            }
        }
    }
"""
    + OP_INFO_FRAGMENT
)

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
                ... on PublishActionsResult { ids }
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


class Table:
    def __init__(self, client, graphql_client_query, plan: Plan):
        self.client = client
        self.graphql_client_query = graphql_client_query
        self.plan = plan

    def _run(self, user: User, query: str, **variables: Any) -> dict[str, Any]:
        self.client.force_login(user)
        response = self.graphql_client_query(query, variables=variables)
        assert 'errors' not in response, response['errors']
        return response['data']

    def rows(self, user: User, version: str = 'DRAFT') -> dict[int, dict[str, Any]]:
        data = self._run(user, TABLE, plan=self.plan.identifier, version=version)
        return {int(row['id']): row for row in data['actionTable']}

    def save(self, user: User, action: Action, **changes: Any) -> dict[str, Any]:
        row = self.rows(user)[action.pk]
        changes = {'id': str(action.pk), 'baseRevisionId': row['latestRevisionId'], **changes}
        return self._run(user, UPDATE, planId=str(self.plan.pk), actions=[changes])['action']['updateActions']

    def submit(self, user: User, *actions: Action) -> dict[str, Any]:
        ids = [action.pk for action in actions]
        return self._run(user, SUBMIT, planId=self.plan.identifier, actionIds=ids)['action']['submitActionsForReview']

    def publish(self, user: User, *actions: Action) -> dict[str, Any]:
        ids = [action.pk for action in actions]
        return self._run(user, PUBLISH, planId=self.plan.identifier, actionIds=ids)['action']['publishActions']


@pytest.fixture
def table(client, graphql_client_query, plan) -> Table:
    return Table(client, graphql_client_query, plan)


def moderate(action: Action, moderator: User, decision: str) -> None:
    state = Action.objects.get(pk=action.pk).current_workflow_state
    assert state is not None
    task_state = state.current_task_state
    assert task_state is not None
    task_state.task.specific.on_action(task_state, moderator, decision)


def test_editor_saves_and_submits_and_a_moderator_approves(plan, table):
    action = ActionFactory.create(plan=plan, name='Live')
    task = ActionTaskFactory.create(action=action, name='Task')
    editor = h.make_contact_person(action)
    moderator = h.make_moderator(action)

    result = table.save(editor, action, name='Edited', tasks=[{'id': str(task.pk), 'name': 'Task edited'}])
    assert result['ids'] == [str(action.pk)]

    row = table.rows(editor)[action.pk]
    assert row['name'] == 'Edited'
    assert [t['name'] for t in row['tasks']] == ['Task edited']
    assert row['hasUnsentChanges']
    assert row['canSubmit']
    assert not row['canPublish']
    assert row['lastEditedByMe']
    published = table.rows(editor, 'PUBLISHED')[action.pk]
    assert published['name'] == 'Live'
    assert [t['name'] for t in published['tasks']] == ['Task']

    assert table.submit(editor, action)['ids'] == [str(action.pk)]

    row = table.rows(editor)[action.pk]
    assert row['inReview']
    assert row['readOnlyReason'] == 'IN_REVIEW'
    assert not row['canChange']
    assert row['submittedByMe']
    moderator_row = table.rows(moderator)[action.pk]
    assert moderator_row['submittedBy'] == get_user_display_name(editor)
    assert not moderator_row['submittedByMe']

    moderate(action, moderator, 'approve')

    published = table.rows(editor, 'PUBLISHED')[action.pk]
    assert published['name'] == 'Edited'
    assert [t['name'] for t in published['tasks']] == ['Task edited']
    row = table.rows(editor)[action.pk]
    assert not row['inReview']
    assert not row['hasUnsentChanges']
    assert row['readOnlyReason'] is None


def test_an_action_in_review_cannot_be_saved_from_the_table(plan, table):
    action = ActionFactory.create(plan=plan, name='Live')
    editor = h.make_contact_person(action)
    table.save(editor, action, name='Submitted')
    table.submit(editor, action)

    result = table.save(editor, action, name='Sneaked in')

    assert result['messages'][0]['kind'] == 'PERMISSION'
    assert table.rows(editor)[action.pk]['name'] == 'Submitted'


def test_changes_requested_hand_the_draft_back_to_the_editor(plan, table):
    action = ActionFactory.create(plan=plan, name='Live')
    editor = h.make_contact_person(action)
    moderator = h.make_moderator(action)
    table.save(editor, action, name='First try')
    table.submit(editor, action)

    moderate(action, moderator, 'reject')

    row = table.rows(editor)[action.pk]
    assert not row['inReview']
    assert row['canChange']
    assert row['hasUnsentChanges']
    assert row['canSubmit']
    table.save(editor, action, name='Second try')
    assert table.submit(editor, action)['ids'] == [str(action.pk)]
    moderate(action, moderator, 'approve')
    assert table.rows(editor, 'PUBLISHED')[action.pk]['name'] == 'Second try'


def test_the_first_of_two_steps_leaves_the_action_in_review(table):
    plan = PlanFactory.create()
    h.enable_moderation(plan, task_count=2)
    table.plan = plan
    action = ActionFactory.create(plan=plan, name='Live')
    editor = h.make_contact_person(action)
    moderator = h.make_moderator(action)
    table.save(editor, action, name='Edited')
    table.submit(editor, action)

    moderate(action, moderator, 'approve')

    assert table.rows(editor)[action.pk]['inReview']
    assert table.rows(editor, 'PUBLISHED')[action.pk]['name'] == 'Live'

    moderate(action, moderator, 'approve')

    assert not table.rows(editor)[action.pk]['inReview']
    assert table.rows(editor, 'PUBLISHED')[action.pk]['name'] == 'Edited'


def test_plan_admin_saves_and_publishes_without_moderation(plan, table):
    action = ActionFactory.create(plan=plan, name='Live')
    admin = h.plan_admin_for(action)

    table.save(admin, action, name='Edited')
    row = table.rows(admin)[action.pk]
    assert row['canPublish']
    assert table.publish(admin, action)['ids'] == [str(action.pk)]

    assert table.rows(admin, 'PUBLISHED')[action.pk]['name'] == 'Edited'
    assert not table.rows(admin)[action.pk]['hasUnsentChanges']


def test_editor_sees_others_drafts_but_cannot_submit_them(plan, table):
    own = ActionFactory.create(plan=plan)
    other = ActionFactory.create(plan=plan, name='Live')
    editor = h.make_contact_person(own)
    admin = h.plan_admin_for(other)
    table.save(admin, other, name='Admin draft')

    row = table.rows(editor)[other.pk]
    assert row['name'] == 'Admin draft'
    assert row['readOnlyReason'] == 'NOT_PERMITTED'
    assert not row['canSubmit']
    assert row['lastEditedBy'] == get_user_display_name(admin)
    assert not row['lastEditedByMe']
    assert table.rows(editor)[own.pk]['readOnlyReason'] is None

    result = table.submit(editor, other)

    assert result['messages'][0]['kind'] == 'PERMISSION'
    assert not Action.objects.get(pk=other.pk).workflow_in_progress


def test_submitting_a_batch_reaches_every_action(plan, table):
    first = ActionFactory.create(plan=plan)
    second = ActionFactory.create(plan=plan)
    editor = h.make_contact_person(first)
    ActionContactPerson.objects.create(action=second, person=editor.person, role='editor')
    table.save(editor, first, name='First')
    table.save(editor, second, name='Second')

    table.submit(editor, first, second)

    rows = table.rows(editor)
    assert rows[first.pk]['inReview']
    assert rows[second.pk]['inReview']
