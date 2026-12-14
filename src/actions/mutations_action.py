from __future__ import annotations

import uuid
from contextlib import nullcontext
from datetime import date
from typing import TYPE_CHECKING, Any, TypeIs, cast
from uuid import UUID

import strawberry as sb
import strawberry_django
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.forms import ValidationError
from wagtail.models import WorkflowState

from kausal_common.strawberry.errors import NotFoundError, PermissionDeniedError
from kausal_common.strawberry.helpers import get_or_error
from kausal_common.strawberry.permissions import AuthenticatedOnly, SuperuserOnly
from kausal_common.users import user_or_bust

from aplans import gql

from actions.action_table import TableVersion, load_action_rows
from actions.drafts import (
    UNCHANGED,
    ActionChanges,
    AttributeChange,
    ContactPersonChange,
    LinkChange,
    ResponsiblePartyChange,
    TaskChanges,
    TaskKey,
    clean_if_rich_text,
    clean_rich_text,
    errors_under,
    save_action_changes,
)
from actions.graphql_admin_schema import ActionTableRow, draft_table_rows
from actions.mail import notify_batch_submission, submitting_in_batch
from actions.models import (
    Action,
    ActionContactPerson,
    ActionLink,
    ActionResponsibleParty,
    AttributeCategoryChoice,
    AttributeChoiceWithText,
    AttributeText,
)
from actions.models.attributes import AttributeChoice, AttributeRichText, AttributeType, AttributeTypeChoiceOption
from actions.models.category import Category
from actions.schema import (
    ActionNode,
)
from audit_logging.models import PlanScopedModelLogEntry
from orgs.models import Organization
from users.models import ActionReadOnlyReason

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from actions.models import Plan
    from actions.models.category import CategoryType


@sb.type(description='Actions sent for review')
class SubmitActionsResult:
    ids: list[sb.ID] = sb.field(description='IDs of the actions sent for review')


@sb.type(description='An action that was not published, as its draft changes fields that the user may not publish')
class NotPublishedAction:
    action_id: sb.ID
    attribute_type_ids: list[sb.ID]


@sb.type(description='Actions published')
class PublishActionsResult:
    ids: list[sb.ID] = sb.field(description='IDs of the published actions')
    not_published: list[NotPublishedAction] = sb.field(
        description='Actions left unpublished, as their drafts change fields that the user may not publish'
    )


@sb.type(description='Result of moving an action')
class MoveActionResult:
    id: sb.ID


@sb.type(description='Result of deleting actions')
class DeleteActionsResult:
    ids: list[sb.ID] = sb.field(description='IDs of the deleted actions')


@sb.type(description='The revision an update saved for an action')
class SavedActionRevision:
    action_id: sb.ID
    revision_id: sb.ID
    version: int = sb.field(description='The version of the action after the update')


@sb.type(description='Result of a bulk action update')
class BulkUpdateActionsResult:
    count: int = sb.field(description='Number of actions updated')
    ids: list[sb.ID] = sb.field(description='IDs of updated actions')
    revisions: list[SavedActionRevision] = sb.field(
        description='The new latest revision of each updated action', default_factory=list
    )
    outdated_ids: list[sb.ID] = sb.field(
        description='IDs of actions not saved because they changed after the given base revision', default_factory=list
    )
    rows: list[ActionTableRow] = sb.field(description='The action table rows of the updated actions', default_factory=list)


@sb.input
class AttributeValueChoiceInput:
    choice_id: sb.ID | None
    text: sb.Maybe[str] = None


@sb.input
class AttributeValueNumericInput:
    value: float | None = sb.field(description='The number, or null to clear the value')


@sb.input(one_of=True, description='Value for an attribute (choose one based on attribute type format)')
class ActionAttributeValueInput:
    choice: sb.Maybe[AttributeValueChoiceInput] = sb.field(
        description='Choice value (pk + optional rich text explanation) for an attribute', default=None
    )
    rich_text: sb.Maybe[str] = sb.field(description='HTML rich text value for an attribute', default=None)
    text: sb.Maybe[str] = sb.field(description='Plain text value for an attribute', default=None)
    category_choices: sb.Maybe[list[sb.ID]] = sb.field(description='Category choice values (pks) for an attribute', default=None)
    numeric: sb.Maybe[AttributeValueNumericInput] = sb.field(description='Numeric value for an attribute', default=None)


@sb.input
class ActionAttributeUpdateInput:
    attribute_type_id: sb.ID = sb.field(description='ID (PK or identifier) of the attribute type')
    value: ActionAttributeValueInput


@sb.input(description='Rich text attribute value for an action')
class ActionRichTextAttributeInput:
    attribute_type_id: sb.ID = sb.field(description='ID of the attribute type')
    value: str = sb.field(description='HTML rich text value')


@sb.input(description='Responsible party assignment for an action')
class ActionResponsiblePartyInput:
    organization_id: sb.ID = sb.field(description='ID of the organization')
    role: ActionResponsibleParty.Role | None = sb.field(
        default=ActionResponsibleParty.Role.PRIMARY,
        description='Role of this organization in implementing the action.',
    )


