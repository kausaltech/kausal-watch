from __future__ import annotations

from collections import OrderedDict
from typing import TYPE_CHECKING

from django import forms
from django.contrib.admin.utils import quote
from django.urls import path, reverse
from django.utils.translation import gettext, gettext_lazy as _, pgettext_lazy
from wagtail.admin.filters import WagtailFilterSet
from wagtail.admin.forms import WagtailAdminModelForm
from wagtail.admin.menu import MenuItem
from wagtail.admin.ui.tables import Column
from wagtail.admin.widgets.button import Button
from wagtail.coreutils import multigetattr
from wagtail.snippets.models import register_snippet
from wagtail.snippets.views.snippets import (
    DeleteView,
    IndexView,
    InspectView,
    SnippetViewSet,
)

import django_filters

from kausal_common.models.types import QS
from kausal_common.users import user_or_bust, user_or_none

from .models import UserFeedback
from .views import SetUserFeedbackProcessedView

if TYPE_CHECKING:
    from django.db.models.query import QuerySet
    from django.http.request import HttpRequest
    from wagtail.admin.ui.sidebar import MenuItem as MenuItemComponent

    from feedback.permissions import UserFeedbackPermissionPolicy


class UserFeedbackMenuItem(MenuItem):
    """Show a red dot on the icon when the plan has feedback that the user could mark as processed."""

    def is_shown(self, request: HttpRequest) -> bool:
        # Everyone may view the feedback, but Wagtail hides the item from users who can't add, change or delete it
        return True

    def has_unprocessed_feedback(self, request: HttpRequest) -> bool:
        user = user_or_bust(request.user)
        plan = user.get_active_admin_plan(required=False)
        # Others couldn't get rid of the dot
        if plan is None or not user.is_general_admin_for_plan(plan):
            return False
        return UserFeedback.objects.filter(plan=plan, is_processed=False).exists()

    def render_component(self, request: HttpRequest) -> MenuItemComponent:
        # The menu item is shared between requests, so change only the component
        component = super().render_component(request)
        if self.has_unprocessed_feedback(request):
            component.classname = f'{component.classname} sidebar-menu-item__link--attention'.strip()
            component.attrs = {**component.attrs, 'aria-label': _('User feedback (includes unprocessed feedback)')}
        return component


PROCESSED_LABEL = pgettext_lazy('status of user feedback', 'Processed')
UNPROCESSED_LABEL = pgettext_lazy('status of user feedback', 'Unprocessed')


class UserFeedbackFilterSet(WagtailFilterSet):
    # A boolean filter would have "Yes" and "No" instead of the texts of the badges
    is_processed = django_filters.ChoiceFilter(
        label=_('Status'),
        choices=(('false', UNPROCESSED_LABEL), ('true', PROCESSED_LABEL)),
        empty_label=_('All'),
        widget=forms.RadioSelect,
        method='filter_is_processed',
    )

    class Meta:
        model = UserFeedback
        fields = {'created_at': ['gte'], 'type': ['exact'], 'is_processed': ['exact']}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Translators: a filter of the list of user feedback, followed by a date
        self.filters['created_at__gte'].label = _('Created after')

    def filter_is_processed(self, queryset: QS[UserFeedback], name: str, value: str) -> QS[UserFeedback]:
        return queryset.filter(is_processed=value == 'true')


class ProcessedStatusColumn(Column):
    """Show as a badge whether the feedback has been processed."""

    cell_template_name = 'feedback/tables/processed_status_cell.html'

    def get_value(self, instance: UserFeedback):
        return PROCESSED_LABEL if instance.is_processed else UNPROCESSED_LABEL

    def get_cell_context_data(self, instance: UserFeedback, parent_context):
        context = super().get_cell_context_data(instance, parent_context)
        # Mark the feedback that causes the red dot in the menu
        user = user_or_bust(parent_context['request'].user)
        context['needs_attention'] = not instance.is_processed and instance.user_can_change_is_processed(user)
        return context


