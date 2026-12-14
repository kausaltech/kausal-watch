"""
Write changes to actions into their drafts.

The action and task tables save through here. On a plan with moderation the changes become the action's draft,
as edits in the action edit form do; on other plans `Action.save_revision()` publishes them at once.
"""

from __future__ import annotations

import math
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from functools import cache
from typing import TYPE_CHECKING, Any, Literal, cast

from django.core.exceptions import NON_FIELD_ERRORS, PermissionDenied, ValidationError
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from wagtail.admin.rich_text import get_rich_text_editor_widget
from wagtail.fields import RichTextField

from kausal_common.i18n.helpers import convert_language_code
from kausal_common.models.rich_text import make_editor_compatible

from actions.attributes import (
    CategoryChoiceAttributeValue,
    DraftAttributes,
    GenericTextAttributeAttributeValue,
    NumericAttributeValue,
    OptionalChoiceWithTextAttributeValue,
    OrderedChoiceAttributeValue,
)
from actions.models import (
    Action,
    ActionContactPerson,
    ActionLink,
    ActionResponsibleParty,
    ActionTask,
    ActionTaskContactPerson,
    ActionTaskResponsibleParty,
    Category,
)
from actions.models.attributes import AttributeRichText, AttributeType as AttributeTypeModel
from actions.validation import get_task_completion_date_error
from admin_site.models import BuiltInFieldCustomization
from content.terms import term_gettext
from orgs.models import Organization
from people.models import Person

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence

    from django.db.models import Model
    from wagtail.admin.rich_text.converters.contentstate import ContentstateConverter
    from wagtail.models import Revision

    from actions.attributes import AttributeType, AttributeValue
    from actions.models import CategoryType, Plan
    from users.models import User


class _Unchanged(Enum):
    UNCHANGED = 'unchanged'


UNCHANGED = _Unchanged.UNCHANGED
"""Marks a part of an attribute value that the change leaves as it is."""

ACTION_FIELDS = frozenset({
    'identifier',
    'name',
    'official_name',
    'lead_paragraph',
    'description',
    'internal_notes',
    'internal_admin_notes',
    'manual_status_reason',
    'status',
    'implementation_phase',
    'primary_org',
})
ADMIN_ONLY_ACTION_FIELDS = frozenset({'internal_notes', 'internal_admin_notes'})
TASK_FIELDS = frozenset({'name', 'state', 'details', 'is_continuous', 'due_at', 'date_format', 'completed_at'})

type TaskAssignmentRelation = Literal['responsible_parties', 'contact_persons']


@dataclass
class AttributeChange:
    """
    A new value for one attribute of an action, in the plan's primary language.

    Which parts apply depends on the attribute type's format: `choice_id` for choices, `choice_id` and `text` for
    a choice with text, `text` for text and rich text, `value` for numbers and `category_ids` for category choices.
    An empty `text` or a `None` clears the value. Translations of the text stay as they are.
    """

    attribute_type_id: int
    choice_id: int | None | _Unchanged = UNCHANGED
    text: str | None | _Unchanged = UNCHANGED
    value: float | None | _Unchanged = UNCHANGED
    category_ids: list[int] | _Unchanged = UNCHANGED


@dataclass
class ResponsiblePartyChange:
    organization_id: int
    role: str | None


@dataclass
class ContactPersonChange:
    person_id: int
    role: str


@dataclass
class LinkChange:
    url: str
    title: str = ''


# A task saved to the database has its primary key; a task that exists only in the draft has none, so it is
# known by its position among the draft's new tasks, which the draft keeps in a fixed order
type TaskKey = int | str


def draft_task_key(index: int) -> str:
    return f'draft-{index}'


def keyed_tasks[T](tasks: Iterable[T]) -> dict[TaskKey, T]:
    result: dict[TaskKey, T] = {}
    new_count = 0
    for task in tasks:
        pk = task.get('pk') if isinstance(task, dict) else getattr(task, 'pk', None)
        if pk is None:
            result[draft_task_key(new_count)] = task
            new_count += 1
        else:
            result[pk] = task
    return result


