from __future__ import annotations

from itertools import permutations
from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.db.models import F
from django.urls import reverse

import pytest

from aplans.utils import InstancesEditableByMixin, RestrictedVisibilityModel

from actions.api import ActionSerializer, CategorySerializer, NonTreebeardModelWithTreePositionSerializerMixin
from actions.models import Action, ActionTask, Category, CategoryType
from actions.tests.factories import (
    ActionContactFactory,
    ActionFactory,
    CategoryFactory,
    CategoryTypeFactory,
    PlanFactory,
)
from actions.tests.utils import assert_log_entry_created, count_log_entries
from admin_site.tests.factories import BuiltInFieldCustomizationFactory
from audit_logging.models import PlanScopedModelLogEntry
from orgs.tests.factories import OrganizationFactory, OrganizationPlanAdminFactory
from people.tests.factories import PersonFactory

pytestmark = pytest.mark.django_db

INTERNAL = RestrictedVisibilityModel.VisibilityState.INTERNAL


def test_plan_api_get(api_client, plan_list_url, plan):
    response = api_client.get(plan_list_url)
    data = response.json_data
    assert data['count'] == 1
    assert len(data['results']) == 1

    obj = data['results'][0]
    assert obj['name'] == plan.name
    assert obj['identifier'] == plan.identifier
    # assert obj['image_url'] is None

    """
    schedule = ActionSchedule.objects.create(
        plan=plan, name='next year', begins_at='2019-01-01', ends_at='2019-12-31'
    )

    response = api_client.get(
        plan_list_url,
        data={'include': 'action_schedules'}
    )
    data = response.json_data
    assert data['count'] == 1
    assert len(data['included']) == 1
    assert data['included'][0]['attributes']['name'] == schedule.name
    assert data['included'][0]['id'] == str(schedule.id)
    """


def test_action_api_get(api_client, action_list_url, action):
    response = api_client.get(action_list_url)
    data = response.json_data
    assert data['count'] == 1
    assert len(data['results']) == 1

    obj = data['results'][0]
    assert obj['name'] == action.name
    assert obj['identifier'] == action.identifier
    assert obj['plan'] == action.plan_id


def test_action_api_excludes_pledges_when_feature_disabled(api_client, action_list_url, action: Action):
    action.plan.features.enable_community_engagement = False
    action.plan.features.save()

    response = api_client.get(action_list_url)
    obj = response.json_data['results'][0]
    assert 'pledges' not in obj


def test_action_api_includes_pledges_when_feature_enabled(api_client, action_list_url, action: Action):
    action.plan.features.enable_community_engagement = True
    action.plan.features.save()

    response = api_client.get(action_list_url)
    obj = response.json_data['results'][0]
    assert 'pledges' in obj


PERSON_COUNT = 10


def _person_detail_url(person) -> str:
    return reverse('person-detail', kwargs={'pk': person.pk})


def test_person_api_list_requires_plan_unauthenticated(api_client, person_list_url, action_contact_factory):
    action_contact_factory()
    response = api_client.get(person_list_url)
    assert response.status_code == 400
    assert list(response.json_data.keys()) == ['plan']


def test_person_api_detail_requires_plan_unauthenticated(api_client, action_contact_factory):
    person = action_contact_factory().person
    response = api_client.get(_person_detail_url(person))
    assert response.status_code == 400
    assert list(response.json_data.keys()) == ['plan']


def test_person_api_requires_plan_for_plan_admin(api_client, person_list_url):
    plan = PlanFactory.create()
    admin_person = PersonFactory.create(organization=plan.organization, general_admin_plans=[plan])
    api_client.force_login(admin_person.user)

    assert api_client.get(person_list_url).status_code == 400
    assert api_client.get(_person_detail_url(admin_person)).status_code == 400


def test_person_api_internal_plan_is_not_found_for_outsiders(api_client, person_list_url):
    internal_plan = PlanFactory.create(visibility=INTERNAL)
    ActionContactFactory.create(action__plan=internal_plan)

    response = api_client.get(person_list_url, {'plan': internal_plan.identifier})
    assert response.status_code == 404

    other_admin = PersonFactory.create(general_admin_plans=[PlanFactory.create()])
    api_client.force_login(other_admin.user)
    response = api_client.get(person_list_url, {'plan': internal_plan.identifier})
    assert response.status_code == 404


def test_person_api_internal_plan_is_readable_by_its_contact_person(api_client, person_list_url):
    internal_plan = PlanFactory.create(visibility=INTERNAL)
    contact_person = ActionContactFactory.create(action__plan=internal_plan).person
    api_client.force_login(contact_person.user)

    response = api_client.get(person_list_url, {'plan': internal_plan.identifier})
    assert response.status_code == 200
    assert contact_person.id in (d['id'] for d in response.json_data['results'])


def test_person_api_detail_is_scoped_to_plan(api_client):
    plan = PlanFactory.create()
    admin_person = PersonFactory.create(organization=plan.organization, general_admin_plans=[plan])
    person_in_plan = ActionContactFactory.create(action__plan=plan).person
    person_elsewhere = ActionContactFactory.create(action__plan=PlanFactory.create()).person
    api_client.force_login(admin_person.user)

    response = api_client.get(_person_detail_url(person_in_plan), {'plan': plan.identifier})
    assert response.status_code == 200
    assert response.json_data['id'] == person_in_plan.id

    response = api_client.get(_person_detail_url(person_elsewhere), {'plan': plan.identifier})
    assert response.status_code == 404


def test_person_api_get_for_plan_unauthenticated(api_client, person_list_url, plan, person):
    api_client.logout()
    response = api_client.get(person_list_url, data={'plan': plan.identifier})
    data = response.json_data
    assert response.status_code == 403
    keys = data.keys()
    assert len(keys) == 1
    assert 'detail' in keys