class UserFeedbackDeleteView(DeleteView[UserFeedback]):
    permission_policy: UserFeedbackPermissionPolicy  # type: ignore[assignment]

    def user_has_permission(self, permission: str) -> bool:
        user = user_or_none(self.request.user)
        if user is None:
            return False
        return self.permission_policy.user_has_permission_for_instance(user, permission, self.object)


class UserFeedbackInspectView(InspectView[UserFeedback]):
    # FIXME: in yet unreleased Wagtail 6.2.X this is the default, so this line
    # (and the whole class) can be deleted
    any_permission_required = ['add', 'change', 'delete', 'view']

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        for field in context['fields']:
            if field['value'] == '' or field['value'] is None:
                field['value'] = 'None'
        return context


class UserFeedbackIndexView(IndexView[UserFeedback, QS[UserFeedback]]):
    # FIXME: in yet unreleased Wagtail 6.2.X this is the default, so this line
    # can be deleted
    any_permission_required = ['add', 'change', 'delete', 'view']
    permission_policy: UserFeedbackPermissionPolicy  # type: ignore[assignment]
    set_user_feedback_processed_url_name = None
    set_user_feedback_unprocessed_url_name = None
    additional_fields_cache: list[str] | None = None

    @property
    def list_export(self) -> list[str]:
        """List of fields to export to a spreadsheet."""
        return [
            'created_at',
            'type',
            'action',
            'category',
            'pledge',
            'url',
            'name',
            'email',
            'is_processed',
            'comment',
        ] + self._get_additional_fields()

    @list_export.setter
    def list_export(self, value) -> None:
        # This setter is needed to be able to define list_export programmatically as property above
        pass

    @property
    def export_filename(self) -> str:
        """Filename given to the exported spreadsheet."""
        return f'{self.get_page_title()} - {user_or_bust(self.request.user).get_active_admin_plan()}'

    @export_filename.setter
    def export_filename(self, value) -> None:
        # This setter is needed to be able to define export_filename programmatically as property above
        pass

    def _get_additional_fields(self) -> list[str]:
        """Get a list of all user-defined additional fields of the feedback form present in the queryset."""
        if self.additional_fields_cache is not None:
            return self.additional_fields_cache

        additional_fields = []
        for feedback in self.get_queryset():
            if feedback.additional_fields is not None:
                additional_fields += feedback.additional_fields.keys()

        duplicates_removed = list(dict.fromkeys(additional_fields))
        self.additional_fields_cache = duplicates_removed
        return self.additional_fields_cache

    def to_row_dict(self, item: UserFeedback) -> OrderedDict[str, str]:
        """
        Override the default implementation from SpreadsheetExportMixin.

        Expands 'additional_fields' to individual columns in the exported spreadsheet.
        """
        row_dict: OrderedDict[str, str] = OrderedDict()

        for field in self.list_export:
            try:
                value = multigetattr(item, field)
            except AttributeError:
                # If the field is not an attribute of the feedback model, check if it's one of all additional fields.
                if field not in self._get_additional_fields():
                    raise

                # The field might still not exist in this particular item's additional_fields. Use N/A as a fallback.
                value = gettext('N/A')
                if item.additional_fields is not None:
                    value = item.additional_fields.get(field, _('N/A'))

            row_dict[field] = value

        return row_dict

    def get_edit_url(self, instance: UserFeedback):
        # When the view would normally point to edit view, direct to inspect view instead
        return self.get_inspect_url(instance)

    def get_user_feedback_processed_url(self, instance: UserFeedback):
        return reverse(self.set_user_feedback_processed_url_name, kwargs={'pk': quote(instance.pk)})

    def get_user_feedback_unprocessed_url(self, instance: UserFeedback):
        return reverse(self.set_user_feedback_unprocessed_url_name, kwargs={'pk': quote(instance.pk)})

    def set_processed_button(self, instance: UserFeedback):
        return Button(
            url=self.get_user_feedback_processed_url(instance),
            label=_('Mark as processed'),
            icon_name='check',
            attrs={'aria-label': _('Mark this user feedback as processed')},
            priority=25,
        )

    def set_unprocessed_button(self, instance: UserFeedback):
        return Button(
            url=self.get_user_feedback_unprocessed_url(instance),
            label=_('Mark as unprocessed'),
            icon_name='cross',
            attrs={'aria-label': _('Mark this user feedback as unprocessed')},
            priority=25,
        )

    def get_list_more_buttons(self, instance: UserFeedback):
        # Feedback can't be edited, so the item would open the same page as "Inspect" (see `get_edit_url()`)
        buttons = [button for button in super().get_list_more_buttons(instance) if button.icon_name != 'edit']

        # Hide delete button if user has no delete permission
        if not self.permission_policy.user_has_permission_for_instance(user_or_bust(self.request.user), 'delete', instance):
            buttons = [button for button in buttons if button.url != self.get_delete_url(instance)]

        # Do not add the feedback processing button if user lacks permissions
        if not self.permission_policy.user_has_permission_for_instance(
            user_or_bust(self.request.user), 'set_is_processed', instance
        ):
            return buttons

        # Add feedback processing button
        if instance.is_processed:
            process_button = self.set_unprocessed_button(instance)
        else:
            process_button = self.set_processed_button(instance)

        return [*buttons, process_button]


