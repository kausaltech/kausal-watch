from __future__ import annotations

import logging
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from django.core.exceptions import FieldDoesNotExist
from django.utils import translation
from modeltrans.translator import get_i18n_field
from wagtail.search.backends.elasticsearch8 import (
    Elasticsearch8AutocompleteQueryCompiler,
    Elasticsearch8Index,
    Elasticsearch8SearchBackend,
    Elasticsearch8SearchQueryCompiler,
    Elasticsearch8SearchResults,
)

from elasticsearch import dsl as es_dsl
from elasticsearch.dsl.types import LikeDocument
from modelsearch import index
from modelsearch.backends.base import FilterFieldError
from modelsearch.backends.database.postgres.postgres import PostgresSearchAtomicRebuilder, PostgresSearchBackend
from modelsearch.backends.elasticsearch8 import Elasticsearch8Mapping
from modelsearch.backends.elasticsearchbase import ElasticsearchAtomicIndexRebuilder, ElasticsearchIndexRebuilder

from aplans.context_vars import ctx_request, get_admin_cache, has_admin_cache

from search.context import set_index_language

if TYPE_CHECKING:
    from collections.abc import Generator
    from types import TracebackType

    from django.db.models import Model, QuerySet
    from django.db.transaction import Atomic

    from elasticsearch.dsl.response.hit import Hit

    from actions.models.plan import Plan

logger = logging.getLogger(__name__)


class WatchMapping(Elasticsearch8Mapping):
    edgengram_analyzer_config = {
        'analyzer': 'edgengram_analyzer',
        'search_analyzer': 'standard',
    }


class WatchSearchIndex(Elasticsearch8Index):
    def add_items[ModelT: Model](self, model: type[ModelT], items: list[ModelT]):
        return super().add_items(model, items)


class WatchSearchRebuilder(ElasticsearchIndexRebuilder):
    def start(self):
        self.lang_context = set_index_language(self.index.backend.language_code)
        self.lang_context.__enter__()
        return super().start()

    def finish(self):
        super().finish()
        self.lang_context.__exit__(None, None, None)


class WatchSearchAtomicRebuilder(ElasticsearchAtomicIndexRebuilder):
    def start(self):
        self.lang_context = set_index_language(self.index.backend.language_code)
        self.lang_context.__enter__()
        return super().start()

    def finish(self):
        super().finish()
        self.lang_context.__exit__(None, None, None)


class M2MFilterFieldCompilerMixin:
    """
    Let a plain ``FilterField`` serve a filter that spans an M2M through table.

    modelsearch resolves such a filter by walking the query's joins and expects a
    ``RelatedFields`` entry for each of them, so ``Indicator.objects.filter(plans__in=...)``
    is rejected even though ``FilterField('plans')`` indexes exactly those ids.
    """

    queryset: QuerySet

    def _get_filter_field_path_for_column(self, column) -> list[index.BaseField]:
        try:
            return super()._get_filter_field_path_for_column(column)  # type: ignore[misc]
        except FilterFieldError:
            field = self._get_m2m_filter_field_for_column(column)
            if field is None:
                raise
            return [field]

    def _get_m2m_filter_field_for_column(self, column) -> index.FilterField | None:
        model = self.queryset.model
        for search_field in model.get_search_fields():
            if not isinstance(search_field, index.FilterField):
                continue
            try:
                m2m_field = model._meta.get_field(search_field.field_name)
            except FieldDoesNotExist:
                continue
            if not m2m_field.many_to_many:
                continue
            if column.target.model is m2m_field.remote_field.through and column.target.name == m2m_field.m2m_reverse_field_name():
                return search_field
        return None


class WatchSearchQueryCompiler(M2MFilterFieldCompilerMixin, Elasticsearch8SearchQueryCompiler):
    pass


class WatchAutocompleteQueryCompiler(M2MFilterFieldCompilerMixin, Elasticsearch8AutocompleteQueryCompiler):
    pass


def es_results_from_hits[M: Model](hits: list[dict[str, Any]], qs: QuerySet[M], score_field: str | None = None) -> Generator[M]:
    """Yield Django model instances from a page of hits returned by Elasticsearch."""

    pks = [hit['fields']['pk'][0] for hit in hits]
    scores = {str(hit['fields']['pk'][0]): hit['_score'] for hit in hits}
    highlights = {str(hit['fields']['pk'][0]): hit.get('highlight', {}).get('_all_text', None) for hit in hits}
    results: dict[str, M | None] = {str(pk): None for pk in pks}
    for obj in qs.filter(pk__in=pks):
        results[str(obj.pk)] = obj
        if score_field:
            setattr(obj, score_field, scores.get(str(obj.pk)))
        setattr(obj, '_highlights', highlights.get(str(obj.pk)))  # noqa: B010

    # Yield results in order given by Elasticsearch
    for pk in pks:
        result = results[str(pk)]
        if result:
            yield result


