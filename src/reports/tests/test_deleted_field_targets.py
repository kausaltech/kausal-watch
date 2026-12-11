"""
Report template fields whose chosen attribute or category type has been deleted.

Deleting an attribute or category type removes the fields that chose it from the plan's report templates. Templates
may still hold such dangling fields from before that cleanup existed. The stream field resolves the id of the deleted
object to None, and everything that goes through a template's fields must leave such a field out instead of crashing.
"""

from __future__ import annotations

from io import BytesIO

from django.contrib.contenttypes.models import ContentType
from django.utils.translation import pgettext
from wagtail.blocks.stream_block import StreamValue

import polars as pl
import pytest

from actions.models import Action
from actions.models.attributes import AttributeType
from actions.models.category import CategoryType
from actions.tests.factories import AttributeTypeFactory, CategoryTypeFactory, PlanFactory
from reports.blocks.report_comparison_block import comparable_fields
from reports.models import ReportType
from reports.template_editor import report_template_editor_available
from reports.utils import remove_fields_with_missing_choosers, usable_report_fields
from reports.wagtail_admin import report_template_field_labels

from .factories import ReportTypeFactory
from .fixtures import *
from .test_graphql_schema import query_values_for_action

pytestmark = pytest.mark.django_db


def make_chooser_dangle(report_type: ReportType, chooser_key: str) -> ReportType:
    """Point the template's `chooser_key` choosers to an object that does not exist, and reload the template."""
    model = CategoryType if chooser_key == 'category_type' else AttributeType
    missing_pk = (model.objects.order_by('-pk').values_list('pk', flat=True).first() or 0) + 1000
    raw_data = []
    for child in report_type.fields.raw_data:
        value = child.get('value') or {}
        raw_data.append({**child, 'value': {**value, chooser_key: missing_pk}} if chooser_key in value else child)
    report_type.fields = StreamValue(report_type.fields.stream_block, raw_data, is_lazy=True)
    report_type.save(update_fields=['fields'])
    return ReportType.objects.get(pk=report_type.pk)


@pytest.fixture
def report_type_with_dangling_category_type(report_with_all_attributes) -> ReportType:
    return make_chooser_dangle(report_with_all_attributes.type, 'category_type')


