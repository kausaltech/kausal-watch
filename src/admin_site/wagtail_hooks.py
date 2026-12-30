from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.db.models import Q
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy as _
from wagtail import hooks
from wagtail.admin.active_filters import BaseFilterAdapter, register_filter_adapter_class
from wagtail.admin.menu import DismissibleMenuItem, Menu, MenuItem, SubmenuMenuItem
from wagtail.admin.ui.components import Component

import django_filters

from kausal_common.datasets.wagtail_hooks import DataSourceViewSet
from kausal_common.users import user_or_bust

from aplans.context_vars import get_admin_cache

from actions.models import CommonCategoryType
from admin_site.menu import SEPARATED_MENU_ITEM_CLASS, separate_menu_items
from admin_site.viewsets import PlanAwareSnippetDeleteBulkAction

if TYPE_CHECKING:
    from collections.abc import Sequence

    from aplans.types import WatchAdminRequest


class DateTimeFilterAdapter(BaseFilterAdapter):
    """
    Show the date of an active filter as in the lists.

    Wagtail would show it as, e.g., "2024-01-16 00:00:00+02:00". The user only chooses a date, so leave out the time.
    """

    def get_active_filters(self):
        for active_filter in super().get_active_filters():
            yield active_filter._replace(value=date_format(timezone.localtime(self.value)))


register_filter_adapter_class(django_filters.DateTimeFilter, DateTimeFilterAdapter)


# FIXME: Refactor duplicated code for categories, common categories, attribute types and reports
class CategoryMenuItem(MenuItem):
    def __init__(self, category_type, **kwargs):
        self.category_type = category_type
        self.base_url = reverse('wagtailsnippets_actions_category:list')
        url = f'{self.base_url}?category_type={category_type.id}'
        label = category_type.name
        super().__init__(label, url, icon_name='kausal-category', **kwargs)

    def is_active(self, request):
        category_type = request.GET.get('category_type')
        return request.path.startswith(self.base_url) and category_type == str(self.category_type.pk)


class CategoryMenu(Menu):
    def menu_items_for_request(self, request):
        user = user_or_bust(request.user)
        cache = get_admin_cache(request)
        plan = cache.plan
        items = []
        if user.is_general_admin_for_plan(plan):
            for category_type in cache.category_types:
                item = CategoryMenuItem(category_type)
                items.append(item)
        return items


category_menu = CategoryMenu(None)


@hooks.register('register_admin_menu_item')
def register_category_menu():
    return SubmenuMenuItem(
        _('Categories'),
        category_menu,
        icon_name='kausal-category',
        order=30,
    )


class CommonCategoryMenuItem(MenuItem):
    def __init__(self, common_category_type, **kwargs):
        self.common_category_type = common_category_type
        self.base_url = reverse('wagtailsnippets_actions_commoncategory:list')
        url = f'{self.base_url}?common_category_type={common_category_type.id}'
        label = common_category_type.name
        super().__init__(label, url, icon_name='kausal-common-category', **kwargs)

    def is_active(self, request):
        _path, _ = self.url.split('?', maxsplit=1)
        common_category_type = request.GET.get('common_category_type')
        return request.path.startswith(self.base_url) and common_category_type == str(self.common_category_type.pk)


class CommonCategoryMenu(Menu):
    def menu_items_for_request(self, request):
        user = user_or_bust(request.user)
        if user.is_superuser:
            return [CommonCategoryMenuItem(cct) for cct in CommonCategoryType.objects.all()]
        return []


common_category_menu = CommonCategoryMenu(None)


@hooks.register('register_admin_menu_item')
def register_common_category_menu():
    return SubmenuMenuItem(
        _('Common categories'),
        common_category_menu,
        icon_name='kausal-common-category',
        order=40,
    )


class ReportMenuItem(MenuItem):
    def __init__(self, report_type, **kwargs):
        self.report_type = report_type
        self.base_url = reverse('wagtailsnippets_reports_report:list')
        url = f'{self.base_url}?report_type={report_type.id}'
        label = report_type.name
        super().__init__(label, url, icon_name='kausal-report', **kwargs)

    def is_active(self, request):
        report_type = request.GET.get('report_type')
        return request.path.startswith(self.base_url) and report_type == str(self.report_type.pk)


