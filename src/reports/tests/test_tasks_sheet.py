"""The tasks sheet of the report export."""

from __future__ import annotations

import datetime
import io
from typing import Any

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import translation
from django.utils.translation import gettext as _
from reversion.models import Revision, Version
from reversion.revisions import add_to_revision, create_revision

import polars as pl
import pytest
from openpyxl import load_workbook

from actions.models.action import ActionTask, ActionTaskContactPerson, ActionTaskResponsibleParty
from actions.models.features import PlanFeatures
from actions.tests.factories import ActionFactory, ActionTaskFactory, PlanFactory
from content.models import PlanTerm
from content.terms import PLURAL, Concept
from orgs.tests.factories import OrganizationFactory
from people.tests.factories import PersonFactory
from reports.export import export_dashboard_report_for_plan
from reports.tests.factories import ReportFactory, ReportTypeFactory

from .fixtures import *

pytestmark = pytest.mark.django_db


def _rows(report, user) -> dict[str, dict[str, Any]]:
    df = report.get_xlsx_exporter(user=user).generate_tasks_dataframe()
    return {row[_('Name')]: row for row in df.iter_rows(named=True)}


@pytest.fixture
def report(plan):
    # The report period starts 2023-12-15
    return ReportFactory.create(type=ReportTypeFactory.create(plan=plan))


def test_live_tasks_of_visible_actions(plan, action, report):
    ActionTaskFactory.create(
        action=action,
        name='Insulate the depot',
        due_at=datetime.date(2027, 1, 1),
        state=ActionTask.IN_PROGRESS,
        details='<p>Start with the <b>roof</b></p>',
    )
    internal_action = ActionFactory.create(plan=plan, visibility='internal')
    ActionTaskFactory.create(action=internal_action, name='Hidden task')

    rows = _rows(report, None)

    assert set(rows) == {'Insulate the depot'}
    row = rows['Insulate the depot']
    assert row['Identifier (action)'] == action.identifier
    assert row[_('Due date')] == datetime.date(2027, 1, 1)
    assert row[_('State')] == str(dict(ActionTask.STATES)[ActionTask.IN_PROGRESS])
    assert row[_('Details')] == 'Start with the **roof**'


def test_completed_action_keeps_task_state_at_completion(action, superuser, report):
    task = ActionTaskFactory.create(action=action, name='Insulate the depot', state=ActionTask.NOT_STARTED)
    action.mark_as_complete_for_report(report, superuser)

    task.state = ActionTask.COMPLETED
    task.completed_at = datetime.date(2024, 3, 1)
    task.save()

    row = _rows(report, superuser)['Insulate the depot']
    assert row[_('State')] == str(dict(ActionTask.STATES)[ActionTask.NOT_STARTED])
    assert row[_('Completion date')] is None


def test_state_at_start_of_reporting_period_comes_from_history(action, superuser, report):
    task = ActionTaskFactory.create(action=action, name='Insulate the depot', state=ActionTask.IN_PROGRESS)
    with create_revision():
        add_to_revision(action)
    Revision.objects.update(date_created=datetime.datetime(2023, 12, 1, tzinfo=datetime.UTC))
    task.state = ActionTask.COMPLETED
    task.completed_at = datetime.date(2024, 3, 1)
    task.save()
    ActionTaskFactory.create(action=action, name='Added later')

    rows = _rows(report, superuser)

    assert rows['Insulate the depot'][_('State')] == str(dict(ActionTask.STATES)[ActionTask.COMPLETED])
    assert rows['Insulate the depot'][_('State at start of reporting period')] == str(
        dict(ActionTask.STATES)[ActionTask.IN_PROGRESS]
    )
    assert rows['Added later'][_('State at start of reporting period')] == ''


