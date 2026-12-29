from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

from django.contrib import messages
from django.contrib.admin.utils import quote, unquote
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.forms import ValidationError
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.urls import path, reverse
from django.utils.functional import cached_property
from django.utils.text import capfirst
from django.utils.translation import gettext_lazy as _, ngettext_lazy
from django.views.decorators.http import require_POST
from wagtail import hooks
from wagtail.admin.menu import MenuItem
from wagtail.admin.panels import FieldPanel, ObjectList, Panel
from wagtail.models import DraftStateMixin
from wagtail.snippets.models import register_snippet
from wagtail.snippets.views import snippets as snippet_views

from loguru import logger

from kausal_common.users import user_or_bust

from aplans.utils import ArchivableOrderedModelChildFormSet, append_query_parameter

from actions.blocks.mixins import ActionListPageBlockFormMixin
from actions.category_admin import PanelFormMixin
from actions.chooser import CategoryTypeChooser
from admin_site.viewsets import WatchCreateView, WatchDeleteView, WatchEditView, WatchIndexView, WatchViewSet
from admin_site.wagtail import (
    AplansAdminModelForm,
    AplansTabbedInterface,
    CondensedInlinePanel,
    insert_model_translation_panels,
)
from content.terms import admin_term_gettext

from .attributes import AttributeType as AttributeTypeWrapper
from .models import Action, AttributeType, AttributeTypeChoiceOption, Category, Pledge
from .models.attributes import (
    Attribute,
    AttributeCategoryChoice,
    AttributeChoice,
    AttributeChoiceWithText,
    AttributeNumericValue,
    AttributeRichText,
    AttributeText,
    ModelWithAttributes,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from django.http.request import HttpRequest
    from wagtail.admin.views.generic.base import BreadcrumbItem


logger = logger.bind(name='actions.attribute_type_admin')


@dataclass
class ChoiceOptionUsageInfo:
    published_object_names: list[str] = field(default_factory=list)
    published_object_label: str = ''
    draft_object_names: list[str] = field(default_factory=list)
    draft_object_label: str = ''
    report_names: list[str] = field(default_factory=list)

    @property
    def published_count(self) -> int:
        return len(self.published_object_names)

    @property
    def draft_count(self) -> int:
        return len(self.draft_object_names)

    @property
    def report_count(self) -> int:
        return len(self.report_names)

    @property
    def report_label(self) -> str:
        return ngettext_lazy(
            '%(count)d report',
            '%(count)d reports',
            self.report_count,
        ) % {'count': self.report_count}

    @property
    def has_usage(self) -> bool:
        return self.published_count > 0 or self.draft_count > 0 or self.report_count > 0


def _extract_choice_pk_from_revision_value(format_key: str, value: object) -> int | None:
    """Extract the choice option PK from a serialized revision attribute value."""
    if format_key in ('ordered_choice', 'unordered_choice') and isinstance(value, int):
        return value
    if format_key == 'optional_choice' and isinstance(value, dict):
        return value.get('choice')
    return None


def _collect_drafts_per_option(
    attribute_type: AttributeType,
    option_pks: set[int],
) -> dict[int, list[str]]:
    """Collect names of objects with unpublished drafts referencing each choice option."""
    object_model = attribute_type.object_content_type.model_class()
    assert object_model is not None

    plan = attribute_type._get_plan()
    if plan is None:
        return {}

    draft_names: dict[int, list[str]] = defaultdict(list)
    objects_with_drafts = object_model.objects.filter(  # type: ignore[attr-defined]
        plan_id=plan.pk,
        has_unpublished_changes=True,
    ).select_related('latest_revision')

    format_key = str(attribute_type.format)
    attr_type_key = str(attribute_type.pk)

    for obj in objects_with_drafts:
        revision = obj.latest_revision
        if not revision:
            continue
        attributes = revision.content.get('attributes', {})
        value = attributes.get(format_key, {}).get(attr_type_key)
        if value is None:
            continue
        choice_pk = _extract_choice_pk_from_revision_value(format_key, value)
        if choice_pk is not None and choice_pk in option_pks:
            draft_names[choice_pk].append(str(obj))

    return draft_names


def _collect_published_per_option(
    attribute_type: AttributeType,
    option_pks: set[int],
) -> dict[int, list[str]]:
    """Collect names of published objects referencing each choice option."""
    object_model = attribute_type.object_content_type.model_class()
    assert object_model is not None
    obj_ct = attribute_type.object_content_type

    published_names: dict[int, list[str]] = defaultdict(list)
    choice_to_obj_ids: dict[int, list[int]] = defaultdict(list)

    for choice_id, obj_id in AttributeChoice.objects.filter(
        type=attribute_type,
        content_type=obj_ct,
        choice_id__in=option_pks,
    ).values_list('choice_id', 'object_id'):
        choice_to_obj_ids[choice_id].append(obj_id)

    for choice_id, obj_id in AttributeChoiceWithText.objects.filter(
        type=attribute_type,
        content_type=obj_ct,
        choice_id__in=option_pks,
    ).values_list('choice_id', 'object_id'):
        choice_to_obj_ids[choice_id].append(obj_id)

    all_obj_ids = [oid for ids in choice_to_obj_ids.values() for oid in ids]

    if all_obj_ids:
        objects_by_id = {
            obj.id: str(obj)
            for obj in object_model.objects.filter(id__in=all_obj_ids)  # type: ignore[attr-defined]
        }

        for choice_id, obj_ids in choice_to_obj_ids.items():
            published_names[choice_id] = [objects_by_id[oid] for oid in obj_ids if oid in objects_by_id]

    return published_names


def _get_choice_option_usage(attribute_type: AttributeType) -> dict[int, ChoiceOptionUsageInfo]:
    """
    Compute usage info for all choice options of an attribute type.

    Returns a mapping from choice_option_pk to ChoiceOptionUsageInfo.
    """
    object_model = attribute_type.object_content_type.model_class()
    assert object_model is not None
    assert issubclass(object_model, ModelWithAttributes)

    option_pks = set(attribute_type.choice_options.values_list('pk', flat=True))
    if not option_pks:
        return {}

    published_names_by_option = _collect_published_per_option(attribute_type, option_pks)

    draft_names_by_option: dict[int, list[str]] = {}
    if issubclass(object_model, DraftStateMixin):
        draft_names_by_option = _collect_drafts_per_option(attribute_type, option_pks)

    # Reports only track action attributes; for other models, skip report collection.
    used_option_pks: set[int] = set()
    report_names: list[str] = []
    if object_model is Action:
        obj_ct = attribute_type.object_content_type
        used_option_pks.update(
            AttributeChoice.objects.filter(
                type=attribute_type,
                content_type=obj_ct,
            ).values_list('choice_id', flat=True),
        )
        used_option_pks.update(
            AttributeChoiceWithText.objects.filter(
                type=attribute_type,
                content_type=obj_ct,
                choice_id__isnull=False,
            ).values_list('choice_id', flat=True),
        )
        used_option_pks &= option_pks

        if used_option_pks:
            from reports.models import Report

            report_names = [
                str(r)
                for r in Report.objects.filter(
                    is_complete=False,
                    type__plan_id=attribute_type.scope_id,
                )
            ]

    # Build result
    result: dict[int, ChoiceOptionUsageInfo] = {}
    for pk in option_pks:
        pub_names = published_names_by_option.get(pk, [])
        draft_names = draft_names_by_option.get(pk, [])
        info = ChoiceOptionUsageInfo(
            published_object_names=pub_names,
            published_object_label=_published_label(object_model, len(pub_names)) if pub_names else '',
            draft_object_names=draft_names,
            draft_object_label=_draft_label(object_model, len(draft_names)) if draft_names else '',
            report_names=report_names if pk in used_option_pks else [],
        )
        if info.has_usage:
            result[pk] = info
    return result


ATTRIBUTE_VALUE_MODELS = [
    AttributeChoice,
    AttributeChoiceWithText,
    AttributeText,
    AttributeRichText,
    AttributeNumericValue,
    AttributeCategoryChoice,
]
_ATTRIBUTE_VALUE_MODELS_IGNORED: list[type[Attribute]] = []


def check_attribute_value_models() -> None:
    expected = {
        cls for cls in Attribute.__subclasses__() if not cls._meta.abstract and cls not in _ATTRIBUTE_VALUE_MODELS_IGNORED
    }
    actual = set(ATTRIBUTE_VALUE_MODELS)
    missing = expected - actual
    extra = actual - expected
    if missing:
        logger.warning('ATTRIBUTE_VALUE_MODELS is missing subclasses of Attribute: {cls}', cls=missing)
    if extra:
        logger.warning('ATTRIBUTE_VALUE_MODELS contains classes that are not subclasses of Attribute: {cls}', cls=extra)


@dataclass
class AttributeTypeUsageInfo:
    """Usage information for an AttributeType across published objects and drafts."""

    published_object_names: list[str] = field(default_factory=list)
    draft_object_names: list[str] = field(default_factory=list)
    report_names: list[str] = field(default_factory=list)
    published_label: str = ''
    draft_label: str = ''

    @property
    def published_count(self) -> int:
        return len(self.published_object_names)

    @property
    def draft_count(self) -> int:
        return len(self.draft_object_names)

    @property
    def report_count(self) -> int:
        return len(self.report_names)

    @property
    def report_label(self) -> str:
        return ngettext_lazy(
            '%(count)d report',
            '%(count)d reports',
            self.report_count,
        ) % {'count': self.report_count}

    @property
    def has_usage(self) -> bool:
        return self.published_count > 0 or self.draft_count > 0 or self.report_count > 0


def _collect_published_for_attribute_type(attribute_type: AttributeType) -> list[str]:
    """Collect names of published objects that have attribute values for this type."""
    object_model = attribute_type.object_content_type.model_class()
    assert object_model is not None

    object_ids: set[int] = set()
    for model in ATTRIBUTE_VALUE_MODELS:
        object_ids.update(
            model.objects.filter(type=attribute_type).values_list('object_id', flat=True),  # type: ignore[attr-defined]
        )

    if not object_ids:
        return []

    return sorted(str(obj) for obj in object_model.objects.filter(id__in=object_ids))  # type: ignore[attr-defined]


def _collect_drafts_for_attribute_type(attribute_type: AttributeType) -> list[str]:
    """Collect names of objects with unpublished draft attribute values for this type."""
    object_model = attribute_type.object_content_type.model_class()
    assert object_model is not None

    if not issubclass(object_model, DraftStateMixin):
        return []

    plan = attribute_type._get_plan()
    if plan is None:
        return []

    # Scope to the plan so we don't load drafts from every plan in the system.
    # This assumes every DraftStateMixin model has a plan_id field; if a future
    # model breaks that assumption, this will fail with a FieldError.
    objects_with_drafts = object_model.objects.filter(  # type: ignore[attr-defined]
        plan_id=plan.pk,
        has_unpublished_changes=True,
    ).select_related('latest_revision')

    format_key = str(attribute_type.format)
    attr_type_key = str(attribute_type.pk)

    draft_names = []
    for obj in objects_with_drafts:
        revision = obj.latest_revision
        if not revision:
            continue
        attributes = revision.content.get('attributes', {})
        value = attributes.get(format_key, {}).get(attr_type_key)
        if value is not None:
            draft_names.append(str(obj))

    return sorted(draft_names)


def _published_label(model: type[ModelWithAttributes], count: int) -> str:
    """Return a translatable label for the number of published objects of a given model."""
    if model is Action:
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        label = admin_term_gettext('Published [[T:pl]]: %(count)d')
    elif model is Category:
        label = ngettext_lazy(
            '%(count)d category',
            '%(count)d categories',
            count,
        )
    elif model is Pledge:
        label = ngettext_lazy(
            '%(count)d pledge',
            '%(count)d pledges',
            count,
        )
    else:
        # So far the models above are the only ones that support attributes. Here we catch the issue of forgetting to
        # update this function if at some point we create a new model that supports attributes.
        raise TypeError(f'Unexpected model: {model}')
    return label % {'count': count}


def _draft_label(model: type[ModelWithAttributes], count: int) -> str:
    """Return a translatable label for the number of unpublished draft objects of a given model."""
    if model is Action:
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        label = admin_term_gettext('Drafts ([[T:pl]]): %(count)d')
    else:
        # So far the models above are the only ones that support attributes and drafts. Here we catch the issue of
        # forgetting to update this function if at some point we create a new model that supports attributes and drafts.
        raise TypeError(f'Unexpected model: {model}')
    return label % {'count': count}


def _collect_reports_for_attribute_type(attribute_type: AttributeType) -> list[str]:
    """Collect names of incomplete reports affected by this attribute type."""
    if attribute_type.object_content_type.model != 'action':
        return []

    from reports.models import Report

    return [
        str(r)
        for r in Report.objects.filter(
            is_complete=False,
            type__plan_id=attribute_type.scope_id,
        )
    ]


def _get_attribute_type_usage(attribute_type: AttributeType) -> AttributeTypeUsageInfo:
    """Compute usage info for an AttributeType across published objects and drafts."""
    published = _collect_published_for_attribute_type(attribute_type)
    drafts = _collect_drafts_for_attribute_type(attribute_type)

    object_model = attribute_type.object_content_type.model_class()
    assert object_model is not None
    assert issubclass(object_model, ModelWithAttributes)

    report_names = _collect_reports_for_attribute_type(attribute_type) if published else []

    extra_kwargs: dict[str, str] = {}
    if issubclass(object_model, DraftStateMixin):
        extra_kwargs['draft_label'] = _draft_label(object_model, len(drafts))

    return AttributeTypeUsageInfo(
        published_object_names=published,
        draft_object_names=drafts,
        report_names=report_names,
        published_label=_published_label(object_model, len(published)),
        **extra_kwargs,
    )


class ChoiceOptionArchivePanel(Panel):
    """Renders an 'Archived' badge and an unarchive button on archived choice options."""

    class BoundPanel(Panel.BoundPanel):
        template_name = 'aplans/panels/choice_option_archive_panel.html'

        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            option = cast('AttributeTypeChoiceOption | None', self.instance)
            self.is_archived = bool(option and option.pk and not option.is_active)
            if option is not None and self.is_archived and option.type_id is not None:
                self.unarchive_url = reverse(
                    'wagtailsnippets_actions_attributetype:unarchive_choice_option',
                    args=[option.type_id, option.pk],
                )
            else:
                self.unarchive_url = ''

        def is_shown(self):
            return self.is_archived


class ChoiceOptionUsagePanel(Panel):
    """Panel that warns admins about choice option usage in drafts and reports."""

    def __init__(self, usage_by_option: dict[int, ChoiceOptionUsageInfo], **kwargs):
        super().__init__(**kwargs)
        self.usage_by_option = usage_by_option

    def clone_kwargs(self):
        kwargs = super().clone_kwargs()
        kwargs['usage_by_option'] = self.usage_by_option
        return kwargs

    class BoundPanel(Panel.BoundPanel):
        template_name = 'aplans/panels/choice_option_usage_panel.html'

        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            option = self.instance
            if option and option.pk:
                info = self.panel.usage_by_option.get(option.pk)
            else:
                info = None

            if info is not None:
                self.published_count = info.published_count
                self.draft_count = info.draft_count
                self.report_count = info.report_count
                self.published_object_names = info.published_object_names
                self.published_object_label = info.published_object_label
                self.draft_object_names = info.draft_object_names
                self.draft_object_label = info.draft_object_label
                self.report_names = info.report_names
                self.report_label = info.report_label
                self.has_usage = info.has_usage
            else:
                self.published_count = 0
                self.draft_count = 0
                self.report_count = 0
                self.published_object_names = []
                self.published_object_label = ''
                self.draft_object_names = []
                self.draft_object_label = ''
                self.report_names = []
                self.report_label = ''
                self.has_usage = False

        def is_shown(self):
            return self.has_usage


OBJECT_MODELS_WITH_ATTRIBUTES = ('action', 'category', 'pledge')


def get_object_content_type_from_request(request: HttpRequest) -> ContentType | None:
    content_type_id = request.GET.get('content_type')
    if not content_type_id:
        return None
    if not content_type_id.isdigit():
        raise Http404
    return get_object_or_404(ContentType, pk=int(content_type_id), app_label='actions', model__in=OBJECT_MODELS_WITH_ATTRIBUTES)


def get_attribute_types_index_url(content_type: ContentType) -> str:
    url = reverse('wagtailsnippets_actions_attributetype:list')
    return f'{url}?content_type={content_type.pk}'


def get_attribute_type_icon(content_type: ContentType | None) -> str:
    if content_type is not None and content_type.model == 'action':
        return 'kausal-form-field'
    return 'kausal-attribute'


def with_content_type(request: HttpRequest, url: str | None) -> str | None:
    if url is None or '?' in url:
        return url
    return append_query_parameter(request, url, 'content_type')


def scope_breadcrumbs_to_content_type(
    items: Sequence[BreadcrumbItem], content_type: ContentType | None
) -> Sequence[BreadcrumbItem]:
    if content_type is None:
        return items
    index_url = reverse('wagtailsnippets_actions_attributetype:list')
    type_url = get_attribute_types_index_url(content_type)
    result: list[BreadcrumbItem] = [{**item, 'url': type_url} if item['url'] == index_url else item for item in items]
    return result


class AttributeTypeMenuItem(MenuItem):
    def __init__(self, content_type: ContentType, **kwargs):
        self.content_type = content_type
        self.base_url = reverse('wagtailsnippets_actions_attributetype:list')
        url = f'{self.base_url}?content_type={content_type.id}'
        model = content_type.model_class()
        assert model is not None
        model_name = capfirst(model._meta.verbose_name)
        label = _('Fields (%(model)s)') % {'model': model_name}
        super().__init__(label, url, icon_name=get_attribute_type_icon(content_type), **kwargs)

    def is_active(self, request):
        content_type = request.GET.get('content_type')
        return request.path.startswith(self.base_url) and content_type == str(self.content_type.pk)


@hooks.register('construct_settings_menu')
def add_attribute_types_to_settings_menu(request, items: list):
    user = request.user
    plan = user.get_active_admin_plan()
    if user.is_general_admin_for_plan(plan):
        action_ct = ContentType.objects.get_for_model(Action)
        category_ct = ContentType.objects.get_for_model(Category)
        items.append(AttributeTypeMenuItem(action_ct))
        items.append(AttributeTypeMenuItem(category_ct))

        # Only show pledge attribute types if community engagement is enabled
        if plan.features.enable_community_engagement:
            pledge_ct = ContentType.objects.get_for_model(Pledge)
            items.append(AttributeTypeMenuItem(pledge_ct))


class AttributeTypeForm(AplansAdminModelForm[AttributeType]):
    def __init__(self, *args, **kwargs):
        self.plan = kwargs.pop('plan')
        super().__init__(*args, **kwargs)

    def save(self, commit=True):
        for formset in self.formsets.values():
            if isinstance(formset, ArchivableOrderedModelChildFormSet):
                formset.commit_archives = commit
        return super().save(commit=commit)

    def clean_attribute_category_type(self):
        attribute_category_type = self.cleaned_data['attribute_category_type']
        format = self.cleaned_data.get('format')  # avoid blowing up if None (will fail validation elsewhere)
        if format == AttributeType.AttributeFormat.CATEGORY_CHOICE and attribute_category_type is None:
            raise ValidationError(_("If format is 'Category', a category type must be set"))
        return attribute_category_type

    def clean_unit(self):
        unit = self.cleaned_data['unit']
        format = self.cleaned_data.get('format')  # avoid blowing up if None (will fail validation elsewhere)
        if format == AttributeType.AttributeFormat.NUMERIC and unit is None:
            raise ValidationError(_("If format is 'Numeric', a unit must be set"))
        return unit


class ActionAttributeTypeForm(ActionListPageBlockFormMixin, AttributeTypeForm):
    pass


class AttributeTypeEditHandler(AplansTabbedInterface[AttributeType, AttributeTypeForm]):
    def get_form_options(self):
        options = super().get_form_options()
        options['formsets']['choice_options']['formset'] = ArchivableOrderedModelChildFormSet
        return options


CHOICE_OPTION_PANELS: list[Panel[Any]] = [
    FieldPanel('name'),
]


def get_attribute_type_panel(request: HttpRequest, instance: AttributeType) -> AttributeTypeEditHandler:
    choice_option_panels: list[Panel[Any]] = [
        ChoiceOptionArchivePanel(),
        *insert_model_translation_panels(
            AttributeTypeChoiceOption,
            CHOICE_OPTION_PANELS,
            request,
            instance,
        ),
    ]

    if instance.pk is not None:
        usage_by_option = _get_choice_option_usage(instance)
        if usage_by_option:
            choice_option_panels = [*choice_option_panels, ChoiceOptionUsagePanel(usage_by_option)]

    creating = instance.pk is None
    if not creating and AttributeTypeWrapper.from_model_instance(instance).attributes.exists():
        format_field_panel = FieldPanel(
            'format',
            read_only=True,
            help_text=_(
                'This field already has values. If you want to change the format, you need to delete the existing values first.',
            ),
        )
    else:
        format_field_panel = FieldPanel('format')

    panels = [
        FieldPanel('name'),
        FieldPanel('help_text'),
        FieldPanel('admin_help_text'),
        FieldPanel('icon'),
        format_field_panel,
        FieldPanel('unit'),
        FieldPanel('attribute_category_type', widget=CategoryTypeChooser),
        CondensedInlinePanel('choice_options', heading=_('Choice options'), panels=choice_option_panels),
        FieldPanel('show_choice_names'),
        FieldPanel('has_zero_option'),
        FieldPanel('max_length'),
        FieldPanel('instances_visible_for'),
        FieldPanel('instances_editable_by'),
        FieldPanel('show_in_reporting_tab'),
    ]
    panels = insert_model_translation_panels(AttributeType, panels, request, instance)
    content_type = instance.object_content_type

    base_form_class: type[AttributeTypeForm] = AttributeTypeForm  # For action attribute types, we use a special subclass
    if (content_type.app_label, content_type.model) == ('actions', 'action'):
        # This attribute types has scope 'plan' and we automatically set the scope in AttributeTypeCreateView, so we
        # don't add a panel for choosing a plan.
        base_form_class = ActionAttributeTypeForm
        panels.append(FieldPanel('action_list_filter_section'))
        panels.append(FieldPanel('action_detail_content_section'))
    elif (content_type.app_label, content_type.model) == ('actions', 'category'):
        panels.insert(0, FieldPanel('scope_id', widget=CategoryTypeChooser, heading=_('Category type')))
    elif (content_type.app_label, content_type.model) == ('actions', 'pledge'):
        # This attribute types has scope 'plan' and we automatically set the scope in AttributeTypeCreateView, so we
        # don't add a panel for choosing a plan.
        # Remove show_in_reporting_tab since pledges are not used with reporting
        panels = [p for p in panels if getattr(p, 'field_name', None) != 'show_in_reporting_tab']
    else:
        raise Exception(f'Invalid content type {content_type.app_label}.{content_type.model}')

    tabs: list[Panel[Any]] = [ObjectList(panels, heading=_('General'))]
    return AttributeTypeEditHandler(tabs, base_form_class=base_form_class).bind_to_model(AttributeType)


class AttributeTypeIndexView(WatchIndexView[AttributeType]):
    def get_header_icon(self):
        return get_attribute_type_icon(get_object_content_type_from_request(self.request))

    # The menu links to one object type's fields. Scoping the queryset instead of filtering keeps reordering available.
    def get_base_queryset(self):
        qs = super().get_base_queryset()
        content_type = get_object_content_type_from_request(self.request)
        if content_type is None:
            return qs
        return qs.filter(object_content_type=content_type)

    def get_add_url(self):
        # A field needs an object type, which only the menu item of each object type gives
        if get_object_content_type_from_request(self.request) is None:
            return None
        return with_content_type(self.request, super().get_add_url())

    def get_edit_url(self, instance: AttributeType):
        return with_content_type(self.request, super().get_edit_url(instance))

    def get_delete_url(self, instance: AttributeType):
        return with_content_type(self.request, super().get_delete_url(instance))

    @cached_property
    def has_single_scope(self):
        # Positions are only meaningful among the fields of one scope, such as one category type
        if get_object_content_type_from_request(self.request) is None:
            return False
        return self.get_base_queryset().values('scope_content_type', 'scope_id').distinct().count() <= 1

    @cached_property
    def show_ordering_column(self):
        return self.has_single_scope and super().show_ordering_column

    @cached_property
    def reorder_button(self):
        # Wagtail's button would drop the object type from the URL
        button = super().reorder_button
        content_type = get_object_content_type_from_request(self.request)
        if button is None or content_type is None or not self.has_single_scope:
            return None
        button.url = f'{get_attribute_types_index_url(content_type)}&ordering={self.sort_order_field}'
        return button


class AttributeTypeCreateView(PanelFormMixin, WatchCreateView[AttributeType]):
    def get_header_icon(self):
        return get_attribute_type_icon(get_object_content_type_from_request(self.request))

    def get_panel(self):
        content_type = get_object_content_type_from_request(self.request)
        if content_type is None:
            raise Http404
        plan = user_or_bust(self.request.user).get_active_admin_plan()
        instance = AttributeType(
            object_content_type=content_type,
            primary_language=plan.primary_language,
            other_languages=plan.other_languages,
        )
        return get_attribute_type_panel(self.request, instance)

    def get_add_url(self):
        return with_content_type(self.request, super().get_add_url())

    def get_page_subtitle(self):
        content_type = get_object_content_type_from_request(self.request)
        assert content_type is not None
        model = content_type.model_class()
        assert model is not None
        model_name = model._meta.verbose_name_plural
        return _('Field for %s') % model_name

    def initialize_instance(self, request, instance):
        """Set the object content type to the one given in the GET data, and the scope to the active plan if plan-specific."""
        super().initialize_instance(request, instance)
        object_ct = get_object_content_type_from_request(request)
        assert object_ct is not None
        instance.object_content_type = object_ct
        if object_ct.model == 'category':
            scope_ct_model = 'categorytype'
        else:
            scope_ct_model = 'plan'
        instance.scope_content_type = ContentType.objects.get(app_label='actions', model=scope_ct_model)
        # AttributeType cannot use the plan defaults of PlanRelatedModel because not all attribute types are
        # plan-related.
        if scope_ct_model == 'plan':
            instance.scope_id = user_or_bust(request.user).get_active_admin_plan().pk

    def get_success_url(self):
        if self.continue_editing_active():
            return super().get_success_url()
        assert self.object is not None
        return get_attribute_types_index_url(self.object.object_content_type)

    def get_breadcrumbs_items(self):
        return scope_breadcrumbs_to_content_type(
            super().get_breadcrumbs_items(), get_object_content_type_from_request(self.request)
        )


class AttributeTypeEditView(PanelFormMixin, WatchEditView[AttributeType]):
    def get_header_icon(self):
        return get_attribute_type_icon(self.object.object_content_type)

    def get_panel(self):
        return get_attribute_type_panel(self.request, self.object)

    def form_valid(self, form, *args, **kwargs):
        response = super().form_valid(form, *args, **kwargs)
        for formset in getattr(form, 'formsets', {}).values():
            for archived in getattr(formset, 'archived_on_last_save', ()):
                messages.warning(
                    self.request,
                    _(
                        "Choice option '%(name)s' is still in use, so it was archived rather "
                        'than deleted. Existing references continue to resolve; the option is '
                        'hidden from new selections. Use the "Unarchive" button on the option to '
                        'restore it.'
                    )
                    % {'name': archived.name},
                )
        return response

    def get_success_url(self):
        if self.continue_editing_active():
            return super().get_success_url()
        return get_attribute_types_index_url(self.object.object_content_type)

    def get_delete_url(self):
        return with_content_type(self.request, super().get_delete_url())

    def get_breadcrumbs_items(self):
        return scope_breadcrumbs_to_content_type(super().get_breadcrumbs_items(), self.object.object_content_type)


class AttributeTypeDeleteView(WatchDeleteView[AttributeType]):
    def get_header_icon(self):
        return get_attribute_type_icon(self.object.object_content_type)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['usage_info'] = _get_attribute_type_usage(self.object)
        return context

    def get_success_url(self):
        return get_attribute_types_index_url(self.object.object_content_type)


class AttributeTypeReorderView(snippet_views.ReorderView):  # type: ignore[name-defined]  # pyright: ignore[reportAttributeAccessIssue]
    def get_attribute_type(self) -> AttributeType:
        return get_object_or_404(AttributeType, pk=unquote(str(self.kwargs['pk'])))

    def get_queryset(self):
        # Each scope numbers its fields separately
        return self.get_attribute_type().filter_siblings(super().get_queryset())

    def post(self, request, *args, **kwargs):
        if not self.permission_policy.user_has_permission_for_instance(request.user, 'change', self.get_attribute_type()):
            raise PermissionDenied
        return super().post(request, *args, **kwargs)


class AttributeTypeViewSet(WatchViewSet[AttributeType]):
    model = AttributeType
    list_per_page = 100
    icon = 'kausal-attribute'
    menu_label = _('Fields')
    # The settings menu has one item per object type instead
    add_to_admin_menu = False
    menu_item_is_registered = True
    url_prefix = 'actions/attributetype'
    list_display = ['name', 'format']
    ordering = 'order'
    sort_order_field = 'order'
    bulk_delete_enabled = False
    index_view_class = AttributeTypeIndexView
    add_view_class = AttributeTypeCreateView
    edit_view_class = AttributeTypeEditView
    delete_view_class = AttributeTypeDeleteView
    reorder_view_class = AttributeTypeReorderView
    delete_template_name = 'aplans/attribute_type_delete.html'

    edit_handler = ObjectList([FieldPanel('name')], base_form_class=AttributeTypeForm)

    def get_queryset(self, request: HttpRequest):
        plan = user_or_bust(request.user).get_active_admin_plan()
        action_ct = ContentType.objects.get(app_label='actions', model='action')
        category_ct = ContentType.objects.get(app_label='actions', model='category')
        pledge_ct = ContentType.objects.get(app_label='actions', model='pledge')
        plan_ct = ContentType.objects.get(app_label='actions', model='plan')
        category_type_ct = ContentType.objects.get(app_label='actions', model='categorytype')
        category_types_in_plan = plan.category_types.all()
        # Attribute types for actions of the active plan
        actions_q = Q(object_content_type=action_ct) & Q(scope_content_type=plan_ct) & Q(scope_id=plan.id)
        # Attribute types for categories whose category type is the active plan
        categories_q = (
            Q(object_content_type=category_ct) & Q(scope_content_type=category_type_ct) & Q(scope_id__in=category_types_in_plan)
        )
        # Attribute types for pledges of the active plan
        pledges_q = Q(object_content_type=pledge_ct) & Q(scope_content_type=plan_ct) & Q(scope_id=plan.id)
        q = actions_q | categories_q
        if plan.features.enable_community_engagement:
            q |= pledges_q
        return AttributeType.objects.filter(q)

    def unarchive_choice_option_view(self, request, attribute_type_pk, option_pk):
        attribute_type = get_object_or_404(AttributeType, pk=attribute_type_pk)
        if not self.permission_policy.user_has_permission_for_instance(request.user, 'change', attribute_type):
            raise PermissionDenied
        option = get_object_or_404(AttributeTypeChoiceOption, pk=option_pk, type=attribute_type)
        option.unarchive()
        messages.success(request, _("Choice option '%s' has been restored.") % option.name)
        return HttpResponseRedirect(reverse(self.get_url_name('edit'), args=[quote(attribute_type.pk)]))

    def get_urlpatterns(self):
        return [
            *super().get_urlpatterns(),
            path(
                '<int:attribute_type_pk>/unarchive-choice-option/<int:option_pk>/',
                require_POST(self.unarchive_choice_option_view),
                name='unarchive_choice_option',
            ),
        ]


register_snippet(AttributeTypeViewSet)