@dataclass
class TaskChanges:
    """Changes to one task; a `task_id` of None creates a task."""

    task_id: TaskKey | None = None
    fields: dict[str, Any] = field(default_factory=dict)
    responsible_party_ids: list[int] | None = None
    contact_person_ids: list[int] | None = None


@dataclass
class ActionChanges:
    """
    Changes to one action and its tasks, saved as one revision.

    `base_revision_id` is the latest revision the client loaded the action at; `UNCHANGED` skips the conflict check
    for clients that do not track revisions. `fields` maps names in `ACTION_FIELDS` to values; `status`,
    `implementation_phase` and `primary_org` take a primary key. `category_ids` maps a category type's primary key to
    the categories of that type. A relation left as None is unchanged.
    """

    action_id: int
    base_revision_id: int | None | _Unchanged
    fields: dict[str, Any] = field(default_factory=dict)
    category_ids: dict[int, list[int]] | None = None
    responsible_parties: list[ResponsiblePartyChange] | None = None
    contact_persons: list[ContactPersonChange] | None = None
    links: list[LinkChange] | None = None
    attributes: list[AttributeChange] = field(default_factory=list)
    tasks: list[TaskChanges] = field(default_factory=list)
    deleted_task_ids: list[TaskKey] = field(default_factory=list)


@dataclass
class SaveResult:
    revisions: list[Revision[Action]]
    outdated_action_ids: list[int]


def save_action_changes(
    user: User, plan: Plan, changes: Sequence[ActionChanges], error_keys: Sequence[str] | None = None
) -> SaveResult:
    """
    Save the changes of each action as a new revision of it.

    An action whose latest revision is no longer the one the client loaded is not saved but returned as outdated,
    and the others are saved. Any other error rejects the whole batch.

    Validation errors are keyed by the action's entry in `error_keys`, or by its ID, then by the field.
    """
    writer = _DraftWriter(user, plan)
    result = SaveResult(revisions=[], outdated_action_ids=[])
    with transaction.atomic():
        actions = Action.objects.filter(plan=plan, pk__in=[c.action_id for c in changes]).select_for_update().order_by('pk')
        actions_by_id = {action.pk: action for action in actions}
        for index, action_changes in enumerate(changes):
            action = actions_by_id.get(action_changes.action_id)
            if action is None:
                raise ValidationError(
                    # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
                    term_gettext('[[T]] %(id)d does not exist in this plan.', plan) % {'id': action_changes.action_id}
                )
            base_revision_id = action_changes.base_revision_id
            if base_revision_id is not UNCHANGED and action.latest_revision_id != base_revision_id:
                result.outdated_action_ids.append(action.pk)
                continue
            with errors_under(error_keys[index] if error_keys is not None else str(action.pk)):
                result.revisions.append(writer.save(action, action_changes))
    return result


def keyed_errors(key: str, error: ValidationError) -> ValidationError:
    """Put the errors under `key`, e.g. `12.identifier` for a field error of the action with `key` 12."""
    if not hasattr(error, 'error_dict'):
        return ValidationError({key: error.messages})
    return ValidationError({
        key if field == NON_FIELD_ERRORS else f'{key}.{field}': messages for field, messages in error.message_dict.items()
    })


@contextmanager
def errors_under(key: str) -> Iterator[None]:
    try:
        yield
    except ValidationError as error:
        raise keyed_errors(key, error) from error


