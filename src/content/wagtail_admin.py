from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.utils.translation import gettext_lazy as _
from modeltrans.translator import get_i18n_field
from wagtail.admin.panels import FieldPanel
from wagtail.snippets.models import register_snippet

from kausal_common.i18n.panels import TranslatedFieldPanel
from kausal_common.users import user_or_none

from admin_site.menu import PlanSpecificSingletonModelMenuItem
from admin_site.mixins import SuccessUrlEditPageMixin
from admin_site.utils import admin_req
from admin_site.viewsets import WatchEditView, WatchViewSet

from .models import SiteGeneralContent
from .term_admin import PlanTermsPanel, SiteGeneralContentForm, SiteSettingsObjectList

if TYPE_CHECKING:
    from wagtail.admin.panels import Panel

    from actions.models.plan import Plan
    from content.permissions import SiteGeneralContentPermissionPolicy


class SiteGeneralContentMenuItem(PlanSpecificSingletonModelMenuItem):
    def get_one_to_one_field(self, plan: Plan):
        return plan.general_content


class SiteGeneralContentEditView(SuccessUrlEditPageMixin, WatchEditView[SiteGeneralContent]):
    permission_policy: SiteGeneralContentPermissionPolicy

    def user_has_permission(self, permission):
        user = user_or_none(self.request.user)
        if user is None:
            return False
        return self.permission_policy.user_has_permission_for_instance(user, permission, self.object)


class SiteGeneralContentViewSet(WatchViewSet[SiteGeneralContent]):
    model = SiteGeneralContent
    edit_view_class = SiteGeneralContentEditView
    add_to_settings_menu = True
    icon = 'kausal-site-settings'
    menu_label = _('Site settings')
    menu_order = 502

    @property
    def panels(self):
        panels = [
            'site_title',
            'site_description',
            'owner_url',
            'owner_name',
            'official_name_description',
            'copyright_text',
            'creative_commons_license',
            'github_api_repository',
            'github_ui_repository',
            'action_term',
            'action_task_term',
            'organization_term',
            'indicator_term',
            'sitewide_announcement',
        ]

        i18n_field = get_i18n_field(self.model)
        assert i18n_field is not None
        i18n_fields = i18n_field.fields
        result: list[Panel[Any]] = []
        for panel in panels:
            if panel in i18n_fields:
                result.append(TranslatedFieldPanel(panel))
            else:
                result.append(FieldPanel(panel))
            if panel == 'indicator_term':
                result.append(PlanTermsPanel(heading=_('Custom terms')))

        return result

    def get_edit_handler(self):
        return SiteSettingsObjectList(self.panels, base_form_class=SiteGeneralContentForm).bind_to_model(self.model)

    def get_queryset(self, request):
        qs = self.model.objects.get_queryset()
        request = admin_req(request)
        plan = request.get_active_admin_plan()
        return qs.filter(plan=plan)

    def get_menu_item(self, order=None):
        return SiteGeneralContentMenuItem(self, order or self.menu_order)


register_snippet(SiteGeneralContentViewSet)