def test_assignee_columns_follow_the_plan_feature(plan, action, superuser, report, monkeypatch):
    task = ActionTaskFactory.create(action=action, name='Insulate the depot')
    organization = OrganizationFactory.create(name='Department of Heat')
    plan.related_organizations.add(organization)
    person = PersonFactory.create(organization=plan.organization, first_name='Ada', last_name='Byron')
    ActionTaskResponsibleParty.objects.create(task=task, organization=organization)
    ActionTaskContactPerson.objects.create(task=task, person=person)

    assert _('Responsible organizations') not in _rows(report, superuser)['Insulate the depot']

    monkeypatch.setattr(PlanFeatures._meta.get_field('has_action_task_assignees'), 'default', True)
    plan.features.has_action_task_assignees = True
    plan.features.save()
    row = _rows(report, superuser)['Insulate the depot']
    assert row[_('Responsible organizations')] == 'Department of Heat'
    assert row[_('Contact persons')] == 'Ada Byron'


def test_sheet_uses_the_plan_term_and_is_only_in_report_export(plan_with_pages, superuser):
    report = ReportFactory.create(type=ReportTypeFactory.create(plan=plan_with_pages))
    ActionTaskFactory.create(action=ActionFactory.create(plan=plan_with_pages))
    sheet_name = plan_with_pages.get_term(Concept.ACTION_TASK).label(PLURAL)

    report.mark_as_complete(superuser)
    report_output = report.get_xlsx_exporter(user=superuser).generate_xlsx()
    dashboard_output, _filename = export_dashboard_report_for_plan(plan_with_pages, 'xlsx', superuser)
    assert isinstance(dashboard_output, bytes)

    assert sheet_name in load_workbook(io.BytesIO(report_output), read_only=True).sheetnames
    assert sheet_name not in load_workbook(io.BytesIO(dashboard_output), read_only=True).sheetnames


def test_queries_do_not_grow_with_tasks(plan, superuser, report):
    def count_queries(task_count: int) -> int:
        action = ActionFactory.create(plan=plan)
        for _i in range(task_count):
            ActionTaskFactory.create(action=action)
        exporter = report.get_xlsx_exporter(user=superuser)
        exporter._get_serialized_report_data()
        with CaptureQueriesContext(connection) as queries:
            exporter.generate_tasks_dataframe()
        return len(queries)

    # The first export also loads the plan's terms, which then stay cached on the plan
    count_queries(1)
    assert count_queries(2) == count_queries(6)


def test_umbrella_report_names_the_plan_of_each_task(plan_with_pages, superuser):
    action_list_page = plan_with_pages.get_action_list_page()
    action_list_page.include_related_plans = True
    action_list_page.save()
    child = PlanFactory.create(parent=plan_with_pages, name='Child plan')
    ActionTaskFactory.create(action=ActionFactory.create(plan=plan_with_pages, identifier='1'), name='Parent task')
    ActionTaskFactory.create(action=ActionFactory.create(plan=child, identifier='1'), name='Child task')
    report = ReportFactory.create(type=ReportTypeFactory.create(plan=plan_with_pages))

    rows = _rows(report, superuser)

    assert rows['Parent task'][_('Plan')] == plan_with_pages.name
    assert rows['Child task'][_('Plan')] == 'Child plan'


def test_single_plan_report_has_no_plan_column(action, superuser, report):
    ActionTaskFactory.create(action=action, name='Insulate the depot')

    assert _('Plan') not in _rows(report, superuser)['Insulate the depot']


def test_details_saved_before_the_field_rename_are_shown(action, superuser, report):
    task = ActionTaskFactory.create(action=action, name='Insulate the depot', details='<p>Old text</p>')
    action.mark_as_complete_for_report(report, superuser)
    version = Version.objects.get_for_object(task).get()
    version.serialized_data = version.serialized_data.replace('"details":', '"comment":')
    version.save()

    assert _rows(report, superuser)['Insulate the depot'][_('Details')] == 'Old text'


def test_continuous_task_without_due_date(action, report):
    ActionTaskFactory.create(action=action, name='Summer lunches', is_continuous=True, due_at=None)
    ActionTaskFactory.create(action=action, name='Insulate the depot', due_at=datetime.date(2027, 1, 1))

    rows = _rows(report, None)

    assert rows['Summer lunches'][_('Continuous')] is True
    assert rows['Summer lunches'][_('Due date')] is None
    assert rows['Insulate the depot'][_('Continuous')] is False


