from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

import graphene
from django.core.exceptions import ValidationError
from django.db.models.enums import TextChoices
from django.utils.translation import gettext_lazy as _
from wagtail import blocks
from wagtail.admin.telepath import register as telepath_register
from wagtail.blocks.stream_block import StreamBlockAdapter
from wagtail.blocks.struct_block import BlockGroup, StructBlockAdapter, StructBlockValidationError  # type: ignore[attr-defined]

from grapple.helpers import register_streamfield_block
from grapple.models import GraphQLBoolean, GraphQLField, GraphQLForeignKey, GraphQLInt

from kausal_common.blocks.base import (
    ColumnBlockBase,
    DashboardColumnInterface,
    FilterBlockBase,
    FilterBlockInterface,
    GeneralFieldBlockBase,
    GeneralFieldBlockInterface,
)
from kausal_common.blocks.conditional_struct_block import ConditionalFieldVisibility, ConditionalStructBlock, Match
from kausal_common.blocks.fields import FieldBlockMetaInterface
from kausal_common.blocks.registry import FieldBlockContext, FieldContextConfig, ModelFieldProperties, ModelFieldRegistry
from kausal_common.blocks.stream_block import generate_stream_block
from kausal_common.graphene.grapple import grapple_field

from aplans.context_vars import ctx_request, get_admin_cache, has_admin_cache

from actions.blocks.choosers import CategoryLevelChooserBlock, CategoryTypeChooserBlock
from actions.blocks.filters import CategoryTypeFilterBlock
from actions.models.category import CategoryLevel, CategoryType
from admin_site.block_icons import FieldIconsMixin
from content.terms import admin_term_gettext_lazy
from indicators.models import Indicator

from . import generated

if TYPE_CHECKING:
    from wagtail.blocks.stream_block import StreamBlock, StreamValue

    from actions.models.features import PlanFeatures

    _StreamBlockBase = StreamBlock
else:
    _StreamBlockBase = object

indicator_registry: ModelFieldRegistry[Indicator]


def _get_plan_features() -> PlanFeatures | None:
    if not ctx_request.is_set():
        return None
    request = ctx_request.get()
    if not has_admin_cache(request):
        return None
    return get_admin_cache(request).plan.features


class PlanFeatureGatedStreamBlockMixin(_StreamBlockBase):
    """
    Marks child blocks as feature-gated based on PlanFeatures flags.

    Subclasses define ``feature_gated_blocks`` as a mapping of block names
    to the PlanFeatures boolean field that must be ``True`` for the block to
    be addable.

    The gating is applied by ``FeatureGatedStreamBlockAdapter`` at telepath
    serialization time: ALL block definitions are still sent to the client (so
    already-saved gated data continues to render), but disabled blocks get a
    ``blockCounts`` entry with ``max_num: 0`` so no new instances can be added.
    Removing the definitions entirely would crash the editor JS and corrupt
    StreamField indice.
    """

    feature_gated_blocks: ClassVar[dict[str, str]]


class _IndicatorDetailsContentStreamFeatureGateMixin(PlanFeatureGatedStreamBlockMixin):
    feature_gated_blocks = {
        'factor_value_summary': 'enable_indicator_factors',
    }


class FeatureGatedStreamBlockAdapter(StreamBlockAdapter):
    """
    Telepath adapter that disables (but does not remove) feature-gated child blocks.

    See ``PlanFeatureGatedStreamBlockMixin`` for the rationale.
    """

    def js_args(self, block) -> list:
        result = super().js_args(block)
        if not hasattr(block, 'feature_gated_blocks'):
            return result
        features = _get_plan_features()
        if features is None:
            return result
        hidden = {name for name, flag in block.feature_gated_blocks.items() if not getattr(features, flag, True)}
        if not hidden:
            return result
        meta = result[3]
        block_counts = dict(meta.get('blockCounts') or {})
        for name in hidden:
            if name in block.child_blocks:
                block_counts[name] = {'max_num': 0}
        meta['blockCounts'] = block_counts
        return result


class IndicatorListColumnInterface(DashboardColumnInterface):
    source_field = graphene.Field(
        lambda: indicator_registry.get_field_enum_for_context(FieldBlockContext.DASHBOARD), required=False
    )


