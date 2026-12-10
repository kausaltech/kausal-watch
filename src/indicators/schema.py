from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar, cast

import graphene
from django.contrib.contenttypes.models import ContentType
from django.db.models import Prefetch
from django.forms import ModelForm
from graphql.error import GraphQLError
from wagtail.rich_text import RichText

import graphene_django_optimizer as gql_optimizer

from kausal_common.datasets.models import Dataset
from kausal_common.users import user_or_none

from aplans.graphql_types import DjangoNode, get_plan_from_context, order_queryset, register_django_node
from aplans.utils import RestrictedVisibilityModel, public_fields

from actions.models import Action, Plan
from actions.schema import ScenarioNode
from indicators.models import (
    ActionIndicator,
    CommonIndicator,
    CommonIndicatorNormalizator,
    Dimension,
    DimensionCategory,
    Framework,
    FrameworkIndicator,
    Indicator,
    IndicatorDimension,
    IndicatorGoal,
    IndicatorGraph,
    IndicatorLevel,
    IndicatorValue,
    Quantity,
    RelatedCommonIndicator,
    RelatedIndicator,
    Unit,
)
from indicators.models.indicator import VisualizationType
from indicators.normalization import get_normalization_warnings

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from django.db.models.query import QuerySet

    from aplans.graphql_types import GQLInfo

    from actions.models.action import ActionQuerySet
    from actions.models.plan import PlanQuerySet
    from admin_site.models import BaseChangeLogMessage
    from indicators.models import IndicatorLevelQuerySet, IndicatorQuerySet
    from indicators.normalization import NormalizationWarning


class UnitNode(DjangoNode[Unit]):
    class Meta:
        model = Unit
        fields = [
            'id',
            'name',
            'short_name',
            'verbose_name',
            'verbose_name_plural',
        ]

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field='name',
        only=('name', 'i18n'),
    )
    def resolve_name(root: Unit, info) -> str | None:
        name = root.name_i18n
        if name is None:
            return None
        return name

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field='short_name',
        only=('short_name', 'i18n'),
    )
    def resolve_short_name(root: Unit, info) -> str | None:
        short_name = root.short_name_i18n
        if short_name is None:
            return None
        return short_name

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field='verbose_name',
        only=('verbose_name', 'i18n'),
    )
    def resolve_verbose_name(root: Unit, info) -> str | None:
        verbose_name = root.verbose_name_i18n
        if verbose_name is None:
            return None
        return verbose_name

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field='verbose_name_plural',
        only=('verbose_name_plural', 'i18n'),
    )
    def resolve_verbose_name_plural(root: Unit, info) -> str | None:
        verbose_name_plural = root.verbose_name_plural_i18n
        if verbose_name_plural is None:
            return None
        return verbose_name_plural


class QuantityNode(DjangoNode[Quantity]):
    class Meta:
        model = Quantity
        fields = [
            'id',
            'name',
        ]


class RelatedIndicatorNode(DjangoNode[RelatedIndicator]):
    class Meta:
        model = RelatedIndicator
        fields = public_fields(RelatedIndicator)


class ActionIndicatorNode(DjangoNode[ActionIndicator]):
    class Meta:
        model = ActionIndicator
        fields = public_fields(ActionIndicator)


class IndicatorGraphNode(DjangoNode[IndicatorGraph]):
    class Meta:
        model = IndicatorGraph
        fields = public_fields(IndicatorGraph)


class IndicatorLevelNode(DjangoNode[IndicatorLevel]):
    class Meta:
        model = IndicatorLevel
        fields = public_fields(IndicatorLevel)

    @classmethod
    def get_queryset(cls, queryset: IndicatorLevelQuerySet, info: GQLInfo) -> IndicatorLevelQuerySet:  # type: ignore[override]
        return queryset.visible_for_user(info.context.user)

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field='plan',
    )
    def resolve_plan(root: IndicatorLevel, info) -> Plan | None:
        return root.plan.get_if_visible(info.context.user)


@register_django_node
class DimensionNode(DjangoNode[Dimension]):
    class Meta:
        model = Dimension
        fields = public_fields(Dimension)


