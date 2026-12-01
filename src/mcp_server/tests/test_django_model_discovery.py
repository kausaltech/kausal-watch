from __future__ import annotations

from django.apps import apps
from django.contrib.auth.models import AnonymousUser

import httpx
from asgiref.sync import async_to_sync
from starlette.requests import Request

from kausal_common.mcp.django_models import _describe

from mcp_server.server import mcp
from mcp_server.tools import helpers
from users.tests.factories import UserFactory


def test_all_registered_models_can_be_described_without_database_access():
    for model in apps.get_models(include_auto_created=True):
        description = _describe(model)
        description.model_dump_json()
        assert description.model_label == model._meta.label


def test_watch_composes_existing_and_shared_tools():
    tools = {tool.name: tool for tool in async_to_sync(mcp.list_tools)()}
    assert {'list_plans', 'update_action', 'list_django_apps', 'list_django_models', 'describe_django_models'} <= tools.keys()
    assert tools['describe_django_models'].output_schema is not None
    list_plan_annotations = tools['list_plans'].annotations
    assert list_plan_annotations is not None
    assert list_plan_annotations.read_only_hint is True
    assert 'ctx' not in tools['update_action'].parameters['properties']


def test_graphql_context_uses_fastmcp_http_request(monkeypatch):
    request = Request({'type': 'http', 'headers': [], 'user': AnonymousUser()})
    monkeypatch.setattr(helpers, 'get_http_request', lambda: request)
    context = helpers.get_schema_execution_context()
    assert context.request is request
    assert context.user.is_anonymous


def test_discovery_over_stateless_http():
    user = UserFactory.build(is_superuser=True, is_active=True)
    app = mcp.http_app(path='/mcp', stateless_http=True, json_response=True)

    async def authenticated_app(scope, receive, send):
        scope['user'] = user
        await app(scope, receive, send)

    async def check():
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=authenticated_app),
                base_url='http://testserver',
            ) as client,
        ):
            response = await client.post(
                '/mcp',
                headers={'accept': 'application/json, text/event-stream'},
                json={
                    'jsonrpc': '2.0',
                    'id': 1,
                    'method': 'tools/call',
                    'params': {'name': 'describe_django_models', 'arguments': {'model_labels': ['actions.Action']}},
                },
            )
            assert response.status_code == 200
            payload = response.json()
            assert 'error' not in payload
            result = payload['result']
            assert not result.get('isError', False), result
            assert result['structuredContent']['models'][0]['model_label'] == 'actions.Action'
            assert 'actions_action' in result['content'][0]['text']

    async_to_sync(check)()