def es_results_from_more_like_this[M: Model](hits: list[Hit], qs: QuerySet[M], score_field: str | None = None) -> Generator[M]:
    """Yield Django model instances from a page of hits returned by Elasticsearch."""

    pks = [hit.pk for hit in hits]
    scores = {str(hit.pk): hit.meta.score for hit in hits}
    results: dict[str, M | None] = {str(pk): None for pk in pks}
    for obj in qs.filter(pk__in=pks):
        results[str(obj.pk)] = obj
        if score_field:
            setattr(obj, score_field, scores.get(str(obj.pk)))

    for pk in pks:
        result = results[str(pk)]
        if result:
            yield result


class WatchSearchResults(Elasticsearch8SearchResults):
    _score_field: str | None

    def _backend_do_search(self, body, **kwargs):  # noqa: ANN202
        return super()._backend_do_search(body, **kwargs)

    def _get_es_body(self, for_count=False) -> dict[str, Any]:
        body = super()._get_es_body(for_count)
        if not for_count:
            body['highlight'] = {
                'pre_tags': ['<em>'],
                'post_tags': ['</em>'],
                'fields': {'_all_text': {}},
                'require_field_match': False,
            }
        return body

    def _get_results_from_hits(self, hits) -> Generator[Model]:
        """Yield Django model instances from a page of hits returned by Elasticsearch."""

        yield from es_results_from_hits(hits, self.query_compiler.queryset, self._score_field)


class WatchSearchBackend(Elasticsearch8SearchBackend):
    query_compiler_class = WatchSearchQueryCompiler
    index_class = WatchSearchIndex
    basic_rebuilder_class = WatchSearchRebuilder
    autocomplete_query_compiler_class = WatchAutocompleteQueryCompiler
    atomic_rebuilder_class = WatchSearchAtomicRebuilder
    results_class = WatchSearchResults
    mapping_class = WatchMapping
    settings = deepcopy(Elasticsearch8SearchBackend.settings)
    # Remove asciifolding from filters to retain umlauts and other non-ascii characters
    # FIXME: This is not working as expected.
    # settings['settings']['analysis']['analyzer']['edgengram_analyzer']['filter'] = ['edgengram']

    def __init__(self, params: dict[str, Any]):
        self.language_code = params.pop('LANGUAGE_CODE')
        super().__init__(params)

    def autocomplete(self, query, model_or_queryset, fields=None, operator=None, order_by_relevance=True):
        return super().autocomplete(query, model_or_queryset, fields, operator, order_by_relevance)

    def more_like_this[M: Model](self, obj: M, qs: QuerySet[M]):
        index = self.get_index_for_model(type(obj))
        s = es_dsl.Search(using=self.es).index(index.name)
        like = LikeDocument(_index=index.name, _id=str(obj.pk))
        s = s.query(es_dsl.query.MoreLikeThis(fields=['_all_text'], like=[like]))
        s = s.source(['pk'])
        resp = s.execute()
        hits = resp.hits
        return es_results_from_more_like_this(hits, qs, score_field='relevance')


SearchBackend = WatchSearchBackend


def get_search_backend(language=None) -> WatchSearchBackend | None:
    from modelsearch.backends import (
        get_search_backend as modelsearch_get_search_backend,
    )
    from modelsearch.conf import get_app_config

    if language is None:
        language = translation.get_language()
    backend_name = 'default-%s' % language
    if backend_name not in get_app_config().get_search_backend_config():
        return None
    return modelsearch_get_search_backend(backend_name)


class ModeltransFieldProxy(index.SearchField):
    def __init__(self, field_name, original_field, **kwargs):  # pyright: ignore[reportMissingSuperCall]
        self.field_name = field_name
        self.original_field = original_field

    def value_from_object(self, obj):
        lang = translation.get_language()
        trans_field_name = f'{self.field_name}_i18n'
        for field in obj._meta.get_field('i18n').get_translated_fields():
            field_name = field.get_field_name()
            if (
                field.original_field == self.original_field
                and '_i18n' not in field_name
                and getattr(obj, field_name) is not None
                and field.get_language()[0:2].lower() == lang
            ):
                trans_field_name = field_name
        return getattr(obj, trans_field_name)

    def get_internal_type(self):
        return 'CharField'

    def __getattr__(self, name: str, /):
        return getattr(self.original_field, name)