def test_sheet_name_from_a_term_with_apostrophes(plan, superuser, report):
    from content.models import PlanTerm

    PlanTerm.objects.create(plan=plan, concept='action_task', language=plan.primary_language, forms={'sg': "'t", 'pl': "tasks'"})
    plan.clear_term_cache()
    output = report.get_xlsx_exporter(user=superuser).generate_xlsx()
    assert 'Tasks' in load_workbook(io.BytesIO(output), read_only=True).sheetnames


def test_text_starting_with_an_equals_sign_is_not_a_formula(plan, action, superuser, report):
    ActionTaskFactory.create(action=action, name='=1+1')
    output = report.get_xlsx_exporter(user=superuser).generate_xlsx()
    workbook = load_workbook(io.BytesIO(output))
    sheet = workbook[plan.get_term(Concept.ACTION_TASK).label(PLURAL)]
    cells = [cell for row in sheet.iter_rows() for cell in row if cell.value == '=1+1']
    assert cells
    assert all(cell.data_type == 's' for cell in cells)


def _set_task_term(plan, plural: str) -> None:
    from content.models import PlanTerm

    PlanTerm.objects.create(plan=plan, concept='action_task', language=plan.primary_language, forms={'sg': plural, 'pl': plural})
    plan.clear_term_cache()


def _phase_report(plan, superuser):
    from actions.tests.factories import ActionImplementationPhaseFactory

    phase = ActionImplementationPhaseFactory.create(plan=plan, name='Planning')
    action = ActionFactory.create(plan=plan, implementation_phase=phase)
    ActionTaskFactory.create(action=action, name='Insulate the depot')
    report_type = ReportTypeFactory.create(plan=plan, fields__0='tasks', fields__1='implementation_phase')
    return ReportFactory.create(type=report_type)


def test_task_term_named_like_a_summary_sheet(plan_with_pages, superuser):
    report = _phase_report(plan_with_pages, superuser)
    with translation.override(plan_with_pages.primary_language):
        summary = _('Summary') + ' 1'
    _set_task_term(plan_with_pages, summary)
    output = report.get_xlsx_exporter(user=superuser).generate_xlsx()
    assert summary in load_workbook(io.BytesIO(output), read_only=True).sheetnames


def test_summary_groups_by_phase_when_the_task_term_takes_its_label(plan_with_pages, superuser):
    report = _phase_report(plan_with_pages, superuser)
    with translation.override(plan_with_pages.primary_language):
        _set_task_term(plan_with_pages, _('Implementation phase'))
        summary = _('Summary') + ' 1'
    output = report.get_xlsx_exporter(user=superuser).generate_xlsx()
    sheet = load_workbook(io.BytesIO(output))[summary]
    groups = [row[0] for row in sheet.iter_rows(min_row=2, values_only=True)]
    assert groups == ['Planning']


def test_text_like_an_array_formula_is_not_a_formula(plan, action, superuser, report):
    ActionTaskFactory.create(action=action, name='{=1+1}')
    output = report.get_xlsx_exporter(user=superuser).generate_xlsx()
    sheet = load_workbook(io.BytesIO(output))[plan.get_term(Concept.ACTION_TASK).label(PLURAL)]
    cells = [cell for row in sheet.iter_rows() for cell in row if cell.value == '{=1+1}']
    assert cells
    assert all(cell.data_type == 's' for cell in cells)


def test_control_characters_in_the_task_term_leave_the_sheet_name(plan, superuser, report):
    _set_task_term(plan, 'Work\x0bpackages')
    output = report.get_xlsx_exporter(user=superuser).generate_xlsx()
    assert 'Work packages' in load_workbook(io.BytesIO(output), read_only=True).sheetnames