class DimensionCategoryNode(DjangoNode[DimensionCategory]):
    class Meta:
        model = DimensionCategory
        fields = public_fields(DimensionCategory)


class FrameworkNode(DjangoNode[Framework]):
    class Meta:
        model = Framework
        fields = public_fields(Framework)


def prefetch_normalizations(_info: GQLInfo, *_args) -> Prefetch:  # pyright: ignore[reportMissingTypeArgument]
    # `CommonIndicatorNormalization` is not a model type, so the optimizer cannot see what its fields need.
    qs = CommonIndicatorNormalizator.objects.select_related('normalizer', 'unit')
    return Prefetch('normalizations', queryset=qs)


class CommonIndicatorNormalization(graphene.ObjectType):
    normalizer = graphene.Field(lambda: CommonIndicatorNode, required=True)
    unit = graphene.Field(UnitNode, required=True)


class CommonIndicatorNode(DjangoNode[CommonIndicator]):
    normalizations = graphene.List(lambda: graphene.NonNull(CommonIndicatorNormalization), required=True)

    class Meta:
        model = CommonIndicator
        fields = public_fields(CommonIndicator)

    @staticmethod
    @gql_optimizer.resolver_hints(
        prefetch_related=prefetch_normalizations,
    )
    def resolve_normalizations(root: CommonIndicator, info) -> Iterable[CommonIndicatorNormalizator]:
        return root.normalizations.all()


class RelatedCommonIndicatorNode(DjangoNode[RelatedCommonIndicator]):
    class Meta:
        model = RelatedCommonIndicator
        fields = public_fields(RelatedCommonIndicator)


class FrameworkIndicatorNode(DjangoNode[FrameworkIndicator]):
    class Meta:
        model = FrameworkIndicator
        fields = public_fields(FrameworkIndicator)


def _values_attr(include_dimensions: bool | None) -> str:
    return 'prefetched_values_with_dimensions' if include_dimensions else 'prefetched_values_without_dimensions'


def prefetch_indicator_values(_info: GQLInfo, include_dimensions: bool | None = None, *_args) -> Prefetch:  # pyright: ignore[reportMissingTypeArgument]
    # The optimizer passes the field's arguments by position; `values` has only `includeDimensions`.
    qs = IndicatorValue.objects.prefetch_related('categories')
    if not include_dimensions:
        qs = qs.filter(categories__isnull=True).distinct()
    return Prefetch('values', queryset=qs, to_attr=_values_attr(include_dimensions))


def prefetch_visible_indicator_plans(info: GQLInfo, *_args) -> Prefetch:  # pyright: ignore[reportMissingTypeArgument]
    qs = Plan.objects.get_queryset().visible_for_user(info.context.user)
    return Prefetch('plans', queryset=qs, to_attr='visible_plans')


class NormalizedValue(graphene.ObjectType):
    normalizer_id = graphene.ID()
    value = graphene.Float()


# Use for models that have an attribute `normalized_values`
class NormalizedValuesMixin:
    normalized_values = graphene.List(graphene.NonNull(NormalizedValue), required=True)

    @gql_optimizer.resolver_hints(
        model_field='normalized_values',
    )
    @staticmethod
    def resolve_normalized_values(root: IndicatorValue | IndicatorGoal, info) -> list[dict[str, float]]:
        if not root.normalized_values:
            return []
        return [dict(normalizer_id=k, value=v) for k, v in root.normalized_values.items()]


class IndicatorValueNode(NormalizedValuesMixin, DjangoNode[IndicatorValue]):
    date = graphene.String()

    class Meta:
        model = IndicatorValue
        fields = public_fields(IndicatorValue)

    @staticmethod
    def resolve_date(root: IndicatorValue, info) -> str:
        date = root.date.isoformat()
        return date


class IndicatorGoalNode(NormalizedValuesMixin, DjangoNode[IndicatorGoal]):
    date = graphene.String()
    scenario = graphene.Field(ScenarioNode)

    class Meta:
        model = IndicatorGoal
        fields = public_fields(IndicatorGoal) + ['scenario']

    @staticmethod
    def resolve_scenario(root: IndicatorGoal, info) -> None:
        # Scenarios are not used anymore for indicator goals. The UI
        # expects them to be, and they might be again in the future.
        return None