class _DraftWriter:
    def __init__(self, user: User, plan: Plan):
        self.user = user
        self.plan = plan
        self.customizations = BuiltInFieldCustomization.for_plan(plan)
        self.seen_identifiers: set[str] = set()
        self._available_ids: dict[str, set[int]] = {}

    def save(self, action: Action, changes: ActionChanges) -> Revision[Action]:
        if not Action.permission_policy().user_can_change(self.user, action):
            raise PermissionDenied(_('You may not change "%(action)s".') % {'action': action})
        draft = self._base_of(action)
        if draft.draft_attributes is None:
            draft.draft_attributes = DraftAttributes()
        self._apply_fields(action, draft, changes.fields)
        if changes.category_ids is not None:
            self._apply_categories(draft, changes.category_ids)
        if changes.responsible_parties is not None:
            with errors_under('responsible_parties'):
                self._apply_responsible_parties(action, draft, changes.responsible_parties)
        if changes.contact_persons is not None:
            with errors_under('contact_persons'):
                self._apply_contact_persons(action, draft, changes.contact_persons)
        if changes.links is not None:
            with errors_under('links'):
                self._apply_links(action, draft, changes.links)
        for attribute_change in changes.attributes:
            with errors_under(f'attribute.{attribute_change.attribute_type_id}'):
                self._apply_attribute(action, draft, attribute_change)
        if changes.tasks or changes.deleted_task_ids:
            with errors_under('tasks'):
                self._apply_tasks(action, draft, changes.tasks, changes.deleted_task_ids)
        return draft.save_revision(user=self.user, log_action=True)

    def _base_of(self, action: Action) -> Action:
        # As the edit form: without moderation, a draft left from when the plan had it is ignored and replaced
        if self.plan.features.enable_moderation_workflow or not action.has_unpublished_changes:
            return action.get_latest_revision_as_object()
        return Action.objects.get(pk=action.pk)

    def _check_field(self, model: type[Model], field_name: str, action: Action) -> None:
        user, plan = self.user, self.plan
        visible = BuiltInFieldCustomization.is_field_visible_for(user, plan, model, field_name, action, self.customizations)
        editable = BuiltInFieldCustomization.is_field_editable_by(user, plan, model, field_name, action, self.customizations)
        if not (visible and editable):
            raise PermissionDenied(_('You may not change the field "%(field)s".') % {'field': field_name})

    def _apply_fields(self, action: Action, draft: Action, fields: dict[str, Any]) -> None:
        features = self.plan.features
        unavailable = {
            'identifier': not features.has_action_identifiers or self.plan.actions_locked,
            'official_name': self.plan.actions_locked,
            'lead_paragraph': not features.has_action_lead_paragraph,
            'primary_org': not features.has_action_primary_orgs and fields.get('primary_org') is not None,
        }
        for field_name, value in fields.items():
            with errors_under(field_name):
                self._apply_field(action, draft, field_name, value, unavailable=unavailable.get(field_name, False))

    def _apply_field(self, action: Action, draft: Action, field_name: str, value: Any, unavailable: bool) -> None:
        if field_name not in ACTION_FIELDS or unavailable:
            raise ValidationError(_('The field "%(field)s" cannot be changed here.') % {'field': field_name})
        if field_name in ADMIN_ONLY_ACTION_FIELDS and not self.user.is_general_admin_for_plan(self.plan):
            raise PermissionDenied(_('You may not change the field "%(field)s".') % {'field': field_name})
        self._check_field(Action, field_name, action)
        if field_name == 'status':
            draft.status = None if value is None else self._get_plan_object(self.plan.action_statuses.all(), value)
        elif field_name == 'implementation_phase':
            draft.implementation_phase = (
                None if value is None else self._get_plan_object(self.plan.action_implementation_phases.all(), value)
            )
        elif field_name == 'primary_org':
            self._apply_primary_org(draft, value)
        else:
            setattr(draft, field_name, clean_if_rich_text(Action, field_name, value))
        if field_name == 'identifier':
            self._check_identifier_unique(str(value), action)

    def _apply_primary_org(self, draft: Action, pk: int | None) -> None:
        if pk is not None and pk != draft.primary_org_id and pk not in self._get_available_ids('organizations'):
            raise ValidationError(_('%(id)d is not available in this plan.') % {'id': pk})
        draft.primary_org_id = pk

    def _apply_links(self, action: Action, draft: Action, links: list[LinkChange]) -> None:
        self._check_field(Action, 'links', action)
        rows = []
        for order, link in enumerate(links):
            row = ActionLink(action=draft, url=link.url, title=link.title, order=order)
            row.clean_fields(exclude=['action', 'i18n'])
            rows.append(row)
        draft.links.set(rows)

    def _get_plan_object(self, qs: Any, pk: int) -> Any:
        obj = qs.filter(pk=pk).first()
        if obj is None:
            raise ValidationError(_('%(pk)s is not available in this plan.') % {'pk': pk})
        return obj

    def _check_identifier_unique(self, identifier: str, action: Action) -> None:
        taken = self.plan.actions.filter(identifier=identifier).exclude(pk=action.pk).exists()
        if taken or identifier in self.seen_identifiers:
            raise ValidationError(_('Identifier already exists'))
        self.seen_identifiers.add(identifier)

    def _apply_categories(self, draft: Action, category_ids: dict[int, list[int]]) -> None:
        category_types = {ct.pk: ct for ct in self.plan.category_types.all()}
        for type_id, ids in category_ids.items():
            with errors_under(f'category_type.{type_id}'):
                self._apply_category_type(draft, category_types.get(type_id), type_id, ids)

    def _apply_category_type(self, draft: Action, ct: CategoryType | None, type_id: int, ids: list[int]) -> None:
        if ct is None or not ct.usable_for_actions or not ct.editable_for_actions:
            raise ValidationError(_('Category type %(id)d cannot be changed here.') % {'id': type_id})
        if not ct.is_instance_editable_by(self.user, self.plan, None):
            raise PermissionDenied(_('You may not change the categories of type "%(type)s".') % {'type': ct})
        if ct.select_widget == ct.SelectWidget.SINGLE and len(ids) > 1:
            raise ValidationError(_('Only one category of type "%(type)s" can be chosen.') % {'type': ct})
        categories = list(ct.categories.filter(pk__in=ids))
        if len(categories) != len(set(ids)):
            raise ValidationError(_('A category does not belong to the type "%(type)s".') % {'type': ct})
        draft.set_categories(ct, list[Category | int](categories), save=False)

    def _apply_responsible_parties(self, action: Action, draft: Action, parties: list[ResponsiblePartyChange]) -> None:
        self._check_field(Action, 'responsible_parties', action)
        target = [(p.organization_id, p.role or None) for p in parties]
        self._apply_roles(
            action,
            draft,
            'responsible_parties',
            target,
            available_ids=self._get_available_ids('organizations'),
            editable_roles=self.user.get_editable_responsible_party_roles(action),
        )

    def _apply_contact_persons(self, action: Action, draft: Action, persons: list[ContactPersonChange]) -> None:
        self._check_field(Action, 'contact_persons', action)
        target = [(p.person_id, p.role) for p in persons]
        self._apply_roles(
            action,
            draft,
            'contact_persons',
            target,
            available_ids=self._get_available_ids('persons'),
            editable_roles=self.user.get_editable_contact_person_roles(action),
        )

    def _apply_roles(
        self,
        action: Action,
        draft: Action,
        relation_name: Literal['responsible_parties', 'contact_persons'],
        target: Sequence[tuple[int, str | None]],
        available_ids: set[int],
        editable_roles: Any,
    ) -> None:
        model: type[ActionResponsibleParty | ActionContactPerson]
        if relation_name == 'responsible_parties':
            model, fk_attname = ActionResponsibleParty, 'organization_id'
        else:
            model, fk_attname = ActionContactPerson, 'person_id'
        allowed_roles = model.get_roles()
        manager = getattr(draft, relation_name)
        existing = {getattr(row, fk_attname): row for row in manager.all()}
        seen: set[int] = set()
        for target_id, role in target:
            if role not in allowed_roles:
                raise ValidationError(_('%(role)s is not a valid role.') % {'role': role})
            if target_id in seen:
                raise ValidationError(_('%(id)d occurs more than once.') % {'id': target_id})
            seen.add(target_id)
            if target_id not in available_ids:
                raise ValidationError(_('%(id)d is not available in this plan.') % {'id': target_id})

        old_by_role: dict[str | None, set[int]] = {}
        for target_id, row in existing.items():
            old_by_role.setdefault(row.role, set()).add(target_id)
        new_by_role: dict[str | None, set[int]] = {}
        for target_id, role in target:
            new_by_role.setdefault(role, set()).add(target_id)
        changed_roles = [r for r in old_by_role.keys() | new_by_role.keys() if old_by_role.get(r) != new_by_role.get(r)]
        forbidden = [r for r in changed_roles if r not in editable_roles]
        if forbidden:
            raise PermissionDenied(
                _('You do not have permission to change the role "%(role)s" on "%(action)s".')
                % {'role': forbidden[0], 'action': action}
            )

        rows = []
        for order, (target_id, role) in enumerate(target):
            row = existing.get(target_id) or model(**{fk_attname: target_id})
            row.role = role  # type: ignore[assignment]
            row.order = order
            rows.append(row)
        manager.set(rows)

    def _get_available_ids(self, kind: Literal['organizations', 'persons']) -> set[int]:
        ids = self._available_ids.get(kind)
        if ids is not None:
            return ids
        if kind == 'organizations':
            ids = set(Organization.objects.qs.available_for_plan(self.plan).values_list('pk', flat=True))
        else:
            ids = set(Person.objects.qs.available_for_plan(self.plan, include_contact_persons=True).values_list('pk', flat=True))
        self._available_ids[kind] = ids
        return ids

    def _apply_attribute(self, action: Action, draft: Action, change: AttributeChange) -> None:
        attribute_type = next(
            (at for at in action.get_editable_attribute_types(self.user) if at.instance.pk == change.attribute_type_id),
            None,
        )
        if attribute_type is None:
            if any(at.instance.pk == change.attribute_type_id for at in Action.get_attribute_types_for_plan(self.plan)):
                raise PermissionDenied(_('You may not change this field.'))
            raise ValidationError(_('Attribute type %(id)d does not exist in this plan.') % {'id': change.attribute_type_id})
        assert draft.draft_attributes is not None
        current = attribute_type.get_draft_value(draft.draft_attributes)
        committed = attribute_type.get_attributes(action).first() if current is None else None
        value = _build_attribute_value(attribute_type, change, current, committed)
        draft.draft_attributes.update(attribute_type, value)

    def _apply_tasks(self, action: Action, draft: Action, changes: list[TaskChanges], deleted_ids: list[TaskKey]) -> None:
        self._check_field(Action, 'tasks', action)
        tasks_by_id = keyed_tasks(draft.tasks.all())
        for task_id in deleted_ids:
            if tasks_by_id.pop(task_id, None) is None:
                raise ValidationError(_('Task %(id)s does not belong to "%(action)s".') % {'id': task_id, 'action': action})
        tasks = list(tasks_by_id.values())
        for task_changes in changes:
            if task_changes.task_id is None:
                task = ActionTask(action=draft)
                tasks.append(task)
            else:
                existing_task = tasks_by_id.get(task_changes.task_id)
                if existing_task is None:
                    raise ValidationError(
                        _('Task %(id)s does not belong to "%(action)s".') % {'id': task_changes.task_id, 'action': action}
                    )
                task = existing_task
            self._apply_task_changes(action, task, task_changes)
        draft.tasks.set(tasks)

    def _apply_task_changes(self, action: Action, task: ActionTask, changes: TaskChanges) -> None:
        previous_completed_at = task.completed_at
        for field_name, value in changes.fields.items():
            if field_name not in TASK_FIELDS:
                raise ValidationError(_('The field "%(field)s" cannot be changed here.') % {'field': field_name})
            self._check_field(ActionTask, field_name, action)
            setattr(task, field_name, clean_if_rich_text(ActionTask, field_name, value))
        if changes.responsible_party_ids is not None:
            self._apply_task_assignments(action, task, 'responsible_parties', changes.responsible_party_ids)
        if changes.contact_person_ids is not None:
            self._apply_task_assignments(action, task, 'contact_persons', changes.contact_person_ids)
        task.full_clean()
        if task.completed_at != previous_completed_at:
            error = get_task_completion_date_error(task.completed_at, self.plan)
            if error is not None:
                raise ValidationError({'completed_at': error})

    def _apply_task_assignments(
        self, action: Action, task: ActionTask, relation_name: TaskAssignmentRelation, ids: list[int]
    ) -> None:
        model: type[ActionTaskResponsibleParty | ActionTaskContactPerson]
        if relation_name == 'responsible_parties':
            model, fk_attname, available = ActionTaskResponsibleParty, 'organization_id', self._get_available_ids('organizations')
        else:
            model, fk_attname, available = ActionTaskContactPerson, 'person_id', self._get_available_ids('persons')
        if len(set(ids)) != len(ids):
            raise ValidationError(_('An assignee occurs more than once.'))
        manager = getattr(task, relation_name)
        existing = {getattr(row, fk_attname): row for row in manager.all()}
        if set(ids) == set(existing):
            return
        if not self.plan.features.has_action_task_assignees:
            raise ValidationError(_('Tasks have no assignees in this plan.'))
        self._check_field(ActionTask, relation_name, action)
        unavailable = [pk for pk in ids if pk not in available and pk not in existing]
        if unavailable:
            raise ValidationError(_('%(id)d is not available in this plan.') % {'id': unavailable[0]})
        manager.set([existing.get(pk) or model(**{fk_attname: pk}) for pk in ids])


