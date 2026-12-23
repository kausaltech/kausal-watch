from __future__ import annotations

from datetime import date, datetime
from typing import TYPE_CHECKING, Annotated

import strawberry as sb
import strawberry_django

from kausal_common.strawberry.errors import PermissionDeniedError
from kausal_common.users import user_or_bust, user_or_none

from aplans import gql
from aplans.utils import RestrictedVisibilityModel

from actions.action_table import (
    ActionRow,
    ReadOnlyReason,
    TableVersion,
    load_action_rows,
    new_action_editable_attribute_type_ids,
)
from actions.models import Action, Plan
from admin_site.models import Client
from orgs.models import Organization
from orgs.schema import OrganizationNode

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.db.models import QuerySet

    from actions.schema import ActionNode
    from users.models import User


@strawberry_django.type(Client, name='Client')
class ClientNode:
    id: sb.auto
    name: str
    logo: str
    url: str

    @classmethod
    def get_queryset(cls, qs: QuerySet[Client], info: gql.Info) -> QuerySet[Client]:
        user = user_or_none(info.context.user)
        if user is None or not user.is_superuser:
            return qs.none()
        return qs.order_by('name')


@sb.type
class AdminQuery:
    @strawberry_django.field(description='List of all clients', graphql_type=list[ClientNode])
    def clients(self) -> list[Client]:
        return list(Client.objects.all().order_by('name'))

    @strawberry_django.field(description='List of all organizations', graphql_type=list[OrganizationNode])
    def organizations(
        self,
        info: gql.Info,
        plan: Annotated[sb.ID | None, 'The plan identifier to filter organizations by'] = None,
        parent: Annotated[sb.ID | None, 'The parent organization ID'] = None,
        depth: Annotated[int, 'Number of descendant levels to include'] = 0,
        contains: Annotated[str | None, 'Search string to filter organizations by name (case-insensitive)'] = None,
    ) -> list[Organization]:
        user = user_or_bust(info.context.user)
        all_orgs = Organization.objects.qs.editable_by_user(user)
        depth += 1
        if plan:
            plan_obj = Plan.objects.qs.visible_for_user(user).by_id_or_identifier(plan).first()
            if not plan_obj:
                raise ValueError(f'Plan with identifier {plan} not found')
            all_orgs = all_orgs.available_for_plan(plan_obj)
        if parent:
            parent_org = all_orgs.filter(pk=parent).first()
            if not parent_org:
                raise ValueError(f'Organization with ID {parent} not found')
            all_orgs = all_orgs.filter(path__startswith=parent_org.path).exclude(pk=parent_org.pk)
            depth += parent_org.depth
        all_orgs = all_orgs.filter(depth__lte=depth)
        if contains:
            all_orgs = all_orgs.filter(name__icontains=contains)
        return list(all_orgs.order_by('path'))

    @strawberry_django.field(
        description='Get actions by their IDs', graphql_type=list[Annotated['ActionNode', sb.lazy('.schema')]]
    )
    def actions(
        self,
        info: gql.Info,
        ids: Annotated[list[sb.ID], 'List of action IDs to fetch'],
    ) -> list[Action]:
        user = user_or_bust(info.context.user)
        return list(Action.objects.qs.visible_for_user(user).filter(pk__in=ids))


@sb.type(description='An organization or person and its role in an action')
class ActionTableRole:
    id: sb.ID
    role: str | None


@sb.type(description='The categories of one category type of an action')
class ActionTableCategories:
    category_type_id: sb.ID
    category_ids: list[sb.ID]


@sb.type(description='The value of one attribute of an action, in the primary language')
class ActionTableAttribute:
    attribute_type_id: sb.ID
    choice_id: sb.ID | None
    text: str | None
    numeric_value: float | None
    category_ids: list[sb.ID]


@sb.type(description='An organization assigned to a task, named also when it has left the plan')
class ActionTableTaskOrganization:
    id: sb.ID
    name: str


@sb.type(description='A task of an action in the action table')
class ActionTableTask:
    id: sb.ID = sb.field(description='The ID, or for a task that exists only in the draft, a key to address it by')
    name: str | None
    state: str | None
    details: str | None
    is_continuous: bool | None
    due_at: date | None
    date_format: str | None
    completed_at: date | None
    responsible_parties: list[ActionTableTaskOrganization]
    contact_person_ids: list[sb.ID]


@sb.type(description='An action in the action table, with its draft or published values and its draft state')
class ActionTableRow:
    id: sb.ID
    uuid: str
    version: int = sb.field(description='Send this back as the base version when saving')
    has_unsent_changes: bool = sb.field(description='The action has a draft that has not been sent for review')
    in_review: bool
    read_only_reason: ReadOnlyReason | None
    can_change: bool
    can_submit: bool
    can_publish: bool
    can_move: bool = sb.field(description='The user may move the action, which changes the live order')
    draft_edited_by: str | None = sb.field(description='Who last saved the draft')
    draft_edited_at: datetime | None
    last_edited_by: str | None = sb.field(description='Who saved the latest revision, draft or published')
    last_edited_by_me: bool
    last_edited_at: datetime | None
    submitted_by: str | None = sb.field(description='Who submitted the action for moderation, while it is in review')
    submitted_by_me: bool
    submitted_at: datetime | None
    updated_at: datetime | None
    identifier: str | None
    name: str | None
    official_name: str | None
    lead_paragraph: str | None
    description: str | None
    manual_status_reason: str | None
    visibility: str | None
    visibility_display: str | None = sb.field(description='The visibility in the language of the request')
    internal_notes: str | None = sb.field(description='Only for plan admins')
    internal_admin_notes: str | None = sb.field(description='Only for plan admins')
    status_id: sb.ID | None
    implementation_phase_id: sb.ID | None
    primary_org_id: sb.ID | None
    categories: list[ActionTableCategories]
    responsible_parties: list[ActionTableRole]
    contact_persons: list[ActionTableRole]
    attributes: list[ActionTableAttribute] = sb.field(description='The values of the attributes the user may see')
    editable_attribute_type_ids: list[sb.ID]
    unpublishable_attribute_type_ids: list[sb.ID] = sb.field(
        description='Attributes whose draft values the user may not publish; publishing leaves them unpublished'
    )
    tasks: list[ActionTableTask]
    warnings: list[str] = sb.field(description='Values of the draft that were lost because their field or choice was deleted')