class TestDeletionRemovesFields:
    def test_fields_are_removed_once_the_deletion_is_committed(
        self, django_capture_on_commit_callbacks, report_with_all_attributes, category_type
    ):
        report_type = report_with_all_attributes.type
        field_count = len(report_type.fields)

        with django_capture_on_commit_callbacks() as callbacks:
            category_type.delete()
            report_type.refresh_from_db()
            # The deletion takes no locks on templates
            assert len(report_type.fields) == field_count
        for callback in callbacks:
            callback()

        report_type.refresh_from_db()
        assert len(report_type.fields) == field_count - 1

    def test_deleting_category_type_removes_its_fields(
        self, django_capture_on_commit_callbacks, report_with_all_attributes, category_type
    ):
        report_type = report_with_all_attributes.type
        field_count = len(report_type.fields)

        with django_capture_on_commit_callbacks(execute=True):
            category_type.delete()

        report_type.refresh_from_db()
        assert len(report_type.fields) == field_count - 1
        assert 'categories' not in [field.block_type for field in report_type.fields]

    def test_deleting_attribute_type_removes_its_fields(
        self, django_capture_on_commit_callbacks, report_with_all_attributes, action_attribute_type__text
    ):
        report_type = report_with_all_attributes.type
        deleted_pk = action_attribute_type__text.pk
        field_count = len(report_type.fields)

        with django_capture_on_commit_callbacks(execute=True):
            action_attribute_type__text.delete()

        report_type.refresh_from_db()
        assert len(report_type.fields) == field_count - 1
        assert deleted_pk not in [child['value'].get('attribute_type') for child in report_type.fields.raw_data]
        # The other attribute fields stay
        assert [field.block_type for field in report_type.fields].count('attribute') == 6

    def test_deleting_category_type_removes_fields_of_attribute_types_it_cascades_to(
        self,
        django_capture_on_commit_callbacks,
        report_with_all_attributes,
        category_type,
        action_attribute_type__category_choice,
    ):
        # Deleting the category type deletes the category choice attribute type that chooses from it
        action_attribute_type__category_choice.attribute_category_type = category_type
        action_attribute_type__category_choice.save()
        report_type = report_with_all_attributes.type
        field_count = len(report_type.fields)

        with django_capture_on_commit_callbacks(execute=True):
            category_type.delete()

        assert not AttributeType.objects.filter(pk=action_attribute_type__category_choice.pk).exists()
        report_type.refresh_from_db()
        assert len(report_type.fields) == field_count - 2
        attribute_type_pks = [child['value'].get('attribute_type') for child in report_type.fields.raw_data]
        assert action_attribute_type__category_choice.pk not in attribute_type_pks

    def test_cascades_clean_templates_choosing_each_others_types(self, django_capture_on_commit_callbacks, plan):
        # Each template has the categories of one type and a category choice field choosing from the other, the case
        # where locking only each call's own candidates could deadlock two concurrent deletions
        x, y = CategoryTypeFactory.create(plan=plan), CategoryTypeFactory.create(plan=plan)
        x_choice, y_choice = (
            AttributeTypeFactory.create(
                object_content_type=ContentType.objects.get_for_model(Action),
                scope=plan,
                format=AttributeType.AttributeFormat.CATEGORY_CHOICE,
                attribute_category_type=category_type,
            )
            for category_type in (x, y)
        )
        template_a = ReportTypeFactory.create(
            plan=plan, fields__0__categories__category_type=x, fields__1__attribute__attribute_type=y_choice
        )
        template_b = ReportTypeFactory.create(
            plan=plan, fields__0__categories__category_type=y, fields__1__attribute__attribute_type=x_choice
        )

        with django_capture_on_commit_callbacks(execute=True):
            x.delete()

        template_a.refresh_from_db()
        template_b.refresh_from_db()
        assert [child['type'] for child in template_a.fields.raw_data] == ['attribute']
        assert template_a.fields.raw_data[0]['value']['attribute_type'] == y_choice.pk
        assert [child['type'] for child in template_b.fields.raw_data] == ['categories']
        assert template_b.fields.raw_data[0]['value']['category_type'] == y.pk

        with django_capture_on_commit_callbacks(execute=True):
            y.delete()

        template_a.refresh_from_db()
        template_b.refresh_from_db()
        assert len(template_a.fields) == 0
        assert len(template_b.fields) == 0

    def test_templates_of_other_plans_are_left_alone(
        self, django_capture_on_commit_callbacks, report_with_all_attributes, category_type
    ):
        # Another plan's template cannot choose this plan's category type, but one with the same raw value must stay
        other_report_type = ReportTypeFactory.create(plan=PlanFactory.create(), fields__0='implementation_phase')
        raw_data = [*other_report_type.fields.raw_data, {'type': 'categories', 'value': {'category_type': category_type.pk}}]
        other_report_type.fields = StreamValue(other_report_type.fields.stream_block, raw_data, is_lazy=True)
        other_report_type.save()

        with django_capture_on_commit_callbacks(execute=True):
            category_type.delete()

        other_report_type.refresh_from_db()
        assert len(other_report_type.fields) == 2


class TestDanglingFieldsAreSkipped:
    def test_usable_report_fields_leaves_out_dangling_category_type(self, report_type_with_dangling_category_type):
        report_type = report_type_with_dangling_category_type
        block_types = [field.block_type for field in usable_report_fields(report_type)]
        assert 'categories' not in block_types
        assert len(block_types) == len(report_type.fields) - 1

    def test_usable_report_fields_leaves_out_dangling_attribute_type(self, report_with_all_attributes):
        report_type = make_chooser_dangle(report_with_all_attributes.type, 'attribute_type')
        block_types = [field.block_type for field in usable_report_fields(report_type)]
        assert 'attribute' not in block_types
        assert len(block_types) == len(report_type.fields) - 7

    def test_excel_export(
        self, report_type_with_dangling_category_type, report_with_all_attributes, actions_having_attributes, category_type
    ):
        report = report_type_with_dangling_category_type.reports.get(pk=report_with_all_attributes.pk)

        excel_output = report.get_xlsx_exporter().generate_xlsx()

        df = pl.read_excel(BytesIO(excel_output), sheet_name=pgettext('Action model', 'Actions'), engine='openpyxl')
        assert df.height == len(actions_having_attributes)
        assert str(category_type.name) not in df.columns

    def test_template_field_labels(self, report_type_with_dangling_category_type):
        report_type = report_type_with_dangling_category_type
        assert len(report_template_field_labels(report_type)) == len(usable_report_fields(report_type))

    def test_comparable_fields(self, report_type_with_dangling_category_type):
        report_type = report_type_with_dangling_category_type
        field_ids = [field_id for field_id, _label in comparable_fields(report_type)]
        categories_field_ids = [str(f.id) for f in report_type.fields if f.block_type == 'categories']
        assert categories_field_ids
        assert field_ids
        assert not set(categories_field_ids) & set(field_ids)

    @pytest.mark.usefixtures('plan_with_report_and_attributes')
    def test_values_for_action(self, graphql_client_query_data, plan, report_with_all_attributes, user):
        action = plan.actions.first()
        action.mark_as_complete_for_report(report_with_all_attributes, user)
        make_chooser_dangle(report_with_all_attributes.type, 'category_type')

        values = query_values_for_action(graphql_client_query_data, plan, action.identifier)

        typenames = [value['__typename'] for report_values in values if report_values for value in report_values]
        assert typenames
        assert 'ActionCategoryReportValue' not in typenames


