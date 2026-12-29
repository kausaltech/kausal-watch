from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.db.models.base import Model
from django.utils.translation import gettext_lazy as _
from wagtail import hooks
from wagtail.search.backends import get_search_backend

from generic_chooser.views import ModelChooserMixin, ModelChooserViewSet
from generic_chooser.widgets import AdminChooser, LinkedFieldMixin

from kausal_common.datasets.models import DatasetSchema
from kausal_common.users import user_or_bust

from admin_site.scoped_choosers import ChosenFromOfferedObjectsMixin
from content.terms import admin_term_gettext_lazy

from .models.action import Action
from .models.attributes import AttributeType
from .models.category import Category, CategoryLevel, CategoryType
from .models.plan import Plan

if TYPE_CHECKING:
    from django.http import HttpRequest

    from aplans.types import WatchAdminRequest


class WatchModelChooserBase[M: Model](ChosenFromOfferedObjectsMixin[M], ModelChooserMixin[M]):
    def get_object_list(self, search_term=None, **kwargs):
        objs = self.get_unfiltered_object_list()

        if search_term:
            search_backend = get_search_backend()
            objs = search_backend.autocomplete(search_term, objs)

        return objs


class CategoryChooserMixin(WatchModelChooserBase[Category]):
    request: HttpRequest

    def get_unfiltered_object_list(self):
        user = user_or_bust(self.request.user)
        plan = user.get_active_admin_plan()
        objects = Category.objects.filter(type__plan=plan).distinct()
        return objects


class CategoryChooserViewSet(ModelChooserViewSet[Category]):
    chooser_mixin_class = CategoryChooserMixin

    icon = 'kausal-category'
    model = Category
    page_title = _('Choose a category')
    per_page = 30
    fields = ['identifier', 'name']


class CategoryChooser(AdminChooser):
    choose_one_text = _('Choose a category')
    choose_another_text = _('Choose another category')
    model = Category
    choose_modal_url_name = 'category_chooser:choose'


@hooks.register('register_admin_viewset')
def register_category_chooser_viewset():
    return CategoryChooserViewSet('category_chooser', url_prefix='category-chooser')


class CategoryTypeChooserMixin(WatchModelChooserBase[CategoryType]):
    request: HttpRequest

    def get_unfiltered_object_list(self):
        user = user_or_bust(self.request.user)
        plan = user.get_active_admin_plan()
        return CategoryType.objects.filter(plan=plan)

    def user_can_create(self, user):
        # Don't let users create category types in the chooser
        return False


class CategoryTypeChooserViewSet(ModelChooserViewSet[CategoryType]):
    chooser_mixin_class = CategoryTypeChooserMixin

    icon = 'kausal-category'
    model = CategoryType
    page_title = _('Choose a category type')
    per_page = 30
    fields = ['identifier', 'name']


class CategoryTypeChooser(AdminChooser):
    choose_one_text = _('Choose a category type')
    choose_another_text = _('Choose another category type')
    model = CategoryType
    choose_modal_url_name = 'category_type_chooser:choose'


@hooks.register('register_admin_viewset')
def register_category_type_chooser_viewset():
    return CategoryTypeChooserViewSet('category_type_chooser', url_prefix='category-type-chooser')


class CategoryLevelChooserMixin(ChosenFromOfferedObjectsMixin[CategoryLevel], ModelChooserMixin[CategoryLevel]):
    request: HttpRequest

    def get_unfiltered_object_list(self):
        user = user_or_bust(self.request.user)
        plan = user.get_active_admin_plan()
        objects = CategoryLevel.objects.filter(type__plan=plan)

        type_str = self.request.GET.get('type')
        if type_str:
            objects = objects.filter(type=int(type_str))
        return objects

    def user_can_create(self, user):
        return False


class CategoryLevelChooserViewSet(ModelChooserViewSet[CategoryLevel]):
    chooser_mixin_class = CategoryLevelChooserMixin

    icon = 'kausal-category'
    model = CategoryLevel
    page_title = _('Choose a category level')
    fields = ['order', 'name']


