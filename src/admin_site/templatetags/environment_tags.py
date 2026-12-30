from __future__ import annotations

from typing import TypedDict

from django import template
from django.conf import settings
from django.templatetags.static import static

from kausal_common.deployment.types import DeploymentEnvironmentType

register = template.Library()


class EnvironmentBadgeContext(TypedDict):
    environment: str
    label: str
    region: str


# These are names rather than words, so they are the same in all languages
ENVIRONMENT_LABELS = {
    DeploymentEnvironmentType.STAGING.value: 'Staging',
    DeploymentEnvironmentType.TESTING.value: 'Testing',
    DeploymentEnvironmentType.WIP.value: 'WIP',
    DeploymentEnvironmentType.DEV.value: 'Local',
    DeploymentEnvironmentType.CI.value: 'CI',
}


# The same icon with another background color, to tell browser tabs apart
ENVIRONMENT_FAVICONS = {
    DeploymentEnvironmentType.STAGING.value: 'favicon-staging',
    DeploymentEnvironmentType.TESTING.value: 'favicon-testing',
    DeploymentEnvironmentType.DEV.value: 'favicon-local',
}


@register.simple_tag
def environment_favicon(extension: str) -> str:
    """Return the URL of the favicon of this environment."""
    name = ENVIRONMENT_FAVICONS.get(settings.DEPLOYMENT_TYPE, 'favicon')
    return static(f'admin_site/favicon/{name}.{extension}')


@register.inclusion_tag('admin_site/environment_badge.html')
def environment_badge() -> EnvironmentBadgeContext | dict[str, str]:
    """Show which environment this is, with its region, unless it is production."""
    environment = settings.DEPLOYMENT_TYPE
    if environment == DeploymentEnvironmentType.PRODUCTION.value:
        return {}
    return {
        'environment': environment,
        # Show a misspelled environment as it is, as that is better than looking like production
        'label': ENVIRONMENT_LABELS.get(environment, environment),
        'region': (settings.DEPLOYMENT_REGION or '').upper(),
    }
