from __future__ import annotations

import uuid
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, ClassVar, Self, cast

import reversion
from django.conf import settings
from django.contrib.contenttypes.fields import GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import translation
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _, override
from modelcluster.fields import ParentalKey
from modelcluster.models import ClusterableModel
from modeltrans.fields import TranslationField
from modeltrans.manager import MultilingualQuerySet
from modeltrans.translator import get_i18n_field
from modeltrans.utils import get_available_languages
from wagtail.models import Collection, Page

from wagtail_color_panel.fields import ColorField

from kausal_common.i18n.helpers import get_supported_languages
from kausal_common.models.language import ModelWithPrimaryLanguage
from kausal_common.models.types import manager_from_mlqs

from aplans.utils import (
    IdentifierField,
    InstancesEditableByMixin,
    ModelWithAdminHelpText,
    OrderedModel,
    PlanRelatedModelWithRevision,
    ReferenceIndexedModelMixin,
    generate_identifier,
)

from content.terms import admin_term_gettext_lazy

from ..attributes import AttributeType
from .attributes import AttributeType as AttributeTypeModel, ModelWithAttributes, build_attribute_panels

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from django.db.models import QuerySet
    from django.db.models.manager import Manager
    from wagtail.query import PageQuerySet

    from kausal_common.models.types import FK, MLMM, RevMany, RevManyQS, RevManyToManyQS
    from kausal_common.users import UserOrAnon

    from actions.category_permissions import CategoryPermissionPolicy
    from actions.models.plan import Plan
    from admin_site.models import BaseChangeLogMessage
    from admin_site.permissions import PlanAdminOnlyPermissionPolicy, SuperuserOnlyPermissionPolicy
    from indicators.models import Indicator
    from pages.models import CategoryPage, CategoryTypePage, CategoryTypePageLevelLayout

    from .action import Action, ActionCategoryThrough, ActionQuerySet
    from .attributes import AttributeTypeQuerySet


# When set, `Category.save` and `CategoryType.save` skip the `synchronize_pages()` side effect
# even if the caller doesn't pass `skip_page_synchronization=True`. This is used by plan copying
# to prevent Wagtail's `save_revision` (which internally calls `self.save(update_fields=[...])`
# with no way to forward custom kwargs) from minting duplicate page trees.
skip_page_synchronization_ctx: ContextVar[bool] = ContextVar('skip_page_synchronization_ctx', default=False)


class CategoryTypeBase(ModelWithAdminHelpText):
    class SelectWidget(models.TextChoices):
        SINGLE = 'single', _('Single')
        MULTIPLE = 'multiple', _('Multiple')

    name = models.CharField(max_length=50, verbose_name=_('name'))
    identifier = IdentifierField()
    hide_category_identifiers = models.BooleanField(
        default=False,
        verbose_name=_('hide category identifiers'),
        help_text=_('Set if the categories do not have meaningful identifiers'),
    )
    lead_paragraph = models.TextField(verbose_name=_('lead paragraph'), null=True, blank=True)
    usable_for_actions = models.BooleanField(
        default=False,
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        verbose_name=admin_term_gettext_lazy('usable for categorization ([[action:pl]])'),
    )
    usable_for_indicators = models.BooleanField(
        default=False,
        verbose_name=_('usable for indicator categorization'),
    )
    editable_for_actions = models.BooleanField(
        default=False,
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        verbose_name=admin_term_gettext_lazy('editable for [[action:pl]]'),
    )
    editable_for_indicators = models.BooleanField(
        default=False,
        verbose_name=_('editable for indicators'),
    )
    select_widget = models.CharField(
        max_length=30,
        choices=SelectWidget.choices,
        default=SelectWidget.SINGLE,
        verbose_name=_('single or multiple selection'),
        help_text=(
            format_lazy(
                _(
                    'Choose "{choice_multiple}" only if more than one category can be selected at a time, '
                    'otherwise choose "{choice_single}" which is the default.'
                ),
                choice_multiple=SelectWidget.MULTIPLE.label,
                choice_single=SelectWidget.SINGLE.label,
            )
        ),
    )

    public_fields: ClassVar = [
        'name',
        'identifier',
        'lead_paragraph',
        'help_text',
        'hide_category_identifiers',
        'usable_for_indicators',
        'usable_for_actions',
        'editable_for_actions',
        'editable_for_indicators',
    ]

    class Meta:
        abstract = True


