"""
Assigning responsible parties and contact persons to an action's tasks.

The assignments are a grandchild relation: tasks are themselves edited in a formset nested in the
action edit form, and `ActionEditHandler`/`ActionAdminForm` rebuild and reorder those formsets by
hand, so the admin tests go through the real edit view and the real draft round-trip rather than
exercising the models in isolation.

The rest covers what the relation is reachable through: the field customizations and contact-person
permissions that gate the panels, the GraphQL and REST representations along with the plan's
contact-person redaction, and what serving them costs in queries.
"""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.db.utils import IntegrityError
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

import pytest

from aplans.cache import PlanSpecificCache
from aplans.context_vars import ctx_instance, ctx_request
from aplans.utils import InstancesEditableByMixin, InstancesVisibleForMixin

from actions.action_admin import TASK_ASSIGNMENT_RELATIONS, ActionViewSet, ReadOnlyInlinePanel
from actions.models import Action
from actions.models.action import ActionContactPerson, ActionTask, ActionTaskContactPerson, ActionTaskResponsibleParty
from actions.models.features import PlanFeatures
from actions.perms import get_action_contact_person_perms
from actions.tests.factories import (
    ActionFactory,
    ActionResponsiblePartyFactory,
    ActionTaskContactFactory,
    ActionTaskFactory,
    ActionTaskResponsiblePartyFactory,
)
from admin_site.field_customization import get_customizable_field_names
from admin_site.models import BuiltInFieldCustomization
from admin_site.tests.factories import BuiltInFieldCustomizationFactory, ClientPlanFactory
from orgs.models import Organization
from orgs.tests.factories import OrganizationFactory
from people.models import Person
from people.tests.factories import PersonFactory
from users.tests.factories import UserFactory

if TYPE_CHECKING:
    from users.models import User

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _task_assignees_enabled(monkeypatch):
    """
    Give every plan in this module the task-assignee feature; it is off by default.

    Patching the field default covers the plans these tests create as they go. The tests about a plan
    that does not have the feature turn it off again on their own plan.
    """
    monkeypatch.setattr(PlanFeatures._meta.get_field('has_action_task_assignees'), 'default', True)


def _edit_url(action: Action) -> str:
    return action.get_admin_edit_url()


def _base_post_data(action: Action) -> dict[str, str]:
    """Build the minimum an action edit POST needs: every formset the form declares, empty."""
    return {
        'identifier': action.identifier,
        'name': action.name,
        'visibility': 'public',
        'links-TOTAL_FORMS': '0',
        'links-INITIAL_FORMS': '0',
        # Plans that don't distinguish contact person roles have a single formset for them
        'contact_persons-TOTAL_FORMS': '0',
        'contact_persons-INITIAL_FORMS': '0',
        'contact_persons_editor-TOTAL_FORMS': '0',
        'contact_persons_editor-INITIAL_FORMS': '0',
        'contact_persons_moderator-TOTAL_FORMS': '0',
        'contact_persons_moderator-INITIAL_FORMS': '0',
        'responsible_parties_primary-TOTAL_FORMS': '0',
        'responsible_parties_primary-INITIAL_FORMS': '0',
        'responsible_parties_collaborator-TOTAL_FORMS': '0',
        'responsible_parties_collaborator-INITIAL_FORMS': '0',
        'tasks-TOTAL_FORMS': '0',
        'tasks-INITIAL_FORMS': '0',
    }


def _form_class(rf, user, action):
    request = rf.get('/')
    request.user = user
    request.admin_cache = PlanSpecificCache(plan=action.plan)
    request.get_active_admin_plan = lambda: action.plan
    with ctx_request.activate(request), ctx_instance.activate(action):
        edit_handler = ActionViewSet().build_edit_handler()
        return edit_handler.bind_to_model(Action).get_form_class()


def test_nested_formsets_are_declared_on_the_task_child_form(rf, action, plan_admin_user):
    """The grandchild formsets must reach the task form class, not just the panel definition."""
    form_class = _form_class(rf, plan_admin_user, action)

    tasks_formset = form_class.formsets['tasks']
    nested = tasks_formset.form.formsets

    assert set(nested) == {'responsible_parties', 'contact_persons'}


def test_admin_post_creates_task_with_assignments(client, action, plan_admin_user):
    ClientPlanFactory.create(plan=action.plan)
    organization = OrganizationFactory.create()
    action.plan.related_organizations.add(organization)
    person = PersonFactory.create(organization=action.plan.organization)
    client.force_login(plan_admin_user)

    post_data = _base_post_data(action) | {
        'tasks-TOTAL_FORMS': '1',
        'tasks-INITIAL_FORMS': '0',
        'tasks-0-name': 'Insulate the depot',
        'tasks-0-due_at': '2027-01-01',
        'tasks-0-state': ActionTask.NOT_STARTED,
        'tasks-0-responsible_parties-TOTAL_FORMS': '1',
        'tasks-0-responsible_parties-INITIAL_FORMS': '0',
        'tasks-0-responsible_parties-0-organization': str(organization.pk),
        'tasks-0-contact_persons-TOTAL_FORMS': '1',
        'tasks-0-contact_persons-INITIAL_FORMS': '0',
        'tasks-0-contact_persons-0-person': str(person.pk),
    }

    response = client.post(_edit_url(action), data=post_data)

    assert response.status_code == 302, getattr(response, 'context_data', None)
    task = action.tasks.get()
    assert task.name == 'Insulate the depot'
    assert [rp.organization for rp in task.responsible_parties.all()] == [organization]
    assert [cp.person for cp in task.contact_persons.all()] == [person]


def test_admin_post_edits_assignments_of_an_existing_task(client, action, plan_admin_user):
    ClientPlanFactory.create(plan=action.plan)
    task = ActionTaskFactory.create(action=action)
    org_a = OrganizationFactory.create()
    org_b = OrganizationFactory.create()
    action.plan.related_organizations.add(org_a, org_b)
    assignment = ActionTaskResponsibleParty.objects.create(task=task, organization=org_a)
    client.force_login(plan_admin_user)

    post_data = _base_post_data(action) | {
        'tasks-TOTAL_FORMS': '1',
        'tasks-INITIAL_FORMS': '1',
        'tasks-0-id': str(task.pk),
        'tasks-0-name': task.name,
        'tasks-0-due_at': str(task.due_at),
        'tasks-0-state': task.state,
        'tasks-0-responsible_parties-TOTAL_FORMS': '1',
        'tasks-0-responsible_parties-INITIAL_FORMS': '1',
        'tasks-0-responsible_parties-0-id': str(assignment.pk),
        'tasks-0-responsible_parties-0-organization': str(org_b.pk),
        'tasks-0-contact_persons-TOTAL_FORMS': '0',
        'tasks-0-contact_persons-INITIAL_FORMS': '0',
    }

    response = client.post(_edit_url(action), data=post_data)

    assert response.status_code == 302, getattr(response, 'context_data', None)
    assert [rp.organization for rp in task.responsible_parties.all()] == [org_b]


def test_draft_round_trip_keeps_task_assignments(action):
    """
    The reason `ActionTask` has to be clusterable: assignments must survive draft serialization.

    This is the check that fails silently if `ActionTask` stays a plain model — the nested rows
    are dropped from the revision content without an error.
    """
    organization = OrganizationFactory.create()
    person = PersonFactory.create(organization=action.plan.organization)
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    ActionTaskResponsibleParty.objects.create(task=task, organization=organization)
    ActionTaskContactPerson.objects.create(task=task, person=person)

    action.refresh_from_db()
    data = action.serializable_data()

    serialized_task = data['tasks'][0]
    assert [rp['organization'] for rp in serialized_task['responsible_parties']] == [organization.pk]
    assert [cp['person'] for cp in serialized_task['contact_persons']] == [person.pk]

    restored = Action.from_serializable_data(data)
    assert restored is not None
    restored_task = restored.tasks.all()[0]
    assert [rp.organization_id for rp in restored_task.responsible_parties.all()] == [organization.pk]
    assert [cp.person_id for cp in restored_task.contact_persons.all()] == [person.pk]


def test_draft_publish_keeps_task_assignments(action, plan_admin_user):
    """
    Publish a draft whose task carries an assignment and check the row lands in the database.

    The revision is built the way the admin does it — from `serializable_data()` of the in-memory
    cluster — with the `attributes` key `Action.publish()` requires added the same way the existing
    admin tests do it.
    """
    from wagtail.models import Revision

    organization = OrganizationFactory.create()
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    action.refresh_from_db()

    # Assign through the cluster (not a throwaway queryset instance) so the change is in memory only.
    draft_task = action.tasks.all()[0]
    draft_task.responsible_parties = [ActionTaskResponsibleParty(organization=organization)]
    action.tasks = [draft_task]
    content = action.serializable_data()
    assert [rp['organization'] for rp in content['tasks'][0]['responsible_parties']] == [organization.pk]
    content.setdefault('attributes', {})
    assert not ActionTaskResponsibleParty.objects.filter(task=task).exists(), 'draft must not write through'

    base_revision = action.save_revision(user=plan_admin_user)
    revision: Revision = Revision(
        content_type=base_revision.content_type,
        base_content_type=base_revision.base_content_type,
        object_id=str(action.pk),
    )
    revision.content = content
    revision.save()

    revision.publish(user=plan_admin_user)

    assert [rp.organization for rp in task.responsible_parties.all()] == [organization]


def _customize(plan, field_name: str, *, visible_for, editable_by) -> None:
    BuiltInFieldCustomizationFactory.create(
        plan=plan,
        content_type=ContentType.objects.get(app_label='actions', model='actiontask'),
        field_name=field_name,
        instances_visible_for=visible_for,
        instances_editable_by=editable_by,
    )


def test_assignment_relations_are_registered_as_customizable():
    """Plan admins can only restrict a field that is registered; InlinePanels are not collected automatically."""
    customizable = get_customizable_field_names(ActionTask)

    assert 'responsible_parties' in customizable
    assert 'contact_persons' in customizable


def test_assignment_panels_are_hidden_for_a_restricted_user(rf, action, action_contact_person_user):
    _customize(
        action.plan,
        'responsible_parties',
        visible_for=InstancesVisibleForMixin.VisibleFor.PLAN_ADMINS,
        editable_by=InstancesEditableByMixin.EditableBy.NOT_EDITABLE,
    )

    nested = _form_class(rf, action_contact_person_user, action).formsets['tasks'].form.formsets

    assert 'responsible_parties' not in nested, 'a hidden relation must not be editable either'
    assert 'contact_persons' in nested


