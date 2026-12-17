from enum import Enum
from typing import cast

import strawberry as sb
import strawberry_django

from kausal_common.testing.schema import TestModeMutation
from kausal_common.users.schema import UserNode

from aplans import gql

from actions.models import Action, ActionContactPerson, Plan
from orgs.models import Organization
from people.models import Person
from users.models import User


@strawberry_django.type(User, name='User', description='A user of the system')
class WatchUserNode(UserNode):
    @sb.field(description='Whether the user may use the admin interface of the given plan')
    def can_access_admin(self, plan: sb.ID) -> bool:
        plan_obj = Plan.objects.qs.by_id_or_identifier(plan).first()
        if plan_obj is None:
            return False
        return cast('User', self).can_access_admin(plan_obj)


@sb.enum
class TestUserRoleKind(Enum):
    PLAN_ADMIN = 'plan_admin'
    ACTION_CONTACT = 'action_contact'


@sb.enum
class TestContactPersonRole(Enum):
    EDITOR = ActionContactPerson.Role.EDITOR.value
    MODERATOR = ActionContactPerson.Role.MODERATOR.value


@sb.input
class TestUserRoleInput:
    kind: TestUserRoleKind
    target_id: sb.ID
    contact_role: TestContactPersonRole | None = None


@sb.input
class TestUserInput:
    email: str
    password: str
    is_superuser: bool = False
    default_admin_plan_id: sb.ID | None = None
    roles: list[TestUserRoleInput] = sb.field(default_factory=list)


@sb.type
class TestMode(TestModeMutation):
    @gql.mutation
    @staticmethod
    def create_test_user(info: gql.Info, input: TestUserInput) -> WatchUserNode:
        user = User(email=input.email, is_superuser=input.is_superuser)
        user.set_password(input.password)
        user.is_active = True
        user.deactivated_by = None
        user.clean()
        user.full_clean()
        user.save()
        org = Organization.objects.filter(name='Test Organization').first()
        if org is None:
            org = Organization.add_root(name='Test Organization')
        person = Person.objects.create(first_name='Test', last_name='User', email=user.email, user=user, organization=org)

        active_plan: Plan | None = None
        if input.default_admin_plan_id:
            active_plan = Plan.objects.qs.by_id_or_identifier(input.default_admin_plan_id).get()

        for role in input.roles:
            if role.kind == TestUserRoleKind.PLAN_ADMIN:
                plan = Plan.objects.qs.by_id_or_identifier(role.target_id).get()
                plan.general_admins.add(person)
                plan.save()
                if active_plan is None:
                    active_plan = plan
            elif role.kind == TestUserRoleKind.ACTION_CONTACT:
                action = Action.objects.qs.get(id=role.target_id)
                acp = ActionContactPerson(person=person, action=action)
                if role.contact_role is not None:
                    acp.role = role.contact_role.value
                acp.save()
                action.contact_persons.add(acp)
                action.save()
                if active_plan is None:
                    active_plan = action.plan

        if active_plan:
            user.selected_admin_plan = active_plan
            user.save()

        return cast('WatchUserNode', user)  # pyright: ignore[reportInvalidCast]