@reversion.register()
class CommonCategoryType(CategoryTypeBase, ModelWithPrimaryLanguage):
    has_collection = models.BooleanField(
        default=False,
        verbose_name=_('has a collection'),
        help_text=_('Set if this category type should have its own collection for images'),
    )
    # collection for photos and icons
    collection = models.OneToOneField(
        Collection,
        null=True,
        on_delete=models.PROTECT,
        editable=False,
        related_name='common_category_type',
    )

    primary_language = models.CharField(
        max_length=20,
        choices=get_supported_languages(),
        default='en',
        verbose_name=_('primary language'),
    )
    i18n = TranslationField(
        fields=('name', 'lead_paragraph', 'help_text', 'admin_help_text'),
        default_language_field='primary_language_lowercase',
    )

    # type annotations

    objects: ClassVar[MLMM[Self, MultilingualQuerySet[Self]]] = manager_from_mlqs(MultilingualQuerySet[Self])

    plans: RevMany[Plan]
    categories: RevMany[CommonCategory]

    public_fields: ClassVar = CategoryTypeBase.public_fields + [
        'categories',
    ]

    class Meta:
        unique_together = (('identifier',),)
        verbose_name = _('common category type')
        verbose_name_plural = _('common category types')
        ordering = ('identifier',)

    @classmethod
    def permission_policy(cls) -> SuperuserOnlyPermissionPolicy:
        from admin_site.permissions import SuperuserOnlyPermissionPolicy

        return SuperuserOnlyPermissionPolicy(cls)

    def __str__(self):
        return f'{self.name}: {self.identifier}'

    def save(self, *args, **kwargs):
        ret = super().save(*args, **kwargs)
        if self.has_collection and self.collection is None:
            with transaction.atomic():
                ct_coll = Collection.objects.filter(name=settings.COMMON_CATEGORIES_COLLECTION).first()
                if ct_coll is None:
                    first_root = Collection.get_first_root_node()
                    if first_root is None:
                        raise ValueError('Collection tree not properly initialized with root.')
                    ct_coll = first_root.add_child(name=settings.COMMON_CATEGORIES_COLLECTION)
                obj = ct_coll.add_child(name=self.name)
                self.collection = obj
                self.save(update_fields=['collection'])
        return ret

    def instantiate_for_plan(self, plan: Plan) -> CategoryType:
        """Create category type corresponding to this one and link it to the given plan."""
        if plan.category_types.filter(common=self).exists():
            raise Exception(f"Instantiation of common category type '{self}' for plan '{plan}' exists already")
        translated_fields = cast('TranslationField', get_i18n_field(CategoryType)).fields
        other_languages = [lang.replace('-', '_') for lang in get_available_languages() if lang != plan.primary_language]
        # Inherit fields from CategoryTypeBase, but instead of `name` we want `name_<lang>`, where `<lang>` is the
        # primary language of the the active plan, and the same for other translated fields.
        # TODO: Something like this should be put in modeltrans to implement changing the per-instance default
        # language.
        # TODO: Duplicated in CommonCategory.instantiate_for_category_type()
        # Temporarily override language so that the `_i18n` suffix field falls back to the original field
        with translation.override(plan.primary_language):
            translated_values = {field: getattr(self, f'{field}_i18n') for field in translated_fields}
        for field in translated_fields:
            for lang in other_languages:
                value = getattr(self, f'{field}_{lang}')
                if value:
                    translated_values[f'{field}_{lang}'] = value
        inherited_fields = [f.name for f in CategoryTypeBase._meta.fields if f.name not in translated_fields]
        inherited_values = {field: getattr(self, field) for field in inherited_fields}
        return plan.category_types.create(common=self, **inherited_values, **translated_values)


