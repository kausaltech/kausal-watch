"""
Load the rows of the action table: each action's draft or published values and its draft state for the user.

Draft values are read from the latest revisions' content, so the rows load in a fixed number of queries whatever the
number of actions with drafts. Only actions in review cost a query each, to tell whether the user may review them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any

import strawberry as sb
from django.contrib.contenttypes.models import ContentType
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.translation import gettext as _
from wagtail.admin.utils import get_user_display_name
from wagtail.models import Revision, WorkflowState

from actions.drafts import keyed_tasks
from actions.models import (
    Action,
    ActionTask,
    AttributeCategoryChoice,
    AttributeChoice,
    AttributeChoiceWithText,
    AttributeRichText,
    AttributeText,
    Category,
)
from actions.models.attributes import AttributeNumericValue, AttributeType, AttributeTypeChoiceOption
from admin_site.models import BuiltInFieldCustomization
from orgs.models import Organization

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import date, datetime

    from django.db.models import QuerySet

    from actions.drafts import TaskKey
    from actions.models import Plan
    from users.models import User

Format = AttributeType.AttributeFormat

ADMIN_ONLY_FIELDS = ('internal_notes', 'internal_admin_notes')
ACTION_VALUE_FIELDS = (
    'identifier',
    'name',
    'official_name',
    'lead_paragraph',
    'description',
    'manual_status_reason',
    'visibility',
    *ADMIN_ONLY_FIELDS,
)
TASK_VALUE_FIELDS = ('name', 'state', 'details', 'is_continuous', 'date_format')


@sb.enum(name='ActionTableVersion', description='Which values the action table shows')
class TableVersion(Enum):
    DRAFT = 'draft'
    PUBLISHED = 'published'


@sb.enum(name='ActionTableReadOnlyReason', description='Why the user may not edit an action in the table')
class ReadOnlyReason(Enum):
    NOT_PERMITTED = 'not_permitted'
    IN_REVIEW = 'in_review'


@dataclass
class RoleRow:
    target_id: int
    role: str | None


@dataclass
class AttributeRow:
    attribute_type_id: int
    choice_id: int | None = None
    text: str | None = None
    numeric_value: float | None = None
    category_ids: list[int] = field(default_factory=list)


@dataclass
class TaskRow:
    id: TaskKey
    values: dict[str, Any]
    due_at: date | None
    completed_at: date | None
    responsible_party_ids: list[int]
    contact_person_ids: list[int]
    responsible_party_names: list[str] = field(default_factory=list)


@dataclass
class ActionRow:
    id: int
    uuid: str
    version: int
    has_unsent_changes: bool
    in_review: bool
    read_only_reason: ReadOnlyReason | None
    can_change: bool
    can_submit: bool
    can_publish: bool
    can_move: bool
    draft_edited_by: str | None
    draft_edited_at: datetime | None
    last_edited_by: str | None
    last_edited_by_me: bool
    last_edited_at: datetime | None
    submitted_by: str | None
    submitted_by_me: bool
    submitted_at: datetime | None
    updated_at: datetime | None
    values: dict[str, Any]
    status_id: int | None
    implementation_phase_id: int | None
    primary_org_id: int | None
    category_ids: dict[int, list[int]]
    responsible_parties: list[RoleRow]
    contact_persons: list[RoleRow]
    attributes: list[AttributeRow]
    editable_attribute_type_ids: list[int]
    unpublishable_attribute_type_ids: list[int]
    tasks: list[TaskRow]
    warnings: list[str]


def load_action_rows(user: User, plan: Plan, version: TableVersion, action_ids: Iterable[int] | None = None) -> list[ActionRow]:
    return _RowLoader(user, plan, version).load(action_ids)


def new_action_editable_attribute_type_ids(user: User, plan: Plan) -> list[int]:
    return [
        at.instance.pk
        for at in Action.get_attribute_types_for_plan(plan)
        if at.instance.is_instance_editable_by(user, plan, None)
    ]


class _RowLoader:
    def __init__(self, user: User, plan: Plan, version: TableVersion):
        self.user = user
        self.plan = plan
        self.version = version
        self.is_admin = user.is_general_admin_for_plan(plan)

    def load(self, action_ids: Iterable[int] | None = None) -> list[ActionRow]:
        qs = self.plan.actions.get_queryset().visible_for_user(self.user)
        if action_ids is not None:
            qs = qs.filter(pk__in=list(action_ids))
        actions = list(
            qs.prefetch_related(
                'categories',
                'responsible_parties',
                'contact_persons',
                'tasks__responsible_parties',
                'tasks__contact_persons',
            ).order_by('order', 'pk')
        )
        ids = [a.pk for a in actions]
        self.attribute_types = list(Action.get_attribute_types_for_plan(self.plan))
        self.category_type_of = dict(Category.objects.filter(type__plan=self.plan).values_list('pk', 'type_id'))
        self.option_ids = set(
            AttributeTypeChoiceOption.objects.filter(type__in=[at.instance for at in self.attribute_types]).values_list(
                'pk', flat=True
            )
        )
        self.revisions = {
            r.pk: r
            for r in Revision.objects.filter(
                pk__in=[a.latest_revision_id for a in actions if a.latest_revision_id is not None]
            ).select_related('user')
        }
        self.in_review = {
            state.object_id: state
            for state in WorkflowState.objects
            .filter(status=WorkflowState.STATUS_IN_PROGRESS)
            .filter(base_content_type=ContentType.objects.get_for_model(Action), object_id__in=[str(pk) for pk in ids])
            .select_related('requested_by')
        }
        modifiable = set(
            self.plan.actions
            .get_queryset()
            .modifiable_by(self.user)
            .without_merged_unless_admin(self.user)
            .values_list('pk', flat=True)
        )
        self.modifiable = modifiable if Action.permission_policy()._has_model_perm(self.user, 'change') else set()
        self.publishable: set[int] = set()
        workflow = self.plan.features.moderation_workflow
        self.multi_step_workflow = workflow is not None and workflow.tasks.count() > 1
        if self.plan.features.enable_moderation_workflow:
            self.publishable = set(self.plan.actions.get_queryset().publishable_by(self.user).values_list('pk', flat=True))
        self.live_attributes = self._load_live_attributes(ids)
        self.customizations = BuiltInFieldCustomization.for_plan(self.plan)
        rows = [self._row(action) for action in actions]
        self._name_task_organizations(rows)
        return rows

    def _name_task_organizations(self, rows: list[ActionRow]) -> None:
        tasks = [task for row in rows for task in row.tasks]
        ids = {pk for task in tasks for pk in task.responsible_party_ids}
        names = dict(Organization.objects.filter(pk__in=ids).values_list('pk', 'name'))
        for task in tasks:
            task.responsible_party_names = [names.get(pk, '') for pk in task.responsible_party_ids]

    def _can_move(self, action: Action) -> bool:
        # As `User.get_action_read_only_reason()`, ignoring a pending draft
        if action.pk not in self.modifiable:
            return False
        if not self.plan.features.enable_moderation_workflow:
            return True
        return action.pk in self.publishable or self.user.is_superuser

    def _can_submit(self, action: Action, can_change: bool, in_review: bool) -> bool:
        # As in the edit form: on a one-step workflow, those who may publish do so without a review
        if not self.plan.features.enable_moderation_workflow or not can_change or in_review:
            return False
        if self.multi_step_workflow:
            return True
        return action.pk not in self.publishable and not self.user.is_superuser

    def _row(self, action: Action) -> ActionRow:
        in_review = str(action.pk) in self.in_review
        can_change = action.pk in self.modifiable
        if can_change and in_review:
            can_change = Action.permission_policy().user_can_change(self.user, action)
        read_only_reason = None
        if action.pk not in self.modifiable:
            read_only_reason = ReadOnlyReason.NOT_PERMITTED
        elif not can_change:
            read_only_reason = ReadOnlyReason.IN_REVIEW
        latest = self.revisions.get(action.latest_revision_id) if action.latest_revision_id is not None else None
        # As the edit form: without moderation, a draft left from when the plan had it is not shown
        has_draft = action.has_unpublished_changes and self.plan.features.enable_moderation_workflow
        revision = latest if has_draft else None
        workflow_state = self.in_review.get(str(action.pk))
        submitter = workflow_state.requested_by if workflow_state is not None else None
        can_publish = not in_review and (action.pk in self.publishable or self.user.is_superuser)
        if not self.plan.features.enable_moderation_workflow:
            can_publish = False
        row = ActionRow(
            id=action.pk,
            uuid=str(action.uuid),
            version=action.version,
            has_unsent_changes=has_draft and not in_review,
            in_review=in_review,
            read_only_reason=read_only_reason,
            can_change=can_change,
            can_submit=self._can_submit(action, can_change, in_review),
            can_publish=can_publish,
            can_move=self._can_move(action),
            draft_edited_by=get_user_display_name(revision.user) if revision and revision.user else None,
            draft_edited_at=revision.created_at if revision else None,
            last_edited_by=get_user_display_name(latest.user) if latest and latest.user else None,
            last_edited_by_me=latest is not None and latest.user is not None and latest.user.pk == self.user.pk,
            last_edited_at=latest.created_at if latest else action.updated_at,
            submitted_by=get_user_display_name(submitter) if submitter else None,
            submitted_by_me=submitter is not None and submitter.pk == self.user.pk,
            submitted_at=workflow_state.created_at if workflow_state else None,
            updated_at=action.updated_at,
            values={},
            status_id=None,
            implementation_phase_id=None,
            primary_org_id=None,
            category_ids={},
            responsible_parties=[],
            contact_persons=[],
            attributes=[],
            editable_attribute_type_ids=[],
            unpublishable_attribute_type_ids=[],
            tasks=[],
            warnings=[],
        )
        if revision is not None and self.version is TableVersion.DRAFT:
            self._fill_from_content(row, revision.content)
            row.contact_persons = [RoleRow(p.person_id, p.role) for p in action.contact_persons.all()]
        else:
            self._fill_from_live(row, action)
        if not self.is_admin:
            for name in ADMIN_ONLY_FIELDS:
                row.values.pop(name, None)
        visible = {
            at.instance.pk for at in self.attribute_types if at.instance.is_instance_visible_for(self.user, self.plan, action)
        }
        row.attributes = [a for a in row.attributes if a.attribute_type_id in visible]
        self._hide_task_assignees(row, action)
        row.editable_attribute_type_ids = [
            at.instance.pk for at in self.attribute_types if at.instance.is_instance_editable_by(self.user, self.plan, action)
        ]
        if revision is not None:
            row.unpublishable_attribute_type_ids = self._unpublishable(
                action.pk, revision.content, row.editable_attribute_type_ids
            )
        return row

    def _task_assignees_visible(self, relation_name: str, action: Action) -> bool:
        if not self.plan.features.has_action_task_assignees:
            return False
        return BuiltInFieldCustomization.is_field_visible_for(
            self.user, self.plan, ActionTask, relation_name, action, self.customizations
        )

    def _hide_task_assignees(self, row: ActionRow, action: Action) -> None:
        show_parties = self._task_assignees_visible('responsible_parties', action)
        show_persons = self._task_assignees_visible('contact_persons', action)
        for task in row.tasks:
            if not show_parties:
                task.responsible_party_ids = []
            if not show_persons:
                task.contact_person_ids = []

    def _unpublishable(self, action_id: int, content: dict[str, Any], editable_ids: list[int]) -> list[int]:
        draft = self._content_attributes(action_id, [], content.get('attributes') or {})
        live = self.live_attributes.get(action_id, {})
        return [
            type_id
            for type_id, attribute in draft.items()
            if type_id not in editable_ids and _normalized(attribute) != _normalized(live.get(type_id))
        ]

    def _fill_from_live(self, row: ActionRow, action: Action) -> None:
        row.values = {name: getattr(action, name) for name in ACTION_VALUE_FIELDS}
        row.status_id = action.status_id
        row.implementation_phase_id = action.implementation_phase_id
        row.primary_org_id = action.primary_org_id
        row.category_ids = self._group_categories(c.pk for c in action.categories.all())
        row.responsible_parties = [RoleRow(p.organization_id, p.role) for p in action.responsible_parties.all()]
        row.contact_persons = [RoleRow(p.person_id, p.role) for p in action.contact_persons.all()]
        row.attributes = list(self.live_attributes.get(action.pk, {}).values())
        row.tasks = [
            TaskRow(
                id=task.pk,
                values={name: getattr(task, name) for name in TASK_VALUE_FIELDS},
                due_at=task.due_at,
                completed_at=task.completed_at,
                responsible_party_ids=[p.organization_id for p in task.responsible_parties.all()],
                contact_person_ids=[p.person_id for p in task.contact_persons.all()],
            )
            for task in action.tasks.all()
        ]

    def _fill_from_content(self, row: ActionRow, content: dict[str, Any]) -> None:
        row.values = {name: content.get(name) for name in ACTION_VALUE_FIELDS}
        row.status_id = content.get('status')
        row.implementation_phase_id = content.get('implementation_phase')
        row.primary_org_id = content.get('primary_org')
        row.category_ids = self._group_categories(content.get('categories') or [])
        row.responsible_parties = _content_roles(content.get('responsible_parties'), 'organization')
        row.contact_persons = _content_roles(content.get('contact_persons'), 'person')
        row.attributes = list(self._content_attributes(row.id, row.warnings, content.get('attributes') or {}).values())
        row.tasks = [
            TaskRow(
                id=key,
                values={name: task.get(name) for name in TASK_VALUE_FIELDS},
                due_at=parse_date(task['due_at']) if task.get('due_at') else None,
                completed_at=parse_date(task['completed_at']) if task.get('completed_at') else None,
                responsible_party_ids=[p['organization'] for p in task.get('responsible_parties') or []],
                contact_person_ids=[p['person'] for p in task.get('contact_persons') or []],
            )
            for key, task in keyed_tasks(content.get('tasks') or []).items()
        ]
        if content.get('updated_at'):
            row.updated_at = parse_datetime(content['updated_at'])

    def _group_categories(self, ids: Iterable[int]) -> dict[int, list[int]]:
        result: dict[int, list[int]] = {}
        for pk in ids:
            type_id = self.category_type_of.get(pk)
            if type_id is not None:
                result.setdefault(type_id, []).append(pk)
        return result

    def _content_attributes(
        self, action_id: int, warnings: list[str], data: dict[str, dict[str, Any]]
    ) -> dict[int, AttributeRow]:
        known = {at.instance.pk: at.instance for at in self.attribute_types}
        result: dict[int, AttributeRow] = dict(self.live_attributes.get(action_id, {}))
        for format_name, values in data.items():
            for str_id, value in values.items():
                type_id = int(str_id)
                if type_id not in known:
                    warnings.append(
                        _(
                            'A field used in this draft no longer exists. The field and its value have been removed '
                            'from the draft.'
                        )
                    )
                    continue
                result[type_id] = self._content_attribute(warnings, type_id, Format(format_name), value)
        return result

    def _content_attribute(self, warnings: list[str], type_id: int, fmt: Format, value: Any) -> AttributeRow:
        attribute = AttributeRow(type_id)
        if fmt in (Format.ORDERED_CHOICE, Format.UNORDERED_CHOICE):
            attribute.choice_id = self._known_option(warnings, value)
        elif fmt == Format.OPTIONAL_CHOICE_WITH_TEXT:
            attribute.choice_id = self._known_option(warnings, value.get('choice'))
            attribute.text = (value.get('text') or {}).get('text')
        elif fmt in (Format.TEXT, Format.RICH_TEXT):
            attribute.text = (value or {}).get('text')
        elif fmt == Format.NUMERIC:
            attribute.numeric_value = value
        elif fmt == Format.CATEGORY_CHOICE:
            attribute.category_ids = [pk for pk in value or [] if pk in self.category_type_of]
        return attribute

    def _known_option(self, warnings: list[str], option_id: int | None) -> int | None:
        if option_id is None or option_id in self.option_ids:
            return option_id
        warnings.append(_('A choice option used in this draft no longer exists. The selection has been cleared.'))
        return None

    def _load_live_attributes(self, action_ids: list[int]) -> dict[int, dict[int, AttributeRow]]:
        action_ct = ContentType.objects.get_for_model(Action)
        result: dict[int, dict[int, AttributeRow]] = {}

        def rows(model: Any, **extra: Any) -> QuerySet[Any]:
            return model.objects.filter(content_type=action_ct, object_id__in=action_ids, **extra)

        def put(obj: Any, attribute: AttributeRow) -> None:
            result.setdefault(obj.object_id, {})[obj.type_id] = attribute

        for obj in rows(AttributeChoice):
            put(obj, AttributeRow(obj.type_id, choice_id=obj.choice_id))
        for obj in rows(AttributeChoiceWithText):
            put(obj, AttributeRow(obj.type_id, choice_id=obj.choice_id, text=obj.text))
        for model in (AttributeText, AttributeRichText):
            for obj in rows(model):
                put(obj, AttributeRow(obj.type_id, text=obj.text))
        for obj in rows(AttributeNumericValue):
            put(obj, AttributeRow(obj.type_id, numeric_value=obj.value))
        for obj in rows(AttributeCategoryChoice).prefetch_related('categories'):
            put(obj, AttributeRow(obj.type_id, category_ids=[c.pk for c in obj.categories.all()]))
        return result


def _content_roles(items: list[dict[str, Any]] | None, target: str) -> list[RoleRow]:
    ordered = sorted(items or [], key=lambda item: item.get('order') or 0)
    return [RoleRow(item[target], item.get('role')) for item in ordered]


def _normalized(attribute: AttributeRow | None) -> tuple[Any, ...] | None:
    if attribute is None:
        return None
    values = (attribute.choice_id, attribute.text or None, attribute.numeric_value, tuple(sorted(attribute.category_ids)))
    return None if values == (None, None, None, ()) else values