@pytest.mark.parametrize('admin_type', ['plan_admin', 'organization_plan_admin'])
def test_person_api_get_authenticated_and_authorized_for_single_plan(client, person_list_url, api_client, admin_type):
    plan_of_admin_person = PlanFactory.create()

    match admin_type:
        case 'plan_admin':
            admin_person = PersonFactory.create(
                organization=plan_of_admin_person.organization,
                general_admin_plans=[plan_of_admin_person],
            )
        case 'organization_plan_admin':
            admin_person = PersonFactory.create(organization=plan_of_admin_person.organization)
            OrganizationPlanAdminFactory.create(
                person=admin_person, organization=plan_of_admin_person.organization, plan=plan_of_admin_person
            )
        case _:
            pytest.fail('Unexpected admin_type')

    plan_not_accessible_by_admin_person = PlanFactory.create()

    persons_found = [ActionContactFactory.create(action__plan=plan_of_admin_person).person for _ in range(PERSON_COUNT)]
    person_not_found = ActionContactFactory.create(action__plan=plan_not_accessible_by_admin_person).person

    api_client.force_login(admin_person.user)

    response = api_client.get(person_list_url, {'plan': plan_of_admin_person.identifier})
    data = response.json_data
    assert response.status_code == 200

    assert len(data['results']) == PERSON_COUNT + 1  # +1 for the admin themselves
    for person_found in (*persons_found, admin_person):
        result_person_data = next(x for x in data['results'] if x['id'] == person_found.id)
        assert result_person_data['first_name'] == person_found.first_name
        assert result_person_data['last_name'] == person_found.last_name
        assert result_person_data['email'] == person_found.email

    assert person_not_found.id not in (d['id'] for d in data['results'])


def test_person_api_get_authenticated_and_unauthorized(
    client, person_list_url, api_client, plan_factory, person_factory, action_contact_factory
):

    admin_person = person_factory(general_admin_plans=[plan_factory()])

    plan_auth_fail = plan_factory()
    action_contact_factory(action__plan=plan_auth_fail)
    api_client.force_login(admin_person.user)

    response = api_client.get(person_list_url, {'plan': plan_auth_fail.identifier})
    data = response.json_data
    assert response.status_code == 403
    keys = data.keys()
    assert len(keys) == 1
    assert 'detail' in keys


def test_person_api_get_unknown_plan(client, person_list_url, api_client, plan_factory, person_factory, action_contact_factory):

    plan = plan_factory()
    admin_person = person_factory(general_admin_plans=[plan])
    action_contact_factory(action__plan=plan)
    api_client.force_login(admin_person.user)

    response = api_client.get(person_list_url, {'plan': '__non-existent__'})
    data = response.json_data
    assert response.status_code == 404
    keys = data.keys()
    assert len(keys) == 1
    assert 'detail' in keys


def test_action_api_post_unauthenticated(api_client, action_list_url, action):
    response = api_client.post(action_list_url, {'name': 'foo'})
    assert response.status_code == 401


def test_action_api_put_unauthenticated(api_client, action, action_detail_url):
    response = api_client.put(
        action_detail_url,
        data={
            'id': action.pk,
            'identifier': action.identifier,
            'name': 'renamed',
        },
    )
    assert response.status_code == 401


def test_action_post_as_contact_person_denied(api_client, action_list_url):
    contact = ActionContactFactory.create()
    user = contact.person.user
    api_client.force_login(user)
    response = api_client.post(action_list_url, data={'name': 'bar'})
    assert response.status_code == 403


def test_action_put_as_contact_person_denied_for_other_action(api_client, action, action_detail_url):
    contact = ActionContactFactory.create(action__plan=action.plan)
    user = contact.person.user
    assert user
    assert not user.is_superuser
    assert action.plan not in user.person.general_admin_plans.all()
    assert contact.action != action
    api_client.force_login(user)
    response = api_client.put(
        action_detail_url,
        data={
            'identifier': 'ID-1',
            'id': action.id,
            'name': 'bar',
        },
    )
    assert response.status_code == 403


def test_action_bulk_put_as_contact_person_denied_for_other_action(api_client, action, action_list_url):
    contact = ActionContactFactory.create(action__plan=action.plan)
    user = contact.person.user
    assert user
    assert not user.is_superuser
    assert action.plan not in user.person.general_admin_plans.all()
    assert contact.action != action
    api_client.force_login(user)
    response = api_client.put(
        action_list_url,
        data=[
            {
                'identifier': 'ID-1',
                'id': action.id,
                'name': 'bar',
            }
        ],
    )
    assert response.status_code == 403


def test_action_put_as_contact_person_allowed_for_own_action(api_client, plan):
    contact = ActionContactFactory.create(action__plan=plan)
    user = contact.person.user
    assert user
    assert not user.is_superuser
    assert contact.action.plan not in user.person.general_admin_plans.all()
    api_client.force_login(user)
    url = reverse('action-detail', kwargs={'plan_pk': plan.pk, 'pk': contact.action.pk})
    response = api_client.put(url, data={'identifier': 'ID-1', 'id': contact.action.id, 'name': 'bar'})
    assert response.status_code == 200


def test_action_bulk_put_as_contact_person_allowed_for_own_action(api_client, plan, action_list_url):
    contact = ActionContactFactory.create(action__plan=plan)
    user = contact.person.user
    assert user
    assert not user.is_superuser
    assert contact.action.plan not in user.person.general_admin_plans.all()
    api_client.force_login(user)
    response = api_client.put(action_list_url, data=[{'identifier': 'ID-1', 'id': contact.action.id, 'name': 'bar'}])
    assert response.status_code == 200


def test_action_bulk_update_stale_version_returns_409(api_client, plan, plan_admin_user, action_list_url):
    """A bulk update carrying an out-of-date `version` token is rejected with 409, not applied."""
    action = ActionFactory.create(plan=plan)
    api_client.force_login(plan_admin_user)
    stale_version = action.version

    # First write with the current version succeeds and bumps `version`.
    first = api_client.put(
        action_list_url,
        data=[{'id': action.pk, 'identifier': action.identifier, 'name': 'first', 'version': stale_version}],
    )
    assert first.status_code == 200
    action.refresh_from_db()
    assert action.version == stale_version + 1

    # Reusing the now-stale version is rejected and does not overwrite the first write.
    second = api_client.put(
        action_list_url,
        data=[{'id': action.pk, 'identifier': action.identifier, 'name': 'second', 'version': stale_version}],
    )
    assert second.status_code == 409
    assert second.json_data['code'] == 'concurrent_modification'
    assert str(action.pk) in [str(cid) for cid in second.json_data['conflicting_ids']]

    action.refresh_from_db()
    assert action.name == 'first'


def test_action_update_bumps_updated_at(api_client, plan, plan_admin_user, action_list_url):
    """
    Every update stamps `updated_at`.

    It is now set centrally in `Action.save()` rather than in the serializer, so
    even a version-less bulk write (the path that used to rely on
    `ActionSerializer.update` setting it) still refreshes it.
    """
    action = ActionFactory.create(plan=plan)
    api_client.force_login(plan_admin_user)
    action.refresh_from_db()
    updated_at_before = action.updated_at

    # No `version` in the payload: exercises the branch that skips the CAS.
    resp = api_client.put(
        action_list_url,
        data=[{'id': action.pk, 'identifier': action.identifier, 'name': 'renamed'}],
    )
    assert resp.status_code == 200

    action.refresh_from_db()
    assert action.updated_at > updated_at_before


