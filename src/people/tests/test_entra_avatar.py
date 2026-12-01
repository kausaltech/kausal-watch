from __future__ import annotations

import io
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest import mock

import pytest
import requests
from PIL import Image

from kausal_common.auth import pipeline

from people.tests.factories import PersonFactory

if TYPE_CHECKING:
    from people.models import Person

pytestmark = pytest.mark.django_db

AZURE_BACKEND = SimpleNamespace(name='azure_ad')


def _response(status: int, content: bytes = b'') -> requests.Response:
    res = requests.Response()
    res.status_code = status
    res._content = content
    res.url = 'https://graph.microsoft.com/v1.0/me/photo'
    return res


def _metadata(etag: str) -> requests.Response:
    return _response(200, json.dumps({'@odata.mediaEtag': etag}).encode())


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new('RGB', (8, 8), 'red').save(buf, 'JPEG')
    return buf.getvalue()


def _run(person: Person, graph_responses: list[requests.Response]) -> mock.MagicMock:
    """Run the pipeline step with Graph returning `graph_responses` in order; return the graph_get mock."""
    user = person.user
    assert user is not None
    with (
        mock.patch('kausal_common.auth.msgraph._get_token', return_value='token'),
        mock.patch('kausal_common.auth.msgraph.graph_get', side_effect=graph_responses) as graph_get,
    ):
        pipeline.update_avatar(AZURE_BACKEND, {}, user)
    return graph_get


def test_stores_entra_photo_on_person():
    person = PersonFactory.create()

    _run(person, [_metadata('etag-1'), _response(200, _jpeg())])

    person.refresh_from_db()
    assert person.image
    assert person.image_msgraph_etag == 'etag-1'


def test_unchanged_etag_skips_download():
    person = PersonFactory.create()
    _run(person, [_metadata('etag-1'), _response(200, _jpeg())])
    person.refresh_from_db()

    graph_get = _run(person, [_metadata('etag-1')])

    assert [c.args[0] for c in graph_get.call_args_list] == ['me/photo']


@pytest.mark.parametrize('status', [401, 404])
def test_unavailable_photo_is_not_reported(status: int):
    person = PersonFactory.create()

    with mock.patch.object(pipeline, 'capture_exception') as capture:
        _run(person, [_response(status)])

    capture.assert_not_called()
    person.refresh_from_db()
    assert not person.image


def test_other_graph_errors_are_reported():
    person = PersonFactory.create()

    with mock.patch.object(pipeline, 'capture_exception') as capture:
        _run(person, [_response(500)])

    capture.assert_called_once()
    assert isinstance(capture.call_args.args[0], requests.HTTPError)


def test_image_not_from_entra_is_kept():
    person = PersonFactory.create()
    person.set_avatar(_jpeg())  # e.g. Gravatar; no ETag
    person.refresh_from_db()
    original = person.image.name

    graph_get = _run(person, [])

    graph_get.assert_not_called()
    person.refresh_from_db()
    assert person.image.name == original


def test_other_backends_are_ignored():
    person = PersonFactory.create()
    assert person.user is not None
    with mock.patch('kausal_common.auth.msgraph.graph_get') as graph_get:
        pipeline.update_avatar(SimpleNamespace(name='google-openidconnect'), {}, person.user)
    graph_get.assert_not_called()
