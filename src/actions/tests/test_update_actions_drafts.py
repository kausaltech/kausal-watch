"""`updateActions` saves through the draft layer: drafts on moderated plans, conflicts per action, tasks in the same save."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any

from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from wagtail.models import Revision

import pytest

from kausal_common.strawberry.mutations import OP_INFO_FRAGMENT

from actions.models import Action, ActionContactPerson, AttributeType, Plan
from actions.models.attributes import AttributeNumericValue
from actions.tests import action_admin_helpers as h
from actions.tests.factories import (
    ActionFactory,
    ActionStatusFactory,
    ActionTaskFactory,
    AttributeTypeFactory,
    CategoryFactory,
    CategoryTypeFactory,
    PlanFactory,
)
from audit_logging.models import PlanScopedModelLogEntry
from people.tests.factories import PersonFactory

if TYPE_CHECKING:
    from datetime import datetime

    from users.models import User

pytestmark = pytest.mark.django_db

UPDATE_ACTIONS = (
    """
    mutation($planId: ID!, $actions: [ActionUpdateInput!]!) {
        action {
            updateActions(planId: $planId, actions: $actions) {
                ... on BulkUpdateActionsResult {
                    count
                    ids
                    revisions { actionId revisionId }
                    outdatedIds
                }
                ... OpInfo
            }
        }
    }
