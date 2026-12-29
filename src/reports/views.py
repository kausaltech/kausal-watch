from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

from django.contrib import messages
from django.contrib.admin.utils import unquote
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import IntegerField
from django.db.models.functions import Cast
from django.http import Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.formats import date_format
from django.utils.functional import cached_property
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext_lazy as _
from django.views.generic import TemplateView, View
from wagtail.admin.views.generic.base import BaseObjectMixin, WagtailAdminTemplateMixin

import sentry_sdk

from kausal_common.auth.tokens import authenticate_from_authorization_header
from kausal_common.users import user_or_bust

from actions.models import Action, Plan
from content.terms import term_gettext

from .blocks.report_comparison_block import comparable_fields
from .export import export_dashboard_report_for_plan
from .models import ActionListPageNotFoundError, ActionSnapshot, Report, ReportType
from .submissions import get_action_submissions, user_can_submit_action
from .utils import report_label

if TYPE_CHECKING:
    from django.http import HttpRequest

    from indicators.models import Indicator

ALLOWED_EXPORT_FORMATS = {'xlsx', 'csv'}
ALL_FIELDS = 'all'


class MarkActionAsCompleteView(WagtailAdminTemplateMixin, TemplateView):
    """Submit an action to a report, resubmit it, or undo the submission, after a confirmation."""

    complete = True
    # Replace an earlier submission (`complete` stays True: the action ends up submitted)
    resubmit = False
    template_name = 'reports/submit_action_confirmation.html'
    header_icon = 'kausal-action'
    index_url_name: str | None = None
    action: Action
    report: Report

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        self.action = get_object_or_404(Action, pk=unquote(str(kwargs['action_pk'])))
        self.report = get_object_or_404(Report, pk=unquote(str(kwargs['report_pk'])))

    @cached_property
    def index_url(self) -> str:
        assert self.index_url_name is not None
        return reverse(self.index_url_name)

    def get_page_title(self):
        if self.resubmit:
            # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
            return term_gettext('Resubmit to report', self.action.plan)
        if self.complete:
            # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
            return term_gettext('Submit to report', self.action.plan)
        # Translators: no word for "action" on purpose, as plans use their own word.
        return _('Undo submission')

    def submitted_at(self) -> str | None:
        """Return the date of the submission that a resubmission replaces, formatted for display."""
        submitted_at = self.action.submitted_at_for_report(self.report)
        if submitted_at is None:
            return None
        return date_format(timezone.localtime(submitted_at), 'DATE_FORMAT')

    def check_action_permitted(self, user):
        return user_can_submit_action(user, self.action, self.report)

    @method_decorator(login_required)
    def dispatch(self, request, *args, **kwargs):
        if not self.check_action_permitted(request.user):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def get_meta_title(self):
        if self.resubmit:
            # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
            msg = term_gettext('[[action]] %(action)s: confirm resubmitting to report %(report)s', self.action.plan)
        elif self.complete:
            # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
            msg = term_gettext('[[action]] %(action)s: confirm submitting to report %(report)s', self.action.plan)
        else:
            # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
            msg = term_gettext('[[action]] %(action)s: confirm undoing the submission to report %(report)s', self.action.plan)
        return msg % {'action': self.action, 'report': report_label(self.report)}

    def confirmation_message(self):
        params = {'action': self.action, 'report': report_label(self.report)}
        if self.resubmit:
            msg = term_gettext(
                # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
                "[[action]] '%(action)s': resubmit to the report '%(report)s'? This replaces the submission from %(date)s "
                'with the current data.',
                self.action.plan,
            )
            return msg % {**params, 'date': self.submitted_at()}
        if self.complete:
            # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
            msg = term_gettext("[[action]] '%(action)s': submit to the report '%(report)s'?", self.action.plan)
        else:
            # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
            msg = term_gettext("[[action]] '%(action)s': undo the submission to the report '%(report)s'?", self.action.plan)
        return msg % params

    def get_frozen_indicators(self) -> list[Indicator]:
        """Return the indicators whose current data the submission captures, as `Report.freeze_indicators_of_action` does."""
        indicators = self.report.get_indicators_to_freeze().filter(related_actions__action=self.action)
        return list(indicators.select_related('latest_value', 'unit').order_by('name'))

    @cached_property
    def next_url(self) -> str | None:
        """Return the page that asked for the confirmation, such as the report's submissions, if it is on this site."""
        next_url = self.request.POST.get('next') or self.request.GET.get('next')
        if next_url and url_has_allowed_host_and_scheme(
            next_url, allowed_hosts={self.request.get_host()}, require_https=self.request.is_secure()
        ):
            return next_url
        return None

    @property
    def return_url(self) -> str:
        """Return where to go after confirming or cancelling: the page that asked, or else the action list."""
        return self.next_url or self.index_url

    def has_unpublished_changes(self) -> bool:
        """Return whether the action has changes, e.g. waiting for approval, that the submission leaves out."""
        return bool(self.action.plan.features.enable_moderation_workflow and self.action.has_unpublished_changes)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.complete:
            context['frozen_indicators'] = self.get_frozen_indicators()
            context['has_unpublished_changes'] = self.has_unpublished_changes()
        return context

    def post(self, request, *args, **kwargs):
        try:
            if self.resubmit:
                self.action.resubmit_for_report(self.report, self.request.user)
            elif self.complete:
                self.action.mark_as_complete_for_report(self.report, self.request.user)
            else:
                self.action.undo_marking_as_complete_for_report(self.report, self.request.user)
        except ValueError as e:
            messages.error(request, str(e))
            return redirect(self.return_url)
        if self.resubmit:
            # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
            msg = term_gettext("[[action]] '%(action)s' has been resubmitted to the report '%(report)s'.", self.action.plan)
        elif self.complete:
            # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
            msg = term_gettext("[[action]] '%(action)s' has been submitted to the report '%(report)s'.", self.action.plan)
        else:
            msg = term_gettext(
                # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
                "[[action]] '%(action)s': the submission to the report '%(report)s' has been undone.",
                self.action.plan,
            )
        messages.success(request, msg % {'action': self.action, 'report': report_label(self.report)})
        return redirect(self.return_url)