@register_streamfield_block
class IndicatorListColumn(ColumnBlockBase):
    graphql_interfaces = [*ColumnBlockBase.graphql_interfaces, IndicatorListColumnInterface]


class IndicatorContentBlockInterface(GeneralFieldBlockInterface):
    source_field = graphene.Field(
        lambda: indicator_registry.get_field_enum_for_context(FieldBlockContext.DETAILS), required=False
    )


@register_streamfield_block
class IndicatorContentBlock(GeneralFieldBlockBase):
    graphql_interfaces = [FieldBlockMetaInterface, IndicatorContentBlockInterface]


class IndicatorFilterBlockInterface(FilterBlockInterface):
    source_field = graphene.Field(
        lambda: indicator_registry.get_field_enum_for_context(FieldBlockContext.LIST_FILTERS), required=False
    )


@register_streamfield_block
class IndicatorFilterBlock(FilterBlockBase):
    graphql_interfaces = [IndicatorFilterBlockInterface]


indicator_registry = ModelFieldRegistry(
    model=Indicator,
    target_module=generated,
    contexts=[
        FieldContextConfig(
            context=FieldBlockContext.DASHBOARD,
            block_base_class=IndicatorListColumn,
        ),
        FieldContextConfig(
            context=FieldBlockContext.REPORT,
            block_base_class=IndicatorContentBlock,
        ),
        FieldContextConfig(
            context=FieldBlockContext.DETAILS,
            block_base_class=IndicatorContentBlock,
        ),
        FieldContextConfig(
            context=FieldBlockContext.LIST_FILTERS,
            block_base_class=IndicatorFilterBlock,
        ),
    ],
    no_type_autogen=True,
)


def register(*field_props: ModelFieldProperties):
    for field_prop in field_props:
        indicator_registry.register(field_prop)


Field = ModelFieldProperties


def initialize():
    register(
        Field(field_name='name'),
        Field(field_name='description'),
        Field(field_name='organization'),
        Field(field_name='updated_at'),
        Field(field_name='level'),
        Field(field_name='unit'),
        Field(field_name='reference'),
        Field(
            field_name='value_summary',
            custom_label=_('Value summary'),
            has_details_block=True,
            has_report_block=False,
            has_list_filters_block=False,
        ),
        Field(
            field_name='goal_description',
            has_details_block=True,
            has_report_block=False,
            has_list_filters_block=False,
            has_dashboard_column_block=False,
        ),
        Field(
            field_name='causality_nav',
            has_details_block=True,
            has_report_block=False,
            has_list_filters_block=False,
            custom_label=_('Causality navigation'),
        ),
        Field(
            field_name='factor_value_summary',
            custom_label=_('Value summary (by factors)'),
            has_details_block=True,
            has_report_block=False,
            has_list_filters_block=False,
            has_dashboard_column_block=False,
        ),
        Field(
            field_name='visualization',
            custom_label=_('Indicator visualization'),
            has_details_block=True,
            has_report_block=False,
            has_list_filters_block=False,
        ),
        Field(
            field_name='connected_actions',
            # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
            custom_label=admin_term_gettext_lazy('Connected [[T:pl]]'),
            has_details_block=True,
            has_report_block=False,
            has_list_filters_block=False,
        ),
    )
    indicator_registry.finalize()


initialize()


@register_streamfield_block
class IndicatorCategoryColumn(ColumnBlockBase):
    category_type = CategoryTypeChooserBlock(required=True)
    category_level = CategoryLevelChooserBlock(
        required=False, label=_('Category level'), match=r'^list_columns-\d+', append='-value-category_type'
    )

    graphql_fields = ColumnBlockBase.graphql_fields + [
        GraphQLForeignKey('category_type', CategoryType, required=True),
        GraphQLForeignKey('category_level', CategoryLevel, required=False),
    ]

    def clean(self, value):
        ct = value.get('category_type')
        level = value.get('category_level')
        if level is not None and level.type != ct:
            raise StructBlockValidationError({'category_level': ValidationError(_('Invalid category level'))})
        return super().clean(value)