def test_hidden_relation_stays_hidden_with_default_editability(rf, action, action_contact_person_user):
    """
    `editable_by` defaults to "authenticated", so a visibility-only restriction yields (False, True).

    Reading the flags independently — or letting editability imply visibility, as the action-level
    panels do — would leave the panel visible and editable for exactly the user it was hidden from.
    """
    _customize(
        action.plan,
        'responsible_parties',
        visible_for=InstancesVisibleForMixin.VisibleFor.PLAN_ADMINS,
        editable_by=InstancesEditableByMixin.EditableBy.AUTHENTICATED,
    )

    is_visible, is_editable = BuiltInFieldCustomization.get_field_access(
        action_contact_person_user, action.plan, ActionTask, 'responsible_parties', action
    )
    assert (is_visible, is_editable) == (False, True), 'the case under test must actually be (False, True)'

    nested = _form_class(rf, action_contact_person_user, action).formsets['tasks'].form.formsets
    assert 'responsible_parties' not in nested


def test_visible_but_not_editable_relation_is_read_only(rf, action, action_contact_person_user):
    """A relation that is public but only editable by plan admins must render without form inputs."""
    _customize(
        action.plan,
        'responsible_parties',
        visible_for=InstancesVisibleForMixin.VisibleFor.PUBLIC,
        editable_by=InstancesEditableByMixin.EditableBy.PLAN_ADMINS,
    )

    is_visible, is_editable = BuiltInFieldCustomization.get_field_access(
        action_contact_person_user, action.plan, ActionTask, 'responsible_parties', action
    )
    assert (is_visible, is_editable) == (True, False), 'the case under test must actually be (True, False)'

    admin = ActionViewSet()
    plan = action.plan
    panels = admin.get_task_panels(action_contact_person_user, plan, action)
    by_relation = {getattr(p, 'relation_name', None): p for p in panels}
    assert isinstance(by_relation['responsible_parties'], ReadOnlyInlinePanel)

    nested = _form_class(rf, action_contact_person_user, action).formsets['tasks'].form.formsets
    assert 'responsible_parties' not in nested, 'a read-only relation must not get an editable formset'


@pytest.mark.parametrize(
    ('visible_for', 'editable_by'),
    [
        (InstancesVisibleForMixin.VisibleFor.PLAN_ADMINS, InstancesEditableByMixin.EditableBy.AUTHENTICATED),
        (InstancesVisibleForMixin.VisibleFor.PUBLIC, InstancesEditableByMixin.EditableBy.PLAN_ADMINS),
    ],
    ids=['hidden-but-default-editable', 'visible-but-read-only'],
)
def test_restricted_relation_cannot_be_written_by_posting(client, action, action_contact_person_user, visible_for, editable_by):
    """The real guarantee: posted assignment data is ignored when the user may not edit the relation."""
    ClientPlanFactory.create(plan=action.plan)
    organization = OrganizationFactory.create()
    task = ActionTaskFactory.create(action=action)
    _customize(action.plan, 'responsible_parties', visible_for=visible_for, editable_by=editable_by)
    client.force_login(action_contact_person_user)

    post_data = _base_post_data(action) | {
        'tasks-TOTAL_FORMS': '1',
        'tasks-INITIAL_FORMS': '1',
        'tasks-0-id': str(task.pk),
        'tasks-0-name': task.name,
        'tasks-0-due_at': str(task.due_at),
        'tasks-0-state': task.state,
        'tasks-0-responsible_parties-TOTAL_FORMS': '1',
        'tasks-0-responsible_parties-INITIAL_FORMS': '0',
        'tasks-0-responsible_parties-0-organization': str(organization.pk),
        'tasks-0-contact_persons-TOTAL_FORMS': '0',
        'tasks-0-contact_persons-INITIAL_FORMS': '0',
    }

    response = client.post(_edit_url(action), data=post_data)

    assert response.status_code == 302, getattr(response, 'context_data', None)
    assert list(task.responsible_parties.all()) == []


def test_a_plan_admin_sees_a_relation_hidden_from_others_but_read_only_if_not_editable(rf, action, plan_admin_user):
    """`NOT_EDITABLE` excludes plan admins too (only superusers are exempt), so they get the read-only panel."""
    _customize(
        action.plan,
        'responsible_parties',
        visible_for=InstancesVisibleForMixin.VisibleFor.PLAN_ADMINS,
        editable_by=InstancesEditableByMixin.EditableBy.NOT_EDITABLE,
    )

    panels = {getattr(p, 'relation_name', None): p for p in ActionViewSet().get_task_panels(plan_admin_user, action.plan, action)}
    assert isinstance(panels['responsible_parties'], ReadOnlyInlinePanel)

    nested = _form_class(rf, plan_admin_user, action).formsets['tasks'].form.formsets
    assert 'responsible_parties' not in nested


def test_assignment_panels_stay_editable_for_a_plan_admin(rf, action, plan_admin_user, action_contact_person_user):
    """Restricting a relation to plan admins leaves them the editable panel and takes it from everyone else."""
    _customize(
        action.plan,
        'responsible_parties',
        visible_for=InstancesVisibleForMixin.VisibleFor.PLAN_ADMINS,
        editable_by=InstancesEditableByMixin.EditableBy.PLAN_ADMINS,
    )

    assert 'responsible_parties' in _form_class(rf, plan_admin_user, action).formsets['tasks'].form.formsets
    assert 'responsible_parties' not in _form_class(rf, action_contact_person_user, action).formsets['tasks'].form.formsets


def test_action_contact_person_can_save_assignments(client, action, action_contact_person_user):
    """A contact person may edit tasks, so they must hold the permissions for the assignment rows too."""
    ClientPlanFactory.create(plan=action.plan)
    organization = OrganizationFactory.create()
    action.plan.related_organizations.add(organization)
    client.force_login(action_contact_person_user)

    post_data = _base_post_data(action) | {
        'tasks-TOTAL_FORMS': '1',
        'tasks-INITIAL_FORMS': '0',
        'tasks-0-name': 'Contact person task',
        'tasks-0-due_at': '2027-01-01',
        'tasks-0-state': ActionTask.NOT_STARTED,
        'tasks-0-responsible_parties-TOTAL_FORMS': '1',
        'tasks-0-responsible_parties-INITIAL_FORMS': '0',
        'tasks-0-responsible_parties-0-organization': str(organization.pk),
        'tasks-0-contact_persons-TOTAL_FORMS': '0',
        'tasks-0-contact_persons-INITIAL_FORMS': '0',
    }

    response = client.post(_edit_url(action), data=post_data)

    assert response.status_code == 302, getattr(response, 'context_data', None)
    task = action.tasks.get()
    assert [rp.organization for rp in task.responsible_parties.all()] == [organization]


def test_contact_person_permissions_cover_the_assignment_models():
    codenames = {p.codename for p in get_action_contact_person_perms()}

    for model in ('actiontaskresponsibleparty', 'actiontaskcontactperson'):
        for op in ('add', 'change', 'delete'):
            assert f'{op}_{model}' in codenames


def test_deleting_an_assignment_repairs_the_draft(action: Action, plan_admin_user: User):
    """A draft referencing a deleted grandchild pk must not block publishing."""
    from wagtail.models import Revision

    organization = OrganizationFactory.create()
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    assignment = ActionTaskResponsibleParty.objects.create(task=task, organization=organization)
    action.refresh_from_db()

    content = action.serializable_data()
    content.setdefault('attributes', {})
    base_revision = action.save_revision(user=plan_admin_user)
    revision: Revision[Action] = Revision(
        content_type=base_revision.content_type,
        base_content_type=base_revision.base_content_type,
        object_id=str(action.pk),
    )
    revision.content = content
    revision.save()
    action.latest_revision = revision
    action.save(update_fields=['latest_revision'])
    assert isinstance(revision.content, dict)
    assert [rp['pk'] for rp in revision.content['tasks'][0]['responsible_parties']] == [assignment.pk]

    assignment.delete()

    revision.refresh_from_db()
    assert [rp['pk'] for rp in revision.content['tasks'][0]['responsible_parties']] == [None]
    revision.publish(user=plan_admin_user)
    assert [rp.organization for rp in task.responsible_parties.all()] == [organization]


def test_graphql_exposes_assignments(graphql_client_query_data, action, plan_admin_user):
    organization = OrganizationFactory.create()
    person = PersonFactory.create(organization=action.plan.organization)
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    ActionTaskResponsibleParty.objects.create(task=task, organization=organization)
    ActionTaskContactPerson.objects.create(task=task, person=person)

    data = graphql_client_query_data(
        """
        query($plan: ID!) {
          planActions(plan: $plan) {
            tasks {
              responsibleParties { organization { name } }
              contactPersons { person { firstName } }
            }
          }
        }
        """,
        variables={'plan': action.plan.identifier},
    )

    tasks = [t for a in data['planActions'] for t in a['tasks']]
    assert tasks[0]['responsibleParties'] == [{'organization': {'name': organization.name}}]
    assert tasks[0]['contactPersons'] == [{'person': {'firstName': person.first_name}}]


def test_graphql_redacts_task_contact_persons(graphql_client_query_data, action):
    person = PersonFactory.create(organization=action.plan.organization)
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    ActionTaskContactPerson.objects.create(task=task, person=person)
    action.plan.features.contact_persons_public_data = PlanFeatures.ContactPersonsPublicData.NONE
    action.plan.features.save()

    data = graphql_client_query_data(
        """
        query($plan: ID!) {
          planActions(plan: $plan) {
            tasks { contactPersons { person { firstName } } }
          }
        }
        """,
        variables={'plan': action.plan.identifier},
    )

    tasks = [t for a in data['planActions'] for t in a['tasks']]
    assert tasks[0]['contactPersons'] == []


def test_read_only_relation_lists_its_rows(client, action, action_contact_person_user):
    """The read-only panel must actually show the assignments, not just replace the editable panel."""
    ClientPlanFactory.create(plan=action.plan)
    _customize(
        action.plan,
        'responsible_parties',
        visible_for=InstancesVisibleForMixin.VisibleFor.PUBLIC,
        editable_by=InstancesEditableByMixin.EditableBy.PLAN_ADMINS,
    )
    organization = OrganizationFactory.create(name='Read-only department')
    task = ActionTaskFactory.create(action=action)
    ActionTaskResponsibleParty.objects.create(task=task, organization=organization)
    client.force_login(action_contact_person_user)

    response = client.get(_edit_url(action))

    assert response.status_code == 200
    content = response.content.decode()
    assert 'Read-only department' in content
    assert 'tasks-0-responsible_parties-TOTAL_FORMS' not in content, 'the relation must not be editable'