def test_action_save_bumps_version_so_stale_grid_write_conflicts(api_client, plan, plan_admin_user, action_list_url):
    """
    A plain model `save()` bumps `version`, so a stale grid write 409s.

    A `save()` from a non-grid path (e.g. the Wagtail admin form or a GraphQL
    mutation) bumps `version`, so a grid bulk write carrying the pre-save
    version is detected as stale and rejected with 409.
    """
    action = ActionFactory.create(plan=plan)
    api_client.force_login(plan_admin_user)
    stale_version = action.version

    # Simulate a non-grid write path: mutate the model directly and save().
    action.name = 'changed elsewhere'
    action.save()
    action.refresh_from_db()
    assert action.version == stale_version + 1

    # A targeted `update_fields` save also bumps `version` (the field is force-added).
    version_before_partial = action.version
    action.name = 'changed again'
    action.save(update_fields=['name'])
    action.refresh_from_db()
    assert action.version == version_before_partial + 1

    # A grid bulk update carrying the now-stale version is rejected, not applied.
    resp = api_client.put(
        action_list_url,
        data=[{'id': action.pk, 'identifier': action.identifier, 'name': 'grid', 'version': stale_version}],
    )
    assert resp.status_code == 409
    assert resp.json_data['code'] == 'concurrent_modification'

    action.refresh_from_db()
    assert action.name == 'changed again'


@pytest.mark.django_db
def test_stale_instance_save_bumps_version_atomically(plan):
    """
    A `save()` bumps `version` from the current DB value, not the stale in-memory one.

    A model instance loaded before another writer commits carries an
    out-of-date `version`. Bumping `self.version + 1` would let two such stale
    writers both persist the same token; the atomic `F('version') + 1` in
    `Action.save()` instead increments the current DB value, so the token still
    advances (and a grid client that saw the intermediate value detects the
    change).
    """
    action = ActionFactory.create(plan=plan)
    action.refresh_from_db()
    stale = Action.objects.get(pk=action.pk)  # in-memory snapshot at the current version
    baseline = stale.version

    # Another writer advances the row out from under the `stale` instance.
    Action.objects.filter(pk=action.pk).update(version=F('version') + 5)

    # `stale.version` is still `baseline`, but the save must build on the DB value.
    stale.name = 'saved from a stale instance'
    stale.save()

    stale.refresh_from_db()
    assert stale.version == baseline + 5 + 1


def test_reorder_bumps_version_of_shifted_siblings(api_client, plan, plan_admin_user, action_list_url):
    """
    A reorder bumps `version` on shifted siblings too, not just the moved row.

    Reordering an action shifts sibling `order` values via bulk_update (not
    `save()`); those shifted rows must still get `version` bumped, so a
    concurrent stale write to a merely-shifted row is rejected with 409 instead
    of silently overwriting the reorder.
    """
    actions = [ActionFactory.create(plan=plan) for _ in range(3)]
    api_client.force_login(plan_admin_user)

    def snapshot():
        return {a.pk: (a.order, a.version) for a in Action.objects.filter(plan=plan).only('order', 'version')}

    before = snapshot()
    moved, anchor = actions[-1], actions[0]

    resp = api_client.put(
        action_list_url,
        data=[
            {
                'id': moved.pk,
                'identifier': moved.identifier,
                'name': moved.name,
                'version': before[moved.pk][1],
                'left_sibling': str(anchor.uuid),
            }
        ],
    )
    assert resp.status_code == 200

    after = snapshot()
    # Every row whose order actually changed must have had its version bumped by
    # exactly one (idempotently — no double-bump for the moved row).
    shifted_others = []
    for pk, (order_before, version_before) in before.items():
        order_after, version_after = after[pk]
        if order_after != order_before:
            assert version_after == version_before + 1, f'action {pk} shifted without a matching version bump'
            if pk != moved.pk:
                shifted_others.append((pk, version_before))
    assert shifted_others, 'expected the reorder to shift at least one other action'

    # The response must carry the shifted siblings (which weren't in the request
    # body) with their fresh version, so the client can refresh its baseline and
    # not 409 against its own reorder.
    response_by_uuid = {str(o['uuid']): o for o in resp.json_data if isinstance(o, dict) and 'uuid' in o}
    # `previous_version` is the pre-bump token; it matches the client's token
    # because nobody else touched the sibling, so the client may adopt the new one.
    for pk, version_before in shifted_others:
        sibling = Action.objects.get(pk=pk)
        assert str(sibling.uuid) in response_by_uuid, f'shifted sibling {pk} missing from response'
        assert response_by_uuid[str(sibling.uuid)]['version'] == sibling.version
        assert response_by_uuid[str(sibling.uuid)]['previous_version'] == version_before

    # A grid write to a shifted sibling carrying its pre-reorder version is rejected.
    victim_pk, victim_stale_version = shifted_others[0]
    victim = Action.objects.get(pk=victim_pk)
    conflict = api_client.put(
        action_list_url,
        data=[{'id': victim.pk, 'identifier': victim.identifier, 'name': 'stale', 'version': victim_stale_version}],
    )
    assert conflict.status_code == 409


