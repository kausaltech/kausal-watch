"""
Skip search index updates for saves that cannot change what is indexed.

modelsearch updates a model's search index after every save, in every language
backend, while the request waits. Many saves only touch bookkeeping: saving an
action's draft updates only its pointer to the latest revision, and every admin
request bumps its plan's cache timestamp. Re-indexing after these costs more than
a second each without changing the index.

The fields that can change the index are worked out from the model's search
fields. A save whose `update_fields` include none of them is not indexed; any
other save, including a save without `update_fields`, is.
"""

from __future__ import annotations

from functools import cache
from typing import TYPE_CHECKING, Any

from django.core.exceptions import FieldDoesNotExist
from django.db.models.signals import post_save

from modelsearch import index
from modelsearch.signal_handlers import post_save_signal_handler

from aplans.utils import RestrictedVisibilityModel

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.db.models import Model


@cache
def index_update_fields(model: type[Model]) -> frozenset[str] | None:
    """
    Return the fields whose saves can change the model's search index.

    Returns None if any save can: a search field computed from the instance, rather than
    stored in a column, can depend on any field.
    """
    names: set[str] = set()
    for search_field in model.get_search_fields():  # type: ignore[attr-defined]
        try:
            field = model._meta.get_field(search_field.field_name)
        except FieldDoesNotExist:
            return None
        names.add(field.name)
        if attname := getattr(field, 'attname', None):
            names.add(attname)
    # The translated search fields read their translations from here
    if any(field.name == 'i18n' for field in model._meta.get_fields()):
        names.add('i18n')
    # `SearchableModel.get_indexed_objects()` indexes only the public objects of these models
    if issubclass(model, RestrictedVisibilityModel):
        names.add('visibility')
    return frozenset(names)


def post_save_if_indexed_fields(
    sender: type[Model], instance: Model, update_fields: Iterable[str] | None = None, **kwargs: Any
) -> None:
    fields = index_update_fields(sender)
    if update_fields is not None and fields is not None and fields.isdisjoint(update_fields):
        return
    post_save_signal_handler(instance, sender=sender, update_fields=update_fields, **kwargs)


def register_signal_handlers() -> None:
    """Replace modelsearch's save handler on every indexed model; call after modelsearch's."""
    for model in index.get_indexed_models():
        if not getattr(model, 'search_auto_update', True) or index_update_fields(model) is None:
            continue
        post_save.disconnect(post_save_signal_handler, sender=model)
        post_save.connect(post_save_if_indexed_fields, sender=model)