class IndicatorNormalizationWarning(graphene.ObjectType):
    message = graphene.String(required=True)
    normalizer_url = graphene.String(description="Admin URL where the normalizer indicator's data can be fixed")
    normalizer_link_text = graphene.String()


@register_django_node
class IndicatorNode(DjangoNode[Indicator]):
    ORDERABLE_FIELDS: ClassVar[Sequence[str]] = ['updated_at']

    goals = graphene.List(
        IndicatorGoalNode,
        plan=graphene.ID(
            default_value=None,
            description=(
                '[Deprecated] Has no effect. '
                'The same indicator cannot have different goals '
                'for the same organization for different plans.'
            ),
        ),
    )
    values = graphene.List(graphene.NonNull(IndicatorValueNode), include_dimensions=graphene.Boolean(), required=True)
    # Declared, not generated from the model, so that the optimizer sees the resolver's hints.
    plans = graphene.List(graphene.NonNull('actions.schema.PlanNode'), required=True)
    level = graphene.String(plan=graphene.ID())
    actions = graphene.List(graphene.NonNull('actions.schema.ActionNode'), plan=graphene.ID(), required=True)
    change_log_message = graphene.Field('actions.schema.ChangeLogMessageInterface')

    datasets = graphene.List(graphene.NonNull('datasets.schema.DatasetNode'), required=True)
    default_visualization = graphene.Field(lambda: IndicatorDefaultVisualization)
    normalization_warnings = graphene.List(
        graphene.NonNull(IndicatorNormalizationWarning),
        required=True,
        description=(
            'Why some of the data cannot be normalized. Only given to users who may modify the indicator in the active plan.'
        ),
    )

    @staticmethod
    def resolve_datasets(root: Indicator, info) -> QuerySet[Dataset]:
        plan = get_plan_from_context(info)
        if not plan.features.enable_indicator_factors:
            return Dataset.objects.none()
        indicator_content_type = ContentType.objects.get_for_model(Indicator)
        return Dataset.objects.filter(
            scope_content_type=indicator_content_type,
            scope_id=root.id,
        )

    class Meta:
        fields = public_fields(Indicator)
        model = Indicator

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field='goals',
    )
    def resolve_goals(root: Indicator, info, plan=None) -> QuerySet[IndicatorGoal]:
        # The plan parameter has been deprecated
        return root.goals.all()

    @gql_optimizer.resolver_hints(
        model_field='actions',
        select_related=('plan',),
    )
    @staticmethod
    def resolve_actions(root: Indicator, info, plan=None) -> ActionQuerySet:
        qs = cast('ActionQuerySet', root.actions.all())
        qs = qs.visible_for_user(info.context.user, plan)

        if plan is not None:
            qs = qs.filter(plan__identifier=plan)
        return qs

    @staticmethod
    def resolve_related_actions(root: Indicator, info, plan=None) -> Iterable[ActionIndicator]:
        actions = Action.objects.qs.visible_for_user(info.context.user)
        qs = ActionIndicator.objects.filter(action__in=actions, indicator=root)
        if plan is None:
            return qs
        plan_obj = get_plan_from_context(info, plan)
        if plan_obj is None:
            return qs
        if plan_obj.is_visible_for_user(info.context.user):
            qs = qs.filter(indicator__plan__identifier=plan)
        return qs.none()

    @staticmethod
    @gql_optimizer.resolver_hints(
        prefetch_related=prefetch_indicator_values,
    )
    def resolve_values(root: Indicator, info, include_dimensions=None) -> Iterable[IndicatorValue]:
        prefetched = getattr(root, _values_attr(include_dimensions), None)
        if prefetched is not None:
            return prefetched
        qs = root.values.all()
        if not include_dimensions:
            qs = qs.filter(categories__isnull=True).distinct()
        return qs

    @staticmethod
    @gql_optimizer.resolver_hints(
        # `levels` is prefetched by name rather than declared as the `model_field`, which would
        # fetch nothing but the ids and leave every column below to a query of its own.
        prefetch_related=('levels', 'plans'),
        only=('visibility',),
    )
    def resolve_level(root: Indicator, info, plan) -> str | None:
        if plan is None:
            return None
        if not root.is_visible_for_user(info.context.user):
            return None
        plan_obj = get_plan_from_context(info, plan)
        if not plan_obj or not plan_obj.is_visible_for_user(info.context.user):
            return None
        # Matched in Python so that the prefetched levels are used as they are.
        level = next((level for level in root.levels.all() if level.plan_id == plan_obj.pk), None)
        if level is None:
            return None
        return level.level

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field='description',
        select_related=('organization',),
        only=('description', 'i18n', 'organization__primary_language_lowercase'),
    )
    def resolve_description(root: Indicator, info) -> RichText | None:
        description = root.description_i18n
        if description is None:
            return None
        return RichText(description)

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field=('related_causes', 'i18n'),
    )
    def resolve_related_causes(root: Indicator, info) -> Iterable[RelatedIndicator]:
        return root.related_causes.filter(causal_indicator__visibility=RestrictedVisibilityModel.VisibilityState.PUBLIC)

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field=('related_effects', 'i18n'),
    )
    def resolve_related_effects(root: Indicator, info) -> Iterable[RelatedIndicator]:
        return root.related_effects.filter(effect_indicator__visibility=RestrictedVisibilityModel.VisibilityState.PUBLIC)

    @staticmethod
    @gql_optimizer.resolver_hints(
        prefetch_related=prefetch_visible_indicator_plans,
    )
    def resolve_plans(root: Indicator, info) -> list[Plan] | PlanQuerySet:
        if hasattr(root, 'visible_plans'):
            return root.visible_plans  # pyright: ignore
        plans = cast('PlanQuerySet', root.plans.all())
        return plans.visible_for_user(info.context.user)

    @staticmethod
    def resolve_normalization_warnings(root: Indicator, info: GQLInfo) -> list[NormalizationWarning]:
        user = user_or_none(info.context.user)
        plan = info.context.active_plan
        if user is None or plan is None:
            return []
        if not user.can_modify_indicator(indicator=root, plan=plan):
            return []
        return get_normalization_warnings(root, user, plan)

    @staticmethod
    def resolve_change_log_message(root: Indicator, _info: GQLInfo) -> BaseChangeLogMessage | None:
        return root.get_public_change_log_message()

    @staticmethod
    def resolve_default_visualization(
        root: Indicator,
        info: GQLInfo,
    ) -> (
        IndicatorDefaultBarChart
        | IndicatorDefaultLineChart
        | IndicatorDefaultAreaChart
        | IndicatorDefaultPieChart
        | IndicatorDefaultSummary
        | None
    ):
        if not root.visualization_type:
            return None
        viz_type = VisualizationType(root.visualization_type)
        if viz_type == VisualizationType.SUMMARY:
            return IndicatorDefaultSummary(indicator=root)

        chart_series = compute_chart_series(root, root.grouping_dimension)
        if viz_type == VisualizationType.BAR_CHART:
            return IndicatorDefaultBarChart(
                indicator=root,
                dimension=root.grouping_dimension,
                bar_type=root.bar_type or None,
                chart_series=chart_series,
            )
        if viz_type == VisualizationType.LINE_CHART:
            return IndicatorDefaultLineChart(
                indicator=root,
                dimension=root.grouping_dimension,
                show_total_line=root.show_total_line,
                chart_series=chart_series,
            )
        if viz_type == VisualizationType.AREA_CHART:
            return IndicatorDefaultAreaChart(
                indicator=root,
                dimension=root.grouping_dimension,
                show_total_line=root.show_total_line,
                chart_series=chart_series,
            )
        if viz_type == VisualizationType.PIE_CHART:
            return IndicatorDefaultPieChart(
                indicator=root,
                dimension=root.grouping_dimension,
                year=root.pie_chart_year,
                chart_series=chart_series,
            )
        return None


