# ruff: noqa: INP001
"""
Fill the database of the screenshot tests with made-up data.

The Playwright config runs this before starting the server. Everything that ends up in the screenshots must be the same on
every run, so give explicit names and dates instead of relying on the sequences and the current time.
"""

from __future__ import annotations

import datetime
import os
from pathlib import Path
from typing import TYPE_CHECKING

import django

if TYPE_CHECKING:
    from people.models import Person

DATABASE_NAME = 'watch_visual'
EMAIL = 'admin@visual.test'
DARK_THEME_EMAIL = 'dark@visual.test'
PASSWORD = 'visual-test-password'  # noqa: S105
TIMESTAMP = datetime.datetime(2024, 1, 15, 12, 0, tzinfo=datetime.UTC)

os.environ['ENV_FILE'] = str(Path(__file__).parent / 'visual.env')
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'aplans.settings')


def seed() -> None:
    from wagtail.users.models import UserProfile

    from actions.models import Action, ActionTask, Plan
    from actions.tests.factories import (
        ActionContactFactory,
        ActionFactory,
        ActionImplementationPhaseFactory,
        ActionResponsiblePartyFactory,
        ActionStatusFactory,
        ActionTaskFactory,
        CategoryFactory,
        CategoryTypeFactory,
        PlanFactory,
    )
    from admin_site.tests.factories import ClientPlanFactory
    from indicators.models import IndicatorLevel
    from indicators.tests.factories import IndicatorFactory, UnitFactory
    from orgs.tests.factories import OrganizationFactory
    from people.tests.factories import PersonFactory

    city = OrganizationFactory.create(name='City of Example', abbreviation='CoE')
    departments = [
        OrganizationFactory.create(name=name, abbreviation=abbreviation, parent=city)
        for name, abbreviation in [('Environment Department', 'ENV'), ('Transport Department', 'TRA')]
    ]

    plan = PlanFactory.create(
        name='Example Climate Plan',
        identifier='example-climate-plan',
        short_name='Climate Plan',
        version_name='2024–2030',  # noqa: RUF001
        organization=city,
        image=None,
        other_languages=['fi'],
    )
    plan.create_default_site()
    plan.save()
    # Without a client, the links to edit actions would be missing
    ClientPlanFactory.create(plan=plan, client__name='City of Example')
    # One plan in each of the other publication states
    PlanFactory.create(name='Unpublished Plan', identifier='unpublished-plan', organization=city, image=None, published_at=None)
    PlanFactory.create(
        name='Scheduled Plan',
        identifier='scheduled-plan',
        organization=city,
        image=None,
        published_at=datetime.datetime(2099, 1, 1, tzinfo=datetime.UTC),
    )

    def create_admin(first_name: str, email: str) -> Person:
        person = PersonFactory.create(
            first_name=first_name, last_name='Admin', email=email, organization=city, general_admin_plans=[plan]
        )
        user = person.user
        assert user is not None
        user.is_superuser = True
        user.set_password(PASSWORD)
        user.selected_admin_plan = plan
        user.save()
        return person

    person = create_admin('Alex', EMAIL)
    dark_theme_person = create_admin('Robin', DARK_THEME_EMAIL)
    UserProfile.objects.filter(user=dark_theme_person.user).update(theme=UserProfile.AdminColorThemes.DARK)
    colleague = PersonFactory.create(first_name='Kim', last_name='Contact', email='kim@visual.test', organization=departments[0])

    statuses = [
        ActionStatusFactory.create(plan=plan, name=name, identifier=identifier)
        for name, identifier in [('On time', 'on_time'), ('Late', 'late'), ('Completed', 'completed')]
    ]
    phases = [
        ActionImplementationPhaseFactory.create(plan=plan, name=name, identifier=identifier, order=order)
        for order, (name, identifier) in enumerate([('Planning', 'planning'), ('Implementation', 'implementation')])
    ]
    theme = CategoryTypeFactory.create(plan=plan, name='Theme', identifier='theme', common=None, usable_for_actions=True)
    categories = [
        CategoryFactory.create(type=theme, name=name, name_fi=f'{name} (FI)', identifier=str(i), image=None, common=None)
        for i, name in enumerate(['Energy', 'Mobility', 'Nature'], start=1)
    ]

    names = [
        'Install solar panels on schools',
        'Extend the cycling network',
        'Plant street trees in the city center',
        'Renovate municipal buildings to improve their energy efficiency and indoor air quality',
        'Electrify the bus fleet',
        'Restore wetlands',
    ]
    for i, name in enumerate(names):
        action = ActionFactory.create(
            plan=plan,
            name=name,
            official_name=name,
            identifier=str(i + 1),
            image=None,
            impact=None,
            status=statuses[i % len(statuses)],
            implementation_phase=phases[i % len(phases)],
            completion=i * 20,
            categories=[categories[i % len(categories)]],
        )
        ActionContactFactory.create(action=action, person=person if i % 2 == 0 else colleague)
        ActionResponsiblePartyFactory.create(action=action, organization=departments[i % 2], specifier='')
        ActionTaskFactory.create(
            action=action,
            name='Prepare a report',
            state=ActionTask.COMPLETED,
            due_at=datetime.date(2023, 6, 1),
            completed_at=datetime.date(2023, 5, 20),
        )
        ActionTaskFactory.create(action=action, name='Choose a contractor', due_at=datetime.date(2023, 12, 1))
        ActionTaskFactory.create(action=action, name='Evaluate the results', due_at=datetime.date(2099, 1, 1))

    unit = UnitFactory.create(name='t CO₂e')
    for i, name in enumerate(['Greenhouse gas emissions', 'Share of cycling', 'Energy use of buildings']):
        indicator = IndicatorFactory.create(name=name, identifier=f'indicator-{i}', organization=city, unit=unit, common=None)
        IndicatorLevel.objects.create(indicator=indicator, plan=plan, level='strategic')

    Action.objects.filter(plan=plan).update(updated_at=TIMESTAMP)
    Plan.objects.update(created_at=TIMESTAMP)


def main() -> None:
    django.setup()

    from django.db import connection, transaction

    from actions.models import Plan

    if connection.settings_dict['NAME'] != DATABASE_NAME:
        raise RuntimeError(f'Refusing to fill a database other than {DATABASE_NAME}')
    if Plan.objects.exists():
        print('The database already has data; to start over, see README.md')
        return
    with transaction.atomic():
        seed()


if __name__ == '__main__':
    main()
