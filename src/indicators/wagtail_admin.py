from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from django import forms
from django.contrib import messages
from django.contrib.admin.utils import quote
from django.contrib.auth import REDIRECT_FIELD_NAME
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db.models import prefetch_related_objects
from django.forms import inlineformset_factory
from django.http import HttpResponseRedirect, QueryDict
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.functional import cached_property, lazy
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy as _, ngettext_lazy
from wagtail import hooks
from wagtail.admin.filters import WagtailFilterSet
from wagtail.admin.panels import (
    FieldPanel,
    FieldRowPanel,
    HelpPanel,
    InlinePanel,
    MultiFieldPanel,
    ObjectList,
    TabbedInterface,
)
from wagtail.admin.ui.tables import BooleanColumn, Column
from wagtail.admin.widgets.button import Button
from wagtail.snippets.models import register_snippet
from wagtail.snippets.views.snippets import SnippetViewSetGroup

import django_filters
from dal import autocomplete, forward as dal_forward
from generic_chooser.views import ModelChooserViewSet
from generic_chooser.widgets import AdminChooser
from wagtail_color_panel.edit_handlers import NativeColorPanel

from kausal_common.datasets.models import (
    DataPoint,
    Dataset,
    DatasetMetric,
    DatasetMetricComputation,
    DatasetSchema,
    DatasetSchemaScope,
)
from kausal_common.people.chooser import PersonChooser
from kausal_common.users import user_or_bust

from aplans.context_vars import ctx_instance, ctx_request, get_admin_cache
from aplans.wagtail_utils import _get_category_fields

from actions.category_admin import InitialPlanFormMixin, PanelFormMixin
from actions.models.plan import Plan
from admin_site.field_customization import register_customizable_fields
from admin_site.menu import GroupedMenu
from admin_site.utils import admin_req
from admin_site.viewsets import (
    InstancePermissionCheckedMixin,
    WatchCreateView,
    WatchDeleteView,
    WatchEditView,
    WatchIndexView,
    WatchViewSet,
)
from admin_site.wagtail import (
    AplansAdminModelForm,
    AplansTabbedInterface,
    BuiltInFieldCustomizationAwareEditHandlerMixin,
    CondensedInlinePanel,
    CustomizableBuiltInFieldPanel,
    get_dataset_listing_buttons,
    get_default_language_tab_heading,
    get_translation_tabs,
)
from content.terms import admin_term_gettext_lazy, admin_term_pgettext_lazy
from indicators.chooser import DimensionChooser, IndicatorValueChooser
from indicators.normalization import get_normalization_warnings
from indicators.panels import IndicatorMetricsInlinePanel
from indicators.permission_policy import DimensionPermissionPolicy
from indicators.usage import get_indicator_usage
from orgs.models import Organization

from .models import ActionIndicator, CommonIndicator, Dimension, Indicator, IndicatorLevel, PlanDimension, Quantity, Unit
from .models.goal_data_point import IndicatorGoalDataPoint

if TYPE_CHECKING:
    from collections.abc import Sequence

    from django.forms import ModelChoiceField
    from django.http import HttpRequest
    from wagtail.admin.menu import SubmenuMenuItem
    from wagtail.admin.panels.base import Panel

    from users.models import User


class UnitSuffixWidget(autocomplete.ListSelect2):
    """Select2 autocomplete for unit strings with an inline "per X" suffix."""

    def __init__(self, suffix: str = '', **kwargs):
        kwargs.setdefault('url', 'metric-unit-autocomplete')
        super().__init__(**kwargs)
        self.suffix = suffix

    def render(self, name, value, attrs=None, renderer=None):
        input_html = super().render(name, value, attrs, renderer)
        if not self.suffix:
            return input_html
        return format_html(
            '<div style="display:flex;align-items:center;gap:0.5em">'
            '{}<span style="white-space:nowrap">per <strong>{}</strong></span>'
            '</div>',
            input_html,
            self.suffix,
        )


class FactorForm(forms.ModelForm[DatasetMetric]):
    """
    Form for a single factor (DatasetMetric) with extra fields for the result metric.

    Each factor implicitly creates a computation: indicator_values x factor = result.
    The user enters the factor unit as a numerator (e.g. "tCO2e"); the implicit
    denominator is the indicator's unit ("per vehicle"). The result unit equals
    the factor's entered unit (since indicator_unit cancels out in the multiplication).
    """

    class Meta:
        model = DatasetMetric
        fields = ['label', 'unit']

    result_label = forms.CharField(
        required=True,
        label=_('Result'),
        help_text=_('The name of the computed value (indicator data \u00d7 factor) shown in charts, e.g. "Vehicle emissions"'),
    )

    def __init__(self, *args, indicator_unit_label: str = '', indicator_unit_short: str = '', **kwargs):
        super().__init__(*args, **kwargs)
        self._indicator_unit_label = indicator_unit_label
        self._indicator_unit_short = indicator_unit_short
        # Strip the "/{indicator_unit}" denominator for display
        initial = self.instance.unit if self.instance.pk else ''
        if initial and indicator_unit_short:
            suffix = f'/{indicator_unit_short}'
            initial = initial.removesuffix(suffix)
        # Replace the model's CharField with a Select2 autocomplete that allows
        # free-text entry. We must seed the current value as a choice so Select2
        # can render it, and set it as initial so it's selected on load.
        choices = [initial] if initial else []
        unit_field = autocomplete.Select2ListCreateChoiceField(
            required=False,
            widget=UnitSuffixWidget(suffix=indicator_unit_label),
            choice_list=choices,
        )
        self.fields['unit'] = unit_field
        # Force the rendered value — in a ModelForm the value normally comes from
        # the model instance, but we replaced the field so we need to set initial
        # (used when the form is unbound).
        self.initial['unit'] = initial
        # Pre-fill result_label from existing computation
        if self.instance.pk:
            comp = (
                DatasetMetricComputation.objects
                .filter(
                    operand_b=self.instance,
                    operand_a__isnull=True,
                )
                .select_related('target_metric')
                .first()
            )
            if comp:
                self.fields['result_label'].initial = comp.target_metric.label

    # Wagtail's edit action calls these on the forms of all formsets of the indicator form
    def defer_required_fields(self):
        pass

    def restore_required_fields(self):
        pass

    def save(self, commit=True):
        # Append "/{indicator_unit}" to form the compound factor unit before saving
        numerator = self.cleaned_data.get('unit', '').strip()
        if numerator and self._indicator_unit_short:
            self.instance.unit = f'{numerator}/{self._indicator_unit_short}'
        else:
            self.instance.unit = numerator
        return super().save(commit=commit)