def _build_attribute_value(
    attribute_type: AttributeType[Any],
    change: AttributeChange,
    current: AttributeValue | None,
    committed: Any,
) -> AttributeValue:
    Format = AttributeTypeModel.AttributeFormat
    builders = {
        Format.ORDERED_CHOICE: _build_choice_value,
        Format.UNORDERED_CHOICE: _build_choice_value,
        Format.OPTIONAL_CHOICE_WITH_TEXT: _build_choice_with_text_value,
        Format.TEXT: _build_text_value,
        Format.RICH_TEXT: _build_text_value,
        Format.NUMERIC: _build_numeric_value,
        Format.CATEGORY_CHOICE: _build_category_choice_value,
    }
    builder = builders.get(Format(attribute_type.instance.format))
    if builder is None:
        raise ValidationError(_('This field cannot be changed here.'))
    return builder(attribute_type.instance, change, current, committed)


def _build_choice_value(
    instance: AttributeTypeModel, change: AttributeChange, current: AttributeValue | None, committed: Any
) -> AttributeValue:
    if change.choice_id is UNCHANGED:
        raise ValidationError(_('A choice is required.'))
    current_choice = _current_choice_id(current, committed)
    return OrderedChoiceAttributeValue(_get_choice_option(instance, change.choice_id, current_choice))