def test_reorder_version_bump_is_atomic_against_concurrent_edit(api_client, plan, plan_admin_user, action_list_url, monkeypatch):
    """
    The reorder `version` bump increments the current DB value, not a stale baseline.

    Otherwise an edit committed after the reorder snapshot could be masked (its
    bump silently overwritten). We simulate such an edit by advancing a shifted
    sibling's `version` mid-request, right before the reorder bump runs, and
    assert the reorder still advances past it. A `baseline + 1` implementation
    would regress the value here instead.
    """
    actions = [ActionFactory.create(plan=plan) for _ in range(3)]
    api_client.force_login(plan_admin_user)
    moved, anchor = actions[-1], actions[0]
    sibling_pks = [a.pk for a in actions if a.pk != moved.pk]

    def snapshot():
        return {a.pk: (a.order, a.version) for a in Action.objects.filter(plan=plan).only('order', 'version')}

    before = snapshot()
    original = NonTreebeardModelWithTreePositionSerializerMixin._update_tree_position

    def inject_then_reorder(self, instance, left_sibling_uuid):
        # Stand in for a concurrent edit that committed after this request loaded
        # its cache: advance the siblings' DB version out from under the snapshot,
        # right before the reorder bump runs.
        Action.objects.filter(pk__in=sibling_pks).update(version=F('version') + 10)
        return original(self, instance, left_sibling_uuid)

    monkeypatch.setattr(NonTreebeardModelWithTreePositionSerializerMixin, '_update_tree_position', inject_then_reorder)

    resp = api_client.put(
        action_list_url,
        data=[
            {
                'id': moved.pk,
                'identifier': moved.identifier,
                'name': moved.name,
                'version': moved.version,
                'left_sibling': str(anchor.uuid),
            }
        ],
    )
    assert resp.status_code == 200

    after = snapshot()
    shifted = [pk for pk in sibling_pks if after[pk][0] != before[pk][0]]
    assert shifted, 'test setup: the move was expected to shift at least one sibling'
    for pk in shifted:
        # Atomic increment of the injected value (+10, then +1). A stale
        # `baseline + 1` write would land on `before + 1` and silently drop the
        # concurrent +10 bump.
        assert after[pk][1] == before[pk][1] + 10 + 1, f'action {pk} reorder bump was not atomic'

    # The response must let the client see that the sibling changed under it: its
    # `previous_version` is the concurrent edit's token, not the client's, so the
    # client keeps its stale token (and 409s on the next edit) instead of
    # adopting the fresh one for stale contents.
    response_by_uuid = {str(o['uuid']): o for o in resp.json_data if isinstance(o, dict) and 'uuid' in o}
    for pk in shifted:
        row = response_by_uuid[str(Action.objects.get(pk=pk).uuid)]
        assert row['version'] == after[pk][1]
        assert row['previous_version'] == before[pk][1] + 10
        assert row['previous_version'] != before[pk][1]


def test_bulk_update_normalizes_submitted_order(api_client, plan, plan_admin_user, action_list_url):
    """
    A submitted `order` is normalized even if it normalizes back to the load-time value.

    `super().update()` persists the submitted `order` before the reorder pass
    normalizes it, so skipping rows whose order matches the load-time baseline
    would leave the raw submitted value in the database.
    """
    action = ActionFactory.create(plan=plan)
    assert Action.objects.filter(plan=plan).count() == 1
    # Start from the already-normalized position, so the normalized order equals
    # the load-time one.
    Action.objects.filter(pk=action.pk).update(order=0)
    action.refresh_from_db()
    api_client.force_login(plan_admin_user)

    resp = api_client.put(
        action_list_url,
        data=[
            {
                'id': action.pk,
                'identifier': action.identifier,
                'name': action.name,
                'version': action.version,
                'order': 50,
                'left_sibling': None,
            }
        ],
    )
    assert resp.status_code == 200
    assert resp.json_data[0]['order'] == 0

    action.refresh_from_db()
    assert action.order == 0


def test_bulk_create_keeps_orders_distinct(api_client, plan, plan_admin_user, action_list_url):
    """
    Creating several actions in one bulk POST leaves no two actions with the same order.

    Each created row refreshes the serializer's cache from the database while the
    earlier rows' reorder writes are still queued. A row that an earlier create
    shifted must still get a write from every later reorder pass; otherwise its
    stale queued write wins and collides with a later-created row.
    """
    x, y = ActionFactory.create(plan=plan), ActionFactory.create(plan=plan)
    Action.objects.filter(pk=x.pk).update(order=0)
    Action.objects.filter(pk=y.pk).update(order=1)
    api_client.force_login(plan_admin_user)

    resp = api_client.post(
        action_list_url,
        data=[
            {'identifier': 'A', 'name': 'A', 'plan': plan.pk, 'left_sibling': str(x.uuid)},
            {'identifier': 'B', 'name': 'B', 'plan': plan.pk, 'left_sibling': str(y.uuid)},
        ],
    )
    assert resp.status_code == 201

    orders = list(Action.objects.filter(plan=plan).values_list('order', flat=True))
    assert len(orders) == 4
    assert len(set(orders)) == len(orders), f'duplicate orders: {sorted(orders)}'


def _action_reindex_calls(search_task) -> list[str]:
    """Return the pks of the actions whose search re-indexing was enqueued."""
    return [call.args[2] for call in search_task.enqueue.call_args_list if call.args[:2] == ('actions', 'action')]


def _action_category_types(plan) -> tuple[CategoryType, CategoryType]:
    single, multiple = (
        CategoryTypeFactory.create(plan=plan, usable_for_actions=True, editable_for_actions=True, select_widget=widget)
        for widget in (CategoryType.SelectWidget.SINGLE, CategoryType.SelectWidget.MULTIPLE)
    )
    return single, multiple


def test_bulk_create_with_categories_indexes_each_action_once(api_client, plan, plan_admin_user, action_list_url):
    """
    Setting the categories of a created action saves them without re-indexing it for search.

    Categories are not indexed, but saving the whole action re-indexes it in every language, which
    costs seconds per action and category type with a remote Elasticsearch.
    """
    single, multiple = _action_category_types(plan)
    theme = CategoryFactory.create(type=single)
    tags = CategoryFactory.create_batch(2, type=multiple)
    api_client.force_login(plan_admin_user)

    with mock.patch('modelsearch.signal_handlers.insert_or_update_object_task') as search_task:
        resp = api_client.post(
            action_list_url,
            data=[
                {
                    'identifier': f'A{i}',
                    'name': f'A{i}',
                    'plan': plan.pk,
                    'categories': {single.identifier: theme.pk, multiple.identifier: [cat.pk for cat in tags]},
                }
                for i in range(2)
            ],
        )

    assert resp.status_code == 201, resp.json_data
    actions = list(Action.objects.filter(plan=plan, identifier__in=['A0', 'A1']))
    assert len(actions) == 2
    for action in actions:
        assert set(action.categories.all()) == {theme, *tags}
    assert sorted(_action_reindex_calls(search_task)) == sorted(str(action.pk) for action in actions)


def test_bulk_update_of_categories_saves_them_without_reindexing(api_client, plan, plan_admin_user, action_list_url):
    """Changing only an action's categories commits them and bumps its version once, without re-indexing it."""
    single, multiple = _action_category_types(plan)
    old_theme, new_theme = CategoryFactory.create_batch(2, type=single)
    tag = CategoryFactory.create(type=multiple)
    action = ActionFactory.create(plan=plan)
    action.categories.set([old_theme])
    action.save()
    action.refresh_from_db()
    version_before = action.version
    api_client.force_login(plan_admin_user)

    with mock.patch('modelsearch.signal_handlers.insert_or_update_object_task') as search_task:
        resp = api_client.put(
            action_list_url,
            data=[
                {
                    'id': action.pk,
                    'identifier': action.identifier,
                    'name': action.name,
                    'version': version_before,
                    'categories': {single.identifier: new_theme.pk, multiple.identifier: [tag.pk]},
                }
            ],
        )

    assert resp.status_code == 200, resp.json_data
    action = Action.objects.get(pk=action.pk)
    assert set(action.categories.all()) == {new_theme, tag}
    # One bump for the update itself and one for committing the categories, however many types changed
    assert action.version == version_before + 2
    # The update itself re-indexes the action (its name is indexed); the categories must not add more
    assert _action_reindex_calls(search_task) == [str(action.pk)]