def _make_factor_formset(  # noqa: ANN202
    schema,
    indicator_unit_label: str,
    indicator_unit_short: str,
    data=None,
):
    """Create the factor (DatasetMetric) formset with extra result fields."""
    FactorFormSet = inlineformset_factory(
        DatasetSchema,
        DatasetMetric,
        form=FactorForm,
        fields=['label', 'unit'],
        extra=0,
        can_delete=True,
    )
    kwargs: dict[str, Any] = {
        'instance': schema,
        'prefix': 'metrics',
        'form_kwargs': {
            'indicator_unit_label': indicator_unit_label,
            'indicator_unit_short': indicator_unit_short,
        },
    }
    if data:
        kwargs['data'] = data
    formset = FactorFormSet(**kwargs)
    # Exclude computed metrics (auto-created targets) from the queryset so
    # they don't appear as editable factor rows.
    if schema is not None:
        formset.queryset = formset.queryset.filter(computed_by__isnull=True)  # type: ignore[union-attr]
    return formset


class QuantityChooserViewSet(ModelChooserViewSet[Quantity]):
    icon = 'kausal-quantity'
    model = Quantity
    page_title = _('Choose a quantity')
    per_page = 10
    order_by = 'name'
    fields = ['name']


class QuantityChooser(AdminChooser):
    choose_one_text = _('Choose a quantity')
    choose_another_text = _('Choose another quantity')
    link_to_chosen_text = _('Edit this quantity')
    model = Quantity
    choose_modal_url_name = 'quantity_chooser:choose'


@hooks.register('register_admin_viewset')
def register_quantity_chooser_viewset():
    return QuantityChooserViewSet('quantity_chooser', url_prefix='quantity-chooser')


class DimensionCreateView(WatchCreateView[Dimension]):
    def save_instance(self):
        dimension = super().save_instance()
        plan = user_or_bust(self.request.user).get_active_admin_plan()
        PlanDimension.objects.get_or_create(plan=plan, dimension=dimension)
        return dimension


# `WatchEditView` only checks an object's plan for `PlanRelatedModel`s, which `Dimension` is not
class DimensionEditView(InstancePermissionCheckedMixin, WatchEditView[Dimension]):
    def dispatch(self, request, *args, **kwargs):
        user = user_or_bust(request.user)
        plans = DimensionPermissionPolicy().get_plans(self.object)
        if user.get_active_admin_plan() in plans:
            return super().dispatch(request, *args, **kwargs)
        adminable_plans = user.get_adminable_plans()
        plan = next((p for p in plans if p in adminable_plans), None)
        if plan is None:
            return super().dispatch(request, *args, **kwargs)
        querystring = QueryDict(mutable=True)
        querystring[REDIRECT_FIELD_NAME] = request.get_full_path()
        url = reverse('change-admin-plan', kwargs={'plan_id': plan.id})
        return HttpResponseRedirect(f'{url}?{querystring.urlencode()}')


class DimensionDeleteView(WatchDeleteView[Dimension]):
    def post(self, request, *args, **kwargs):
        dimension = self.object
        current_plan = request.user.get_active_admin_plan()
        other_plans = dimension.plans.exclude(plan=current_plan)
        if other_plans.exists():
            messages.error(
                request,
                _('Cannot delete dimension "%(dimension)s" at this time, please contact support.')
                % {
                    'dimension': dimension.name,
                },
            )
            return redirect(self.get_success_url())

        return super().post(request, *args, **kwargs)


class DimensionViewSet(WatchViewSet[Dimension]):
    model = Dimension
    list_per_page = 100
    icon = 'kausal-dimension'
    menu_label = _('Indicator dimensions')
    # The menu item is in `IndicatorGroup`
    add_to_admin_menu = False
    menu_item_is_registered = True
    url_prefix = 'indicators/dimension'
    list_display = ['name']
    add_view_class = DimensionCreateView
    edit_view_class = DimensionEditView
    delete_view_class = DimensionDeleteView
    bulk_delete_enabled = False

    panels = [
        FieldPanel('name'),
        InlinePanel(
            'categories',
            panels=[
                FieldPanel('name'),
                NativeColorPanel('default_color'),
            ],
            heading=_('Categories'),
        ),
    ]

    def get_queryset(self, request: HttpRequest):
        plan = user_or_bust(request.user).get_active_admin_plan()
        return Dimension.objects.filter(plans__plan=plan)


def get_shared_lookup_table_edit_handler[M: Quantity | Unit](
    model: type[M], panels: Sequence[Panel[Any, Any]], base_form_class: type[AplansAdminModelForm[M]]
) -> TabbedInterface[M, AplansAdminModelForm[M]]:
    # Units and quantities are shared between plans, so the tabs don't depend on the active plan
    instance = model()
    tabs = [
        ObjectList(list(panels), heading=lazy(get_default_language_tab_heading, str)(instance, _('General'))),
        *get_translation_tabs(instance, None, include_all_languages=True),
    ]
    return TabbedInterface[M, AplansAdminModelForm[M]](tabs, base_form_class=base_form_class).bind_to_model(model)


class QuantityForm(AplansAdminModelForm[Quantity]):
    def __init__(self, *args, **kwargs):
        self.plan = kwargs.pop('plan')
        super().__init__(*args, **kwargs)


class QuantityViewSet(WatchViewSet[Quantity]):
    model = Quantity
    list_per_page = 100
    icon = 'kausal-quantity'
    menu_label = _('Quantities')
    add_to_admin_menu = False
    menu_item_is_registered = True
    url_prefix = 'indicators/quantity'
    list_display = ['name_i18n']
    bulk_delete_enabled = False

    panels = [
        FieldPanel('name'),
    ]

    def get_edit_handler(self):
        return get_shared_lookup_table_edit_handler(Quantity, self.panels, QuantityForm)

    def get_queryset(self, request: HttpRequest):
        return Quantity.objects.order_by('name_i18n')


class UnitForm(AplansAdminModelForm[Unit]):
    def __init__(self, *args, **kwargs):
        self.plan = kwargs.pop('plan')
        super().__init__(*args, **kwargs)


class UnitViewSet(WatchViewSet[Unit]):
    model = Unit
    list_per_page = 100
    icon = 'kausal-unit'
    menu_label = _('Units')
    add_to_admin_menu = False
    menu_item_is_registered = True
    url_prefix = 'indicators/unit'
    list_display = ['name', 'short_name']
    bulk_delete_enabled = False

    panels = [
        FieldPanel('name'),
        FieldPanel('short_name'),
        FieldPanel('verbose_name'),
        FieldPanel('verbose_name_plural'),
    ]

    def get_edit_handler(self):
        return get_shared_lookup_table_edit_handler(Unit, self.panels, UnitForm)


