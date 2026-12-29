from __future__ import annotations

import functools
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, Self, cast, override
from urllib.parse import urlsplit

import graphene
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator, URLValidator
from django.db import models
from django.db.models.aggregates import Max
from django.db.models.functions import Cast, Substr
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _
from modelcluster.fields import ParentalKey
from modelcluster.models import ClusterableModel
from modeltrans.fields import TranslationField
from wagtail import blocks
from wagtail.admin.panels import FieldPanel, InlinePanel, MultiFieldPanel
from wagtail.blocks.stream_block import StreamValue
from wagtail.fields import StreamField
from wagtail.models import Page, PagePermissionTester, Revision, Site

import sentry_sdk
from grapple.models import (
    GraphQLBoolean,
    GraphQLField,
    GraphQLForeignKey,
    GraphQLImage,
    GraphQLInt,
    GraphQLString,
)
from loguru import logger
from modelsearch import index

from kausal_common.graphene.grapple import grapple_field, make_grapple_streamfield

from aplans.extensions import get_body_blocks
from aplans.utils import DateFormatField, DateFormatOptions, OrderedModel, PlanRelatedModelWithRevision

from actions.blocks import (
    RelatedPlanListBlock,
    get_default_action_content_blocks,
    get_default_action_filter_blocks,
)
from actions.blocks.action_content import (
    ActionAsideContentBlock,
    ActionMainContentBlock,
)
from actions.blocks.action_dashboard import ActionDashboardColumnBlock
from actions.blocks.action_list import ActionHighlightsBlock, ActionListBlock
from actions.blocks.category_list import CategoryListBlock, CategoryTreeMapBlock, CategoryTypeLevelListBlock
from actions.blocks.category_page_layout import (
    CategoryPageMainBottomBlock,
    CategoryPageMainTopBlock,
)
from actions.blocks.filters import ActionListFilterBlock, CategoryTypeFilterBlock
from actions.blocks.paths_content import PathsOutcomeBlock
from actions.chooser import CategoryChooser, CategoryLevelChooser, CategoryTypeChooser
from actions.models.category import Category, CategoryType
from actions.models.plan import Plan
from admin_site.models import BaseChangeLogMessage
from audit_logging.blocks import ChangeLogMessageBlock
from content.terms import admin_term_gettext_lazy
from indicators.blocks import (
    DashboardRowBlock,
    IndicatorGroupBlock,
    IndicatorHighlightsBlock,
    IndicatorShowcaseBlock,
    RelatedIndicatorsBlock,
)
from indicators.blocks.layout import (
    IndicatorAsideContentStream,
    IndicatorListColumnsStream,
    IndicatorListFilterStream,
    IndicatorMainContentStream,
)
from search.models import SearchableModel, get_supported_variants

from .blocks import (
    AccessibilityStatementComplianceStatusBlock,
    AccessibilityStatementContactFormBlock,
    AccessibilityStatementContactInformationBlock,
    AccessibilityStatementPreparationInformationBlock,
    ActionCategoryFilterCardsBlock,
    ActionStatusGraphsBlock,
    AdaptiveEmbedBlock,
    CardListBlock,
    FrontPageHeroBlock,
    LargeImageBlock,
    QuestionAnswerBlock,
)

PAGE_TRANSLATED_FIELDS = ['title', 'slug', 'url_path']


logger = logger.bind(name=__name__)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from wagtail.admin.panels import Panel
    from wagtail.models import PageManager
    from wagtail.query import PageQuerySet

    from kausal_common.models.types import FK, RevMany

    from aplans.cache import PlanSpecificCache
    from aplans.graphql_types import GQLInfo

    from actions.schema import PageChangeLogMessageNode
    from images.models import AplansImage


def sync_numchild(page: Page) -> None:
    """
    Make the `numchild` of `page` in the database match its actual number of children.

    Treebeard deletes only the node itself if `numchild` in the database is 0, so a stale value
    would leave the page's children in the tree as orphans.
    """
    # The instance's path may be stale, too, if the page was moved through another instance
    tree_fields = Page.objects.filter(pk=page.pk).values_list('path', 'depth', 'numchild').first()
    if tree_fields is None:
        return
    page.path, page.depth, stored = tree_fields
    actual = Page.objects.filter(path__startswith=page.path, depth=page.depth + 1).count()
    page.numchild = actual
    if stored == actual:
        return
    sentry_sdk.capture_message(
        f'Page {page.pk} has numchild {stored} in the database but {actual} children; fixing it',
        level='warning',
    )
    Page.objects.filter(pk=page.pk).update(numchild=actual)


def delete_pages(pages: models.QuerySet[Page]) -> None:
    """
    Delete `pages` and their descendants.

    A queryset delete bypasses `TreeConsistencyMixin.delete()`, so repair `numchild` here as well.
    """
    for page in pages:
        sync_numchild(page)
    pages.delete()


if TYPE_CHECKING:
    _PageBase = Page
else:
    _PageBase = object


class TreeConsistencyMixin(_PageBase):
    """
    Keep page operations from trusting tree fields of stale in-memory instances.

    Treebeard updates the `numchild` of a parent with an `UPDATE` query when a child is added, so
    other in-memory instances of the parent keep their old value. Wagtail trusts such instances in
    two places that can corrupt the tree:

    - When a revision is published, `with_content_json()` copies the tree fields from the instance
      cached on the revision and the whole page is saved. wagtail-localize publishes new
      translations in `on_commit` callbacks, so the translated root pages that
      `Plan.create_default_pages()` creates were saved with `numchild = 0`, although their
      translated subpages had been added in the same transaction.
    - Deleting a page whose `numchild` is 0 in the database deletes only the page itself and
      leaves its children as orphans.
    """

    def with_content_json(self, content):
        if self.pk is not None:
            self.refresh_from_db(fields=['path', 'depth', 'numchild'])
        return super().with_content_json(content)

    def delete(self, *args, **kwargs):
        sync_numchild(self)
        return super().delete(*args, **kwargs)