@reversion.register()
class CategoryType(
    InstancesEditableByMixin,
    ReferenceIndexedModelMixin,
    CategoryTypeBase,
    ClusterableModel,
    PlanRelatedModelWithRevision,
):
    """
    Type of the categories.

    Is used to group categories together. One action plan can have several
    category types.
    """

    plan: FK[Plan] = models.ForeignKey(
        'actions.Plan',
        on_delete=models.CASCADE,
        related_name='category_types',
    )
    plan_id: int
    common = models.ForeignKey(
        CommonCategoryType,
        blank=True,
        null=True,
        on_delete=models.PROTECT,
        verbose_name=_('common category type'),
        related_name='category_type_instances',
    )
    synchronize_with_pages = models.BooleanField(
        default=False,
        verbose_name=_('synchronize with pages'),
        help_text=_('Set if categories of this type should be synchronized with pages'),
    )
    i18n = TranslationField(
        fields=('name', 'lead_paragraph', 'help_text', 'admin_help_text'),
        default_language_field='plan__primary_language_lowercase',
    )

    attribute_types: RevManyQS[AttributeTypeModel, AttributeTypeQuerySet] = GenericRelation(  # type: ignore[assignment]  # pyright: ignore[reportAssignmentType]
        to='actions.AttributeType',
        related_query_name='category_type',
        content_type_field='scope_content_type',
        object_id_field='scope_id',
    )

    categories: RevMany[Category]
    levels: RevMany[CategoryLevel]
    category_type_pages: RevManyQS[CategoryTypePage, PageQuerySet]

    id: int
    name_i18n: str

    public_fields: ClassVar = [
        *CategoryTypeBase.public_fields,
        'id',
        'plan',
        'common',
        'levels',
        'categories',
        'hide_category_identifiers',
    ]

    class Meta:
        unique_together = (('plan', 'identifier'),)
        ordering = ('plan', 'name')
        verbose_name = _('category type')
        verbose_name_plural = _('category types')

    @classmethod
    def permission_policy(cls) -> PlanAdminOnlyPermissionPolicy:
        from admin_site.permissions import PlanAdminOnlyPermissionPolicy

        return PlanAdminOnlyPermissionPolicy(cls)

    def __str__(self):
        return '%s (%s:%s)' % (self.name, self.plan.identifier, self.identifier)

    @transaction.atomic
    def save(self, *args, skip_page_synchronization=False, **kwargs):
        super().save(*args, **kwargs)
        skip = skip_page_synchronization or skip_page_synchronization_ctx.get()
        if self.synchronize_with_pages and not skip:
            self.synchronize_pages()

    def clean(self):
        super().clean()
        if self.instance_editability_is_action_specific:
            raise ValidationError({'instances_editable_by': _('This value is not allowed for category types')})

    def synchronize_pages(self):
        from pages.models import CategoryTypePage

        for root_page in self.plan.root_page.get_translations(inclusive=True):
            with override(root_page.locale.language_code):
                try:
                    ct_pages = self.category_type_pages.all()  # pages for this category type in any language
                    ct_page = cast('CategoryTypePage', root_page.get_descendants().type(CategoryTypePage).get(id__in=ct_pages))
                except Page.DoesNotExist:
                    ct_page = CategoryTypePage(
                        category_type=self,
                        title=self.name_i18n,
                        show_in_menus=True,
                        show_in_footer=True,
                    )
                    root_page.add_child(instance=ct_page)
            for category in self.categories.filter(parent__isnull=True):
                category.synchronize_pages(ct_page)

    def _expand_category_paths(self) -> Iterable[Sequence[Category]]:
        qs = self.categories.all()
        category_paths: list[list[Category]] = []
        categories_by_id: dict[int, Category] = {c.pk: c for c in qs}
        for category in qs:
            path: list[Category] = []
            c: Category | None = category
            while c is not None:
                path.append(c)
                parent_id = c.parent_id
                c = None
                if parent_id is not None:
                    c = categories_by_id[parent_id]
            path.reverse()
            category_paths.append(path)
        return category_paths

    def categories_projected_by_level(self) -> dict[int, dict[int, Category]]:
        """
        Return a dict which can be used to map a category to its parent from any desired CategoryLevel in the category hierarchy.

        For example, in a two-level hierarchy, for the root level,
        all of the leaf level categories get mapped to their parents
        in the root level.
        """
        category_paths = self._expand_category_paths()
        pks_by_level = {}

        for idx, level in enumerate(self.levels.all()):
            categories_for_this_level = dict()
            for path in category_paths:
                try:
                    target_category = path[idx]
                    for category in path[idx:]:
                        categories_for_this_level[category.pk] = target_category
                except IndexError:
                    pass
            pks_by_level[level.pk] = categories_for_this_level
        return pks_by_level