def get_modeltrans_field(search_field: index.SearchField | index.AutocompleteField, cls: Model):
    i18n_field = get_i18n_field(cls)
    original_field = super(type(search_field), search_field).get_field(cls)  # pyright: ignore[reportArgumentType]
    if i18n_field is None or search_field.field_name not in i18n_field.fields:
        return original_field
    return ModeltransFieldProxy(search_field.field_name, original_field)


class TranslatedSearchField(index.SearchField):
    def get_field(self, cls):
        return get_modeltrans_field(self, cls)


class TranslatedAutocompleteField(index.AutocompleteField):
    def get_field(self, cls):
        return get_modeltrans_field(self, cls)


class WatchPostgresAtomicRebuilder(PostgresSearchAtomicRebuilder):
    """
    Atomic rebuilder whose transaction can be closed when the rebuild fails.

    The upstream rebuilder enters its transaction in `start()` and leaves it only in
    `finish()`, which the `update_index` command does not call when indexing raises. The
    only other way out is `__del__`, which does not run while the failed task's exception
    is still referenced, and which runs a query that fails if the connection was lost. A
    Celery worker is then stuck inside the transaction and every later task fails with
    "Cannot open a new connection in an atomic block". Call `abort_open_rebuilds()` when
    the rebuild fails to roll the transaction back instead.
    """

    transaction: Atomic
    transaction_opened: bool

    def start(self):
        # Before entering the transaction, so that a failure while starting is covered too
        _open_rebuilders.append(self)
        return super().start()

    def finish(self):
        super().finish()
        _open_rebuilders.remove(self)

    def abort(
        self, exc_type: type[BaseException] | None, exc_value: BaseException | None, traceback: TracebackType | None
    ) -> None:
        """Roll back the rebuild after it failed with the given exception."""
        # The signature follows `sys.exc_info()`, so that a command that calls `abort()`
        # on failure can use this rebuilder as well.
        if self in _open_rebuilders:
            _open_rebuilders.remove(self)
        if not self.transaction_opened:
            return
        # Also keeps `__del__` from trying to finish the rebuild later on
        self.transaction_opened = False
        self.transaction.__exit__(exc_type, exc_value, traceback)


_open_rebuilders: list[WatchPostgresAtomicRebuilder] = []


def abort_open_rebuilds(exc: BaseException) -> None:
    """Roll back the transactions of the index rebuilds that `exc` interrupted."""
    while _open_rebuilders:
        _open_rebuilders[-1].abort(type(exc), exc, exc.__traceback__)


class WatchPostgresSearchBackend(PostgresSearchBackend):
    atomic_rebuilder_class = WatchPostgresAtomicRebuilder


class WatchDefaultSearchBackend(WatchPostgresSearchBackend):
    """Search backend that forwards requests to the appropriate language backend."""

    def _get_admin_plan(self) -> Plan | None:
        try:
            request = ctx_request.get()
        except LookupError:
            return None
        if not has_admin_cache(request):
            return None
        admin_cache = get_admin_cache(request)
        return admin_cache.plan

    def _get_current_language_backend(self) -> WatchSearchBackend | None:
        lang = translation.get_language()
        assert lang is not None
        lang = lang.split('-')[0]
        return get_search_backend(lang)

    def get_language_backend(self) -> WatchSearchBackend | None:
        admin_plan = self._get_admin_plan()
        if admin_plan is None:
            return self._get_current_language_backend()
        lang = admin_plan.primary_language.split('-')[0]
        return get_search_backend(lang)

    def autocomplete(self, query, queryset, fields=None, operator=None, order_by_relevance=True):
        lang_backend = self.get_language_backend()
        if lang_backend is None:
            return super().autocomplete(query, queryset, fields, operator, order_by_relevance)
        res = lang_backend.autocomplete(query, queryset, fields, operator, order_by_relevance)
        return res

    def search(self, query, queryset, fields=None, operator=None, order_by_relevance=True):
        lang_backend = self.get_language_backend()
        if lang_backend is None:
            return super().search(query, queryset, fields, operator, order_by_relevance)
        return lang_backend.search(query, queryset, fields, operator, order_by_relevance)