class CategoryLevelChooser(LinkedFieldMixin, AdminChooser):
    chooser_mixin_class = CategoryLevelChooserMixin
    model = CategoryLevel
    choose_modal_url_name = 'category_level_chooser:choose'


@hooks.register('register_admin_viewset')
def register_category_level_chooser_viewset():
    return CategoryLevelChooserViewSet('category_level_chooser', url_prefix='category-level-chooser')


class ActionChooserMixin(WatchModelChooserBase[Action]):
    request: HttpRequest

    def get_unfiltered_object_list(self):
        user = user_or_bust(self.request.user)
        plan = user.get_active_admin_plan()
        related_plans = plan.get_all_related_plans(inclusive=True)
        objects = Action.objects.filter(plan__in=related_plans)
        return objects

    def get_row_data(self, item):
        return {
            'choose_url': self.get_chosen_url(item),
            'name': self.get_object_string(item),
            'plan': item.plan,
        }

    def get_results_template(self):
        return 'actions/chooser_results.html'

    def user_can_create(self, user):
        # Don't let users create actions in the chooser
        return False


class ActionChooserViewSet(ModelChooserViewSet[Action]):
    chooser_mixin_class = ActionChooserMixin

    icon = 'kausal-action'
    model = Action
    # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
    page_title = admin_term_gettext_lazy('Choose [[action]]')
    per_page = 30
    fields = ['identifier', 'name']


class ActionChooser(AdminChooser):
    # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
    choose_one_text = admin_term_gettext_lazy('Choose [[action]]')
    # Translators: no word for "action" on purpose, as plans use their own word.
    choose_another_text = _('Change selection')
    model = Action
    choose_modal_url_name = 'action_chooser:choose'


@hooks.register('register_admin_viewset')
def register_action_chooser_viewset():
    return ActionChooserViewSet('action_chooser', url_prefix='action-chooser')


class PlanChooserMixin(WatchModelChooserBase[Plan]):
    request: WatchAdminRequest

    def get_unfiltered_object_list(self):
        plan = self.request.get_active_admin_plan()
        # Filter by primary keys rather than OR-ing in `plan.related_plans.all()`. The latter is a
        # self-referential M2M, so the combined queryset's WHERE clause references the auto-created
        # through-table column `from_plan_id`. When this queryset is passed to the search backend's
        # `autocomplete()`, the compiler would then demand an `index.FilterField('from_plan_id')` on
        # Plan -- but that column is not a field/attribute on Plan, so indexing it crashes the search
        # index build (WATCH-BACKEND-5WQ). Filtering by pk keeps the filter on the real `id` field.
        related_pks = list(plan.related_plans.values_list('pk', flat=True))
        related_pks.append(plan.pk)
        return Plan.objects.filter(pk__in=related_pks)

    def get_row_data(self, item):
        return {
            'choose_url': self.get_chosen_url(item),
            'name': self.get_object_string(item),
        }

    def get_results_template(self):
        return 'actions/chooser_results.html'

    def user_can_create(self, user):
        # Don't let users create plans in the chooser
        return False


class PlanChooserViewSet(ModelChooserViewSet[Plan]):
    chooser_mixin_class = PlanChooserMixin

    icon = 'kausal-plan'
    model = Plan
    page_title = _('Choose a plan')
    per_page = 30
    fields = ['identifier', 'name']


class PlanChooser(AdminChooser):
    choose_one_text = _('Choose a plan')
    choose_another_text = _('Choose another plan')
    model = Plan
    choose_modal_url_name = 'plan_chooser:choose'


@hooks.register('register_admin_viewset')
def register_plan_chooser_viewset():
    return PlanChooserViewSet('plan_chooser', url_prefix='plan-chooser')


class AttributeTypeChooserMixin(WatchModelChooserBase[AttributeType]):
    request: HttpRequest

    def get_unfiltered_object_list(self):
        scope = self.request.GET.get('scope', None)
        user = user_or_bust(self.request.user)
        plan = user.get_active_admin_plan()
        cat_qs = AttributeType.objects.get_queryset().for_categories(plan)
        act_qs = AttributeType.objects.get_queryset().for_actions(plan)
        if scope:
            if scope == 'category':
                qs = cat_qs
            elif scope == 'action':
                qs = act_qs
            else:
                raise Exception('Unknown scope')
        else:
            qs = cat_qs | act_qs
        return qs.order_by('name')

    def user_can_create(self, user):
        return False


