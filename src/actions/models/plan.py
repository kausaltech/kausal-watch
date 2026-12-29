from __future__ import annotations

import logging
import re
import zoneinfo
from datetime import UTC, datetime, timedelta
from functools import cache
from typing import TYPE_CHECKING, Any, ClassVar, Self, cast
from urllib.parse import urlparse

import reversion
from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import AnonymousUser, Group
from django.contrib.contenttypes.fields import GenericRelation
from django.contrib.postgres.fields import ArrayField
from django.core import management
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator, URLValidator
from django.db import models, transaction
from django.db.models import Count, F, Min, Q
from django.db.models.aggregates import Max
from django.db.models.functions import Cast, Length, Substr
from django.utils import timezone, translation
from django.utils.formats import date_format
from django.utils.functional import cached_property
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy as _, pgettext_lazy
from modelcluster.fields import ParentalKey
from modelcluster.models import ClusterableModel
from modeltrans.fields import TranslationField
from modeltrans.manager import MultilingualQuerySet
from wagtail.models import Collection, Page, Site, WorkflowTask
from wagtail.models.i18n import Locale

import sentry_sdk
from django_countries.fields import CountryField
from modelsearch import index
from wagtail_color_panel.fields import ColorField
from wagtail_localize.operations import TranslationCreator

from kausal_common.i18n.helpers import convert_language_code, get_default_language, get_supported_languages
from kausal_common.models.language import ModelWithPrimaryLanguage
from kausal_common.models.permissions import PermissionedModel, PermissionedQuerySet
from kausal_common.models.types import MLModelManager
from kausal_common.users import user_or_none

from aplans.utils import (
    ChoiceArrayField,
    IdentifierField,
    OrderedModel,
    PlanRelatedModelWithRevision,
    RestrictedVisibilityModel,
    get_default_country,
    matches_hostname_pattern,
)

from actions.permission_policy import PlanPermissionPolicy
from content.terms import PLURAL, Concept, admin_term_gettext_lazy, term_gettext
from indicators.models import Indicator, IndicatorLevel, RelatedIndicator
from orgs.models import Organization
from people.models import Person
from search.models import SearchableModel

from .features import PlanFeatures

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise
    from wagtail.models import Task

    from django_countries.fields import Country
    from rich.repr import RichReprResult

    from kausal_common.models.types import FK, M2M, OneToOne, RevMany, RevManyQS, RevManyToMany, RevOne
    from kausal_common.users import UserOrAnon

    from aplans.graphql_types import WorkflowStateEnum
    from aplans.schema_context import WatchGraphQLContext
    from aplans.types import WatchAPIRequest, WatchRequest

    from actions.models.action import ActionQuerySet
    from actions.models.action_deps import ActionDependencyRole
    from actions.models.attributes import AttributeType
    from actions.models.category import CommonCategoryType
    from admin_site.models import Client, ClientPlan
    from content.models import PlanTerm, SiteGeneralContent
    from content.terms import TermForms
    from documentation.models import DocumentationRootPage
    from feedback.models import UserFeedback
    from indicators.models import IndicatorDimension, IndicatorLevelQuerySet
    from notifications.models import BaseTemplate, NotificationSettings
    from orgs.models import OrganizationPlanAdmin
    from pages.models import ActionListPage, PlanLink
    from reports.models import ReportType

    from .action import Action, ActionImplementationPhase, ActionStatus
    from .category import CategoryType
    from .pledge import Pledge, PledgeFormField


logger = logging.getLogger(__name__)


# Placeholder used in hostname patterns where country code is injected
COUNTRY_PLACEHOLDER = '<country>'


@cache
def get_timezones() -> list[tuple[str, str]]:
    return [(x, x) for x in sorted(zoneinfo.available_timezones(), key=str.lower)]


def _matches_any_wildcard_domain(domain: str, wildcard_domains: list[str]) -> bool:
    domain_lower = domain.lower()
    for wd in wildcard_domains:
        wd_lower = wd.lower()
        if COUNTRY_PLACEHOLDER in wd_lower:
            is_match, _ = matches_hostname_pattern(domain_lower, wd_lower, allow_shortened=True, placeholder=COUNTRY_PLACEHOLDER)
            if is_match:
                return True
        elif domain_lower == wd_lower:
            return True
    return False


def get_plan_identifier_from_wildcard_domain(
    hostname: str, request: WatchRequest | WatchGraphQLContext | None = None
) -> tuple[str, str] | tuple[None, None]:
    """
    Match the incoming hostname having a plan identifier + potential country code with a wildcard domain.

    Returns a tuple of (plan_identifier, matched wildcard domain)

    """
    from aplans.schema_context import WatchGraphQLContext

    # Get plan identifier from hostname for development and testing
    parts = hostname.split('.', maxsplit=1)
    if isinstance(request, WatchGraphQLContext):
        req_wildcards = request.wildcard_domains
    else:
        req_wildcards = getattr(request, 'wildcard_domains', None) or []
    wildcard_domains = (settings.HOSTNAME_PLAN_DOMAINS or []) + req_wildcards
    if len(parts) == 2 and _matches_any_wildcard_domain(parts[1], wildcard_domains):
        return (parts[0], parts[1])
    return (None, None)


def _get_all_wildcard_domains(
    request: WatchRequest | WatchGraphQLContext | None = None,
) -> list[str]:
    from aplans.schema_context import WatchGraphQLContext

    if isinstance(request, WatchGraphQLContext):
        req_wildcards = request.wildcard_domains
    else:
        req_wildcards = getattr(request, 'wildcard_domains', None) or []
    return (settings.HOSTNAME_PLAN_DOMAINS or []) + req_wildcards


def get_canonical_wildcard_hostname(
    hostname: str,
    plan: Plan,
    request: WatchRequest | WatchGraphQLContext | None = None,
) -> str | None:
    """If hostname uses wrong region for this plan, return the correct hostname."""
    if not plan.country:
        return None
    parts = hostname.split('.', maxsplit=1)
    if len(parts) != 2:
        return None
    identifier, domain = parts

    all_wildcard_domains = _get_all_wildcard_domains(request)

    for wd in all_wildcard_domains:
        if COUNTRY_PLACEHOLDER not in wd:
            continue
        is_match, matched_region = matches_hostname_pattern(domain, wd, allow_shortened=True, placeholder=COUNTRY_PLACEHOLDER)
        if is_match and matched_region:
            country = cast('Country', plan.country)
            assert country.code is not None
            plan_region = country.code.lower()
            if matched_region.lower() != plan_region:
                domain_parts = domain.split('.')
                pattern_parts = wd.split('.')
                for i, pp in enumerate(pattern_parts):
                    if pp == COUNTRY_PLACEHOLDER:
                        domain_parts[i] = plan_region
                        break
                return f'{identifier}.{".".join(domain_parts)}'
        elif is_match and matched_region is None:
            country = cast('Country', plan.country)
            assert country.code is not None
            plan_region = country.code.lower()
            domain_parts = domain.split('.')
            pattern_parts = wd.split('.')
            wildcard_idx = pattern_parts.index(COUNTRY_PLACEHOLDER)
            domain_parts.insert(wildcard_idx, plan_region)
            return f'{identifier}.{".".join(domain_parts)}'
    return None


def get_page_translation(page: Page, fallback=True) -> Page:
    """Return translation of `page` in activated language, fall back to `page` by default."""
    language = translation.get_language()
    try:
        locale = Locale.objects.get(language_code__iexact=language)
        page = page.get_translation(locale)
    except Locale.DoesNotExist, Page.DoesNotExist:
        if not fallback:
            raise
    return page


class PlanQuerySet(PermissionedQuerySet['Plan'], MultilingualQuerySet['Plan']):
    if TYPE_CHECKING:

        @classmethod
        def as_manager(cls) -> PlanManager: ...  # type: ignore[override]

    def for_hostname(self, hostname: str, request: WatchAPIRequest | WatchGraphQLContext | None = None) -> Self:
        hostname = hostname.lower()
        plan_domains = PlanDomain.objects.filter(hostname=hostname)
        lookup = Q(id__in=plan_domains.values_list('plan'))
        # Get plan identifier from hostname for development and testing
        identifier, _ = get_plan_identifier_from_wildcard_domain(hostname, request=request)
        if identifier:
            lookup |= Q(identifier=identifier)
        return self.filter(lookup)

    def by_id_or_identifier(self, id_or_identifier: str) -> Self:
        """Get a plan by id or identifier."""
        if id_or_identifier.isnumeric():
            return self.filter(pk=id_or_identifier)
        return self.filter(identifier=id_or_identifier)

    def live(self):
        return self.filter(published_at__isnull=False, archived_at__isnull=True, is_active=True)

    def user_has_staff_role_for(self, user: UserOrAnon):
        from actions.models.action import Action

        if not user.is_authenticated or not user.is_staff:
            return self.none()
        staff_actions = Action.objects.get_queryset().user_has_staff_role_for(user).values_list('plan').distinct()
        # FIXME: Add indicators
        return self.filter(id__in=staff_actions)

    def in_hierarchy_order(self) -> Self:
        """Order top-level plans first and children in their manual order, then by creation time."""
        return self.order_by(F('parent_id').asc(nulls_first=True), F('order').asc(nulls_last=True), 'created_at')

    def visible_for_user(self, user: UserOrAnon | None) -> PlanQuerySet:
        """Filter by visibility using permission policy."""
        if user is None:
            user = AnonymousUser()
        return self.model.permission_policy().filter_by_perm(self, user, 'view')


if TYPE_CHECKING:
    _PlanManager = models.Manager.from_queryset(PlanQuerySet)

    class PlanManager(MLModelManager['Plan', PlanQuerySet], _PlanManager): ...  # pyright: ignore

    del _PlanManager
else:
    PlanManager = MLModelManager.from_queryset(PlanQuerySet)


def translation_key(field_name: str, language: str) -> str:
    """
    Return the key under which a model's `i18n` stores the translation of `field_name` into `language`.

    `language` may be given in any spelling `convert_language_code()` accepts, such as a plan's 'de-CH'.
    """
    return f'{field_name}_{convert_language_code(language, "modeltrans")}'


def help_text_with_default_disclaimer(help_text, default_value=None):
    """Format lazily a help text with the default value injected for clarity if one is available."""

    disclaimer = _('If you leave this blank the application will use the default value')
    if default_value:
        return format_lazy(
            '{help_text} {disclaimer} {default_value}.',
            help_text=help_text,
            disclaimer=disclaimer,
            default_value=default_value,
        )
    return format_lazy(
        '{help_text} {disclaimer}.',
        help_text=help_text,
        disclaimer=disclaimer,
    )