def _chooser_names(client, url_name: str) -> str:
    return client.get(reverse(url_name)).content.decode()


def test_task_person_chooser_offers_contact_persons_from_unrelated_organizations(client, action, plan_admin_user):
    """The "external consultant" case: a plan contact person whose organization is unrelated to the plan."""
    consultant = PersonFactory.create(first_name='Xenia', last_name='Consultant')
    assert consultant.organization not in action.plan.related_organizations.all()
    ActionContactPerson.objects.create(action=action, person=consultant)
    client.force_login(plan_admin_user)

    assert 'Xenia' in _chooser_names(client, 'task_person_chooser:choose')


def test_the_shared_person_chooser_is_left_alone(client, action, plan_admin_user):
    """Widening task assignment must not widen the four other fields that share `PersonChooser`."""
    consultant = PersonFactory.create(first_name='Xenia', last_name='Consultant')
    ActionContactPerson.objects.create(action=action, person=consultant)
    client.force_login(plan_admin_user)

    assert 'Xenia' not in _chooser_names(client, 'person_chooser:choose')


def test_task_person_chooser_still_excludes_people_outside_the_plan(client, action, plan_admin_user):
    """Widening the list must not turn it into "every person in the database"."""
    PersonFactory.create(first_name='Unrelated', last_name='Stranger')
    client.force_login(plan_admin_user)

    assert 'Unrelated' not in _chooser_names(client, 'task_person_chooser:choose')


def test_an_organization_cannot_be_assigned_to_the_same_task_twice(action):
    task = ActionTaskFactory.create(action=action)
    assignment = ActionTaskResponsiblePartyFactory.create(task=task)

    with pytest.raises(IntegrityError):
        ActionTaskResponsiblePartyFactory.create(task=task, organization=assignment.organization)


def test_a_person_cannot_be_assigned_to_the_same_task_twice(action):
    task = ActionTaskFactory.create(action=action)
    assignment = ActionTaskContactFactory.create(task=task)

    with pytest.raises(IntegrityError):
        ActionTaskContactFactory.create(task=task, person=assignment.person)


def test_the_same_organization_can_be_assigned_to_two_tasks(action):
    organization = OrganizationFactory.create()
    first = ActionTaskResponsiblePartyFactory.create(task__action=action, organization=organization)
    second = ActionTaskResponsiblePartyFactory.create(task__action=action, organization=organization)

    assert first.task != second.task


@pytest.mark.parametrize('deleted', ['task', 'assignee'])
def test_assignments_are_removed_with_either_end(action, deleted):
    assignment = ActionTaskResponsiblePartyFactory.create(task__action=action)

    if deleted == 'task':
        assignment.task.delete()
    else:
        assignment.organization.delete()

    assert not ActionTaskResponsibleParty.objects.filter(pk=assignment.pk).exists()


def test_deleting_an_action_removes_its_task_assignments(action):
    assignment = ActionTaskResponsiblePartyFactory.create(task__action=action)
    person_assignment = ActionTaskContactFactory.create(task=assignment.task)

    action.delete()

    assert not ActionTaskResponsibleParty.objects.filter(pk=assignment.pk).exists()
    assert not ActionTaskContactPerson.objects.filter(pk=person_assignment.pk).exists()


def test_graphql_redacts_task_contact_persons_to_name_only(graphql_client_query_data, action):
    """At the `NAME` level the person is listed, but only with the fields `get_redacted_copy()` keeps."""
    person = PersonFactory.create(organization=action.plan.organization, email='secret@example.com')
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    ActionTaskContactFactory.create(task=task, person=person)
    action.plan.features.contact_persons_public_data = PlanFeatures.ContactPersonsPublicData.NAME
    action.plan.features.save()

    data = graphql_client_query_data(
        """
        query($plan: ID!) {
          planActions(plan: $plan) {
            tasks { contactPersons { person { firstName email } } }
          }
        }
        """,
        variables={'plan': action.plan.identifier},
    )

    tasks = [t for a in data['planActions'] for t in a['tasks']]
    (contact,) = tasks[0]['contactPersons']
    assert contact['person']['firstName'] == person.first_name
    assert not contact['person']['email'], 'the email must not survive NAME-level redaction'


def _query_count_for_plan(graphql_client_query_data, plan) -> int:
    query = """
        query($plan: ID!) {
          planActions(plan: $plan) {
            tasks {
              responsibleParties { organization { name } }
              contactPersons { person { firstName } }
            }
          }
        }
    """
    with CaptureQueriesContext(connection) as ctx:
        data = graphql_client_query_data(query, variables={'plan': plan.identifier})
    tasks = [t for a in data['planActions'] for t in a['tasks']]
    assert tasks
    assert all(t['responsibleParties'] for t in tasks)
    assert all(t['contactPersons'] for t in tasks)
    return len(ctx)


def test_redaction_does_not_add_a_query_per_assignment(graphql_client_query_data, plan_factory, action_factory):
    """
    The `NAME` level must not re-read each person from the database.

    The redaction branch only runs below `ALL`, so the general query-count test never reaches it; reading
    `atcp.person` again there instead of the person already resolved from the cache made a plan-actions
    query scale with the number of assignments rather than the number of tasks.
    """
    plan = _plan_with_tasks(plan_factory, action_factory, 2)
    plan.features.contact_persons_public_data = PlanFeatures.ContactPersonsPublicData.NAME
    plan.features.save()
    larger = _plan_with_tasks(plan_factory, action_factory, 6)
    larger.features.contact_persons_public_data = PlanFeatures.ContactPersonsPublicData.NAME
    larger.features.save()

    small_count = _query_count_for_plan(graphql_client_query_data, plan)
    large_count = _query_count_for_plan(graphql_client_query_data, larger)

    assert large_count - small_count <= 6 - 2, f'{large_count} queries for 6 tasks vs {small_count} for 2 at the NAME level'


def _plan_with_tasks(plan_factory, action_factory, task_count: int):
    plan = plan_factory()
    action = action_factory(plan=plan)
    for _i in range(task_count):
        task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
        ActionTaskResponsiblePartyFactory.create(task=task)
        ActionTaskContactFactory.create(task=task)
    return plan


def test_graphql_task_assignments_do_not_scale_with_task_count(graphql_client_query_data, plan_factory, action_factory):
    """
    Task assignments must cost the same however many tasks an action has.

    Neither relation is served by the optimizer's nested prefetch, because both resolvers are custom:
    one applies the contact-person redaction, and both answer nothing for a plan without the feature.
    The rows are loaded for the whole plan into the request cache instead; without that, an action
    list costs one query per task.
    """
    task_counts = (2, 8)
    small = _plan_with_tasks(plan_factory, action_factory, task_counts[0])
    large = _plan_with_tasks(plan_factory, action_factory, task_counts[1])

    small_count = _query_count_for_plan(graphql_client_query_data, small)
    large_count = _query_count_for_plan(graphql_client_query_data, large)

    assert large_count == small_count, f'{large_count} queries for {task_counts[1]} tasks vs {small_count} for {task_counts[0]}'


def test_an_action_query_does_not_read_the_assignment_tables(graphql_client_query_data, plan, action):
    """
    A query that asks nothing about a task's assignees must not read them at all.

    The plan's people and organizations are loaded for the contact persons and responsible parties of
    its actions. Reaching the ones assigned to its tasks from there adds no query, which is why it is
    easy to miss, but it makes every action query — including every query against a plan without the
    feature — scan and materialize rows that only a task's own resolvers ever need.
    """
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    ActionTaskResponsiblePartyFactory.create(task=task)
    ActionTaskContactFactory.create(task=task)

    with CaptureQueriesContext(connection) as ctx:
        data = graphql_client_query_data(
            'query($plan: ID!) { planActions(plan: $plan) { tasks { name } } }',
            variables={'plan': plan.identifier},
        )
    assert data['planActions']

    reading_assignments = [
        query['sql']
        for query in ctx.captured_queries
        if 'actiontaskresponsibleparty' in query['sql'] or 'actiontaskcontactperson' in query['sql']
    ]
    assert not reading_assignments, f'{len(reading_assignments)} of the queries read the assignment tables'


def test_cross_plan_task_contacts_use_their_own_plans_privacy_setting(
    graphql_client_query_data, plan, plan_factory, action_factory
):
    """
    `relatedPlanActions(plan: A)` returns plan B's actions while the query context still holds A.

    Redaction has to follow the plan that owns the task, not the one that was queried: otherwise a
    permissive plan publishes the contact details of a restrictive plan it happens to be related to.
    """
    other_plan = plan_factory()
    plan.related_plans.add(other_plan)
    plan.features.contact_persons_public_data = PlanFeatures.ContactPersonsPublicData.ALL
    plan.features.save()
    other_plan.features.contact_persons_public_data = PlanFeatures.ContactPersonsPublicData.NONE
    other_plan.features.save()

    other_action = action_factory(plan=other_plan)
    task = ActionTaskFactory.create(action=other_action, due_at=datetime.date(2027, 1, 1))
    ActionTaskContactFactory.create(task=task, person=PersonFactory.create(organization=other_plan.organization))

    data = graphql_client_query_data(
        """
        query($plan: ID!) {
          relatedPlanActions(plan: $plan) { tasks { contactPersons { person { firstName } } } }
        }
        """,
        variables={'plan': plan.identifier},
    )

    tasks = [t for a in data['relatedPlanActions'] for t in a['tasks']]
    assert tasks, "the related plan's task should be in the result"
    assert all(t['contactPersons'] == [] for t in tasks), 'the other plan hides contact persons'