class ReportMenu(Menu):
    def menu_items_for_request(self, request):
        user = user_or_bust(request.user)
        cache = get_admin_cache(request)
        plan = cache.plan
        items: list[MenuItem] = []
        if user.is_general_admin_for_plan(plan):
            for report_type in plan.report_types.all():
                item = ReportMenuItem(report_type)
                items.append(item)
            items.append(
                MenuItem(
                    _('Report templates'),
                    reverse('wagtailsnippets_reports_reporttype:list'),
                    icon_name='kausal-report-template',
                    # Set it apart from the menu items of the templates above it, if there are any
                    classname=SEPARATED_MENU_ITEM_CLASS if items else '',
                )
            )
        return items


report_menu = ReportMenu(None)


@hooks.register('register_admin_menu_item')
def register_report_menu():
    return SubmenuMenuItem(
        _('Reports'),
        report_menu,
        order=40,
        icon_name='kausal-report',
    )


class OwnIndicatorsPanel(Component):
    name = 'own_indicators'
    order = 102
    template_name = 'admin_site/own_indicators_panel.html'

    def get_context_data(self, parent_context: dict[str, Any]) -> dict[str, Any]:  # type: ignore[override]
        request: WatchAdminRequest = parent_context['request']
        ctx = super().get_context_data(parent_context)
        assert ctx is not None
        user = request.user
        plan = request.get_active_admin_plan()
        ctx['own_indicators'] = plan.indicators.filter(contact_persons__person__user=user).distinct()
        return ctx


@hooks.register('construct_homepage_panels')
def construct_homepage_panels(request, panels):
    from wagtail.admin.site_summary import SiteSummaryPanel

    allowed_panels = (SiteSummaryPanel,)
    panels_to_remove = [panel for panel in panels if not isinstance(panel, allowed_panels)]
    for panel in panels_to_remove:
        panels.remove(panel)

    panels.insert(1, OwnIndicatorsPanel())


@hooks.register('construct_homepage_summary_items', order=1000)
def remove_default_site_summary_items(request, items: list[MenuItem]):
    items.clear()


@hooks.register('insert_global_admin_css')
def global_admin_css():
    # The theme comes before the stylesheets that use its variables
    stylesheets = (
        'fontsource/inter/index.css',
        'admin_site/css/theme.css',
        'admin_site/css/components.css',
        'admin_site/css/wagtail-overrides.css',
    )
    return format_html_join('\n', '<link rel="stylesheet" href="{}">', ((static(path),) for path in stylesheets))


@hooks.register('construct_explorer_page_queryset')
def restrict_pages_to_plan(parent_page, pages, request):
    plan = request.user.get_active_admin_plan()
    if not plan.site_id:
        return pages.none()
    # Let's assume the global root node is also part of the plan since we want it to be an explorable page
    q = Q(depth=1)
    for page in plan.root_page.get_translations(inclusive=True):
        q |= pages.descendant_of_q(page, inclusive=True)
    for page in plan.documentation_root_pages.all():
        q |= pages.descendant_of_q(page, inclusive=True)
    return pages.filter(q)


@hooks.register('construct_page_chooser_queryset')
def restrict_chooser_pages_to_plan(pages, request):
    plan = request.user.get_active_admin_plan()
    if not plan.site_id:
        return pages.none()
    q = pages.descendant_of_q(plan.root_page, inclusive=True)
    for translation in plan.root_page.get_translations():
        q |= pages.descendant_of_q(translation, inclusive=True)
    return pages.filter(q)


@hooks.register('construct_page_action_menu')
def reorder_page_action_menu_items(menu_items, request, context):
    for index, item in enumerate(menu_items):
        if item.name == 'action-publish':
            menu_items.pop(index)
            menu_items.insert(0, item)
            break


@hooks.register('register_rich_text_features')
def enable_superscript_feature(features):
    features.default_features.append('superscript')
    features.default_features.append('subscript')


def remove_menu_items(
    items: list[MenuItem], item_classes_to_remove: tuple[type, ...] = (), names_to_remove: Sequence[str] | None = None
):
    def should_remove(item: MenuItem) -> bool:
        if isinstance(item, item_classes_to_remove):
            return True
        if names_to_remove and item.name in names_to_remove:
            return True
        return False

    to_remove = []
    for item in items:
        if should_remove(item):
            to_remove.append(item)  # noqa: PERF401
    for item in to_remove:
        items.remove(item)