def test_dashboard_export_skips_column_of_deleted_attribute_type(plan_with_pages, superuser):
    from django.contrib.contenttypes.models import ContentType

    from actions.models import Action
    from actions.tests.factories import AttributeTypeFactory

    plan = plan_with_pages
    public_attribute_type = AttributeTypeFactory.create(
        object_content_type=ContentType.objects.get_for_model(Action),
        scope=plan,
        instances_visible_for=AttributeType.VisibleFor.PUBLIC,
        format=AttributeType.AttributeFormat.TEXT,
    )
    missing_pk = public_attribute_type.pk + 1000
    page = plan.get_action_list_page()
    assert page is not None
    page.dashboard_columns = [
        ('attribute', {'attribute_type': public_attribute_type}),
        ('attribute', {'attribute_type': None}),
    ]
    page.save()
    raw_data = list(page.dashboard_columns.raw_data)
    raw_data[1] = {**raw_data[1], 'value': {**raw_data[1]['value'], 'attribute_type': missing_pk}}
    page.dashboard_columns = StreamValue(page.dashboard_columns.stream_block, raw_data, is_lazy=True)
    page.save()
    plan.refresh_from_db()

    report_type = ReportType.generate_for_plan_dashboard(plan, superuser)

    attribute_types = [child.value['attribute_type'] for child in report_type.fields if child.block_type == 'attribute']
    assert attribute_types == [public_attribute_type]


@pytest.mark.skipif(not report_template_editor_available(), reason='the form keeps unsent fields only with the editor')
def test_template_edit_racing_a_deletion_does_not_put_back_its_fields(
    django_capture_on_commit_callbacks, report_with_all_attributes, category_type, plan_admin_user
):
    from reports.wagtail_admin import ReportTypeViewSet

    report_type = ReportType.objects.get(pk=report_with_all_attributes.type.pk)
    field_count = len(report_type.fields)
    form_class = ReportTypeViewSet().get_edit_handler().get_form_class()
    # The fields aren't sent, so the form keeps the ones it has read
    form = form_class(data={'name': 'Renamed'}, instance=report_type, plan=report_type.plan, for_user=plan_admin_user)
    assert form.is_valid(), form.errors

    # The category type is deleted after the form has read and validated the fields, before it saves them
    with django_capture_on_commit_callbacks(execute=True):
        category_type.delete()
    form.save()

    report_type.refresh_from_db()
    assert report_type.name == 'Renamed'
    assert len(report_type.fields) == field_count - 1
    assert 'categories' not in [field.block_type for field in report_type.fields]


@pytest.mark.skipif(not report_template_editor_available(), reason='the form keeps unsent fields only with the editor')
def test_template_edit_committed_after_the_deletions_cleanup_is_checked_again(
    django_capture_on_commit_callbacks, report_with_all_attributes, category_type, plan_admin_user, monkeypatch
):
    from reports import wagtail_admin
    from reports.wagtail_admin import ReportTypeViewSet

    report_type = ReportType.objects.get(pk=report_with_all_attributes.type.pk)
    field_count = len(report_type.fields)
    form_class = ReportTypeViewSet().get_edit_handler().get_form_class()
    form = form_class(data={'name': 'Renamed'}, instance=report_type, plan=report_type.plan, for_user=plan_admin_user)
    assert form.is_valid(), form.errors
    # The form checks the fields while the deletion hasn't been committed yet, so their category type still exists
    monkeypatch.setattr(wagtail_admin, 'remove_fields_with_missing_choosers', lambda _report_type: 0)
    # The deletion is committed and cleaned up before the edit is
    with django_capture_on_commit_callbacks(execute=True):
        category_type.delete()

    with django_capture_on_commit_callbacks(execute=True):
        form.save()

    report_type.refresh_from_db()
    assert report_type.name == 'Renamed'
    assert len(report_type.fields) == field_count - 1
    assert 'categories' not in [field.block_type for field in report_type.fields]


def test_remove_fields_with_missing_choosers_keeps_fields_of_existing_types(report_with_all_attributes):
    report_type = ReportType.objects.get(pk=report_with_all_attributes.type.pk)
    field_count = len(report_type.fields)

    assert remove_fields_with_missing_choosers(report_type) == 0
    assert len(report_type.fields) == field_count

    report_type = make_chooser_dangle(report_type, 'category_type')
    assert remove_fields_with_missing_choosers(report_type) == 1
    assert len(report_type.fields) == field_count - 1
