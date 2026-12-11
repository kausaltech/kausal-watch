from __future__ import annotations

import typing
from datetime import date, datetime
from typing import Any

from django.utils.translation import gettext as _

import sentry_sdk
from loguru import logger

if typing.TYPE_CHECKING:
    from typing import Literal

    from django.db.models import Model

    from kausal_common.users import UserOrAnon

    from aplans.utils import InstancesVisibleForMixin

    from actions.models.plan import Plan

    from .models import Report, ReportType
    from .types import AttributePath, SerializedAttributeVersion, SerializedVersion


def report_label(report: Report) -> str:
    """Name a report together with its template, e.g. "Annual report • 2025"."""
    return _('%(template)s • %(report)s') % {'template': report.type.name, 'report': report.name}


def is_visible_in_full_export(holder: InstancesVisibleForMixin, user: UserOrAnon | None, plan: Plan) -> bool:
    """
    Return whether the values of `holder` (an attribute type or a field customization) go into an export for `user`.

    Contact-person and moderator visibility depends on the action, and the export has no per-cell filtering, so
    values with these levels are only included for plan admins, who see them for every action.
    """
    visible_for = holder.instances_visible_for
    VisibleFor = holder.VisibleFor
    if visible_for == VisibleFor.PUBLIC:
        return True
    if user is None or not user.is_authenticated:
        return False
    if visible_for == VisibleFor.AUTHENTICATED:
        return True
    return user.is_general_admin_for_plan(plan)


def get_attribute_for_type_from_related_objects(
    required_content_type_id: int,
    action_id: int,
    attribute_type_id: int,
    attribute_versions: dict[AttributePath, SerializedAttributeVersion],
) -> SerializedAttributeVersion | None:
    required_attribute_path: AttributePath = (
        required_content_type_id,
        action_id,
        attribute_type_id,
    )
    return attribute_versions.get(required_attribute_path)


def get_related_model_instances_for_action(
    # TODO: this is used in formatters -- see if it needs to be refactored
    match_criterion: tuple[str, Any] | None,
    related_objects: dict[str, list[SerializedVersion]],
    desired_model: type[Model] | Literal['self'] | Any | None,
):
    match_key = None
    match_value = None
    if match_criterion is not None:
        match_key, match_value = match_criterion
    if desired_model in (None, 'self') or not isinstance(desired_model, type):
        return []
    model_full_path = f'{desired_model.__module__}.{desired_model.__name__}'
    objects = related_objects.get(model_full_path)
    if objects is None:
        return []
    return [x for x in objects if match_criterion is None or match_value == int(x.data[match_key])]


def group_by_model(serialized_versions: list[SerializedVersion]) -> dict[str, list[SerializedVersion]]:
    result: dict[str, list[SerializedVersion]] = {}
    for version in serialized_versions:
        _cls = version.type
        key = f'{_cls.__module__}.{_cls.__name__}'
        result.setdefault(key, [])
        result[key].append(version)
    return result


type ReportCellValue = str | datetime | date | float | None


# Keys of the choosers in report fields that must point to an existing object
REQUIRED_CHOOSER_KEYS = ('attribute_type', 'category_type')


def usable_report_fields(report_type: ReportType) -> list[Any]:
    """
    Return the fields of the report type, leaving out those whose chosen attribute or category type has been deleted.

    The stream field resolves the id of a deleted object to None, which the fields' formatters cannot handle. The
    fields are stream children whose blocks are report field blocks, which `StreamChild` cannot express.
    """
    fields: list[Any] = []
    for field in report_type.fields or []:
        if field is None:
            continue
        value = field.value
        missing_key = next(
            (key for key in REQUIRED_CHOOSER_KEYS if value is not None and key in value and value[key] is None), None
        )
        if missing_key is None:
            fields.append(field)
            continue
        logger.error(f'Field has NoneType {missing_key} in report type {report_type.name}.')
        sentry_sdk.capture_message(
            f'Skipping report type field whose {missing_key} no longer exists',
            level='warning',
            extras={'report_type_id': report_type.pk, 'field_id': field.id},
        )
    return fields


def remove_fields_with_missing_choosers(report_type: ReportType) -> int:
    """Remove the fields of the report type whose chosen attribute or category type no longer exists; return how many."""
    from wagtail.blocks.stream_block import StreamValue

    from actions.models import AttributeType, CategoryType

    if not report_type.fields:
        return 0
    raw_data = list(report_type.fields.raw_data)
    chooser_models: dict[str, type[AttributeType | CategoryType]] = {
        'attribute_type': AttributeType,
        'category_type': CategoryType,
    }
    existing: dict[str, set[int]] = {}
    for key, model in chooser_models.items():
        chosen = {value[key] for child in raw_data if (value := child.get('value') or {}).get(key) is not None}
        existing[key] = set(model.objects.filter(pk__in=chosen).values_list('pk', flat=True)) if chosen else set()

    def is_dangling(child: dict[str, Any]) -> bool:
        value = child.get('value') or {}
        return any(value.get(key) is not None and value[key] not in existing[key] for key in chooser_models)

    kept = [child for child in raw_data if not is_dangling(child)]
    removed = len(raw_data) - len(kept)
    if removed:
        report_type.fields = StreamValue(report_type.fields.stream_block, kept, is_lazy=True)
    return removed


def get_field_unique_key(field: Any) -> str:
    """
    Generate a unique key for a report field to detect duplicates.

    Different field types need different strategies:
    - attribute fields: use the attribute type's identifier
    - categories fields: use the category type's id
    - other fields: use the block name (they're typically singletons)
    """
    block_name = field.block.name
    # Attribute fields use block name 'attribute' and have an attribute_type in their value
    if block_name == 'attribute' and field.value.get('attribute_type'):
        return f'{block_name}.{field.value["attribute_type"].identifier}'
    if block_name == 'categories' and field.value.get('category_type'):
        category_type = field.value['category_type']
        level = field.value.get('category_level')
        key = f'{block_name}.{category_type.id}'
        if level:
            key = f'{key}.level_{level.id}'
        return key
    return block_name


# These are magic numbers referring to the Excel built-in, non-custom,
# and locale-independent formats for date with or without time. It is used to make
# Excel always display the column in the active locale of the user.
# https://xlsxwriter.readthedocs.io/format.html#format-set-num-format
EXCEL_BUILTIN_NUMBER_FORMAT_FOR_DATES_WHICH_ADAPTS_TO_USER_LOCALE = 14
EXCEL_BUILTIN_NUMBER_FORMAT_FOR_DATETIMES_WHICH_ADAPTS_TO_USER_LOCALE = 22