class UserFeedbackViewSet(SnippetViewSet[UserFeedback, WagtailAdminModelForm[UserFeedback]]):
    model = UserFeedback
    add_to_admin_menu = True
    icon = 'mail'
    menu_label = _('User feedback')
    menu_order = 240
    menu_item_class = UserFeedbackMenuItem
    list_display = [
        'created_at',
        'type',
        'action',
        'category',
        'pledge',
        'name',
        'comment',
        ProcessedStatusColumn('is_processed', label=_('Status')),
    ]
    filterset_class = UserFeedbackFilterSet
    inspect_view_enabled = True
    index_view_class = UserFeedbackIndexView
    delete_view_class = UserFeedbackDeleteView
    inspect_view_class = UserFeedbackInspectView
    set_user_feedback_processed_url_name = 'set_user_feedback_processed'
    set_user_feedback_unprocessed_url_name = 'set_user_feedback_unprocessed'

    @property
    def set_user_feedback_processed_view(self):
        return self.construct_view(SetUserFeedbackProcessedView, set_processed=True)

    @property
    def set_user_feedback_unprocessed_view(self):
        return self.construct_view(SetUserFeedbackProcessedView, set_processed=False)

    def get_common_view_kwargs(self, **kwargs):
        return super().get_common_view_kwargs(
            set_user_feedback_processed_url_name=self.get_url_name(self.set_user_feedback_processed_url_name),
            set_user_feedback_unprocessed_url_name=self.get_url_name(self.set_user_feedback_unprocessed_url_name),
            **kwargs,
        )

    def get_queryset(self, request: HttpRequest) -> QuerySet[UserFeedback, UserFeedback]:
        qs = self.model.objects.get_queryset()
        user = user_or_bust(request.user)
        plan = user.get_active_admin_plan()
        return qs.filter(plan=plan)

    def get_urlpatterns(self):
        urls = super().get_urlpatterns()
        set_user_feedback_processed_url = path(
            f'{self.set_user_feedback_processed_url_name}/<str:pk>/',
            view=self.set_user_feedback_processed_view,
            name=self.set_user_feedback_processed_url_name,
        )
        set_user_feedback_unprocessed_url = path(
            f'{self.set_user_feedback_unprocessed_url_name}/<str:pk>/',
            view=self.set_user_feedback_unprocessed_view,
            name=self.set_user_feedback_unprocessed_url_name,
        )
        return [*urls, set_user_feedback_processed_url, set_user_feedback_unprocessed_url]


register_snippet(UserFeedbackViewSet)
