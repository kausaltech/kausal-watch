from __future__ import annotations

import datetime
import pathlib
import re
import typing
import unicodedata
from io import BytesIO
from typing import Any

from django.contrib.contenttypes.models import ContentType
from django.utils import timezone, translation
from django.utils.text import slugify
from django.utils.translation import gettext as _, pgettext
from reversion.models import Version

import polars as pl
import sentry_sdk
import xlsxwriter
from loguru import logger

from aplans.utils import convert_html_to_text

from actions.models.action import Action, ActionTask
from actions.models.plan import Plan
from admin_site.models import BuiltInFieldCustomization
from content.models import validate_form_value
from content.terms import PLURAL, Concept, term_gettext, term_pgettext
from indicators.models.indicator import Indicator
from orgs.models import Organization
from people.models import Person
from reports.report_formatters import ActionTasksFormatter
from reports.utils import (
    get_field_unique_key,
    get_related_model_instances_for_action,
    group_by_model,
    is_visible_in_full_export,
    usable_report_fields,
)

from .action_print_layout import write_action_summaries
from .cursor_writer import Cell, CursorWriter
from .excel_formats import ExcelFormats

if typing.TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from django.db.models import Model, QuerySet

    from kausal_common.users import UserOrAnon

    from actions.models.action import ActionImplementationPhase, ActionStatus
    from actions.models.category import Category, CategoryType
    from reports.indicator_data import IndicatorDataPoint, IndicatorReportData
    from reports.models import IndicatorSnapshot, Report
    from reports.types import SerializedActionVersion, SerializedVersion
    from reports.utils import ReportCellValue


EXCEL_SHEET_NAME_MAX_LENGTH = 31


def _write_formula_like_text(worksheet: xlsxwriter.worksheet.Worksheet, row: int, col: int, token: str, *args: Any) -> int | None:
    """Write a string that XlsxWriter would take for a formula ('=…', '{=…}') as text; leave others to it."""
    if token.startswith(('=', '{=')):
        return worksheet.write_string(row, col, token, *args)
    return None


class TextWorkbook(xlsxwriter.Workbook):
    """
    A workbook whose sheets never turn a string into a formula.

    Plan content (action and task names, a plan's own terms) is text, even when it looks like a
    formula; it must not become one that the spreadsheet evaluates.
    """

    def add_worksheet(self, name=None, worksheet_class=None):
        worksheet = super().add_worksheet(name, worksheet_class)
        worksheet.add_write_handler(str, _write_formula_like_text)
        return worksheet


def clean(value: ReportCellValue) -> ReportCellValue:
    r"""Translate Windows linefeeds to \n for Excel."""
    if not isinstance(value, str):
        return value
    return value.replace('\r\n', '\n')


def unique_label(label: str, taken: set[str]) -> str:
    """Return `label`, or `label (n)` with the lowest n >= 2 that is not in `taken`."""
    if label not in taken:
        return label
    n = 2
    while f'{label} ({n})' in taken:
        n += 1
    return f'{label} ({n})'


# T = TypeVar('T')


