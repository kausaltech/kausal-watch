from __future__ import annotations

import pytest

from content.models import PlanTerm, SiteGeneralContent
from content.tests.factories import SiteGeneralContentFactory

pytestmark = pytest.mark.django_db

GENERAL_CONTENT_QUERY = """
    query($plan: ID!) {
      plan(id: $plan) {
        generalContent {
          id
          siteTitle
          siteDescription
          ownerUrl
          ownerName
          officialNameDescription
          copyrightText
          creativeCommonsLicense
          githubApiRepository
          githubUiRepository
          actionTerm
          actionTaskTerm
          organizationTerm
          indicatorTerm
          sitewideAnnouncement
        }
      }
    }
"""


def test_general_content_all_fields(graphql_client_query_data):
    sgc = SiteGeneralContentFactory.create(
        site_title='Test Plan',
        site_description='A test plan',
        owner_url='https://example.com',
        owner_name='Example City',
        official_name_description='Official description',
        copyright_text='Copyright 2026',
        creative_commons_license='CC BY 4.0',
        github_api_repository='https://github.com/example/api',
        github_ui_repository='https://github.com/example/ui',
    )
    data = graphql_client_query_data(GENERAL_CONTENT_QUERY, variables=dict(plan=sgc.plan.identifier))
    expected = {
        'plan': {
            'generalContent': {
                'id': str(sgc.pk),
                'siteTitle': sgc.site_title,
                'siteDescription': sgc.site_description,
                'ownerUrl': sgc.owner_url,
                'ownerName': sgc.owner_name,
                'officialNameDescription': sgc.official_name_description,
                'copyrightText': sgc.copyright_text,
                'creativeCommonsLicense': sgc.creative_commons_license,
                'githubApiRepository': sgc.github_api_repository,
                'githubUiRepository': sgc.github_ui_repository,
                'actionTerm': sgc.action_term.upper(),
                'actionTaskTerm': sgc.action_task_term.upper(),
                'organizationTerm': sgc.organization_term.upper(),
                'indicatorTerm': sgc.indicator_term.upper(),
                'sitewideAnnouncement': sgc.sitewide_announcement,
            },
        },
    }
    assert data == expected


@pytest.mark.parametrize('action_term', SiteGeneralContent.ActionTerm.values)
def test_action_term(graphql_client_query_data, action_term):
    sgc = SiteGeneralContentFactory.create(action_term=action_term)
    data = graphql_client_query_data(GENERAL_CONTENT_QUERY, variables=dict(plan=sgc.plan.identifier))
    assert data['plan']['generalContent']['actionTerm'] == action_term.upper()


@pytest.mark.parametrize('action_task_term', SiteGeneralContent.ActionTaskTerm.values)
def test_action_task_term(graphql_client_query_data, action_task_term):
    sgc = SiteGeneralContentFactory.create(action_task_term=action_task_term)
    data = graphql_client_query_data(GENERAL_CONTENT_QUERY, variables=dict(plan=sgc.plan.identifier))
    assert data['plan']['generalContent']['actionTaskTerm'] == action_task_term.upper()


@pytest.mark.parametrize('organization_term', SiteGeneralContent.OrganizationTerm.values)
def test_organization_term(graphql_client_query_data, organization_term):
    sgc = SiteGeneralContentFactory.create(organization_term=organization_term)
    data = graphql_client_query_data(GENERAL_CONTENT_QUERY, variables=dict(plan=sgc.plan.identifier))
    assert data['plan']['generalContent']['organizationTerm'] == organization_term.upper()


@pytest.mark.parametrize('indicator_term', SiteGeneralContent.IndicatorTerm.values)
def test_indicator_term(graphql_client_query_data, indicator_term):
    sgc = SiteGeneralContentFactory.create(indicator_term=indicator_term)
    data = graphql_client_query_data(GENERAL_CONTENT_QUERY, variables=dict(plan=sgc.plan.identifier))
    assert data['plan']['generalContent']['indicatorTerm'] == indicator_term.upper()


TERMS_QUERY = """
    query($plan: ID!, $language: String) {
      plan(id: $plan) {
        terms(language: $language) {
          concept
          language
          isCustom
          forms { name value }
          attributes { name value }
        }
      }
    }
"""


def test_plan_terms(graphql_client_query_data):

    sgc = SiteGeneralContentFactory.create(action_term='strategy', plan__primary_language='fi')
    PlanTerm.objects.create(plan=sgc.plan, concept='indicator', language='fi', forms={'sg': 'KPI', 'pl': 'KPI:t'})
    data = graphql_client_query_data(TERMS_QUERY, variables=dict(plan=sgc.plan.identifier, language='fi'))
    terms = {term['concept']: term for term in data['plan']['terms']}
    assert list(terms) == ['ACTION', 'ACTION_TASK', 'INDICATOR', 'ORGANIZATION']
    assert terms['ACTION'] == {
        'concept': 'ACTION',
        'language': 'fi',
        'isCustom': False,
        'forms': [{'name': 'sg', 'value': 'strategia'}, {'name': 'pl', 'value': 'strategiat'}],
        'attributes': [],
    }
    assert terms['INDICATOR']['isCustom'] is True
    assert terms['INDICATOR']['forms'] == [{'name': 'sg', 'value': 'KPI'}, {'name': 'pl', 'value': 'KPI:t'}]


def test_plan_terms_default_to_the_request_language(graphql_client_query_data):
    sgc = SiteGeneralContentFactory.create(plan__primary_language='en', plan__other_languages=['de'])
    query = """
        query($plan: ID!) @locale(lang: "de") {
          plan(id: $plan) { terms { concept language forms { name value } } }
        }
    """
    data = graphql_client_query_data(query, variables=dict(plan=sgc.plan.identifier))
    action = next(term for term in data['plan']['terms'] if term['concept'] == 'ACTION')
    assert action['language'] == 'de'
    assert action['forms'][1] == {'name': 'pl', 'value': 'Maßnahmen'}


def test_plan_terms_reject_a_language_the_plan_does_not_have(graphql_client_query):
    sgc = SiteGeneralContentFactory.create(plan__primary_language='fi')
    response = graphql_client_query(TERMS_QUERY, variables=dict(plan=sgc.plan.identifier, language='english'))
    assert 'unsupported language' in response['errors'][0]['message']


def test_plan_terms_in_a_request_language_the_plan_does_not_have(graphql_client_query_data):
    sgc = SiteGeneralContentFactory.create(plan__primary_language='en', plan__other_languages=[])
    # Left over from when the plan had German
    PlanTerm.objects.create(plan=sgc.plan, concept='action', language='de', forms={'sg': 'Projekt', 'pl': 'Projekte'})
    query = """
        query($plan: ID!) @locale(lang: "de") {
          plan(id: $plan) { terms { concept language isCustom } }
        }
    """
    data = graphql_client_query_data(query, variables=dict(plan=sgc.plan.identifier))
    action = next(term for term in data['plan']['terms'] if term['concept'] == 'ACTION')
    assert action == {'concept': 'ACTION', 'language': 'en', 'isCustom': False}