class AplansPage(TreeConsistencyMixin, SearchableModel['PageQuerySet'], Page):
    i18n = models.JSONField(blank=True, null=True)
    show_in_footer = models.BooleanField[bool, bool](
        default=False,
        verbose_name=_('show in footer'),
        help_text=_('Should the page be shown in the footer?'),
    )
    show_in_additional_links = models.BooleanField[bool, bool](
        default=False,
        verbose_name=_('show in additional links'),
        help_text=_('Should the page be shown in the additional links?'),
    )
    link_in_all_child_plans = models.BooleanField[bool, bool](
        default=False,
        verbose_name=_('show link in child plans'),
        help_text=_('Should this additional link be displayed in child plans?'),
    )

    children_use_secondary_navigation = models.BooleanField[bool, bool](
        default=False,
        verbose_name=_('children use secondary navigation'),
        help_text=_('Should subpages of this page use secondary navigation?'),
    )

    change_log_messages: ClassVar[RevMany[PageChangeLogMessage]]

    content_panels: Sequence[Panel[Any]] = [
        FieldPanel('title'),
    ]

    common_settings_panels = [
        FieldPanel('seo_title'),
        FieldPanel('show_in_menus'),
        FieldPanel('show_in_footer'),
        FieldPanel('show_in_additional_links'),
        FieldPanel('link_in_all_child_plans'),
        FieldPanel('children_use_secondary_navigation'),
        FieldPanel('search_description'),
    ]

    settings_panels = [
        *Page.settings_panels,
        MultiFieldPanel(
            [
                FieldPanel('slug'),
                *common_settings_panels,
            ],
            _('Common page configuration'),
        ),
    ]

    search_fields: Sequence[index.BaseField] = [
        *Page.search_fields,
        index.FilterField('plan'),
    ]

    promote_panels: list[Panel] = []

    graphql_fields = [
        GraphQLField('plan', 'actions.schema.PlanNode', required=False),
        GraphQLBoolean('show_in_footer'),
        GraphQLBoolean('show_in_additional_links'),
        GraphQLBoolean('link_in_all_child_plans'),
        GraphQLBoolean('children_use_secondary_navigation'),
    ]

    class Meta:
        abstract = True

    def get_visible_parent(self, cache: PlanSpecificCache) -> AplansPage | None:
        depth = int(len(self.path) / self.steplen)
        if cache.translated_root_page is None:
            return None
        if depth <= cache.translated_root_page.depth:
            return None

        parent_path = self._get_basepath(self.path, depth=depth - 1)
        for page in cache.visible_pages:
            if page.path == parent_path:
                return page
        return None

    def get_visible_descendants(self, cache: PlanSpecificCache, in_menu: bool = False, max_depth: int | None = None):
        descendants: list[AplansPage] = []
        for page in cache.visible_pages:
            if page.depth <= self.depth:
                continue
            if not page.path.startswith(self.path):
                continue
            if in_menu and not page.show_in_menus:
                continue
            if max_depth is not None and page.depth > self.depth + max_depth:
                continue
            descendants.append(page)
        return descendants

    def get_visible_children(self, cache: PlanSpecificCache, in_menu: bool = False):
        return self.get_visible_descendants(cache, in_menu, max_depth=1)

    def get_visible_ancestors(self, cache: PlanSpecificCache):
        ancestors: list[AplansPage] = []
        for page in cache.visible_pages:
            if page.depth >= self.depth:
                continue
            if not self.path.startswith(page.path):
                continue
            ancestors.append(page)
        return ancestors

    @classmethod
    @functools.cache
    def get_subclasses(cls) -> list[type[AplansPage]]:
        """Get implementations of this abstract base class."""
        content_types = ContentType.objects.filter(app_label=cls._meta.app_label)
        models = [ct.model_class() for ct in content_types]
        return [model for model in models if (model is not None and issubclass(model, cls) and model is not cls)]

    @functools.cached_property
    def plan(self) -> Plan | None:
        root_page = PlanRootPage.objects.get_queryset().ancestor_of(self, inclusive=True).first()
        assert root_page is not None
        site = Site.objects.filter(root_page__translation_key=root_page.translation_key).first()
        # Every URL accessor (url, full_url, get_url_parts) resolves the plan's canonical domain.
        plan = Plan.objects.filter(site=site).prefetch_related('domains').first()
        return plan

    @classmethod
    def filter_for_language(cls, qs: PageQuerySet, language: str | None) -> PageQuerySet:
        if language is None:
            return qs
        languages = get_supported_variants(language)
        qs = qs.filter(locale__language_code__in=languages)
        qs = qs.live().public()

        root_page_key = PlanRootPage.objects.filter(path=models.OuterRef('path')[0:8]).values('translation_key')
        qs = qs.annotate(root_page_key=root_page_key)
        plan = Plan.objects.filter(site__root_page__translation_key=models.OuterRef('root_page_key')).values('id')
        qs = qs.annotate(plan=plan)
        return qs

    def get_indexed_instance(self) -> Self | None:
        return super(Page, self).get_indexed_instance()

    def get_url_parts(self, request=None):
        plan = self.plan
        if not plan:
            return super().get_url_parts(request)

        try:
            view_url = urlsplit(plan.get_view_url(active_locale=self.locale.language_code))
        except ValueError:
            return None
        # Wagtail returns only the path part when it deems the URL local (a single site, or a request on the
        # page's own site), so the locale prefix and base path must be in the path part, not the root URL.
        return (plan.site_id, f'{view_url.scheme}://{view_url.netloc}', view_url.path + self.url_path)

    # Disable Wagtail's previews because our hacks make them break
    @property
    def preview_modes(self):
        return []

    def get_public_change_log_message(self) -> BaseChangeLogMessage | None:
        """Get the most recent public change log message for this page."""
        return self.change_log_messages.order_by('-created_at').first()