@pytest.mark.parametrize(
    ('relation', 'field', 'make_outsider'),
    [
        ('contact_persons', 'person', lambda: PersonFactory.create(organization=OrganizationFactory.create())),
        ('responsible_parties', 'organization', OrganizationFactory.create),
    ],
)
def test_assignees_from_outside_the_plan_are_rejected(client, action, plan_admin_user, relation, field, make_outsider):
    """
    The chooser only filters what is offered; the posted id has to be rejected server-side.

    Otherwise an editor can assign another tenant's person or organization by posting its id, and the
    task API then publishes it under this plan's privacy settings.
    """
    outsider = make_outsider()
    if relation == 'contact_persons':
        assert outsider not in Person.objects.available_for_plan(action.plan, include_contact_persons=True)
    else:
        assert outsider not in Organization.objects.available_for_plan(action.plan)

    data = _base_post_data(action) | {
        'tasks-TOTAL_FORMS': '1',
        'tasks-INITIAL_FORMS': '0',
        'tasks-0-name': 'Task with an outsider',
        'tasks-0-due_at': '2027-01-01',
        'tasks-0-state': ActionTask.NOT_STARTED,
        'tasks-0-responsible_parties-TOTAL_FORMS': '0',
        'tasks-0-responsible_parties-INITIAL_FORMS': '0',
        'tasks-0-contact_persons-TOTAL_FORMS': '0',
        'tasks-0-contact_persons-INITIAL_FORMS': '0',
        f'tasks-0-{relation}-TOTAL_FORMS': '1',
        f'tasks-0-{relation}-0-{field}': str(outsider.pk),
    }

    ClientPlanFactory.create(plan=action.plan)
    client.force_login(plan_admin_user)

    response = client.post(_edit_url(action), data=data)

    assert response.status_code == 200, 'an assignee from outside the plan must not validate'
    child_form = response.context['form'].formsets['tasks'].forms[0].formsets[relation].forms[0]
    assert field in child_form.errors
    assert not action.tasks.exists()


@pytest.mark.parametrize(
    ('relation', 'field'),
    [('contact_persons', 'person'), ('responsible_parties', 'organization')],
)
def test_assignees_from_the_plan_still_validate(rf, action, plan_admin_user, relation, field):
    """The counterpart to the rejection above: the plan's own people and organizations are accepted."""
    if relation == 'contact_persons':
        insider = PersonFactory.create(organization=action.plan.organization)
    else:
        insider = OrganizationFactory.create()
        action.plan.related_organizations.add(insider)

    data = _base_post_data(action) | {
        'tasks-TOTAL_FORMS': '1',
        'tasks-INITIAL_FORMS': '0',
        'tasks-0-name': 'Task with an insider',
        'tasks-0-due_at': '2027-01-01',
        'tasks-0-state': ActionTask.NOT_STARTED,
        'tasks-0-responsible_parties-TOTAL_FORMS': '0',
        'tasks-0-responsible_parties-INITIAL_FORMS': '0',
        'tasks-0-contact_persons-TOTAL_FORMS': '0',
        'tasks-0-contact_persons-INITIAL_FORMS': '0',
        f'tasks-0-{relation}-TOTAL_FORMS': '1',
        f'tasks-0-{relation}-0-{field}': str(insider.pk),
    }

    form = _form_class(rf, plan_admin_user, action)(data=data, instance=action)

    assert form.is_valid(), form.formsets['tasks'].forms[0].formsets[relation].forms[0].errors


def test_publishing_a_draft_that_swaps_two_task_assignees(action, plan_admin_user):
    """
    Swapping the organizations of two existing assignment rows must not break publishing.

    Saving the rows one by one hits the `(task, organization)` unique constraint halfway through, which
    is why `Action.publish()` renormalizes the primary keys first — the task-level rows need the same
    treatment as the action-level ones.
    """
    from wagtail.models import Revision

    org_a = OrganizationFactory.create()
    org_b = OrganizationFactory.create()
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    first = ActionTaskResponsiblePartyFactory.create(task=task, organization=org_a)
    second = ActionTaskResponsiblePartyFactory.create(task=task, organization=org_b)
    action.refresh_from_db()

    content = action.serializable_data()
    content.setdefault('attributes', {})
    parties = content['tasks'][0]['responsible_parties']
    by_pk = {party['pk']: party for party in parties}
    by_pk[first.pk]['organization'] = org_b.pk
    by_pk[second.pk]['organization'] = org_a.pk

    base_revision = action.save_revision(user=plan_admin_user)
    revision: Revision = Revision(
        content_type=base_revision.content_type,
        base_content_type=base_revision.base_content_type,
        object_id=str(action.pk),
    )
    revision.content = content
    revision.save()
    action.latest_revision = revision
    action.save(update_fields=['latest_revision'])

    revision.publish(user=plan_admin_user)

    assert {rp.organization_id for rp in task.responsible_parties.all()} == {org_a.pk, org_b.pk}


def test_rest_api_identifies_the_assignees(api_client, plan, action, action_task_list_url):
    """
    The REST fields have to name the organization and the person.

    Serializing the join rows' own primary keys would identify nothing: those models have no endpoint.
    """
    organization = OrganizationFactory.create()
    person = PersonFactory.create(organization=plan.organization)
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    ActionTaskResponsiblePartyFactory.create(task=task, organization=organization)
    ActionTaskContactFactory.create(task=task, person=person)

    response = api_client.get(action_task_list_url)

    assert response.status_code == 200
    (payload,) = [t for t in response.json()['results'] if t['id'] == task.pk]
    assert [rp['organization'] for rp in payload['responsible_parties']] == [organization.pk]
    assert [cp['person'] for cp in payload['contact_persons']] == [person.pk]


def test_rest_api_hides_task_contact_persons_when_the_plan_does(api_client, plan, action, action_task_list_url):
    """The list endpoint is public, so it follows the same `NONE` rule as GraphQL."""
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    ActionTaskContactFactory.create(task=task)
    plan.features.contact_persons_public_data = PlanFeatures.ContactPersonsPublicData.NONE
    plan.features.save()

    response = api_client.get(action_task_list_url)

    assert response.status_code == 200
    (payload,) = [t for t in response.json()['results'] if t['id'] == task.pk]
    assert payload['contact_persons'] == []


def test_rest_api_hides_task_contact_persons_from_anonymous_callers_when_authenticated_only(
    api_client, plan, action, action_task_list_url
):
    """
    `ALL_FOR_AUTHENTICATED` hides contact persons from anonymous callers, and the list endpoint is public.

    `PlanFeatures.public_contact_persons` is false for this setting exactly as it is for `NONE`, so a check
    that only looks for `NONE` still hands out person ids.
    """
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    ActionTaskContactFactory.create(task=task)
    plan.features.contact_persons_public_data = PlanFeatures.ContactPersonsPublicData.ALL_FOR_AUTHENTICATED
    plan.features.save()

    response = api_client.get(action_task_list_url)

    assert response.status_code == 200
    (payload,) = [t for t in response.json()['results'] if t['id'] == task.pk]
    assert payload['contact_persons'] == []


def test_rest_api_shows_task_contact_persons_to_an_authenticated_user(
    api_client, plan, action, action_task_list_url, plan_admin_user
):
    """The counterpart: someone who may see the authenticated site still gets them."""
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    assignment = ActionTaskContactFactory.create(task=task)
    plan.features.contact_persons_public_data = PlanFeatures.ContactPersonsPublicData.ALL_FOR_AUTHENTICATED
    plan.features.save()
    api_client.force_login(plan_admin_user)

    response = api_client.get(action_task_list_url)

    assert response.status_code == 200
    (payload,) = [t for t in response.json()['results'] if t['id'] == task.pk]
    assert [cp['person'] for cp in payload['contact_persons']] == [assignment.person_id]


def test_rest_api_does_not_authorize_once_per_assignment(api_client, plan, action, action_task_list_url, user):
    """
    A public-site viewer must not cost one authorization query per contact person.

    `Person.visible_for_user()` depends only on the user and the plan, but it is asked per row, and under
    "authenticated only" it reaches `Person.is_public_site_viewer()`, which queries.
    """
    from actions.models.plan import PlanPublicSiteViewer

    viewer = PersonFactory.create(organization=plan.organization, user=user)
    PlanPublicSiteViewer.objects.create(plan=plan, person=viewer)
    plan.features.contact_persons_public_data = PlanFeatures.ContactPersonsPublicData.ALL_FOR_AUTHENTICATED
    plan.features.save()

    def count_queries_for(assignment_count: int) -> int:
        task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
        for _i in range(assignment_count):
            ActionTaskContactFactory.create(task=task)
        api_client.force_login(user)
        with CaptureQueriesContext(connection) as ctx:
            response = api_client.get(action_task_list_url)
        assert response.status_code == 200
        return len(ctx)

    few = count_queries_for(2)
    many = count_queries_for(6)

    assert many <= few, f'{many} queries with four more assignments than the {few} needed before'


def test_a_person_assigned_only_to_a_task_stays_available_to_the_plan(plan, action):
    """
    An external consultant may end up assigned to a task but to no action.

    `available_for_plan(include_contact_persons=True)` unions the action-level contact persons; without
    the task-level ones such a person drops out of the plan's people, which makes the admin reject their
    own unchanged assignment and the report export omit their name.
    """
    consultant = PersonFactory.create()
    assert consultant.organization not in plan.related_organizations.all()
    task = ActionTaskFactory.create(action=action)
    ActionTaskContactFactory.create(task=task, person=consultant)

    assert consultant in Person.objects.available_for_plan(plan, include_contact_persons=True)


def test_an_existing_task_assignment_still_validates_after_the_person_leaves_the_action(rf, action, plan_admin_user):
    """Re-saving the action must not reject an assignment that is already stored."""
    consultant = PersonFactory.create()
    contact = ActionContactPerson.objects.create(action=action, person=consultant)
    task = ActionTaskFactory.create(action=action)
    assignment = ActionTaskContactFactory.create(task=task, person=consultant)
    contact.delete()  # the consultant is no longer a contact person of the action itself

    data = _base_post_data(action) | {
        'tasks-TOTAL_FORMS': '1',
        'tasks-INITIAL_FORMS': '1',
        'tasks-0-id': str(task.pk),
        'tasks-0-name': task.name,
        'tasks-0-due_at': str(task.due_at),
        'tasks-0-state': task.state,
        'tasks-0-responsible_parties-TOTAL_FORMS': '0',
        'tasks-0-responsible_parties-INITIAL_FORMS': '0',
        'tasks-0-contact_persons-TOTAL_FORMS': '1',
        'tasks-0-contact_persons-INITIAL_FORMS': '1',
        'tasks-0-contact_persons-0-id': str(assignment.pk),
        'tasks-0-contact_persons-0-person': str(consultant.pk),
    }

    form = _form_class(rf, plan_admin_user, action)(data=data, instance=action)

    assert form.is_valid(), form.formsets['tasks'].forms[0].formsets['contact_persons'].forms[0].errors