@reversion.register()
class CategoryLevel(OrderedModel):
    """
    Hierarchy level within a CategoryType.

    Root level has order=0, first child level order=1 and so on.
    """

    type: ParentalKey[CategoryType] = ParentalKey(
        CategoryType,
        on_delete=models.CASCADE,
        related_name='levels',
        verbose_name=_('type'),
    )
    type_id: int
    name = models.CharField(max_length=100, verbose_name=_('name'))
    name_plural = models.CharField(max_length=100, verbose_name=_('plural name'), null=True, blank=True)

    i18n = TranslationField(
        fields=('name', 'name_plural'),
        default_language_field='type__plan__primary_language_lowercase',
    )

    public_fields: ClassVar = [
        'id',
        'name',
        'name_plural',
        'order',
        'type',
    ]

    # type annotations
    level_layouts: RevMany[CategoryTypePageLevelLayout]

    class Meta:
        unique_together = (('type', 'order'),)
        verbose_name = _('category level')
        verbose_name_plural = _('category levels')
        ordering = ('type', 'order')

    def __str__(self):
        return self.name

    def filter_siblings(self, qs):
        # Used by OrderedModel to make sure order starts at 0 for each category type
        return qs.filter(type=self.type)


class CategoryBase(OrderedModel):
    uuid = models.UUIDField[str | uuid.UUID, uuid.UUID](default=uuid.uuid4, editable=False, unique=True)
    identifier = IdentifierField(max_length=70)
    name = models.CharField(max_length=200, verbose_name=_('name'))
    lead_paragraph = models.TextField(
        max_length=300,
        blank=True,
        verbose_name=_('lead paragraph'),
    )
    image = models.ForeignKey(
        'images.AplansImage',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
    )
    color = ColorField(
        max_length=50,
        blank=True,
        default='',
        verbose_name=_('theme color'),
        help_text=_('Set if the category has a theme color'),
    )
    kausal_paths_node_uuid = models.CharField(
        max_length=200,
        blank=True,
        null=False,
        default='',
        verbose_name=_('Kausal Paths node UUID'),
        help_text=_('Kausal Paths node to link this category to'),
    )
    help_text = models.TextField(verbose_name=_('help text'), blank=True)

    public_fields: ClassVar = [
        'id',
        'uuid',
        'identifier',
        'name',
        'lead_paragraph',
        'image',
        'color',
        'help_text',
        'order',
        'kausal_paths_node_uuid',
    ]

    class Meta:
        abstract = True


@reversion.register()
class CommonCategory(CategoryBase, ClusterableModel):
    type = models.ForeignKey(
        CommonCategoryType,
        on_delete=models.CASCADE,
        related_name='categories',
        verbose_name=_('type'),
    )

    category_instances: RevMany[Category]

    i18n = TranslationField(
        fields=('name', 'lead_paragraph', 'help_text'),
        default_language_field='type__primary_language_lowercase',
    )

    public_fields: ClassVar = CategoryBase.public_fields + [
        'type',
        'category_instances',
    ]

    icons: RevMany[CommonCategoryIcon]

    class Meta:
        unique_together = (('type', 'identifier'),)
        ordering = ('type', 'order')
        verbose_name = _('common category')
        verbose_name_plural = _('common categories')

    def __str__(self):
        return '[%s] %s' % (self.identifier, self.name)

    def filter_siblings(self, qs: models.QuerySet[Self, Self]) -> models.QuerySet[Self, Self]:
        return qs.filter(type=self.type)

    def instantiate_for_category_type(self, category_type):
        """Create category corresponding to this one and set its type to the given one."""
        if category_type.categories.filter(common=self).exists():
            raise Exception(f"Instantiation of common category '{self}' for category type '{category_type}' exists already")
        i18n_field = get_i18n_field(Category)
        assert i18n_field is not None
        translated_fields = list(i18n_field.fields)
        other_languages = [
            lang.replace('-', '_') for lang in get_available_languages() if lang != category_type.plan.primary_language
        ]
        # Inherit fields from CategoryBase, but instead of `name` we want `name_<lang>`, where `<lang>` is the primary
        # language of the the active plan, and the same for other translated fields.
        # TODO: Duplicated in CommonCategoryType.instantiate_for_plan()
        # Temporarily override language so that the `_i18n` suffix field falls back to the original field
        with translation.override(category_type.plan.primary_language):
            translated_values = {field: getattr(self, f'{field}_i18n') for field in translated_fields}
        for field in translated_fields:
            for lang in other_languages:
                value = getattr(self, f'{field}_{lang}')
                if value:
                    translated_values[f'{field}_{lang}'] = value

        inherited_fields = [f.name for f in CategoryBase._meta.fields if f.name not in [*translated_fields, 'uuid']]
        inherited_values = {field: getattr(self, field) for field in inherited_fields}
        return category_type.categories.create(common=self, **inherited_values, **translated_values)

    def get_icon(self, language: str | None = None) -> CommonCategoryIcon | None:
        """Get CommonCategoryIcon in the given language, falling back to an icon without a language."""
        return _choose_icon(self.icons.all(), language)