@hooks.register('construct_settings_menu')
def remove_settings_menu_items(request, items: list[MenuItem]):
    from wagtail.contrib.redirects.wagtail_hooks import (
        RedirectsMenuItem,
    )
    from wagtail.locales.wagtail_hooks import (
        LocalesMenuItem,
    )
    from wagtail.sites.wagtail_hooks import (
        SitesMenuItem,
    )

    item_classes_to_remove = (
        SitesMenuItem,
        LocalesMenuItem,
        RedirectsMenuItem,
    )
    names_to_remove = ('users', 'groups')
    remove_menu_items(items, item_classes_to_remove, names_to_remove)


def set_view_icons():
    """Replace the icons in the headings of pages that aren't defined in this repository."""
    from wagtail.admin.views.workflows import CreateTask, DisableTask, EditTask, TaskIndex
    from wagtail.documents.views.documents import IndexView as DocumentIndexView
    from wagtail.documents.views.multiple import AddView as DocumentUploadView
    from wagtail.images.views.images import IndexView as ImageIndexView
    from wagtail.images.views.multiple import AddView as ImageUploadView

    from wagtail_localize.locales.views import LocaleViewSet

    # `DataSourceViewSet` is shared with Kausal Paths. Its menu item gets the icon from here, too.
    DataSourceViewSet.icon = 'kausal-dataset'
    LocaleViewSet.icon = 'wagtail-localize-language'
    for view in (TaskIndex, CreateTask, EditTask, DisableTask):
        view.header_icon = 'kausal-workflow-task'
    # The pages of a single image or document keep the icon of a single one
    for view in (ImageIndexView, ImageUploadView):
        view.header_icon = 'kausal-image-library'
    for view in (DocumentIndexView, DocumentUploadView):
        view.header_icon = 'kausal-document-library'


# The views get their icons when Wagtail builds the URLs, which is after it has imported this module.
set_view_icons()


@hooks.register('construct_main_menu')
@hooks.register('construct_settings_menu')
def set_menu_icons(request, items: list[MenuItem]):
    """Give Wagtail's menu items the same icons as `set_view_icons` gives to their pages."""
    # Find the items by URL, as some of them get their name from the translated label.
    icons = {
        reverse('wagtailadmin_workflows:task_index'): 'kausal-workflow-task',
        reverse('wagtaillocales:index'): 'wagtail-localize-language',
        reverse('wagtailimages:index'): 'kausal-image-library',
        reverse('wagtaildocs:index'): 'kausal-document-library',
    }
    for item in items:
        item.icon_name = icons.get(item.url, item.icon_name)


# The hooks that add lines between items run after the ones that add and remove items
@hooks.register('construct_main_menu', order=1000)
def separate_main_menu_items(request, items: list[MenuItem]):
    # Set the content of the plan apart from clients, plans, settings and other tools. Users who can't see
    # clients or plans get the line above the first tool.
    separate_menu_items(items, group_starts=[520])


@hooks.register('construct_settings_menu', order=1000)
def separate_settings_menu_items(request, items: list[MenuItem]):
    separate_menu_items(
        items,
        group_starts=[
            500,  # The plan and its settings, below data sources and workflows
            600,  # Locales and collections
            1000,  # Fields and category types
        ],
    )


@hooks.register('construct_main_menu')
def remove_main_menu_items(request, items: list[MenuItem]):
    from wagtail.snippets.wagtail_hooks import (
        SnippetsMenuItem,
    )

    item_classes_to_remove = (SnippetsMenuItem,)
    remove_menu_items(items, item_classes_to_remove)


@hooks.register('register_help_menu_item')
def register_video_tutorials_menu_item():
    return DismissibleMenuItem(
        _('User handbook'),
        _('https://kausal.gitbook.io/watch'),
        icon_name='help',
        order=1000,
        attrs={'target': '_blank'},
        name='video-tutorials',
    )


def should_remove_help_menu_item(item):
    return item.name.startswith('whats-new-in-wagtail-') or item.name == 'editor-guide'


@hooks.register('construct_help_menu')
def remove_help_menu_items(request, items: list[MenuItem]):
    items[:] = [item for item in items if not should_remove_help_menu_item(item)]