def test_an_organization_assigned_to_a_task_stays_a_valid_choice(rf, action, plan_admin_user):
    """
    An organization can leave the plan's hierarchy while a task is still assigned to it.

    As with the people above, the stored value must keep validating, or the action cannot be saved at
    all until the assignment is deleted.
    """
    organization = OrganizationFactory.create()
    action.plan.related_organizations.add(organization)
    task = ActionTaskFactory.create(action=action)
    assignment = ActionTaskResponsiblePartyFactory.create(task=task, organization=organization)
    action.plan.related_organizations.remove(organization)
    assert organization not in Organization.objects.available_for_plan(action.plan)

    data = _base_post_data(action) | {
        'tasks-TOTAL_FORMS': '1',
        'tasks-INITIAL_FORMS': '1',
        'tasks-0-id': str(task.pk),
        'tasks-0-name': task.name,
        'tasks-0-due_at': str(task.due_at),
        'tasks-0-state': task.state,
        'tasks-0-responsible_parties-TOTAL_FORMS': '1',
        'tasks-0-responsible_parties-INITIAL_FORMS': '1',
        'tasks-0-responsible_parties-0-id': str(assignment.pk),
        'tasks-0-responsible_parties-0-organization': str(organization.pk),
        'tasks-0-contact_persons-TOTAL_FORMS': '0',
        'tasks-0-contact_persons-INITIAL_FORMS': '0',
    }

    form = _form_class(rf, plan_admin_user, action)(data=data, instance=action)

    assert form.is_valid(), form.formsets['tasks'].forms[0].formsets['responsible_parties'].forms[0].errors


def test_rest_api_does_not_query_an_organization_per_redacted_contact(api_client, plan, action, action_task_list_url):
    """
    At the `NAME` level the redacted copy carries the person's organization, which has to be prefetched.

    Otherwise the anonymous task list costs one organization query per assignment.
    """
    plan.features.contact_persons_public_data = PlanFeatures.ContactPersonsPublicData.NAME
    plan.features.save()

    def count_queries_for(assignment_count: int) -> int:
        task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
        for _i in range(assignment_count):
            ActionTaskContactFactory.create(task=task)
        with CaptureQueriesContext(connection) as ctx:
            response = api_client.get(action_task_list_url)
        assert response.status_code == 200
        return len(ctx)

    few = count_queries_for(2)
    many = count_queries_for(6)

    assert many <= few, f'{many} queries with four more assignments than the {few} needed before'


def test_a_departed_organization_cannot_be_assigned_to_another_task(rf, action, plan_admin_user):
    """
    Keeping a stored value valid must not make it valid everywhere.

    An organization that has left the plan stays acceptable on the assignment that already holds it,
    but posting it onto a different task is a cross-plan assignment and has to be rejected.
    """
    organization = OrganizationFactory.create()
    action.plan.related_organizations.add(organization)
    grandfathered_task = ActionTaskFactory.create(action=action)
    ActionTaskResponsiblePartyFactory.create(task=grandfathered_task, organization=organization)
    other_task = ActionTaskFactory.create(action=action)
    action.plan.related_organizations.remove(organization)

    data = _base_post_data(action) | {
        'tasks-TOTAL_FORMS': '1',
        'tasks-INITIAL_FORMS': '1',
        'tasks-0-id': str(other_task.pk),
        'tasks-0-name': other_task.name,
        'tasks-0-due_at': str(other_task.due_at),
        'tasks-0-state': other_task.state,
        'tasks-0-responsible_parties-TOTAL_FORMS': '1',
        'tasks-0-responsible_parties-INITIAL_FORMS': '0',
        'tasks-0-responsible_parties-0-organization': str(organization.pk),
        'tasks-0-contact_persons-TOTAL_FORMS': '0',
        'tasks-0-contact_persons-INITIAL_FORMS': '0',
    }

    form = _form_class(rf, plan_admin_user, action)(data=data, instance=action)

    assert not form.is_valid(), 'a departed organization must not be assignable to a new task'


def test_related_plan_actions_do_not_query_a_person_per_assignment(graphql_client_query_data, plan_factory, action_factory):
    """
    `relatedPlanActions` returns other plans' actions, whose people also have to come from the cache.

    Each plan holds its own cache, so a resolver that reaches across plans has to fill all of them. The
    budget is the same one that `test_graphql_task_assignments_do_not_scale_with_task_count` pins;
    without the caches each assignment cost a query of its own on top.
    """

    def related_plan_with_tasks(task_count: int):
        parent = plan_factory()
        child = plan_factory()
        parent.related_plans.add(child)
        action = action_factory(plan=child)
        for _i in range(task_count):
            task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
            ActionTaskContactFactory.create(task=task)
        return parent

    def count_queries_for(parent) -> int:
        query = """
            query($plan: ID!) {
              relatedPlanActions(plan: $plan) { tasks { contactPersons { person { firstName } } } }
            }
        """
        with CaptureQueriesContext(connection) as ctx:
            data = graphql_client_query_data(query, variables={'plan': parent.identifier})
        assert [t for a in data['relatedPlanActions'] for t in a['tasks']]
        return len(ctx)

    task_counts = (2, 6)
    small = count_queries_for(related_plan_with_tasks(task_counts[0]))
    large = count_queries_for(related_plan_with_tasks(task_counts[1]))

    assert large == small, f'{large} queries for {task_counts[1]} tasks vs {small} for {task_counts[0]}'


def test_related_plan_actions_do_not_load_people_of_untouched_plans(graphql_client_query_data, plan_factory, action_factory):
    """
    Filling a plan's people costs several queries, so it happens on first use.

    A regional deployment relates dozens of plans; a query that asks for nothing about people must not
    pay for any of them.
    """

    def parent_with_related_plans(count: int):
        parent = plan_factory()
        for _i in range(count):
            child = plan_factory()
            parent.related_plans.add(child)
            action_factory(plan=child)
        return parent

    def count_queries_for(parent) -> int:
        with CaptureQueriesContext(connection) as ctx:
            data = graphql_client_query_data(
                'query($plan: ID!) { relatedPlanActions(plan: $plan) { id } }',
                variables={'plan': parent.identifier},
            )
        assert data['relatedPlanActions']
        return len(ctx)

    few = count_queries_for(parent_with_related_plans(2))
    many = count_queries_for(parent_with_related_plans(6))

    assert many <= few, f'{many} queries for six related plans against {few} for two'


def _disable_task_assignees(plan) -> None:
    plan.features.has_action_task_assignees = False
    plan.features.save()


def test_the_feature_is_off_by_default(plan_factory, monkeypatch):
    """Existing and new customers must not get the feature until someone turns it on for them."""
    monkeypatch.undo()  # drop this module's autouse override of the field default

    assert plan_factory().features.has_action_task_assignees is False


def test_the_assignment_panels_are_absent_without_the_feature(rf, action, plan_admin_user):
    _disable_task_assignees(action.plan)

    nested = _form_class(rf, plan_admin_user, action).formsets['tasks'].form.formsets

    assert 'responsible_parties' not in nested
    assert 'contact_persons' not in nested


def test_graphql_hides_assignments_without_the_feature(graphql_client_query_data, plan, action):
    """A plan that loses the feature must stop publishing the assignments it already has."""
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    ActionTaskResponsiblePartyFactory.create(task=task)
    ActionTaskContactFactory.create(task=task)
    _disable_task_assignees(plan)

    data = graphql_client_query_data(
        """
        query($plan: ID!) {
          planActions(plan: $plan) {
            tasks { responsibleParties { id } contactPersons { id } }
          }
        }
        """,
        variables={'plan': plan.identifier},
    )

    tasks = [t for a in data['planActions'] for t in a['tasks']]
    assert tasks[0]['responsibleParties'] == []
    assert tasks[0]['contactPersons'] == []


def test_rest_api_hides_assignments_without_the_feature(api_client, plan, action, action_task_list_url):
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    ActionTaskResponsiblePartyFactory.create(task=task)
    ActionTaskContactFactory.create(task=task)
    _disable_task_assignees(plan)

    response = api_client.get(action_task_list_url)

    assert response.status_code == 200
    (payload,) = [t for t in response.json()['results'] if t['id'] == task.pk]
    assert payload['responsible_parties'] == []
    assert payload['contact_persons'] == []


def test_the_feature_flag_is_exposed_to_the_public_ui(graphql_client_query_data, plan):
    """The public UI branches on the plan's features, so the flag has to be readable there."""
    data = graphql_client_query_data(
        'query($plan: ID!) { plan(id: $plan) { features { hasActionTaskAssignees } } }',
        variables={'plan': plan.identifier},
    )

    assert data['plan']['features']['hasActionTaskAssignees'] is True


def test_a_query_without_assignee_fields_does_not_load_them(graphql_client_query_data, plan, action):
    """
    Assignments are loaded only when a query asks for them.

    Most action queries ask nothing about assignees, and every query against a plan without the feature
    asks nothing that can be answered, so neither should pay for loading them.
    """
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    ActionTaskResponsiblePartyFactory.create(task=task)
    ActionTaskContactFactory.create(task=task)

    def count_queries_for(query: str) -> int:
        with CaptureQueriesContext(connection) as ctx:
            data = graphql_client_query_data(query, variables={'plan': plan.identifier})
        assert data['planActions']
        return len(ctx)

    without = count_queries_for('query($plan: ID!) { planActions(plan: $plan) { tasks { name } } }')
    with_assignees = count_queries_for(
        """
        query($plan: ID!) {
          planActions(plan: $plan) { tasks { responsibleParties { id } contactPersons { id } } }
        }
        """
    )

    assert with_assignees > without, 'the assignments are loaded when they are asked for'
    assert with_assignees - without == 3, (
        f'{with_assignees - without} extra queries; one per relation and one for the field customizations are expected'
    )


def test_a_plan_without_the_feature_does_not_load_assignments(graphql_client_query_data, plan, action):
    """Selecting the fields on a plan that lacks the feature costs nothing: the answer is empty."""
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    ActionTaskResponsiblePartyFactory.create(task=task)
    ActionTaskContactFactory.create(task=task)
    query = """
        query($plan: ID!) {
          planActions(plan: $plan) { tasks { responsibleParties { id } contactPersons { id } } }
        }
    """

    def count_queries() -> int:
        with CaptureQueriesContext(connection) as ctx:
            graphql_client_query_data(query, variables={'plan': plan.identifier})
        return len(ctx)

    with_feature = count_queries()
    _disable_task_assignees(plan)
    without_feature = count_queries()

    assert without_feature < with_feature