class IndicatorForm(AplansAdminModelForm[Indicator]):
    LEVEL_CHOICES = (('', _('[not in active plan]')),) + Indicator.LEVELS

    level = forms.ChoiceField(choices=LEVEL_CHOICES, required=False)

    def __init__(self, *args, **kwargs):
        self.plan = kwargs.pop('plan')
        self.initial_plan_id = kwargs.pop('initial_plan_id', None)
        super().__init__(*args, **kwargs)

        if 'grouping_dimension' in self.fields:
            gd_field = cast('ModelChoiceField[Dimension]', self.fields['grouping_dimension'])
            if self.instance.pk is not None:
                gd_field.queryset = Dimension.objects.filter(
                    instances__indicator=self.instance,
                )
            else:
                gd_field.queryset = Dimension.objects.none()

        if self.instance.pk is not None:
            # We are editing an existing indicator. If the indicator is in the
            # active plan, set this form's `level` field to the proper value.
            try:
                indicator_level = IndicatorLevel.objects.get(indicator=self.instance, plan=self.plan)
                self.fields['level'].initial = indicator_level.level
            except IndicatorLevel.DoesNotExist:
                # Indicator is not in active plan
                pass
        else:
            self.fields['level'].initial = 'unspecified'

        # Inject the metrics formset into self.formsets so that
        # IndicatorMetricsInlinePanel can pick it up via self.form.formsets['metrics'].
        effective_plan = Plan.objects.get(id=self.initial_plan_id) if self.initial_plan_id else self.plan
        if self.instance.supports_factors(effective_plan):
            schema = self.instance.dataset_schema if self.instance.pk else None
            indicator_unit_label = ''
            indicator_unit_short = ''
            if self.instance.pk and self.instance.unit:
                unit = self.instance.unit
                indicator_unit_label = unit.name or unit.short_name or ''
                indicator_unit_short = unit.short_name or unit.name or ''
            self.formsets['metrics'] = _make_factor_formset(  # type: ignore[index]
                schema,
                indicator_unit_label,
                indicator_unit_short,
                data=self.data or None,
            )

    def get_dimension_ids_from_formset(self):
        if 'dimensions' not in self.formsets:
            return None
        fs = self.formsets['dimensions']
        if not hasattr(fs, 'cleaned_data'):
            return None
        sorted_form_data = sorted(fs.cleaned_data, key=lambda d: d.get('ORDER', 0))
        return [d['dimension'].id for d in sorted_form_data if not d.get('DELETE')]

    def clean_organization(self):
        # Disallow changing organization to one with different language for now because which language variants of
        # translatable form fields are present depends on the organization's language.
        organization = self.cleaned_data['organization']
        if self.instance.pk is not None and self.instance.organization.primary_language != organization.primary_language:
            raise ValidationError(
                _('Changing the organization to one with a different primary language is currently not supported'),
            )
        return organization

    def _post_clean(self) -> None:
        # Django runs the model's validation here, after clean(). Indicator.clean() has to check the grouping dimension
        # against the dimensions the formset is about to save, not the ones currently in the database.
        pending_dimension_ids = self.get_dimension_ids_from_formset()
        if pending_dimension_ids is not None:
            self.instance._pending_dimension_ids = pending_dimension_ids
        try:
            super()._post_clean()
        finally:
            if hasattr(self.instance, '_pending_dimension_ids'):
                del self.instance._pending_dimension_ids

    def clean(self):
        super().clean()

        common = self.cleaned_data.get('common')
        # Dimensions cannot be accessed from self.instance.dimensions yet
        new_dimensions = self.get_dimension_ids_from_formset()

        if common and new_dimensions is not None:
            common_indicator_dimensions = list(common.dimensions.values_list('dimension', flat=True))
            if new_dimensions != common_indicator_dimensions:
                # FIXME: At the moment there is a bug presumably in CondensedInlinePanel. If you try to remove the
                # dimensions of an indicator whose common indicator has dimensions, you will correctly get a validation
                # error and are presented again with the form, which will have the old dimensions in it. If you try to
                # save again without changing anything, the forms will the dimension formset will have 'DELETE' set to
                # true. Another weird issue: If, for example you add a new dimension to the indicator that's not in the
                # common indicator, you'll get this validation error but the condensed inline panel will be gone. WTF?
                # This may also affect CommonIndicatorForm.
                raise ValidationError(_('Dimensions must be the same as in common indicator'))

        effective_plan = Plan.objects.get(id=self.initial_plan_id) if self.initial_plan_id else self.plan
        if 'metrics' in self.formsets and effective_plan.features.enable_indicator_factors:
            if not self.formsets['metrics'].is_valid():
                raise ValidationError(_('Please correct the errors in the factors section.'))
            self._validate_no_data_in_deleted_factors()

        return self.cleaned_data

    def _validate_no_data_in_deleted_factors(self) -> None:
        """Prevent deletion of factors that have data points."""
        metrics_formset = self.formsets['metrics']
        for form in metrics_formset.forms:
            if not hasattr(form, 'cleaned_data') or not form.cleaned_data.get('DELETE'):
                continue
            factor = form.instance
            if not factor.pk:
                continue
            has_data = (
                DataPoint.objects.filter(metric=factor).exists() or IndicatorGoalDataPoint.objects.filter(metric=factor).exists()
            )
            if has_data:
                raise ValidationError(
                    _(
                        'The factor "%(label)s" has data and cannot be deleted. '
                        'Delete its data points first in the dataset editor.'
                    )
                    % {'label': factor.label},
                )

    @staticmethod
    def _has_new_factors(metrics_formset) -> bool:
        """Check if the factors formset has any new (non-deleted) factors."""
        if not metrics_formset.is_valid():
            return False
        return any(form_data and not form_data.get('DELETE') for form_data in metrics_formset.cleaned_data)

    def _ensure_dataset_schema(self, indicator: Indicator) -> DatasetSchema:
        """Auto-create a DatasetSchema for the indicator if it doesn't have one."""
        if indicator.dataset_schema is not None:
            return indicator.dataset_schema

        schema = DatasetSchema.objects.create(
            name=str(_('Indicator factors')),
            time_resolution=DatasetSchema.TimeResolution.YEARLY,
        )
        indicator_ct = ContentType.objects.get_for_model(Indicator)
        DatasetSchemaScope.objects.create(
            schema=schema,
            scope_content_type=indicator_ct,
            scope_id=indicator.pk,
        )
        indicator.dataset_schema = schema
        indicator.save(update_fields=['dataset_schema'])
        return schema

    def save(self, commit=True):  # noqa: C901, PLR0912
        initial_plan_id = self.initial_plan_id
        # Use initial_plan_id to detect mismatch between the active plan and the initial plan on form load.
        if initial_plan_id and str(initial_plan_id) != str(self.plan.id):
            initial_plan = Plan.objects.get(id=initial_plan_id)

            request = ctx_request.get()
            messages.add_message(
                request,
                messages.WARNING,
                _(
                    'While editing this indicator you have switched to a different plan. '
                    'This indicator was still saved with the original plan "%s".'
                )
                % initial_plan.name,
            )
            self.plan = initial_plan

        if self.instance.organization_id is None:
            self.instance.organization = self.plan.organization
        old_dimensions = list(self.instance.dimensions.values_list('dimension', flat=True))
        new_dimensions = self.get_dimension_ids_from_formset()
        if new_dimensions is not None and old_dimensions != new_dimensions:
            # Hopefully the user hasn't changed the dimensions by accident because now it's bye-bye, indicator values
            self.instance.latest_value = None
            self.instance.save()
            self.instance.values.all().delete()

        # Pop the metrics formset before super().save() —
        # ClusterForm.save() iterates self.formsets and would try to save them
        # with the Indicator as parent, but they belong to DatasetSchema.
        metrics_formset = self.formsets.pop('metrics', None)  # type: ignore[attr-defined]

        obj = super().save(commit)
        plan = self.plan
        for field_name, field in _get_category_fields(plan, Indicator, obj).items():
            field_data = self.cleaned_data.get(field_name)
            if field_data is None:
                continue
            cat_type = field.category_type
            obj.set_categories(cat_type, field_data, plan=plan)

        if commit:
            # The instance was saved already when we called `super().save()`, but things like the categories may have
            # changed afterwards without being committed.
            obj.save()

        # Save factors formset — auto-create DatasetSchema if needed
        if metrics_formset is None or not metrics_formset.is_valid():
            return obj

        # Before saving, delete result metrics for factors being removed.
        # The computation cascade (operand_b FK) only deletes the computation,
        # not the target_metric, so we must clean it up explicitly.
        if obj.dataset_schema is not None:
            self._delete_result_metrics_for_removed_factors(obj.dataset_schema, metrics_formset)

        has_new = self._has_new_factors(metrics_formset)
        if has_new:
            schema = self._ensure_dataset_schema(obj)
            metrics_formset.instance = schema
            metrics_formset.save()
        elif obj.dataset_schema is not None:
            # Save deletions/edits even when no new factors
            metrics_formset.instance = obj.dataset_schema
            metrics_formset.save()

        if len(getattr(metrics_formset, 'new_objects', [])):
            self._new_factors_were_added = True

        # Auto-create/update computations for each factor
        if obj.dataset_schema is not None:
            self._sync_factor_computations(obj.dataset_schema, metrics_formset)

        # If all factors were removed, clean up the now-empty schema and dataset
        if obj.dataset_schema is not None and not self._has_new_factors(metrics_formset):
            self._cleanup_empty_schema(obj)

        return obj

    @property
    def new_factors_were_added(self) -> bool:
        return getattr(self, '_new_factors_were_added', False)

    @staticmethod
    def _delete_result_metrics_for_removed_factors(schema: DatasetSchema, metrics_formset) -> None:
        """Delete result metrics whose factor is being removed."""
        for form in metrics_formset.forms:
            if not hasattr(form, 'cleaned_data') or not form.cleaned_data.get('DELETE'):
                continue
            factor = form.instance
            if not factor.pk:
                continue
            # Deleting the target_metric cascades to the computation too
            comps = DatasetMetricComputation.objects.filter(
                schema=schema,
                operand_a__isnull=True,
                operand_b=factor,
            ).select_related('target_metric')
            for comp in comps:
                comp.target_metric.delete()

    @staticmethod
    def _cleanup_empty_schema(indicator: Indicator) -> None:
        """Remove schema and dataset if no metrics remain after factor deletion."""
        schema = indicator.dataset_schema
        if schema is None:
            return
        if schema.metrics.exists():
            return
        # Delete associated datasets first, then the schema
        schema.datasets.all().delete()
        indicator.dataset_schema = None
        indicator.save(update_fields=['dataset_schema'])
        schema.delete()

    def _sync_factor_computations(self, schema: DatasetSchema, metrics_formset) -> None:
        """
        Auto-create/update computations for each factor.

        For each saved factor (DatasetMetric), if the user provided a result_label,
        create or update: NULL x factor = result_metric (operation=multiply).
        The factor's stored unit is compound (e.g. "tCO2e/mi"), and the result unit
        is the numerator (e.g. "tCO2e") because the indicator unit cancels out:
        indicator_unit x numerator/indicator_unit = numerator.
        """
        for form in metrics_formset.forms:
            if not hasattr(form, 'cleaned_data'):
                continue
            if form.cleaned_data.get('DELETE'):
                # Deleting a factor cascades to its computation via operand_b FK
                continue
            factor = form.instance
            if not factor.pk:
                continue
            result_label = form.cleaned_data.get('result_label', '').strip()
            if not result_label:
                # No result metric requested — clean up any existing computation
                DatasetMetricComputation.objects.filter(
                    schema=schema,
                    operand_a__isnull=True,
                    operand_b=factor,
                ).delete()
                continue

            # Result unit = numerator of factor's compound unit
            # (indicator_unit cancels: indicator_unit x numerator/indicator_unit = numerator)
            result_unit = form.cleaned_data.get('unit', '').strip()

            # Get or create the computation and target metric
            comp = (
                DatasetMetricComputation.objects
                .filter(
                    schema=schema,
                    operand_a__isnull=True,
                    operand_b=factor,
                )
                .select_related('target_metric')
                .first()
            )
            if comp:
                target = comp.target_metric
                target.label = result_label
                target.unit = result_unit
                target.save(update_fields=['label', 'unit'])
            else:
                target = DatasetMetric.objects.create(
                    schema=schema,
                    label=result_label,
                    unit=result_unit,
                )
                DatasetMetricComputation.objects.create(
                    schema=schema,
                    target_metric=target,
                    operation=DatasetMetricComputation.Operation.MULTIPLY,
                    operand_a=None,
                    operand_b=factor,
                )

    def _save_m2m(self) -> None:
        assert self.plan
        chosen_level = self.data['level']
        # Update related IndicatorLevel object, deleting it if chosen_level is empty or None
        try:
            indicator_level = IndicatorLevel.objects.get(indicator=self.instance, plan=self.plan)
            if chosen_level:
                indicator_level.level = chosen_level
                indicator_level.save()
            else:
                indicator_level.delete()
        except IndicatorLevel.DoesNotExist:
            # Indicator was not in active plan
            if chosen_level:
                IndicatorLevel.objects.create(
                    indicator=self.instance,
                    plan=self.plan,
                    level=chosen_level,
                )
        return super()._save_m2m()


