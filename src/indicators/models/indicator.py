from __future__ import annotations

import typing
import uuid
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any, ClassVar, Self, cast, override

import reversion
from django.contrib.admin import display
from django.contrib.contenttypes.fields import GenericRelation
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Manager, OneToOneField, Q
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext_lazy as _, pgettext_lazy
from modelcluster.fields import ParentalKey, ParentalManyToManyField
from modelcluster.models import ClusterableModel
from modeltrans.fields import TranslationField
from modeltrans.manager import MultilingualQuerySet
from wagtail.fields import RichTextField
from wagtail.search.queryset import SearchableQuerySetMixin

from dateutil.relativedelta import relativedelta
from modelsearch import index

from kausal_common.models.rich_text import RichTextEditorCompatibleMixin
from kausal_common.models.types import MLModelManager, ModelManager

from aplans.utils import (
    IdentifierField,
    IndirectPlanRelatedModel,
    ModificationTracking,
    PlanRelatedModelQuerySet,
    RestrictedVisibilityModel,
)

from indicators.models.common_indicator import CommonIndicator, CommonIndicatorNormalizator
from indicators.models.import_log import IndicatorValuesImportLog
from indicators.models.values import IndicatorValue, IndicatorValueCategory
from orgs.models import Organization
from search.backends import TranslatedAutocompleteField, TranslatedSearchField
from search.models import SearchableModel

if typing.TYPE_CHECKING:
    from kausal_common.datasets.models import DatasetSchema
    from kausal_common.models.types import FK, M2M, OneToOne, RevMany
    from kausal_common.users import UserOrAnon

    from aplans.schema_context import WatchGraphQLContext
    from aplans.types import WatchRequest
    from aplans.utils import (
        AdminSaveContext,
    )

    from actions.models import Action
    from actions.models.category import Category, CategoryType
    from actions.models.plan import Plan, PlanQuerySet
    from admin_site.models import BaseChangeLogMessage
    from indicators.models.action_links import ActionIndicator
    from indicators.models.contact_persons import IndicatorContactPerson
    from indicators.models.dimensions import IndicatorDimension
    from indicators.models.metadata import Unit
    from indicators.models.relationships import RelatedIndicator
    from indicators.models.values import IndicatorGoal
    from indicators.permission_policy import IndicatorPermissionPolicy
    from paths_integration.__generated__.graphql_client.node_values import NodeValuesNodeMetricDim
    from people.models import Person
    from users.models import User


class IndicatorQuerySet(SearchableQuerySetMixin, MultilingualQuerySet['Indicator'], PlanRelatedModelQuerySet['Indicator']):
    @override
    def in_plan(self, plan: Plan) -> Self:
        return self.filter(plans__in=[plan])

    @override
    def in_plan_qs(self, plan_qs: PlanQuerySet) -> Self:
        return self.filter(plans__in=plan_qs)

    def modifiable_by(self, user: User) -> Self:
        if user.is_superuser:
            return self
        person = user.get_corresponding_person()
        query = Q(pk__in=user.get_org_admin_indicators().values('pk'))
        if person:
            # The general admin clauses are the queryset counterpart of
            # Indicator.get_plans_with_access(), which decides the same thing for a single indicator.
            admin_plans = list(person.general_admin_plans.all())
            query |= Q(plans__in=admin_plans)
            query |= Q(organization__plans__in=admin_plans)
            query |= Q(plans__isnull=True) & Q(organization__in=Organization.objects.qs.available_for_plans(admin_plans))
            query |= Q(contact_persons__person=person)
        return self.filter(query).distinct()

    def available_for_plan(self, plan: Plan):
        related_orgs = Organization.objects.qs.available_for_plan(plan)
        return self.filter(organization__in=related_orgs)

    def adminable_in_plan_by(self, user: User, plan: Plan) -> Self:
        """
        Filter to the indicators the user may work with in the admin of `plan`.

        Everybody gets the indicators of the plan; whether they may also edit them depends on their
        roles. General plan admins additionally get the indicators that the plan may connect, so
        that they can find and connect them. Superusers get everything owned by an organization
        related to the plan.
        """
        # Every clause is a subquery so that the filter needs no join, which would list an indicator
        # once per plan that has connected it.
        query = Q(pk__in=Indicator.objects.qs.in_plan(plan).values('pk'))
        if user.is_superuser:
            return self.filter(query | Q(pk__in=Indicator.objects.qs.available_for_plan(plan).values('pk')))
        if user.is_general_admin_for_plan(plan):
            # The indicators that the plan has access to without having connected them, i.e. the
            # queryset counterpart of Indicator.get_plans_with_access() for this plan
            owned_by_plan_organization = Indicator.objects.qs.filter(organization__plans=plan)
            unconnected = Indicator.objects.qs.filter(
                plans__isnull=True,
                organization__in=Organization.objects.qs.available_for_plan(plan),
            )
            query |= Q(pk__in=owned_by_plan_organization.values('pk')) | Q(pk__in=unconnected.values('pk'))
        return self.filter(query)

    def visible_for_user(self, user: UserOrAnon | None) -> Self:
        """
        Filter by visibility for a specific user.

        Indicators marked as internal are only shown to the staff of a plan that uses them,
        i.e. to users with admin access to it. Being authenticated is not by itself enough.

        A None value is interpreted identically to a non-authenticated user
        """
        is_public = Q(visibility=RestrictedVisibilityModel.VisibilityState.PUBLIC)
        if user is None or not user.is_authenticated:
            return self.filter(is_public)
        if user.is_superuser:
            return self
        # A subquery so that the filter needs no join, which would list an indicator
        # once per plan that has connected it.
        staff_indicators = Indicator.objects.qs.filter(plans__in=user.get_adminable_plans())
        return self.filter(is_public | Q(pk__in=staff_indicators.values('pk')))

    def visible_for_public(self) -> Self:
        return self.visible_for_user(None)

    if TYPE_CHECKING:

        @classmethod
        def as_manager(cls) -> Manager[Indicator]:  # type: ignore[override]
            return super().as_manager()


