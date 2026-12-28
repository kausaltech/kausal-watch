from __future__ import annotations

from django.urls import reverse

import pytest

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize('url_name', ['wagtailadmin_login', 'wagtailadmin_password_reset'])
def test_signed_out_pages_have_kausal_favicon(client, url_name):
    content = client.get(reverse(url_name)).content.decode()
    assert 'admin_site/favicon/favicon.svg' in content
    assert 'wagtailadmin/images/favicon.ico' not in content