class PageProtocol(Protocol):
    slug: models.SlugField[str, str]

    def get_siblings(self) -> PageQuerySet[Page]: ...


class DefaultSlugForCopyingMixin:
    def default_slug_for_copying(self: PageProtocol) -> str:
        """Get a slug a copy of this page should have by default."""
        # Build a string of the form '{slug}-copy{i}', where '{slug}' is this page's slug and '{i}' is a positive
        # integer such that:
        # (a) if no sibling page with such a slug exists: '{i}' is 1.
        # (b) otherwise, '{i}' is the greatest integer such that a sibling page with slug '{slug}-copy{i-1}' exists.
        slug_base = f'{self.slug}-copy'
        regex = rf'^{slug_base}\d+$'
        max_copy_number = (
            self
            .get_siblings()
            .filter(slug__regex=regex)
            .annotate(copy_number=Cast(Substr('slug', len(slug_base) + 1), models.IntegerField()))
            .aggregate(Max('copy_number'))['copy_number__max']
        )
        if not max_copy_number:
            max_copy_number = 0
        return f'{slug_base}{max_copy_number + 1}'


def _get_page_change_log_message_node() -> type[PageChangeLogMessageNode]:
    from actions.schema import PageChangeLogMessageNode

    return PageChangeLogMessageNode


class PlanRootPage(DefaultSlugForCopyingMixin, AplansPage):  # type: ignore[misc]
    body = StreamField([
        ('front_page_hero', FrontPageHeroBlock()),
        ('category_list', CategoryListBlock()),
        ('indicator_group', IndicatorGroupBlock()),
        ('indicator_highlights', IndicatorHighlightsBlock()),
        ('indicator_showcase', IndicatorShowcaseBlock()),
        ('dashboard_row', DashboardRowBlock()),
        ('action_highlights', ActionHighlightsBlock()),
        ('related_plans', RelatedPlanListBlock()),
        ('cards', CardListBlock()),
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        ('action_links', ActionCategoryFilterCardsBlock(label=admin_term_gettext_lazy('Links by category ([[action:pl]])'))),
        ('text', blocks.RichTextBlock(label=_('Text'))),
        ('action_status_graphs', ActionStatusGraphsBlock()),
        ('category_tree_map', CategoryTreeMapBlock()),
        ('large_image', LargeImageBlock()),
        ('embed', AdaptiveEmbedBlock()),
        ('paths_outcome', PathsOutcomeBlock()),
        ('change_log_message', ChangeLogMessageBlock()),
    ])

    content_panels = [
        FieldPanel('body'),
    ]

    parent_page_types: Sequence[type[Page] | str] = []

    @staticmethod
    def resolve_change_log_message(root: PlanRootPage, _info: GQLInfo) -> BaseChangeLogMessage | None:
        return root.get_public_change_log_message()

    graphql_fields = AplansPage.graphql_fields + [
        make_grapple_streamfield(lambda: PlanRootPage, 'body'),
        grapple_field(
            'change_log_message',
            field_type=_get_page_change_log_message_node,
            resolver=resolve_change_log_message,
            required=False,
        ),
    ]

    search_fields: Sequence[index.BaseField] = [
        *AplansPage.search_fields,
        index.SearchField('body'),
    ]

    _default_manager: ClassVar[PageManager[Self]]

    class Meta:
        verbose_name = _('Front page')
        verbose_name_plural = _('Front pages')

    def set_url_path(self, parent):
        # Ensure the parent is the global root page
        assert self.depth == 2
        self.url_path = '/'
        return self.url_path


class EmptyPage(AplansPage):
    parent_page_types = [PlanRootPage, 'EmptyPage', 'StaticPage', 'CategoryPage']

    _default_manager: ClassVar[PageManager[Self]]

    class Meta:
        verbose_name = _('Empty page')
        verbose_name_plural = _('Empty pages')