class IndicatorDimensionNode(DjangoNode[IndicatorDimension]):
    class Meta:
        model = IndicatorDimension
        fields = public_fields(IndicatorDimension)


class Query:
    indicator = graphene.Field(
        IndicatorNode,
        id=graphene.ID(),
        identifier=graphene.ID(),
        plan=graphene.ID(),
        restrict_to_publicly_visible=graphene.Boolean(default_value=True),
    )
    plan_indicators = graphene.List(
        graphene.NonNull(IndicatorNode),
        plan=graphene.ID(required=True),
        first=graphene.Int(),
        order_by=graphene.String(),
        has_data=graphene.Boolean(),
        has_goals=graphene.Boolean(),
    )
    related_plan_indicators = graphene.List(
        graphene.NonNull(IndicatorNode),
        plan=graphene.ID(required=True),
        first=graphene.Int(),
        category=graphene.ID(),
        order_by=graphene.String(),
    )

    def resolve_plan_indicators(
        self,
        info: GQLInfo,
        plan: str,
        first=None,
        order_by=None,
        has_data=None,
        has_goals=None,
        **kwargs,
    ) -> IndicatorQuerySet | None:
        plan_obj = get_plan_from_context(info, plan)
        if plan_obj is None:
            return None
        if not plan_obj.is_visible_for_user(info.context.user):
            return None

        qs = Indicator.objects.get_queryset().visible_for_user(info.context.user)
        qs = qs.filter(levels__plan=plan_obj, hide_from_indicator_list=False).distinct()

        if has_data is not None:
            qs = qs.filter(latest_value__isnull=not has_data)

        if has_goals is not None:
            qs = qs.filter(goals__isnull=(not has_goals)).distinct()

        qs = order_queryset(qs, IndicatorNode, order_by)
        if first is not None:
            qs = qs[0:first]

        return gql_optimizer.query(qs, info)

    @staticmethod
    def resolve_related_plan_indicators(root, info: GQLInfo, plan: str, **kwargs) -> IndicatorQuerySet | None:
        plan_obj = get_plan_from_context(info, plan)
        if plan_obj is None:
            return None
        if not plan_obj.is_visible_for_user(info.context.user):
            return None
        plans = plan_obj.get_all_related_plans().visible_for_user(info.context.user)
        qs = plans_indicators_queryset(plans=plans, user=info.context.user, **kwargs)
        return gql_optimizer.query(qs, info)

    def resolve_indicator(self, info, restrict_to_publicly_visible: bool, **kwargs) -> Indicator | None:
        obj_id = kwargs.get('id')
        identifier = kwargs.get('identifier')
        plan = kwargs.get('plan')

        if not identifier and not obj_id:
            raise GraphQLError("You must supply either 'id' or 'identifier'")
        user = info.context.user
        qs = Indicator.objects.get_queryset()

        if obj_id:
            try:
                obj_id = int(obj_id)
            except ValueError:
                raise GraphQLError("Invalid 'id'") from None
            qs = qs.filter(id=obj_id)

        if plan:
            plan_obj = get_plan_from_context(info, plan)
            if not plan_obj:
                return None
            if not plan_obj.is_visible_for_user(user):
                return None
            is_admin_request = not restrict_to_publicly_visible and user.can_access_admin(plan_obj)
            qs = qs.visible_for_user(user) if is_admin_request else qs.visible_for_public()
            if is_admin_request and obj_id:
                # The admin also works with indicators that the plan may connect but hasn't, e.g.
                # when entering their values, so match what the admin's indicator listing offers.
                # Identifiers aren't unique, so a lookup by identifier stays within the plan.
                qs = qs.adminable_in_plan_by(user, plan_obj)
            else:
                qs = qs.filter(levels__plan=plan_obj).distinct()
        else:
            qs = qs.visible_for_public()

        if identifier:
            qs = qs.filter(identifier=identifier)

        qs = gql_optimizer.query(qs, info)

        try:
            obj = qs.get()
        except Indicator.DoesNotExist:
            return None

        return obj