@sb.input(description='Contact person of an action')
class ActionContactPersonInput:
    person_id: sb.ID = sb.field(description='ID of the person')
    role: str = sb.field(default=ActionContactPerson.Role.EDITOR.value, description='Role of the contact person')


@sb.input(description="The categories of one category type for an action; replaces the action's categories of that type")
class ActionCategoriesInput:
    category_type_id: sb.ID
    category_ids: list[sb.ID]


@sb.input(description='Changes to one task of an action; a task without an ID is created')
class ActionTaskChangeInput:
    id: sb.ID | None = None
    name: sb.Maybe[str] = None
    state: sb.Maybe[str] = None
    details: sb.Maybe[str] = None
    is_continuous: sb.Maybe[bool] = None
    due_at: sb.Maybe[date | None] = None
    date_format: sb.Maybe[str | None] = None
    completed_at: sb.Maybe[date | None] = None
    responsible_party_ids: list[sb.ID] | None = sb.field(default=None, description='Organizations assigned to the task')
    contact_person_ids: list[sb.ID] | None = sb.field(default=None, description='Persons assigned to the task')


@sb.input(description='Link to associate with an action')
class ActionLinkInput:
    url: str = sb.field(description='URL of the link')
    title: str = sb.field(default='', description='Display title for the link')


@strawberry_django.input(Action)
class ActionInput:
    plan_id: sb.auto
    name: sb.auto
    identifier: sb.auto
    lead_paragraph: sb.auto
    description: sb.auto
    primary_org_id: sb.auto
    category_ids: list[sb.ID] | None
    responsible_parties: list[ActionResponsiblePartyInput] | None
    links: list[ActionLinkInput] | None
    attribute_values: list[ActionAttributeUpdateInput] | None


@strawberry_django.input(Action, description='The values of an action to set', partial=True)
class ActionValuesInput:
    name: sb.auto
    identifier: sb.auto
    official_name: sb.auto
    description: sb.auto
    lead_paragraph: sb.auto
    manual_status_reason: sb.auto
    internal_notes: sb.auto
    internal_admin_notes: sb.auto
    primary_org_id: sb.auto
    status_id: sb.Maybe[sb.ID | None] = None
    implementation_phase_id: sb.Maybe[sb.ID | None] = None
    category_ids: list[sb.ID] | None = sb.field(
        description="Categories to set; replaces the action's categories of each category type they belong to"
    )
    categories: list[ActionCategoriesInput] | None
    responsible_parties: list[ActionResponsiblePartyInput] | None
    contact_persons: list[ActionContactPersonInput] | None
    links: list[ActionLinkInput] | None
    attribute_values: list[ActionAttributeUpdateInput] | None
    tasks: list[ActionTaskChangeInput] | None
    deleted_task_ids: list[sb.ID] | None


@strawberry_django.input(Action, description='Update input for a single action in a bulk update', partial=True)
class ActionUpdateInput(ActionValuesInput):
    id: sb.ID = sb.field(description='The action ID (pk)')
    base_version: sb.Maybe[int | None] = sb.field(
        default=None,
        description=(
            'The version of the action when the client loaded it; if the action has changed since, it is not saved. '
            'Leave out to skip the check.'
        ),
    )


@strawberry_django.input(Action, description='A new action and its values', partial=True)
class NewActionInput(ActionValuesInput):
    uuid: UUID | None = sb.field(default=None, description='The UUID to create the action with; generated if not given')
    after_action_id: sb.ID | None = sb.field(
        default=None,
        description=(
            'Place the action after this existing action, or first if not given. New actions placed after the same '
            'action keep their order in the list.'
        ),
    )


@sb.type(description='Result of creating actions')
class CreateActionsResult:
    ids: list[sb.ID] = sb.field(description='IDs of the created actions, in the order they were given')
    versions: list[int] = sb.field(description='Versions of the created actions, in the same order')
    rows: list[ActionTableRow] = sb.field(description='The action table rows of the created actions')