@hooks.register('construct_help_menu')
def add_documentation_to_help_menu(request, items: list[MenuItem]):
    # Add an item for each documentation page
    plan = request.user.get_active_admin_plan()
    documentation_root = plan.get_translated_documentation_root_page()
    if not documentation_root:
        return
    for page in documentation_root.get_children():
        item = MenuItem(
            label=page.title,
            url=reverse('documentation', kwargs={'page_id': page.id}),
            icon_name='help',
        )
        items.append(item)


@hooks.register('register_icons')
def register_icons(icons):
    # Only the names that Wagtail doesn't have. The icons themselves are chosen in `admin_site.tabler_icons`.
    basenames = [
        'kausal-accessibility',
        'kausal-action',
        'kausal-attribute',
        'kausal-calculation',
        'kausal-cards',
        'kausal-category',
        'kausal-causal-chain',
        'kausal-client',
        'kausal-common-category',
        'kausal-common-indicator',
        'kausal-comparison',
        'kausal-contact',
        'kausal-continuous',
        'kausal-dataset',
        'kausal-dependencies',
        'kausal-description',
        'kausal-dimension',
        'kausal-document-library',
        'kausal-features',
        'kausal-field-customization',
        'kausal-form-field',
        'kausal-hero',
        'kausal-identifier',
        'kausal-image-library',
        'kausal-indicator',
        'kausal-level',
        'kausal-map',
        'kausal-merge',
        'kausal-notification-settings',
        'kausal-organization',
        'kausal-outcome',
        'kausal-phase',
        'kausal-plan',
        'kausal-pledge',
        'kausal-progress',
        'kausal-quantity',
        'kausal-report',
        'kausal-report-template',
        'kausal-section',
        'kausal-site-settings',
        'kausal-spreadsheet',
        'kausal-status',
        'kausal-target',
        'kausal-tasks',
        'kausal-tree',
        'kausal-tree-map',
        'kausal-trend',
        'kausal-unit',
        'kausal-workflow-task',
        # These have a `fontawesome-` prefix because they used to come from Font Awesome.
        # It would be tempting to use `fa-` instead of `fontawesome-`, but the modeladmin package checks in
        # `ModelAdminMenuItem` and `GroupMenuItem` for this hard-coded prefix, and if it's there, it uses
        # CSS-classname-based icons for the menu items. This doesn't work anymore with newer versions of Wagtail.
        'fontawesome-bell',
        'fontawesome-bell-regular',
        'fontawesome-envelope-open-regular',
        'fontawesome-link-slash',
        'fontawesome-rotate-left',
        'fontawesome-chart-line',
        'fontawesome-chart-area',
        'fontawesome-chart-simple',
        'fontawesome-chart-pie',
        'fontawesome-bars-progress',
    ]
    return icons + [f'wagtailadmin/icons/{basename}.svg' for basename in basenames]


@hooks.register('insert_editor_js')
def hack_wagtail_rich_text_fields():
    # Wagtail's rich text editor doesn't care whether its form field is disabled. But it should!
    return mark_safe("""
        <script>
        $(function () {
            const wrapper = $('input[disabled] + * + .Draftail-Editor__wrapper');
            wrapper.find('*').attr('tabindex', '-1');
            wrapper.css('pointer-events', 'none');
            wrapper.parent().css('cursor', 'not-allowed');
        });
        </script>
        """)


@hooks.register('insert_editor_js')
def block_labels_js():
    return format_html('<script src="{}"></script>', static('admin_site/js/block-labels.js'))


@hooks.register('insert_editor_js')
def preserve_active_tab_on_save():
    """Copy the active tab hash into a hidden field so the backend can redirect back to it."""
    return mark_safe("""
        <script>
        $(function () {
            $('form').each(function () {
                var form = $(this);
                if (!form.find('input[name="_active_tab"]').length) {
                    form.append('<input type="hidden" name="_active_tab" value="">');
                }
                form.on('submit', function () {
                    form.find('input[name="_active_tab"]').val(window.location.hash);
                });
            });
        });
        </script>
        """)


# Registered with a high order so that it replaces Wagtail's own delete action in the bulk action
# registry, which keys on (app label, model, action type) and keeps the last registration.
hooks.register('register_bulk_action', PlanAwareSnippetDeleteBulkAction, order=1000)


# Imported at the end because wagtail.snippets triggers re-entrant hook
# discovery, and all hooks above must be registered before that happens.
from admin_site import built_in_field_customization_admin, wagtail_admin  # noqa: E402, F401
