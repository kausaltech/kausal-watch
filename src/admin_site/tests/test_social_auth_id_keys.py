from importlib import import_module

from django.apps import apps
from django.db import connection

import pytest
from social_core.exceptions import AuthAssociationError
from social_django.models import UserSocialAuth
from social_django.utils import load_strategy

from kausal_common.auth.backends import AzureADAuth

from admin_site.backends import ADFSOpenIDConnectAuth, SingleTenantSpecificEntraAuth
from users.tests.factories import UserFactory

pytestmark = pytest.mark.django_db

backfill = import_module('social_django.migrations.0020_backfill_id_keys').backfill_id_keys
IDENTITY_PIPELINE = [
    'social_core.pipeline.social_auth.social_uid',
    'social_core.pipeline.social_auth.social_user',
]


@pytest.mark.parametrize(
    ('backend_class', 'key'),
    [(AzureADAuth, 'oid'), (SingleTenantSpecificEntraAuth, 'oid'), (ADFSOpenIDConnectAuth, 'sub')],
)
def test_existing_association_survives_id_key_backfill(settings, backend_class, key):
    backend = backend_class(load_strategy())
    response = {'oid': 'object-id', 'sub': 'pairwise-id'}
    if isinstance(backend, ADFSOpenIDConnectAuth):
        backend.id_token = {'sub': response['sub']}

    # ADFS used the ID token's subject but stored a null userinfo ID.
    association = UserSocialAuth.objects.create(
        user=UserFactory.create(),
        provider=backend.name,
        uid=response[key],
        extra_data={'id': None} if key == 'sub' else {},
    )
    assert settings.SOCIAL_AUTH_OLD_ID_KEYS[backend.name] == key
    backfill(apps, connection.schema_editor())
    association.refresh_from_db()
    assert association.id_key == key

    assert backend.pipeline(IDENTITY_PIPELINE, response=response) == association.user


@pytest.mark.parametrize('stored_oid', ['object-id', 'different-id', None])
def test_azure_sub_association_requires_matching_stored_oid(stored_oid):
    backend = AzureADAuth(load_strategy())
    response = {'oid': 'object-id', 'sub': 'pairwise-id'}
    association = UserSocialAuth.objects.create(
        user=UserFactory.create(),
        provider=backend.name,
        uid=response['sub'],
        id_key='sub',
        extra_data={'oid': stored_oid} if stored_oid else {},
    )
    backfill(apps, connection.schema_editor())
    association.refresh_from_db()
    assert association.id_key == 'sub'

    if stored_oid != response['oid']:
        with pytest.raises(AuthAssociationError):
            backend.pipeline(IDENTITY_PIPELINE, response=response)
        return

    assert backend.pipeline(IDENTITY_PIPELINE, response=response) == association.user
    association.refresh_from_db()
    assert (association.id_key, association.uid) == ('oid', response['oid'])