@sb.type
class ActionMutations:
    def _set_action_categories(self, info: gql.Info, action: Action, category_ids: list[sb.ID]) -> None:
        plan = action.plan
        ct_qs = plan.category_types.filter(editable_for_actions=True)
        cts_by_id = {ct.id: ct for ct in ct_qs}
        cats_by_id = {cat.id: cat for cat in Category.objects.filter(type__in=ct_qs)}
        for cat in cats_by_id.values():
            cat.type = cts_by_id[cat.type_id]

        cats_by_type: dict[CategoryType, list[Category]] = {}
        for cat_id in category_ids:
            cat_obj = cats_by_id.get(int(cat_id))
            if cat_obj is None:
                raise NotFoundError(info, f'Category {cat_id} does not belong to plan {plan.identifier}.')
            cats_by_type.setdefault(cat_obj.type, []).append(cat_obj)

        for cat_type, cats in cats_by_type.items():
            if cat_type.select_widget == cat_type.SelectWidget.SINGLE and len(cats) > 1:
                raise ValidationError(
                    f'Only one category can be assigned to a single-select category type (identifier: {cat_type.identifier}).',
                )
            action.set_categories(cat_type, list[Category | int](cats))

    def _set_action_attributes(
        self,
        info: gql.Info,
        action: Action,
        attribute_values: Sequence[ActionAttributeUpdateInput],
        for_create: bool = False,
    ) -> None:
        plan = action.plan
        attr_types = list(AttributeType.objects.for_actions(plan))
        attr_types_by_id = {str(attr_type.id): attr_type for attr_type in attr_types}
        attr_types_by_identifier = {attr_type.identifier: attr_type for attr_type in attr_types}

        for attr_input in attribute_values:
            attr_ref = str(attr_input.attribute_type_id)
            attr_type = attr_types_by_id.get(attr_ref) or attr_types_by_identifier.get(attr_ref)
            if attr_type is None:
                raise NotFoundError(info, f'Attribute type {attr_ref} does not exist in plan {plan.identifier}.')

            self._set_action_attribute(info, action, attr_type, attr_input.value, for_create=for_create)

    def _set_action_attribute(
        self, info: gql.Info, action: Action, attr_type: AttributeType, value: ActionAttributeValueInput, for_create: bool = False
    ) -> None:
        if attr_type.format in (
            AttributeType.AttributeFormat.ORDERED_CHOICE,
            AttributeType.AttributeFormat.UNORDERED_CHOICE,
            AttributeType.AttributeFormat.OPTIONAL_CHOICE_WITH_TEXT,
        ):
            if value.choice is None:
                raise ValidationError(f'Choice is required for attribute type {attr_type.identifier}.')
            self._set_action_choice_attribute(info, action, attr_type, value.choice.value, for_create=for_create)
        elif attr_type.format == AttributeType.AttributeFormat.RICH_TEXT:
            if value.rich_text is None:
                raise ValidationError(f'Rich text is required for attribute type {attr_type.identifier}.')
            self._set_action_rich_text_attribute(info, action, attr_type, value.rich_text.value, for_create=for_create)
        elif attr_type.format == AttributeType.AttributeFormat.TEXT:
            if value.text is None:
                raise ValidationError(f'Text is required for attribute type {attr_type.identifier}.')
            self._set_action_text_attribute(info, action, attr_type, value.text.value, for_create=for_create)
        elif attr_type.format == AttributeType.AttributeFormat.CATEGORY_CHOICE:
            if value.category_choices is None:
                raise ValidationError(f'Category choices are required for attribute type {attr_type.identifier}.')
            self._set_action_category_choice_attribute(
                info, action, attr_type, value.category_choices.value, for_create=for_create
            )
        else:
            raise NotImplementedError()

    def _set_action_category_choice_attribute(
        self, info: gql.Info, action: Action, attribute_type: AttributeType, values: list[sb.ID], for_create: bool = False
    ) -> None:
        action_ct = ContentType.objects.get_for_model(Action)
        kwargs = dict(type=attribute_type, content_type=action_ct, object_id=action.pk)
        ct = attribute_type.attribute_category_type
        assert ct is not None
        cats_by_id = {cat.id: cat for cat in ct.categories.all()}
        existing = AttributeCategoryChoice.objects.filter(**kwargs).first()
        if existing is not None:
            if for_create:
                raise ValidationError(f'Attribute type {attribute_type.identifier} already has a category choice value.')
            obj = existing
        else:
            obj = AttributeCategoryChoice(**kwargs)
        cat_objs: list[Category] = []
        for cat_id in values:
            cat_obj = cats_by_id.get(int(cat_id))
            if cat_obj is None:
                raise NotFoundError(info, f'Category {cat_id} does not belong to category type {ct.identifier}.')
            cat_objs.append(cat_obj)
        obj.categories.set(cat_objs)
        obj.full_clean()
        obj.save()

    def _set_action_rich_text_attribute(
        self, info: gql.Info, action: Action, attribute_type: AttributeType, value: str, for_create: bool = False
    ) -> None:
        action_ct = ContentType.objects.get_for_model(Action)
        kwargs = dict(type=attribute_type, content_type=action_ct, object_id=action.pk)
        existing = AttributeRichText.objects.filter(**kwargs).first()
        if existing is not None:
            if for_create:
                raise ValidationError(f'Attribute type {attribute_type.identifier} already has a rich text value.')
            obj = existing
        else:
            obj = AttributeRichText(**kwargs)
        obj.text = clean_rich_text(value)
        obj.full_clean()
        obj.save()

    def _set_action_text_attribute(
        self, info: gql.Info, action: Action, attribute_type: AttributeType, value: str, for_create: bool = False
    ) -> None:
        action_ct = ContentType.objects.get_for_model(Action)
        kwargs = dict(type=attribute_type, content_type=action_ct, object_id=action.pk)
        existing = AttributeText.objects.filter(**kwargs).first()
        if existing is not None:
            if for_create:
                raise ValidationError(f'Attribute type {attribute_type.identifier} already has a text value.')
            obj = existing
        else:
            obj = AttributeText(**kwargs)
        obj.text = value
        obj.full_clean()
        obj.save()

    def _set_action_choice_attribute(
        self,
        info: gql.Info,
        action: Action,
        attribute_type: AttributeType,
        value: AttributeValueChoiceInput,
        for_create: bool = False,
    ) -> None:
        action_ct = ContentType.objects.get_for_model(Action)
        if value.choice_id is not None:
            choice_obj = AttributeTypeChoiceOption.objects.get(pk=value.choice_id, type=attribute_type)
        else:
            choice_obj = None
        kwargs = dict(type=attribute_type, content_type=action_ct, object_id=action.pk)
        obj: AttributeChoice | AttributeChoiceWithText
        if attribute_type.format == AttributeType.AttributeFormat.OPTIONAL_CHOICE_WITH_TEXT:
            existing_act = AttributeChoiceWithText.objects.filter(**kwargs).first()
            if existing_act is not None:
                if for_create:
                    raise ValidationError(f'Attribute type {attribute_type.identifier} already has a choice value.')
                act_obj = existing_act
            else:
                act_obj = AttributeChoiceWithText(**kwargs)
            self._reject_inactive_choice(choice_obj, existing_act, attribute_type)
            act_obj.choice = choice_obj
            act_obj.text = clean_rich_text(value.text.value) if value.text is not None else ''
            obj = act_obj
        else:
            existing_ac = AttributeChoice.objects.filter(**kwargs).first()
            if existing_ac is not None:
                if for_create:
                    raise ValidationError(f'Attribute type {attribute_type.identifier} already has a choice value.')
                ac_obj = existing_ac
            else:
                ac_obj = AttributeChoice(**kwargs)
            if not choice_obj:
                raise ValidationError(f'Choice is required for attribute type {attribute_type.identifier}.')
            self._reject_inactive_choice(choice_obj, existing_ac, attribute_type)
            ac_obj.choice = choice_obj
            obj = ac_obj
        obj.full_clean()
        obj.save()

    @staticmethod
    def _reject_inactive_choice(
        choice_obj: AttributeTypeChoiceOption | None,
        existing: AttributeChoice | AttributeChoiceWithText | None,
        attribute_type: AttributeType,
    ) -> None:
        """
        Reject an attempt to set an archived choice option as a new value.

        Archived options are hidden from pickers; GraphQL returns them with
        `isActive=False` so REST-driven UIs can still resolve labels for
        historical PKs. Either way, a client could send an archived PK here
        directly. Allow it only when the action already has this exact
        archived option as its value (so an in-place re-save of the same
        value works).
        """
        if choice_obj is None or choice_obj.is_active:
            return
        current_choice_id = existing.choice_id if existing is not None else None
        if current_choice_id == choice_obj.pk:
            return
        raise ValidationError(
            f"Choice option '{choice_obj.identifier}' on attribute type "
            f"'{attribute_type.identifier}' is archived and cannot be selected.",
        )

    def _set_action_responsible_parties(self, info: gql.Info, action: Action, parties: list[ActionResponsiblePartyInput]) -> None:
        plan = action.plan
        plan_orgs_by_id = {str(org.id): org for org in Organization.objects.qs.available_for_plan(plan)}
        # Clear existing responsible parties
        action.responsible_parties.all().delete()

        for i, party in enumerate(parties):
            org = plan_orgs_by_id.get(party.organization_id)
            if org is None:
                raise NotFoundError(info, f'Organization {party.organization_id} does not belong to plan {plan.identifier}.')
            obj = ActionResponsibleParty(
                action=action,
                organization=org,
                role=party.role,
                order=i,
            )
            obj.full_clean()
            obj.save()

    def _set_action_links(self, _info: gql.Info, action: Action, links: list[ActionLinkInput]) -> None:
        links_objs: list[ActionLink] = []
        ActionLink.objects.filter(action=action).delete()
        for i, link in enumerate(links):
            obj = ActionLink(action=action, url=link.url, title=link.title, order=i)
            obj.full_clean()
            links_objs.append(obj)
        ActionLink.objects.bulk_create(links_objs)

    def _create_action_m2m(self, info: gql.Info, action: Action, input: ActionInput) -> None:
        # Assign categories
        if input.category_ids is not sb.UNSET and input.category_ids is not None:
            self._set_action_categories(info, action, input.category_ids)

        # Assign choice attributes
        if input.attribute_values is not sb.UNSET and input.attribute_values is not None:
            self._set_action_attributes(info, action, input.attribute_values)

        if input.responsible_parties is not sb.UNSET and input.responsible_parties is not None:
            self._set_action_responsible_parties(info, action, input.responsible_parties)

        if input.links is not sb.UNSET and input.links is not None:
            self._set_action_links(info, action, input.links)

    @gql.mutation(permission_classes=[SuperuserOnly])
    def create_action(self, info: gql.Info, input: ActionInput) -> ActionNode:
        plan = gql.get_plan_or_error(info, input.plan_id)
        if plan.actions_locked:
            raise PermissionDeniedError(info, 'Actions are locked for this plan.')
        if not Action.permission_policy().gql_action_allowed(info, 'add', context=plan):
            raise PermissionDeniedError(info, 'You may not create actions in this plan.')

        # Get primary org if provided
        primary_org: Organization | None = None
        if input.primary_org_id:
            if not plan.features.has_action_primary_orgs:
                raise ValidationError('Action primary organizations are not enabled for this plan.')
            primary_org = get_or_error(info, Organization, pk=input.primary_org_id)

        # Create action
        action = Action(
            plan=plan,
            name=input.name,
            description=clean_if_rich_text(Action, 'description', input.description or ''),
            primary_org=primary_org,
        )

        # Generate or use provided identifier
        if input.identifier:
            if not plan.features.has_action_identifiers:
                raise ValidationError('Action identifiers are not enabled for this plan.')
            action.identifier = input.identifier
        else:
            if plan.features.has_action_identifiers:
                raise ValidationError('Action identifier required for this plan.')
            action.generate_identifier()

        action.clean()
        action.full_clean()
        action.save()

        self._create_action_m2m(info, action, input)
        PlanScopedModelLogEntry.objects.log_action(action, 'wagtail.create', user=user_or_bust(info.context.user))
        _invalidate_public_cache(plan)

        action = Action.objects.get(pk=action.pk)
        return cast('ActionNode', action)  # pyright: ignore[reportInvalidCast]

    @gql.mutation(
        permission_classes=[AuthenticatedOnly],
        description=(
            "Bulk update multiple actions. On a plan with moderation the changes go into the actions' drafts. "
            'Returns the count and IDs of updated actions.'
        ),
    )
    def update_actions(self, info: gql.Info, plan_id: sb.ID, actions: list[ActionUpdateInput]) -> BulkUpdateActionsResult:
        plan = gql.get_plan_or_error(info, plan_id)
        builder = _ActionChangesBuilder(info, plan)
        changes = [c for c in (builder.build(update) for update in actions) if c is not None]
        user = user_or_bust(info.context.user)
        result = save_action_changes(user, plan, changes)
        if result.revisions and not plan.features.enable_moderation_workflow:
            _invalidate_public_cache(plan)
        versions = _versions(revision.object_id for revision in result.revisions)
        revisions = [
            SavedActionRevision(
                action_id=sb.ID(str(revision.object_id)),
                revision_id=sb.ID(str(revision.pk)),
                version=versions[int(revision.object_id)],
            )
            for revision in result.revisions
        ]
        return BulkUpdateActionsResult(
            count=len(revisions),
            ids=[r.action_id for r in revisions],
            revisions=revisions,
            outdated_ids=[sb.ID(str(pk)) for pk in result.outdated_action_ids],
            rows=draft_table_rows(user, plan, versions),
        )

    @gql.mutation(
        permission_classes=[AuthenticatedOnly],
        description=(
            'Send the drafts of actions for review, as the action edit form does. Every action must have unsent '
            'changes that the user may send, or none are sent.'
        ),
    )
    def submit_actions_for_review(self, info: gql.Info, plan_id: sb.ID, action_ids: list[sb.ID]) -> SubmitActionsResult:
        plan = gql.get_plan_or_error(info, plan_id)
        workflow = plan.features.moderation_workflow
        if workflow is None:
            raise ValidationError('This plan has no moderation workflow.')
        user = user_or_bust(info.context.user)
        policy = Action.permission_policy()
        actions = _lock_actions(info, plan, action_ids)
        for action in actions:
            if not policy.user_can_submit(user, action):
                raise PermissionDenied(f'You may not send action {action.identifier} for review.')
            if not action.has_unpublished_changes:
                raise ValidationError(f'Action {action.identifier} has no changes to send.')
        batch = len(actions) > 1
        with submitting_in_batch() if batch else nullcontext():
            for action in actions:
                workflow_state = action.current_workflow_state
                if workflow_state is not None and workflow_state.status == WorkflowState.STATUS_NEEDS_CHANGES:
                    workflow_state.resume(user)
                else:
                    workflow.start(action, user)
        if batch:
            notify_batch_submission(plan, actions, user)
        return SubmitActionsResult(ids=[sb.ID(str(a.pk)) for a in actions])

    @gql.mutation(
        permission_classes=[AuthenticatedOnly],
        description=(
            'Publish the drafts of actions, as the action edit form does. Every action must have unpublished '
            'changes that the user may publish, or none are published. An action whose draft changes fields that the '
            'user may not publish is left unpublished, so that those changes are not lost.'
        ),
    )
    def publish_actions(self, info: gql.Info, plan_id: sb.ID, action_ids: list[sb.ID]) -> PublishActionsResult:
        plan = gql.get_plan_or_error(info, plan_id)
        user = user_or_bust(info.context.user)
        policy = Action.permission_policy()
        actions = _lock_actions(info, plan, action_ids)
        for action in actions:
            if not policy.user_can_publish(user, action):
                raise PermissionDenied(f'You may not publish action {action.identifier}.')
            if not action.has_unpublished_changes or action.latest_revision is None:
                raise ValidationError(f'Action {action.identifier} has no changes to publish.')
        rows = load_action_rows(user, plan, TableVersion.DRAFT, [a.pk for a in actions])
        not_published = [
            NotPublishedAction(
                action_id=sb.ID(str(row.id)),
                attribute_type_ids=[sb.ID(str(pk)) for pk in row.unpublishable_attribute_type_ids],
            )
            for row in rows
            if row.unpublishable_attribute_type_ids
        ]
        left_out = {int(n.action_id) for n in not_published}
        published = [action for action in actions if action.pk not in left_out]
        for action in published:
            assert action.latest_revision is not None
            action.latest_revision.publish(user=user, log_action=True, skip_permission_checks=True)
        if published:
            _invalidate_public_cache(plan)
        return PublishActionsResult(ids=[sb.ID(str(a.pk)) for a in published], not_published=not_published)

    @gql.mutation(
        permission_classes=[AuthenticatedOnly],
        description=(
            'Move an action right after another one, or first when `afterActionId` is null. The order changes in '
            'the published data at once, also on plans with moderation.'
        ),
    )
    def move_action(
        self, info: gql.Info, plan_id: sb.ID, action_id: sb.ID, after_action_id: sb.ID | None = None
    ) -> MoveActionResult:
        plan = gql.get_plan_or_error(info, plan_id)
        user = user_or_bust(info.context.user)
        builder = _ActionChangesBuilder(info, plan)
        action = builder.get_action(action_id)
        after = builder.get_action(after_action_id) if after_action_id is not None else None
        ordered = list(plan.actions.get_queryset().select_for_update().order_by('order', 'pk'))
        old_index = next(i for i, a in enumerate(ordered) if a.pk == action.pk)
        siblings = [a for a in ordered if a.pk != action.pk]
        position = 0 if after is None else next(i for i, a in enumerate(siblings) if a.pk == after.pk) + 1
        if position == old_index:
            return MoveActionResult(id=sb.ID(str(action.pk)))
        siblings.insert(position, action)
        # The moved action and the actions whose left neighbour changes, as the table's moves have always counted them
        shifted = [action, *(a for a in (_next(ordered, old_index), _next(siblings, position)) if a is not None)]
        for shifted_action in shifted:
            reason = user.get_action_read_only_reason(shifted_action)
            if reason not in (None, ActionReadOnlyReason.PENDING_DRAFT):
                raise PermissionDenied(reason.message)
        changed = []
        for order, sibling in enumerate(siblings):
            if sibling.order != order:
                sibling.order = order
                changed.append(sibling)
        Action.objects.bulk_update(changed, ['order'])
        PlanScopedModelLogEntry.objects.log_bulk_action(
            plan, instances=shifted, action='wagtail.edit', user=user, uuid=uuid.uuid4(), content_changed=True
        )
        _invalidate_public_cache(plan)
        return MoveActionResult(id=sb.ID(str(action.pk)))

    @gql.mutation(
        permission_classes=[AuthenticatedOnly],
        description=(
            'Create actions with their values. They are published at once, also on a plan with moderation, so only '
            'users who may publish may create them.'
        ),
    )
    def create_actions(self, info: gql.Info, plan_id: sb.ID, actions: list[NewActionInput]) -> CreateActionsResult:
        plan = gql.get_plan_or_error(info, plan_id)
        if plan.actions_locked:
            raise PermissionDenied('Actions are locked for this plan.')
        if not Action.permission_policy().gql_action_allowed(info, 'add', context=plan):
            raise PermissionDenied('You may not create actions in this plan.')
        user = user_or_bust(info.context.user)
        builder = _ActionChangesBuilder(info, plan)
        ordered = list(plan.actions.get_queryset().select_for_update().order_by('order', 'pk'))
        last_placed: dict[int | None, Action] = {}
        created: list[Action] = []
        for index, new in enumerate(actions):
            with errors_under(f'new.{index}'):
                action = self._new_action(plan, new)
            anchor = builder.get_action(new.after_action_id).pk if new.after_action_id is not None else None
            previous = last_placed.get(anchor)
            after_pk = previous.pk if previous is not None else anchor
            position = 0 if after_pk is None else next(i for i, a in enumerate(ordered) if a.pk == after_pk) + 1
            ordered.insert(position, action)
            last_placed[anchor] = action
            created.append(action)
            PlanScopedModelLogEntry.objects.log_action(action, 'wagtail.create', user=user)
            changes = builder.build_values(action.pk, UNCHANGED, new)
            if changes is None:
                continue
            changes.fields.pop('name', None)
            changes.fields.pop('identifier', None)
            revision = save_action_changes(user, plan, [changes], error_keys=[f'new.{index}']).revisions[0]
            action.refresh_from_db()
            if action.has_unpublished_changes:
                revision.publish(user=user, log_action=True, skip_permission_checks=True)
        changed = []
        for order, sibling in enumerate(ordered):
            if sibling.order != order:
                sibling.order = order
                changed.append(sibling)
        Action.objects.bulk_update(changed, ['order'])
        _invalidate_public_cache(plan)
        versions = _versions(action.pk for action in created)
        return CreateActionsResult(
            ids=[sb.ID(str(action.pk)) for action in created],
            versions=[versions[action.pk] for action in created],
            rows=draft_table_rows(user, plan, versions),
        )

    @staticmethod
    def _new_action(plan: Plan, new: NewActionInput) -> Action:
        name = _trimmed(new.name) if _is_set(new.name) else None
        identifier = _trimmed(new.identifier) if _is_set(new.identifier) else None
        if not name:
            raise ValidationError({'name': 'A new action needs a name.'})
        action = Action(plan=plan, name=name)
        if new.uuid is not None:
            if Action._base_manager.filter(uuid=new.uuid).exists():
                raise ValidationError({'uuid': 'An action with this UUID already exists.'})
            action.uuid = new.uuid
        if identifier:
            if not plan.features.has_action_identifiers:
                raise ValidationError({'identifier': 'Action identifiers are not enabled for this plan.'})
            if plan.actions.filter(identifier=identifier).exists():
                raise ValidationError({'identifier': 'Identifier already exists'})
            action.identifier = identifier
        elif plan.features.has_action_identifiers:
            raise ValidationError({'identifier': 'Action identifier required for this plan.'})
        else:
            action.generate_identifier()
        action.full_clean()
        action.save()
        return action

    @gql.mutation(
        permission_classes=[AuthenticatedOnly],
        description='Delete actions of a plan. Returns the IDs of the deleted actions.',
    )
    def delete_actions(self, info: gql.Info, plan_id: sb.ID, action_ids: list[sb.ID]) -> DeleteActionsResult:
        plan = gql.get_plan_or_error(info, plan_id)
        if plan.actions_locked:
            raise PermissionDenied('Actions are locked for this plan.')
        user = user_or_bust(info.context.user)
        builder = _ActionChangesBuilder(info, plan)
        actions = [builder.get_action(ref) for ref in action_ids]
        policy = Action.permission_policy()
        for action in actions:
            if not policy.gql_action_allowed(info, 'delete', obj=action):
                raise PermissionDenied(f'You may not delete action {action.identifier}.')
        deleted_ids: list[sb.ID] = []
        for action in actions:
            PlanScopedModelLogEntry.objects.log_action(action, 'wagtail.delete', user=user)
            deleted_ids.append(sb.ID(str(action.pk)))
            action.delete()
        _invalidate_public_cache(plan)
        return DeleteActionsResult(ids=deleted_ids)

    @gql.mutation(
        permission_classes=[AuthenticatedOnly],
        description=('Update one action. On a plan with moderation the changes go into its draft. Returns the published action.'),
        graphql_type=ActionNode,
    )
    def update_action(self, info: gql.Info, plan_id: sb.ID, input: ActionUpdateInput) -> Action:
        plan = gql.get_plan_or_error(info, plan_id)
        changes = _ActionChangesBuilder(info, plan).build(input)
        if changes is not None:
            result = save_action_changes(user_or_bust(info.context.user), plan, [changes])
            if result.outdated_action_ids:
                raise ValidationError('The action has changed after the given base revision.')
            if not plan.features.enable_moderation_workflow:
                _invalidate_public_cache(plan)
            action_id = changes.action_id
        else:
            action = _ActionChangesBuilder(info, plan).get_action(input.id)
            if not Action.permission_policy().gql_action_allowed(info, 'change', obj=action):
                raise PermissionDenied(f'You may not change action {action.identifier}.')
            action_id = action.pk
        return Action.objects.get(pk=action_id)


