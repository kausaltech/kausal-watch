"""Keep report templates free of fields whose chosen attribute or category type has been deleted."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.db.models.signals import post_delete

from loguru import logger

from reports.utils import remove_fields_with_missing_choosers

if TYPE_CHECKING:
    from actions.models.attributes import AttributeType
    from actions.models.category import CategoryType

logger = logger.bind(name='reports.signals')


def remove_dangling_report_fields(report_type_pk: int) -> int:
    """
    Remove the fields of the report template whose chosen attribute or category type no longer exists; return how many.

    Runs in a transaction of its own that locks only the template and reads its fields under the lock, so that it
    neither overwrites a concurrent edit or cleanup nor can deadlock with them or with deletions.
    """
    from reports.models import ReportType

    with transaction.atomic():
        report_type = ReportType.objects.select_for_update().filter(pk=report_type_pk).first()
        if report_type is None:
            return 0
        removed = remove_fields_with_missing_choosers(report_type)
        if removed:
            report_type.save(update_fields=['fields'])
    if removed:
        logger.info(f'Removed {removed} fields with deleted choices from {report_type}')
    return removed


def remove_report_fields_choosing(plan_id: int, chooser_key: str, pk: int) -> None:
    """
    Remove the fields of the plan's report templates whose `chooser_key` chooser has chosen the deleted object `pk`.

    Runs once the deletion has been committed, so the deletion itself, e.g. of a whole plan, takes no locks on
    templates. A template saved concurrently with the deletion is checked again after its own commit (see
    `ReportTypeForm.save`), so the cleanup needs to see only the templates committed by now.
    """
    from reports.models import ReportType

    # The fields are stored as JSON text. Narrow down to the templates that mention the object in the database, so
    # that a cascade deleting many types doesn't load every template once per type.
    candidates = ReportType.objects.filter(plan_id=plan_id, fields__regex=rf'"{chooser_key}":\s*{pk}[^0-9]')
    for report_type_pk in list(candidates.values_list('pk', flat=True)):
        remove_dangling_report_fields(report_type_pk)


def _remove_after_commit(plan_id: int, chooser_key: str, pk: int) -> None:
    # A failing cleanup must not fail the deletion, which has been committed by then. Readers skip the fields anyway.
    transaction.on_commit(partial(remove_report_fields_choosing, plan_id, chooser_key, pk), robust=True)


def remove_report_fields_of_category_type(sender: type[CategoryType], instance: CategoryType, **kwargs: Any) -> None:
    _remove_after_commit(instance.plan_id, 'category_type', instance.pk)


def remove_report_fields_of_attribute_type(sender: type[AttributeType], instance: AttributeType, **kwargs: Any) -> None:
    # Only the action attribute types of a plan can be report fields; others are scoped to a category type
    if instance.scope_content_type.model != 'plan':
        return
    _remove_after_commit(instance.scope_id, 'attribute_type', instance.pk)


def register_signal_handlers() -> None:
    from actions.models.attributes import AttributeType
    from actions.models.category import CategoryType

    post_delete.connect(remove_report_fields_of_category_type, sender=CategoryType)
    post_delete.connect(remove_report_fields_of_attribute_type, sender=AttributeType)
