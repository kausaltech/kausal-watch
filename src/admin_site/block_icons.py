"""
Icons for the blocks that stand for a field or a part of a page in the layout settings.

The same fields can be chosen in many places: action and indicator details, dashboard columns, filters, reports. Their
blocks are partly generated, so instead of giving each block class an icon, `FIELD_ICONS` has one for each block name.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from wagtail.blocks import BaseStreamBlock

    _Base = BaseStreamBlock
else:
    _Base = object

DEFAULT_ICON = 'placeholder'  # Wagtail's

# Name of the block in its stream block -> name of the icon
FIELD_ICONS = {
    # Fields of actions and indicators
    'attribute': 'kausal-attribute',
    'categories': 'kausal-category',
    'category': 'kausal-category',
    'connected_actions': 'kausal-action',
    'contact_persons': 'user',
    'dependencies': 'kausal-dependencies',
    'description': 'kausal-description',
    'end_date': 'date',
    'goal_description': 'kausal-target',
    'identifier': 'kausal-identifier',
    'implementation_phase': 'kausal-phase',
    'lead_paragraph': 'pilcrow',
    'level': 'kausal-level',
    'links': 'link',
    'manual_status_reason': 'comment',
    'merged_actions': 'kausal-merge',
    'name': 'title',
    'official_name': 'title',
    'organization': 'kausal-organization',
    'plan': 'kausal-plan',
    'pledges': 'kausal-pledge',
    'primary_org': 'kausal-organization',
    'reference': 'openquote',
    'related_actions': 'kausal-action',
    'related_indicators': 'kausal-indicator',
    'responsible_parties': 'group',
    'responsible_party': 'group',
    'schedule': 'date',
    'schedule_continuous': 'kausal-continuous',
    'start_date': 'date',
    'status': 'kausal-status',
    'tasks': 'kausal-tasks',
    'unit': 'kausal-unit',
    'updated_at': 'time',
    'value': 'decimal',
    # States of tasks
    'cancelled': 'circle-xmark',
    'completed': 'circle-check',
    'in_progress': 'kausal-progress',
    'not_started': 'radio-empty',
    # Other parts of the pages
    'body': 'doc-full',
    'category_list': 'kausal-category',
    'causality_nav': 'kausal-causal-chain',
    'contact_form': 'mail',
    'datasets': 'kausal-dataset',
    'factor_value_summary': 'kausal-calculation',
    'indicator_causal_chain': 'kausal-causal-chain',
    'paths_node_summary': 'kausal-outcome',
    'progress': 'kausal-progress',
    'report_comparison': 'kausal-comparison',
    'section': 'kausal-section',
    'value_summary': 'list-ul',
    'visualization': 'fontawesome-chart-line',
}


class FieldIconsMixin(_Base):
    """Give the child blocks of a stream block their icons from `FIELD_ICONS`, unless they have one of their own."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        for name, block in self.child_blocks.items():
            if name in FIELD_ICONS and block.meta.icon == DEFAULT_ICON:
                block.meta.icon = FIELD_ICONS[name]