def _trimmed[T](value: T) -> T:
    return cast('T', value.strip()) if isinstance(value, str) else value


def _next(actions: list[Action], index: int) -> Action | None:
    return actions[index + 1] if index + 1 < len(actions) else None


def _versions(action_ids: Iterable[int | str]) -> dict[int, int]:
    return dict(Action.objects.filter(pk__in=[int(pk) for pk in action_ids]).values_list('pk', 'version'))


def _invalidate_public_cache(plan: Plan) -> None:
    # The middleware does this for writes through the admin and the REST API, but not through GraphQL
    transaction.on_commit(plan.invalidate_cache)


def _lock_actions(info: gql.Info, plan: Plan, refs: list[sb.ID]) -> list[Action]:
    actions = [_ActionChangesBuilder(info, plan).get_action(ref) for ref in refs]
    locked = {a.pk: a for a in Action.objects.filter(pk__in=[a.pk for a in actions]).select_for_update()}
    return [locked[a.pk] for a in actions]


def _task_key(value: Any) -> TaskKey | None:
    if value is None:
        return None
    return _task_key_or_bust(value)


def _task_key_or_bust(value: Any) -> TaskKey:
    if isinstance(value, str) and value.startswith('draft-'):
        return value
    return _to_int(value)


def _is_set[T](value: T | None) -> TypeIs[T]:
    return value is not sb.UNSET and value is not None