def get_unit_display(obj: Indicator | CommonIndicator) -> str:
    unit = obj.unit
    if not unit:
        return ''
    return unit.short_name or unit.name


class IndicatorFilterSet(WagtailFilterSet):
    disconnected = django_filters.ChoiceFilter(
        label=_('Show indicators'),
        choices=(('2', _('not in active plan')), ('1', _('all'))),
        empty_label=_('in active plan'),
        method='filter_disconnected',
    )
    organization = django_filters.ModelChoiceFilter(label=_('Organization'), queryset=Organization.objects.none())

    class Meta:
        model = Indicator
        fields: list[str] = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not user_or_bust(self.request.user).is_superuser:
            del self.filters['organization']
            return
        # Only show organizations that have indicators and are related to the current plan
        orgs_with_indicators = Indicator.objects.values_list('organization')
        plan = get_admin_cache(self.request).plan
        organization_filter = cast('django_filters.ModelChoiceFilter', self.filters['organization'])
        organization_filter.queryset = plan.related_organizations.filter(id__in=orgs_with_indicators)

    def filter_disconnected(self, queryset, name, value):
        # Showing the indicators of the active plan is the default, which the index view applies
        if value != '2':
            return queryset
        plan = admin_req(self.request).user.get_active_admin_plan()
        return queryset.exclude(id__in=IndicatorLevel.objects.filter(plan=plan).values_list('indicator_id'))