class UsageStatus(models.TextChoices):
    CUSTOMER_USE = 'customer_use', _('Customer use')
    SALES = 'sales', _('Sales and demos')
    DEVELOPMENT = 'development', _('Internal testing, training, development or other non-public use')
    CUSTOMER_OFFBOARDING = 'customer_offboarding', _('Offboarding in progress')
    NOT_IN_USE = 'not_in_use', _('Not in use currently')
    DEPRECATED = 'deprecated', _('Deprecated, should be deleted')


@reversion.register(
    follow=[
        'action_statuses',
        'action_implementation_phases',  # fixme
    ]
)
class Plan(ClusterableModel, ModelWithPrimaryLanguage, PermissionedModel, SearchableModel[PlanQuerySet]):
    """
    The Action Plan under monitoring.

    Most information in this service is linked to a Plan.
    """

    DEFAULT_ACTION_DAYS_UNTIL_CONSIDERED_STALE = 180
    # permission_policy() is the API policy; Wagtail keeps its default policy for plans
    register_wagtail_permission_policy: ClassVar[bool] = False
    DEFAULT_ACTION_UPDATE_TARGET_INTERVAL = 30
    DEFAULT_ACTION_UPDATE_ACCEPTABLE_INTERVAL = 60
    MAX_ACTION_DAYS_UNTIL_CONSIDERED_STALE = 730

    name = models.CharField(
        max_length=100,
        verbose_name=_('name'),
        help_text=_('The official plan name in full form'),
    )
    identifier = IdentifierField(
        unique=True,
        help_text=_(
            'A unique identifier for the plan used internally to distinguish between plans. '
            + 'This becomes part of the site URL used during onboarding. '
            + 'Use lowercase letters and dashes.',
        ),
    )
    short_name = models.CharField(
        max_length=50,
        verbose_name=_('short name'),
        null=True,
        blank=True,
        help_text=_('A shorter version of the plan name'),
    )
    short_identifier = models.CharField(
        max_length=3,
        null=True,
        blank=True,
        verbose_name=_('short identifier'),
        help_text=_('A unique short identifier for the plan to be shown in the UI. Could be, e.g., a number or an abbreviation.'),
    )

    version_name = models.CharField(
        max_length=100,
        blank=True,
        verbose_name=_('version name'),
        help_text=_('If this plan has multiple versions, name of this version'),
    )
    image = models.ForeignKey(
        'images.AplansImage',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    published_at = models.DateTimeField(null=True, blank=True, verbose_name=_('published at'))
    # The single gate on who may read this plan, applied wherever a plan is read: GraphQL by
    # hostname or identifier, REST, search and exports. It is independent of `published_at`,
    # which says only whether the production surface has been switched on.
    #
    # The vocabulary is shared with `RestrictedVisibilityModel`, which gives indicators and
    # attribute types the same two states one level down. That mixin defaults to PUBLIC and
    # filters objects within a plan the viewer can already reach; this field gates the plan
    # itself and so defaults to INTERNAL, which is why the choices are reused but the mixin
    # is not inherited.
    visibility = models.CharField(
        max_length=20,
        choices=RestrictedVisibilityModel.VisibilityState.choices,
        default=RestrictedVisibilityModel.VisibilityState.INTERNAL,
        # Also in the database, so that pods on the previous release can still create plans
        # while a rollout is under way; see migration 0193.
        db_default=RestrictedVisibilityModel.VisibilityState.INTERNAL,
        verbose_name=_('visibility'),
        help_text=_(
            'Internal: only signed-in users who have been granted access to this plan can view it. '
            'Public: anyone can view it, without signing in.',
        ),
    )
    archived_at = models.DateTimeField(null=True, blank=True, editable=False, verbose_name=_('archived at'))

    usage_status = models.CharField(
        max_length=30,
        choices=UsageStatus.choices,
        default=UsageStatus.CUSTOMER_USE,
        verbose_name=_('Usage status'),
        help_text=_(
            'If unsure, use the default value representing customer use. For statistical purposes specify '
            'what the plan will be used for in order to differentiate between plans actually in '
            'use by customers and those created for some other reason.',
        ),
    )
    exclude_from_search = models.BooleanField(
        default=False,
        verbose_name=_('exclude from search'),
        help_text=_('Should information related to the plan be excluded from search results?'),
    )

    site_url = models.URLField(
        blank=True,
        null=True,
        verbose_name=_('site URL'),
        validators=[URLValidator(('http', 'https'))],
    )
    actions_locked = models.BooleanField(
        default=False,
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        verbose_name=admin_term_gettext_lazy('[[action:pl]] locked'),
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        help_text=admin_term_gettext_lazy('Can new [[action:pl]] be added and the official metadata edited?'),
    )
    organization: FK[Organization] = models.ForeignKey(
        Organization,
        related_name='plans',
        on_delete=models.PROTECT,
        verbose_name=_('organization'),
        help_text=_('The main organization for the plan'),
    )

    general_admins = models.ManyToManyField['Person', 'GeneralPlanAdmin'](
        Person,
        blank=True,
        related_name='general_admin_plans',
        through='actions.GeneralPlanAdmin',
        verbose_name=_('general administrators'),
        help_text=_('Persons that can modify everything related to the action plan'),
    )

    site: OneToOne[Site | None] = models.OneToOneField(
        Site,
        null=True,
        on_delete=models.SET_NULL,
        editable=False,
        related_name='plan',
    )
    root_collection: OneToOne[Collection | None] = models.OneToOneField(
        Collection,
        null=True,
        on_delete=models.PROTECT,
        editable=False,
        related_name='plan',
    )
    admin_group = models.OneToOneField(
        Group,
        null=True,
        on_delete=models.PROTECT,
        editable=False,
        related_name='admin_for_plan',
    )
    contact_person_group = models.OneToOneField(
        Group,
        null=True,
        on_delete=models.PROTECT,
        editable=False,
        related_name='contact_person_for_plan',
    )

    other_languages: ChoiceArrayField[list[str]] = ChoiceArrayField(
        models.CharField(max_length=8, choices=get_supported_languages(), default=get_default_language),
        default=list,
        blank=True,
    )
    accessibility_statement_url = models.URLField(
        blank=True,
        null=True,
        verbose_name=_('Link to accessibility statement'),
    )
    # The database defaults keep plan inserts from pods of the previous release working during the rollout.
    access_request_contact_email = models.EmailField(
        blank=True,
        db_default='',
        verbose_name=_('Contact email for access requests'),
        help_text=_('Where people whose access request was not approved can ask for more information.'),
    )
    # Nullable rather than a database default: modeltrans copies a db_default onto its virtual
    # per-language fields, which have no column, and inserts then fail.
    access_request_eligibility_text = models.TextField(
        blank=True,
        null=True,
        verbose_name=_('Who may be given access'),
        help_text=_(
            'Shown to people requesting access, and in the email telling them their request was not approved. '
            'For example: "Access is only given to staff of the ministry."'
        ),
    )
    # Pledge account settings, used only when the plan offers accounts for community engagement. The links
    # are one per plan; the texts are translated, which is why they are nullable rather than having a
    # database default (see access_request_eligibility_text).
    pledge_feedback_enabled = models.BooleanField(
        default=True,
        db_default=True,
        verbose_name=_('Ask for feedback on pledges'),
        help_text=_('Show a rating scale and comment form at the bottom of each pledge page.'),
    )
    pledge_terms_url = models.URLField(
        blank=True,
        null=True,
        verbose_name=_('Link to terms of use for pledge accounts'),
        help_text=_('People must accept these terms when they create an account. Required before accounts can be offered.'),
    )
    pledge_privacy_url = models.URLField(
        blank=True,
        null=True,
        verbose_name=_('Link to privacy notice for pledge accounts'),
        help_text=_('Linked next to the terms of use when people create an account.'),
    )
    pledge_account_title = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        verbose_name=_('Account invitation title'),
        help_text=_('Shown when people are invited to create an account. Leave empty to use "Create an account".'),
    )
    pledge_account_description = models.TextField(
        blank=True,
        null=True,
        verbose_name=_('Account invitation text'),
        help_text=_('Shown below the title. Leave empty to use "Save your pledges and come back to track your progress."'),
    )
    pledge_marketing_consent_label = models.CharField(
        max_length=300,
        blank=True,
        null=True,
        verbose_name=_('Marketing consent label'),
        help_text=_(
            'Label of an optional checkbox for agreeing to receive updates from the plan. '
            'Leave empty to not ask for marketing consent.'
        ),
    )
    external_feedback_url = models.URLField(
        blank=True,
        null=True,
        verbose_name=_('Link to external feedback form'),
        help_text=_(
            "If not empty, the system's built-in user feedback feature will be replaced by "
            'a link to an external feedback form available at this web address.',
        ),
    )

    uses_wagtail = models.BooleanField(default=True)
    statuses_updated_manually = models.BooleanField(default=False)
    theme_identifier: IdentifierField[str | None] = IdentifierField(verbose_name=_('Theme identifier'), null=True, blank=True)

    related_organizations: models.ManyToManyField[Organization, Organization] = models.ManyToManyField(
        Organization,
        blank=True,
        related_name='related_plans',
        through='actions.PlanRelatedOrganizationsThrough',
    )
    related_plans: models.ManyToManyField[Plan, Plan] = models.ManyToManyField('self', blank=True)
    parent: FK[Plan | None] = models.ForeignKey(
        'self',
        verbose_name=pgettext_lazy('plan', 'parent'),
        blank=True,
        null=True,
        related_name='children',
        on_delete=models.SET_NULL,
    )
    order = models.PositiveIntegerField(null=True, blank=True, editable=False)
    common_category_types: M2M[CommonCategoryType] = models.ManyToManyField(
        'actions.CommonCategoryType',
        blank=True,
        related_name='plans',
        through='actions.PlanCommonCategoryTypesThrough',
    )

    primary_action_classification = models.OneToOneField(
        # null=False would be nice, but we need to avoid on_delete=CASCADE and use on_delete=SET_NULL instead
        'actions.CategoryType',
        blank=False,
        null=True,
        on_delete=models.SET_NULL,
        related_name='primary_classification_for_plan',
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        verbose_name=admin_term_gettext_lazy('Primary classification ([[action:pl]])'),
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        help_text=admin_term_gettext_lazy('Used for primary navigation and to group [[action:pl]]'),
    )
    secondary_action_classification = models.OneToOneField(
        'actions.CategoryType',
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        related_name='secondary_classification_for_plan',
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        verbose_name=admin_term_gettext_lazy('Secondary classification ([[action:pl]])'),
        # Translators: no word for "action" on purpose, as plans use their own word.
        help_text=_(
            # Translators: no word for "action" on purpose, as plans use their own word.
            'Leave empty unless specifically required. Filters based on this category are displayed '
            'more prominently than filters of other categories.',
        ),
    )

    action_days_until_considered_stale = models.PositiveIntegerField(
        null=True,
        blank=True,
        validators=[MaxValueValidator(MAX_ACTION_DAYS_UNTIL_CONSIDERED_STALE)],
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        verbose_name=admin_term_gettext_lazy('Days until [[action:pl]] are considered stale'),
        help_text=help_text_with_default_disclaimer(
            # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
            admin_term_gettext_lazy('[[action:pl]] not updated in this many days are considered stale.'),
            DEFAULT_ACTION_DAYS_UNTIL_CONSIDERED_STALE,
        ),
    )

    settings_action_update_target_interval = models.PositiveIntegerField(
        null=True,
        blank=True,
        validators=[MaxValueValidator(365), MinValueValidator(1)],
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        verbose_name=admin_term_gettext_lazy('Target interval in days within which [[action:pl]] are updated'),
        help_text=help_text_with_default_disclaimer(
            admin_term_gettext_lazy(
                # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
                'A desirable time interval in days within which [[action:pl]] should be updated in the optimal case.'
            ),
            DEFAULT_ACTION_UPDATE_TARGET_INTERVAL,
        ),
    )
    settings_action_update_acceptable_interval = models.PositiveIntegerField(
        null=True,
        blank=True,
        validators=[MaxValueValidator(730), MinValueValidator(1)],
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        verbose_name=admin_term_gettext_lazy('Acceptable interval in days within which [[action:pl]] must be updated'),
        help_text=help_text_with_default_disclaimer(
            # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
            admin_term_gettext_lazy('A maximum time interval in days within which [[action:pl]] should always be updated.'),
            DEFAULT_ACTION_UPDATE_ACCEPTABLE_INTERVAL,
        ),
    )

    superseded_by: FK[Plan | None] = models.ForeignKey(
        'self',
        verbose_name=pgettext_lazy('plan', 'superseded by'),
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        related_name='superseded_plans',
        help_text=_('Set if this plan is superseded by another plan'),
    )
    copy_of: FK[Plan | None] = models.ForeignKey(
        'self',
        verbose_name=pgettext_lazy('plan', 'copy of'),
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        related_name='copies',
        help_text=_('Set if this plan has been created by copying another plan'),
    )
    timezone = models.CharField[str, str](max_length=64, choices=get_timezones, default='UTC')  # type: ignore[arg-type]
    country = CountryField()
    daily_notifications_triggered_at = models.DateTimeField(blank=True, null=True)

    kausal_paths_instance_uuid = models.CharField(
        blank=True,
        max_length=100,
        default='',
        verbose_name=_('Kausal Paths instance UUID'),
        help_text=_('UUID of the corresponding Kausal Paths instance for Kausal Paths integration'),
    )

    is_active = models.BooleanField(
        default=True,
        verbose_name=_('is active'),
        help_text=_('Inactive plans are only visible to superusers.'),
    )

    cache_invalidated_at = models.DateTimeField(auto_now=True)
    i18n = TranslationField(
        fields=[
            'name',
            'short_name',
            'version_name',
            'access_request_eligibility_text',
            'pledge_account_title',
            'pledge_account_description',
            'pledge_marketing_consent_label',
        ],
        default_language_field='primary_language_lowercase',
    )

    action_attribute_types: RevMany[AttributeType] = GenericRelation(  # type: ignore  # pyright: ignore[reportAssignmentType]
        to='actions.AttributeType',
        related_query_name='plan',
        content_type_field='scope_content_type',
        object_id_field='scope_id',
    )
    action_dependency_roles: RevMany[ActionDependencyRole]
    notification_base_template: RevOne[Plan, BaseTemplate]

    public_fields: ClassVar = [
        'id',
        'name',
        'short_name',
        'version_name',
        'identifier',
        'short_identifier',
        'image',
        'action_schedules',
        'actions',
        'category_types',
        'action_statuses',
        'indicator_levels',
        'action_impacts',
        'general_content',
        'impact_groups',
        'monitoring_quality_points',
        'scenarios',
        'primary_language',
        'other_languages',
        'accessibility_statement_url',
        'action_implementation_phases',
        'actions_locked',
        'organization',
        'related_plans',
        'theme_identifier',
        'parent',
        'children',
        'primary_action_classification',
        'secondary_action_classification',
        'superseded_by',
        'superseded_plans',
        'copy_of',
        'copies',
        'report_types',
        'external_feedback_url',
        'action_dependency_roles',
        'kausal_paths_instance_uuid',
        'is_active',
        'timezone',
        'country',
    ]

    search_fields = [
        index.SearchField('name'),
        index.FilterField('name'),
        index.FilterField('version_name'),
        index.FilterField('parent'),
        index.AutocompleteField('name'),
        index.AutocompleteField('identifier', boost=5),
        index.FilterField('organization'),
        index.FilterField('is_active'),
        index.FilterField('id'),
        index.RelatedFields(
            'organization',
            [
                index.SearchField('name'),
                index.AutocompleteField('name'),
            ],
        ),
    ]

    objects: ClassVar[PlanManager] = PlanManager()

    _site_created: bool
    wagtail_reference_index_ignore = True

    # Type annotations for related models
    action_implementation_phases: RevMany[ActionImplementationPhase]
    action_statuses: RevMany[ActionStatus]
    actions: RevManyQS[Action, ActionQuerySet]
    category_types: RevMany[CategoryType]
    children: RevMany[Plan]
    pledges: RevMany[Pledge]
    pledge_form_fields: RevMany[PledgeFormField]
    clients: RevMany[ClientPlan]
    copies: RevMany[Plan]
    documentation_root_pages: RevMany[DocumentationRootPage]
    domains: RevMany[PlanDomain]
    features: PlanFeatures
    general_content: RevOne[Plan, SiteGeneralContent]
    terms: RevMany[PlanTerm]
    notification_settings: RevOne[Plan, NotificationSettings]
    organization_plan_admins: RevMany[OrganizationPlanAdmin]
    report_types: RevMany[ReportType]
    superseded_plans: RevMany[Plan]
    user_feedbacks: RevMany[UserFeedback]
    impact_groups: RevMany[ImpactGroup]
    indicators: RevManyToMany[Indicator, IndicatorLevel]
    indicator_levels: RevManyQS[IndicatorLevel, IndicatorLevelQuerySet]
    links: RevMany[PlanLink]
    dimensions: RevMany[IndicatorDimension]

    organization_id: int
    id: int
    site_id: int | None
    parent_id: int | None
    name_i18n: str
    pledge_account_title_i18n: str | None
    pledge_account_description_i18n: str | None
    pledge_marketing_consent_label_i18n: str | None

    class Meta:
        verbose_name = _('plan')
        verbose_name_plural = _('plans')
        get_latest_by = 'created_at'
        ordering = ('created_at',)
        constraints = [
            models.UniqueConstraint(
                fields=['short_identifier', 'parent'],
                name='unique_short_identifier_within_parent',
            ),
            models.UniqueConstraint(
                fields=['short_identifier', 'organization'],
                condition=models.Q(parent__isnull=True),
                name='unique_short_identifier_for_top_level_plans',
            ),
            models.CheckConstraint(
                condition=~models.Q(country=''),
                name='plan_country_required',
            ),
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._site_created = False

    def __str__(self):
        return self.name

    @property
    def primary_client(self) -> Client | None:
        client_plan = self.clients.filter(is_primary=True).select_related('client').first()
        return client_plan.client if client_plan else None

    @property
    def primary_client_id(self) -> int | None:
        return self.clients.filter(is_primary=True).values_list('client_id', flat=True).first()

    def __rich_repr__(self):
        yield self.name
        if self.version_name:
            yield 'version_name', self.version_name
        yield 'identifier', self.identifier

    def get_last_action_identifier(self):
        return self.actions.order_by('order').values_list('identifier', flat=True).last()

    def get_plans(self):
        return [self]

    @cached_property
    def cached_actions(self):
        return self.actions.order_by('order')

    def clean(self):  # noqa: C901
        if self.primary_language in self.other_languages:
            raise ValidationError({'other_languages': _('Primary language must not be selected')})

        if self.pk is not None and self.supersession_makes_a_cycle():
            raise ValidationError({
                'superseded_by': _('A plan cannot be superseded by itself or by a plan that it supersedes.'),
            })

        if sum(1 for cp in self.clients.all() if cp.is_primary) > 1:
            raise ValidationError({'clients': _('Only one client can be marked as primary.')})

        for field in ['primary_action_classification', 'secondary_action_classification']:
            value = getattr(self, field)
            if value and value not in self.category_types.all():
                raise ValidationError({field: _('Category type must belong to plan')})

        if self.actions.exists() and self.primary_action_classification is None:
            raise ValidationError({
                'primary_action_classification': term_gettext(
                    # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
                    'You must create and choose a primary category type with which [[action:pl]] are classified.',
                    self,
                )
            })

        if self.secondary_action_classification and self.secondary_action_classification == self.primary_action_classification:
            raise ValidationError({
                'secondary_action_classification': _('Primary and secondary classification cannot be the same.')
            })

        if self.short_identifier:
            if self.parent:
                if (
                    Plan.objects
                    .filter(
                        parent=self.parent,
                        short_identifier=self.short_identifier,
                    )
                    .exclude(pk=self.pk)
                    .exists()
                ):
                    raise ValidationError({
                        'short_identifier': _(
                            'This short identifier is already in use within the parent plan.',
                        ),
                    })
            # Check uniqueness within organization for top-level plans
            elif (
                Plan.objects
                .filter(
                    organization=self.organization,
                    short_identifier=self.short_identifier,
                    parent__isnull=True,
                )
                .exclude(pk=self.pk)
                .exists()
            ):
                raise ValidationError({
                    'short_identifier': _(
                        'This short identifier is already in use for a top-level plan within this organization.',
                    ),
                })

    @property
    def root_page(self) -> Page:
        if self.site_id is None or self.site is None:
            raise Exception('Cannot get root page from plan without site')
        page: Page = self.site.root_page
        return page

    @classmethod
    def permission_policy(cls) -> PlanPermissionPolicy:
        return PlanPermissionPolicy(cls)

    def get_action_list_page(self, *, only_visible: bool = True) -> ActionListPage | None:
        """
        Return the plan's ActionListPage, or None if it has none.

        The page may be nested anywhere beneath the root page, not just a direct child.
        By default only a live, public page is returned; pass only_visible=False to also
        consider drafts and private pages (e.g. when editing in the admin).

        This is the canonical DB lookup. In a request context, prefer the cached
        `info.context.cache.for_plan(plan).action_list_page` to avoid extra queries.
        """
        from pages.models import ActionListPage

        if self.site_id is None or self.site is None:
            return None
        pages = self.root_page.get_descendants().type(ActionListPage)
        if only_visible:
            pages = pages.live().public()
        page = pages.specific().first()
        return cast('ActionListPage', page) if page is not None else None

    def get_translated_root_page(self, fallback=True) -> Page | None:
        """Return root page in activated language, fall back to default language by default."""
        if self.site_id is None:
            return None
        root = get_page_translation(self.root_page)
        return root

    def get_translated_documentation_root_page(self, fallback=True) -> Page | None:
        """
        Return documentation root page in activated language.

        If `fallback` is true, falls back to to the plan's primary language or, if this fails, to any language.
        """
        activated_language = translation.get_language()
        root_pages = {page.locale.language_code: page for page in self.documentation_root_pages.all()}
        try:
            return root_pages[activated_language]
        except KeyError:
            if not fallback:
                return None
        assert fallback
        try:
            return root_pages[self.primary_language]
        except KeyError:
            pass
        if root_pages:
            return next(iter(root_pages.values()))
        return None

    def get_if_visible(self, user):
        return self if self.is_visible_for_user(user) else None

    def create_default_site(self, hostname=None):
        if self.site is not None:
            return
        if hostname is None:
            hostname = self.default_hostname()
            if not hostname:
                raise ValueError(f"Cannot determine hostname for plan '{self.identifier}': no hostname plan domains configured")
        root_page = self.create_default_pages()
        site = Site(site_name=self.name, hostname=hostname, root_page=root_page)
        site.save()
        self._site_created = True
        self.site = site

    @staticmethod
    def _normalize_wagtail_language_codes(language_codes: list[str]) -> set[str]:
        return {convert_language_code(code, 'wagtail') for code in language_codes if code}

    def _get_plan_wagtail_language_codes(self) -> set[str]:
        return self._normalize_wagtail_language_codes([self.primary_language, *(self.other_languages or [])])

    def _sync_pledge_locale_copies_for_plan_languages(self) -> None:
        from actions.models.pledge import Pledge

        try:
            primary_locale = Pledge.get_locale_for_language_code(self.primary_language)
        except Locale.DoesNotExist as e:
            sentry_sdk.capture_exception(e)
            return
        source_pledges = Pledge.objects.filter(plan=self, locale=primary_locale)
        if not source_pledges.exists():
            source_ids = (
                Pledge.objects
                .filter(plan=self)
                .values('translation_key')
                .annotate(source_id=Min('id'))
                .values_list('source_id', flat=True)
            )
            source_pledges = Pledge.objects.filter(id__in=source_ids)

        for pledge in source_pledges:
            pledge.ensure_locale_copies()

    def _sync_attribute_type_languages(self, primary_language: str, other_languages: list[str]) -> None:
        """
        Give the attribute types of this plan the plan's languages.

        An attribute type keeps its own copy of the languages because modeltrans needs the default language on the
        model itself. The copy is taken when the attribute type is created, so it has to follow later changes.

        An attribute type's primary language is left alone: modeltrans reads the untranslated fields (of the attribute
        type, its choice options and its values) in that language, so changing it would mislabel existing content.
        Each attribute type gets the plan's other languages, with its own primary language swapped for the plan's if
        they differ.
        """
        from actions.models.attributes import AttributeType

        attribute_types = AttributeType.objects.get_queryset()
        attribute_types = attribute_types.for_plan_scope(self) | attribute_types.for_categories(self)
        plan_languages = [primary_language, *other_languages]
        at_primary_languages = attribute_types.values_list('primary_language', flat=True).distinct().order_by()
        for at_primary_language in set(at_primary_languages):
            at_other_languages = [lang for lang in plan_languages if lang != at_primary_language]
            (
                attribute_types
                .filter(primary_language=at_primary_language)
                .exclude(other_languages=at_other_languages)
                .update(other_languages=at_other_languages)
            )

    def save(self, *args, **kwargs):  # noqa: C901, PLR0912, PLR0915
        previous_language_codes: set[str] | None = None
        previous_language_data = None
        save_update_fields = kwargs.get('update_fields')
        if self.pk is not None:
            language_fields = {'primary_language', 'other_languages'}
            if save_update_fields is None or language_fields.intersection(set(save_update_fields)):
                previous_language_data = Plan.objects.filter(pk=self.pk).values('primary_language', 'other_languages').first()
                if previous_language_data is not None:
                    previous_language_codes = self._normalize_wagtail_language_codes(
                        [
                            previous_language_data['primary_language'],
                            *(previous_language_data['other_languages'] or []),
                        ],
                    )

        ret = super().save(*args, **kwargs)

        update_fields = []
        with transaction.atomic():
            collection = self.root_collection
            if collection is None:
                first_root = Collection.get_first_root_node()
                if first_root is None:
                    raise ValueError('Collection tree not properly initialized with root.')
                obj = first_root.add_child(name=self.name)
                self.root_collection = obj
                update_fields.append('root_collection')
            elif collection.name != self.name:
                collection.name = self.name
                collection.save(update_fields=['name'])
                parent = collection.get_parent()
                if parent is None:
                    raise ValueError('Invalid tree state')
                collection.move(parent, 'sorted-child')

        if self.site is not None and not self._site_created:
            # Synchronize site name, root page names
            self.site.site_name = self.name
            self.site.save()
            for language_code in (self.primary_language, *self.other_languages):
                with translation.override(language_code):
                    try:
                        root_page = self.get_translated_root_page()
                    except Locale.DoesNotExist, Page.DoesNotExist:
                        pass
                    else:
                        if root_page is not None:
                            root_page.title = self.name_i18n
                            root_page.draft_title = self.name_i18n
                            root_page.save()

        group_name = '%s admins' % self.name
        if self.admin_group is None:
            grp = Group.objects.create(name=group_name)
            self.admin_group = grp
            update_fields.append('admin_group')
        elif self.admin_group.name != group_name:
            self.admin_group.name = group_name
            self.admin_group.save()

        group_name = '%s contact persons' % self.name
        if self.contact_person_group is None:
            grp = Group.objects.create(name=group_name)
            self.contact_person_group = grp
            update_fields.append('contact_person_group')
        elif self.contact_person_group.name != group_name:
            self.contact_person_group.name = group_name
            self.contact_person_group.save()

        if update_fields:
            super().save(update_fields=update_fields)

        if previous_language_data is not None:
            # Use what was saved rather than the instance's values, which update_fields may have left out
            saved_language_data = Plan.objects.filter(pk=self.pk).values('primary_language', 'other_languages').get()
            if saved_language_data != previous_language_data:
                self._sync_attribute_type_languages(
                    saved_language_data['primary_language'],
                    saved_language_data['other_languages'] or [],
                )

        if previous_language_codes is not None:
            current_language_codes = self._get_plan_wagtail_language_codes()
            if current_language_codes != previous_language_codes:
                self._sync_pledge_locale_copies_for_plan_languages()

        return ret

    def get_site_notification_context(self):
        return dict(
            view_url=self.get_view_url(),
            title=self.general_content.site_title,
        )

    def get_term(self, concept: Concept, language: str | None = None) -> TermForms:
        """
        Return the plan's term for `concept` in `language` (default: the active language).

        A `PlanTerm` row for the language (or for its base language, e.g. 'de' for 'de-CH') wins;
        otherwise the plan's preset (`general_content.action_term` etc.) is used. Only rows for the
        plan's languages count: one left from a language the plan no longer has cannot be edited.
        """
        from content.models import SiteGeneralContent
        from content.terms import PRESET_FIELDS, base_language, normalize_language, preset_term

        language = normalize_language(language or translation.get_language() or self.primary_language)
        plan_languages = {normalize_language(lang) for lang in [self.primary_language, *(self.other_languages or [])]}
        rows = self._get_term_rows()
        row = next(
            (
                rows[(str(concept), candidate)]
                for candidate in (language, base_language(language))
                if candidate in plan_languages and (str(concept), candidate) in rows
            ),
            None,
        )
        if row is not None:
            return row.to_term_forms(language)
        try:
            preset = getattr(self.general_content, PRESET_FIELDS[concept])
        except SiteGeneralContent.DoesNotExist:
            preset = None
        return preset_term(concept, preset, language)

    def _get_term_rows(self) -> dict[tuple[str, str], PlanTerm]:
        from content.terms import normalize_language

        if self.pk is None:
            # An unsaved plan has no rows yet (`create_pages` runs before the plan is saved)
            return {}
        rows: dict[tuple[str, str], PlanTerm] | None = self.__dict__.get('_term_rows')
        if rows is None:
            rows = {(row.concept, normalize_language(row.language)): row for row in self.terms.all()}
            self.__dict__['_term_rows'] = rows
        return rows

    def clear_term_cache(self) -> None:
        self.__dict__.pop('_term_rows', None)
        prefetched = getattr(self, '_prefetched_objects_cache', None)
        if prefetched is not None:
            prefetched.pop('terms', None)

    def refresh_from_db(self, using=None, fields=None, from_queryset=None) -> None:
        super().refresh_from_db(using=using, fields=fields, from_queryset=from_queryset)
        self.clear_term_cache()

    def invalidate_cache(self):
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer

        logger.info('Invalidate cache for %s' % self)
        self.cache_invalidated_at = timezone.now()
        super().save(update_fields=['cache_invalidated_at'])
        channel_layer = get_channel_layer()
        if channel_layer is None:
            return
        async_to_sync(channel_layer.group_send)(
            'plan_cache_invalidations',
            {
                'type': 'plan.cache_invalidated',
                'plan_identifier': self.identifier,
                'invalidated_at': self.cache_invalidated_at.isoformat(),
            },
        )

    def create_default_pages(self):
        """
        For each language of the plan, create plan root page as well as subpages that should be always there.

        Return root page in primary language.
        """
        from pages.models import (
            AccessibilityStatementPage,
            ActionListPage,
            IndicatorListPage,
            PlanRootPage,
            PrivacyPolicyPage,
        )

        for language_code in [self.primary_language] + self.other_languages:
            if not Locale.objects.filter(language_code=language_code):
                Locale.objects.create(language_code=language_code)
        primary_locale = Locale.objects.get(language_code=self.primary_language)
        other_locales = [Locale.objects.get(language_code=language) for language in self.other_languages]
        translation_creator = TranslationCreator(user=None, target_locales=other_locales)

        # Create root page in primary language
        if self.site:
            primary_root_page = self.site.root_page.specific
        else:
            primary_root_page = PlanRootPage(
                title=self.name,
                slug=self.identifier,
                url_path='',
                locale=primary_locale,
            )
            cast('Page', Page.get_first_root_node()).add_child(instance=primary_root_page)

        # Create translations of root page
        translation_creator.create_translations(primary_root_page)
        for page in primary_root_page.get_translations():
            with translation.override(page.locale.language_code):
                page.draft_title = self.name_i18n
                page.title = self.name_i18n
                page.save(update_fields=['draft_title', 'title'])

        # Create subpages of root page
        def _dummy_function_so_makemessages_finds_strings():  # noqa: ANN202  # pyright: ignore[reportUnusedFunction]
            # This is never called
            _('Indicators')
            _('Privacy')
            _('Accessibility')

        subpages = [
            (ActionListPage, 'Actions', {'show_in_menus': True, 'show_in_footer': True}),
            (IndicatorListPage, 'Indicators', {'show_in_menus': True, 'show_in_footer': True}),
            (PrivacyPolicyPage, 'Privacy', {'show_in_additional_links': False}),
            (AccessibilityStatementPage, 'Accessibility', {'show_in_additional_links': False}),
        ]

        for page_model, title_en, kwargs in subpages:
            # Create page in primary language first
            try:
                primary_subpage = primary_root_page.get_children().type(page_model).get().specific
            except Page.DoesNotExist:
                with translation.override(self.primary_language):
                    if page_model is ActionListPage:
                        title = self.get_term(Concept.ACTION, self.primary_language).label(PLURAL)
                    else:
                        title = gettext(title_en)
                    primary_subpage = page_model(title=title, locale=primary_locale, **kwargs)
                    primary_root_page.add_child(instance=primary_subpage)

            # Create translations
            existing_locales = set(primary_subpage.get_translations().values_list('locale_id', flat=True))
            translation_creator.create_translations(primary_subpage)
            if page_model is ActionListPage:
                self._title_action_list_translations(primary_subpage, skip_locales=existing_locales)

        return primary_root_page

    def _title_action_list_translations(self, primary_page: ActionListPage, skip_locales: set[int]) -> None:
        """
        Give each new translation of the action list page the plan's term in its language.

        Translations in `skip_locales` existed before, and their titles may have been edited since.

        Translations start with the primary page's title, and Wagtail Localize publishes that revision
        when the transaction commits. So the new title gets its own revision, published after that one.
        It is also stored as the translation of the title segment, or Wagtail Localize would bring
        back the primary title the next time it syncs the translation.
        """
        from wagtail_localize.models import StringSegment, StringTranslation, TranslationSource
        from wagtail_localize.strings import StringValue

        source, _created = TranslationSource.get_or_create_from_instance(primary_page)
        title_segment = (
            StringSegment.objects.select_related('string', 'context').filter(source=source, context__path='title').first()
        )
        for page in primary_page.get_translations().exclude(locale_id__in=skip_locales):
            title = self.get_term(Concept.ACTION, page.locale.language_code).label(PLURAL)
            if page.title == title:
                continue
            page.draft_title = page.title = title
            page.save(update_fields=['draft_title', 'title'])
            transaction.on_commit(page.save_revision().publish)
            if title_segment is None:
                continue
            StringTranslation.objects.update_or_create(
                translation_of=title_segment.string,
                locale=page.locale,
                context=title_segment.context,
                defaults={
                    # Wagtail Localize keeps strings as HTML
                    'data': StringValue.from_plaintext(title).data,
                    'translation_type': StringTranslation.TRANSLATION_TYPE_MANUAL,
                },
            )

    def is_live(self):
        now = self.now_in_local_timezone()
        return self.published_at is not None and self.published_at <= now and self.archived_at is None

    class LiveState(models.TextChoices):
        """
        Whether the plan's site has launched.

        Named for the site rather than for publication, because `visibility` answers the other
        question in words — Public and Internal — and the two axes must not share a vocabulary.
        This used to be labelled Internal/Public/Scheduled, which collided with exactly that.
        """

        NOT_LIVE = 'not_live', _('Not live')
        LIVE = 'live', _('Live')
        SCHEDULED = 'scheduled', _('Scheduled')

    @property
    def live_state(self) -> LiveState:
        if self.published_at is None or self.archived_at is not None:
            return self.LiveState.NOT_LIVE
        now = timezone.now()
        if self.published_at > now:
            return self.LiveState.SCHEDULED
        return self.LiveState.LIVE

    @property
    def live_state_description(self) -> str:
        if self.published_at is None or self.archived_at is not None:
            return str(self.LiveState.NOT_LIVE.label)

        utc_time = self.published_at.astimezone(UTC)
        formatted_date = f'{date_format(utc_time, "SHORT_DATETIME_FORMAT")} (UTC)'
        now = timezone.now()

        if self.published_at > now:
            delta = self.published_at - now
            days = delta.days
            hours = delta.seconds // 3600
            if days > 0:
                time_remaining = _('in %(days)d days %(hours)d hours') % {'days': days, 'hours': hours}
            elif hours > 0:
                minutes = (delta.seconds % 3600) // 60
                time_remaining = _('in %(hours)d hours %(minutes)d minutes') % {'hours': hours, 'minutes': minutes}
            else:
                minutes = delta.seconds // 60
                time_remaining = _('in %(minutes)d minutes') % {'minutes': minutes}
            return str(_('Scheduled at: %(date)s (%(remaining)s)') % {'date': formatted_date, 'remaining': time_remaining})

        return formatted_date

    def is_visible_for_user(self, user: UserOrAnon | None) -> bool:
        """Use permission policy to check visibility."""
        if user is None:  # TODO: remove this once all places where None is used are fixed
            user = AnonymousUser()
        return self.permission_policy().user_has_permission_for_instance(user, 'view', self)

    def contact_persons_visible_for(self, user: UserOrAnon | None) -> bool:
        """
        Return whether `user` may see this plan's contact persons at all.

        The single home for the rule, because several places ask it: the GraphQL and REST APIs, and the
        report export. Both "do not show contact persons" and "show all information but only for
        authenticated users" make `PlanFeatures.public_contact_persons` false, so neither setting may be
        checked on its own.
        """
        if self.features.public_contact_persons:
            return True
        user = user_or_none(user)
        return user is not None and user.can_access_public_site(self)

    def contact_persons_published_to(self, user: UserOrAnon | None) -> bool:
        """
        Return whether contact persons appear in output published to `user`.

        Stricter than `contact_persons_visible_for()`: "do not show contact persons" keeps them out of
        the public UI, the APIs and the exports even for an administrator, who reaches them through the
        admin interface instead. `Action.get_redacted_contact_persons()` makes that exception explicit
        for its callers, which is why the looser check cannot simply be tightened.
        """
        if self.features.contact_persons_public_data == PlanFeatures.ContactPersonsPublicData.NONE:
            return False
        return self.contact_persons_visible_for(user)

    def get_optional_locale_prefix(self, locale: str):
        if locale.lower() == self.primary_language.lower():
            return ''
        return next((f'/{lang}' for lang in self.other_languages if lang.lower() == locale.lower()), '')

    @staticmethod
    def _scheme_for_hostname(hostname: str) -> str:
        return 'http' if hostname == 'localhost' or hostname.endswith('.localhost') else 'https'

    def get_view_url(  # noqa: C901, PLR0912
        self,
        client_url: str | None = None,
        active_locale: str | None = None,
        request: WatchRequest | WatchGraphQLContext | None = None,
        *,
        as_live: bool = False,
    ) -> str:
        """
        Return an URL for the homepage of the plan.

        With `as_live`, return the URL the plan's links will use once it is live, as
        `find_canonical_domain(as_live=True)` picks it.

        If `client_url` is given, try to return the URL that matches the supplied
        `client_url` the best:
          1. If `client_url` is from a wildcard domain, return the hostname that
             matches the wildcard (with matching protocol and port).
          2. Otherwise, see if the plan has a PlanDomain matching the hostname
             (possibly with a URL path prefix).
          3. If not, return the main URL.
        """
        port = hostname = scheme = None
        if client_url:
            parts = urlparse(client_url)
            hostname = parts.netloc.split(':')[0]
            scheme = parts.scheme
            if scheme not in ('https', 'http'):
                raise Exception('Invalid scheme in client_url')
            try:
                port = parts.port
                if scheme == 'https' and port == 443:
                    port = None
                elif scheme == 'http' and port == 80:
                    port = None
            except ValueError:
                port = None

        base_path = None
        if hostname:
            _, wildcard_hostname = get_plan_identifier_from_wildcard_domain(hostname, request=request)
            if wildcard_hostname:
                hostname = '%s.%s' % (self.identifier, wildcard_hostname)
                base_path = '/'
            else:
                domains = self.domains.all()
                for domain in domains:
                    if domain.hostname == hostname:
                        hostname = domain.hostname
                        base_path = domain.base_path or '/'
                        break
                else:
                    hostname = None

        locale_prefix = ''
        if active_locale:
            locale_prefix = self.get_optional_locale_prefix(active_locale)

        if hostname:
            if not scheme:
                scheme = 'https'
            if not base_path:
                base_path = ''
            else:
                base_path = base_path.rstrip('/')
            if port:
                port_str = ':%s' % port
            else:
                port_str = ''
            return '%s://%s%s%s%s' % (scheme, hostname, port_str, locale_prefix, base_path)

        return self.view_url_for_domain(self.find_canonical_domain(as_live=as_live), locale_prefix)

    def view_url_for_domain(self, domain: PlanDomain | None, locale_prefix: str = '') -> str:
        """
        Return the URL of the plan's homepage on `domain`, or on the default hostname when it is None.

        For a caller that already has the result of `find_canonical_domain()`. Raises ValueError
        when `domain` is None and the plan has no default hostname.
        """
        if domain is not None:
            bp = (domain.base_path or '').rstrip('/')
            scheme = self._scheme_for_hostname(domain.hostname)
            return f'{scheme}://{domain.hostname}{locale_prefix}{bp}'

        hostname = self.default_hostname()
        if not hostname:
            raise ValueError(f"Cannot determine hostname for plan '{self.identifier}': no hostname plan domains configured")
        scheme = self._scheme_for_hostname(hostname)
        return f'{scheme}://{hostname}{locale_prefix}'

    def _first_production_domain(self, candidates: list[PlanDomain]) -> PlanDomain | None:
        production = [d for d in candidates if not d.is_preview_surface]
        if not production:
            return None
        return production[0]

    def _find_launched_canonical_domain(self, domains: list[PlanDomain], as_live: bool = False) -> PlanDomain | None:
        launched_domains = [d for d in domains if (d.is_launched_once_live if as_live else d.is_launched)]
        if not launched_domains:
            return None
        return self._first_production_domain(launched_domains) or launched_domains[0]

    def ordered_domains(self) -> list[PlanDomain]:
        """
        Return all of the plan's domains in priority order, as `find_canonical_domain()` ranks them.

        Uses `self.domains.all()` and sorts in Python, so a `prefetch_related('domains')` is
        honoured instead of being bypassed by `order_by()`.
        """
        # Ties break by pk; unsaved in-memory domains (from a bound admin form) have none and
        # sort first, as modelcluster's order_by() would sort them.
        return sorted(self.domains.all(), key=lambda d: (d.order, d.pk is not None, d.pk or 0))

    def _canonical_domain_candidates(self) -> list[PlanDomain]:
        """Return the plan's non-redirect domains in priority order."""
        return [d for d in self.ordered_domains() if not d.redirect_to_hostname]

    def find_canonical_domain(self, *, as_live: bool = False) -> PlanDomain | None:
        """
        Find the best PlanDomain to use as the canonical URL for this plan.

        Filters out redirect domains and considers only the domains that serve the plan's
        site (`PlanDomain.is_launched`). Among those, a production domain is preferred; a
        domain with no deployment environment counts as production, as in
        `PlanDomain.is_preview_surface`. Before the plan is live, production domains are
        launched only by a PUBLISHED override, so the URL usually falls back to a
        preview/development domain or the wildcard. Otherwise, the plan's domain order decides.

        With `as_live`, judge launch by `PlanDomain.is_launched_once_live`, i.e. as if the
        plan were live already.
        """
        domains = self._canonical_domain_candidates()
        if not domains:
            return None
        return self._find_launched_canonical_domain(domains, as_live=as_live)

    @classmethod
    def create_with_defaults(
        cls,
        identifier: str,
        name: str,
        primary_language: str,
        organization: Organization,
        other_languages: list[str] | None = None,
        short_name: str | None = None,
        client_name: str | None = None,
        country: str | None = None,
    ) -> Plan:
        if other_languages is None:
            other_languages = []
        if country is None:
            country = get_default_country()
        plan = Plan(
            identifier=identifier,
            name=name,
            primary_language=primary_language,
            organization=organization,
            other_languages=other_languages,
            country=country,
        )
        if short_name:
            plan.short_name = short_name
        if client_name:
            from admin_site.models import Client, ClientPlan

            client = Client.objects.filter(name=client_name).first()
            if client is None:
                client = Client.objects.create(name=client_name)
            ClientPlan.objects.create(plan=plan, client=client, is_primary=True)
        return cls.apply_defaults(plan)

    @classmethod
    @transaction.atomic()
    def apply_defaults(
        cls,
        plan: Plan,
    ) -> Plan:
        from actions.defaults import DEFAULT_ACTION_IMPLEMENTATION_PHASES, DEFAULT_ACTION_STATUSES

        plan.statuses_updated_manually = True
        plan.create_default_site()
        plan.save()

        with translation.override(plan.primary_language):
            from actions.models import ActionImplementationPhase, ActionStatus

            for st in DEFAULT_ACTION_STATUSES:
                status = ActionStatus(
                    plan=plan,
                    identifier=st['identifier'],
                    name=cast('str', st['name']),
                    is_completed=st.get('is_completed', False),
                )
                status.save()

            for idx, ip in enumerate(DEFAULT_ACTION_IMPLEMENTATION_PHASES):
                phase = ActionImplementationPhase(
                    plan=plan,
                    order=idx,
                    identifier=ip['identifier'],
                    name=ip['name'],
                )
                phase.save()

        # Set up notifications
        management.call_command('initialize_notifications', plan=plan.identifier)
        return plan

    def default_hostname(self) -> str | None:
        """
        Build a hostname from plan identifier and any item in HOSTNAME_PLAN_DOMAINS that's not localhost.

        In development, fall back to localhost when it is the only item.
        """
        hostname_plan_domains = (x for x in settings.HOSTNAME_PLAN_DOMAINS if x != 'localhost')
        try:
            default_domain = next(hostname_plan_domains)
        except StopIteration:
            if settings.DEPLOYMENT_TYPE == 'development':
                try:
                    default_domain = next(iter(settings.HOSTNAME_PLAN_DOMAINS))
                except StopIteration:
                    return None
            else:
                return None
        if COUNTRY_PLACEHOLDER in default_domain:
            country = cast('Country | None', self.country)
            country_code = country.code.lower() if country is not None and country.code is not None else None
            if not country_code:
                return None
            default_domain = default_domain.replace(COUNTRY_PLACEHOLDER, country_code, 1)
        return f'{self.identifier}.{default_domain}'

    def get_all_related_plans(self, inclusive=False) -> PlanQuerySet:
        """
        Get all plans that are related to this plan.

        A plan is considered related if it has this plan listed in its ``related_plans``
        attribute, or if it is connected through an umbrella plan relationship — that
        is, this plan's parent, its siblings (other children of the same parent), or
        its own children.

        Args:
            inclusive (bool): Whether to include this plan in the returned queryset.

        Returns:
            A queryset of related plans.

        """
        # Match the explicitly related plans by primary key rather than by joining the
        # m2m: the join yields one row per link the candidate holds, and the alternatives
        # below are true of every one of those rows, so a plan reached through the
        # hierarchy would be returned once per link. Filtering after the fact with
        # `distinct()` would fix the duplicates but make the queryset impossible to
        # combine with `|`, which callers do. See also `PlanChooserMixin`.
        q = Q(id__in=self.related_plans.values_list('pk', flat=True))
        if self.parent_id:
            q |= Q(id=self.parent_id)
            q |= Q(parent=self.parent_id)

        q |= Q(parent_id=self.id)

        if not inclusive:
            q &= ~Q(id=self.id)
        else:
            q |= Q(id=self.id)

        qs: PlanQuerySet = Plan.objects.qs.filter(q)

        return qs

    def get_plan_and_child_plans(self) -> PlanQuerySet:
        """Get this plan and, if it is an umbrella plan, its child plans."""
        qs: PlanQuerySet = Plan.objects.qs.filter(Q(id=self.id) | Q(parent_id=self.id))
        return qs

    def get_superseded_plans(self, recursive=False, _seen: set[int] | None = None) -> PlanQuerySet:
        result = cast('PlanQuerySet', self.superseded_plans.all())
        if recursive:
            # `_seen` stops at a cycle (which `clean()` refuses, but older data may have)
            seen = _seen if _seen is not None else {self.pk}
            # To optimize, use recursive queries as in https://stackoverflow.com/a/39933958/14595546
            for child in list(result):
                if child.pk in seen:
                    continue
                seen.add(child.pk)
                result |= child.get_superseded_plans(recursive=True, _seen=seen)
        return result

    def get_superseding_plans(self, recursive=False, user=None, _seen: set[int] | None = None):
        seen = _seen if _seen is not None else {self.pk}
        if self.superseded_by is None or self.superseded_by.pk in seen:
            return []
        seen.add(self.superseded_by.pk)
        result = [self.superseded_by] if self.superseded_by.is_visible_for_user(user) else []
        if recursive:
            # To optimize, use recursive queries as in https://stackoverflow.com/a/39933958/14595546
            result += self.superseded_by.get_superseding_plans(recursive=True, user=user, _seen=seen)
        return result

    def supersession_makes_a_cycle(self) -> bool:
        """Tell whether this plan is superseded by itself, directly or through the plans that supersede it."""
        seen: set[int] = set()
        plan = self.superseded_by
        while plan is not None and plan.pk not in seen:
            if plan.pk == self.pk:
                return True
            seen.add(plan.pk)
            plan = plan.superseded_by
        return False

    def get_action_days_until_considered_stale(self):
        days = self.action_days_until_considered_stale
        return days if days is not None else self.DEFAULT_ACTION_DAYS_UNTIL_CONSIDERED_STALE

    @property
    def action_update_target_interval(self):
        days = self.settings_action_update_target_interval
        return days if days is not None else self.DEFAULT_ACTION_UPDATE_TARGET_INTERVAL

    @property
    def action_update_acceptable_interval(self):
        days = self.settings_action_update_acceptable_interval
        return days if days is not None else self.DEFAULT_ACTION_UPDATE_ACCEPTABLE_INTERVAL

    @property
    def tzinfo(self):
        return zoneinfo.ZoneInfo(self.timezone)

    def to_local_timezone(self, dt: datetime):
        return dt.astimezone(self.tzinfo)

    def to_local_timezone_as_naive(self, dt: datetime):
        return self.to_local_timezone(dt).replace(tzinfo=None)

    def now_in_local_timezone(self):
        return self.to_local_timezone(timezone.now())

    def should_trigger_daily_notifications(self, now=None):
        if now is None:
            now = self.now_in_local_timezone()
        if not self.notification_settings.notifications_enabled:
            return False
        if self.daily_notifications_triggered_at is None:
            should_send_at_or_after = datetime.combine(now.date(), self.notification_settings.send_at_time, self.tzinfo)
        else:
            last_sent_at = self.to_local_timezone(self.daily_notifications_triggered_at)
            should_send_at_or_after = datetime.combine(
                last_sent_at.date(), self.notification_settings.send_at_time, last_sent_at.tzinfo
            )
            if last_sent_at.time() >= self.notification_settings.send_at_time:
                should_send_at_or_after += timedelta(days=1)
        return now >= should_send_at_or_after

    def get_workflow_tasks(self):
        tasks = WorkflowTask._default_manager.filter(workflow=self.features.moderation_workflow)
        assert tasks.count() < 3, 'Currently max. 2 task workflows supported'
        return tasks

    def get_next_workflow_task(self, workflow_state: WorkflowStateEnum) -> Task | None:
        """
        Return the next workflow task that is active after the desired workflow_state has been reached.

        For example, in a workflow with an approval task (1) and after that a separate publishing task (2),
        for an action to be in a "APPROVED" state, task (2) must be the current
        active workflow state task for that action.

        (Once a task has been approved, it is no longer active in that workflow for that action.)

        Returns None if no task satisfies the condition and we should use
        the published action.

        """
        from aplans.graphql_types import WorkflowStateEnum

        workflow_tasks = self.get_workflow_tasks()
        if workflow_state == WorkflowStateEnum.PUBLISHED:
            return None
        if workflow_tasks.count() == 1:
            if workflow_state == WorkflowStateEnum.APPROVED:
                return None
            return workflow_tasks.get().task
        if workflow_tasks.count() == 2:
            if workflow_state == WorkflowStateEnum.APPROVED:
                last_workflow_task = workflow_tasks.last()
                assert last_workflow_task is not None
                return last_workflow_task.task
            return None
        return None

    def has_indicator_relationships(self, user: UserOrAnon | None):
        visible_levels = IndicatorLevel.objects.qs.filter(plan=self).visible_for_user(user)
        visible_indicators = Indicator.objects.qs.filter(levels__in=visible_levels)
        return RelatedIndicator.objects.filter(
            Q(causal_indicator__in=visible_indicators) & Q(effect_indicator__in=visible_indicators)
        ).exists()

    def shared_indicators(self) -> models.QuerySet[IndicatorLevel, Any]:
        """Return the indicators of this plan that are also linked to some other plan."""
        return (
            IndicatorLevel.objects
            .filter(indicator__in=self.indicators.all())
            .values('indicator')
            .annotate(num_plans=Count('plan'))
            .filter(num_plans__gt=1)
        )

    def default_identifier_for_copying(self) -> str:
        """Get an identifier a copy of this plan should have by default."""
        # Build a string of the form '{identifier}-copy{i}', where '{identifier}' is this plan's identifier and '{i}' is
        # a positive integer such that:
        # (a) if no plan with such an identifier exists: '{i}' is 1.
        # (b) otherwise, '{i}' is the greatest integer such that a plan with identifier '{identifier}-copy{i-1}' exists.
        identifier_base = f'{self.identifier}-copy'
        regex = rf'^{identifier_base}\d+$'
        max_copy_number = (
            Plan.objects
            .filter(identifier__regex=regex)
            .annotate(copy_number=Cast(Substr('identifier', len(identifier_base) + 1), models.IntegerField()))
            .aggregate(Max('copy_number'))['copy_number__max']
        )
        if not max_copy_number:
            max_copy_number = 0
        return f'{identifier_base}{max_copy_number + 1}'

    def get_translation(self, field_name: str, language: str) -> str:
        """Return the stored translation of `field_name` into `language`, or '' if there is none."""
        return (self.i18n or {}).get(translation_key(field_name, language)) or ''

    def _next_copy_number_for_name(self) -> int | None:
        """
        Return the number a copy's default name must carry to be unique, or None if it needs none.

        Plan names must be unique, but only the primary-language name is checked: the translations of a
        default name carry the same number, so they are as distinct as the name itself.
        """
        with translation.override(self.primary_language):
            today = self._today_for_copy_names()
            candidate = _('%(plan)s (copy from %(date)s)') % {'plan': self.name, 'date': today}
            if not Plan.objects.filter(name=candidate).exists():
                return None
            # Build a regex from the translated template to find existing numbered copies
            num_marker = 'XNUMMARKERX'
            template = _('%(plan)s (copy %(n)s from %(date)s)') % {
                'plan': self.name,
                'n': num_marker,
                'date': today,
            }
        num_pos = template.index(num_marker)
        chars_after_num = len(template) - num_pos - len(num_marker)
        regex = '^' + re.escape(template).replace(num_marker, r'\d+') + '$'
        max_copy_number = (
            (
                Plan.objects
                .filter(name__regex=regex)
                .annotate(
                    copy_number=Cast(
                        Substr('name', num_pos + 1, Length('name') - num_pos - chars_after_num),
                        models.IntegerField(),
                    )
                )
                .aggregate(Max('copy_number'))['copy_number__max']
            )
            or 1
        )
        return max_copy_number + 1

    def _today_for_copy_names(self) -> str:
        """Return today's date in the plan's time zone, formatted for the active language."""
        return date_format(self.now_in_local_timezone().date(), format='SHORT_DATE_FORMAT', use_l10n=True)

    def default_name_for_copying(self, language: str | None = None) -> str:
        """
        Get a name a copy of this plan should have by default.

        Without `language`, this is the name in the primary language. With one of `other_languages`, it is
        the same name in that language, built from the plan name's translation. If the plan name has no
        translation into `language`, the result is empty, so that the copy falls back to its primary name
        in that language just like the original does.
        """
        if language is None:
            language = self.primary_language
            plan_name = self.name
        else:
            plan_name = self.get_translation('name', language)
            if not plan_name:
                return ''
        copy_number = self._next_copy_number_for_name()
        with translation.override(language):
            today = self._today_for_copy_names()
            if copy_number is None:
                return _('%(plan)s (copy from %(date)s)') % {'plan': plan_name, 'date': today}
            return _('%(plan)s (copy %(n)s from %(date)s)') % {'plan': plan_name, 'n': copy_number, 'date': today}

    def default_version_name_for_copying(self, language: str | None = None) -> str:
        """
        Get a version name a copy of this plan should have by default.

        Without `language`, this is the version name in the primary language; otherwise it is the version
        name in `language`. Unlike the name, it does not depend on the original's version name, so there is
        a default in every language.
        """
        with translation.override(language or self.primary_language):
            return _('Copy from %(date)s') % {'date': self._today_for_copy_names()}

    @admin.display(description=_('Clients'), ordering='clients__client__name')
    def clients_as_string(self) -> str:
        # Iterate the related rows (not values_list, which issues its own query and bypasses a
        # prefetch_related('clients__client')) so a prefetching caller avoids a query per plan.
        return '; '.join(cp.client.name for cp in self.clients.all())

    def delete(self, *args, **kwargs):
        from audit_logging.models import PlanScopedModelLogEntry, PlanScopedPageLogEntry
        from pages.models import delete_pages

        if self.site_id is not None:
            # Deleting root page cascades to Site
            delete_pages(self.root_page.get_translations(inclusive=True))
        delete_pages(self.documentation_root_pages.all())
        # Clean up PROTECT-ed log entries before deleting the plan
        PlanScopedPageLogEntry.objects.filter(plan=self).delete()
        PlanScopedModelLogEntry.objects.filter(plan=self).delete()
        result = super().delete(*args, **kwargs)
        if self.root_collection:
            self.root_collection.delete()
        if self.admin_group:
            self.admin_group.delete()
        if self.contact_person_group:
            self.contact_person_group.delete()
        return result

    def get_indexed_instance_for_language(self, language: str | None) -> Self | None:
        # We index all plans for all languages
        return self

    @classmethod
    def filter_for_language(cls, qs: PlanQuerySet, language: str | None) -> PlanQuerySet:
        # We index all plans for all languages
        _ = language
        return qs


class PlanRelatedOrganizationsThrough(models.Model):
    plan = models.ForeignKey(Plan, on_delete=models.CASCADE, related_name='plan_related_organizations_through')
    organization = models.ForeignKey('orgs.Organization', on_delete=models.CASCADE)

    class Meta:
        db_table = 'actions_plan_related_organizations'
        unique_together = ['plan', 'organization']

    def __str__(self):
        return f'{self.plan}: {self.organization}'


class PlanCommonCategoryTypesThrough(models.Model):
    plan = models.ForeignKey(Plan, on_delete=models.CASCADE, related_name='plan_common_category_types_through')
    commoncategorytype = models.ForeignKey('actions.CommonCategoryType', on_delete=models.CASCADE)

    class Meta:
        db_table = 'actions_plan_common_category_types'
        unique_together = ['plan', 'commoncategorytype']

    def __str__(self):
        return f'{self.plan}: {self.commoncategorytype}'


class PublicationStatus(models.TextChoices):
    PUBLISHED = 'published', _('Published')
    UNPUBLISHED = 'unpublished', _('Unpublished')
    SCHEDULED = 'scheduled', _('Scheduled')

    @staticmethod
    def manual_status_choices() -> list[tuple[str, StrOrPromise]]:
        return [(c.value, c.label) for c in PublicationStatus if c != PublicationStatus.SCHEDULED]


class PlanDomainAvailability(models.TextChoices):
    """
    What a hostname serves a particular viewer, as the public UI needs to know it.

    This is deliberately not the publication vocabulary above: on a preview hostname the answer
    has nothing to do with whether the plan has been published, so saying "published" there would
    be a lie. `PublicationStatus` stays as the manual per-domain override's choices.

    It is availability and not a status because nothing here is stored or settled: the answer is
    derived per request, and two viewers of the same hostname at the same moment can get
    different ones.
    """

    AVAILABLE = 'available', _('Available')
    UNAVAILABLE = 'unavailable', _('Unavailable')
    SIGN_IN_REQUIRED = 'sign_in_required', _('Sign-in required')


# ParentalManyToManyField  won't help, so we need the through model:
# https://stackoverflow.com/questions/49522577/how-to-choose-a-wagtail-image-across-a-parentalmanytomanyfield
# Unfortunately the reverse accessors then point to instances of the through model, not the actual target.
class GeneralPlanAdmin(OrderedModel):
    plan = ParentalKey(Plan, on_delete=models.CASCADE, verbose_name=_('plan'), related_name='general_admins_ordered')
    person = models.ForeignKey(
        Person, on_delete=models.CASCADE, verbose_name=_('person'), related_name='general_admin_plans_ordered'
    )

    class Meta:
        ordering = ['plan', 'order']
        indexes = [
            models.Index(fields=['plan', 'order']),
        ]
        unique_together = (('plan', 'person'),)
        verbose_name = _('general plan admin')
        verbose_name_plural = _('general plan admins')

    def save(self, *args, **kwargs):
        from notifications.models import GeneralPlanAdminNotificationPreferences

        result = super().save(*args, **kwargs)
        GeneralPlanAdminNotificationPreferences.objects.get_or_create(
            general_plan_admin=self,
        )
        return result

    def __str__(self):
        return str(self.person)

    def filter_siblings(self, qs: models.QuerySet[Self]) -> models.QuerySet[Self]:
        return qs.filter(plan=self.plan)


class PlanPublicSiteViewer(models.Model):
    plan = models.ForeignKey(Plan, on_delete=models.CASCADE, verbose_name=_('plan'), related_name='public_site_viewers')
    person = models.ForeignKey(
        Person, on_delete=models.CASCADE, verbose_name=_('person'), related_name='plans_with_public_site_access'
    )

    class Meta:
        unique_together = (('plan', 'person'),)
        verbose_name = _('public site viewer')
        verbose_name_plural = _('public site viewers')

    def __str__(self):
        return str(self.person)


def is_valid_hostname(hostname: str):
    if len(hostname) > 255:
        raise ValidationError('Hostname too long')
    allowed = re.compile(r'(?!-)[A-Z\d-]{1,63}(?<!-)$', re.IGNORECASE)
    if not all(allowed.match(x) for x in hostname.split('.')):
        raise ValidationError('Invalid hostname format')


class PlanDomain(OrderedModel):
    """
    A domain (hostname) where an UI for a Plan might live.

    The order is the plan's priority order: among the domains the rules in
    `Plan.find_canonical_domain()` allow, the first one is the plan's canonical address.
    """

    class DeploymentEnvironment(models.TextChoices):
        PRODUCTION = 'production', _('Production')
        PREVIEW = 'preview', _('Preview')
        DEVELOPMENT = 'development', _('Development')

    plan: ParentalKey[Plan] = ParentalKey(
        Plan,
        on_delete=models.CASCADE,
        related_name='domains',
        verbose_name=_('plan'),
    )
    hostname = models.CharField(
        max_length=200,
        verbose_name=_('host name'),
        db_index=True,
        validators=[is_valid_hostname],
        help_text=_('The fully qualified domain name, eg. climate.cityname.gov. Leave blank if not yet known.'),
    )
    redirect_to_hostname = models.CharField(
        max_length=200,
        verbose_name=_('redirect to host name'),
        validators=[is_valid_hostname],
        null=True,
        blank=True,
        help_text=_('The UI will redirect to this hostname if set.'),
    )
    base_path = models.CharField(
        max_length=200,
        verbose_name=_('base path'),
        null=True,
        blank=True,
        help_text=_('Fill this for a multi-plan site when the plan does not live in the root of the domain.'),
        validators=[
            RegexValidator(
                regex=r'^\/[a-z0-9_-]+',
                message=_("Base path must begin with a '/' and not end with '/'"),
            )
        ],
    )
    deployment_environment = models.CharField[DeploymentEnvironment, DeploymentEnvironment](
        max_length=30,
        choices=DeploymentEnvironment.choices,
        verbose_name=_('deployment environment'),
        blank=True,
    )
    redirect_aliases = ArrayField(
        models.CharField(max_length=80),
        blank=True,
        default=list,
        verbose_name='redirect aliases',
        help_text=_(
            'Domain names that will be used to redirect to the main hostname. Multiple domains are separated by commas.',
        ),
    )
    google_site_verification_tag = models.CharField(max_length=50, null=True, blank=True)
    matomo_analytics_url = models.CharField(max_length=100, null=True, blank=True)

    # This field is intentionally left out from wagtail admin for now, because the majority of domains are production
    # domains and changing their publication status is dangerous without having confirmations in the form.
    publication_status_override = models.CharField(
        max_length=20,
        choices=PublicationStatus.manual_status_choices(),
        null=True,
        blank=True,
        default=None,
        verbose_name=_('Immediate override of publishing status'),
        help_text=_(
            'Only set this if you are sure you want to override the publication time set in the plan. '
            'Be aware that this will immediately change the publication status of the plan at this domain!',
        ),
    )

    class Meta:
        verbose_name = _('plan domain')
        verbose_name_plural = _('plan domains')
        unique_together = (('hostname', 'base_path'),)
        ordering = ('plan_id', 'order')

    def __str__(self) -> str:
        s = str(self.hostname)
        if self.base_path:
            s += ':' + self.base_path
        return s

    def __rich_repr__(self) -> RichReprResult:
        hostpath = self.hostname
        if self.base_path and self.base_path != '/':
            hostpath += self.base_path
        yield 'hostpath', hostpath
        yield 'plan', self.plan.identifier
        yield 'deployment_environment', self.deployment_environment

    def filter_siblings(self, qs: models.QuerySet[PlanDomain]) -> models.QuerySet[PlanDomain]:
        return qs.filter(plan=self.plan)

    @property
    def is_preview_surface(self) -> bool:
        """
        Whether this hostname is a preview rather than the customer's real site.

        A preview surface is never withheld while the plan waits to launch: it exists so the plan
        can be looked at beforehand. Hostnames synthesised for a wildcard base are preview
        surfaces by construction, and are built that way in `PlanInterface.resolve_domain`. A row
        with no deployment environment set — most of the older ones — counts as production, which
        is the cautious reading.
        """
        return self.deployment_environment in (
            PlanDomain.DeploymentEnvironment.PREVIEW,
            PlanDomain.DeploymentEnvironment.DEVELOPMENT,
        )

    @property
    def is_launched(self) -> bool:
        """
        Whether this hostname serves the plan's site at all yet.

        This is the launch half of the answer and says nothing about who may read the plan. The
        per-domain override forces it for a single hostname, which is what that field is for.
        """
        if self.publication_status_override is not None:
            return self.publication_status_override == PublicationStatus.PUBLISHED
        if self.is_preview_surface:
            return True
        return self.plan.is_live()

    @property
    def is_launched_once_live(self) -> bool:
        """Whether this hostname will serve the plan's site once the plan is live."""
        if self.publication_status_override is not None:
            return self.publication_status_override == PublicationStatus.PUBLISHED
        return True

    def availability_for_user(self, user: UserOrAnon | None) -> PlanDomainAvailability:
        """
        Name the page the frontend should render for this viewer at this hostname.

        The two halves are independent: `is_launched` asks whether the hostname serves anything,
        `Plan.visibility` asks who may read the plan. A viewer sees the site only when both say
        yes, and is offered a way in only when signing in could actually change the answer — which
        it cannot for a viewer who has already signed in.
        """
        if not self.plan.is_active or not self.is_launched:
            return PlanDomainAvailability.UNAVAILABLE
        if self.plan.is_visible_for_user(user):
            return PlanDomainAvailability.AVAILABLE
        if user is not None and user.is_authenticated:
            return PlanDomainAvailability.UNAVAILABLE
        return PlanDomainAvailability.SIGN_IN_REQUIRED

    def status_message_for_user(self, user: UserOrAnon | None) -> str | None:
        """
        Return a message to show instead of the site, or None for the default placeholder.

        Only the sign-in page gets one, and only for the UI released before this model: it
        forwards `loginEnabled` to its placeholder solely alongside a non-empty message, so
        without one it would hide the sign-in button from the viewers who need it. Remove once no
        deployed UI predates the model; the field itself stays, for an authored per-plan message
        later.
        """
        if self.availability_for_user(user) != PlanDomainAvailability.SIGN_IN_REQUIRED:
            return None
        with translation.override(self.plan.primary_language):
            return gettext('The site is not public at this time.')

    def validate_hostname(self):
        dn = self.hostname
        if not isinstance(dn, str):
            return False
        if not dn.islower():
            return False
        dn = dn.removesuffix('.')
        if len(dn) < 1 or len(dn) > 253:
            return False
        ldh_re = re.compile('^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$', re.IGNORECASE)
        return all(ldh_re.match(x) for x in dn.split('.'))

    def clean(self):
        if not self.validate_hostname():
            raise ValidationError({'hostname': _('Hostname must be a fully qualified domain name in lower-case only')})


class Scenario(PlanRelatedModelWithRevision):
    plan = models.ForeignKey(
        Plan,
        on_delete=models.CASCADE,
        related_name='scenarios',
        verbose_name=_('plan'),
    )
    name = models.CharField(max_length=100, verbose_name=_('name'))
    identifier = IdentifierField()
    description = models.TextField(null=True, blank=True, verbose_name=_('description'))

    public_fields: ClassVar = [
        'id',
        'plan',
        'name',
        'identifier',
        'description',
    ]

    class Meta:
        unique_together = (('plan', 'identifier'),)
        verbose_name = _('scenario')
        verbose_name_plural = _('scenarios')

    def __str__(self):
        return self.name


class ImpactGroup(PlanRelatedModelWithRevision):
    plan: FK[Plan] = models.ForeignKey(
        Plan,
        on_delete=models.CASCADE,
        related_name='impact_groups',
        verbose_name=_('plan'),
    )
    name = models.CharField[str, str](verbose_name=_('name'), max_length=200)
    identifier = IdentifierField()
    parent: FK[ImpactGroup | None] = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        related_name='children',
        null=True,
        blank=True,
        verbose_name=pgettext_lazy('impact group', 'parent'),
    )
    weight = models.FloatField(verbose_name=_('weight'), null=True, blank=True)
    color = ColorField(max_length=16, verbose_name=_('color'), blank=True, default='')

    i18n = TranslationField(fields=('name',), default_language_field='plan__primary_language_lowercase')

    public_fields: ClassVar = [
        'id',
        'plan',
        'identifier',
        'parent',
        'weight',
        'name',
        'color',
        'actions',
    ]

    class Meta:
        unique_together = (('plan', 'identifier'),)
        verbose_name = _('impact group')
        verbose_name_plural = _('impact groups')
        ordering = ('plan', '-weight')

    def __str__(self):
        return self.name