class AttributeTypeChooserViewSet(ModelChooserViewSet[AttributeType]):
    chooser_mixin_class = AttributeTypeChooserMixin

    icon = 'kausal-attribute'
    model = AttributeType
    page_title = _('Choose a field')
    per_page = 30
    fields = ['name']


class AttributeTypeChooser(AdminChooser):
    choose_one_text = _('Choose a field')
    choose_another_text = _('Choose another field')
    model = AttributeType
    choose_modal_url_name = 'attribute_type_chooser:choose'
    scope: Literal['action', 'category'] | None

    def __init__(self, /, scope: Literal['action', 'category'] | None = None, **kwargs):
        self.scope = scope
        super().__init__(**kwargs)

    def get_choose_modal_url(self):
        ret = super().get_choose_modal_url()
        assert ret is not None
        if self.scope is not None:
            ret += '?scope=%s' % self.scope
        return ret


@hooks.register('register_admin_viewset')
def register_attribute_type_chooser_viewset():
    return AttributeTypeChooserViewSet('attribute_type_chooser', url_prefix='attribute-type-chooser')


class DatasetSchemaChooserMixin(WatchModelChooserBase[DatasetSchema]):
    request: HttpRequest

    def get_unfiltered_object_list(self):
        user = user_or_bust(self.request.user)
        plan = user.get_active_admin_plan()
        scope = self.request.GET.get('scope')

        if scope == 'plan':
            content_type = ContentType.objects.get_for_model(Plan)
            return DatasetSchema.objects.filter(
                scopes__scope_content_type=content_type,
                scopes__scope_id=plan.id,
            ).distinct()
        if scope == 'categorytype':
            content_type = ContentType.objects.get_for_model(CategoryType)
            return DatasetSchema.objects.filter(
                scopes__scope_content_type=content_type,
                scopes__scope_id__in=plan.category_types.values_list('id', flat=True),
            ).distinct()
        return DatasetSchema.objects.none()

    def get_chosen_queryset(self):
        user = user_or_bust(self.request.user)
        plan = user.get_active_admin_plan()
        plan_scope = Q(scopes__scope_content_type=ContentType.objects.get_for_model(Plan), scopes__scope_id=plan.id)
        category_type_scope = Q(
            scopes__scope_content_type=ContentType.objects.get_for_model(CategoryType),
            scopes__scope_id__in=plan.category_types.values_list('id', flat=True),
        )
        return DatasetSchema.objects.filter(plan_scope | category_type_scope).distinct()

    def user_can_create(self, user):
        return False

    def get_object_string(self, obj):
        return obj.name_i18n


class DatasetSchemaChooserViewSet(ModelChooserViewSet[DatasetSchema]):
    chooser_mixin_class = DatasetSchemaChooserMixin
    icon = 'table'
    model = DatasetSchema
    page_title = _('Choose a dataset schema')
    per_page = 30
    fields = ['name', 'time_resolution']

    def get_chooser_mixin_kwargs(self):
        kwargs = super().get_chooser_mixin_kwargs()  # type: ignore
        kwargs['scope'] = self.request.GET.get('scope', 'plan')
        return kwargs


class DatasetSchemaChooser(AdminChooser):
    choose_one_text = _('Choose a dataset schema')
    choose_another_text = _('Choose another dataset schema')
    model = DatasetSchema
    choose_modal_url_name = 'dataset_schema_chooser:choose'

    def __init__(self, /, scope: Literal['plan', 'categorytype'] = 'plan', **kwargs):
        self.scope = scope
        super().__init__(**kwargs)

    def get_choose_modal_url(self):
        url = super().get_choose_modal_url()
        return f'{url}?scope={self.scope}'

    def get_title(self, instance):
        return instance.name_i18n


@hooks.register('register_admin_viewset')
def register_dataset_schema_chooser_viewset():
    return DatasetSchemaChooserViewSet('dataset_schema_chooser', url_prefix='dataset-schema-chooser')