class IndicatorInstanceContextMixin:
    """Make the indicator available as `ctx_instance`, which the edit handler needs for building the form class."""

    def get_context_instance(self) -> Indicator:
        raise NotImplementedError

    def dispatch(self, request, *args, **kwargs):
        with ctx_instance.activate(self.get_context_instance()):
            return super().dispatch(request, *args, **kwargs)  # type: ignore[misc]


class IndicatorEditHandler(
    BuiltInFieldCustomizationAwareEditHandlerMixin[Indicator, IndicatorForm], AplansTabbedInterface[Indicator, IndicatorForm]
):
    def get_form_class(self):
        request = ctx_request.get_admin_request()
        instance = ctx_instance.get_as_type(Indicator)
        plan = request.get_active_admin_plan()
        cat_fields = _get_category_fields(plan, Indicator, instance, with_initial=True)

        self.base_form_class = type(
            'IndicatorForm',
            (IndicatorForm,),
            {**cat_fields},
        )

        form_class = super().get_form_class()

        return form_class


def _get_normalization_warning_panels(instance: Indicator, user: User, plan: Plan) -> list[Panel]:
    panels: list[Panel] = []
    for warning in get_normalization_warnings(instance, user, plan):
        link = ''
        if warning.normalizer_url is not None:
            link = format_html(' <a href="{}">{}</a>', warning.normalizer_url, warning.normalizer_link_text)
        panels.append(HelpPanel(format_html('<p class="help-block help-warning">{}{}</p>', warning.message, link)))
    return panels


def _get_general_admin_settings_panels(is_general_admin: bool) -> list[Panel]:
    if not is_general_admin:
        return []
    return [FieldPanel('hide_from_indicator_list')]


def _get_basic_information_tab(instance: Indicator, request) -> ObjectList:
    """Get basic information tab for edit view."""
    panels: list[Panel] = []
    plan = request.user.get_active_admin_plan()
    is_general_admin = request.user.is_general_admin_for_plan(plan)
    is_linked_to_common_indicator = bool(instance and instance.common)
    dimensions_str: str = ', '.join(instance.dimensions.values_list('dimension__name', flat=True))
    if not dimensions_str:
        dimensions_str = str(_('none'))

    if instance and instance.pk:
        panels.extend(_get_normalization_warning_panels(instance, request.user, plan))

    # Basic panels
    indicator_settings_panels: list[Panel] = [
        CustomizableBuiltInFieldPanel('name'),
        CustomizableBuiltInFieldPanel('time_resolution'),
        CustomizableBuiltInFieldPanel('level'),
    ]
    if is_linked_to_common_indicator:
        info_text = _(
            'This indicator is linked to a common indicator, so quantity, unit and dimensions cannot be edited. '
            'Current quantity: %(quantity)s; unit: %(unit)s; dimensions: %(dimensions)s',
        ) % {
            'quantity': instance.quantity,
            'unit': instance.unit,
            'dimensions': dimensions_str,
        }
        indicator_settings_panels.insert(0, HelpPanel(f'<p class="help-block help-info">{info_text}</p>'))
    else:
        quantity_panel = FieldPanel('quantity', widget=autocomplete.ModelSelect2(url='quantity-autocomplete'))
        unit_panel = FieldPanel('unit', widget=autocomplete.ModelSelect2(url='unit-autocomplete'))
        indicator_settings_panels.insert(1, quantity_panel)
        indicator_settings_panels.insert(2, unit_panel)
        if is_general_admin:
            indicator_settings_panels.insert(4, CustomizableBuiltInFieldPanel('visibility'))
    indicator_settings_panels.extend(_get_general_admin_settings_panels(is_general_admin))
    panels.append(
        MultiFieldPanel(
            indicator_settings_panels,
            heading=_('Indicator settings'),
        ),
    )

    # Categories
    category_fields = _get_category_fields(plan, Indicator, instance, with_initial=True)
    category_panels = [FieldPanel(key, heading=field.label) for key, field in category_fields.items()]
    if category_panels:
        panels.append(MultiFieldPanel(category_panels, heading=_('Classification'), classname='collapsed'))

    # Further information
    panels.append(
        MultiFieldPanel(
            children=[
                CustomizableBuiltInFieldPanel('description'),
                CustomizableBuiltInFieldPanel('reference'),
            ],
            heading=_('Description'),
            classname='collapsed',
        ),
    )

    indicator_page_settings_panels = [FieldPanel('hide_indicator_graph'), FieldPanel('hide_indicator_table')]

    # Visualisation settings
    visualisation_settings_panels = [
        FieldRowPanel(
            children=[
                CustomizableBuiltInFieldPanel('min_value'),
                CustomizableBuiltInFieldPanel('max_value'),
            ],
        ),
        FieldRowPanel(
            children=[
                CustomizableBuiltInFieldPanel('ticks_count'),
                CustomizableBuiltInFieldPanel('ticks_rounding'),
            ],
        ),
        CustomizableBuiltInFieldPanel('value_rounding'),
        CustomizableBuiltInFieldPanel('show_total_line'),
        CustomizableBuiltInFieldPanel('show_trendline'),
        CustomizableBuiltInFieldPanel('desired_trend'),
        CustomizableBuiltInFieldPanel('data_categories_are_stackable'),
        FieldPanel('visualization_type'),
        FieldPanel('bar_type'),
        FieldPanel('grouping_dimension'),
        FieldPanel('pie_chart_year'),
    ]
    panels.append(
        MultiFieldPanel(
            indicator_page_settings_panels,
            heading=_('Indicator page settings'),
            classname='collapsed',
        )
    )

    panels.append(
        MultiFieldPanel(
            visualisation_settings_panels,
            heading=_('Visualization settings'),
            classname='collapsed',
        )
    )

    # Advanced settings
    advanced_panels: list[Panel] = [
        FieldPanel('organization', widget=autocomplete.ModelSelect2(url='organization-autocomplete')),
    ]
    if instance and instance.pk and not instance.dimensions.exists():
        advanced_panels.append(FieldPanel('reference_value', widget=IndicatorValueChooser(indicator_id=instance.id)))

    advanced_panels.append(
        FieldPanel('sort_key'),
    )

    advanced_panels.extend([
        FieldPanel('goal_description'),
        FieldPanel('non_quantified_goal'),
        FieldPanel('non_quantified_goal_date'),
    ])

    if instance and instance.pk and plan.kausal_paths_instance_uuid:
        advanced_panels.append(FieldPanel('kausal_paths_node_uuid'))

    if not is_linked_to_common_indicator and is_general_admin:
        advanced_panels.append(
            CondensedInlinePanel(
                'dimensions',
                panels=[FieldPanel('dimension', widget=DimensionChooser(include_plan_dimensions=True))],
                heading=_('Dimensions'),
            ),
        )

        # If the indicator has values, show a warning that these would be deleted by changing dimensions
        num_values = instance.values.count() if instance else 0
        if num_values:
            warning_text = ngettext_lazy(
                'If you change the dimensions of this indicator (currently %(dimensions)s), its single value will be deleted.',
                'If you change the dimensions of this indicator (currently %(dimensions)s), all its %(num)d '
                'values will be deleted.',
                num_values,
            ) % {
                'dimensions': dimensions_str,
                'num': num_values,
            }
            # Actually the warning shouldn't be a separate panel for logical reasons and because it would avoid
            # the ugly gap, but it seems nontrivial to do properly.
            advanced_panels.append(HelpPanel(f'<p class="help-block help-warning">{warning_text}</p>'))

    panels.append(
        MultiFieldPanel(advanced_panels, heading=_('Advanced settings'), classname='collapsed'),
    )

    return ObjectList(panels, heading=_('Basic information'))


