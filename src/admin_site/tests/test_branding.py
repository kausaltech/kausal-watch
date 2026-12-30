from __future__ import annotations

from django.urls import reverse

import pytest

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize('url_name', ['wagtailadmin_login', 'wagtailadmin_password_reset'])
def test_signed_out_pages_have_kausal_favicon(client, url_name):
    content = client.get(reverse(url_name)).content.decode()
    assert 'admin_site/favicon/favicon.svg' in content
    assert 'wagtailadmin/images/favicon.ico' not in content


@pytest.mark.parametrize('version_name', ['2024–2030', ''])  # noqa: RUF001
def test_dashboard_heading_has_version_name_of_plan(client, plan, plan_admin_user, version_name):
    plan.version_name = version_name
    plan.save()
    client.force_login(plan_admin_user)

    content = client.get(reverse('wagtailadmin_home')).content.decode()

    heading = content.split('<h1', 1)[1].split('</h1>', 1)[0]
    assert plan.name in heading
    assert ('dashboard-plan-version-name' in heading) == bool(version_name)
    assert version_name in heading


def test_dashboard_links_to_user_handbook(client, plan, plan_admin_user):
    client.force_login(plan_admin_user)

    content = client.get(reverse('wagtailadmin_home')).content.decode()

    summary = content.split('<h1', 1)[1]
    assert 'href="https://kausal.gitbook.io/watch"' in summary
    assert 'User handbook' in summary
    assert 'guide.wagtail.org' not in summary