def test_rest_api_does_not_read_assignments_of_a_plan_without_the_feature(api_client, plan, action, action_task_list_url):
    """A plan without the feature answers with empty lists, so its assignments are not worth reading."""
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    ActionTaskResponsiblePartyFactory.create(task=task)
    ActionTaskContactFactory.create(task=task)

    def count_queries() -> int:
        with CaptureQueriesContext(connection) as ctx:
            assert api_client.get(action_task_list_url).status_code == 200
        return len(ctx)

    with_feature = count_queries()
    _disable_task_assignees(plan)
    without_feature = count_queries()

    assert without_feature < with_feature


def test_a_task_assignee_is_not_a_plan_person_without_the_feature(plan, action):
    """
    A person whose only tie to the plan is a hidden assignment must not be reachable through its people.

    `available_for_plan(include_contact_persons=True)` feeds the person endpoints and the choosers, so
    counting them there would expose exactly what the feature is off to hide.
    """
    consultant = PersonFactory.create()
    task = ActionTaskFactory.create(action=action)
    ActionTaskContactFactory.create(task=task, person=consultant)
    assert consultant in Person.objects.available_for_plan(plan, include_contact_persons=True)

    _disable_task_assignees(plan)

    assert consultant not in Person.objects.available_for_plan(plan, include_contact_persons=True)


def test_a_draft_shows_its_own_task_assignments(graphql_client_query_data, client, plan, action, plan_admin_user):
    """
    An action asked for at a draft state is rebuilt from its revision, assignments and all.

    Serving them from the plan cache would answer with what is published, so an assignee added in the
    draft would be missing and one removed there would still be listed. The revision content is edited
    directly, as the other revision tests do, so that it genuinely differs from the database.
    """
    from wagtail.models import Revision

    published_org = OrganizationFactory.create()
    draft_org = OrganizationFactory.create()
    plan.related_organizations.add(published_org, draft_org)
    published_person = PersonFactory.create(organization=plan.organization)
    draft_person = PersonFactory.create(organization=plan.organization)
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    ActionTaskResponsiblePartyFactory.create(task=task, organization=published_org)
    ActionTaskContactFactory.create(task=task, person=published_person)
    action.refresh_from_db()

    content = action.serializable_data()
    content.setdefault('attributes', {})
    (party,) = content['tasks'][0]['responsible_parties']
    party['organization'] = draft_org.pk
    (contact,) = content['tasks'][0]['contact_persons']
    contact['person'] = draft_person.pk
    base_revision = action.save_revision(user=plan_admin_user)
    revision: Revision = Revision(
        content_type=base_revision.content_type,
        base_content_type=base_revision.base_content_type,
        object_id=str(action.pk),
    )
    revision.content = content
    revision.save()
    action.latest_revision = revision
    action.has_unpublished_changes = True
    action.save(update_fields=['latest_revision', 'has_unpublished_changes'])
    assert [rp.organization for rp in task.responsible_parties.all()] == [published_org], 'the database is unchanged'
    # A draft is only served to someone who may see it; anonymous callers get the published action.
    client.force_login(plan_admin_user)

    data = graphql_client_query_data(
        """
        query($plan: ID!) @workflow(state: DRAFT) {
          planActions(plan: $plan) {
            tasks {
              responsibleParties { organization { name } }
              contactPersons { person { firstName } }
            }
          }
        }
        """,
        variables={'plan': plan.identifier},
    )

    names = [rp['organization']['name'] for a in data['planActions'] for t in a['tasks'] for rp in t['responsibleParties']]
    assert names == [draft_org.name], f'the draft holds {draft_org.name}, the database {published_org.name}'
    people = [cp['person']['firstName'] for a in data['planActions'] for t in a['tasks'] for cp in t['contactPersons']]
    assert people == [draft_person.first_name]


# --- Visibility of the assignments outside the admin ------------------------------------------------------
#
# A plan's field customization of a task relation decides who sees it in the public GraphQL API and in REST
# too, not only in the admin. The customization is checked against the task's action, so the
# contact-person and moderator levels mean the contact persons of that action. (`ActionContactPerson.role`
# defaults to moderator, so the `action_contact_person` fixture is one.)

VisibleFor = InstancesVisibleForMixin.VisibleFor
EditableBy = InstancesEditableByMixin.EditableBy
READERS = ('anonymous', 'authenticated', 'action_contact', 'other_action_contact', 'plan_admin')
VISIBLE_TO: dict[str, set[str]] = {
    VisibleFor.PUBLIC: set(READERS),
    VisibleFor.AUTHENTICATED: {'authenticated', 'action_contact', 'other_action_contact', 'plan_admin'},
    VisibleFor.CONTACT_PERSONS: {'action_contact', 'plan_admin'},
    VisibleFor.MODERATORS: {'action_contact', 'plan_admin'},
    VisibleFor.PLAN_ADMINS: {'plan_admin'},
}


def _log_in_reader(client, reader: str, action: Action, request) -> None:
    if reader == 'anonymous':
        return
    if reader == 'authenticated':
        # Someone with a person in no role of the plan; the action queries require a person.
        user = PersonFactory.create(user=UserFactory.create()).user
    elif reader == 'action_contact':
        user = request.getfixturevalue('action_contact_person_user')
    elif reader == 'other_action_contact':
        other_action = ActionFactory.create(plan=action.plan)
        user = PersonFactory.create(contact_for_actions=[other_action], user=UserFactory.create()).user
    else:
        user = request.getfixturevalue('plan_admin_user')
    client.force_login(user)


def _task_with_assignments(action: Action) -> ActionTask:
    """Create a task with one of each assignment, in a plan that publishes its contact persons in full."""
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    ActionTaskResponsiblePartyFactory.create(task=task)
    ActionTaskContactFactory.create(task=task, person=PersonFactory.create(organization=action.plan.organization))
    action.plan.features.contact_persons_public_data = PlanFeatures.ContactPersonsPublicData.ALL
    action.plan.features.save()
    return task


TASK_ASSIGNMENTS_QUERY = """
    query($plan: ID!) {
      planActions(plan: $plan) {
        tasks { responsibleParties { organization { id } } contactPersons { person { id } } }
      }
    }
"""


@pytest.mark.parametrize('relation', TASK_ASSIGNMENT_RELATIONS)
@pytest.mark.parametrize('visible_for', list(VISIBLE_TO))
@pytest.mark.parametrize('reader', READERS)
def test_graphql_follows_the_customized_visibility(
    graphql_client_query_data, client, request, action, relation, visible_for, reader
):
    _task_with_assignments(action)
    _customize(action.plan, relation, visible_for=visible_for, editable_by=EditableBy.PLAN_ADMINS)
    _log_in_reader(client, reader, action, request)

    data = graphql_client_query_data(TASK_ASSIGNMENTS_QUERY, variables={'plan': action.plan.identifier})

    (task,) = [t for a in data['planActions'] for t in a['tasks']]
    field = {'responsible_parties': 'responsibleParties', 'contact_persons': 'contactPersons'}[relation]
    other_field = {'responsibleParties': 'contactPersons', 'contactPersons': 'responsibleParties'}[field]
    assert bool(task[field]) == (reader in VISIBLE_TO[visible_for])
    assert len(task[other_field]) == 1, 'the other relation is not customized and stays public'


def test_graphql_customization_is_checked_against_the_tasks_own_action(
    graphql_client_query_data, client, action, action_contact_person_user
):
    """A contact person of one action sees "contact persons only" assignments of that action's tasks alone."""
    _task_with_assignments(action)
    other_action = ActionFactory.create(plan=action.plan)
    _task_with_assignments(other_action)
    _customize(
        action.plan,
        'responsible_parties',
        visible_for=VisibleFor.CONTACT_PERSONS,
        editable_by=EditableBy.PLAN_ADMINS,
    )
    client.force_login(action_contact_person_user)

    data = graphql_client_query_data(
        """
        query($plan: ID!) { planActions(plan: $plan) { id tasks { responsibleParties { id } } } }
        """,
        variables={'plan': action.plan.identifier},
    )

    visible = {a['id']: bool(a['tasks'][0]['responsibleParties']) for a in data['planActions']}
    assert visible == {str(action.pk): True, str(other_action.pk): False}


def test_graphql_customization_wins_over_published_contact_persons(graphql_client_query_data, action):
    """Contact persons need both settings: the customization hides them even if the plan publishes them."""
    _task_with_assignments(action)
    _customize(
        action.plan,
        'contact_persons',
        visible_for=VisibleFor.PLAN_ADMINS,
        editable_by=EditableBy.PLAN_ADMINS,
    )

    data = graphql_client_query_data(TASK_ASSIGNMENTS_QUERY, variables={'plan': action.plan.identifier})

    (task,) = [t for a in data['planActions'] for t in a['tasks']]
    assert task['contactPersons'] == []


def test_graphql_plan_setting_wins_over_a_public_customization(graphql_client_query_data, action):
    """...and the plan's contact-person setting still hides them if the customization is public."""
    _task_with_assignments(action)
    _customize(action.plan, 'contact_persons', visible_for=VisibleFor.PUBLIC, editable_by=EditableBy.PLAN_ADMINS)
    action.plan.features.contact_persons_public_data = PlanFeatures.ContactPersonsPublicData.NONE
    action.plan.features.save()

    data = graphql_client_query_data(TASK_ASSIGNMENTS_QUERY, variables={'plan': action.plan.identifier})

    (task,) = [t for a in data['planActions'] for t in a['tasks']]
    assert task['contactPersons'] == []


def test_graphql_hides_draft_assignments_too(graphql_client_query_data, client, plan, action, action_contact_person_user):
    """A draft is rebuilt from its revision, which must not bypass the customization."""
    _task_with_assignments(action)
    action.refresh_from_db()
    action.save_revision(user=action_contact_person_user)
    action.has_unpublished_changes = True
    action.save(update_fields=['has_unpublished_changes'])
    _customize(
        plan,
        'responsible_parties',
        visible_for=VisibleFor.PLAN_ADMINS,
        editable_by=EditableBy.PLAN_ADMINS,
    )
    client.force_login(action_contact_person_user)

    data = graphql_client_query_data(
        """
        query($plan: ID!) @workflow(state: DRAFT) {
          planActions(plan: $plan) { tasks { responsibleParties { id } contactPersons { id } } }
        }
        """,
        variables={'plan': plan.identifier},
    )

    (task,) = [t for a in data['planActions'] for t in a['tasks']]
    assert task['responsibleParties'] == []
    assert len(task['contactPersons']) == 1