def _get_contact_persons_tab() -> ObjectList:
    """Get contact persons tab for edit view."""
    panels: list[Panel] = [
        CondensedInlinePanel(
            'contact_persons',
            panels=[
                FieldPanel('person', widget=PersonChooser),
            ],
        ),
    ]
    return ObjectList(panels, heading=_('Contact persons'))


def _get_reporting_tab() -> ObjectList:
    """Get reporting tab for edit view."""
    panels: list[Panel] = [
        CustomizableBuiltInFieldPanel('internal_notes'),
        CustomizableBuiltInFieldPanel('updated_values_due_at'),
    ]
    return ObjectList(panels, heading=_('Reporting'))


def _get_dataset_editor_url(instance: Indicator | None) -> str | None:
    """Return the URL to the dataset editor for this indicator's factors, or None."""
    if instance is None or not instance.pk or instance.dataset_schema is None:
        return None
    try:
        from kausal_watch_extensions.dataset_editor import DatasetViewSet as DatasetEditorViewSet
    except ImportError:
        return None
    schema = instance.dataset_schema
    dataset = Dataset.objects.filter(schema=schema, scope_id=instance.pk).first()
    editor_vs = DatasetEditorViewSet()
    if dataset is not None:
        return reverse(editor_vs.get_url_name('edit'), args=[dataset.pk])
    url = reverse(editor_vs.get_url_name('add'))
    url += f'?dataset_schema_uuid={schema.uuid}&model=indicators.Indicator&object_id={instance.pk}'
    return url


def _get_dataset_editor_link_panel(instance: Indicator | None) -> HelpPanel | None:
    """Return a HelpPanel with a link to the dataset editor, or None if no schema exists."""
    if instance is None:
        return None
    schema = instance.dataset_schema
    if schema is None:
        return None
    url = _get_dataset_editor_url(instance)
    if url is None:
        return None
    dataset_exists = Dataset.objects.filter(schema=schema, scope_id=instance.pk).exists()
    label = _('Edit factor data') if dataset_exists else _('Add factor data')
    return HelpPanel(
        content=format_html('<a href="{}" class="button button-small button-secondary">{}</a>', url, label),
    )


def _get_relationships_tab(instance: Indicator | None = None) -> ObjectList:
    """Get relationships tab for edit view."""
    request = ctx_request.get()
    plan = get_admin_cache(request).plan

    actions_panels: list[Panel] = [
        InlinePanel(
            'related_actions',
            panels=[
                CustomizableBuiltInFieldPanel(
                    'action',
                    widget=autocomplete.ModelSelect2(
                        url='action-autocomplete',
                        forward=(dal_forward.Const(val=True, dst='only_modifiable'),),
                    ),
                ),
                CustomizableBuiltInFieldPanel('effect_type'),
                CustomizableBuiltInFieldPanel('indicates_action_progress'),
            ],
            # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
            heading=admin_term_gettext_lazy('Indicator for [[T:pl]]'),
        ),
    ]

    other_indicators_panels = [
        InlinePanel(
            'related_effects',
            panels=[
                FieldPanel('effect_indicator', widget=autocomplete.ModelSelect2(url='indicator-autocomplete')),
                FieldPanel('effect_type'),
                FieldPanel('confidence_level'),
            ],
            heading=_('Effects'),
        ),
        InlinePanel(
            'related_causes',
            panels=[
                FieldPanel('causal_indicator', widget=autocomplete.ModelSelect2(url='indicator-autocomplete')),
                FieldPanel('effect_type'),
                FieldPanel('confidence_level'),
            ],
            heading=_('Causes'),
        ),
    ]

    panels: list[Panel] = [
        FieldPanel('common', widget=autocomplete.ModelSelect2(url='common-indicator-autocomplete')),
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        MultiFieldPanel(actions_panels, heading=admin_term_pgettext_lazy('Action model', '[[T:pl]]')),
        MultiFieldPanel(other_indicators_panels, heading=_('Other indicators')),
    ]

    if plan.features.enable_indicator_factors:
        if instance is not None and not instance.supports_factors(plan):
            factors_panels: list[Panel] = [
                HelpPanel(content=_('Factors cannot be added to indicators that have dimensions in their data.')),
            ]
        else:
            editor_url = _get_dataset_editor_url(instance)
            if editor_url is not None:
                link_start = format_html('<a href="{}">', editor_url)
                link_end = mark_safe('</a>')
            else:
                link_start = ''
                link_end = ''
            help_content = format_html(
                str(
                    _(
                        "Factors are multiplied with this indicator's values to calculate a derived output, "
                        'such as total emissions or cost. '
                        'Add factor values to the {link_start}indicator data editor{link_end}.'
                    )
                ),
                link_start=link_start,
                link_end=link_end,
            )
            factors_panels = [
                HelpPanel(content=help_content),
                IndicatorMetricsInlinePanel(
                    'metrics',
                    panels=[
                        FieldPanel('label', heading=_('Name')),
                        FieldPanel('unit'),
                        FieldPanel('result_label'),
                    ],
                    label=_('factor'),
                ),
            ]
            dataset_link_panel = _get_dataset_editor_link_panel(instance)
            if dataset_link_panel is not None:
                factors_panels.append(dataset_link_panel)
            else:
                factors_panels.append(HelpPanel(content=_('Save the indicator after adding a factor to enable the data editor.')))
        panels.append(MultiFieldPanel(factors_panels, heading=_('Factors')))

    return ObjectList(panels, heading=_('Relationships'))