class MonitoringQualityPoint(PlanRelatedModelWithRevision, OrderedModel):
    name = models.CharField(max_length=100, verbose_name=_('name'))
    description_yes = models.CharField(
        max_length=200,
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        verbose_name=admin_term_gettext_lazy('description when [[action]] fulfills criteria'),
    )
    description_no = models.CharField(
        max_length=200,
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        verbose_name=admin_term_gettext_lazy("description when [[action]] doesn't fulfill criteria"),
    )

    plan = models.ForeignKey(
        Plan,
        on_delete=models.CASCADE,
        related_name='monitoring_quality_points',
        verbose_name=_('plan'),
    )
    identifier = IdentifierField()

    i18n = TranslationField(
        fields=('name', 'description_yes', 'description_no'),
        default_language_field='plan__primary_language_lowercase',
    )

    public_fields: ClassVar = [
        'id',
        'name',
        'description_yes',
        'description_no',
        'plan',
        'identifier',
    ]

    def filter_siblings(self, qs: models.QuerySet[Self]) -> models.QuerySet[Self]:
        return qs.filter(plan=self.plan)

    class Meta:
        verbose_name = _('monitoring quality point')
        verbose_name_plural = _('monitoring quality points')
        unique_together = (('plan', 'order'),)
        ordering = ('plan', 'order')

    def __str__(self):
        return self.name
