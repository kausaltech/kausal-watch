from __future__ import annotations

from django.db import OperationalError, connection

import pytest
from modelsearch.backends.database.postgres.postgres import PostgresIndex

from actions.tasks import update_index
from search.backends import _open_rebuilders

pytestmark = pytest.mark.django_db


def _fail_rebuild(*args, **kwargs):
    raise OperationalError('terminating connection due to administrator command')


@pytest.fixture
def failing_rebuild(monkeypatch):
    # Fails after the rebuilder has opened its transaction, like losing the database
    # connection in the middle of indexing does.
    monkeypatch.setattr(PostgresIndex, 'add_model', _fail_rebuild)


@pytest.mark.parametrize(
    'backend_path',
    [
        pytest.param(None, id='configured-default'),
        pytest.param('search.backends.WatchDefaultSearchBackend', id='with-elasticsearch'),
    ],
)
def test_failed_index_rebuild_closes_its_transaction(settings, failing_rebuild, backend_path) -> None:
    """
    A failed rebuild must not leave its transaction open.

    A worker that runs the task would otherwise fail every task it runs afterwards with
    "Cannot open a new connection in an atomic block".
    """
    if backend_path is not None:
        settings.WAGTAILSEARCH_BACKENDS = {'default': {'BACKEND': backend_path, 'AUTO_UPDATE': False}}
    atomic_blocks_before = len(connection.atomic_blocks)

    # Celery and Sentry hold on to a failed task's exception, and with it the rebuilder,
    # so the rebuilder's own clean-up in `__del__` does not run before the next task.
    with pytest.raises(OperationalError) as excinfo:
        update_index()

    assert len(connection.atomic_blocks) == atomic_blocks_before
    assert excinfo.value is not None


def test_successful_index_rebuild_leaves_nothing_to_abort() -> None:
    atomic_blocks_before = len(connection.atomic_blocks)

    update_index()

    assert len(connection.atomic_blocks) == atomic_blocks_before
    assert _open_rebuilders == []