if TYPE_CHECKING:

    class IndicatorManager(MLModelManager['Indicator', IndicatorQuerySet]):
        pass

else:
    IndicatorManager = MLModelManager.from_queryset(IndicatorQuerySet)


class VisualizationType(models.TextChoices):
    BAR_CHART = 'bar_chart', _('Bar chart')
    LINE_CHART = 'line_chart', _('Line chart')
    AREA_CHART = 'area_chart', _('Area chart')
    PIE_CHART = 'pie_chart', _('Pie chart')
    SUMMARY = 'summary', _('Summary')


class IndicatorNonQuantifiedGoalTarget(models.TextChoices):
    INCREASE = 'increase', _('Increase')
    DECREASE = 'decrease', _('Decrease')


@dataclass
class NormalizationGap:
    """Values and goals of an indicator that one of its normalizers has not normalized."""

    normalizer: CommonIndicator
    # The organization's indicator for `normalizer`; without it, nothing can be normalized by it.
    normalizer_indicator: Indicator | None
    # Dates of the values (not for dimension categories) and goals that the normalizer lacks data for
    value_dates: list[date]
    goal_dates: list[date]
    # Values for dimension categories are not normalized at all
    has_unnormalized_categorized_values: bool


@reversion.register(follow=('goals',))
class Indicator(
    RichTextEditorCompatibleMixin,
    ClusterableModel,
    SearchableModel[IndicatorQuerySet],
    ModificationTracking,
    RestrictedVisibilityModel,
    IndirectPlanRelatedModel,
):
    """An indicator with which to measure actions and progress towards strategic goals."""

    TIME_RESOLUTIONS = (
        ('year', _('year')),
        ('month', _('month')),
        ('day', _('day')),
    )
    LEVELS = (
        ('strategic', _('strategic')),
        ('tactical', _('tactical')),
        ('operational', _('operational')),
        ('unspecified', _('unspecified')),
    )

    uuid = models.UUIDField(default=uuid.uuid4, editable=False, unique=True)
    common = models.ForeignKey(
        'indicators.CommonIndicator',
        null=True,
        blank=True,
        related_name='indicators',
        on_delete=models.PROTECT,
        verbose_name=_('common indicator'),
    )
    organization = ParentalKey(
        'orgs.Organization',
        related_name='indicators',
        on_delete=models.CASCADE,
        verbose_name=_('organization'),
    )
    organization_id: int
    plans: M2M[Plan, IndicatorLevel] = models.ManyToManyField(
        'actions.Plan',
        through='indicators.IndicatorLevel',
        blank=True,
        verbose_name=_('plans'),
        related_name='indicators',
    )
    identifier = IdentifierField[str | None](null=True, blank=True, max_length=70)
    name = models.CharField(max_length=200, verbose_name=_('name'))
    quantity = ParentalKey(
        'indicators.Quantity',
        related_name='indicators',
        on_delete=models.PROTECT,
        verbose_name=pgettext_lazy('physical', 'quantity'),
        null=True,
        blank=True,
    )
    unit: ParentalKey[Unit] = ParentalKey(
        'indicators.Unit',
        related_name='indicators',
        on_delete=models.PROTECT,
        verbose_name=_('unit'),
    )
    min_value = models.FloatField(
        null=True,
        blank=True,
        verbose_name=_('minimum value'),
        help_text=_('Used in visualizations as the Y axis minimum'),
    )
    max_value = models.FloatField(
        null=True,
        blank=True,
        verbose_name=_('maximum value'),
        help_text=_('Used in visualizations as the Y axis maximum'),
    )
    description = RichTextField[str | None, str | None](null=True, blank=True, verbose_name=_('description'))

    sort_key = models.CharField(
        verbose_name=_('sort key'),
        max_length=200,
        help_text=_('If set, this will be used as the primary criterion for sorting indicators.'),
        blank=True,
        null=True,
    )

    categories: M2M[Category, Any] = ParentalManyToManyField(
        'actions.Category',
        blank=True,
        related_name='indicators',
        through='indicators.IndicatorCategoryThrough',
    )
    time_resolution = models.CharField(
        max_length=50,
        choices=TIME_RESOLUTIONS,
        default=TIME_RESOLUTIONS[0][0],
        verbose_name=_('time resolution'),
    )
    updated_values_due_at = models.DateField(null=True, blank=True, verbose_name=_('updated values due at'))
    latest_graph = models.ForeignKey(
        'indicators.IndicatorGraph',
        null=True,
        blank=True,
        related_name='+',
        on_delete=models.SET_NULL,
        editable=False,
    )
    latest_value = models.ForeignKey(
        'indicators.IndicatorValue',
        null=True,
        blank=True,
        related_name='+',
        on_delete=models.SET_NULL,
        editable=False,
    )
    reference_value: OneToOne[IndicatorValue | None] = OneToOneField(
        'indicators.IndicatorValue',
        null=True,
        blank=True,
        related_name='reference_for_indicator',
        verbose_name=_('reference value'),
        on_delete=models.SET_NULL,
    )
    dataset_schema: OneToOne[DatasetSchema | None] = models.OneToOneField(
        'datasets.DatasetSchema',
        null=True,
        blank=True,
        related_name='indicator',
        verbose_name=_('dataset schema'),
        help_text=_('If set, this indicator uses the dataset system instead of legacy indicator values'),
        on_delete=models.SET_NULL,
    )

    # summaries = models.JSONField(null=True)
    # E.g.:
    # {
    #    "day_when_target_reached": "2079-01-22",
    #    "yearly_ghg_emission_reductions_left": "1963000",
    # }

    contact_persons_unordered: M2M[Person, Any] = models.ManyToManyField(
        'people.Person',
        through='indicators.IndicatorContactPerson',
        blank=True,
        related_name='contact_for_indicators',
        verbose_name=_('contact persons'),
    )
    contact_persons: RevMany[IndicatorContactPerson]

    internal_notes = models.TextField(
        blank=True,
        null=True,
        verbose_name=_('internal notes'),
    )

    reference = RichTextField[str | None, str | None](
        blank=True,
        null=True,
        verbose_name=_('reference'),
        max_length=4000,
        help_text=_('What is the reference or source for this indicator?'),
        features=['link'],
    )

    show_trendline = models.BooleanField(
        default=True,
        verbose_name=_('show trend line'),
        help_text=_("Automatically create a trend line for the indicator's total value"),
    )

    desired_trend = models.CharField(
        blank=True,
        null=False,
        verbose_name=_('desired trend'),
        max_length=20,
        default='',
        choices=(
            ('increasing', _('increasing')),
            ('decreasing', _('decreasing')),
            ('', _('attempt to detect automatically')),
        ),
        help_text=_(
            "Which trend in the numerical values of this indicator's goals indicates improvement: when the values are "
            'increasing or decreasing?',
        ),
    )

    show_total_line = models.BooleanField(
        default=True,
        verbose_name=_('show total line'),
        help_text=_('Data categories can be summed to form total for the indicator (draw stacked chart as default)'),
    )

    ticks_count = models.PositiveIntegerField(blank=True, null=True, help_text=_('Number of steps on the y-axis'))
    ticks_rounding = models.PositiveIntegerField(
        blank=True, null=True, help_text=_('Number of significant digits on y-axis ticks')
    )
    value_rounding = models.PositiveIntegerField(
        blank=True, null=True, help_text=_('Number of significant digits when displaying indicator values')
    )
    data_categories_are_stackable = models.BooleanField(
        default=False,
        help_text=_('Data categories can be summed to form a total for the indicator (draw a stacked chart as default)'),
    )

    visualization_type = models.CharField(
        max_length=20,
        choices=VisualizationType.choices,
        blank=True,
        default='',
        verbose_name=_('default visualization type'),
        help_text=_('Default visualization type for this indicator on dashboards'),
    )
    bar_type = models.CharField(
        max_length=20,
        choices=[
            ('stacked', _('Stacked bars')),
            ('grouped', _('Grouped bars')),
        ],
        blank=True,
        default='',
        verbose_name=_('bar type'),
        help_text=_('Kind of bar chart (only meaningful when visualization type is bar chart)'),
    )
    grouping_dimension = models.ForeignKey(
        'indicators.Dimension',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
        verbose_name=_('grouping dimension'),
        help_text=_('Dimension used for grouping in the default visualization'),
    )
    pie_chart_year = models.IntegerField(
        null=True,
        blank=True,
        verbose_name=_('pie chart year'),
        help_text=_('Year to display in pie chart visualization'),
    )

    non_quantified_goal = models.CharField(
        choices=IndicatorNonQuantifiedGoalTarget.choices, null=True, blank=True, verbose_name=_('non-quantified goal')
    )
    non_quantified_goal_date = models.DateField(null=True, blank=True, verbose_name=_('non-quantified goal date'))
    goal_description = models.TextField(null=True, blank=True, verbose_name=_('goal description'))

    # We are anticipating that this will actually be a UUID although currently it is not
    kausal_paths_node_uuid = models.CharField(
        max_length=200,
        editable=True,
        unique=True,
        blank=True,
        null=True,
        verbose_name=_('Node identifier'),  # TODO: change to Node UUID once it"s actually a UUID
        help_text=_("The node identifier of the node in Paths where this indicator's data is imported from."),
    )

    hide_indicator_graph = models.BooleanField(
        verbose_name=_('Hide graph'),
        help_text=_('Do not show the graph for this indicator on the indicator page.'),
        default=False,
    )
    hide_indicator_table = models.BooleanField(
        verbose_name=_('Hide table'),
        help_text=_("Do not show this indicator's values in a table on the indicator page."),
        default=False,
    )
    # Keeps an indicator out of the public UI indicator lists (planIndicators /
    # relatedPlanIndicators) while leaving it reachable by direct link or embed.
    # General admins set it in the indicator edit form; the emission-tree grouping
    # command also sets it programmatically.
    hide_from_indicator_list = models.BooleanField(
        default=False,
        verbose_name=_('hide from indicator list'),
        help_text=_(
            'Do not show this indicator in the indicator lists of the public site. '
            'It can still be reached through a direct link and shown on pages.'
        ),
    )

    sent_notifications = GenericRelation('notifications.SentNotification', related_query_name='indicator')

    i18n = TranslationField(fields=['name', 'description'], default_language_field='organization__primary_language_lowercase')

    search_fields = [
        TranslatedSearchField('name', boost=10),
        TranslatedAutocompleteField('name'),
        TranslatedSearchField('description'),
        # For the pk__in subquery with which visible_for_user() lets plan staff see internal indicators
        index.FilterField('id'),
        index.FilterField('plans'),
        index.FilterField('visibility'),
    ]

    public_fields: ClassVar = [
        'id',
        'uuid',
        'common',
        'organization',
        'identifier',
        'name',
        'quantity',
        'unit',
        'description',
        'non_quantified_goal',
        'non_quantified_goal_date',
        'min_value',
        'max_value',
        'categories',
        'time_resolution',
        'latest_value',
        'latest_graph',
        'updated_at',
        'created_at',
        'values',
        'plans',
        'goals',
        'goal_description',
        'related_actions',
        'actions',
        'related_causes',
        'related_effects',
        'dimensions',
        'reference',
        'show_trendline',
        'desired_trend',
        'show_total_line',
        'ticks_count',
        'ticks_rounding',
        'value_rounding',
        'data_categories_are_stackable',
        'hide_indicator_graph',
        'hide_indicator_table',
        'reference_value',
        'sort_key',
    ]

    objects: ClassVar[IndicatorManager] = IndicatorManager()

    # type annotations
    id: int
    levels: RevMany[IndicatorLevel]
    values: RevMany[IndicatorValue]
    actions: RevMany[Action]
    related_actions: RevMany[ActionIndicator]
    related_causes: RevMany[RelatedIndicator]
    related_effects: RevMany[RelatedIndicator]
    goals: RevMany[IndicatorGoal]
    latest_value_id: int | None
    name_i18n: str
    description_i18n: str
    dimensions: RevMany[IndicatorDimension]

    class Meta:
        verbose_name = _('indicator')
        verbose_name_plural = _('indicators')
        unique_together = (('common', 'organization'),)
        ordering = ('-updated_at',)

    @classmethod
    def permission_policy(cls) -> IndicatorPermissionPolicy:
        from indicators.permission_policy import IndicatorPermissionPolicy

        return IndicatorPermissionPolicy()

    def handle_admin_save(self, context: AdminSaveContext):
        for rel_action in self.related_actions.get_queryset().all():
            rel_action.action.recalculate_status()

    def get_plans_with_access(self):
        connected_plans = set(self.plans.all())
        plans = set(connected_plans)
        # Plans whose main organization owns this indicator can confer access to it as well. Whether
        # a user actually has access is up to the caller, which checks their role in each plan.
        for plan in self.organization.plans.all():
            plans.add(plan)
        if connected_plans:
            return plans
        # An indicator that no plan has connected yet can also be connected by the admins of the
        # plans that its organization is related to, which is exactly the set of plans whose
        # indicator index lists it (see IndicatorQuerySet.adminable_in_plan_by). This is the inverse
        # of OrganizationQuerySet.available_for_plan.
        from actions.models.plan import Plan

        orgs = [self.organization, *self.organization.get_ancestors()]
        plans.update(Plan.objects.filter(Q(organization__in=orgs) | Q(related_organizations__in=orgs)))
        return plans

    def get_related_plans(self):
        return self.plans.all()

    def get_level_for_plan(self, plan):
        level = self.levels.filter(plan=plan).first()
        return level.level if level is not None else None

    def get_public_change_log_message(self) -> BaseChangeLogMessage | None:
        from actions.models import IndicatorChangeLogMessage

        return IndicatorChangeLogMessage.objects.filter(indicator=self).order_by('-created_at').first()

    def initialize_plan_defaults(self, plan):
        self.organization = plan.organization

    def handle_values_update(self):
        from indicators.models.values import IndicatorValue

        update_fields = []

        try:
            latest_value = self.values.filter(categories__isnull=True).latest()
        except IndicatorValue.DoesNotExist:
            latest_value = None

        if self.latest_value != latest_value:
            self.latest_value = latest_value
            update_fields.append('latest_value')

        if self.updated_values_due_at is not None and latest_value is not None:
            # If latest_value is within (or past) the reporting period, bump updated_values_due_at forward.
            # The reporting period is the year preceding the deadline.
            # We loop in case the deadline was set far in the past and needs multiple bumps.
            bumped = False
            reporting_period_start = self.updated_values_due_at - relativedelta(years=1)
            while latest_value.date >= reporting_period_start:
                self.updated_values_due_at += relativedelta(years=1)
                reporting_period_start = self.updated_values_due_at - relativedelta(years=1)
                bumped = True
            if bumped:
                update_fields.append('updated_values_due_at')

        if self.common is not None:
            for normalizator in self.common.normalizations.all():
                self.generate_normalized_values(normalizator)
            # Also update indicators that normalize by this indicator
            # TODO: Ideally we should check for cycles, but they wouldn't make sense semantically anyway
            for normalizator in CommonIndicatorNormalizator.objects.filter(normalizer=self.common):
                affected_indicators = normalizator.normalizable.indicators.filter(organization=self.organization)
                for indicator in affected_indicators:
                    indicator.generate_normalized_values(normalizator)

        self.save(update_fields=update_fields)

    def handle_goals_update(self):
        if self.common is not None:
            for normalizator in self.common.normalizations.all():
                self.generate_normalized_goals(normalizator)
            # Also update indicators that normalize by this indicator
            # TODO: Ideally we should check for cycles, but they wouldn't make sense semantically anyway
            for normalizator in CommonIndicatorNormalizator.objects.filter(normalizer=self.common):
                affected_indicators = normalizator.normalizable.indicators.filter(organization=self.organization)
                for indicator in affected_indicators:
                    indicator.generate_normalized_goals(normalizator)

    def has_current_data(self):
        return self.latest_value_id is not None

    def has_current_goals(self):
        now = timezone.now()
        return self.goals.filter(date__gte=now).exists()

    @display(boolean=True, description=_('Has data'))
    def has_data(self):
        return self.latest_value_id is not None

    def get_notification_context(self, plan, request=None):
        from django.conf import settings

        if 'kausal_watch_extensions' in settings.INSTALLED_APPS:
            edit_values_url = settings.ADMIN_BASE_URL + reverse(
                'indicators_indicator_edit_values', kwargs=dict(instance_pk=self.id)
            )
        else:
            edit_values_url = None
        return {
            'id': self.id,
            'name': self.name,
            'edit_values_url': edit_values_url,
            'updated_at': self.updated_at,
            'updated_values_due_at': self.updated_values_due_at,
            'view_url': self.get_view_url(plan, request=request),
        }

    def get_view_url(
        self,
        plan: Plan | None = None,
        client_url: str | None = None,
        request: WatchRequest | WatchGraphQLContext | None = None,
    ) -> str:
        if plan is None:
            plan = self.plans.first()
        assert plan is not None
        plan_url = plan.get_view_url(client_url=client_url, active_locale=translation.get_language(), request=request)
        return '%s/indicators/%s' % (plan_url, self.id)

    def clean(self):
        super().clean()
        if self.updated_values_due_at:
            if self.time_resolution != 'year':
                raise ValidationError({
                    'updated_values_due_at': _('Deadlines for value updates are currently only possible for yearly indicators')
                })
            if self.latest_value is not None and self.updated_values_due_at <= self.latest_value.date + relativedelta(years=1):
                raise ValidationError({
                    'updated_values_due_at': _('There is already an indicator value for the year preceding the deadline')
                })

        if self.grouping_dimension_id is not None:
            pending = getattr(self, '_pending_dimension_ids', None)
            if pending is not None:
                dimension_ids = pending
            else:
                dimension_ids = list(self.dimensions.values_list('dimension_id', flat=True))
            if self.grouping_dimension_id not in dimension_ids:
                raise ValidationError({
                    'grouping_dimension': _(
                        'The grouping dimension must be one of the dimensions associated with this indicator.'
                    ),
                })

        if self.common:
            if self.common.quantity != self.quantity:
                raise ValidationError({
                    'quantity': _(
                        'Quantity must be the same as in common indicator (%s)'  # noqa: INT003
                        % self.common.quantity
                    )
                })
            if self.common.unit != self.unit:
                raise ValidationError({
                    'unit': _(
                        'Unit must be the same as in common indicator (%s)'  # noqa: INT003
                        % self.common.unit
                    )
                })
            # Unfortunately it seems we need to check whether dimensions are equal in the form

    def set_categories(self, ctype: CategoryType | str, categories: list[int | Category], plan: Plan | None = None):
        if plan is None:
            plan = self.plans.first()
        assert plan, 'No default plan found.'
        if isinstance(ctype, str):
            ctype = plan.category_types.get(identifier=ctype)
        all_cats = {x.id: x for x in ctype.categories.all()}
        existing_cats = set(self.categories.filter(type=ctype))
        new_cats: set[Category] = set()
        for cat in categories:
            cat_obj = all_cats[cat] if isinstance(cat, int) else cat
            new_cats.add(cat_obj)

        for cat in existing_cats - new_cats:
            self.categories.remove(cat)
        for cat in new_cats - existing_cats:
            self.categories.add(cat)

    def set_contact_persons(self, data: list[dict[str, Any]]):
        from indicators.models.contact_persons import IndicatorContactPerson

        existing_persons = {p.person for p in self.contact_persons.all()}
        new_persons = {d['person'] for d in data}
        IndicatorContactPerson.objects.filter(
            indicator=self,
            person__in=(existing_persons - new_persons),
        ).delete()
        for d in data:
            IndicatorContactPerson.objects.update_or_create(
                indicator=self,
                person_id=d['person'],
            )

    def get_normalizer_indicator(self, normalizer: CommonIndicator) -> Indicator | None:
        """Return this indicator's organization's indicator for the common indicator `normalizer`."""
        return Indicator.objects.filter(common=normalizer, organization=self.organization).first()

    def get_normalization_gaps(self) -> list[NormalizationGap]:
        """
        Find the values and goals that a normalizer of this indicator has not normalized.

        This reads the stored `normalized_values`, as that is what the public UI decides on: it hides
        its normalization switch if some value or goal it would show lacks a normalized value. That
        includes the values for dimension categories, which are never normalized.
        Only normalizers with gaps are returned.
        """
        if self.common is None:
            return []
        values = list(self.values.order_by('date'))
        categorized_value_ids = set(
            IndicatorValueCategory.objects.filter(indicator_value__indicator=self).values_list('indicator_value_id', flat=True)
        )
        goals = list(self.goals.order_by('date'))
        if not values and not goals:
            return []

        gaps = []
        for cin in self.common.normalizations.select_related('normalizer'):
            key = str(cin.normalizer_id)
            unnormalized_values = [v for v in values if key not in (v.normalized_values or {})]
            gap = NormalizationGap(
                normalizer=cin.normalizer,
                normalizer_indicator=self.get_normalizer_indicator(cin.normalizer),
                value_dates=[v.date for v in unnormalized_values if v.pk not in categorized_value_ids],
                goal_dates=[g.date for g in goals if key not in (g.normalized_values or {})],
                has_unnormalized_categorized_values=any(v.pk in categorized_value_ids for v in unnormalized_values),
            )
            if gap.normalizer_indicator is None or gap.value_dates or gap.goal_dates or gap.has_unnormalized_categorized_values:
                gaps.append(gap)
        return gaps

    def generate_normalized_values(self, cin: CommonIndicatorNormalizator):
        assert cin.normalizable == self.common
        nci = cin.normalizer

        ni = self.get_normalizer_indicator(nci)
        if not ni:
            return

        # Generate only for non-categorized values
        ni_vals = ni.values.filter(categories__isnull=True)
        ni_vals_by_date = {v.date: v for v in ni_vals}

        vals = list(self.values.filter(categories__isnull=True))
        for v in vals:
            nvals: dict[str, float] = {}
            niv = ni_vals_by_date.get(v.date)
            if niv and niv.value:
                val = v.value / niv.value
                val *= cin.unit_multiplier
                v.value /= niv.value
                v.value *= cin.unit_multiplier
                nvals = v.normalized_values or {}
                nvals[str(nci.pk)] = val
            v.normalized_values = nvals
            v.save(update_fields=['normalized_values'])

    def generate_normalized_goals(self, cin: CommonIndicatorNormalizator):
        assert cin.normalizable == self.common
        nci = cin.normalizer

        ni = self.get_normalizer_indicator(nci)
        if not ni:
            return

        ni_goals_by_date = {g.date: g for g in ni.goals.all()}

        for g in self.goals.all():
            nvals: dict[str, float] = {}
            nig = ni_goals_by_date.get(g.date)
            if nig and nig.value:
                val = g.value / nig.value
                val *= cin.unit_multiplier
                g.value /= nig.value
                g.value *= cin.unit_multiplier
                nvals = g.normalized_values or {}
                nvals[str(nci.pk)] = val
            g.normalized_values = nvals
            g.save(update_fields=['normalized_values'])

    def is_visible_for_user(self, user: UserOrAnon | None):
        """
        Determine if this indicator is visible for a user.

        An internal indicator is visible only to the staff of a plan that uses it.

        A None value is interpreted identically to a non-authenticated user.
        """
        if self.visibility == RestrictedVisibilityModel.VisibilityState.PUBLIC:
            return True
        if user is None or not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        # Both sides are read through their caches, so that a caller resolving a list of
        # indicators can prefetch `plans` and pay nothing per indicator.
        adminable_plan_ids = {plan.pk for plan in user.get_adminable_plans()}
        return any(plan.pk in adminable_plan_ids for plan in self.plans.all())

    def is_visible_for_public(self) -> bool:
        return self.is_visible_for_user(None)

    @property
    def latest_value_value(self):
        if self.latest_value is None:
            return None
        return self.latest_value.value

    @property
    def latest_value_date(self):
        if self.latest_value is None:
            return None
        return self.latest_value.date

    @transaction.atomic
    def set_values_from_import(
        self, metric_dim: NodeValuesNodeMetricDim, import_parameters: dict[str, str], max_year: int | None = None
    ):
        if len(metric_dim.dimensions) > 0:
            raise NotImplementedError('Only dimensionless nodes supported at the moment')
        if len(metric_dim.years) != len(metric_dim.values):
            raise ValueError('Years and values do not match')

        values_to_remove = (
            IndicatorValue.objects
            .filter(indicator=self)
            .exclude(date__year__in=cast('list[str]', metric_dim.years))  # django-stubs expects a list of strings
            .exclude(date__year__gt=max_year)
        )
        values_to_remove.delete()

        for year, value in zip(metric_dim.years, metric_dim.values, strict=True):
            if max_year and year > max_year:
                break
            IndicatorValue.objects.update_or_create(
                indicator=self, date__year=year, defaults={'value': value, 'date': date(year=year, month=12, day=31)}
            )
        IndicatorValuesImportLog.objects.create(
            indicator=self,
            source_system=IndicatorValuesImportLog.SOURCE_SYSTEM_KAUSAL_PATHS,
            source_url=import_parameters['source_url'],
            import_parameters=import_parameters,
        )

    def __str__(self):
        return self.name_i18n

    def autocomplete_label(self):
        return str(self)

    def get_indexed_instance_for_language(self, language: str | None) -> Self | None:
        if language is None:
            return self

        return super().get_indexed_instance_for_language(language)

    @classmethod
    def get_indexed_objects(cls) -> IndicatorQuerySet:
        qs = super().get_indexed_objects()
        qs = qs.select_related('organization').prefetch_related('plans')
        return qs

    def supports_factors(self, plan) -> bool:
        if not plan.features.enable_indicator_factors:
            return False
        if self.pk and self.dimensions.exists():
            return False
        return True


