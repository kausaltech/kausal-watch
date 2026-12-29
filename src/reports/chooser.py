from typing import TYPE_CHECKING

from django.utils.translation import gettext_lazy as _
from wagtail import hooks
from wagtail.search.backends import get_search_backend

from generic_chooser.views import ModelChooserMixin, ModelChooserViewSet
from generic_chooser.widgets import AdminChooser

from admin_site.scoped_choosers import ChosenFromOfferedObjectsMixin

from .models import Report, ReportType

if TYPE_CHECKING:
    from aplans.types import WatchAdminRequest


class ReportTypeChooserMixin(ChosenFromOfferedObjectsMixin[ReportType], ModelChooserMixin[ReportType]):
    request: WatchAdminRequest

    def get_unfiltered_object_list(self):
        plan = self.request.get_active_admin_plan()
        return ReportType.objects.filter(plan=plan)

    def get_object_list(self, search_term=None, **kwargs):
        objs = self.get_unfiltered_object_list()

        if search_term:
            search_backend = get_search_backend()
            objs = search_backend.autocomplete(search_term, objs)

        return objs

    def user_can_create(self, user):
        # Don't let users create report templates in the chooser
        return False


class ReportTypeChooserViewSet(ModelChooserViewSet):
    chooser_mixin_class = ReportTypeChooserMixin

    icon = 'kausal-report-template'
    model = ReportType
    page_title = _('Choose a report template')
    per_page = 30
    fields = ['name']


class ReportTypeChooser(AdminChooser):
    choose_one_text = _('Choose a report template')
    choose_another_text = _('Choose another report template')
    model = ReportType
    choose_modal_url_name = 'report_type_chooser:choose'


@hooks.register('register_admin_viewset')
def register_report_type_chooser_viewset():
    return ReportTypeChooserViewSet('report_type_chooser', url_prefix='report-type-chooser')


class ReportChooserMixin(ChosenFromOfferedObjectsMixin[Report], ModelChooserMixin[Report]):
    """Offer the completed reports of the active plan; in-progress data must not reach the public site."""

    request: WatchAdminRequest

    def get_unfiltered_object_list(self):
        plan = self.request.get_active_admin_plan()
        reports = Report.objects.filter(type__plan=plan, is_complete=True).select_related('type')
        return reports.order_by('type__name', '-start_date')

    def get_object_list(self, search_term=None, **kwargs):
        objs = self.get_unfiltered_object_list()

        if search_term:
            objs = objs.filter(name__icontains=search_term) | objs.filter(type__name__icontains=search_term)

        return objs

    def user_can_create(self, user):
        return False


class ReportChooserViewSet(ModelChooserViewSet):
    chooser_mixin_class = ReportChooserMixin

    icon = 'kausal-report'
    model = Report
    page_title = _('Choose a report')
    per_page = 30
    fields = ['name']


class ReportChooser(AdminChooser):
    choose_one_text = _('Choose a report')
    choose_another_text = _('Choose another report')
    model = Report
    choose_modal_url_name = 'report_chooser:choose'


@hooks.register('register_admin_viewset')
def register_report_chooser_viewset():
    return ReportChooserViewSet('report_chooser', url_prefix='report-chooser')