def test_summary_by_containing_organization(plan_with_pages, superuser):
    from actions.tests.factories import ActionImplementationPhaseFactory, ActionResponsiblePartyFactory

    plan = plan_with_pages
    root = OrganizationFactory.create(name='City')
    department = OrganizationFactory.create(name='Department of Heat', parent=root)
    plan.related_organizations.add(root, department)
    phase = ActionImplementationPhaseFactory.create(plan=plan, name='Planning')
    action = ActionFactory.create(plan=plan, implementation_phase=phase)
    ActionResponsiblePartyFactory.create(action=action, organization=department)
    report_type = ReportTypeFactory.create(
        plan=plan, fields__0='implementation_phase', fields__1__responsible_parties__target_ancestor_depth=1
    )
    report = ReportFactory.create(type=report_type)
    output = report.get_xlsx_exporter(user=superuser).generate_xlsx()
    with translation.override(plan.primary_language):
        summary = _('Summary') + ' 2'
    assert summary in load_workbook(io.BytesIO(output), read_only=True).sheetnames


def test_task_term_named_like_a_reserved_sheet(plan, superuser, report):
    _set_task_term(plan, 'history')
    output = report.get_xlsx_exporter(user=superuser).generate_xlsx()
    assert not {'history', 'History'} & set(load_workbook(io.BytesIO(output), read_only=True).sheetnames)


def test_invalid_stored_task_term_is_reported(plan, superuser, report):
    from unittest.mock import patch

    _set_task_term(plan, 'Work [packages]')
    with patch('reports.spreadsheets.excel_report.sentry_sdk.capture_message') as capture:
        report.get_xlsx_exporter(user=superuser).generate_xlsx()
    capture.assert_called_once()


def test_summary_sheet_names_are_free_when_there_are_no_summaries(plan, superuser, report):
    with translation.override(plan.primary_language):
        name = _('Summary') + ' 1'
    report.disable_summary_sheets = True
    report.save()
    _set_task_term(plan, name)
    output = report.get_xlsx_exporter(user=superuser).generate_xlsx()
    assert name in load_workbook(io.BytesIO(output), read_only=True).sheetnames


def test_pivot_whose_index_is_named_like_one_of_its_columns(plan, superuser, report):
    exporter = report.get_xlsx_exporter(user=superuser)
    df = pl.DataFrame({
        _('Identifier'): ['1', '2'],
        'Work packages': ['A', 'B'],
        'Phase': ['Work packages', 'Done'],
    })
    aggregated = exporter._get_aggregates(['Work packages', 'Phase'], df)
    assert aggregated is not None
    assert aggregated.columns[0] != 'Work packages'
    assert set(aggregated.columns[1:]) == {'Work packages', 'Done'}


def test_summary_sheet_names_are_free_without_phases(plan_with_pages, superuser):
    ActionTaskFactory.create(action=ActionFactory.create(plan=plan_with_pages))
    report = ReportFactory.create(type=ReportTypeFactory.create(plan=plan_with_pages, fields__0='tasks'))
    with translation.override(plan_with_pages.primary_language):
        name = _('Summary') + ' 1'
    _set_task_term(plan_with_pages, name)
    output = report.get_xlsx_exporter(user=superuser).generate_xlsx()
    assert name in load_workbook(io.BytesIO(output), read_only=True).sheetnames


@pytest.mark.parametrize(('forms', 'action_column'), [
    ({'sg': 'project', 'pl': 'projects'}, 'Project'),
    # A word that is another column's name keeps the default, so the two columns stay apart
    ({'sg': 'state', 'pl': 'states'}, 'Action'),
    # Without assignees there is no such column to collide with
    ({'sg': 'contact persons', 'pl': 'contact persons'}, 'Contact persons'),
])  # fmt: skip
def test_columns_use_the_plans_term(plan, action, report, forms, action_column):
    PlanTerm.objects.create(plan=plan, concept='action', language=plan.primary_language, forms=forms)
    plan.clear_term_cache()
    ActionTaskFactory.create(action=action, name='Insulate the depot')
    with translation.override(plan.primary_language):
        row = _rows(report, None)['Insulate the depot']
        assert row[f'Identifier ({forms["sg"]})'] == action.identifier
        assert row[action_column] == action.name