class IndicatorCategoryThrough(models.Model):
    indicator = models.ForeignKey(
        'indicators.Indicator',
        on_delete=models.CASCADE,
        related_name='indicator_category_through',
    )
    category = models.ForeignKey(
        'actions.Category',
        on_delete=models.CASCADE,
        related_name='indicator_category_through',
    )

    class Meta:
        db_table = 'indicators_indicator_categories'
        unique_together = ['indicator', 'category']

    def __str__(self):
        return f'{self.indicator}: {self.category}'


class IndicatorLevelQuerySet(SearchableQuerySetMixin, models.QuerySet['IndicatorLevel']):
    def visible_for_user(self, user: UserOrAnon | None, plan: Plan | str | None = None) -> Self:
        """
        Filter by visibility for a specific user.

        A None value is interpreted identically to a non-authenticated user

        """
        from actions.models import Plan

        if plan:
            if isinstance(plan, str):
                plan = Plan.objects.get(identifier=plan)
            plans = [plan] if plan.is_visible_for_user(user) else []
        else:
            plans = list(Plan.objects.qs.visible_for_user(user))
        qs = self.filter(plan__in=plans)
        if user is None or not user.is_authenticated:
            return qs.filter(indicator__visibility=RestrictedVisibilityModel.VisibilityState.PUBLIC)
        return qs.filter(indicator__in=Indicator.objects.get_queryset().visible_for_user(user))

    def visible_for_public(self) -> Self:
        return self.visible_for_user(None)