class StaticPage(AplansPage):
    header_image: FK[AplansImage | None] = models.ForeignKey(
        'images.AplansImage',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
        verbose_name=_('Header image'),
        help_text=_('Image to use in the header for this page'),
    )
    lead_paragraph = models.TextField[str | None, str | None](
        null=True,
        blank=True,
        verbose_name=_('Lead paragraph'),
        help_text=_('Lead paragraph right under the heading'),
    )

    body = StreamField[StreamValue | None](
        [
            ('paragraph', blocks.RichTextBlock(label=_('Paragraph'))),
            ('qa_section', QuestionAnswerBlock(icon='help')),
            ('category_list', CategoryListBlock()),
            ('category_level_list', CategoryTypeLevelListBlock()),
            ('paths_outcome', PathsOutcomeBlock()),
            ('indicator_group', IndicatorGroupBlock()),
            ('dashboard_row', DashboardRowBlock()),
            ('embed', AdaptiveEmbedBlock()),
            ('category_tree_map', CategoryTreeMapBlock()),
            ('large_image', LargeImageBlock()),
            ('change_log_message', ChangeLogMessageBlock()),
            *get_body_blocks('StaticPage'),
        ],
        null=True,
        blank=True,
    )

    content_panels: Sequence[Panel[Any]] = [
        *AplansPage.content_panels,
        FieldPanel('header_image'),
        FieldPanel('lead_paragraph'),
        FieldPanel('body'),
    ]

    parent_page_types = [PlanRootPage, EmptyPage, 'StaticPage', 'CategoryPage']

    @staticmethod
    def resolve_change_log_message(root: StaticPage, _info: GQLInfo) -> BaseChangeLogMessage | None:
        return root.get_public_change_log_message()

    graphql_fields = AplansPage.graphql_fields + [
        GraphQLImage('header_image'),
        GraphQLString('lead_paragraph'),
        make_grapple_streamfield(lambda: StaticPage, 'body'),
        grapple_field(
            'change_log_message',
            field_type=_get_page_change_log_message_node,
            resolver=resolve_change_log_message,
            required=False,
        ),
    ]

    search_fields: Sequence[index.BaseField] = [
        *AplansPage.search_fields,
        index.SearchField('lead_paragraph'),
        index.SearchField('body'),
    ]

    _default_manager: ClassVar[PageManager[Self]]

    class Meta:
        verbose_name = _('Content page')
        verbose_name_plural = _('Content pages')


class ReadOnlyFieldPanelWithRawValueId(FieldPanel):
    """Variant of FieldPanel where `raw_value.id` is added as a hidden <input> element to be used by JS code."""

    def __init__(self, *args, **kwargs):
        kwargs['read_only'] = True
        super().__init__(*args, **kwargs)

    read_only_output_template_name = 'aplans/panels/read_only_output_with_raw_value_id.html'


class CategoryTypeRelatedPagePermissionTester(PagePermissionTester):
    def __init__(self, user, page, category_type):
        super().__init__(user, page)
        self.category_type = category_type

    def can_add_subpage(self):
        return super().can_add_subpage() and not self.category_type.synchronize_with_pages

    def can_delete(self, ignore_bulk=False):
        return super().can_delete(ignore_bulk) and not self.category_type.synchronize_with_pages

    def can_reorder_children(self):
        return super().can_reorder_children() and not self.category_type.synchronize_with_pages

    def can_move(self):
        return super().can_move() and not self.category_type.synchronize_with_pages

    def can_copy(self):
        return super().can_copy() and not self.category_type.synchronize_with_pages


class CategoryTypePagePermissionTester(CategoryTypeRelatedPagePermissionTester):
    def __init__(self, user, page):
        super().__init__(user, page, page.category_type)


class CategoryPagePermissionTester(CategoryTypeRelatedPagePermissionTester):
    def __init__(self, user, page):
        super().__init__(user, page, page.category.type)


class CategoryTypePage(StaticPage):
    category_type: FK[CategoryType] = models.ForeignKey(
        CategoryType,
        on_delete=models.PROTECT,
        null=False,
        verbose_name=_('Category type'),
        related_name='category_type_pages',
    )

    content_panels: Sequence[Panel[Any]] = [
        *StaticPage.content_panels,
        # We use a version of FieldPanel with a hacked read-only template to provide the ID of the selected category
        # type as a hidden <input> element.
        ReadOnlyFieldPanelWithRawValueId('category_type', widget=CategoryTypeChooser),
        InlinePanel['CategoryTypePage', 'CategoryTypePageLevelLayout'](
            'level_layouts',
            heading=_('Level layouts'),
            panels=[
                FieldPanel(
                    'level',
                    widget=CategoryLevelChooser(
                        linked_fields={
                            # ID of the hidden <input> element with the category type ID
                            'type': '#panel-child-content-child-category_type-raw-value-id',
                        }
                    ),
                ),
                FieldPanel('layout_main_top'),
                FieldPanel('layout_main_bottom'),
                FieldPanel('icon_size'),
            ],
        ),
    ]

    level_layouts: RevMany[CategoryTypePageLevelLayout]
    _default_manager: ClassVar[PageManager[Self]]

    class Meta:
        verbose_name = _('Category type page')
        verbose_name_plural = _('Category type pages')

    @property
    def remove_sort_menu_order_button(self):
        return self.category_type.synchronize_with_pages

    def permissions_for_user(self, user):
        return CategoryTypePagePermissionTester(user, self)


# FIXME: Duplicated code (see action_list_page_streamfield_node_getter)
def category_type_page_level_layout_streamfield_node_getter(field_name):
    def get_node() -> GraphQLField:
        from grapple.registry import registry

        field = CategoryTypePageLevelLayout._meta.get_field(field_name)
        assert isinstance(field, StreamField)
        node = registry.streamfield_blocks[type(field.stream_block)]
        field_type = graphene.List(graphene.NonNull(node))
        return GraphQLField(field_name, field_type, required=False)  # type: ignore

    return get_node


