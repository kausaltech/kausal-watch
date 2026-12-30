"""The action table query returns drafts or published values, with each row's draft state for the user."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from wagtail.admin.utils import get_user_display_name

import pytest

from aplans.utils import InstancesVisibleForMixin

from actions.drafts import UNCHANGED, ActionChanges, AttributeChange, ContactPersonChange, save_action_changes
from actions.models import (
    Action,
    ActionContactPerson,
    ActionTask,
    ActionTaskContactPerson,
    ActionTaskResponsibleParty,
    AttributeType,
)
from actions.models.attributes import AttributeTypeChoiceOption
from actions.tests import action_admin_helpers as h
from actions.tests.factories import (
    ActionFactory,
    ActionTaskFactory,
    AttributeTypeChoiceOptionFactory,
    AttributeTypeFactory,
    CategoryFactory,
    CategoryTypeFactory,
    PlanFactory,
)
from admin_site.tests.factories import BuiltInFieldCustomizationFactory
from orgs.tests.factories import OrganizationFactory
from people.tests.factories import PersonFactory

if TYPE_CHECKING:
    from actions.models import Plan
    from users.models import User

pytestmark = pytest.mark.django_db

QUERY = """
query($plan: ID!, $version: ActionTableVersion!) {
    actionTable(plan: $plan, version: $version) {
        id version hasUnsentChanges inReview readOnlyReason canChange canSubmit canPublish canMove
        draftEditedBy draftEditedAt lastEditedBy lastEditedByMe lastEditedAt
        submittedBy submittedByMe submittedAt name internalNotes statusId
        categories { categoryTypeId categoryIds }
        contactPersons { id role }
        attributes { attributeTypeId choiceId text numericValue categoryIds }
        editableAttributeTypeIds
        tasks { id name dueAt responsibleParties { id name } contactPersonIds }
        warnings
    }
}
"""


@pytest.fixture
def plan() -> Plan:
    plan = PlanFactory.create()
    h.enable_moderation(plan)
    return plan


@pytest.fixture
def query(graphql_client_query_data, client):
    def run(user: User, plan: Plan, version: str = 'DRAFT') -> dict[str, dict[str, Any]]:
        client.force_login(user)
        data = graphql_client_query_data(QUERY, variables={'plan': plan.identifier, 'version': version})
        return {row['id']: row for row in data['actionTable']}

    return run


def action_attribute_type(plan: Plan, fmt: AttributeType.AttributeFormat, **kwargs: Any) -> AttributeType:
    return AttributeTypeFactory.create(
        scope=plan, object_content_type=ContentType.objects.get_for_model(Action), format=fmt, **kwargs
    )


def save(user: User, action: Action, **changes: Any) -> None:
    save_action_changes(user, action.plan, [ActionChanges(action.pk, UNCHANGED, **changes)])


def test_drafts_view_shows_the_draft_and_published_view_the_live_values(plan, query):
    action = ActionFactory.create(plan=plan, name='Live')
    ActionTaskFactory.create(action=action, name='Live task')
    ct = CategoryTypeFactory.create(plan=plan, usable_for_actions=True, editable_for_actions=True)
    category = CategoryFactory.create(type=ct)
    numeric = action_attribute_type(plan, AttributeType.AttributeFormat.NUMERIC)
    person = PersonFactory.create(organization=plan.organization)
    admin = h.make_plan_admin(plan)
    save(
        admin,
        action,
        fields={'name': 'Draft'},
        category_ids={ct.pk: [category.pk]},
        contact_persons=[ContactPersonChange(person.pk, 'moderator')],
        attributes=[AttributeChange(numeric.pk, value=2.5)],
    )

    draft = query(admin, plan)[str(action.pk)]
    live = query(admin, plan, 'PUBLISHED')[str(action.pk)]

    assert draft['name'] == 'Draft'
    assert draft['categories'] == [{'categoryTypeId': str(ct.pk), 'categoryIds': [str(category.pk)]}]
    assert draft['contactPersons'] == [{'id': str(person.pk), 'role': 'moderator'}]
    assert draft['attributes'] == [
        {'attributeTypeId': str(numeric.pk), 'choiceId': None, 'text': None, 'numericValue': 2.5, 'categoryIds': []}
    ]
    assert [t['name'] for t in draft['tasks']] == ['Live task']
    assert draft['hasUnsentChanges']
    assert draft['draftEditedBy']
    action.refresh_from_db()
    assert draft['version'] == action.version
    assert live['name'] == 'Live'
    assert live['categories'] == []
    assert live['attributes'] == []
    assert live['hasUnsentChanges']


def test_drafts_view_shows_the_live_contact_persons(plan, query):
    action = ActionFactory.create(plan=plan)
    person = PersonFactory.create(organization=plan.organization)
    admin = h.make_plan_admin(plan)
    save(admin, action, fields={'name': 'Draft'}, contact_persons=[ContactPersonChange(person.pk, 'moderator')])

    # As the person edit form does
    ActionContactPerson.objects.filter(action=action).delete()

    draft = query(admin, plan)[str(action.pk)]
    assert draft['name'] == 'Draft'
    assert draft['contactPersons'] == []


def test_internal_notes_only_for_plan_admins(plan, query):
    action = ActionFactory.create(plan=plan, internal_notes='Secret')

    assert query(h.make_plan_admin(plan), plan)[str(action.pk)]['internalNotes'] == 'Secret'
    assert query(h.make_contact_person(action), plan)[str(action.pk)]['internalNotes'] is None


def test_rows_tell_what_the_user_may_do(plan, query):
    own = ActionFactory.create(plan=plan)
    other = ActionFactory.create(plan=plan)
    editor = h.make_contact_person(own)

    rows = query(editor, plan)

    assert rows[str(own.pk)]['canChange']
    assert rows[str(own.pk)]['canSubmit']
    assert not rows[str(own.pk)]['canPublish']
    assert rows[str(own.pk)]['readOnlyReason'] is None
    assert not rows[str(other.pk)]['canChange']
    assert rows[str(other.pk)]['readOnlyReason'] == 'NOT_PERMITTED'


@pytest.mark.parametrize('role', ['plan_admin', 'editor', 'moderator'])
def test_flags_agree_with_the_policy(plan, query, role):
    action = ActionFactory.create(plan=plan)
    user = {'plan_admin': h.plan_admin_for, 'editor': h.make_contact_person, 'moderator': h.make_moderator}[role](action)
    policy = Action.permission_policy()

    row = query(user, plan)[str(action.pk)]

    assert row['canChange'] == policy.user_can_change(user, action)
    assert row['canPublish'] == policy.user_can_publish(user, action)


@pytest.mark.parametrize('steps', [1, 2])
@pytest.mark.parametrize('role', ['plan_admin', 'editor', 'moderator'])
def test_send_for_review_is_offered_as_in_the_edit_form(client, query, role, steps):
    plan = PlanFactory.create()
    h.enable_moderation(plan, task_count=steps)
    action = ActionFactory.create(plan=plan)
    user = {'plan_admin': h.plan_admin_for, 'editor': h.make_contact_person, 'moderator': h.make_moderator}[role](action)

    row = query(user, plan)[str(action.pk)]

    client.force_login(user)
    in_form = 'action-submit' in h.action_menu_names(client.get(h.edit_url(action)))
    assert row['canSubmit'] == in_form


def test_action_in_review(plan, query):
    action = ActionFactory.create(plan=plan)
    editor = h.make_contact_person(action)
    moderator = h.make_moderator(action)
    save(editor, action, fields={'name': 'Sent'})
    plan.features.moderation_workflow.start(Action.objects.get(pk=action.pk), editor)

    for_editor = query(editor, plan)[str(action.pk)]
    for_moderator = query(moderator, plan)[str(action.pk)]

    assert for_editor['inReview']
    assert not for_editor['hasUnsentChanges']
    assert for_editor['readOnlyReason'] == 'IN_REVIEW'
    assert not for_editor['canChange']
    assert for_moderator['canChange']
    assert for_moderator['readOnlyReason'] is None
    assert not for_moderator['canSubmit']
    assert not for_moderator['canPublish']
    assert for_editor['submittedBy'] == for_moderator['submittedBy'] == get_user_display_name(editor)
    assert for_editor['submittedByMe']
    assert not for_moderator['submittedByMe']
    assert for_editor['submittedAt'] is not None


def test_last_edited_names_the_latest_revision_with_or_without_a_draft(plan, query):
    edited = ActionFactory.create(plan=plan)
    untouched = ActionFactory.create(plan=plan)
    editor = h.make_contact_person(edited)
    admin = h.make_plan_admin(plan)
    save(editor, edited, fields={'name': 'Draft'})

    rows = query(admin, plan)

    assert rows[str(edited.pk)]['lastEditedBy'] == get_user_display_name(editor)
    assert not rows[str(edited.pk)]['lastEditedByMe']
    assert query(editor, plan)[str(edited.pk)]['lastEditedByMe']
    assert rows[str(untouched.pk)]['lastEditedBy'] is None
    assert rows[str(untouched.pk)]['lastEditedAt'] is not None
    assert rows[str(untouched.pk)]['submittedBy'] is None


def test_attributes_follow_visibility_and_editability(plan, query):
    action = ActionFactory.create(plan=plan)
    hidden = action_attribute_type(
        plan, AttributeType.AttributeFormat.TEXT, instances_visible_for=AttributeType.VisibleFor.PLAN_ADMINS
    )
    shown = action_attribute_type(
        plan, AttributeType.AttributeFormat.TEXT, instances_editable_by=AttributeType.EditableBy.PLAN_ADMINS
    )
    admin = h.make_plan_admin(plan)
    save(admin, action, attributes=[AttributeChange(hidden.pk, text='Hidden'), AttributeChange(shown.pk, text='Shown')])

    row = query(h.make_contact_person(action), plan)[str(action.pk)]

    assert [a['text'] for a in row['attributes']] == ['Shown']
    assert str(shown.pk) not in row['editableAttributeTypeIds']


@pytest.mark.parametrize('version', ['DRAFT', 'PUBLISHED'])
def test_task_assignees_follow_the_feature_and_their_visibility(plan, query, version):
    plan.features.has_action_task_assignees = True
    plan.features.save()
    action = ActionFactory.create(plan=plan)
    task = ActionTaskFactory.create(action=action)
    organization = OrganizationFactory.create()
    person = PersonFactory.create(organization=plan.organization)
    ActionTaskResponsibleParty.objects.create(task=task, organization=organization)
    ActionTaskContactPerson.objects.create(task=task, person=person)
    BuiltInFieldCustomizationFactory.create(
        plan=plan,
        content_type=ContentType.objects.get_for_model(ActionTask),
        field_name='contact_persons',
        instances_visible_for=InstancesVisibleForMixin.VisibleFor.PLAN_ADMINS,
    )
    admin = h.make_plan_admin(plan)
    save(admin, action, fields={'name': 'Draft'})
    editor = h.make_contact_person(action)

    def assignees(user: User) -> tuple[list[dict[str, str]], list[str]]:
        [row_task] = query(user, plan, version)[str(action.pk)]['tasks']
        return row_task['responsibleParties'], row_task['contactPersonIds']

    party = {'id': str(organization.pk), 'name': organization.name}
    assert assignees(admin) == ([party], [str(person.pk)])
    assert assignees(editor) == ([party], [])
    plan.features.has_action_task_assignees = False
    plan.features.save()
    assert assignees(admin) == ([], [])


def test_only_who_may_change_the_live_action_may_move_it(plan, query):
    action = ActionFactory.create(plan=plan)
    other = ActionFactory.create(plan=plan)
    editor = h.make_contact_person(action)
    moderator = h.make_moderator(action)
    save(moderator, action, fields={'name': 'Draft'})

    assert query(moderator, plan)[str(action.pk)]['canMove']
    assert not query(moderator, plan)[str(other.pk)]['canMove']
    assert not query(editor, plan)[str(action.pk)]['canMove']
    plan.features.moderation_workflow = None
    plan.features.save()
    assert query(editor, plan)[str(action.pk)]['canMove']


def test_deleted_choice_in_a_draft_is_reported(plan, query):
    action = ActionFactory.create(plan=plan)
    choice = action_attribute_type(plan, AttributeType.AttributeFormat.ORDERED_CHOICE)
    option = AttributeTypeChoiceOptionFactory.create(type=choice)
    admin = h.make_plan_admin(plan)
    save(admin, action, attributes=[AttributeChange(choice.pk, choice_id=option.pk)])
    AttributeTypeChoiceOption.objects.filter(pk=option.pk).delete()

    row = query(admin, plan)[str(action.pk)]

    assert row['attributes'][0]['choiceId'] is None
    assert len(row['warnings']) == 1


def test_query_count_does_not_grow_with_the_rows(plan, graphql_client_query_data, client):
    admin = h.make_plan_admin(plan)
    client.force_login(admin)
    text = action_attribute_type(plan, AttributeType.AttributeFormat.TEXT)

    def add_actions(n: int) -> None:
        for _ in range(n):
            action = ActionFactory.create(plan=plan)
            ActionTaskFactory.create(action=action)
            save(admin, action, fields={'name': 'Draft'}, attributes=[AttributeChange(text.pk, text='Text')])

    def count() -> int:
        with CaptureQueriesContext(connection) as ctx:
            graphql_client_query_data(QUERY, variables={'plan': plan.identifier, 'version': 'DRAFT'})
        return len(ctx.captured_queries)

    add_actions(2)
    count()
    few = count()
    add_actions(4)
    assert count() == few


def test_users_without_admin_access_are_rejected(plan, graphql_client_query, client):
    client.force_login(PersonFactory.create().user)

    response = graphql_client_query(QUERY, variables={'plan': plan.identifier, 'version': 'DRAFT'})

    assert 'errors' in response


def test_new_actions_get_the_attribute_types_the_user_may_fill_in(graphql_client_query_data, client, plan):
    editable_by = AttributeType.EditableBy
    by_admins = action_attribute_type(plan, AttributeType.AttributeFormat.TEXT, instances_editable_by=editable_by.PLAN_ADMINS)
    by_contacts = action_attribute_type(
        plan, AttributeType.AttributeFormat.TEXT, instances_editable_by=editable_by.CONTACT_PERSONS
    )
    by_nobody = action_attribute_type(plan, AttributeType.AttributeFormat.TEXT, instances_editable_by=editable_by.NOT_EDITABLE)

    def editable(user: User) -> set[str]:
        client.force_login(user)
        data = graphql_client_query_data(
            'query($plan: ID!) { actionTableNewActionAttributeTypeIds(plan: $plan) }', variables={'plan': plan.identifier}
        )
        return set(data['actionTableNewActionAttributeTypeIds'])

    assert editable(h.make_plan_admin(plan)) == {str(by_admins.pk), str(by_contacts.pk)}
    assert editable(h.make_superuser(plan)) == {str(by_admins.pk), str(by_contacts.pk), str(by_nobody.pk)}