@reversion.register(follow=ModelWithAttributes.REVERSION_FOLLOW)
class Category(ModelWithAttributes, CategoryBase, ClusterableModel, PlanRelatedModelWithRevision):
    """A category for actions and indicators."""

    type: FK[CategoryType] = models.ForeignKey(
        CategoryType,
        on_delete=models.CASCADE,
        related_name='categories',
        verbose_name=_('type'),
    )
    type_id: int
    common: FK[CommonCategory | None] = models.ForeignKey(
        CommonCategory,
        on_delete=models.PROTECT,
        related_name='category_instances',
        null=True,
        blank=True,
        verbose_name=_('common category'),
    )
    external_identifier = models.CharField[str | None, str | None](max_length=50, blank=True, null=True, editable=False)
    parent: FK[Category | None] = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='children',
        verbose_name=_('parent category'),
    )

    i18n = TranslationField(
        fields=('name', 'lead_paragraph', 'help_text'),
        default_language_field='type__plan__primary_language_lowercase',
    )

    # type annotations
    actions: RevManyToManyQS[Action, ActionCategoryThrough, ActionQuerySet]
    indicators: RevMany[Indicator]
    category_pages: RevMany[CategoryPage]
    indicator_relationships: RevMany[IndicatorCategoryRelationship]
    parent_id: int | None
    children: RevMany[Self]
    icons: RevMany[CategoryIcon]
    name_i18n: str
    id: int

    objects: ClassVar[Manager[Category]]

    public_fields: ClassVar[list[str]] = CategoryBase.public_fields + [
        'type',
        'common',
        'external_identifier',
        'parent',
        'children',
        'category_pages',
        'indicators',
    ]

    class Meta:
        unique_together = (('type', 'identifier'), ('type', 'external_identifier'))
        verbose_name = _('category')
        verbose_name_plural = _('categories')
        ordering = ('type', 'order')

    @classmethod
    def permission_policy(cls) -> CategoryPermissionPolicy:
        from actions.category_permissions import CategoryPermissionPolicy

        return CategoryPermissionPolicy(cls)

    def clean(self):
        if self.parent_id is not None:
            assert self.parent is not None
            seen_categories = {self.id}
            obj: Category | None = self.parent
            while obj is not None:
                if obj.id in seen_categories:
                    raise ValidationError({'parent': _('Parent forms a loop. Leave empty if top-level category.')})
                seen_categories.add(obj.id)
                obj = obj.parent

            if self.parent.type != self.type:
                raise ValidationError({'parent': _('Parent must be of same type')})

    def get_plans(self):
        return [self.type.plan]

    @classmethod
    def filter_by_plan(cls, plan: Plan, qs: QuerySet[Self]) -> QuerySet[Self]:
        return qs.filter(type__plan=plan)

    def filter_siblings(self, qs: QuerySet[Self]) -> QuerySet[Self]:
        return qs.filter(type=self.type)

    def set_plan(self, plan):  # pyright: ignore[reportUnusedParameter]
        # The right plan should be set through CategoryType relation, so
        # we do nothing here.
        pass

    def get_public_change_log_message(self) -> BaseChangeLogMessage | None:
        from actions.models import CategoryChangeLogMessage

        return CategoryChangeLogMessage.objects.filter(category=self).order_by('-created_at').first()

    def generate_identifier(self):
        self.identifier = generate_identifier(self.type.categories.all(), 'c', 'identifier')

    def synchronize_pages(self, parent: CategoryTypePage | CategoryPage):
        """Create page for this category, then for all its children."""
        page = self.synchronize_page(parent)
        for child in self.children.all():
            child.synchronize_pages(page)

    def synchronize_page(self, parent: CategoryTypePage | CategoryPage):
        # If the page already exists, its existing parent page might be different from `parent` because the category may
        # have moved in the hierarchy
        from pages.models import CategoryPage

        is_root = self.parent is None
        with override(parent.locale.language_code):
            try:
                page = self.category_pages.get(locale=parent.locale)
            except CategoryPage.DoesNotExist:
                body: list[tuple[str, dict[str, Any]]] = [('action_list', {'category_filter': self})]
                if self.children.exists():
                    # TODO: Make heading customizable
                    category_list_block = ('category_list', {'heading': _('Subcategories'), 'style': 'cards'})
                    body.insert(0, category_list_block)
                page = CategoryPage(
                    category=self,
                    title=self.name_i18n,
                    show_in_menus=is_root,
                    show_in_footer=is_root,
                    body=body,
                )
                parent.add_child(instance=page)
            else:
                current_parent = page.get_parent()
                update_page_parent = current_parent is None or current_parent.specific != parent.specific
                prev_cat = Category.objects.filter(type=self.type, parent=self.parent, order__lt=self.order).last()
                if prev_cat is None:
                    prev_cat_page = None
                    update_page_sibling = page.get_prev_sibling() is not None
                else:
                    prev_cat_page = prev_cat.category_pages.filter(locale=parent.locale).first()
                    prev_sibling = page.get_prev_sibling()
                    if prev_sibling is not None:
                        prev_sibling = prev_sibling.specific
                    update_page_sibling = prev_sibling != prev_cat_page
                if update_page_parent or update_page_sibling:
                    if prev_cat_page:
                        page.move(prev_cat_page, 'right')
                    else:
                        page.move(parent, 'first-child')
                    # page.get_parent() (or sibling data) is now stale, but page.refresh_from_db() won't cut it with
                    # treebeard
                    refreshed_page: CategoryPage | CategoryTypePage = Page.objects.get(pk=page.pk).specific  # pyright: ignore
                    page = refreshed_page

                is_changed = (
                    page.title != self.name_i18n
                    or page.draft_title != self.name_i18n
                    or page.show_in_menus != is_root
                    or page.show_in_footer != is_root
                )
                if is_changed:
                    page.title = self.name_i18n
                    page.draft_title = self.name_i18n
                    page.show_in_menus = is_root
                    page.show_in_footer = is_root
                    page.save()

        return page

    @transaction.atomic()
    def save(self, *args, skip_page_synchronization=False, **kwargs):
        super().save(*args, **kwargs)
        skip = skip_page_synchronization or skip_page_synchronization_ctx.get()
        if self.type.synchronize_with_pages and not skip:
            # We need to synchronize multiple page trees if there are multiple languages
            if self.parent:
                parent_pages = self.parent.category_pages.all()
            else:
                parent_pages = self.type.category_type_pages.all()
            for parent_page in parent_pages:
                self.synchronize_page(parent_page)

    def __str__(self):
        if self.identifier and self.type and not self.type.hide_category_identifiers:
            return '%s %s' % (self.identifier, self.name)
        return self.name

    def get_icon(self, language: str | None = None) -> CategoryIcon | CommonCategoryIcon | None:
        """
        Get CategoryIcon in the given language, falling back to no language and the common category's icon.

        If self has an icon (no matter the language, if any), does not fall back to the common category's icon.
        Otherwise falls back to the common category's icon in the requested language and finally to the common
        category's icon without a language.
        """
        icons = list(self.icons.all())
        if icons:
            return _choose_icon(icons, language)
        if self.common:
            return self.common.get_icon(language)
        return None

    def _get_attribute_types_in_scope(self) -> models.QuerySet[AttributeTypeModel]:
        """Get the attribute types scoped to this category's own category type."""
        return AttributeTypeModel.objects.filter(
            object_content_type=ContentType.objects.get_for_model(Category),
            scope_content_type=ContentType.objects.get_for_model(self.type),
            scope_id=self.type.pk,
        )

    def get_editable_attribute_types(self, user: UserOrAnon) -> list[AttributeType[Any]]:
        attribute_types = (
            at for at in self._get_attribute_types_in_scope() if at.is_instance_editable_by(user, self.type.plan, None)
        )
        # Convert to wrapper objects
        return [AttributeType.from_model_instance(at) for at in attribute_types]

    def get_visible_attribute_types(self, user: UserOrAnon) -> list[AttributeType[Any]]:
        attribute_types = (
            at for at in self._get_attribute_types_in_scope() if at.is_instance_visible_for(user, self.type.plan, None)
        )
        # Convert to wrapper objects
        return [AttributeType.from_model_instance(at) for at in attribute_types]

    def get_attribute_panels(self, user):
        return build_attribute_panels(self, user)

    def get_siblings(self, force_refresh: bool = False):  # pyright: ignore[reportUnusedParameter]
        return Category.objects.filter(type=self.type, parent=self.parent)

    def get_prev_sibling(self):
        # TODO: Refactor duplicated code in Action
        previous_sibling = None
        for sibling in self.get_siblings():
            if sibling.id == self.id:
                return previous_sibling
            previous_sibling = sibling
        raise AssertionError()  # should have returned above at some point

    def get_level(self) -> CategoryLevel | None:
        level = 0
        c = self
        while c.parent is not None:
            level += 1
            if level > 50:
                raise Exception('Maximum category hierarchy depth exceeded')
            c = c.parent
        levels = list(self.type.levels.all())
        if len(levels) <= level:
            return None
        return levels[level]

    @classmethod
    def get_attribute_types_for_plan(
        cls, plan: Plan, only_in_reporting_tab=False, unless_in_reporting_tab=False
    ) -> list[AttributeType[Any]]:
        category_ct = ContentType.objects.get_for_model(cls)
        category_type_content_type = ContentType.objects.get_for_model(CategoryType)
        category_types = plan.category_types.values_list('pk', flat=True)
        at_qs: models.QuerySet[AttributeTypeModel] = AttributeTypeModel.objects.filter(
            object_content_type=category_ct,
            scope_content_type=category_type_content_type,
            scope_id__in=category_types,
        )
        if only_in_reporting_tab:
            at_qs = at_qs.filter(show_in_reporting_tab=True)
        if unless_in_reporting_tab:
            at_qs = at_qs.filter(show_in_reporting_tab=False)
        # Convert to wrapper objects
        return [AttributeType.from_model_instance(at) for at in at_qs]