def test_graphql_customizations_cost_one_query_per_plan(graphql_client_query_data, plan, action_factory):
    """The customizations are read once for the plan, not once per task."""

    def count_queries() -> int:
        with CaptureQueriesContext(connection) as ctx:
            graphql_client_query_data(TASK_ASSIGNMENTS_QUERY, variables={'plan': plan.identifier})
        return len(ctx)

    _task_with_assignments(action_factory.create(plan=plan))
    _customize(plan, 'responsible_parties', visible_for=VisibleFor.PUBLIC, editable_by=EditableBy.PLAN_ADMINS)
    baseline = count_queries()
    for _ in range(3):
        _task_with_assignments(action_factory.create(plan=plan))

    assert count_queries() == baseline


def test_graphql_does_not_apply_action_level_customizations(graphql_client_query_data, action):
    """
    Customizations of the action's own relations still affect only the admin.

    Plans may already restrict those for the admin, and enforcing that publicly would take data off their sites.
    """
    ActionResponsiblePartyFactory.create(action=action, organization=action.plan.organization)
    BuiltInFieldCustomizationFactory.create(
        plan=action.plan,
        content_type=ContentType.objects.get_for_model(Action),
        field_name='responsible_parties',
        instances_visible_for=VisibleFor.PLAN_ADMINS,
    )

    data = graphql_client_query_data(
        'query($plan: ID!) { planActions(plan: $plan) { id responsibleParties { id } } }',
        variables={'plan': action.plan.identifier},
    )

    (payload,) = [a for a in data['planActions'] if a['id'] == str(action.pk)]
    assert payload['responsibleParties']


@pytest.mark.parametrize(
    ('visible_for', 'reader', 'visible'),
    [
        (VisibleFor.PLAN_ADMINS, 'anonymous', False),
        (VisibleFor.PLAN_ADMINS, 'plan_admin', True),
        (VisibleFor.CONTACT_PERSONS, 'action_contact', True),
        (VisibleFor.CONTACT_PERSONS, 'other_action_contact', False),
    ],
)
@pytest.mark.parametrize('relation', TASK_ASSIGNMENT_RELATIONS)
def test_rest_api_follows_the_customized_visibility(
    api_client, request, action, action_task_list_url, relation, visible_for, reader, visible
):
    task = _task_with_assignments(action)
    _customize(action.plan, relation, visible_for=visible_for, editable_by=EditableBy.PLAN_ADMINS)
    _log_in_reader(api_client, reader, action, request)

    response = api_client.get(action_task_list_url)

    assert response.status_code == 200
    (payload,) = [t for t in response.json()['results'] if t['id'] == task.pk]
    assert bool(payload[relation]) == visible


def test_rest_api_customizations_cost_one_query_per_plan(api_client, plan, action_factory, action_task_list_url):
    def count_queries() -> int:
        with CaptureQueriesContext(connection) as ctx:
            assert api_client.get(action_task_list_url).status_code == 200
        return len(ctx)

    _task_with_assignments(action_factory.create(plan=plan))
    _customize(plan, 'responsible_parties', visible_for=VisibleFor.PUBLIC, editable_by=EditableBy.PLAN_ADMINS)
    baseline = count_queries()
    for _ in range(3):
        _task_with_assignments(action_factory.create(plan=plan))

    assert count_queries() == baseline


@pytest.mark.parametrize(
    ('relation', 'visible_for', 'contact_persons_public_data', 'public'),
    [
        ('responsible_parties', VisibleFor.PUBLIC, PlanFeatures.ContactPersonsPublicData.ALL, True),
        ('responsible_parties', VisibleFor.AUTHENTICATED, PlanFeatures.ContactPersonsPublicData.ALL, False),
        ('contact_persons', VisibleFor.PUBLIC, PlanFeatures.ContactPersonsPublicData.ALL, True),
        ('contact_persons', VisibleFor.PUBLIC, PlanFeatures.ContactPersonsPublicData.NONE, False),
        ('contact_persons', VisibleFor.PLAN_ADMINS, PlanFeatures.ContactPersonsPublicData.ALL, False),
    ],
)
def test_assignment_panel_headings_tell_whether_the_relation_is_public(
    action, plan_admin_user, relation, visible_for, contact_persons_public_data, public
):
    features = action.plan.features
    features.display_field_visibility_restrictions = True
    features.contact_persons_public_data = contact_persons_public_data
    features.save()
    _customize(action.plan, relation, visible_for=visible_for, editable_by=EditableBy.PLAN_ADMINS)

    panels = ActionViewSet().get_task_panels(plan_admin_user, action.plan, action)

    (panel,) = [p for p in panels if getattr(p, 'relation_name', None) == relation]
    assert ('Non-public field' not in str(panel.heading)) == public


# --- Writing the assignments through REST ------------------------------------------------------------------
#
# The action table editor reads the tasks from the REST endpoint and writes them back with a bulk PUT, the
# assignments included. A write takes the shape a read has; the join rows' ids in it are ignored.


def _task_payload(task: ActionTask, **fields) -> dict:
    return {
        'id': task.pk,
        'action': task.action_id,
        'name': task.name,
        'due_at': str(task.due_at),
        'state': task.state,
        **fields,
    }


def _assignable_organization(plan) -> Organization:
    organization = OrganizationFactory.create()
    plan.related_organizations.add(organization)
    return organization


def _assignable_person(plan) -> Person:
    return PersonFactory.create(organization=plan.organization)


def _assigned_organization_ids(task: ActionTask) -> set[int]:
    return set(ActionTaskResponsibleParty.objects.filter(task=task).values_list('organization_id', flat=True))


def _assigned_person_ids(task: ActionTask) -> set[int]:
    return set(ActionTaskContactPerson.objects.filter(task=task).values_list('person_id', flat=True))


def test_rest_api_sets_and_clears_the_assignments_of_a_task(api_client, plan, action, action_task_list_url, plan_admin_user):
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    kept = _assignable_organization(plan)
    ActionTaskResponsiblePartyFactory.create(task=task, organization=kept)
    removed = ActionTaskResponsiblePartyFactory.create(task=task, organization=_assignable_organization(plan))
    added = _assignable_organization(plan)
    person = _assignable_person(plan)
    api_client.force_login(plan_admin_user)

    response = api_client.put(
        action_task_list_url,
        data=[
            _task_payload(
                task,
                # `id` is the row id the editor read; it is ignored.
                responsible_parties=[{'id': 12345, 'organization': kept.pk}, {'organization': added.pk}],
                contact_persons=[{'person': person.pk}],
            )
        ],
    )

    assert response.status_code == 200, response.content
    assert _assigned_organization_ids(task) == {kept.pk, added.pk}
    assert not ActionTaskResponsibleParty.objects.filter(pk=removed.pk).exists()
    assert _assigned_person_ids(task) == {person.pk}
    (payload,) = response.json()
    assert {rp['organization'] for rp in payload['responsible_parties']} == {kept.pk, added.pk}, 'the response is stale'
    assert [cp['person'] for cp in payload['contact_persons']] == [person.pk]

    response = api_client.put(action_task_list_url, data=[_task_payload(task, responsible_parties=[], contact_persons=[])])

    assert response.status_code == 200, response.content
    assert _assigned_organization_ids(task) == set()
    assert _assigned_person_ids(task) == set()


def test_rest_api_keeps_the_assignments_if_the_fields_are_left_out(
    api_client, plan, action, action_task_list_url, plan_admin_user
):
    task = _task_with_assignments(action)
    before = (_assigned_organization_ids(task), _assigned_person_ids(task))
    api_client.force_login(plan_admin_user)

    response = api_client.put(action_task_list_url, data=[_task_payload(task, state=ActionTask.IN_PROGRESS)])

    assert response.status_code == 200, response.content
    assert (_assigned_organization_ids(task), _assigned_person_ids(task)) == before


def test_rest_api_creates_a_task_with_assignments(api_client, plan, action, action_task_list_url, plan_admin_user):
    organization = _assignable_organization(plan)
    person = _assignable_person(plan)
    api_client.force_login(plan_admin_user)

    response = api_client.post(
        action_task_list_url,
        data={
            'action': action.pk,
            'name': 'Insulate the depot',
            'due_at': '2027-01-01',
            'state': ActionTask.NOT_STARTED,
            'responsible_parties': [{'organization': organization.pk}],
            'contact_persons': [{'person': person.pk}],
        },
    )

    assert response.status_code == 201, response.content
    task = ActionTask.objects.get(pk=response.json()['id'])
    assert _assigned_organization_ids(task) == {organization.pk}
    assert _assigned_person_ids(task) == {person.pk}


@pytest.mark.parametrize(
    ('relation', 'key', 'make_foreign'),
    [
        ('responsible_parties', 'organization', OrganizationFactory.create),
        ('contact_persons', 'person', PersonFactory.create),
    ],
)
def test_rest_api_rejects_assignees_from_outside_the_plan(
    api_client, action, action_task_list_url, plan_admin_user, relation, key, make_foreign
):
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    foreign = make_foreign()
    api_client.force_login(plan_admin_user)

    response = api_client.put(action_task_list_url, data=[_task_payload(task, **{relation: [{key: foreign.pk}]})])

    assert response.status_code == 400, response.content
    assert relation in response.json()['0']
    assert getattr(task, relation).count() == 0


@pytest.mark.parametrize(
    ('relation', 'key', 'make_assignable'),
    [
        ('responsible_parties', 'organization', _assignable_organization),
        ('contact_persons', 'person', _assignable_person),
    ],
)
def test_rest_api_rejects_duplicate_assignees(
    api_client, plan, action, action_task_list_url, plan_admin_user, relation, key, make_assignable
):
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    assignee = make_assignable(plan)
    api_client.force_login(plan_admin_user)

    response = api_client.put(
        action_task_list_url, data=[_task_payload(task, **{relation: [{key: assignee.pk}, {key: assignee.pk}]})]
    )

    assert response.status_code == 400
    assert relation in response.json()['0']


