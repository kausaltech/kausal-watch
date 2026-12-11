from __future__ import annotations

import typing

from django.db.models import Q
from wagtail.locks import WorkflowLock
from wagtail.permission_policies.base import ModelPermissionPolicy as WagtailModelPermissionPolicy

from kausal_common.models.permission_policy import ModelPermissionPolicy, ParentInheritedPolicy, PermissionBlock
from kausal_common.users import user_or_bust

from aplans.utils import RestrictedVisibilityModel

if typing.TYPE_CHECKING:
    from kausal_common.models.permission_policy import BaseObjectAction, ObjectSpecificAction
    from kausal_common.strawberry.helpers import InfoType
    from kausal_common.users import UserOrAnon

    from actions.models import Action, ActionTask, Plan
    from actions.models.action import ActionQuerySet, ActionTaskQuerySet  # noqa: F401
    from actions.models.plan import PlanQuerySet  # noqa: F401
    from users.models import User


class PlanPermissionPolicy(ModelPermissionPolicy['Plan', None, 'PlanQuerySet']):
    def get_permission_block(
        self,
        action: BaseObjectAction,
        *,
        obj: Plan | None = None,
        context: None = None,
    ) -> PermissionBlock | None:
        if action == 'view' and obj is not None and not obj.is_active:
            return PermissionBlock('Inactive plans are not visible', code='plan_inactive')
        return super().get_permission_block(action, obj=obj, context=context)

    def construct_state_perm_q(self, action: ObjectSpecificAction) -> Q:
        if action == 'view':
            return Q(is_active=True)
        return Q()

    def construct_perm_q_anon(self, action: ObjectSpecificAction) -> Q | None:
        """
        Construct permission query for anonymous users.

        `visibility` is the whole answer: a public plan is readable by anyone, an internal one
        by nobody who is not signed in. Whether the plan has been published is a property of its
        production surface and says nothing about who may read the plan.
        """
        if action == 'view':
            return Q(visibility=RestrictedVisibilityModel.VisibilityState.PUBLIC)
        return None

    def construct_perm_q(self, user: User, action: ObjectSpecificAction) -> Q | None:
        """
        Construct permission query for authenticated users.

        Inactive plans are excluded by the state-level permission filter.
        """
        if action == 'view':
            # get_adminable_plans() already filters out inactive plans for non-superusers,
            # and get_viewable_plans() also excludes inactive plans.
            viewable_plans = user.get_adminable_plans().union(user.get_viewable_plans()).values_list('id', flat=True)
            return Q(visibility=RestrictedVisibilityModel.VisibilityState.PUBLIC) | Q(id__in=viewable_plans)
        return None

    def user_has_perm(self, user: User, action: ObjectSpecificAction, obj: Plan) -> bool:
        """Check permissions for a specific plan instance."""
        if action == 'view':
            if not obj.is_active:
                return False
            if obj.visibility == RestrictedVisibilityModel.VisibilityState.PUBLIC:
                return True
            return user.can_access_public_site(obj)
        # Add other permission checks when needed
        return False

    def anon_has_perm(self, action: ObjectSpecificAction, obj: Plan) -> bool:
        """Check permissions for anonymous users."""
        if action == 'view':
            if not obj.is_active:
                return False
            return obj.visibility == RestrictedVisibilityModel.VisibilityState.PUBLIC
        return False

    def user_can_create(self, user: User, context: None) -> bool:
        """Check if user can create new plans."""
        return False  # implement proper creation permissions when needed


class PlanAdminPermissionPolicy(WagtailModelPermissionPolicy):
    """
    Decide about plans in the Wagtail admin.

    Editing a plan needs general admin rights for it, and adding or deleting one is for superusers
    only. Everything else follows the Django model permissions.
    """

    def user_has_permission(self, user, action):
        if action in ('add', 'delete'):
            return user_or_bust(user).is_superuser
        return super().user_has_permission(user, action)

    def user_has_permission_for_instance(self, user, action, instance):
        if action == 'change':
            return user_or_bust(user).is_general_admin_for_plan(instance)
        return super().user_has_permission_for_instance(user, action, instance)