def _build_choice_with_text_value(
    instance: AttributeTypeModel, change: AttributeChange, current: AttributeValue | None, committed: Any
) -> AttributeValue:
    current_choice = _current_choice_id(current, committed)
    option_id = current_choice if change.choice_id is UNCHANGED else change.choice_id
    option = _get_choice_option(instance, option_id, current_choice)
    text_vals = _current_text_vals(instance, current, committed)
    if change.text is not UNCHANGED:
        text_vals['text'] = clean_rich_text(change.text or '')
    return OptionalChoiceWithTextAttributeValue(option, text_vals)


def _build_text_value(
    instance: AttributeTypeModel, change: AttributeChange, current: AttributeValue | None, committed: Any
) -> AttributeValue:
    if change.text is UNCHANGED:
        raise ValidationError(_('A text is required.'))
    text = change.text or ''
    text_vals = _current_text_vals(instance, current, committed)
    is_rich_text = instance.format == AttributeTypeModel.AttributeFormat.RICH_TEXT
    text_vals['text'] = clean_rich_text(text) if is_rich_text else text
    return GenericTextAttributeAttributeValue(text_vals)


def _build_numeric_value(
    instance: AttributeTypeModel,
    change: AttributeChange,
    current: AttributeValue | None,
    committed: Any,
) -> AttributeValue:
    if change.value is UNCHANGED:
        raise ValidationError(_('A number is required.'))
    if change.value is not None and not math.isfinite(change.value):
        raise ValidationError(_('Enter a number.'))
    return NumericAttributeValue(change.value)