def get_indicator_panel(request: HttpRequest, instance: Indicator) -> IndicatorEditHandler:
    tabs = [
        _get_basic_information_tab(instance, request),
        _get_contact_persons_tab(),
        _get_reporting_tab(),
        _get_relationships_tab(instance),
        *get_translation_tabs(instance, request),
    ]
    return IndicatorEditHandler(tabs).bind_to_model(Indicator)


class IndicatorCreateView(InitialPlanFormMixin, IndicatorInstanceContextMixin, PanelFormMixin, WatchCreateView[Indicator]):
    def get_context_instance(self) -> Indicator:
        return self.new_indicator

    @cached_property
    def new_indicator(self) -> Indicator:
        instance = Indicator()
        self.initialize_instance(self.request, instance)
        return instance

    def get_panel(self):
        return get_indicator_panel(self.request, self.new_indicator)

    def get_success_url(self):
        user = user_or_bust(self.request.user)
        plan = user.get_active_admin_plan()
        assert self.object is not None
        # A change log message is written for the active plan, so only send the user on to write one
        # if they may modify the indicator in that plan. They may not, for instance, if they switched
        # plans while the form was open, in which case the indicator was saved for the original plan.
        if plan.features.enable_change_log and user.can_modify_indicator(self.object, plan=plan):
            change_log_create_url = reverse('wagtailsnippets_actions_indicatorchangelogmessage:add')
            return f'{change_log_create_url}?indicator={self.object.pk}'
        return super().get_success_url()


class IndicatorEditView(
    InitialPlanFormMixin, IndicatorInstanceContextMixin, InstancePermissionCheckedMixin, PanelFormMixin, WatchEditView[Indicator]
):
    _form: IndicatorForm

    def get_context_instance(self) -> Indicator:
        return self.object

    def get_panel(self):
        return get_indicator_panel(self.request, self.object)

    def form_valid(self, form: IndicatorForm, *args, **kwargs):
        self._form = form
        return super().form_valid(form, *args, **kwargs)

    def _get_active_tab(self) -> str:
        """Get the active tab hash from the form submission (e.g. 'tab-relationships')."""
        raw = self.request.POST.get('_active_tab', '')
        return raw.lstrip('#')

    def get_success_url(self):
        active_tab = self._get_active_tab()
        on_relationships_tab = active_tab in ('tab-relationships', 'panel-child-relationships-factors-section')
        redirect_to_factors = on_relationships_tab and self._form.new_factors_were_added
        # Only persist the active tab in the session when we want the
        # changelog flow to redirect back to the factors panel too.
        if redirect_to_factors:
            self.request.session['_active_tab'] = active_tab
        else:
            self.request.session.pop('_active_tab', None)
        plan = user_or_bust(self.request.user).get_active_admin_plan()
        if plan.features.enable_change_log:
            change_log_create_url = reverse('wagtailsnippets_actions_indicatorchangelogmessage:add')
            return f'{change_log_create_url}?indicator={self.object.pk}'
        # Redirect to the factors panel so the user can access the data editor link.
        if redirect_to_factors:
            return reverse(self.edit_url_name, args=[quote(self.object.pk)]) + '#panel-child-relationships-factors-section'
        return super().get_success_url()


class IndicatorIndexView(WatchIndexView[Indicator]):
    def get_base_queryset(self):
        qs = super().get_base_queryset()
        if self.request.GET.get('disconnected') not in ('1', '2'):
            plan = admin_req(self.request).user.get_active_admin_plan()
            qs = qs.filter(levels__plan=plan)
        return qs.prefetch_related('organization').prefetch_related('plans').prefetch_related('levels')

    def _get_title_column(self, *args, **kwargs) -> Column:
        return super()._get_title_column(*args, classname='kw-quiet-names', **kwargs)

    def _user_has_permission_for(self, action: str, instance: Indicator) -> bool:
        assert self.permission_policy is not None
        return self.permission_policy.user_has_permission_for_instance(self.request.user, action, instance)

    def get_edit_url(self, instance: Indicator):
        if not self._user_has_permission_for('change', instance):
            return None
        return super().get_edit_url(instance)

    def get_delete_url(self, instance: Indicator):
        if not self._user_has_permission_for('delete', instance):
            return None
        return super().get_delete_url(instance)

    def get_list_more_buttons(self, instance: Indicator):
        buttons = list(super().get_list_more_buttons(instance))
        # Tell editing the indicator apart from editing its data, which is in the same menu
        edit_url = self.get_edit_url(instance)
        for button in buttons:
            if edit_url and button.url == edit_url:
                button.label = _('Edit properties')
        request = admin_req(self.request)
        plan = request.user.get_active_admin_plan()
        # The button is built for every row of a listing, all for the same plan instance.
        prefetch_related_objects([plan], 'domains')
        view_url = instance.get_view_url(plan=plan, request=request)
        if view_url:
            buttons.append(
                Button(
                    _('View live'),
                    url=view_url,
                    icon_name='view',
                    attrs={'target': '_blank', 'title': _('View %s live') % Indicator._meta.verbose_name},
                    priority=60,
                )
            )
        # Shown in the row menu with the other indicator actions, not as row buttons
        dataset_buttons = [
            Button(button.label, url=cast('str', button.url), icon_name=button.icon_name, priority=70)
            for button in get_dataset_listing_buttons(self.request, instance)
        ]
        return [*buttons, *dataset_buttons]


class IndicatorDeleteView(WatchDeleteView[Indicator]):
    """
    Refuse to delete an indicator that a content block on a page still shows.

    The block would be left pointing at a missing indicator, which breaks the page in the public UI.
    """

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        usage = get_indicator_usage(self.object)
        context['indicator_usage'] = usage
        # The indicator may still be shown on pages of plans that the user can't administer. They need to know such
        # pages exist, as they block the deletion, but not what they are.
        user = user_or_bust(self.request.user)
        context['using_pages'] = [
            {'page': page, 'is_draft': is_draft, 'can_edit': page.permissions_for_user(user).can_edit()}
            for pages, is_draft in ((usage.pages, False), (usage.draft_pages, True))
            for page in pages
        ]
        return context

    def post(self, request, *args, **kwargs):
        if get_indicator_usage(self.object).blocks_deletion:
            messages.error(
                request,
                _('The indicator is still shown on pages. Remove it from the content blocks of these pages first.'),
            )
            return self.get(request, *args, **kwargs)
        return super().post(request, *args, **kwargs)