@pytest.mark.parametrize('value', ['nope', [1], [{'organization': 'x'}], [{'organization': True}]])
def test_rest_api_rejects_malformed_assignments(api_client, action, action_task_list_url, plan_admin_user, value):
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    api_client.force_login(plan_admin_user)

    response = api_client.put(action_task_list_url, data=[_task_payload(task, responsible_parties=value)])

    assert response.status_code == 400
    assert 'responsible_parties' in response.json()['0']


def test_rest_api_names_a_departed_organization(api_client, plan, action, action_task_list_url, plan_admin_user):
    """
    The plan's organizations no longer include one that left it, so the task has to name it itself.

    Otherwise the table editor could only show the id of an assignment it keeps.
    """
    departed = _assignable_organization(plan)
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    ActionTaskResponsiblePartyFactory.create(task=task, organization=departed)
    plan.related_organizations.remove(departed)
    api_client.force_login(plan_admin_user)

    (payload,) = [t for t in api_client.get(action_task_list_url).json()['results'] if t['id'] == task.pk]
    assert [(rp['organization'], rp['organization_name']) for rp in payload['responsible_parties']] == [
        (departed.pk, departed.name)
    ]

    response = api_client.put(
        action_task_list_url, data=[_task_payload(task, responsible_parties=payload['responsible_parties'])]
    )

    assert response.status_code == 200, response.content
    (written,) = response.json()
    assert [rp['organization_name'] for rp in written['responsible_parties']] == [departed.name]


def test_rest_api_keeps_a_departed_organization_on_its_task_only(api_client, plan, action, action_task_list_url, plan_admin_user):
    """As in the admin form: an organization that left the plan stays valid where it is, but nowhere else."""
    departed = _assignable_organization(plan)
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    other_task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    ActionTaskResponsiblePartyFactory.create(task=task, organization=departed)
    plan.related_organizations.remove(departed)
    newcomer = _assignable_organization(plan)
    api_client.force_login(plan_admin_user)

    response = api_client.put(
        action_task_list_url,
        data=[_task_payload(task, responsible_parties=[{'organization': departed.pk}, {'organization': newcomer.pk}])],
    )

    assert response.status_code == 200, response.content
    assert _assigned_organization_ids(task) == {departed.pk, newcomer.pk}

    response = api_client.put(
        action_task_list_url, data=[_task_payload(other_task, responsible_parties=[{'organization': departed.pk}])]
    )

    assert response.status_code == 400
    assert _assigned_organization_ids(other_task) == set()


def test_rest_api_ignores_assignments_without_the_feature(api_client, plan, action, action_task_list_url, plan_admin_user):
    """The editor may send the fields back regardless; they are dropped, and what is stored stays."""
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    stored = ActionTaskResponsiblePartyFactory.create(task=task, organization=_assignable_organization(plan))
    plan.features.has_action_task_assignees = False
    plan.features.save()
    api_client.force_login(plan_admin_user)

    response = api_client.put(
        action_task_list_url,
        data=[_task_payload(task, responsible_parties=[], contact_persons=[{'person': _assignable_person(plan).pk}])],
    )

    assert response.status_code == 200, response.content
    assert _assigned_organization_ids(task) == {stored.organization_id}
    assert _assigned_person_ids(task) == set()


@pytest.mark.parametrize('relation', TASK_ASSIGNMENT_RELATIONS)
def test_rest_api_rejects_changing_a_relation_the_user_may_not_edit(
    api_client, plan, action, action_task_list_url, action_contact_person_user, relation
):
    task = _task_with_assignments(action)
    before = (_assigned_organization_ids(task), _assigned_person_ids(task))
    _customize(plan, relation, visible_for=VisibleFor.PUBLIC, editable_by=EditableBy.PLAN_ADMINS)
    api_client.force_login(action_contact_person_user)

    response = api_client.put(action_task_list_url, data=[_task_payload(task, **{relation: []})])

    assert response.status_code == 400
    assert relation in response.json()['0']
    assert (_assigned_organization_ids(task), _assigned_person_ids(task)) == before


def test_rest_api_accepts_an_unchanged_relation_the_user_may_not_edit(
    api_client, plan, action, action_task_list_url, action_contact_person_user
):
    """The editor sends every task back whole, so a read-only relation must survive its own round trip."""
    task = _task_with_assignments(action)
    _customize(plan, 'responsible_parties', visible_for=VisibleFor.PUBLIC, editable_by=EditableBy.PLAN_ADMINS)
    api_client.force_login(action_contact_person_user)
    (read,) = [t for t in api_client.get(action_task_list_url).json()['results'] if t['id'] == task.pk]

    response = api_client.put(
        action_task_list_url,
        data=[
            _task_payload(task, state=ActionTask.IN_PROGRESS)
            | {
                'responsible_parties': read['responsible_parties'],
                'contact_persons': read['contact_persons'],
            }
        ],
    )

    assert response.status_code == 200, response.content
    task.refresh_from_db()
    assert task.state == ActionTask.IN_PROGRESS


def test_rest_api_compares_each_bulk_row_with_its_own_task(
    api_client, plan, action, action_task_list_url, action_contact_person_user
):
    """
    In a bulk update, each row has to be checked against its own task, not another one of the batch.

    Each task here holds a different organization, and the user may not change them, so the update only passes
    if every row is compared with what its own task stores.
    """
    tasks = [ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1)) for _ in range(2)]
    for task in tasks:
        ActionTaskResponsiblePartyFactory.create(task=task, organization=_assignable_organization(plan))
    _customize(plan, 'responsible_parties', visible_for=VisibleFor.PUBLIC, editable_by=EditableBy.PLAN_ADMINS)
    api_client.force_login(action_contact_person_user)

    response = api_client.put(
        action_task_list_url,
        data=[
            _task_payload(
                task,
                responsible_parties=[{'organization': organization_id} for organization_id in _assigned_organization_ids(task)],
            )
            for task in tasks
        ],
    )

    assert response.status_code == 200, response.content


@pytest.mark.parametrize('relation', TASK_ASSIGNMENT_RELATIONS)
def test_rest_api_ignores_a_relation_hidden_from_the_user(
    api_client, plan, action, action_task_list_url, action_contact_person_user, relation
):
    """Hidden from the user, the relation reads as empty; writing that back must not delete anything."""
    task = _task_with_assignments(action)
    before = (_assigned_organization_ids(task), _assigned_person_ids(task))
    _customize(plan, relation, visible_for=VisibleFor.PLAN_ADMINS, editable_by=EditableBy.AUTHENTICATED)
    api_client.force_login(action_contact_person_user)

    response = api_client.put(action_task_list_url, data=[_task_payload(task, **{relation: []})])

    assert response.status_code == 200, response.content
    assert (_assigned_organization_ids(task), _assigned_person_ids(task)) == before


def test_rest_api_round_trip_keeps_contact_persons_the_plan_hides(
    api_client, plan, action, action_task_list_url, action_contact_person_user
):
    """
    Under "do not show contact persons", someone who may edit the action still reads them all.

    The editor writes back what it read, so reading the redacted (empty) list would delete them.
    """
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    assignment = ActionTaskContactFactory.create(task=task, person=_assignable_person(plan))
    plan.features.contact_persons_public_data = PlanFeatures.ContactPersonsPublicData.NONE
    plan.features.save()

    (anonymous_read,) = [t for t in api_client.get(action_task_list_url).json()['results'] if t['id'] == task.pk]
    assert anonymous_read['contact_persons'] == []

    outsider = PersonFactory.create(user=UserFactory.create()).user
    api_client.force_login(outsider)
    (outsider_read,) = [t for t in api_client.get(action_task_list_url).json()['results'] if t['id'] == task.pk]
    assert outsider_read['contact_persons'] == []

    api_client.force_login(action_contact_person_user)
    (read,) = [t for t in api_client.get(action_task_list_url).json()['results'] if t['id'] == task.pk]
    assert [cp['person'] for cp in read['contact_persons']] == [assignment.person_id]

    response = api_client.put(action_task_list_url, data=[_task_payload(task) | {'contact_persons': read['contact_persons']}])

    assert response.status_code == 200, response.content
    assert _assigned_person_ids(task) == {assignment.person_id}


def test_rest_api_removal_is_dropped_from_the_actions_draft(api_client, plan, action, action_task_list_url, plan_admin_user):
    """A draft that still names a deleted row fails to publish, so the row must leave the draft too."""
    task = ActionTaskFactory.create(action=action, due_at=datetime.date(2027, 1, 1))
    assignment = ActionTaskResponsiblePartyFactory.create(task=task, organization=_assignable_organization(plan))
    action.refresh_from_db()
    revision = action.save_revision(user=plan_admin_user)
    api_client.force_login(plan_admin_user)

    response = api_client.put(action_task_list_url, data=[_task_payload(task, responsible_parties=[])])

    assert response.status_code == 200, response.content
    revision.refresh_from_db()
    (draft_task,) = revision.content['tasks']
    (draft_assignment,) = draft_task['responsible_parties']
    assert draft_assignment['organization'] == assignment.organization_id
    assert draft_assignment['pk'] is None


def test_rest_api_bulk_write_costs_a_fixed_number_of_queries_per_assignment(
    api_client, plan, action_factory, action_task_list_url, plan_admin_user
):
    """
    Writing assignments must not check permissions or candidates once per task.

    Per task, what the write adds is reading the task's rows, inserting the new one and reading them again for
    the response. Anything else per task would be the customizations, the plan or its candidates loaded again.
    """
    organization = _assignable_organization(plan)
    _customize(plan, 'responsible_parties', visible_for=VisibleFor.PUBLIC, editable_by=EditableBy.AUTHENTICATED)
    api_client.force_login(plan_admin_user)

    def count_queries(n: int, *, with_assignments: bool) -> int:
        tasks = [
            ActionTaskFactory.create(action=action_factory.create(plan=plan), due_at=datetime.date(2027, 1, 1)) for _ in range(n)
        ]
        assignments = {'responsible_parties': [{'organization': organization.pk}]} if with_assignments else {}
        with CaptureQueriesContext(connection) as ctx:
            response = api_client.put(action_task_list_url, data=[_task_payload(task, **assignments) for task in tasks])
        assert response.status_code == 200, response.content
        return len(ctx)

    count_queries(1, with_assignments=True)  # warm up whatever is cached per process

    def added_by_assignments(n: int) -> int:
        return count_queries(n, with_assignments=True) - count_queries(n, with_assignments=False)

    assert added_by_assignments(4) - added_by_assignments(2) == 2 * 3