def test_action_post_as_plan_admin_allowed(api_client, plan, action_list_url, plan_factory, person_factory):
    admin_person = person_factory(general_admin_plans=[plan])
    api_client.force_login(admin_person.user)
    response = api_client.post(action_list_url, data={'identifier': 'ID-1', 'name': '_name_', 'plan': plan.pk})
    assert response.status_code == 201

    # Verify that a log entry was created for the new action
    created_action = Action.objects.get(identifier='ID-1', plan=plan)
    assert_log_entry_created(created_action, 'wagtail.create', admin_person.user, plan)


def test_action_put_as_plan_admin_allowed(api_client, plan, action, action_detail_url, person_factory):
    plan_of_admin_person = action.plan
    admin_person = person_factory(general_admin_plans=[plan_of_admin_person])
    api_client.force_login(admin_person.user)
    response = api_client.put(
        action_detail_url, data={'id': action.pk, 'identifier': 'ID-1', 'name': 'bar', 'plan': plan_of_admin_person.pk}
    )
    assert response.status_code == 200

    # Verify that a log entry was created for the updated action
    action.refresh_from_db()
    assert_log_entry_created(action, 'wagtail.edit', admin_person.user, plan_of_admin_person)


def test_action_responsible_party_patch(api_client, action, action_detail_url, plan_admin_user):
    plan = action.plan
    plan_org = plan.organization
    other_org = OrganizationFactory.create()

    api_client.force_login(plan_admin_user)

    # Check that normal case works
    initial_log_count = count_log_entries(instance=action, action='wagtail.edit', plan=plan)
    response = api_client.patch(
        action_detail_url,
        data={
            'responsible_parties': [{'organization': plan_org.pk, 'role': None}],
        },
    )
    assert response.status_code == 200

    assert action.responsible_parties.count() == 1
    assert action.responsible_parties.first().organization == plan_org

    # Verify log entry was created for successful PATCH
    assert count_log_entries(instance=action, action='wagtail.edit', plan=plan) == initial_log_count + 1

    # Ensure that only orgs that are available for the plan
    # can be selected.
    response = api_client.patch(
        action_detail_url,
        data={
            'responsible_parties': [{'organization': other_org.pk, 'role': None}],
        },
    )
    assert response.status_code == 400

    current_log_count = count_log_entries(instance=action, action='wagtail.edit', plan=plan)
    response = api_client.patch(
        action_detail_url,
        data={
            'responsible_parties': [],
        },
    )
    assert response.status_code == 200
    assert action.responsible_parties.count() == 0

    # Verify log entry was created for second successful PATCH
    assert count_log_entries(instance=action, action='wagtail.edit', plan=plan) == current_log_count + 1

    response = api_client.patch(
        action_detail_url,
        data={
            'responsible_parties': [{'organization': 'abc', 'role': None}],
        },
    )
    assert response.status_code == 400

    response = api_client.patch(
        action_detail_url,
        data={
            'responsible_parties': {'organization': plan_org.pk, 'role': None},
        },
    )
    assert response.status_code == 400


def test_action_delete_creates_log_entry(api_client, plan, action_list_url, person_factory):
    """Test that deleting an action creates a PlanScopedModelLogEntry with action='wagtail.delete'."""
    admin_person = person_factory(general_admin_plans=[plan])
    api_client.force_login(admin_person.user)

    # Create an action to delete
    action = ActionFactory.create(plan=plan, identifier='DELETE-ME')
    action_pk = action.pk
    action_detail_url = reverse('action-detail', kwargs={'plan_pk': plan.pk, 'pk': action.pk})

    # Delete the action
    response = api_client.delete(action_detail_url)
    assert response.status_code == 204

    # Verify the action was deleted
    assert not Action.objects.filter(pk=action_pk).exists()

    # Verify that a log entry was created for the deletion
    content_type = ContentType.objects.get_for_model(Action, for_concrete_model=False)
    log_entry = PlanScopedModelLogEntry.objects.filter(
        content_type=content_type, object_id=str(action_pk), action='wagtail.delete', plan=plan
    ).first()
    assert log_entry is not None, f'Expected log entry for deleted action {action_pk}'
    assert log_entry.user_id == admin_person.user.pk


def test_openapi_schema(api_client, openapi_url):
    resp = api_client.get(openapi_url)
    assert resp.status_code == 200


def test_action_bulk_serializer_initial_order(plan):
    actions = [ActionFactory.create(plan=plan) for _ in range(4)]
    assert [action.order == i for i, action in enumerate(actions)]
    # Serialize these actions and use that as input for actually testing ActionSerializer initialized with `many=True`
    data = [ActionSerializer(action).data for action in actions]
    serializer = ActionSerializer(many=True, data=data, instance=plan.actions.all())
    assert serializer.is_valid()
    serializer.save()
    actions_after_save = list(plan.actions.all())
    assert actions_after_save == actions
    assert [a1.order == a2.order for a1, a2 in zip(actions_after_save, actions, strict=False)]


@pytest.mark.parametrize('order', permutations(range(3)))
def test_action_bulk_serializer_reorder(plan, order):
    actions = [ActionFactory.create(plan=plan) for _ in range(len(order))]
    # Reorder actions
    actions = [actions[i] for i in order]
    for i, action in enumerate(actions):
        action.order = i
    data = [ActionSerializer(action).data for action in actions]
    # The left_sibling values are not according to our new order because they are taken from the persisted values, so we
    # need to fix them.
    prev_action_data = None
    for action_data in data:
        action_data['left_sibling'] = prev_action_data['uuid'] if prev_action_data else None
        action_data.pop('order')  # should work without that
        prev_action_data = action_data
    serializer = ActionSerializer(many=True, data=data, instance=plan.actions.all())
    assert serializer.is_valid()
    serializer.save()
    actions_after_save = list(plan.actions.all())
    assert actions_after_save == actions
    assert [a1.order == a2.order for a1, a2 in zip(actions_after_save, actions, strict=False)]


