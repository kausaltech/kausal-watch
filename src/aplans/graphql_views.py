from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, override

from django.http import HttpRequest
from strawberry.channels import (
    ChannelsRequest,
)

from kausal_common.deployment import env_bool
from kausal_common.strawberry.views import GraphQLView, GraphQLWSConsumer, SyncGraphQLHTTPConsumer
from kausal_common.testing.graphql import capture_query
from kausal_common.users import user_or_none

from .schema_context import WatchGraphQLContext

if TYPE_CHECKING:
    from django.http.response import HttpResponse
    from strawberry.http import GraphQLRequestData
    from strawberry.http.temporal_response import TemporalResponse
    from strawberry.types import ExecutionResult


GRAPHQL_CAPTURE_QUERIES = env_bool('GRAPHQL_CAPTURE_QUERIES', default=False)


def graphql_capture_query(
    view: WatchGraphQLHTTPConsumer | WatchGraphQLView,
    request: ChannelsRequest | HttpRequest,
    context: WatchGraphQLContext,
    request_data: GraphQLRequestData,
    response: ExecutionResult,
    exec_time: float,
):
    from kausal_common.const import WILDCARD_DOMAINS_HEADER

    from aplans.schema_context import PLAN_DOMAIN_HEADER, PLAN_IDENTIFIER_HEADER

    if not GRAPHQL_CAPTURE_QUERIES:
        return
    headers = [PLAN_IDENTIFIER_HEADER, PLAN_DOMAIN_HEADER, WILDCARD_DOMAINS_HEADER, 'host']
    http_headers = context.get_request_headers()
    instance_id = http_headers.get(PLAN_IDENTIFIER_HEADER.lower())
    if isinstance(view, WatchGraphQLHTTPConsumer):
        assert isinstance(request, ChannelsRequest)
        processed_response = view.process_result(request, response)
        capture_query(context, headers, request_data, processed_response, exec_time, instance_id=instance_id)
    else:
        assert isinstance(request, HttpRequest)
        processed_response = view.process_result(request, response)  # type: ignore[arg-type]
        capture_query(context, headers, request_data, processed_response, exec_time, instance_id=instance_id)


class WatchGraphQLWSConsumer(GraphQLWSConsumer[WatchGraphQLContext]):
    @override
    async def get_context(self, request: GraphQLWSConsumer, response: GraphQLWSConsumer) -> WatchGraphQLContext:
        base_ctx = await self.get_base_context(request, response)
        return WatchGraphQLContext(
            **base_ctx,
        )


class WatchGraphQLHTTPConsumer(SyncGraphQLHTTPConsumer[WatchGraphQLContext]):
    @override
    def execute_single(
        self,
        request: ChannelsRequest,
        request_adapter: Any,
        sub_response: Any,
        context: WatchGraphQLContext,
        root_value: Any,
        request_data: GraphQLRequestData,
    ) -> ExecutionResult:
        start = time.time()
        response = super().execute_single(request, request_adapter, sub_response, context, root_value, request_data)
        graphql_capture_query(self, request, context, request_data, response, (time.time() - start) * 1000)
        return response

    @override
    def get_context(self, request: ChannelsRequest, response: TemporalResponse) -> WatchGraphQLContext:
        base_ctx = self.get_base_context(request, response)
        return WatchGraphQLContext(
            **base_ctx,
        )


class WatchGraphQLView(GraphQLView[WatchGraphQLContext]):
    context_class: type[WatchGraphQLContext] = WatchGraphQLContext

    def __init__(self):
        from .schema import schema

        super().__init__(schema=schema)

    @override
    def execute_single(
        self,
        request: HttpRequest,
        request_adapter: Any,
        sub_response: Any,
        context: WatchGraphQLContext,
        root_value: Any,
        request_data: GraphQLRequestData,
    ) -> ExecutionResult:
        start = time.time()
        response = super().execute_single(request, request_adapter, sub_response, context, root_value, request_data)
        graphql_capture_query(self, request, context, request_data, response, (time.time() - start) * 1000)
        return response

    @override
    def get_context(self, request: HttpRequest, response: HttpResponse) -> WatchGraphQLContext:
        from aplans.cache import WatchObjectCache

        base_ctx = super().get_base_context(request, response)
        context = WatchGraphQLContext(
            **base_ctx,
        )
        user = user_or_none(request.user)
        context.cache = WatchObjectCache(user=user)
        return context