@register_streamfield_block
class IndicatorValueColumn(IndicatorListColumn, ConditionalStructBlock):
    class IndicatorColumnValueType(TextChoices):
        LATEST = 'latest', _('Latest value')
        EARLIEST = 'earliest', _('Earliest value')
        REFERENCE = 'reference', _('Reference value')
        GOAL = 'goal', _('Goal value')

    conditional_rules = [
        ConditionalFieldVisibility(show='highlight_goal_met', when=Match(value_type=(IndicatorColumnValueType.LATEST,))),
    ]

    is_normalized = blocks.BooleanBlock(required=False)
    value_type = blocks.ChoiceBlock(choices=IndicatorColumnValueType.choices, required=True)
    reference_year = blocks.IntegerBlock(
        required=False, label=_('Default year'), help_text=_('Default value year to pick for this column')
    )
    hide_unit = blocks.BooleanBlock(default=False, required=False)
    highlight_goal_met = blocks.BooleanBlock(
        default=True,
        required=False,
        label=_('Highlight if goal is met'),
        help_text=_('Show a tick next to the latest value when the indicator has reached its goal.'),
    )

    @staticmethod
    def resolve_default_year(root: StreamValue.StreamChild, info) -> int | None:
        return root.value.get('reference_year', None)

    @staticmethod
    def resolve_highlight_goal_met(root: StreamValue.StreamChild, info) -> bool:
        if root.value.get('value_type') != IndicatorValueColumn.IndicatorColumnValueType.LATEST:
            return False
        return bool(root.value.get('highlight_goal_met', True))

    graphql_fields = IndicatorListColumn.graphql_fields + [
        GraphQLBoolean('is_normalized', required=True),
        GraphQLField('value_type', graphene.Enum.from_enum(IndicatorColumnValueType), required=True),
        GraphQLInt('reference_year', required=False, deprecation_reason='Use defaultYear instead'),
        grapple_field('default_year', field_type=graphene.Int, resolver=resolve_default_year, required=False),
        GraphQLField('hide_unit', graphene.Boolean, required=True),
        grapple_field('highlight_goal_met', field_type=graphene.Boolean, resolver=resolve_highlight_goal_met, required=True),
    ]


IndicatorListColumnsStream = generate_stream_block(
    name='IndicatorListColumnsStream',
    fields=(
        'name',
        'organization',
        'level',
        ('category', IndicatorCategoryColumn()),
        ('value', IndicatorValueColumn()),
        'unit',
        'updated_at',
    ),
    block_context=FieldBlockContext.DASHBOARD,
    field_registry=indicator_registry,
    mixins=(FieldIconsMixin,),
)


def get_organization_node():
    from orgs.schema import OrganizationNode

    return OrganizationNode


IndicatorListFilterStream = generate_stream_block(
    name='IndicatorListFilterStream',
    fields=(
        'organization',
        'level',
        ('category', CategoryTypeFilterBlock()),
    ),
    block_context=FieldBlockContext.LIST_FILTERS,
    field_registry=indicator_registry,
    mixins=(FieldIconsMixin,),
)


@register_streamfield_block
class IndicatorCategoryContentBlock(IndicatorContentBlock):
    category_type = CategoryTypeChooserBlock(required=True)

    graphql_fields = [
        *IndicatorContentBlock.graphql_fields,
        GraphQLForeignKey('category_type', CategoryType, required=True),
    ]

    class Meta:
        label = _('Category')


@register_streamfield_block
class IndicatorValueSummaryContentBlock(IndicatorContentBlock):
    show_reference_value = blocks.BooleanBlock(
        default=True,
        required=False,
        label=_('Show reference value'),
        help_text=_('This shows the value from the reference year.'),
    )
    reference_year = blocks.IntegerBlock(
        required=False,
        help_text=_('This can be set to override the default reference year.'),
    )
    show_current_value = blocks.BooleanBlock(
        default=True,
        required=False,
        label=_('Show current value'),
    )
    show_goal_value = blocks.BooleanBlock(
        default=True,
        required=False,
        label=_('Show goal value'),
    )
    default_goal_year = blocks.IntegerBlock(
        required=False,
        help_text=_('Default year to pick for the goal value.'),
    )
    show_goal_gap = blocks.BooleanBlock(
        default=True,
        required=False,
        label=_('Show goal gap'),
        help_text=_('This shows the difference between the goal and the current value.'),
    )

    class Meta:
        label = _('Value summary')

    graphql_fields = [
        *IndicatorContentBlock.graphql_fields,
        GraphQLBoolean('show_reference_value'),
        GraphQLInt('reference_year', required=False),
        GraphQLBoolean('show_current_value'),
        GraphQLBoolean('show_goal_value'),
        GraphQLInt('default_goal_year', required=False),
        GraphQLBoolean('show_goal_gap'),
    ]