def _id(value: int | None) -> sb.ID | None:
    return None if value is None else sb.ID(str(value))


def _ids(values: list[int]) -> list[sb.ID]:
    return [sb.ID(str(v)) for v in values]


def _visibility_display(value: str | None) -> str | None:
    if value is None:
        return None
    return str(dict(RestrictedVisibilityModel.VisibilityState.choices).get(value, value))


def _to_row(row: ActionRow) -> ActionTableRow:
    v = row.values
    return ActionTableRow(
        id=sb.ID(str(row.id)),
        uuid=row.uuid,
        version=row.version,
        has_unsent_changes=row.has_unsent_changes,
        in_review=row.in_review,
        read_only_reason=row.read_only_reason,
        can_change=row.can_change,
        can_submit=row.can_submit,
        can_publish=row.can_publish,
        can_move=row.can_move,
        draft_edited_by=row.draft_edited_by,
        draft_edited_at=row.draft_edited_at,
        last_edited_by=row.last_edited_by,
        last_edited_by_me=row.last_edited_by_me,
        last_edited_at=row.last_edited_at,
        submitted_by=row.submitted_by,
        submitted_by_me=row.submitted_by_me,
        submitted_at=row.submitted_at,
        updated_at=row.updated_at,
        identifier=v.get('identifier'),
        name=v.get('name'),
        official_name=v.get('official_name'),
        lead_paragraph=v.get('lead_paragraph'),
        description=v.get('description'),
        manual_status_reason=v.get('manual_status_reason'),
        visibility=v.get('visibility'),
        visibility_display=_visibility_display(v.get('visibility')),
        internal_notes=v.get('internal_notes'),
        internal_admin_notes=v.get('internal_admin_notes'),
        status_id=_id(row.status_id),
        implementation_phase_id=_id(row.implementation_phase_id),
        primary_org_id=_id(row.primary_org_id),
        categories=[
            ActionTableCategories(category_type_id=sb.ID(str(type_id)), category_ids=_ids(ids))
            for type_id, ids in row.category_ids.items()
        ],
        responsible_parties=[ActionTableRole(id=sb.ID(str(r.target_id)), role=r.role) for r in row.responsible_parties],
        contact_persons=[ActionTableRole(id=sb.ID(str(r.target_id)), role=r.role) for r in row.contact_persons],
        attributes=[
            ActionTableAttribute(
                attribute_type_id=sb.ID(str(a.attribute_type_id)),
                choice_id=_id(a.choice_id),
                text=a.text,
                numeric_value=a.numeric_value,
                category_ids=_ids(a.category_ids),
            )
            for a in row.attributes
        ],
        editable_attribute_type_ids=_ids(row.editable_attribute_type_ids),
        unpublishable_attribute_type_ids=_ids(row.unpublishable_attribute_type_ids),
        tasks=[
            ActionTableTask(
                id=sb.ID(str(t.id)),
                name=t.values.get('name'),
                state=t.values.get('state'),
                details=t.values.get('details'),
                is_continuous=t.values.get('is_continuous'),
                due_at=t.due_at,
                date_format=t.values.get('date_format'),
                completed_at=t.completed_at,
                responsible_parties=[
                    ActionTableTaskOrganization(id=sb.ID(str(pk)), name=name)
                    for pk, name in zip(t.responsible_party_ids, t.responsible_party_names, strict=True)
                ],
                contact_person_ids=_ids(t.contact_person_ids),
            )
            for t in row.tasks
        ],
        warnings=row.warnings,
    )


def _table_user_and_plan(info: gql.Info, plan: sb.ID) -> tuple[User, Plan]:
    user = user_or_none(info.context.user)
    if user is None:
        raise PermissionDeniedError(info, 'Authentication required.')
    plan_obj = Plan.objects.qs.visible_for_user(user).by_id_or_identifier(plan).first()
    if plan_obj is None or not user.can_access_admin(plan_obj):
        raise PermissionDeniedError(info, 'You may not edit the actions of this plan.')
    return user, plan_obj


def draft_table_rows(user: User, plan: Plan, action_ids: Iterable[int]) -> list[ActionTableRow]:
    return [_to_row(row) for row in load_action_rows(user, plan, TableVersion.DRAFT, action_ids)]


def resolve_action_table(info: gql.Info, plan: sb.ID, version: TableVersion) -> list[ActionTableRow]:
    user, plan_obj = _table_user_and_plan(info, plan)
    return [_to_row(row) for row in load_action_rows(user, plan_obj, version)]


def resolve_new_action_attribute_type_ids(info: gql.Info, plan: sb.ID) -> list[sb.ID]:
    user, plan_obj = _table_user_and_plan(info, plan)
    return [sb.ID(str(pk)) for pk in new_action_editable_attribute_type_ids(user, plan_obj)]