def plans_indicators_queryset(plans, user, **kwargs) -> IndicatorQuerySet:
    first = kwargs.get('first')
    order_by = kwargs.get('order_by')
    qs = Indicator.objects.get_queryset().visible_for_user(user)
    qs = qs.filter(plans__in=plans, hide_from_indicator_list=False)

    if isinstance(plans, list) and len(plans) == 1:
        plan = plans[0]
        qs = qs.annotate_related_indicator_counts(plan)
    qs = order_queryset(qs, IndicatorNode, order_by)
    if first is not None:
        qs = qs[0:first]
    return qs


class IndicatorForm(ModelForm[Indicator]):
    # TODO: Eventually we will want to allow updating things other than organization
    class Meta:
        model = Indicator
        fields = ['organization']


class DashboardIndicatorChartSeries(graphene.ObjectType[Any]):
    class Meta:
        description = 'A series of values to be displayed in a dashboard indicator chart'

    dimension_category = graphene.types.Field(DimensionCategoryNode)
    values = graphene.types.List(IndicatorValueNode, required=True)


def compute_chart_series(
    indicator: Indicator,
    dimension: Dimension | None,
) -> list[DashboardIndicatorChartSeries]:
    categories = dimension.categories.all() if dimension else [None]
    series = [
        DashboardIndicatorChartSeries(
            dimension_category=category,
            values=indicator.values.filter(categories=category),
        )
        for category in categories
    ]
    if dimension is not None:
        # Dimensional charts also carry the categoryless (total) values as a
        # series without a category, so the UI can draw the total line. The
        # series is appended even when it is empty, as the UI skips empty
        # totals and checking for values first would cost an extra query.
        total_values = indicator.values.filter(categories=None)
        series.append(DashboardIndicatorChartSeries(dimension_category=None, values=total_values))
    return series


