from __future__ import annotations

from datetime import timedelta

from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags

import pytest

from actions.tests.factories import PlanFactory

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize('url_name', ['wagtailadmin_login', 'wagtailadmin_password_reset'])
@pytest.mark.parametrize(
    ('environment', 'name'),
    [
        ('production', 'favicon'),
        ('staging', 'favicon-staging'),
        ('development', 'favicon-local'),
        ('testing', 'favicon-testing'),
        ('ci', 'favicon'),
    ],
)
def test_signed_out_pages_have_kausal_favicon_of_environment(client, settings, url_name, environment, name):
    settings.DEPLOYMENT_TYPE = environment
    content = client.get(reverse(url_name)).content.decode()
    for extension in ('ico', 'svg'):
        assert f'admin_site/favicon/{name}.{extension}"' in content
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


def _get_dashboard_heading(client) -> str:
    content = client.get(reverse('wagtailadmin_home')).content.decode()
    return content.split('<h1', 1)[1].split('</h1>', 1)[0]


def test_dashboard_heading_has_name_of_parent_plan(client, plan, plan_admin_user):
    plan.parent = PlanFactory.create(name='Regional umbrella plan')
    plan.save()
    client.force_login(plan_admin_user)

    heading = _get_dashboard_heading(client)

    assert heading.index('Regional umbrella plan') < heading.index(plan.name)


def test_dashboard_heading_without_parent_plan(client, plan_admin_user):
    client.force_login(plan_admin_user)
    assert 'dashboard-parent-plan-name' not in _get_dashboard_heading(client)


@pytest.mark.parametrize('hidden', [{'visibility': 'internal'}, {'is_active': False}])
def test_dashboard_heading_hides_parent_plan_user_may_not_see(client, plan, plan_admin_user, hidden):
    plan.parent = PlanFactory.create(name='Regional umbrella plan', **hidden)
    plan.save()
    client.force_login(plan_admin_user)
    assert 'Regional umbrella plan' not in _get_dashboard_heading(client)


def test_dashboard_links_to_user_handbook(client, plan, plan_admin_user):
    client.force_login(plan_admin_user)

    content = client.get(reverse('wagtailadmin_home')).content.decode()

    summary = content.split('<h1', 1)[1]
    assert 'href="https://kausal.gitbook.io/watch"' in summary
    assert 'User handbook' in summary
    assert 'guide.wagtail.org' not in summary


@pytest.mark.parametrize(
    ('days_since_publishing', 'label'),
    [(1, 'Live'), (-1, 'Scheduled'), (None, 'Not live')],
)
@pytest.mark.parametrize('visibility', ['public', 'internal'])
def test_dashboard_heading_has_status_of_plan(client, plan, plan_admin_user, days_since_publishing, label, visibility):
    plan.published_at = None if days_since_publishing is None else timezone.now() - timedelta(days=days_since_publishing)
    plan.visibility = visibility
    plan.save()
    client.force_login(plan_admin_user)

    content = client.get(reverse('wagtailadmin_home')).content.decode()

    heading = ' '.join(content.split('<h1', 1)[1].split('</h1>', 1)[0].split())
    assert f'> {label} </span>' in heading
    assert ('plan-status-internal' in heading) == (visibility == 'internal')


def _get_environment_badge(client) -> str | None:
    content = client.get(reverse('wagtailadmin_home')).content.decode()
    if 'class="environment-badge ' not in content:
        return None
    badge = content.split('class="environment-badge ', 1)[1].split('>', 1)[1].split('</div>', 1)[0]
    return ' '.join(strip_tags(badge).split())


@pytest.mark.parametrize(
    ('environment', 'region', 'expected'),
    [
        ('staging', 'de', 'Staging (DE)'),
        ('staging', None, 'Staging'),
        ('development', None, 'Local'),
        ('stagign', None, 'stagign'),
        ('production', 'de', None),
    ],
)
def test_sidebar_shows_environment_unless_production(client, plan_admin_user, settings, environment, region, expected):
    settings.DEPLOYMENT_TYPE = environment
    settings.DEPLOYMENT_REGION = region
    client.force_login(plan_admin_user)
    assert _get_environment_badge(client) == expected