if TYPE_CHECKING:

    class IndicatorLevelManager(ModelManager['IndicatorLevel', IndicatorLevelQuerySet]): ...

else:
    IndicatorLevelManager = ModelManager.from_queryset(IndicatorLevelQuerySet)


class IndicatorLevel(ClusterableModel):
    """
    The level for an indicator in an action plan.

    Indicator levels include: operational, tactical and strategic.
    """

    indicator: FK[Indicator] = models.ForeignKey(
        'indicators.Indicator',
        related_name='levels',
        verbose_name=_('indicator'),
        on_delete=models.CASCADE,
    )
    plan: FK[Plan] = models.ForeignKey(
        'actions.Plan',
        related_name='indicator_levels',
        verbose_name=_('plan'),
        on_delete=models.CASCADE,
    )
    level = models.CharField(max_length=30, verbose_name=_('level'), choices=Indicator.LEVELS, default='unspecified')

    public_fields: typing.ClassVar = ['id', 'indicator', 'plan', 'level']

    objects: ClassVar[IndicatorLevelManager] = IndicatorLevelManager()

    class Meta:
        unique_together = (('indicator', 'plan'),)
        verbose_name = _('indicator levels')
        verbose_name_plural = _('indicator levels')

    def __str__(self):
        return '%s in %s (%s)' % (self.indicator, self.plan, self.level)