"""
    + OP_INFO_FRAGMENT
)


@pytest.fixture
def plan() -> Plan:
    return PlanFactory.create()


@pytest.fixture
def superuser(plan: Plan, client) -> User:
    user = h.make_superuser(plan)
    client.force_login(user)
    return user


def update(graphql_client_query_data, plan: Plan, *actions: dict[str, Any]) -> dict[str, Any]:
    data = graphql_client_query_data(UPDATE_ACTIONS, variables={'planId': str(plan.pk), 'actions': list(actions)})
    return data['action']['updateActions']


def base(action: Action) -> str | None:
    action.refresh_from_db()
    return None if action.latest_revision_id is None else str(action.latest_revision_id)


def draft(action: Action) -> Action:
    return Action.objects.get(pk=action.pk).get_latest_revision_as_object()


@pytest.mark.usefixtures('superuser')
def test_moderated_plan_saves_into_the_draft(graphql_client_query_data, plan):
    h.enable_moderation(plan)
    action = ActionFactory.create(plan=plan, name='Live')

    result = update(graphql_client_query_data, plan, {'id': str(action.pk), 'baseRevisionId': base(action), 'name': 'Draft'})

    action.refresh_from_db()
    assert action.name == 'Live'
    assert action.has_unpublished_changes
    assert draft(action).name == 'Draft'
    assert result['revisions'] == [{'actionId': str(action.pk), 'revisionId': str(action.latest_revision_id)}]
    assert result['outdatedIds'] == []


@pytest.mark.usefixtures('superuser')
@pytest.mark.parametrize('published_before', [False, True], ids=['never published', 'published'])
def test_without_moderation_a_leftover_draft_is_ignored_and_replaced(graphql_client_query_data, plan, published_before):
    action = ActionFactory.create(plan=plan, name='Live', official_name='Live official')
    if published_before:
        action.save_revision()
    h.enable_moderation(plan)
    draft_version = Action.objects.get(pk=action.pk)
    draft_version.name = 'Draft'
    draft_version.official_name = 'Draft official'
    draft_version.save_revision()
    plan.features.moderation_workflow = None
    plan.features.save()

    table = graphql_client_query_data(
        'query($plan: ID!) { actionTable(plan: $plan, version: DRAFT) { id name hasUnsentChanges } }',
        variables={'plan': plan.identifier},
    )['actionTable']
    assert table == [{'id': str(action.pk), 'name': 'Live', 'hasUnsentChanges': False}]

    update(graphql_client_query_data, plan, {'id': str(action.pk), 'baseRevisionId': base(action), 'name': 'Mine'})

    action.refresh_from_db()
    assert (action.name, action.official_name) == ('Mine', 'Live official')
    assert not action.has_unpublished_changes


@pytest.mark.usefixtures('superuser')
def test_outdated_action_is_not_saved_and_the_others_are(graphql_client_query_data, plan):
    h.enable_moderation(plan)
    stale = ActionFactory.create(plan=plan, name='Stale')
    fresh = ActionFactory.create(plan=plan, name='Fresh')
    loaded_at = base(stale)
    stale.name = 'Someone else'
    stale.save_revision()

    result = update(
        graphql_client_query_data,
        plan,
        {'id': str(stale.pk), 'baseRevisionId': loaded_at, 'name': 'Mine'},
        {'id': str(fresh.pk), 'baseRevisionId': base(fresh), 'name': 'Mine too'},
    )

    assert result['outdatedIds'] == [str(stale.pk)]
    assert result['ids'] == [str(fresh.pk)]
    assert draft(stale).name == 'Someone else'
    assert draft(fresh).name == 'Mine too'


@pytest.mark.usefixtures('superuser')
def test_action_and_its_tasks_make_one_revision(graphql_client_query_data, plan):
    h.enable_moderation(plan)
    action = ActionFactory.create(plan=plan)
    kept = ActionTaskFactory.create(action=action, name='Kept')
    deleted = ActionTaskFactory.create(action=action, name='Deleted')
    revisions_before = Revision.objects.filter(object_id=str(action.pk)).count()
    due = timezone.localdate() + timedelta(days=30)

    update(
        graphql_client_query_data,
        plan,
        {
            'id': str(action.pk),
            'baseRevisionId': base(action),
            'name': 'Renamed',
            'tasks': [
                {'id': str(kept.pk), 'name': 'Kept and renamed'},
                {'name': 'New', 'dueAt': due.isoformat()},
            ],
            'deletedTaskIds': [str(deleted.pk)],
        },
    )

    assert Revision.objects.filter(object_id=str(action.pk)).count() == revisions_before + 1
    tasks = {task.name: task for task in draft(action).tasks.all()}
    assert set(tasks) == {'Kept and renamed', 'New'}
    assert tasks['New'].due_at == due
    assert set(action.tasks.values_list('name', flat=True)) == {'Kept', 'Deleted'}


@pytest.mark.usefixtures('superuser')
def test_new_inputs_are_saved(graphql_client_query_data, plan):
    action = ActionFactory.create(plan=plan)
    status = ActionStatusFactory.create(plan=plan)
    ct = CategoryTypeFactory.create(plan=plan, usable_for_actions=True, editable_for_actions=True)
    category = CategoryFactory.create(type=ct)
    action.categories.add(category)
    action.save()
    person = PersonFactory.create(organization=plan.organization)
    numeric = AttributeTypeFactory.create(
        scope=plan, object_content_type=ContentType.objects.get_for_model(Action), format=AttributeType.AttributeFormat.NUMERIC
    )

    update(
        graphql_client_query_data,
        plan,
        {
            'id': str(action.pk),
            'statusId': str(status.pk),
            'categories': [{'categoryTypeId': str(ct.pk), 'categoryIds': []}],
            'contactPersons': [{'personId': str(person.pk), 'role': ActionContactPerson.Role.MODERATOR.value}],
            'attributeValues': [{'attributeTypeId': numeric.identifier, 'value': {'numeric': {'value': 1.5}}}],
        },
    )

    action.refresh_from_db()
    assert action.status == status
    assert not Action.objects.get(pk=action.pk).categories.exists()
    assert list(action.contact_persons.values_list('person', 'role')) == [(person.pk, 'moderator')]
    assert AttributeNumericValue.objects.get(type=numeric, object_id=action.pk).value == 1.5


@pytest.mark.usefixtures('superuser')
def test_an_invalid_action_rejects_the_whole_batch(graphql_client_query, plan):
    valid = ActionFactory.create(plan=plan, name='Valid')
    invalid = ActionFactory.create(plan=plan, name='Invalid')

    response = graphql_client_query(
        UPDATE_ACTIONS,
        variables={
            'planId': str(plan.pk),
            'actions': [
                {'id': str(valid.pk), 'name': 'Changed'},
                {'id': str(invalid.pk), 'statusId': '999999'},
            ],
        },
    )

    assert response['data']['action']['updateActions']['messages'][0]['kind'] == 'VALIDATION'
    valid.refresh_from_db()
    assert valid.name == 'Valid'


@pytest.mark.usefixtures('superuser')
def test_errors_name_the_action_and_the_field(graphql_client_query, plan):
    action, other = ActionFactory.create(plan=plan), ActionFactory.create(plan=plan)

    response = graphql_client_query(
        UPDATE_ACTIONS,
        variables={'planId': str(plan.pk), 'actions': [{'id': str(action.pk), 'identifier': other.identifier}]},
    )

    message = response['data']['action']['updateActions']['messages'][0]
    assert message['field'] == f'{action.pk}.identifier'


CREATE_ACTION = (
    """
    mutation($input: ActionInput!) {
        action {
            createAction(input: $input) {
                ... on Action { id }
                ... OpInfo
            }
        }
    }
"""
    + OP_INFO_FRAGMENT
)

DELETE_ACTIONS = (
    """
    mutation($planId: ID!, $actionIds: [ID!]!) {
        action {
            deleteActions(planId: $planId, actionIds: $actionIds) {
                ... on DeleteActionsResult { ids }
                ... OpInfo
            }
        }
    }
