"""The GraphQL side of the action and task permission policies agrees with the admin's rules."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

from django.contrib.auth.models import AnonymousUser

import pytest

from aplans.utils import RestrictedVisibilityModel

from actions.models import Action, ActionTask
from actions.tests import action_admin_helpers as h
from actions.tests.factories import ActionFactory, ActionTaskFactory, PlanFactory

if TYPE_CHECKING:
    from collections.abc import Callable

    from kausal_common.models.permission_policy import ObjectSpecificAction
    from kausal_common.strawberry.helpers import InfoType
    from kausal_common.users import UserOrAnon

    from actions.models import Plan
    from users.models import User

pytestmark = pytest.mark.django_db

type UserMaker = Callable[[Action], User]

ROLES: dict[str, UserMaker] = {
    'superuser': h.superuser_for,
    'plan_admin': h.plan_admin_for,
    'editor': h.make_contact_person,
    'moderator': h.make_moderator,
    'organization_admin': h.make_organization_admin,
    'contact_person_of_another_action': lambda action: h.make_contact_person(ActionFactory.create(plan=action.plan)),
    'admin_of_another_plan': lambda _action: h.make_plan_admin(PlanFactory.create()),
}


def info_for(user: UserOrAnon) -> InfoType:
    return cast('InfoType', SimpleNamespace(context=SimpleNamespace(user=user)))


def gql_allows(user: UserOrAnon, action: ObjectSpecificAction, obj: Action | ActionTask) -> bool:
    return obj.gql_action_allowed(info_for(user), action, raise_on_denied=False)


def in_filter(user: UserOrAnon, action: ObjectSpecificAction, obj: Action) -> bool:
    return Action.objects.get_queryset().filter_by_perm(user, action).filter(pk=obj.pk).exists()


@pytest.fixture(params=[False, True], ids=['without_moderation', 'with_moderation'])
def plan(request) -> Plan:
    plan = PlanFactory.create()
    if request.param:
        h.enable_moderation(plan)
    return plan


@pytest.fixture
def action(plan: Plan) -> Action:
    return ActionFactory.create(plan=plan)


@pytest.mark.parametrize('role', list(ROLES))
def test_change_and_delete_agree_with_the_admin(action, role):
    user = ROLES[role](action)
    policy = Action.permission_policy()
    may_change = policy.user_has_permission_in_own_plan(user, 'change', action)
    may_delete = policy.user_has_permission_in_own_plan(user, 'delete', action)

    assert gql_allows(user, 'change', action) is may_change
    assert in_filter(user, 'change', action) is may_change
    assert gql_allows(user, 'delete', action) is may_delete
    assert in_filter(user, 'delete', action) is may_delete


def test_merged_action_is_left_to_plan_admins(plan):
    action = ActionFactory.create(plan=plan, merged_with=ActionFactory.create(plan=plan))
    editor = h.make_contact_person(action)
    plan_admin = h.make_plan_admin(plan)

    assert not gql_allows(editor, 'change', action)
    assert not in_filter(editor, 'change', action)
    assert gql_allows(plan_admin, 'change', action)
    assert in_filter(plan_admin, 'change', action)


def test_locked_plan_allows_changes_but_not_deletion(action):
    action.plan.actions_locked = True
    action.plan.save(update_fields=['actions_locked'])
    plan_admin = h.make_plan_admin(action.plan)

    assert gql_allows(plan_admin, 'change', action)
    assert not gql_allows(plan_admin, 'delete', action)
    assert not in_filter(plan_admin, 'delete', action)


def test_graphql_does_not_depend_on_the_active_admin_plan(action):
    other_plan = PlanFactory.create()
    plan_admin = h.make_plan_admin(action.plan)
    person = plan_admin.get_corresponding_person()
    assert person is not None
    person.general_admin_plans.add(other_plan)
    plan_admin.selected_admin_plan = other_plan
    plan_admin.save(update_fields=['selected_admin_plan'])
    policy = Action.permission_policy()

    assert not policy.user_has_permission_for_instance(plan_admin, 'change', action)
    assert gql_allows(plan_admin, 'change', action)


def test_only_reviewers_can_change_an_action_in_review_through_graphql(plan):
    h.enable_moderation(plan)
    action = ActionFactory.create(plan=plan)
    superuser = h.make_superuser(plan)
    plan_admin = h.make_plan_admin(plan)
    moderator = h.make_moderator(action)
    editor = h.make_contact_person(action)
    task = ActionTaskFactory.create(action=action)
    workflow = plan.features.moderation_workflow
    assert workflow is not None
    action.save_revision(user=editor)
    workflow.start(action, user=editor)
    policy = Action.permission_policy()

    for user in (superuser, plan_admin, moderator):
        assert gql_allows(user, 'change', action)
        assert gql_allows(user, 'change', task)
    assert not gql_allows(editor, 'change', action)
    assert not gql_allows(editor, 'change', task)
    for user in (superuser, plan_admin, moderator, editor):
        assert not policy.user_can_submit(user, action)
        assert not policy.user_can_publish(user, action)


def test_publish_follows_can_publish_action():
    plan = PlanFactory.create()
    h.enable_moderation(plan, task_count=2)
    action = ActionFactory.create(plan=plan)
    moderator = h.make_moderator(action)
    plan_admin = h.make_plan_admin(plan)
    policy = Action.permission_policy()

    assert policy.user_can_submit(moderator, action)
    assert not policy.user_can_publish(moderator, action)
    assert policy.user_can_publish(plan_admin, action)
    assert not policy.user_can_publish(AnonymousUser(), action)


def test_view_follows_visibility(action):
    internal = ActionFactory.create(plan=action.plan, visibility=RestrictedVisibilityModel.VisibilityState.INTERNAL)
    plan_admin = h.make_plan_admin(action.plan)
    anon = AnonymousUser()

    assert gql_allows(anon, 'view', action)
    assert in_filter(anon, 'view', action)
    assert not gql_allows(anon, 'view', internal)
    assert not in_filter(anon, 'view', internal)
    assert gql_allows(plan_admin, 'view', internal)
    assert in_filter(plan_admin, 'view', internal)
    assert not gql_allows(anon, 'change', action)


@pytest.mark.parametrize('role', ['plan_admin', 'editor', 'contact_person_of_another_action'])
def test_tasks_follow_their_action(action, role):
    task = ActionTaskFactory.create(action=action)
    user = ROLES[role](action)
    may_change = Action.permission_policy().user_has_permission_in_own_plan(user, 'change', action)

    assert gql_allows(user, 'change', task) is may_change
    assert ActionTask.objects.get_queryset().filter_by_perm(user, 'change').filter(pk=task.pk).exists() is may_change
    assert ActionTask.permission_policy().user_can_create(user, action) is may_change