class CategoryTypePageLevelLayout(ClusterableModel):
    class IconSize(models.TextChoices):
        SMALL = 'S', _('Small')
        MEDIUM = 'M', _('Medium')
        LARGE = 'L', _('Large')

    page = ParentalKey(
        CategoryTypePage,
        on_delete=models.CASCADE,
        related_name='level_layouts',
        verbose_name=('page'),
    )
    level = models.ForeignKey(
        'actions.CategoryLevel',
        on_delete=models.CASCADE,
        related_name='level_layouts',
        null=True,
        blank=True,
        verbose_name=_('level'),
    )
    layout_main_top = StreamField['StreamValue | None'](
        block_types=CategoryPageMainTopBlock(),
        null=True,
        blank=True,
        verbose_name=_('layout main top'),
    )
    layout_main_bottom = StreamField['StreamValue | None'](
        block_types=CategoryPageMainBottomBlock(),
        null=True,
        blank=True,
        verbose_name=_('layout main bottom'),
    )
    icon_size = models.CharField(
        max_length=4,
        choices=IconSize.choices,
        default=IconSize.MEDIUM,
        verbose_name=_('icon size'),
    )

    graphql_fields = [
        category_type_page_level_layout_streamfield_node_getter('layout_main_top'),
        category_type_page_level_layout_streamfield_node_getter('layout_main_bottom'),
        GraphQLString('icon_size'),
    ]

    class Meta:
        unique_together = (('page', 'level'),)

    def clean(self) -> None:
        super().clean()
        # FIXME: There is no page since it's a clusterable model
        # category_type = self.page.category_type
        # if self.level is not None and self.level not in category_type.levels.all():
        #     raise ValidationError({'level': "Invalid level"})


class CategoryPage(AplansPage):
    category: FK[Category] = models.ForeignKey(
        Category,
        on_delete=models.PROTECT,
        null=False,
        verbose_name=_('Category'),
        related_name='category_pages',
    )
    category_id: int
    body = StreamField['StreamValue | None'](
        [
            ('text', blocks.RichTextBlock(label=_('Text'))),
            ('qa_section', QuestionAnswerBlock(icon='help')),
            ('indicator_group', IndicatorGroupBlock()),
            ('related_indicators', RelatedIndicatorsBlock()),
            ('dashboard_row', DashboardRowBlock()),
            ('category_list', CategoryListBlock()),
            ('action_list', ActionListBlock()),
            ('embed', AdaptiveEmbedBlock()),
            ('change_log_message', ChangeLogMessageBlock()),
        ],
        null=True,
        blank=True,
    )

    content_panels: Sequence[Panel[Any]] = [
        *AplansPage.content_panels,
        FieldPanel('category', widget=CategoryChooser, read_only=True),
        FieldPanel('body'),
    ]

    parent_page_types = [PlanRootPage, EmptyPage, StaticPage, 'CategoryPage', 'CategoryTypePage']
    subpage_types = [StaticPage, 'CategoryPage']

    graphql_fields = AplansPage.graphql_fields + [
        GraphQLForeignKey('category', Category, source='resolve_category_for_graphql'),
        make_grapple_streamfield(lambda: CategoryPage, 'body'),
        GraphQLForeignKey('layout', CategoryTypePageLevelLayout),
    ]

    search_fields: Sequence[index.BaseField] = [
        *AplansPage.search_fields,
        index.FilterField('category'),
        index.SearchField('body'),
    ]

    _default_manager: ClassVar[PageManager[Self]]

    class Meta:
        verbose_name = _('Category page')
        verbose_name_plural = _('Category pages')

    def set_url_path(self, parent: Page):  # type: ignore[override]
        if self.category.type.hide_category_identifiers:
            path = f'{self.slug}/'
        else:
            path = f'{slugify(self.category.identifier)}-{self.slug}/'
        assert parent is not None
        self.url_path = parent.url_path + path
        return self.url_path

    def validate_unique(self, exclude=None):
        # This can't be a constraint on the DB level because `locale` and `category` are in different tables
        super().validate_unique(exclude)
        qs = CategoryPage.objects.filter(category=self.category, locale=self.locale)
        if self.pk:
            qs = qs.exclude(pk=self.pk)
        if qs.exists():
            raise ValidationError({
                'category': _('This category already has a page'),
            })

    def resolve_category_for_graphql(self, info: GQLInfo) -> Category | None:
        """
        Load the category with what the GraphQL query asks of it and its parents.

        Following the foreign key would load everything below the category one object at a time.
        """
        import graphene_django_optimizer as gql_optimizer

        return gql_optimizer.query(Category.objects.filter(pk=self.category_id), info).first()

    def get_layout(self) -> CategoryTypePageLevelLayout | None:
        type_page = cast('CategoryTypePage | None', self.get_ancestors().type(CategoryTypePage).specific().last())
        if not type_page:
            return None
        # First try to get layout for the specific level; if this fails, get layout where `level` is NULL
        level = self.category.get_level()
        if level:
            try:
                return type_page.level_layouts.get(level=level)
            except CategoryTypePageLevelLayout.DoesNotExist:
                pass
        try:
            return type_page.level_layouts.get(level__isnull=True)
        except CategoryTypePageLevelLayout.DoesNotExist:
            return None

    # FIXME
    @property
    def layout(self):
        return self.get_layout()

    def permissions_for_user(self, user):
        return CategoryPagePermissionTester(user, self)


class FixedSlugPage(AplansPage):
    """
    Page with fixed slug.

    Define `force_slug` in the body of subclasses. You may also want to set is_creatable to False there to allow only
    programmatic creation.

    Since the slug is fixed, there can be at most one child page of the respective type.
    """

    force_slug: ClassVar[str]

    class Meta:
        abstract = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.slug:  # type: ignore[has-type]
            self.slug = self.__class__.force_slug

    restrict_more_button_permissions_very_much = True
    remove_page_action_menu_items_except_publish = True

    lead_content = models.TextField[str, str](
        blank=True,
        verbose_name=_('lead content'),
    )

    content_panels: Sequence[Panel[Any]] = [
        *AplansPage.content_panels,
        FieldPanel('lead_content'),
    ]
    settings_panels = [
        MultiFieldPanel(
            AplansPage.common_settings_panels,
            _('Common page configuration'),
        ),
    ]

    graphql_fields = AplansPage.graphql_fields + [
        GraphQLString('lead_content'),
    ]