def test_bulk_action_post_creates_individual_log_entries(api_client, plan, action_list_url, person_factory):
    """Test that bulk POST of actions creates individual PlanScopedModelLogEntry for each action."""
    admin_person = person_factory(general_admin_plans=[plan])
    api_client.force_login(admin_person.user)

    initial_log_count = PlanScopedModelLogEntry.objects.filter(plan=plan, action='wagtail.create').count()

    # Bulk create 3 actions
    response = api_client.post(
        action_list_url,
        data=[
            {'identifier': 'BULK-1', 'name': 'Action 1', 'plan': plan.pk},
            {'identifier': 'BULK-2', 'name': 'Action 2', 'plan': plan.pk},
            {'identifier': 'BULK-3', 'name': 'Action 3', 'plan': plan.pk},
        ],
    )
    assert response.status_code == 201

    # Verify 3 actions were created
    assert Action.objects.filter(plan=plan, identifier__startswith='BULK-').count() == 3

    # Verify that 3 log entries were created (one for each action)
    final_log_count = PlanScopedModelLogEntry.objects.filter(plan=plan, action='wagtail.create').count()
    assert final_log_count == initial_log_count + 3

    # Verify each action has its own log entry with correct object_id
    for identifier in ['BULK-1', 'BULK-2', 'BULK-3']:
        action = Action.objects.get(plan=plan, identifier=identifier)
        assert count_log_entries(instance=action, action='wagtail.create', plan=plan) == 1


def test_bulk_action_put_creates_individual_log_entries(api_client, plan, action_list_url, person_factory):
    """Test that bulk PUT of actions creates individual PlanScopedModelLogEntry for each action."""
    admin_person = person_factory(general_admin_plans=[plan])
    api_client.force_login(admin_person.user)

    # Create 3 actions to update
    actions = [ActionFactory.create(plan=plan, identifier=f'UPDATE-{i}', name=f'Original {i}') for i in range(1, 4)]

    # Clear any existing log entries for these actions to have a clean count
    initial_log_count = PlanScopedModelLogEntry.objects.filter(plan=plan, action='wagtail.edit').count()

    # Bulk update all 3 actions
    data = []
    for action in actions:
        serialized = ActionSerializer(action).data
        serialized['name'] = f'Updated {action.identifier}'
        data.append(serialized)

    response = api_client.put(action_list_url, data=data)
    assert response.status_code == 200

    # Verify that log entries were created for bulk update
    final_log_count = PlanScopedModelLogEntry.objects.filter(plan=plan, action='wagtail.edit').count()
    assert final_log_count > initial_log_count

    # Verify each action has at least one log entry
    for action in actions:
        action.refresh_from_db()
        # At minimum, there should be a wagtail.edit log entry
        total_logs = count_log_entries(instance=action, plan=plan)
        assert total_logs >= 1, f'Expected at least 1 log entry for action {action.identifier}'


def test_category_api_get(api_client, category_list_url, category):
    response = api_client.get(category_list_url)
    data = response.json_data
    assert data['count'] == 1
    assert len(data['results']) == 1

    obj = data['results'][0]
    assert obj['name'] == category.name
    assert obj['identifier'] == category.identifier


def test_category_post_creates_log_entry(api_client, plan, category_type, category_list_url, person_factory):
    """Test that creating a category creates a PlanScopedModelLogEntry with action='wagtail.create'."""
    admin_person = person_factory(general_admin_plans=[plan])
    api_client.force_login(admin_person.user)

    response = api_client.post(
        category_list_url, data={'identifier': 'CAT-1', 'name': 'Test Category', 'type': category_type.pk, 'parent': None}
    )
    assert response.status_code == 201

    created_category = Category.objects.get(identifier='CAT-1', type=category_type)
    assert_log_entry_created(created_category, 'wagtail.create', admin_person.user, plan)


def test_category_put_creates_log_entry(api_client, plan, category_type, category_list_url, category_factory, person_factory):
    """Test that updating a category creates a PlanScopedModelLogEntry with action='wagtail.edit'."""
    admin_person = person_factory(general_admin_plans=[plan])
    api_client.force_login(admin_person.user)

    category = category_factory(type=category_type, name='Original Name')
    category_detail_url = reverse(
        'category-detail', kwargs={'plan_pk': plan.pk, 'category_type_pk': category_type.pk, 'pk': category.pk}
    )

    response = api_client.put(
        category_detail_url,
        data={'identifier': category.identifier, 'name': 'Updated Name', 'type': category_type.pk, 'parent': None},
    )
    assert response.status_code == 200

    assert_log_entry_created(category, 'wagtail.edit', admin_person.user, plan)


def test_category_delete_creates_log_entry(api_client, plan, category_type, category_factory, person_factory):
    """Test that deleting a category creates a PlanScopedModelLogEntry with action='wagtail.delete'."""
    admin_person = person_factory(general_admin_plans=[plan])
    api_client.force_login(admin_person.user)

    category = category_factory(type=category_type, identifier='DELETE-CAT')
    category_pk = category.pk
    category_detail_url = reverse(
        'category-detail', kwargs={'plan_pk': plan.pk, 'category_type_pk': category_type.pk, 'pk': category.pk}
    )

    response = api_client.delete(category_detail_url)
    assert response.status_code == 204

    assert not Category.objects.filter(pk=category_pk).exists()

    content_type = ContentType.objects.get_for_model(Category, for_concrete_model=False)
    log_entry = PlanScopedModelLogEntry.objects.filter(
        content_type=content_type, object_id=str(category_pk), action='wagtail.delete', plan=plan
    ).first()
    assert log_entry is not None, f'Expected log entry for deleted category {category_pk}'
    assert log_entry.user_id == admin_person.user.pk


def test_bulk_category_post_creates_individual_log_entries(api_client, plan, category_type, category_list_url, person_factory):
    """Test that bulk POST of categories creates individual PlanScopedModelLogEntry for each category."""
    admin_person = person_factory(general_admin_plans=[plan])
    api_client.force_login(admin_person.user)

    initial_log_count = PlanScopedModelLogEntry.objects.filter(plan=plan, action='wagtail.create').count()

    response = api_client.post(
        category_list_url,
        data=[
            {'identifier': 'BULK-CAT-1', 'name': 'Category 1', 'type': category_type.pk, 'parent': None},
            {'identifier': 'BULK-CAT-2', 'name': 'Category 2', 'type': category_type.pk, 'parent': None},
            {'identifier': 'BULK-CAT-3', 'name': 'Category 3', 'type': category_type.pk, 'parent': None},
        ],
    )
    assert response.status_code == 201

    assert Category.objects.filter(type=category_type, identifier__startswith='BULK-CAT-').count() == 3

    final_log_count = PlanScopedModelLogEntry.objects.filter(plan=plan, action='wagtail.create').count()
    assert final_log_count == initial_log_count + 3, f'Expected 3 new log entries, got {final_log_count - initial_log_count}'


