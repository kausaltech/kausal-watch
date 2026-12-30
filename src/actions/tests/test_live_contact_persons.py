"""On moderated plans, contact person changes saved in a draft apply to the live action at once."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from aplans.cache import PlanSpecificCache
from aplans.graphql_types import WorkflowStateEnum

from actions.drafts import ActionChanges, AttributeChange, ContactPersonChange, save_action_changes
from actions.models import Action, ActionContactPerson
from actions.models.attributes import AttributeText, AttributeType
from actions.schema import Query
from actions.tests import action_admin_helpers as h
from actions.tests.factories import ActionContactFactory, ActionFactory, AttributeTextFactory, PlanFactory
from actions.tests.test_draft_references import edit_post_data
from actions.tests.test_drafts import action_attribute_type
from actions.wagtail_hooks import ContactPersonsChangeFormatter
from admin_site.tests.factories import ClientPlanFactory
from audit_logging.models import PlanScopedModelLogEntry
from people.tests.factories import PersonFactory
from users.tests.factories import UserFactory

if TYPE_CHECKING:
    import django.test.client

    from actions.models import Plan
    from people.models import Person
    from users.models import User

pytestmark = pytest.mark.django_db

EDITOR = ActionContactPerson.Role.EDITOR
MODERATOR = ActionContactPerson.Role.MODERATOR
LOG_ACTION = 'action.contact_persons.change'


@pytest.fixture
def moderated_plan() -> Plan:
    plan = PlanFactory.create()
    h.enable_moderation(plan)
    ClientPlanFactory.create(plan=plan)
    return plan


@pytest.fixture
def action(moderated_plan: Plan) -> Action:
    return ActionFactory.create(plan=moderated_plan)


def person_with_user(plan: Plan) -> Person:
    return PersonFactory.create(user=UserFactory.create(), organization=plan.organization)


def set_contact_persons(action: Action, *persons: tuple[Person, str]) -> None:
    action.refresh_from_db()
    save_action_changes(
        h.plan_admin_for(action),
        action.plan,
        [ActionChanges(action.pk, action.version, contact_persons=[ContactPersonChange(p.pk, role) for p, role in persons])],
    )


def live_contact_persons(action: Action) -> list[tuple[int, str]]:
    return list(ActionContactPerson.objects.filter(action=action).values_list('person_id', 'role'))


def draft_contact_persons(action: Action) -> list[tuple[int, str]]:
    draft = Action.objects.get(pk=action.pk).get_latest_revision_as_object()
    return [(c.person_id, c.role) for c in draft.contact_persons.all()]


def can_edit(user: User, action: Action) -> bool:
    return Action.objects.qs.modifiable_by(user).filter(pk=action.pk).exists()


def log_entries(action: Action):
    return PlanScopedModelLogEntry.objects.filter(action=LOG_ACTION, object_id=str(action.pk))


def test_added_contact_person_may_edit_at_once(action: Action):
    person = person_with_user(action.plan)
    assert person.user is not None
    assert not can_edit(person.user, action)

    set_contact_persons(action, (person, EDITOR))

    assert can_edit(person.user, action)


def test_removed_contact_person_loses_rights_at_once(action: Action):
    person = person_with_user(action.plan)
    assert person.user is not None
    ActionContactFactory.create(action=action, person=person, role=EDITOR)
    assert can_edit(person.user, action)

    set_contact_persons(action)

    assert not can_edit(person.user, action)


def test_new_moderator_may_approve_at_once(action: Action):
    person = person_with_user(action.plan)
    assert person.user is not None

    set_contact_persons(action, (person, MODERATOR))

    assert person.user.can_approve_action(Action.objects.get(pk=action.pk))


def test_edit_form_writes_contact_persons_live(action: Action, client: django.test.client.Client):
    person = person_with_user(action.plan)
    assert person.user is not None
    post_data = edit_post_data(
        action,
        **{
            'contact_persons_editor-TOTAL_FORMS': '1',
            'contact_persons_editor-0-id': '',
            'contact_persons_editor-0-person': person.pk,
            'contact_persons_editor-0-ORDER': '1',
        },
    )
    client.force_login(h.plan_admin_for(action))

    response = client.post(action.get_admin_edit_url(), data=post_data)

    assert response.status_code == 302
    assert live_contact_persons(action) == [(person.pk, EDITOR)]
    assert can_edit(person.user, action)


def has_draft(action: Action) -> bool:
    return Action.objects.get(pk=action.pk).has_unpublished_changes


def test_contact_person_change_alone_leaves_no_draft(action: Action):
    person = person_with_user(action.plan)

    set_contact_persons(action, (person, MODERATOR))

    live = Action.objects.get(pk=action.pk)
    assert not live.has_unpublished_changes
    assert live.live_revision_id == live.latest_revision_id
    assert draft_contact_persons(action) == [(person.pk, MODERATOR)]


def test_contact_person_change_with_other_changes_leaves_a_draft(action: Action):
    person = person_with_user(action.plan)
    action.refresh_from_db()

    save_action_changes(
        h.plan_admin_for(action),
        action.plan,
        [
            ActionChanges(
                action.pk,
                action.version,
                fields={'name': 'Draft name'},
                contact_persons=[ContactPersonChange(person.pk, MODERATOR)],
            )
        ],
    )

    assert has_draft(action)
    assert live_contact_persons(action) == [(person.pk, MODERATOR)]
    assert Action.objects.get(pk=action.pk).name != 'Draft name'


@pytest.mark.parametrize('has_live_revision', [False, True])
def test_zero_saved_with_contact_persons_leaves_a_draft(moderated_plan: Plan, has_live_revision: bool):
    action = ActionFactory.create(plan=moderated_plan, internal_priority=None)
    if has_live_revision:
        action.save_revision().publish(skip_permission_checks=True)
    person = person_with_user(moderated_plan)
    draft = Action.objects.get(pk=action.pk).get_latest_revision_as_object()
    draft.internal_priority = 0
    draft.contact_persons = [ActionContactPerson(person=person, role=MODERATOR)]

    draft.save_revision()

    assert has_draft(action)
    assert live_contact_persons(action) == [(person.pk, MODERATOR)]


def test_contact_person_change_keeps_an_existing_draft(action: Action):
    action.refresh_from_db()
    save_action_changes(
        h.plan_admin_for(action), action.plan, [ActionChanges(action.pk, action.version, fields={'name': 'Draft name'})]
    )
    person = person_with_user(action.plan)

    set_contact_persons(action, (person, MODERATOR))

    assert has_draft(action)
    assert Action.objects.get(pk=action.pk).get_latest_revision_as_object().name == 'Draft name'


def test_edit_form_contact_person_change_alone_leaves_no_draft(action: Action, client: django.test.client.Client):
    person = person_with_user(action.plan)

    response = h.post_edit(
        client,
        h.plan_admin_for(action),
        action,
        None,
        **{
            'contact_persons_editor-TOTAL_FORMS': '1',
            'contact_persons_editor-0-id': '',
            'contact_persons_editor-0-person': person.pk,
            'contact_persons_editor-0-ORDER': '1',
        },
    )

    assert response.status_code == 302
    assert live_contact_persons(action) == [(person.pk, EDITOR)]
    assert not has_draft(action)


def contact_person_post_data(person: Person) -> dict[str, object]:
    return {
        'contact_persons_editor-TOTAL_FORMS': '1',
        'contact_persons_editor-0-id': '',
        'contact_persons_editor-0-person': person.pk,
        'contact_persons_editor-0-ORDER': '1',
    }


def publish_draft(action: Action, **fields: object) -> None:
    action.refresh_from_db()
    save_action_changes(h.plan_admin_for(action), action.plan, [ActionChanges(action.pk, action.version, fields=fields)])
    revision = Action.objects.get(pk=action.pk).latest_revision
    assert revision is not None
    revision.publish(user=h.plan_admin_for(action), skip_permission_checks=True)


def test_edit_form_keeps_a_change_back_to_an_outdated_live_revision(action: Action, client: django.test.client.Client):
    publish_draft(action, name='Published')
    # As saves without a revision, such as through the REST API, do
    Action.objects.filter(pk=action.pk).update(name='Changed live')
    person = person_with_user(action.plan)

    response = h.post_edit(client, h.plan_admin_for(action), action, None, name='Published', **contact_person_post_data(person))

    assert response.status_code == 302
    assert live_contact_persons(action) == [(person.pk, EDITOR)]
    assert has_draft(action)
    assert Action.objects.get(pk=action.pk).name == 'Changed live'
    assert Action.objects.get(pk=action.pk).get_latest_revision_as_object().name == 'Published'


def test_table_keeps_a_change_back_to_an_outdated_live_revision(action: Action):
    publish_draft(action, name='Published')
    Action.objects.filter(pk=action.pk).update(name='Changed live')
    person = person_with_user(action.plan)
    action.refresh_from_db()

    save_action_changes(
        h.plan_admin_for(action),
        action.plan,
        [
            ActionChanges(
                action.pk,
                action.version,
                fields={'name': 'Published'},
                contact_persons=[ContactPersonChange(person.pk, MODERATOR)],
            )
        ],
    )

    assert has_draft(action)
    assert Action.objects.get(pk=action.pk).get_latest_revision_as_object().name == 'Published'


def test_edit_form_keeps_an_attribute_change_back_to_an_outdated_live_revision(action: Action, client: django.test.client.Client):
    attribute_type = action_attribute_type(action.plan, AttributeType.AttributeFormat.TEXT)
    action.refresh_from_db()
    save_action_changes(
        h.plan_admin_for(action),
        action.plan,
        [ActionChanges(action.pk, action.version, attributes=[AttributeChange(attribute_type.pk, text='Published')])],
    )
    revision = Action.objects.get(pk=action.pk).latest_revision
    assert revision is not None
    revision.publish(user=h.plan_admin_for(action), skip_permission_checks=True)
    AttributeText.objects.filter(type=attribute_type, object_id=action.pk).update(text='Changed live')
    person = person_with_user(action.plan)

    response = h.post_edit(
        client,
        h.plan_admin_for(action),
        action,
        None,
        **{f'attribute_type_{attribute_type.pk}': 'Published'},
        **contact_person_post_data(person),
    )

    assert response.status_code == 302
    assert has_draft(action)
    assert AttributeText.objects.get(type=attribute_type, object_id=action.pk).text == 'Changed live'


@pytest.mark.parametrize('has_live_revision', [False, True])
def test_edit_form_contact_person_change_alone_leaves_no_draft_with_attributes(
    moderated_plan: Plan, has_live_revision: bool, client: django.test.client.Client
):
    action = ActionFactory.create(plan=moderated_plan)
    attribute_type = action_attribute_type(moderated_plan, AttributeType.AttributeFormat.TEXT)
    AttributeTextFactory.create(type=attribute_type, content_object=action, text='Stored')
    if has_live_revision:
        action.save_revision().publish(skip_permission_checks=True)
    person = person_with_user(moderated_plan)

    response = h.post_edit(client, h.plan_admin_for(action), action, None, **contact_person_post_data(person))

    assert response.status_code == 302
    assert live_contact_persons(action) == [(person.pk, EDITOR)]
    assert not has_draft(action)


def test_edit_form_swaps_contact_persons_between_roles(action: Action, client: django.test.client.Client):
    editor, moderator = person_with_user(action.plan), person_with_user(action.plan)
    ActionContactFactory.create(action=action, person=editor, role=EDITOR)
    ActionContactFactory.create(action=action, person=moderator, role=MODERATOR)

    response = h.post_edit(
        client,
        h.plan_admin_for(action),
        action,
        None,
        **{'contact_persons_editor-0-person': moderator.pk, 'contact_persons_moderator-0-person': editor.pk},
    )

    assert response.status_code == 302
    assert sorted(live_contact_persons(action)) == sorted([(moderator.pk, EDITOR), (editor.pk, MODERATOR)])


def test_table_swaps_contact_persons_between_roles(action: Action):
    editor, moderator = person_with_user(action.plan), person_with_user(action.plan)
    set_contact_persons(action, (editor, EDITOR), (moderator, MODERATOR))

    set_contact_persons(action, (moderator, EDITOR), (editor, MODERATOR))

    assert sorted(live_contact_persons(action)) == sorted([(moderator.pk, EDITOR), (editor.pk, MODERATOR)])


def test_draft_listing_shows_the_live_contact_persons(action: Action):
    person = person_with_user(action.plan)
    set_contact_persons(action, (person, MODERATOR))
    action.refresh_from_db()
    save_action_changes(
        h.plan_admin_for(action), action.plan, [ActionChanges(action.pk, action.version, fields={'name': 'Draft name'})]
    )
    # As the person edit form does
    ActionContactPerson.objects.filter(action=action).delete()

    listed = Query._resolve_plan_action_revisions(
        action.plan, WorkflowStateEnum.DRAFT, Action.objects.qs.filter(pk=action.pk), cache=PlanSpecificCache(action.plan)
    )

    assert [a.name for a in listed] == ['Draft name']
    assert list(listed[0].contact_persons.all()) == []


def test_publishing_an_older_draft_keeps_the_live_contact_persons(action: Action):
    first, second = person_with_user(action.plan), person_with_user(action.plan)
    set_contact_persons(action, (first, MODERATOR))
    older = Action.objects.get(pk=action.pk).latest_revision
    assert older is not None
    set_contact_persons(action, (second, MODERATOR))

    older.publish(user=h.plan_admin_for(action), skip_permission_checks=True)

    assert live_contact_persons(action) == [(second.pk, MODERATOR)]


def test_draft_shows_live_changes_made_elsewhere(action: Action):
    person = person_with_user(action.plan)
    set_contact_persons(action, (person, MODERATOR))

    # As the person edit form does
    ActionContactPerson.objects.filter(action=action).delete()

    assert draft_contact_persons(action) == []
    draft = Action.objects.get(pk=action.pk).get_latest_revision_as_object()
    draft.save_revision(user=h.plan_admin_for(action)).publish(skip_permission_checks=True)
    assert live_contact_persons(action) == []


def test_log_entry_lists_the_changes(action: Action):
    kept, removed, added = (person_with_user(action.plan) for _ in range(3))
    set_contact_persons(action, (kept, MODERATOR), (removed, EDITOR))
    log_entries(action).delete()

    set_contact_persons(action, (kept, EDITOR), (added, MODERATOR))

    entry = log_entries(action).get()
    assert entry.data == {
        'added': [{'id': added.pk, 'name': str(added), 'role': MODERATOR, 'primary_contact': False}],
        'removed': [{'id': removed.pk, 'name': str(removed), 'role': EDITOR, 'primary_contact': False}],
        'role_changed': [{'id': kept.pk, 'name': str(kept), 'role': EDITOR, 'primary_contact': False, 'old_role': MODERATOR}],
        'primary_contact_changed': [],
    }
    assert ContactPersonsChangeFormatter().format_message(entry) == (
        f'Contact persons changed. Added: {added} (Moderator). Removed: {removed} (Editor). '
        f'Role changed: {kept} (Moderator → Editor).'
    )


def test_log_entry_tells_primary_contact_changes(action: Action):
    made, unmade = person_with_user(action.plan), person_with_user(action.plan)
    ActionContactFactory.create(action=action, person=made, role=MODERATOR, primary_contact=False)
    ActionContactFactory.create(action=action, person=unmade, role=MODERATOR, primary_contact=True)
    draft = Action.objects.get(pk=action.pk).get_latest_revision_as_object()
    rows = {row.person_id: row for row in draft.contact_persons.all()}
    rows[made.pk].primary_contact = True
    rows[unmade.pk].primary_contact = False
    draft.contact_persons = list(rows.values())

    draft.save_revision()

    message = ContactPersonsChangeFormatter().format_message(log_entries(action).get())
    assert message == f'Contact persons changed. Made primary contact: {made}. No longer primary contact: {unmade}.'


def test_log_entry_leaves_out_roles_on_plans_without_them(action: Action):
    action.plan.features.has_action_contact_person_roles = False
    action.plan.features.save()
    person = person_with_user(action.plan)

    set_contact_persons(action, (person, MODERATOR))

    message = ContactPersonsChangeFormatter().format_message(log_entries(action).get())
    assert message == f'Contact persons changed. Added: {person}.'


def test_no_log_entry_without_contact_person_changes(action: Action):
    person = person_with_user(action.plan)
    set_contact_persons(action, (person, MODERATOR))
    log_entries(action).delete()

    set_contact_persons(action, (person, MODERATOR))
    Action.objects.get(pk=action.pk).get_latest_revision_as_object().save_revision()

    assert not log_entries(action).exists()


def test_plans_without_moderation_are_unchanged():
    action = ActionFactory.create()
    ClientPlanFactory.create(plan=action.plan)
    person = person_with_user(action.plan)

    set_contact_persons(action, (person, MODERATOR))

    assert live_contact_persons(action) == [(person.pk, MODERATOR)]
    assert not Action.objects.get(pk=action.pk).has_unpublished_changes
    assert not log_entries(action).exists()