class IndicatorViewSet(WatchViewSet[Indicator]):
    model = Indicator
    list_per_page = 100
    icon = 'kausal-indicator'
    menu_label = _('Indicators')
    url_prefix = 'indicators/indicator'
    list_display = [
        'name',
        'organization',
        Column('unit', label=_('Unit'), accessor=get_unit_display),
        'quantity',
        BooleanColumn('has_data', label=_('Has data')),
    ]
    search_fields = ['name']
    # Search the database like the ModelAdmin did, as the search index cannot filter by plan
    search_backend_name = None
    filterset_class = IndicatorFilterSet
    bulk_delete_enabled = False
    index_view_class = IndicatorIndexView
    add_view_class = IndicatorCreateView
    edit_view_class = IndicatorEditView
    delete_view_class = IndicatorDeleteView
    delete_template_name = 'indicators/indicator_delete.html'

    edit_handler = ObjectList([FieldPanel('name')], base_form_class=IndicatorForm)

    def get_queryset(self, request: HttpRequest):
        user = user_or_bust(request.user)
        plan = get_admin_cache(request).plan
        return Indicator.objects.qs.adminable_in_plan_by(user, plan).select_related('unit', 'quantity')


class CommonIndicatorForm(AplansAdminModelForm[CommonIndicator]):
    def __init__(self, *args, **kwargs):
        self.plan = kwargs.pop('plan')
        super().__init__(*args, **kwargs)

    def clean(self):
        if self.instance.pk and 'dimensions' in self.formsets:
            # Dimensions cannot be accessed from self.instance.dimensions yet
            sorted_form_data = sorted(self.formsets['dimensions'].cleaned_data, key=lambda d: d.get('ORDER', 0))
            new_dimensions = [d['dimension'].id for d in sorted_form_data if not d.get('DELETE')]
            for indicator in self.instance.indicators.all():
                indicator_dimensions = list(indicator.dimensions.values_list('dimension', flat=True))
                if new_dimensions != indicator_dimensions:
                    raise ValidationError(_('Dimensions must be the same as in all indicators linked to this one'))
        return super().clean()


COMMON_INDICATOR_BASIC_PANELS: list[Panel[Any]] = [
    FieldPanel('identifier'),
    FieldPanel('name'),
    FieldPanel('description'),
]


def get_common_indicator_panel(instance: CommonIndicator) -> ObjectList[CommonIndicator, CommonIndicatorForm]:
    basic_panels = list(COMMON_INDICATOR_BASIC_PANELS)

    # Some fields should only be editable if no indicator is linked to the common indicator
    if not instance.pk or not instance.indicators.exists():
        basic_panels.insert(1, FieldPanel('quantity'))
        basic_panels.insert(2, FieldPanel('unit'))
        basic_panels.append(
            CondensedInlinePanel(
                'dimensions',
                panels=[
                    FieldPanel('dimension'),
                ],
                heading=_('Dimensions'),
            )
        )
    else:
        dimensions_str: str = ', '.join(instance.dimensions.values_list('dimension__name', flat=True))
        if not dimensions_str:
            dimensions_str = str(_('none'))
        info_text = _(
            'This common indicator has indicators linked to it, so quantity, unit and dimensions cannot '
            'be edited. Current quantity: %(quantity)s; unit: %(unit)s; dimensions: %(dimensions)s'
        ) % {
            'quantity': instance.quantity,
            'unit': instance.unit,
            'dimensions': dimensions_str,
        }
        basic_panels.insert(0, HelpPanel(f'<p class="help-block help-info">{info_text}</p>'))

    return ObjectList[CommonIndicator, CommonIndicatorForm](basic_panels, base_form_class=CommonIndicatorForm).bind_to_model(
        CommonIndicator
    )


class CommonIndicatorCreateView(PanelFormMixin, WatchCreateView[CommonIndicator]):
    def get_panel(self):
        return get_common_indicator_panel(CommonIndicator())


class CommonIndicatorEditView(PanelFormMixin, WatchEditView[CommonIndicator]):
    def get_panel(self):
        return get_common_indicator_panel(self.object)


class CommonIndicatorViewSet(WatchViewSet[CommonIndicator]):
    model = CommonIndicator
    list_per_page = 100
    icon = 'kausal-common-indicator'
    menu_label = _('Common indicators')
    # The "Indicators" menu adds the menu item
    add_to_admin_menu = False
    menu_item_is_registered = True
    url_prefix = 'indicators/commonindicator'
    list_display = ['name', Column('unit', label=_('Unit'), accessor=get_unit_display), 'quantity']
    search_fields = ['name']
    bulk_delete_enabled = False
    add_view_class = CommonIndicatorCreateView
    edit_view_class = CommonIndicatorEditView

    edit_handler = ObjectList(COMMON_INDICATOR_BASIC_PANELS, base_form_class=CommonIndicatorForm)


class IndicatorGroup(SnippetViewSetGroup):
    menu_label = _('Indicators')
    menu_icon = 'kausal-indicator'
    menu_order = 20
    items = (IndicatorViewSet, CommonIndicatorViewSet, DimensionViewSet, UnitViewSet, QuantityViewSet)

    def get_menu_item(self, order: int | None = None) -> SubmenuMenuItem:
        menu_item = cast('SubmenuMenuItem', super().get_menu_item(order))
        items = menu_item.menu.registered_menu_items
        # Set the indicators apart from the things that are used to describe them
        menu_item.menu = GroupedMenu([items[:2], items[2:]])
        return menu_item


register_snippet(IndicatorGroup)


# Built-in fields of indicators that plan admins may customize. These mirror the
# `CustomizableBuiltInFieldPanel` declarations of the indicator edit form, which is built per request and
# hence cannot be derived automatically.
register_customizable_fields(
    Indicator,
    [
        'name',
        'time_resolution',
        # 'level' is deliberately absent: it is a form-only field backed by `IndicatorLevel`, so a
        # customization for it could not pass `BuiltInFieldCustomization.clean()`.
        'visibility',
        'description',
        'reference',
        'min_value',
        'max_value',
        'ticks_count',
        'ticks_rounding',
        'value_rounding',
        'show_total_line',
        'show_trendline',
        'desired_trend',
        'data_categories_are_stackable',
        'internal_notes',
        'updated_values_due_at',
    ],
)

register_customizable_fields(ActionIndicator, ['action', 'effect_type', 'indicates_action_progress'])
