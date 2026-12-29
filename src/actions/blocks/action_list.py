from django.utils.translation import gettext_lazy as _
from wagtail import blocks

from grapple.helpers import register_streamfield_block
from grapple.models import GraphQLForeignKey, GraphQLString

from actions.blocks.choosers import CategoryChooserBlock, CategoryLevelChooserBlock
from actions.models.category import Category, CategoryLevel
from content.terms import admin_term_gettext_lazy


@register_streamfield_block
class ActionHighlightsBlock(blocks.StaticBlock):
    class Meta:
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        label = admin_term_gettext_lazy('Highlights ([[action:pl]])')


@register_streamfield_block
class ActionListBlock(blocks.StructBlock):
    heading = blocks.CharBlock(
        required=False,
        # Translators: no word for "action" on purpose, as plans use their own word.
        help_text=_('What heading should be used in the public UI for this list?'),
        default='',
        label=_('Heading'),
    )
    help_text = blocks.CharBlock(
        required=False,
        # Translators: no word for "action" on purpose, as plans use their own word.
        help_text=_('Help text for this list to be shown in the public UI'),
        default='',
        label=_('Help text'),
    )

    category_filter = CategoryChooserBlock(label=_('Filter on category'))
    group_by_category_level = CategoryLevelChooserBlock(
        required=False,
        label=_('Group by level'),
        help_text=_('Use category level for tabbed grouping in the public UI'),
    )

    class Meta:
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        label = admin_term_gettext_lazy('List: [[action:pl]]')

    graphql_fields = [
        GraphQLForeignKey('category_filter', Category),
        GraphQLString('heading', required=False),
        GraphQLString('help_text', required=False),
        GraphQLForeignKey('group_by_category_level', CategoryLevel, required=False),
    ]