def _choose_icon[I: Icon](icons: Iterable[I], language: str | None) -> I | None:
    """
    Choose the icon in `language`, falling back to the icon without a language.

    The icons are filtered in Python so that prefetched icons can be used. The language is matched
    case-insensitively: icons store the language code as it appears in settings.LANGUAGES, which spells
    regions in upper case (es-US, sv-FI), while callers pass `get_language()`, which Django lower-cases.
    """
    wanted = language.lower() if language else None
    fallback = None
    for icon in icons:
        if icon.language is None:
            fallback = icon
        elif wanted is not None and icon.language.lower() == wanted:
            return icon
    return fallback


class Icon(models.Model):
    image = models.ForeignKey('images.AplansImage', on_delete=models.CASCADE, related_name='+')
    language = models.CharField(max_length=20, choices=get_supported_languages(), null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class CommonCategoryIcon(Icon):
    common_category = ParentalKey(
        CommonCategory,
        on_delete=models.CASCADE,
        related_name='icons',
        verbose_name=_('common category'),
    )

    class Meta:
        unique_together = (('common_category', 'language'),)

    def __str__(self):
        return '%s [%s]' % (self.common_category, self.language)


class CategoryIcon(Icon):
    category = ParentalKey(Category, on_delete=models.CASCADE, related_name='icons', verbose_name=_('category'))

    class Meta:
        unique_together = (('category', 'language'),)

    def __str__(self):
        return '%s [%s]' % (self.category, self.language)


class IndicatorCategoryRelationshipType(models.TextChoices):
    MAIN_GOAL = 'main_goal', _('Main goal')
    SECONDARY_GOAL = 'secondary_goal', _('Secondary goal')


class IndicatorCategoryRelationship(models.Model):
    indicator: FK[Indicator] = models.ForeignKey(
        'indicators.Indicator', on_delete=models.CASCADE, related_name='category_relationships'
    )
    category: ParentalKey[Category, Category] = ParentalKey(
        Category, on_delete=models.CASCADE, related_name='indicator_relationships'
    )
    type = models.CharField(max_length=50, choices=IndicatorCategoryRelationshipType.choices)

    class Meta:
        unique_together = ('indicator', 'category')
        verbose_name = _('indicator category relationship')
        verbose_name_plural = _('indicator category relationships')

    def __str__(self) -> str:
        return f'{self.indicator}: {self.category} {self.type}'