IndicatorVisualizationTypeEnum = graphene.Enum.from_enum(VisualizationType)

from indicators.graphql_interfaces import (  # noqa: E402
    IndicatorAreaChartInterface,
    IndicatorBarChartInterface,
    IndicatorLineChartInterface,
    IndicatorPieChartInterface,
    IndicatorSummaryInterface,
)

__all__ = [
    'IndicatorAreaChartInterface',
    'IndicatorBarChartInterface',
    'IndicatorLineChartInterface',
    'IndicatorPieChartInterface',
    'IndicatorSummaryInterface',
]


class IndicatorDefaultBarChart(graphene.ObjectType):
    class Meta:
        interfaces = (IndicatorBarChartInterface,)

    indicator = graphene.Field(lambda: IndicatorNode, required=True)
    dimension = graphene.Field(DimensionNode)
    bar_type = graphene.String()
    chart_series = graphene.List(graphene.NonNull(DashboardIndicatorChartSeries), required=True)


class IndicatorDefaultLineChart(graphene.ObjectType):
    class Meta:
        interfaces = (IndicatorLineChartInterface,)

    indicator = graphene.Field(lambda: IndicatorNode, required=True)
    dimension = graphene.Field(DimensionNode)
    show_total_line = graphene.Boolean()
    chart_series = graphene.List(graphene.NonNull(DashboardIndicatorChartSeries), required=True)


class IndicatorDefaultAreaChart(graphene.ObjectType):
    class Meta:
        interfaces = (IndicatorAreaChartInterface,)

    indicator = graphene.Field(lambda: IndicatorNode, required=True)
    dimension = graphene.Field(DimensionNode)
    show_total_line = graphene.Boolean()
    chart_series = graphene.List(graphene.NonNull(DashboardIndicatorChartSeries), required=True)


class IndicatorDefaultPieChart(graphene.ObjectType):
    class Meta:
        interfaces = (IndicatorPieChartInterface,)

    indicator = graphene.Field(lambda: IndicatorNode, required=True)
    dimension = graphene.Field(DimensionNode)
    year = graphene.Int()
    chart_series = graphene.List(graphene.NonNull(DashboardIndicatorChartSeries), required=True)


class IndicatorDefaultSummary(graphene.ObjectType):
    class Meta:
        interfaces = (IndicatorSummaryInterface,)

    indicator = graphene.Field(lambda: IndicatorNode, required=True)


class IndicatorDefaultVisualization(graphene.Union):
    class Meta:
        types = (
            IndicatorDefaultBarChart,
            IndicatorDefaultLineChart,
            IndicatorDefaultAreaChart,
            IndicatorDefaultPieChart,
            IndicatorDefaultSummary,
        )