class ExcelReport:
    language: str
    report: Report
    workbook: xlsxwriter.Workbook
    formats: ExcelFormats
    plan_current_related_objects: PlanRelatedObjects
    field_to_column_labels: dict[str, set[str]]
    # The column label a field of a block type got for each label it asked for (see `_resolve_field_labels`)
    column_labels_by_block: dict[tuple[str, str], str]
    category_field_labels: list[list[str]]
    has_macros: bool
    plan: Plan
    action_ids: list[int] | None  # if not None, restrict to these actions
    child_plans: list[Plan]
    # Is this report and its type dynamically created
    # (not loaded from database)
    is_dynamic: bool

    class PlanRelatedObjects:
        implementation_phases: dict[int, ActionImplementationPhase]
        organizations: dict[int, Organization]
        persons: dict[int, Person]
        organizations_by_plan: dict[int, dict[int, Organization]]
        persons_by_plan: dict[int, dict[int, Person]]
        categories: dict[int, Category]
        category_types: dict[int, CategoryType]
        statuses: dict[int, ActionStatus]
        action_content_type: ContentType

        def __init__(self, report: Report, child_plans: list[Plan] | None = None):
            plan = report.type.plan
            if child_plans is None:
                child_plans = []
            self.category_types = self._keyed_dict(plan.category_types.all())
            self.categories = self._keyed_dict([c for ct in self.category_types.values() for c in ct.categories.all()])
            self.implementation_phases = self._keyed_dict(plan.action_implementation_phases.all())
            self.statuses = self._keyed_dict(plan.action_statuses.all())
            # Kept per plan as well as merged: a report can include a parent and its children, and
            # whether someone still belongs to a plan is a question about that plan alone.
            self.organizations_by_plan = {}
            self.persons_by_plan = {}
            self.organizations = {}
            self.persons = {}
            self._add_people_of_plan(plan)
            self.action_content_type = ContentType.objects.get_for_model(Action)
            # Aggregate related objects from child plans
            for child_plan in child_plans:
                self.category_types.update(self._keyed_dict(child_plan.category_types.all()))
                self.categories.update(self._keyed_dict([c for ct in self.category_types.values() for c in ct.categories.all()]))
                self.implementation_phases.update(self._keyed_dict(child_plan.action_implementation_phases.all()))
                self.statuses.update(self._keyed_dict(child_plan.action_statuses.all()))
                self._add_people_of_plan(child_plan)

            self.category_level_category_mappings = {
                ct.pk: ct.categories_projected_by_level() for ct in self.category_types.values()
            }

        def _add_people_of_plan(self, plan: Plan) -> None:
            """Record the organizations and people available to `plan`, per plan and merged."""
            organizations = self._keyed_dict(Organization.objects.available_for_plan(plan))
            # Task-level contact persons are rendered by name in the export, so the report needs the
            # same id -> instance lookup for people as it has for organizations.
            persons = self._keyed_dict(Person.objects.available_for_plan(plan, include_contact_persons=True))
            self.organizations_by_plan[plan.pk] = organizations
            self.persons_by_plan[plan.pk] = persons
            self.organizations.update(organizations)
            self.persons.update(persons)

        @staticmethod
        def _keyed_dict[T: Model](seq: Iterable[T]) -> dict[int, T]:
            return {el.pk: el for el in seq}

    def __init__(
        self,
        report: Report,
        language: str | None = None,
        is_dynamic: bool = False,
        action_ids: list[int] | None = None,
        user: UserOrAnon | None = None,
    ):
        # Currently only language None is properly supported, defaulting
        # to the plan's primary language. When implementing support for
        # other languages, make sure the action contents and other
        # plan object contents are translated.

        self.language = report.type.plan.primary_language if language is None else language
        self.report = report
        self.is_dynamic = is_dynamic
        self.output = BytesIO()
        self.workbook = TextWorkbook(
            self.output,
            {
                'in_memory': True,
            },
        )
        self.formats = ExcelFormats(self.workbook)
        self.plan = self.report.type.plan
        self.action_ids = action_ids
        self.user = user
        self._visible_indicator_ids: dict[frozenset[int], set[int]] = {}
        self._task_assignments_visible: dict[tuple[int, str], bool] = {}
        self._serialized_report_data: tuple[list[SerializedActionVersion], list[SerializedVersion]] | None = None
        if report.type.plan.features.output_report_action_print_layout and not report.disable_macros:
            # add macro to enable post-processing in Excel
            self.workbook.add_vba_project(pathlib.Path(__file__).parent / 'vbaProject.bin')
            self.has_macros = True
        else:
            self.has_macros = False

        if (
            child_plans := report.type.plan.children
            .get_queryset()
            .visible_for_user(user)
            .prefetch_related('category_types', 'action_implementation_phases', 'action_statuses', 'related_organizations')
        ) and report.type.get_action_list_page().include_related_plans:
            self.child_plans = list(child_plans)
            self.plan_current_related_objects = self.PlanRelatedObjects(self.report, self.child_plans)
        else:
            self.child_plans = []
            self.plan_current_related_objects = self.PlanRelatedObjects(self.report)
        self.field_to_column_labels = dict()
        self.category_field_labels = []
        self.column_labels_by_block = {}

    def get_filename(self, suffix: str | None = None) -> str:
        if suffix is None:
            suffix = '.xlsm' if self.has_macros else '.xlsx'
        return slugify(self.report.name, allow_unicode=True) + suffix

    def generate_actions_dataframe(self) -> pl.DataFrame:
        with translation.override(self.language):
            action_version_data, related_versions = self._get_serialized_report_data()
            return self.create_populated_actions_dataframe(action_version_data, related_versions)

    def _get_serialized_report_data(self) -> tuple[list[SerializedActionVersion], list[SerializedVersion]]:
        """Return the report's actions and their related versions, prepared once for all sheets."""
        if self._serialized_report_data is None:
            self._serialized_report_data = self._prepare_serialized_report_data()
        return self._serialized_report_data

    def generate_xlsx(self) -> bytes:
        actions_df = self.generate_actions_dataframe()
        with translation.override(self.language):
            self._write_title_sheet()
            self._write_actions_sheet(actions_df)
            self._write_indicators_sheet()
            self._write_tasks_sheet()
            self.post_process(actions_df)
        # Make striped even-odd rows
        self.close()
        return self.output.getvalue()

    def generate_csv(self) -> str:
        actions_df = self.generate_actions_dataframe()
        with translation.override(self.language):
            return actions_df.write_csv()

    def _write_title_sheet(self) -> None:
        if self.report.disable_title_sheet:
            return
        worksheet = self.workbook.add_worksheet(_('Lead'))
        plan = self.report.type.plan
        start = self.report.start_date
        end = self.report.end_date
        complete_key = _('status')
        complete_label = _('complete')
        not_complete_label = _('in progress')
        completed = complete_label if self.report.is_complete else not_complete_label
        datetime_now = timezone.make_naive(timezone.now(), timezone=self.report.type.plan.tzinfo)
        cells: Sequence[Sequence[Cell]] = [
            [Cell(plan.name, 'title')],
            [Cell(self.report.type.name, 'sub_title')],
            [Cell(self.report.name, 'sub_sub_title')],
            [],
            [Cell(complete_key, 'metadata_label'), Cell(completed, 'metadata_value')],
            [Cell(str(self.report._meta.get_field('start_date').verbose_name), 'metadata_label'), Cell(start, 'date')],
            [Cell(str(self.report._meta.get_field('end_date').verbose_name), 'metadata_label'), Cell(end, 'date')],
            [Cell(_('updated at'), 'metadata_label'), Cell(datetime_now, 'date')],
            [],
            [Cell(_('Exported from Kausal Watch'), 'metadata_value')],
            [Cell('kausal.tech', 'metadata_value', url='https://kausal.tech')],
            [],
        ]
        CursorWriter(
            worksheet,
            formats=self.formats,
            default_format=self.formats.even_row,
            width=3,
        ).write_cells(cells)
        worksheet.set_row(0, 30)
        worksheet.set_row(1, 30)
        worksheet.set_row(2, 30)
        worksheet.autofit()
        worksheet.set_column(1, 1, 40)

    def _write_actions_sheet(self, df: pl.DataFrame) -> xlsxwriter.worksheet.Worksheet:
        return self._write_sheet(self.workbook.add_worksheet(pgettext('Action model', 'Actions')), df)

    def _write_indicators_sheet(self) -> None:
        if self.report.disable_indicators_sheet:
            return
        # Reports completed before indicator snapshots existed have no frozen indicator data
        if self.report.is_complete and not self.report.indicator_snapshots.exists():
            return
        df = self.generate_indicators_dataframe()
        self._write_sheet(self.workbook.add_worksheet(_('Indicators')), df)

    def generate_indicators_dataframe(self) -> pl.DataFrame:
        """
        Return one row per indicator of the report that `self.user` may see.

        An indicator's data comes from its latest snapshot for the report if there is one, otherwise from the live
        data. Only indicators of the report's plan and its child plans that are visible to `self.user` are listed,
        and a complete report only lists those that have a snapshot.
        """
        snapshots: dict[int, IndicatorSnapshot] = {}
        if self.report.pk:
            for snapshot in self.report.indicator_snapshots.order_by('taken_at', 'pk'):
                snapshots[snapshot.indicator_id] = snapshot
        plans = list(
            Plan.objects.get_queryset().visible_for_user(self.user).filter(pk__in=[p.pk for p in (self.plan, *self.child_plans)])
        )
        indicators = (
            Indicator.objects
            .get_queryset()
            .visible_for_user(self.user)
            .filter(plans__in=plans)
            .distinct()
            .select_related('unit', 'organization')
        )
        if self.report.is_complete:
            indicators = indicators.filter(pk__in=snapshots)
        live_data = self.report.collect_indicator_data([i for i in indicators if i.pk not in snapshots], plans=plans)
        visible_action_ids = {int(pk) for pk in self._visible_action_ids()} if indicators else set()
        show_action_identifiers = self.plan.features.has_action_identifiers

        def parse_date(data_point: IndicatorDataPoint | None) -> datetime.date | None:
            return datetime.date.fromisoformat(data_point['date']) if data_point else None

        def value(data_point: IndicatorDataPoint | None) -> float | None:
            return data_point['value'] if data_point else None

        rows: list[tuple[IndicatorReportData, datetime.datetime | None]] = []
        for indicator in indicators:
            snapshot = snapshots.get(indicator.pk)
            if snapshot is None:
                rows.append((live_data[indicator.pk], None))
            else:
                taken_at = timezone.make_naive(snapshot.taken_at, timezone=self.plan.tzinfo)
                rows.append((snapshot.data, taken_at))
        rows.sort(key=lambda row: row[0]['name'].casefold())

        frozen_at_label = _('Data frozen at')
        date_labels = [
            _('Date of value at start of reporting period'),
            _('Date of latest value'),
            _('Target date'),
        ]
        columns: dict[str, tuple[pl.DataType, list[Any]]] = {
            _('Identifier'): (pl.String(), [data['identifier'] for data, _taken_at in rows]),
            _('Indicator'): (pl.String(), [data['name'] for data, _taken_at in rows]),
            _('Unit'): (pl.String(), [data['unit'] for data, _taken_at in rows]),
            _('Organization'): (pl.String(), [data['organization'] for data, _taken_at in rows]),
            pgettext('Action model', 'Actions'): (
                pl.String(),
                [
                    ', '.join(
                        a['identifier'] if show_action_identifiers else a['name']
                        for a in data['linked_actions']
                        if a['id'] in visible_action_ids
                    )
                    for data, _taken_at in rows
                ],
            ),
            _('Value at start of reporting period'): (
                pl.Float64(),
                [value(data['period_start_value']) for data, _taken_at in rows],
            ),
            date_labels[0]: (pl.Date(), [parse_date(data['period_start_value']) for data, _taken_at in rows]),
            _('Latest value'): (pl.Float64(), [value(data['latest_value']) for data, _taken_at in rows]),
            date_labels[1]: (pl.Date(), [parse_date(data['latest_value']) for data, _taken_at in rows]),
            _('Target value'): (pl.Float64(), [value(data['target_value']) for data, _taken_at in rows]),
            date_labels[2]: (pl.Date(), [parse_date(data['target_value']) for data, _taken_at in rows]),
            frozen_at_label: (pl.Datetime(), [taken_at for _data, taken_at in rows]),
        }
        if all(taken_at is None for _data, taken_at in rows):
            del columns[frozen_at_label]
        for label in date_labels:
            self.formats.set_for_label(label, self.formats.date)
        self.formats.set_for_label(frozen_at_label, self.formats.timestamp)
        return pl.DataFrame(
            {label: values for label, (_dtype, values) in columns.items()},
            schema={label: dtype for label, (dtype, _values) in columns.items()},
        )

    def _write_tasks_sheet(self) -> None:
        if self.report.disable_tasks_sheet:
            return
        df = self.generate_tasks_dataframe()
        self._write_sheet(self.workbook.add_worksheet(self._tasks_sheet_name()), df)

    def _tasks_sheet_name(self) -> str:
        """Return the plan's term for tasks, made valid as a unique Excel sheet name."""
        term = self.plan.get_term(Concept.ACTION_TASK)
        if term.is_custom and validate_form_value(term.plural):
            # The term form refuses such a term; this one was written some other way
            sentry_sdk.capture_message('Invalid plan term used as a sheet name', level='warning', extras={'term': term.plural})
        name = re.sub(r'[\[\]:*?/\\]', ' ', term.label(PLURAL))
        name = ''.join(' ' if unicodedata.category(char).startswith('C') else char for char in name)
        # Excel refuses a sheet name that starts or ends with an apostrophe
        name = name.strip().strip("'").strip()[:EXCEL_SHEET_NAME_MAX_LENGTH].strip("'") or _('Tasks')
        # The sheets added before this one, those `post_process` adds after it, and 'History',
        # which Excel reserves
        taken = {sheet.get_name().casefold() for sheet in self.workbook.worksheets()}
        taken.add('history')
        summaries = not self.report.disable_summary_sheets
        if summaries and self.report.type.plan.features.output_report_action_print_layout:
            taken.add(_('Profiles').casefold())
        if summaries:
            taken.update(f'{_("Summary")} {number}'.casefold() for number in range(1, len(self._pivot_specs()) + 1))
        if name.casefold() in taken:
            name = _('Tasks')
        return name

    def _tasks_action_label(self, other_labels: set[str]) -> str:
        label = term_pgettext('Action model', '[[action]]', self.plan)
        if label in other_labels:
            # A plan whose word for "action" is another column's name ("State") must not merge the two columns
            return pgettext('Action model', 'Action')
        return label

    def generate_tasks_dataframe(self) -> pl.DataFrame:
        """
        Return one row per task of the report's actions that `self.user` may see.

        Tasks come from the same action versions as the Actions sheet: frozen in the action snapshots for actions
        complete for the report, live otherwise. The state at the start of the reporting period comes from the
        task's version history.
        """
        action_versions, related_versions = self._get_serialized_report_data()
        related_objects = group_by_model(related_versions)
        tasks_by_action: dict[int, dict[int, SerializedVersion]] = {}
        for task in get_related_model_instances_for_action(None, related_objects, ActionTask):
            tasks_by_action.setdefault(int(task.data['action_id']), {})[int(task.data['id'])] = task
        start_states = self._task_states_at(
            [task_id for tasks in tasks_by_action.values() for task_id in tasks],
            datetime.datetime.combine(self.report.start_date, datetime.time.min, tzinfo=self.plan.tzinfo),
        )
        state_labels = {value: str(label) for value, label in ActionTask.STATES}
        # Action identifiers are only unique within a plan, so a report spanning plans names each task's plan
        plan_names = {p.pk: p.name for p in (self.plan, *self.child_plans)} if self.child_plans else None
        show_assignees = any(p.features.has_action_task_assignees for p in (self.plan, *self.child_plans))

        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        identifier_label = term_gettext('Identifier ([[action]])', self.plan)
        plan_label = _('Plan')
        name_label = _('Name')
        due_label = _('Due date')
        continuous_label = _('Continuous')
        state_label = _('State')
        start_state_label = _('State at start of reporting period')
        completed_label = _('Completion date')
        details_label = _('Details')
        organizations_label = _('Responsible organizations')
        persons_label = _('Contact persons')
        other_labels = {
            identifier_label, name_label, due_label, continuous_label, state_label, start_state_label,
            completed_label, details_label,
        }  # fmt: skip
        if plan_names is not None:
            other_labels.add(plan_label)
        if show_assignees:
            other_labels |= {organizations_label, persons_label}
        action_label = self._tasks_action_label(other_labels)
        rows: list[dict[str, Any]] = []
        for action in action_versions:
            action_tasks = tasks_by_action.get(int(action.data['id']), {})
            for task in sorted(
                action_tasks.values(), key=lambda t: (t.data['due_at'] or datetime.date.min, t.data['id']), reverse=True
            ):
                data = task.data
                row: dict[str, Any] = {
                    identifier_label: action.data['identifier'],
                    action_label: action.data['name'].replace('\n', ' '),
                    name_label: data['name'],
                    due_label: data['due_at'],
                    # Versions saved before tasks could be continuous lack the field
                    continuous_label: bool(data.get('is_continuous', False)),
                    state_label: state_labels.get(data['state'], data['state']),
                    start_state_label: state_labels.get(start_states.get(int(data['id'])) or '', ''),
                    completed_label: data['completed_at'],
                    details_label: convert_html_to_text(data['details']).strip(),
                }
                if plan_names is not None:
                    row[plan_label] = plan_names.get(action.data['plan_id'])
                if show_assignees:
                    organizations, persons = ActionTasksFormatter.task_assignees(
                        self, related_objects, int(data['id']), action.data
                    )
                    row[organizations_label] = ', '.join(organizations)
                    row[persons_label] = ', '.join(persons)
                rows.append(row)
        schema: dict[str, pl.DataType] = {
            identifier_label: pl.String(),
            action_label: pl.String(),
            **({plan_label: pl.String()} if plan_names is not None else {}),
            name_label: pl.String(),
            due_label: pl.Date(),
            continuous_label: pl.Boolean(),
            state_label: pl.String(),
            start_state_label: pl.String(),
            completed_label: pl.Date(),
            details_label: pl.String(),
        }
        if show_assignees:
            schema |= {organizations_label: pl.String(), persons_label: pl.String()}
        for label in (due_label, completed_label):
            self.formats.set_for_label(label, self.formats.date)
        return pl.DataFrame(rows, schema=schema)

    @staticmethod
    def _task_states_at(task_ids: list[int], moment: datetime.datetime) -> dict[int, str]:
        """Return each task's state in its latest version saved before `moment`; tasks without one are left out."""
        if not task_ids:
            return {}
        versions = (
            Version.objects
            .get_for_model(ActionTask)
            .filter(object_id__in=[str(pk) for pk in task_ids], revision__date_created__lt=moment)
            .order_by('object_id', '-revision__date_created')
            .distinct('object_id')
        )
        return {int(version.object_id): version.field_dict['state'] for version in versions}

    def _write_sheet(
        self,
        worksheet: xlsxwriter.worksheet.Worksheet,
        df: pl.DataFrame,
        small: bool = False,
    ) -> xlsxwriter.worksheet.Worksheet:

        # col_width = 40 if small else 50
        # first_col_width = col_width if small else 10
        # row_height = 20 if small else 50
        # last_col_width = 10 if small else col_width

        col_width = 50
        first_col_width = 5
        row_height = 20 if small else 50
        last_col_width = 30

        # Data rows
        for i, row in enumerate(df.iter_rows()):
            worksheet.write_row(i + 1, 0, row)
            worksheet.set_row(i + 1, row_height)
        for i, label in enumerate(df.columns):
            _format = self.formats.get_for_label(label)
            if _format is None:
                _format = self.formats.all_rows
            width: int | None = col_width
            if i == 0:
                width = first_col_width
            elif i == len(df.columns) - 1:
                width = last_col_width
            if small:
                width = None
            worksheet.set_column(i, i, width, _format)
        worksheet.conditional_format(
            1,
            0,
            df.height,
            df.width - 1,
            {
                'type': 'formula',
                'criteria': '=MOD(ROW(),2)=0',
                'format': self.formats.odd_row,
            },
        )
        worksheet.conditional_format(
            1,
            0,
            df.height,
            df.width - 1,
            {
                'type': 'formula',
                'criteria': '=NOT(MOD(ROW(),2)=0)',
                'format': self.formats.even_row,
            },
        )
        # Header row
        worksheet.set_row(0, 20)
        worksheet.write_row(0, 0, df.columns, self.formats.header_row)
        if small:
            worksheet.autofit()
        return worksheet

    def close(self):
        self.workbook.close()

    def _visible_action_ids(self) -> list[str]:
        """
        Return the ids of the actions to export that `self.user` is allowed to see.

        The ids the export was asked for narrow the query, so that a request for a few
        actions does not list every action of the plan.

        Snapshots reference their action through a reversion `Version`, whose `object_id`
        is a string, so the ids are returned as strings.
        """
        visible_actions = (
            Action.objects.get_queryset().visible_for_user(self.user).filter(plan__in=[self.plan, *self.child_plans])
        )
        if self.action_ids is not None:
            visible_actions = visible_actions.filter(id__in=self.action_ids)
        return [str(pk) for pk in visible_actions.values_list('id', flat=True)]

    def visible_indicator_ids(self, candidate_ids: frozenset[int]) -> set[int]:
        """
        Return those of `candidate_ids` that identify an indicator `self.user` may see.

        The candidates are the indicators of the report, which is a far smaller set than
        every indicator in the database. The answer is memoised, because the formatters ask
        for it once per exported action.
        """
        if candidate_ids not in self._visible_indicator_ids:
            visible = Indicator.objects.get_queryset().visible_for_user(self.user).filter(id__in=candidate_ids)
            self._visible_indicator_ids[candidate_ids] = set(visible.values_list('id', flat=True))
        return self._visible_indicator_ids[candidate_ids]

    def task_assignments_visible(self, plan: Plan, relation_name: str) -> bool:
        """
        Return whether the `relation_name` assignments of `plan`'s tasks go into the export for `self.user`.

        Follows the plan's field customization of the relation the way attribute types are followed (see
        `is_visible_in_full_export()`). The answer is memoised, because the formatter asks once per task.
        """
        key = (plan.pk, relation_name)
        if key not in self._task_assignments_visible:
            customization = BuiltInFieldCustomization.for_plan(plan).get((
                ContentType.objects.get_for_model(ActionTask).pk,
                relation_name,
            ))
            self._task_assignments_visible[key] = customization is None or is_visible_in_full_export(
                customization, self.user, plan
            )
        return self._task_assignments_visible[key]

    def _prepare_serialized_report_data(self) -> tuple[list[SerializedActionVersion], list[SerializedVersion]]:
        from reports.types import SerializedActionVersion, SerializedVersion

        if self.report.is_complete:
            serialized_actions: list[SerializedActionVersion] = []
            snapshots = self.report.action_snapshots.filter(action_version__object_id__in=self._visible_action_ids())
            snapshots = snapshots.select_related('action_version__revision__user').prefetch_related(
                'action_version__revision__version_set'
            )
            related_versions: QuerySet[Version] = Version.objects.none()
            for snapshot in snapshots:
                action_version_data = snapshot.get_serialized_data()
                serialized_actions.append(action_version_data)
                related_versions |= snapshot.get_related_versions()
            serialized_related = [SerializedVersion.from_version_polymorphic(v) for v in related_versions]
            serialized_actions = sorted(serialized_actions, key=lambda x: x.data['order'])
            return serialized_actions, serialized_related

        # Live incomplete report, although some actions might be completed for report
        live_versions = self.report.get_live_versions(action_ids=self.action_ids, user=self.user)
        serialized_actions = [SerializedActionVersion.from_version(v) for v in live_versions.actions]
        serialized_related = [SerializedVersion.from_version_polymorphic(v) for v in live_versions.related]
        return serialized_actions, serialized_related

    def get_column_labels(self, field_name: str) -> set[str]:
        return self.field_to_column_labels.get(field_name, set())

    def _get_report_fields(self) -> list[Any]:
        """Return the report type's fields, leaving out unusable and duplicate ones."""
        fields: list[Any] = []
        seen_field_keys: set[str] = set()
        for field in usable_report_fields(self.report.type):
            # Generate a unique key for this field to detect duplicates
            field_key = get_field_unique_key(field)
            if field_key in seen_field_keys:
                logger.warning(
                    f"Duplicate field '{field_key}' detected in report type '{self.report.type.name}'. "
                    'Skipping duplicate to prevent DataFrame column length mismatch.'
                )
                continue
            seen_field_keys.add(field_key)
            fields.append(field)
        return fields

    def _resolve_field_labels(self, fields: Sequence[Any], reserved_labels: set[str]) -> list[list[str]]:
        """
        Return the column labels of each field, suffixed where an earlier column already has the label.

        Two different fields may have the same label, e.g. a category type and an attribute type with the
        same name. Their values would otherwise end up in the same column.
        """
        taken_labels = set(reserved_labels)
        field_labels: list[list[str]] = []
        for field in fields:
            requested = field.block.xlsx_column_labels(field.value, plan=self.report.type.plan)
            labels = [unique_label(label, taken_labels) for label in requested]
            for label, column_label in zip(requested, labels, strict=True):
                self.column_labels_by_block.setdefault((field.block_type, label), column_label)
            taken_labels.update(labels)
            field_labels.append(labels)
        return field_labels

    def create_populated_actions_dataframe(
        self,
        all_actions: list[SerializedActionVersion],
        all_related_versions: list[SerializedVersion],
    ):
        from reports.types import SerializedAttributeVersion

        data: dict[str, list[Any]] = {}

        def append_to_key(key: str, value: ReportCellValue, field_name: str) -> None:
            self.field_to_column_labels.setdefault(field_name, set()).add(key)
            data.setdefault(key, []).append(value)

        completed_by_label = _('Marked as complete by')
        completed_at_label = _('Marked as complete at')

        related_objects = group_by_model(all_related_versions)
        attribute_versions = {v.attribute_path: v for v in all_related_versions if isinstance(v, SerializedAttributeVersion)}

        fields = self._get_report_fields()

        identifier_label = _('Identifier')
        action_label = pgettext('Action model', 'Action')
        plan_label = _('Plan')
        reserved_labels = {identifier_label, action_label, completed_by_label, completed_at_label}
        if self.child_plans:
            reserved_labels.add(plan_label)
        field_labels = self._resolve_field_labels(fields, reserved_labels)
        self.category_field_labels = [
            labels for field, labels in zip(fields, field_labels, strict=True) if field.block_type == 'categories'
        ]

        for action in all_actions:
            action_identifier = action.data['identifier']
            action_obj = Action(**{key: action.data[key] for key in ['identifier', 'name', 'plan_id', 'i18n']})
            action_name = action_obj.name.replace('\n', ' ')

            # FIXME: Right now, we print the user who made the last change to the action, which may be different from
            # the user who marked the action as complete.
            completed_by = action.completed_by
            completed_at = action.completed_at
            if completed_at is not None:
                completed_at = timezone.make_naive(completed_at, timezone=self.report.type.plan.tzinfo)
            append_to_key(identifier_label, action_identifier, 'identifier')
            append_to_key(action_label, action_name, 'name')
            if self.child_plans:
                append_to_key(plan_label, action_obj.plan.name, 'plan')
            for field, labels in zip(fields, field_labels, strict=True):
                values = field.block.extract_action_values(
                    self,
                    field.value,
                    action.data,
                    related_objects,
                    attribute_versions,
                )
                field_name = field.block.name
                if field_name == 'attribute':
                    field_name = f'{field_name}.{field.value.get("attribute_type").identifier}'
                assert len(labels) == len(values)
                self.formats.set_for_field(field, labels)
                values = [clean(v) for v in values]
                for label, value in zip(labels, values, strict=False):
                    append_to_key(label, value, field_name)
            append_to_key(completed_by_label, completed_by or '', 'completed_by')
            append_to_key(completed_at_label, completed_at, 'completed_at')
            self.formats.set_for_label(completed_at_label, self.formats.timestamp)
        if data and set(data.get(completed_at_label) or [None]) == {None}:
            data.pop(completed_at_label, None)
            data.pop(completed_by_label, None)
        return pl.DataFrame(data)

    def _get_aggregates(self, labels: Sequence[str], action_df: pl.DataFrame) -> pl.DataFrame | None:
        for label in labels:
            if label not in action_df.columns:
                return None
        if len(labels) == 0 or len(labels) > 2:
            raise ValueError('Only one or two dimensional pivot tables supported')
        action_df = action_df.fill_null('[' + _('Unknown') + ']')
        if len(labels) == 1:
            return action_df.group_by(labels).len().rename({'len': pgettext('Action model', 'Actions')})
        index = labels[0]
        # The pivot's columns are named by the values of `labels[1]`; one may be the index's name
        values = {str(value) for value in action_df.get_column(labels[1]).unique().to_list()}
        if index in values:
            renamed = unique_label(index, values | set(action_df.columns))
            action_df = action_df.rename({index: renamed})
            index = renamed
        return action_df.pivot(
            values=_('Identifier'),
            index=index,
            on=labels[1],
            aggregate_function='len',
        ).sort(index)

    def _pivot_specs(self) -> list[dict[str, Any]]:
        """Return the summary sheets the report can have; one per spec at most, none without phases."""
        # Look columns up by the field that made them: another field (e.g. the tasks, under a
        # plan's own term) may have asked for the same label and got it first
        phase = self.column_labels_by_block.get(('implementation_phase', _('Implementation phase')))
        parent = self.column_labels_by_block.get(('responsible_parties', pgettext('organization', 'Parent')))
        if phase is None:
            return []
        pivot_specs: list[dict[str, Any]] = [
            # Pivot sheet: Implementation phase
            {
                'group': (phase,),
                'type': 'pie',
            },
        ]
        if parent is not None:
            # Pivot sheet: Organization parent x Implementation phase
            pivot_specs.append({
                'group': (parent, phase),
                'type': 'column',
            })
        # Pivot sheet: Category (level) x Implementation phase
        for label in self.category_field_labels:
            assert len(label) == 1
            pivot_specs.append({
                'group': (label[0], phase),
                'type': 'column',
                'subtype': 'stacked',
            })
        return pivot_specs

    def post_process(self, action_df: pl.DataFrame):
        if self.report.disable_summary_sheets:
            return
        if getattr(self.report.type.plan.features, 'output_report_action_print_layout', False):
            write_action_summaries(self, action_df)

        pivot_specs = self._pivot_specs()
        sheet_number = 1

        def is_column_data_missing(field_label: str) -> bool:
            return field_label not in action_df or action_df.get_column(field_label).dtype.is_(pl.datatypes.Null)

        for spec in pivot_specs:
            grouping = spec['group']
            if any(is_column_data_missing(field_label) for field_label in grouping):
                continue

            aggregated = self._get_aggregates(grouping, action_df)
            if aggregated is None:
                continue
            sheet_name = _('Summary') + f' {sheet_number}'
            sheet_number += 1
            worksheet = self.workbook.add_worksheet(sheet_name)
            self._write_sheet(worksheet, aggregated, small=True)
            chart_type = spec['type']
            chart = self.workbook.add_chart({'type': chart_type, 'subtype': spec.get('subtype')})
            for i in range(aggregated.width - 1):
                series = {
                    'categories': [sheet_name, 1, 0, aggregated.height, 0],
                    'values': [sheet_name, 1, 1 + i, aggregated.height, 1 + i],
                    'name': [sheet_name, 0, 1 + i],
                }
                chart.add_series(series)
            if chart_type == 'column':
                chart.set_size({'width': 720, 'height': 576})
            worksheet.insert_chart('A' + str(aggregated.height + 2), chart)