"""
    + OP_INFO_FRAGMENT
)


def test_contact_person_saves_a_draft_of_their_own_action_only(graphql_client_query, client, plan):
    h.enable_moderation(plan)
    own = ActionFactory.create(plan=plan, name='Own')
    other = ActionFactory.create(plan=plan, name='Other')
    client.force_login(h.make_contact_person(own))

    response = graphql_client_query(
        UPDATE_ACTIONS, variables={'planId': str(plan.pk), 'actions': [{'id': str(own.pk), 'name': 'Changed'}]}
    )
    assert response['data']['action']['updateActions']['ids'] == [str(own.pk)]
    assert draft(own).name == 'Changed'
    own.refresh_from_db()
    assert own.name == 'Own'

    response = graphql_client_query(
        UPDATE_ACTIONS, variables={'planId': str(plan.pk), 'actions': [{'id': str(other.pk), 'name': 'Changed'}]}
    )
    assert response['data']['action']['updateActions']['messages'][0]['kind'] == 'PERMISSION'
    assert draft(other).name == 'Other'


def test_only_plan_admins_create_actions(graphql_client_query, client, plan):
    h.enable_moderation(plan)
    variables = {'input': {'planId': str(plan.pk), 'name': 'New', 'identifier': 'new'}}

    client.force_login(h.make_contact_person(ActionFactory.create(plan=plan)))
    response = graphql_client_query(CREATE_ACTION, variables=variables)
    assert 'errors' in response
    assert not plan.actions.filter(identifier='new').exists()

    plan_admin = h.make_plan_admin(plan)
    client.force_login(plan_admin)
    response = graphql_client_query(CREATE_ACTION, variables=variables)
    action = plan.actions.get(identifier='new')
    assert response['data']['action']['createAction']['id'] == str(action.pk)
    assert not action.has_unpublished_changes
    assert PlanScopedModelLogEntry.objects.filter(object_id=str(action.pk), action='wagtail.create').exists()


def test_only_plan_admins_delete_actions(graphql_client_query, client, plan):
    h.enable_moderation(plan)
    action = ActionFactory.create(plan=plan)
    variables = {'planId': str(plan.pk), 'actionIds': [str(action.pk)]}

    client.force_login(h.make_contact_person(action))
    response = graphql_client_query(DELETE_ACTIONS, variables=variables)
    assert response['data']['action']['deleteActions']['messages'][0]['kind'] == 'PERMISSION'
    assert Action.objects.filter(pk=action.pk).exists()

    client.force_login(h.make_plan_admin(plan))
    response = graphql_client_query(DELETE_ACTIONS, variables=variables)
    assert response['data']['action']['deleteActions']['ids'] == [str(action.pk)]
    assert not Action.objects.filter(pk=action.pk).exists()
    assert PlanScopedModelLogEntry.objects.filter(object_id=str(action.pk), action='wagtail.delete').exists()


def test_actions_cannot_be_deleted_while_locked(graphql_client_query, client, plan):
    plan.actions_locked = True
    plan.save()
    action = ActionFactory.create(plan=plan)
    client.force_login(h.make_plan_admin(plan))

    response = graphql_client_query(DELETE_ACTIONS, variables={'planId': str(plan.pk), 'actionIds': [str(action.pk)]})

    assert response['data']['action']['deleteActions']['messages'][0]['kind'] == 'PERMISSION'
    assert Action.objects.filter(pk=action.pk).exists()


CREATE_ACTIONS = (
    """
    mutation($planId: ID!, $actions: [NewActionInput!]!) {
        action {
            createActions(planId: $planId, actions: $actions) {
                ... on CreateActionsResult { ids }
                ... OpInfo
            }
        }
    }