class ActionPermissionPolicy(ModelPermissionPolicy['Action', 'Plan', 'ActionQuerySet']):
    """
    Decide about actions in the Wagtail admin and in GraphQL.

    In the admin, on top of the Django model permissions, an action can only be acted on in its own plan while that
    plan is the active one, and the user's role in the plan decides what they may do with it. GraphQL applies the
    same rules without the active plan, and, as the edit form does, lets only the reviewers change an action in review.
    """

    def user_has_permission(self, user, action):
        if not super().user_has_permission(user, action):
            return False
        if action != 'add':
            return True
        user = user_or_bust(user)
        plan = user.get_active_admin_plan(required=False)
        return plan is not None and user.can_create_action(plan)

    def user_has_permission_for_instance(self, user, action, instance):
        user = user_or_bust(user)
        if instance.plan != user.get_active_admin_plan(required=False):
            return False
        return self.user_has_permission_in_own_plan(user, action, instance)

    def user_has_permission_in_own_plan(self, user: User, action: str, instance: Action) -> bool:
        """Decide like `user_has_permission_for_instance()`, but whichever plan is the active one."""
        # Deleting needs the right to change, as it did before actions had a permission policy
        if not super().user_has_permission(user, 'change' if action == 'delete' else action):
            return False
        if action == 'change':
            return user.can_modify_action(instance)
        if action == 'delete':
            plan = instance.plan
            return user.can_modify_action(instance) and not plan.actions_locked and user.is_general_admin_for_plan(plan)
        if action == 'publish':
            return user.can_publish_action(instance)
        return True

    def gql_action_allowed(  # type: ignore[override]
        self,
        info: InfoType,
        action: BaseObjectAction,
        obj: Action | None = None,
        context: Plan | None = None,
    ) -> bool:
        if action == 'add':
            return super().gql_action_allowed(info, action, context=typing.cast('Plan', context))
        if obj is None:
            return False
        return ModelPermissionPolicy.user_has_permission_for_instance(self, info.context.user, action, obj)

    def _has_model_perm(self, user: User, action: ObjectSpecificAction) -> bool:
        return super().user_has_permission(user, 'change' if action == 'delete' else action)

    def is_create_context_valid(self, context: object) -> typing.TypeGuard[Plan]:
        return isinstance(context, self.model._meta.get_field('plan').related_model)

    def construct_perm_q(self, user: User, action: ObjectSpecificAction) -> Q | None:
        if action == 'view':
            return Q(pk__in=self.get_queryset().visible_for_user(user).values('pk'))
        if not self._has_model_perm(user, action):
            return None
        modifiable = self.get_queryset().modifiable_by(user).without_merged_unless_admin(user)
        q = Q(pk__in=modifiable.values('pk'))
        if action == 'delete':
            person = user.get_corresponding_person()
            if person is None:
                return None
            q &= Q(plan__in=person.general_admin_plans.all(), plan__actions_locked=False)
        return q

    def construct_perm_q_anon(self, action: ObjectSpecificAction) -> Q | None:
        if action == 'view':
            return Q(pk__in=self.get_queryset().visible_for_user(None).values('pk'))
        return None

    def user_has_perm(self, user: User, action: ObjectSpecificAction, obj: Action) -> bool:
        if action == 'view':
            return self.get_queryset().filter(pk=obj.pk).visible_for_user(user).exists()
        if not self._has_model_perm(user, action):
            return False
        if not user.can_modify_action(obj):
            return False
        if action == 'change' and self._locked_in_review(user, obj):
            return False
        if action == 'delete':
            return user.can_delete_action(obj.plan, obj)
        return True

    def anon_has_perm(self, action: ObjectSpecificAction, obj: Action) -> bool:
        if action == 'view':
            return self.get_queryset().filter(pk=obj.pk).visible_for_user(None).exists()
        return False

    def user_can_create(self, user: User, context: Plan) -> bool:
        return super().user_has_permission(user, 'add') and user.can_create_action(context)

    @staticmethod
    def _locked_in_review(user: User, obj: Action) -> bool:
        lock = obj.get_lock()
        return isinstance(lock, WorkflowLock) and lock.for_user(user)

    def user_can_change(self, user: UserOrAnon, obj: Action) -> bool:
        """Tell whether the user may change the action outside the admin; in review only its reviewers may."""
        return ModelPermissionPolicy.user_has_permission_for_instance(self, user, 'change', obj)

    def user_can_submit(self, user: UserOrAnon, obj: Action) -> bool:
        """Tell whether the user may send the action's draft for review, which nobody may while it is in review."""
        return not obj.workflow_in_progress and self.user_can_change(user, obj)

    def user_can_publish(self, user: UserOrAnon, obj: Action) -> bool:
        """Tell whether the user may publish the action's draft, which nobody may while it is in review."""
        if obj.workflow_in_progress:
            return False
        if not self.user_is_authenticated(user):
            return False
        return user.can_publish_action(obj)


class ActionTaskPermissionPolicy(ParentInheritedPolicy['ActionTask', 'Action', 'ActionTaskQuerySet']):
    """Let the permissions on an action decide about its tasks."""

    def __init__(self, model: type[ActionTask]):
        super().__init__(model, typing.cast('type[Action]', model._meta.get_field('action').related_model), 'action')