def test_bulk_category_put_creates_individual_log_entries(
    api_client, plan, category_type, category_list_url, category_factory, person_factory
):
    """Test that bulk PUT of categories creates individual PlanScopedModelLogEntry for each category."""
    admin_person = person_factory(general_admin_plans=[plan])
    api_client.force_login(admin_person.user)

    categories = [category_factory(type=category_type, identifier=f'UPDATE-CAT-{i}', name=f'Original {i}') for i in range(1, 4)]

    initial_log_count = PlanScopedModelLogEntry.objects.filter(plan=plan, action='wagtail.edit').count()

    data = []
    for category in categories:
        serialized = CategorySerializer(category).data
        serialized['name'] = f'Updated {category.identifier}'
        data.append(serialized)

    response = api_client.put(category_list_url, data=data)
    assert response.status_code == 200

    final_log_count = PlanScopedModelLogEntry.objects.filter(plan=plan, action='wagtail.edit').count()
    assert final_log_count == initial_log_count + 3, (
        f'Expected 3 new log entries for bulk update, got {final_log_count - initial_log_count}'
    )

    for category in categories:
        total_logs = count_log_entries(instance=category, plan=plan)
        assert total_logs >= 1, f'Expected at least 1 log entry for category {category.identifier}'


def test_action_task_post_creates_log_entry(api_client, plan, action, action_task_list_url, person_factory):
    """Test that creating an action task creates a PlanScopedModelLogEntry with action='wagtail.create'."""
    admin_person = person_factory(general_admin_plans=[plan])
    api_client.force_login(admin_person.user)

    response = api_client.post(
        action_task_list_url, data={'action': action.pk, 'name': 'Test Task', 'due_at': '2025-12-31', 'state': 'not_started'}
    )
    assert response.status_code == 201

    created_task = ActionTask.objects.get(action=action, name='Test Task')
    assert_log_entry_created(created_task, 'wagtail.create', admin_person.user, plan)


def test_action_task_put_creates_log_entry(api_client, plan, action, action_task_list_url, person_factory):
    """Test that updating an action task creates a PlanScopedModelLogEntry with action='wagtail.edit'."""
    admin_person = person_factory(general_admin_plans=[plan])
    api_client.force_login(admin_person.user)

    task = ActionTask.objects.create(action=action, name='Original Task', due_at='2025-12-31', state='not_started')
    task_detail_url = reverse('action-task-detail', kwargs={'plan_pk': plan.pk, 'pk': task.pk})

    response = api_client.put(
        task_detail_url, data={'action': action.pk, 'name': 'Updated Task', 'due_at': '2025-12-31', 'state': 'in_progress'}
    )
    assert response.status_code == 200

    assert_log_entry_created(task, 'wagtail.edit', admin_person.user, plan)


def test_action_task_put_rejects_irreparable_details(api_client, plan, action, person_factory):
    """Irreparable rich text in the task's core `details` field must 400, not 500."""
    admin_person = person_factory(general_admin_plans=[plan])
    api_client.force_login(admin_person.user)
    api_client.raise_request_exception = False

    task = ActionTask.objects.create(action=action, name='Task', due_at='2025-12-31', state='not_started')
    task_detail_url = reverse('action-task-detail', kwargs={'plan_pk': plan.pk, 'pk': task.pk})

    response = api_client.put(
        task_detail_url,
        data={
            'action': action.pk,
            'name': 'Task',
            'due_at': '2025-12-31',
            'state': 'in_progress',
            'details': '<p><em>crossed</p></em>',
        },
    )
    assert response.status_code == 400, response.content


def test_action_task_delete_creates_log_entry(api_client, plan, action, person_factory):
    """Test that deleting an action task creates a PlanScopedModelLogEntry with action='wagtail.delete'."""
    admin_person = person_factory(general_admin_plans=[plan])
    api_client.force_login(admin_person.user)

    task = ActionTask.objects.create(action=action, name='Task to Delete', due_at='2025-12-31', state='not_started')
    task_pk = task.pk
    task_detail_url = reverse('action-task-detail', kwargs={'plan_pk': plan.pk, 'pk': task.pk})

    response = api_client.delete(task_detail_url)
    assert response.status_code == 204

    assert not ActionTask.objects.filter(pk=task_pk).exists()

    content_type = ContentType.objects.get_for_model(ActionTask, for_concrete_model=False)
    log_entry = PlanScopedModelLogEntry.objects.filter(
        content_type=content_type, object_id=str(task_pk), action='wagtail.delete', plan=plan
    ).first()
    assert log_entry is not None, f'Expected log entry for deleted action task {task_pk}'
    assert log_entry.user_id == admin_person.user.pk


def test_bulk_action_task_post_creates_individual_log_entries(api_client, plan, action, action_task_list_url, person_factory):
    """Test that bulk POST of action tasks creates individual PlanScopedModelLogEntry for each task."""
    admin_person = person_factory(general_admin_plans=[plan])
    api_client.force_login(admin_person.user)

    initial_log_count = PlanScopedModelLogEntry.objects.filter(plan=plan, action='wagtail.create').count()

    response = api_client.post(
        action_task_list_url,
        data=[
            {'action': action.pk, 'name': 'Task 1', 'due_at': '2025-12-31', 'state': 'not_started'},
            {'action': action.pk, 'name': 'Task 2', 'due_at': '2025-12-31', 'state': 'not_started'},
            {'action': action.pk, 'name': 'Task 3', 'due_at': '2025-12-31', 'state': 'not_started'},
        ],
    )
    assert response.status_code == 201

    assert ActionTask.objects.filter(action=action, name__startswith='Task ').count() == 3

    final_log_count = PlanScopedModelLogEntry.objects.filter(plan=plan, action='wagtail.create').count()
    assert final_log_count == initial_log_count + 3, f'Expected 3 new log entries, got {final_log_count - initial_log_count}'