# Adapted from graphene.types.enum.EnumMeta.from_enum() because the original doesn't let us change the name. So the type
# created for ActionListPage.View would be called "View" instead of the more reasonable "ActionListPageView".
def graphql_type_from_enum(enum: type[models.Choices], name=None):
    meta_dict = {
        'enum': enum,
        'name': name,
        'description': None,
        'deprecation_reason': None,
    }
    meta_class = type('Meta', (object,), meta_dict)
    return type(enum.__name__, (graphene.types.Enum,), {'Meta': meta_class})


def action_list_streamfield(field_name: str):
    return make_grapple_streamfield(lambda: ActionListPage, field_name)


class ActionListPage(FixedSlugPage):
    class View(models.TextChoices):
        CARDS = 'cards', _('Cards')
        DASHBOARD = 'dashboard', _('Dashboard')

    primary_filters = StreamField['StreamValue | None'](block_types=ActionListFilterBlock(), null=True, blank=True)
    main_filters = StreamField['StreamValue | None'](block_types=ActionListFilterBlock(), null=True, blank=True)
    advanced_filters = StreamField['StreamValue | None'](block_types=ActionListFilterBlock(), null=True, blank=True)

    dashboard_columns = StreamField['StreamValue | None'](block_types=ActionDashboardColumnBlock(), null=True, blank=True)

    details_main_top = StreamField['StreamValue | None'](block_types=ActionMainContentBlock(), null=True, blank=True)
    details_main_bottom = StreamField['StreamValue | None'](block_types=ActionMainContentBlock(), null=True, blank=True)
    details_aside = StreamField['StreamValue | None'](block_types=ActionAsideContentBlock(), null=True, blank=True)

    card_icon_category_type = models.ForeignKey(
        CategoryType,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    default_view = models.CharField(
        max_length=30,
        choices=View.choices,
        default=View.CARDS,
        verbose_name=_('default view'),
        # Translators: no word for "action" on purpose, as plans use their own word.
        help_text=_('Tab of the list page that should be visible by default'),
    )
    heading_hierarchy_depth = models.IntegerField(
        verbose_name=_('Subheading hierarchy depth'),
        help_text=_('Depth of category hierarchy to present as subheadings starting from the root.'),
        validators=(MinValueValidator(1),),
        default=1,
    )
    action_date_format = DateFormatField(
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        verbose_name=admin_term_gettext_lazy('Date format ([[action:pl]])'),
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        help_text=admin_term_gettext_lazy('Default format used in the public UI for when the [[action:pl]] start and end.'),
        default=DateFormatOptions.FULL,
    )
    task_date_format = DateFormatField(
        verbose_name=_('Task due date format'),
        # Translators: no word for "action" on purpose, as plans use their own word.
        help_text=_('Default format of task due dates shown in the public UI.'),
        default=DateFormatOptions.FULL,
    )
    include_related_plans = models.BooleanField(
        verbose_name=_('Include related plans'),
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        help_text=admin_term_gettext_lazy('Enable to make this page include [[action:pl]] from related plans.'),
        default=False,
    )

    force_slug = 'actions'
    is_creatable = False  # Only let this be created programmatically

    parent_page_type = [PlanRootPage]

    content_panels: Sequence[Panel[Any]] = [
        *FixedSlugPage.content_panels,
        FieldPanel('default_view'),
        FieldPanel('heading_hierarchy_depth'),
        FieldPanel('include_related_plans'),
        FieldPanel('action_date_format'),
        FieldPanel('task_date_format'),
        MultiFieldPanel(
            [
                FieldPanel('primary_filters', heading=_('Primary filters')),
                FieldPanel('main_filters', heading=_('Main filters')),
                FieldPanel('advanced_filters', heading=_('Advanced filters (hidden by default)')),
            ],
            # Translators: no word for "action" on purpose, as plans use their own word.
            heading=_('List filters'),
            classname='collapsible collapsed',
        ),
        MultiFieldPanel(
            [
                FieldPanel('details_main_top', heading=_('Main column (top part on mobile)')),
                FieldPanel('details_main_bottom', heading=_('Main column (bottom part on mobile)')),
                FieldPanel('details_aside', heading=_('Side column')),
            ],
            # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
            heading=admin_term_gettext_lazy('Details page ([[action]])'),
            classname='collapsible collapsed',
        ),
        # Translators: no word for "action" on purpose, as plans use their own word.
        FieldPanel('dashboard_columns', heading=_('Dashboard columns'), classname='collapsible collapsed'),
    ]

    graphql_fields = FixedSlugPage.graphql_fields + [
        # Graphene / grapple don't allow us to easily add default_view here. If we added
        # GraphQLField('default_view', graphene.Enum.from_enum(View), required=True),
        # then the type would be called `View`, not `ActionListPageView`, as the automatically generated type is.
        GraphQLField('default_view', graphql_type_from_enum(View, 'ActionListPageView'), required=True),
        GraphQLInt(field_name='heading_hierarchy_depth', required=True),
        GraphQLBoolean('include_related_plans'),
        GraphQLString('action_date_format'),
        GraphQLString('task_date_format'),
        action_list_streamfield('primary_filters'),
        action_list_streamfield('main_filters'),
        action_list_streamfield('advanced_filters'),
        action_list_streamfield('details_main_top'),
        action_list_streamfield('details_main_bottom'),
        action_list_streamfield('details_aside'),
        action_list_streamfield('dashboard_columns'),
    ]

    _default_manager: ClassVar[PageManager[Self]]

    def set_default_content_blocks(self):
        site = self.get_site()
        if site is None:
            raise ValueError('ActionListPage has no site.')
        plan = cast('Plan', site.plan)  # pyright: ignore

        blks = get_default_action_content_blocks(plan)
        for key, val in blks.items():
            assert self._meta.get_field(key)
            setattr(self, key, val)

        blks = get_default_action_filter_blocks(plan)
        for key, val in blks.items():
            assert self._meta.get_field(key)
            setattr(self, key, val)

        self.save()

    def contains_model_instance_block(self, instance, field_name):
        field = getattr(self, field_name)
        return field.stream_block.contains_model_instance(instance, field)

    def insert_model_instance_block(self, instance, field_name):
        field = getattr(self, field_name)
        return field.stream_block.insert_model_instance(instance, field)

    def remove_model_instance_block(self, instance, field_name):
        field = getattr(self, field_name)
        return field.stream_block.remove_model_instance(instance, field)

    class Meta:
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        verbose_name = admin_term_gettext_lazy('List page ([[action:pl]])')
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        verbose_name_plural = admin_term_gettext_lazy('List pages ([[action:pl]])')


def indicator_list_streamfield(field_name: str):
    return make_grapple_streamfield(lambda: IndicatorListPage, field_name)


class IndicatorListPage(FixedSlugPage):
    force_slug = 'indicators'
    is_creatable = False  # Only let this be created programmatically
    parent_page_type = [PlanRootPage]

    display_insights = models.BooleanField(
        default=True,
        help_text=_('Should insight network be shown for indicators?'),
        verbose_name=_('Display insights'),
    )

    display_level = models.BooleanField(
        default=True,
        help_text=_('Should the indicator level be shown for indicators? (Displayed in the column "Type")'),
        verbose_name=_('Display level'),
    )

    include_related_plans = models.BooleanField(
        verbose_name=_('Include related plans'),
        help_text=_('Enable to make this page include indicators from related plans.'),
        default=False,
    )

    list_columns = StreamField['StreamValue | None'](block_types=IndicatorListColumnsStream(), null=True, blank=True)

    primary_filters = StreamField['StreamValue | None'](block_types=IndicatorListFilterStream(), null=True, blank=True)
    main_filters = StreamField['StreamValue | None'](block_types=IndicatorListFilterStream(), null=True, blank=True)
    advanced_filters = StreamField['StreamValue | None'](block_types=IndicatorListFilterStream(), null=True, blank=True)

    details_main_top = StreamField['StreamValue | None'](block_types=IndicatorMainContentStream(), null=True, blank=True)
    details_main_bottom = StreamField['StreamValue | None'](block_types=IndicatorMainContentStream(), null=True, blank=True)
    details_aside = StreamField['StreamValue | None'](block_types=IndicatorAsideContentStream(), null=True, blank=True)

    content_panels: Sequence[Panel[Any]] = [
        *FixedSlugPage.content_panels,
        FieldPanel('display_insights'),
        FieldPanel('display_level'),
        FieldPanel('include_related_plans'),
        MultiFieldPanel(
            [
                FieldPanel('primary_filters', heading=_('Primary filters')),
                FieldPanel('main_filters', heading=_('Main filters')),
                FieldPanel('advanced_filters', heading=_('Advanced filters (hidden by default)')),
            ],
            heading=_('Indicator list filters'),
            classname='collapsible collapsed',
        ),
        FieldPanel('list_columns', heading=_('Indicator list columns'), classname='collapsible collapsed'),
        MultiFieldPanel(
            [
                FieldPanel('details_main_top', heading=_('Main column (top part on mobile)')),
                FieldPanel('details_main_bottom', heading=_('Main column (bottom part on mobile)')),
                FieldPanel('details_aside', heading=_('Side column')),
            ],
            heading=_('Indicator details view'),
            classname='collapsible collapsed',
        ),
    ]

    graphql_fields = FixedSlugPage.graphql_fields + [
        GraphQLBoolean('display_insights'),
        GraphQLBoolean('display_level'),
        GraphQLBoolean('include_related_plans'),
        indicator_list_streamfield('primary_filters'),
        indicator_list_streamfield('main_filters'),
        indicator_list_streamfield('advanced_filters'),
        indicator_list_streamfield('list_columns'),
        indicator_list_streamfield('details_main_top'),
        indicator_list_streamfield('details_main_bottom'),
        indicator_list_streamfield('details_aside'),
    ]

    _default_manager: ClassVar[PageManager[Self]]

    class Meta:
        verbose_name = _('Indicator list page')
        verbose_name_plural = _('Indicator list pages')

    def get_category_types_for_filters(self) -> list[CategoryType]:
        cts = set()
        for stream in (self.primary_filters, self.main_filters, self.advanced_filters):
            if stream is None:
                continue
            for child in stream.blocks_by_name('category'):
                if not isinstance(child.block, CategoryTypeFilterBlock):
                    msg = f'Block {child.block} on IndicatorListPage {self.pk} is not a CategoryTypeFilterBlock'
                    logger.error(msg, **{'page.id': self.pk})
                    raise TypeError(msg)
                ct = cast('CategoryType | None', child.value.get('category_type'))
                if ct is None:
                    msg = f'Block {child.block} on IndicatorListPage {self.pk} has no category type'
                    logger.error(msg, **{'page.id': self.pk})
                    raise TypeError(msg)
                cts.add(ct)

        return list(cts)


class PledgeListPage(FixedSlugPage):
    """Page for displaying list of pledges."""

    force_slug = 'pledges'
    is_creatable = True  # Allow manual creation
    parent_page_types = ['PlanRootPage']
    subpage_types: list[str] = []

    def get_admin_display_title(self):
        return _('Pledges')

    background_image: FK[AplansImage | None] = models.ForeignKey(
        'images.AplansImage',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
        verbose_name=_('Background image'),
    )

    content_panels: Sequence[Panel[Any]] = [
        *FixedSlugPage.content_panels,
        FieldPanel('background_image'),
    ]

    graphql_fields = FixedSlugPage.graphql_fields + [
        GraphQLImage('background_image'),
    ]

    _default_manager: ClassVar[PageManager[Self]]

    @classmethod
    @override
    def can_create_at(cls, parent: Page) -> bool:
        if not super().can_create_at(parent):
            return False
        if not isinstance(parent, PlanRootPage):
            return False
        if parent.get_children().filter(slug=cls.force_slug).exists():
            return False
        plan = parent.plan
        if plan and plan.features.enable_community_engagement:
            return True
        return False

    class Meta:
        verbose_name = _('Pledge list page')
        verbose_name_plural = _('Pledge list pages')


class ImpactGroupPage(FixedSlugPage):
    force_slug = 'impact-groups'
    is_creatable = False  # Only let this be created programmatically
    parent_page_type = [PlanRootPage]

    _default_manager: ClassVar[PageManager[Self]]

    class Meta:
        verbose_name = _('Impact group page')
        verbose_name_plural = _('Impact group pages')


class PrivacyPolicyPage(FixedSlugPage):
    force_slug = 'privacy'
    is_creatable = False  # Only let this be created programmatically
    parent_page_type = [PlanRootPage]

    body = StreamField['StreamValue | None'](
        [
            ('text', blocks.RichTextBlock(label=_('Text'))),
            # TODO: What blocks do we want to offer here (cf. AccessibilityStatementPage)?
        ],
        null=True,
        blank=True,
    )

    _default_manager: ClassVar[PageManager[Self]]

    class Meta:
        verbose_name = _('Privacy policy page')
        verbose_name_plural = _('Privacy policy pages')


class AccessibilityStatementPage(FixedSlugPage):
    force_slug = 'accessibility'
    is_creatable = False  # Only let this be created programmatically
    parent_page_type = [PlanRootPage]

    body = StreamField['StreamValue | None'](
        [
            ('text', blocks.RichTextBlock(label=_('Text'))),
            ('compliance_status', AccessibilityStatementComplianceStatusBlock()),
            ('preparation', AccessibilityStatementPreparationInformationBlock()),
            ('contact_information', AccessibilityStatementContactInformationBlock()),
            ('contact_form', AccessibilityStatementContactFormBlock()),
        ],
        null=True,
        blank=True,
    )

    content_panels: Sequence[Panel[Any]] = [
        *FixedSlugPage.content_panels,
        FieldPanel('body'),
    ]

    graphql_fields = FixedSlugPage.graphql_fields + [
        make_grapple_streamfield(lambda: AccessibilityStatementPage, 'body'),
    ]

    _default_manager: ClassVar[PageManager[Self]]

    class Meta:
        verbose_name = _('Accessibility statement page')
        verbose_name_plural = _('Accessibility statement pages')


class PlanLink(OrderedModel, PlanRelatedModelWithRevision):
    """A link related to a plan."""

    plan = ParentalKey(Plan, on_delete=models.CASCADE, verbose_name=_('plan'), related_name='links')
    url = models.URLField(max_length=400, verbose_name=_('URL'), validators=[URLValidator(('http', 'https'))])
    title = models.CharField(max_length=254, verbose_name=_('title'), blank=True)

    public_fields = [
        'id',
        'plan',
        'url',
        'title',
        'order',
    ]

    i18n = TranslationField(
        fields=['title', 'url'],
        default_language_field='plan__primary_language_lowercase',
    )

    url_i18n: str
    title_i18n: str

    class Meta:
        ordering = ['plan', 'order']
        indexes = [
            models.Index(fields=['plan', 'order']),
        ]
        verbose_name = _('external plan link')
        verbose_name_plural = _('external plan links')

    def __str__(self):
        if self.title:
            return f'{self.title}: {self.url}'
        return self.url

    def filter_siblings(self, qs: models.QuerySet[Self, Self]) -> models.QuerySet[Self, Self]:
        return qs.filter(plan=self.plan)


class PageChangeLogMessage(BaseChangeLogMessage):
    page = models.ForeignKey(
        Page,
        on_delete=models.CASCADE,
        related_name='change_log_messages',
        verbose_name=_('page'),
    )
    revision = models.ForeignKey(
        Revision,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
        verbose_name=_('revision'),
        help_text=_('The revision this change history message is associated with'),
    )

    public_fields: ClassVar = BaseChangeLogMessage.public_fields + [
        'page',
    ]

    class Meta:
        verbose_name = _('page change history message')
        verbose_name_plural = _('page change history messages')

    def __str__(self):
        return f'{self.page} – {self.created_at}'  # noqa: RUF001