"""
    + OP_INFO_FRAGMENT
)


@pytest.mark.usefixtures('superuser')
def test_errors_of_new_actions_name_their_place_and_the_field(graphql_client_query, plan):
    existing = ActionFactory.create(plan=plan)

    response = graphql_client_query(
        CREATE_ACTIONS,
        variables={
            'planId': str(plan.pk),
            'actions': [{'name': 'First', 'identifier': 'new-1'}, {'name': 'Second', 'identifier': existing.identifier}],
        },
    )

    assert response['data']['action']['createActions']['messages'][0]['field'] == 'new.1.identifier'


def test_create_actions_publishes_them_with_their_values_in_place(graphql_client_query, client, plan):
    h.enable_moderation(plan)
    first, second = ActionFactory.create(plan=plan), ActionFactory.create(plan=plan)
    status = ActionStatusFactory.create(plan=plan)
    numeric = AttributeTypeFactory.create(
        scope=plan, object_content_type=ContentType.objects.get_for_model(Action), format=AttributeType.AttributeFormat.NUMERIC
    )
    client.force_login(h.make_plan_admin(plan))

    response = graphql_client_query(
        CREATE_ACTIONS,
        variables={
            'planId': str(plan.pk),
            'actions': [
                {
                    'name': 'A',
                    'identifier': 'a',
                    'afterActionId': str(first.pk),
                    'statusId': str(status.pk),
                    'attributeValues': [{'attributeTypeId': numeric.identifier, 'value': {'numeric': {'value': 2.5}}}],
                },
                {'name': 'B', 'identifier': 'b', 'afterActionId': str(first.pk)},
                {'name': 'C', 'identifier': 'c'},
            ],
        },
    )

    ids = [int(pk) for pk in response['data']['action']['createActions']['ids']]
    a, b, c = (Action.objects.get(pk=pk) for pk in ids)
    assert list(plan.actions.order_by('order').values_list('pk', flat=True)) == [c.pk, first.pk, a.pk, b.pk, second.pk]
    assert a.status == status
    assert AttributeNumericValue.objects.get(type=numeric, object_id=a.pk).value == 2.5
    assert not a.has_unpublished_changes


def test_only_plan_admins_create_actions_in_a_batch(graphql_client_query, client, plan):
    h.enable_moderation(plan)
    client.force_login(h.make_contact_person(ActionFactory.create(plan=plan)))

    response = graphql_client_query(
        CREATE_ACTIONS, variables={'planId': str(plan.pk), 'actions': [{'name': 'New', 'identifier': 'new'}]}
    )

    assert response['data']['action']['createActions']['messages'][0]['kind'] == 'PERMISSION'
    assert not plan.actions.filter(identifier='new').exists()


def test_a_task_that_exists_only_in_the_draft_is_changed_by_its_key(graphql_client_query_data, plan, superuser):
    h.enable_moderation(plan)
    action = ActionFactory.create(plan=plan)
    due = timezone.localdate() + timedelta(days=30)
    update(graphql_client_query_data, plan, {'id': str(action.pk), 'tasks': [{'name': 'First', 'dueAt': due.isoformat()}]})
    update(graphql_client_query_data, plan, {'id': str(action.pk), 'tasks': [{'name': 'Second', 'dueAt': due.isoformat()}]})
    rows = graphql_client_query_data(
        'query($plan: ID!) { actionTable(plan: $plan, version: DRAFT) { id tasks { id name } } }',
        variables={'plan': str(plan.pk)},
    )['actionTable']
    keys = {task['name']: task['id'] for task in rows[0]['tasks']}
    assert set(keys.values()) == {'draft-0', 'draft-1'}

    update(
        graphql_client_query_data,
        plan,
        {
            'id': str(action.pk),
            'tasks': [{'id': keys['First'], 'name': 'First renamed'}],
            'deletedTaskIds': [keys['Second']],
        },
    )

    assert [task.name for task in draft(action).tasks.all()] == ['First renamed']


def invalidated_at(plan: Plan) -> datetime:
    return Plan.objects.get(pk=plan.pk).cache_invalidated_at


@pytest.mark.usefixtures('superuser')
@pytest.mark.parametrize('moderated', [False, True], ids=['unmoderated', 'moderated'])
def test_a_save_clears_the_public_cache_when_it_publishes(
    graphql_client_query_data, plan, moderated, django_capture_on_commit_callbacks
):
    if moderated:
        h.enable_moderation(plan)
    action = ActionFactory.create(plan=plan)
    before = invalidated_at(plan)

    with django_capture_on_commit_callbacks(execute=True):
        update(graphql_client_query_data, plan, {'id': str(action.pk), 'baseRevisionId': base(action), 'name': 'Mine'})

    assert (invalidated_at(plan) > before) is not moderated


@pytest.mark.usefixtures('superuser')
@pytest.mark.parametrize('operation', ['create', 'delete'])
def test_creating_and_deleting_clear_the_public_cache(
    graphql_client_query_data, plan, operation, django_capture_on_commit_callbacks
):
    existing = ActionFactory.create(plan=plan)
    if operation == 'create':
        mutation, variables = CREATE_ACTIONS, {'actions': [{'name': 'New', 'identifier': 'new'}]}
    else:
        mutation, variables = DELETE_ACTIONS, {'actionIds': [str(existing.pk)]}
    before = invalidated_at(plan)

    with django_capture_on_commit_callbacks(execute=True):
        graphql_client_query_data(mutation, variables={'planId': str(plan.pk), **variables})

    assert invalidated_at(plan) > before