def _build_category_choice_value(
    instance: AttributeTypeModel,
    change: AttributeChange,
    current: AttributeValue | None,
    committed: Any,
) -> AttributeValue:
    if change.category_ids is UNCHANGED:
        raise ValidationError(_('Categories are required.'))
    categories = Category.objects.filter(type=instance.attribute_category_type, pk__in=change.category_ids)
    if categories.count() != len(set(change.category_ids)):
        raise ValidationError(_('A category does not belong to the type of this field.'))
    return CategoryChoiceAttributeValue(categories)


def _current_choice_id(current: AttributeValue | None, committed: Any) -> int | None:
    if isinstance(current, OrderedChoiceAttributeValue | OptionalChoiceWithTextAttributeValue):
        return current.option.pk if current.option else None
    if committed is not None:
        return committed.choice_id
    return None


def _get_choice_option(instance: AttributeTypeModel, option_id: int | None, current_id: int | None) -> Any:
    if option_id is None:
        return None
    option = instance.choice_options.filter(pk=option_id).first()
    if option is None:
        raise ValidationError(_('The choice does not belong to this field.'))
    if not option.is_active and option.pk != current_id:
        raise ValidationError(_('This choice option is archived and cannot be selected as a new value.'))
    return option


def _current_text_vals(instance: AttributeTypeModel, current: AttributeValue | None, committed: Any) -> dict[str, str]:
    if isinstance(current, GenericTextAttributeAttributeValue | OptionalChoiceWithTextAttributeValue):
        return dict(current.text_vals)
    keys = ['text', *(f'text_{convert_language_code(lang, "modeltrans")}' for lang in instance.other_languages)]
    if committed is None:
        return dict.fromkeys(keys, '')
    return {key: getattr(committed, key, None) or '' for key in keys}


def clean_rich_text(text: str, rich_text_field: RichTextField[Any, Any] | None = None) -> str:
    if rich_text_field is None:
        rich_text_field = cast('RichTextField[Any, Any]', AttributeRichText._meta.get_field('text'))
    compatible = make_editor_compatible(text, rich_text_field) or ''
    if '<' not in compatible:
        return compatible
    # As the editor would save it, which drops the markup it does not support, such as scripts and event handlers
    converter = _rich_text_converter(rich_text_field)
    return converter.to_database_format(converter.from_database_format(compatible))


@cache
def _rich_text_converter(rich_text_field: RichTextField[Any, Any]) -> ContentstateConverter:
    return get_rich_text_editor_widget(rich_text_field.editor, features=rich_text_field.features).converter


def clean_if_rich_text(model: type[Model], field_name: str, value: Any) -> Any:
    model_field = model._meta.get_field(field_name)
    if value is None or not isinstance(model_field, RichTextField):
        return value
    return clean_rich_text(value, model_field)