@register_streamfield_block
class IndicatorFactorValueSummaryContentBlock(IndicatorContentBlock):
    class Meta:
        label = _('Value summary (by factors)')


@register_streamfield_block
class IndicatorVisualizationContentBlock(IndicatorContentBlock):
    show_factor_values = blocks.BooleanBlock(
        default=False,
        required=False,
        label=_('Show calculated values by factors'),
        help_text=_('Include factor-computed values in the visualization.'),
    )

    class Meta:
        label = _('Indicator visualization')

    graphql_fields = [
        *IndicatorContentBlock.graphql_fields,
        GraphQLBoolean('show_factor_values'),
    ]


class _IndicatorVisualizationStructBlockAdapter(StructBlockAdapter):
    feature_gated_fields: ClassVar[dict[str, str]] = {
        'show_factor_values': 'enable_indicator_factors',
    }

    def js_args(self, block) -> list[Any]:
        name, children, meta = super().js_args(block)
        features = _get_plan_features()
        if features is None:
            return [name, children, meta]
        hidden = {f for f, flag in self.feature_gated_fields.items() if not getattr(features, flag, True)}
        if not hidden:
            return [name, children, meta]
        filtered_children = tuple(c for c in children if c.name not in hidden)
        form_layout = meta.get('formLayout')
        if form_layout is not None:
            meta = {
                **meta,
                'formLayout': BlockGroup(
                    [c for c in form_layout.children if not (isinstance(c, str) and c in hidden)],
                    settings=[s for s in form_layout.settings if not (isinstance(s, str) and s in hidden)],
                ),
            }
        return [name, filtered_children, meta]


telepath_register(_IndicatorVisualizationStructBlockAdapter(), IndicatorVisualizationContentBlock)


MAIN_BLOCK_FIELDS: tuple[str | tuple[str, blocks.Block[Any]], ...] = (
    'description',
    'organization',
    'updated_at',
    ('category', IndicatorCategoryContentBlock()),
    'level',
    'reference',
    ('value_summary', IndicatorValueSummaryContentBlock()),
    ('factor_value_summary', IndicatorFactorValueSummaryContentBlock()),
    ('visualization', IndicatorVisualizationContentBlock()),
    'connected_actions',
    'causality_nav',
    'goal_description',
)

ASIDE_BLOCK_FIELDS: tuple[str | tuple[str, blocks.Block[Any]], ...] = (
    'description',
    'organization',
    'updated_at',
    ('category', IndicatorCategoryContentBlock()),
    'level',
    'reference',
    ('value_summary', IndicatorValueSummaryContentBlock()),
    'connected_actions',
    'causality_nav',
    'goal_description',
)

IndicatorAsideContentStream = generate_stream_block(
    name='IndicatorAsideContentStream',
    fields=ASIDE_BLOCK_FIELDS,
    block_context=FieldBlockContext.DETAILS,
    field_registry=indicator_registry,
    mixins=(FieldIconsMixin, _IndicatorDetailsContentStreamFeatureGateMixin),
)

IndicatorMainContentStream = generate_stream_block(
    name='IndicatorMainContentStream',
    fields=MAIN_BLOCK_FIELDS,
    block_context=FieldBlockContext.DETAILS,
    field_registry=indicator_registry,
    mixins=(FieldIconsMixin, _IndicatorDetailsContentStreamFeatureGateMixin),
)

_feature_gated_adapter = FeatureGatedStreamBlockAdapter()
telepath_register(_feature_gated_adapter, IndicatorAsideContentStream)
telepath_register(_feature_gated_adapter, IndicatorMainContentStream)