class DownloadReportView(BaseObjectMixin[Report], View):
    model = Report

    def get_base_object_queryset(self):
        plan = user_or_bust(self.request.user).get_active_admin_plan()
        return Report.objects.filter(type__plan=plan)

    def get(self, request, *args, **kwargs):
        exporter = self.object.get_xlsx_exporter(user=request.user)
        output = exporter.generate_xlsx()
        response = HttpResponse(
            output,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = f'attachment; filename="{exporter.get_filename()}"'
        return response


class MarkReportAsCompleteView(BaseObjectMixin[Report], WagtailAdminTemplateMixin, TemplateView):
    model = Report
    report: Report
    complete = True
    template_name = 'reports/mark_report_as_complete_confirmation.html'
    index_url_name: ClassVar[str | None] = None

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        self.report = self.object

    def get_page_title(self):
        if self.complete:
            return _('Mark report as complete')
        return _('Undo marking report as complete')

    def check_action_permitted(self, user):
        return user.is_general_admin_for_plan(self.report.type.plan)

    def dispatch(self, request, *args, **kwargs):
        if not self.check_action_permitted(request.user):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def get_meta_title(self):
        if self.complete:
            msg = _('Confirm marking report %(report)s as complete')
        else:
            msg = _('Confirm undoing marking report %(report)s as complete')
        return msg % {'report': self.report}

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.complete:
            context.update(self.get_completion_context())
        else:
            action_ids = (
                ActionSnapshot.objects
                .filter(report=self.report, created_explicitly=False)
                .annotate(action_id=Cast('action_version__object_id', output_field=IntegerField()))
                .values_list('action_id')
            )
            context['affected_actions'] = Action.objects.filter(id__in=action_ids)
        return context

    def get_completion_context(self) -> dict[str, Any]:
        """
        Return what completing the report captures.

        Actions not yet submitted are captured with their current data. On moderated plans, that is their published
        version, and a submitted action may also have changes waiting for approval that its submission does not include.
        """
        submissions = get_action_submissions(self.report)
        moderated = self.report.type.plan.features.enable_moderation_workflow
        return {
            'action_count': len(submissions),
            'unsubmitted': [submission for submission in submissions if submission.submitted_at is None],
            'submitted_count': sum(1 for submission in submissions if submission.submitted_at is not None),
            'moderated': moderated,
            'submitted_with_pending_changes': [
                submission
                for submission in submissions
                if moderated and submission.submitted_at is not None and submission.action.has_unpublished_changes
            ],
        }

    def post(self, request, *args, **kwargs):
        user = user_or_bust(self.request.user)
        try:
            if self.complete:
                self.report.mark_as_complete(user)
            else:
                self.report.undo_marking_as_complete(user)
        except ValueError as e:
            messages.error(request, str(e))
            return redirect(self.index_url)
        if self.complete:
            msg = _("Report '%(report)s' has been marked as complete.")
        else:
            msg = _("Report '%(report)s' is no longer marked as complete.")
        messages.success(request, msg % {'report': self.report})
        return redirect(self.index_url)

    @cached_property
    def index_url(self):
        assert self.index_url_name is not None
        # Reports are only listed by report template, so return to the listing of this report's template
        return f'{reverse(self.index_url_name)}?report_type={self.report.type_id}'


def export_report_view(request, plan_identifier):
    # The public UI downloads the export through its own server with the ID token it holds, because
    # the backend session cookie may be missing, expired or for another user.
    authorization = request.headers.get('Authorization')
    if authorization:
        token_auth = authenticate_from_authorization_header(authorization, 'rest-api', request.build_absolute_uri())
        if token_auth.user is None or not token_auth.user.is_active:
            return HttpResponse('Invalid or expired token.', status=401, content_type='text/plain')
        request.user = token_auth.user

    format = request.GET.get('format', 'xlsx')
    if format not in ALLOWED_EXPORT_FORMATS:
        return HttpResponseBadRequest(f'Invalid format. Allowed values: {", ".join(sorted(ALLOWED_EXPORT_FORMATS))}.')

    fields = request.GET.get('fields')
    if fields not in (None, ALL_FIELDS):
        return HttpResponseBadRequest(f'Invalid fields. Allowed value: {ALL_FIELDS}.')
    all_fields = fields == ALL_FIELDS

    plan = get_object_or_404(Plan, identifier=plan_identifier)
    if not plan.is_visible_for_user(request.user):
        raise Http404
    # Exporting every field is for the plan's own users, not for public visitors.
    if all_fields and not (request.user.is_authenticated and request.user.can_access_public_site(plan)):
        raise PermissionDenied

    # Possibly restrict which actions are included
    action_ids_param = request.GET.get('actions')
    action_ids: list[int] | None = None
    if action_ids_param is not None:
        try:
            # `if id` is there to handle [] correctly
            action_ids = [int(id) for id in action_ids_param.split(',') if id]
        except ValueError:
            return HttpResponseBadRequest('Invalid actions parameter. Must be a comma-separated list of integers.')

    try:
        output, filename = export_dashboard_report_for_plan(plan, format, request.user, action_ids, all_fields=all_fields)
    except ActionListPageNotFoundError as e:
        # A visible plan should always have an ActionListPage; if it doesn't, that's a
        # misconfiguration we want to learn about rather than serve a 500 to the user.
        sentry_sdk.capture_exception(e)
        raise Http404 from e
    content_type = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' if format == 'xlsx' else 'text/csv'
    response = HttpResponse(
        output,
        content_type=content_type,
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


class ReportFieldOptionsView(View):
    """List the fields a report comparison block can compare, for a template of a plan the user administers."""

    http_method_names = ['get']

    def get(self, request: HttpRequest) -> JsonResponse:
        # A page of another plan than the active one can be edited too, so allow any plan the user administers
        plans = user_or_bust(request.user).get_adminable_plans()
        try:
            report_type = ReportType.objects.get(plan__in=plans, pk=int(request.GET.get('report_type', '')))
        except ReportType.DoesNotExist, ValueError:
            raise Http404 from None
        return JsonResponse({'fields': [{'id': id_, 'label': label} for id_, label in comparable_fields(report_type)]})