def _to_int(value: Any) -> int:
    try:
        return int(value)
    except TypeError, ValueError:
        raise ValidationError(f'{value} is not a valid ID.') from None


def _maybe_int(value: Any) -> int | None:
    return None if value is None else _to_int(value)


class _ActionChangesBuilder:
    """Turn `ActionUpdateInput` into changes for the draft layer, resolving IDs and identifiers in the plan."""

    def __init__(self, info: gql.Info, plan: Plan):
        self.info = info
        self.plan = plan
        self._attribute_types: list[AttributeType] | None = None

    def get_action(self, ref: Any) -> Action:
        action = self.plan.actions.get_queryset().by_id_or_identifier(str(ref)).first()
        if action is None:
            raise NotFoundError(self.info, f'Action with ID {ref} not found.')
        return action

    def build(self, input: ActionUpdateInput) -> ActionChanges | None:
        action = self.get_action(input.id)
        base_version: int | Any = UNCHANGED
        if input.base_version is not None and input.base_version.value is not None:
            base_version = input.base_version.value
        return self.build_values(action.pk, base_version, input)

    def build_values(self, action_id: int, base_version: Any, input: ActionValuesInput) -> ActionChanges | None:
        changes = ActionChanges(action_id, base_version, fields=self._fields(input))
        changes.category_ids = self._categories(input)
        if _is_set(input.responsible_parties):
            changes.responsible_parties = [
                ResponsiblePartyChange(_to_int(p.organization_id), p.role) for p in input.responsible_parties
            ]
        if _is_set(input.contact_persons):
            changes.contact_persons = [ContactPersonChange(_to_int(p.person_id), p.role) for p in input.contact_persons]
        if _is_set(input.links):
            changes.links = [LinkChange(link.url, link.title) for link in input.links]
        if _is_set(input.attribute_values):
            changes.attributes = [self._attribute(a) for a in input.attribute_values]
        if _is_set(input.tasks):
            changes.tasks = [self._task(t) for t in input.tasks]
        if _is_set(input.deleted_task_ids):
            changes.deleted_task_ids = [_task_key_or_bust(pk) for pk in input.deleted_task_ids]
        if not (
            changes.fields
            or changes.category_ids is not None
            or changes.responsible_parties is not None
            or changes.contact_persons is not None
            or changes.links is not None
            or changes.attributes
            or changes.tasks
            or changes.deleted_task_ids
        ):
            return None
        return changes

    def _fields(self, input: ActionValuesInput) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        for name in (
            'name',
            'identifier',
            'official_name',
            'description',
            'lead_paragraph',
            'manual_status_reason',
            'internal_notes',
            'internal_admin_notes',
        ):
            value = getattr(input, name)
            if value is not sb.UNSET:
                fields[name] = _trimmed(value)
        if input.primary_org_id is not sb.UNSET:
            fields['primary_org'] = _maybe_int(input.primary_org_id)
        if input.status_id is not None:
            fields['status'] = _maybe_int(input.status_id.value)
        if input.implementation_phase_id is not None:
            fields['implementation_phase'] = _maybe_int(input.implementation_phase_id.value)
        return fields

    def _categories(self, input: ActionValuesInput) -> dict[int, list[int]] | None:
        category_ids: dict[int, list[int]] = {}
        if _is_set(input.category_ids):
            ids = [_to_int(pk) for pk in input.category_ids]
            type_by_category = dict(Category.objects.filter(type__plan=self.plan, pk__in=ids).values_list('pk', 'type_id'))
            for pk in ids:
                type_id = type_by_category.get(pk)
                if type_id is None:
                    raise NotFoundError(self.info, f'Category {pk} does not belong to plan {self.plan.identifier}.')
                category_ids.setdefault(type_id, []).append(pk)
        if _is_set(input.categories):
            for categories in input.categories:
                category_ids[_to_int(categories.category_type_id)] = [_to_int(pk) for pk in categories.category_ids]
        if not _is_set(input.category_ids) and not _is_set(input.categories):
            return None
        return category_ids

    def _attribute_type(self, ref: Any) -> AttributeType:
        if self._attribute_types is None:
            self._attribute_types = list(AttributeType.objects.for_actions(self.plan))
        ref = str(ref)
        for attribute_type in self._attribute_types:
            if str(attribute_type.pk) == ref or attribute_type.identifier == ref:
                return attribute_type
        raise NotFoundError(self.info, f'Attribute type {ref} does not exist in plan {self.plan.identifier}.')

    def _attribute(self, input: ActionAttributeUpdateInput) -> AttributeChange:
        change = AttributeChange(self._attribute_type(input.attribute_type_id).pk)
        value = input.value
        if value.choice is not None:
            change.choice_id = _maybe_int(value.choice.value.choice_id)
            if value.choice.value.text is not None:
                change.text = value.choice.value.text.value
        elif value.rich_text is not None:
            change.text = value.rich_text.value
        elif value.text is not None:
            change.text = value.text.value
        elif value.category_choices is not None:
            change.category_ids = [_to_int(pk) for pk in value.category_choices.value]
        elif value.numeric is not None:
            change.value = value.numeric.value.value
        return change

    def _task(self, input: ActionTaskChangeInput) -> TaskChanges:
        fields: dict[str, Any] = {}
        for name in ('name', 'state', 'details', 'is_continuous', 'due_at', 'date_format', 'completed_at'):
            maybe = getattr(input, name)
            if maybe is not None:
                fields[name] = _trimmed(maybe.value)
        return TaskChanges(
            task_id=_task_key(input.id),
            fields=fields,
            responsible_party_ids=None
            if input.responsible_party_ids is None
            else [_to_int(pk) for pk in input.responsible_party_ids],
            contact_person_ids=None if input.contact_person_ids is None else [_to_int(pk) for pk in input.contact_person_ids],
        )