def test_bulk_action_task_put_creates_individual_log_entries(api_client, plan, action, action_task_list_url, person_factory):
    """Test that bulk PUT of action tasks creates individual PlanScopedModelLogEntry for each task."""
    admin_person = person_factory(general_admin_plans=[plan])
    api_client.force_login(admin_person.user)

    tasks = [
        ActionTask.objects.create(action=action, name=f'Original Task {i}', due_at='2025-12-31', state='not_started')
        for i in range(1, 4)
    ]

    initial_log_count = PlanScopedModelLogEntry.objects.filter(plan=plan, action='wagtail.edit').count()

    data = [
        {
            'id': task.id,
            'name': task.name,
            'state': 'in_progress',
            'due_at': '2025-12-31',
            'action': action.pk,
        }
        for task in tasks
    ]

    response = api_client.put(action_task_list_url, data=data)
    assert response.status_code == 200, response.content

    final_log_count = PlanScopedModelLogEntry.objects.filter(plan=plan, action='wagtail.edit').count()
    assert final_log_count == initial_log_count + 3, (
        f'Expected 3 new log entries for bulk update, got {final_log_count - initial_log_count}'
    )

    for task in tasks:
        total_logs = count_log_entries(instance=task, plan=plan)
        assert total_logs >= 1, f'Expected at least 1 log entry for task {task.name}'


@pytest.mark.parametrize(
    ('field_name', 'role'),
    [
        ('contact_persons', 'editor'),  # ActionContactPerson requires a role (no blank allowed)
        ('responsible_parties', None),  # ActionResponsibleParty allows blank/None role
    ],
)
def test_action_field_customization_restricts_editing(api_client, plan, action, field_name, role):
    """
    Test that BuiltInFieldCustomization restrictions are respected in the REST API.

    When a BuiltInFieldCustomization restricts editing of contact_persons or responsible_parties
    to plan_admins only, regular contact persons should not be able to modify those fields.
    """
    # Create a contact person for this action (not a plan admin)
    contact = ActionContactFactory.create(action=action)
    user = contact.person.user

    # Create a customization that restricts editing to plan admins only
    BuiltInFieldCustomizationFactory.create(
        plan=plan,
        field_name=field_name,
        instances_editable_by=InstancesEditableByMixin.EditableBy.PLAN_ADMINS,
    )

    api_client.force_login(user)
    url = reverse('action-detail', kwargs={'plan_pk': plan.pk, 'pk': action.pk})

    # Attempt to modify the restricted field
    if field_name == 'contact_persons':
        new_person = PersonFactory.create(organization=plan.organization)
        new_value = [{'person': new_person.pk, 'role': role}]
    else:  # responsible_parties
        new_value = [{'organization': plan.organization.pk, 'role': role}]

    response = api_client.patch(url, data={field_name: new_value})

    # Should be rejected because user is only a contact person, not a plan admin
    assert response.status_code == 400
    assert 'do not have permission' in response.json_data[field_name][0].lower()


@pytest.mark.parametrize(
    ('field_name', 'role'),
    [
        ('contact_persons', 'editor'),  # ActionContactPerson requires a role (no blank allowed)
        ('responsible_parties', None),  # ActionResponsibleParty allows blank/None role
    ],
)
def test_action_field_customization_allows_plan_admin(api_client, plan, action, field_name, role):
    """Test that plan admins can edit fields even when BuiltInFieldCustomization restricts to plan_admins."""

    # Create a plan admin
    admin_person = PersonFactory.create(general_admin_plans=[plan])

    # Create a customization that restricts editing to plan admins only
    BuiltInFieldCustomizationFactory.create(
        plan=plan,
        field_name=field_name,
        instances_editable_by=InstancesEditableByMixin.EditableBy.PLAN_ADMINS,
    )

    api_client.force_login(admin_person.user)
    url = reverse('action-detail', kwargs={'plan_pk': plan.pk, 'pk': action.pk})

    # Attempt to modify the restricted field
    if field_name == 'contact_persons':
        new_person = PersonFactory.create(organization=plan.organization)
        new_value = [{'person': new_person.pk, 'role': role}]
    else:  # responsible_parties
        new_value = [{'organization': plan.organization.pk, 'role': role}]

    response = api_client.patch(url, data={field_name: new_value})

    # Should succeed because user is a plan admin
    assert response.status_code == 200


def test_action_task_post_completed_without_completion_date_returns_400(api_client, plan, plan_admin_user, action_task_list_url):
    action = ActionFactory.create(plan=plan)
    api_client.force_login(plan_admin_user)
    response = api_client.post(
        action_task_list_url,
        data={
            'action': action.pk,
            'name': 'A completed task',
            'state': ActionTask.COMPLETED,
            'due_at': '2027-12-31',
        },
    )
    assert response.status_code == 400
    assert not ActionTask.objects.filter(action=action).exists()


def test_action_task_post_non_completed_with_completion_date_returns_400(api_client, plan, plan_admin_user, action_task_list_url):
    action = ActionFactory.create(plan=plan)
    api_client.force_login(plan_admin_user)
    response = api_client.post(
        action_task_list_url,
        data={
            'action': action.pk,
            'name': 'A not-started task with a completion date',
            'state': ActionTask.NOT_STARTED,
            'due_at': '2027-12-31',
            'completed_at': '2027-01-01',
        },
    )
    assert response.status_code == 400
    assert not ActionTask.objects.filter(action=action).exists()


def test_action_bulk_put_accepts_missing_primary_org_when_feature_enabled(api_client, plan, plan_admin_user, action_list_url):
    """
    A grid edit of an action without a primary org saves even if the plan has primary orgs.

    The grid sends the whole row back, including `primary_org: null`. The admin edit form
    treats the primary org as optional, so the REST API must not reject it either.
    """
    plan.features.has_action_primary_orgs = True
    plan.features.save()
    action = ActionFactory.create(plan=plan, primary_org=None)
    api_client.force_login(plan_admin_user)

    resp = api_client.put(
        action_list_url,
        data=[{'id': action.pk, 'identifier': action.identifier, 'name': 'renamed', 'primary_org': None}],
    )
    assert resp.status_code == 200, resp.json_data

    action.refresh_from_db()
    assert action.name == 'renamed'
    assert action.primary_org is None


def test_action_bulk_put_rejects_primary_org_not_available_for_plan(api_client, plan, plan_admin_user, action_list_url):
    plan.features.has_action_primary_orgs = True
    plan.features.save()
    action = ActionFactory.create(plan=plan, primary_org=None)
    unrelated_org = OrganizationFactory.create()
    api_client.force_login(plan_admin_user)

    resp = api_client.put(
        action_list_url,
        data=[{'id': action.pk, 'identifier': action.identifier, 'name': 'renamed', 'primary_org': unrelated_org.pk}],
    )
    assert resp.status_code == 400
    assert 'primary_org' in resp.json_data['0'], resp.json_data

    action.refresh_from_db()
    assert action.primary_org is None
