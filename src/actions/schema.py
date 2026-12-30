# ruff: noqa: ANN205
from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Generic, Protocol, TypeVar

import graphene
import strawberry
import strawberry as sb
import strawberry_django
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Count, IntegerField, OuterRef, Prefetch, Q, Subquery, prefetch_related_objects
from django.db.models.functions import Coalesce
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import get_language
from graphene_django import DjangoObjectType
from graphene_django.converter import convert_django_field_with_choices
from graphql.error import GraphQLError
from strawberry import auto
from wagtail.models import Locale, Revision, WorkflowState
from wagtail.rich_text import RichText

import graphene_django_optimizer as gql_optimizer
import sentry_sdk
from grapple.registry import registry as grapple_registry
from grapple.types.interfaces import get_page_interface
from loguru import logger

from kausal_common.datasets.models import Dataset
from kausal_common.graphene.grapple import make_grapple_streamfield
from kausal_common.graphene.registry import register_graphene_node
from kausal_common.i18n.helpers import convert_language_code
from kausal_common.strawberry.errors import PermissionDeniedError
from kausal_common.users import is_authenticated, user_or_none

from aplans import gql
from aplans.cache import SerializedDictWithRelatedObjectCache
from aplans.draft_references import strip_missing_references
from aplans.graphql_helpers import AdminButtonsMixin, validate_client_url
from aplans.graphql_types import (
    DjangoNode,
    WorkflowStateDescription,
    WorkflowStateEnum,
    get_plan_from_context,
    is_plan_context_active,
    order_queryset,
    register_django_node,
    set_active_plan,
)
from aplans.schema_context import PUBLIC_USER_TOKEN_HEADER
from aplans.utils import PlanRelatedModel, get_hostname_redirect_hostname, hyphenate_fi, public_fields

from actions.action_status_summary import (
    ActionStatusSummaryIdentifier,
    ActionTimelinessIdentifier,
    Comparison,
    Sentiment as SentimentEnum,
)
from actions.models import (
    Action,
    ActionContactPerson,
    ActionImpact,
    ActionImplementationPhase,
    ActionLink,
    ActionResponsibleParty,
    ActionSchedule,
    ActionStatus,
    ActionStatusUpdate,
    ActionTask,
    ActionTaskContactPerson,
    ActionTaskResponsibleParty,
    AttributeCategoryChoice,
    AttributeChoice as AttributeChoiceModel,
    AttributeChoiceWithText,
    AttributeNumericValue,
    AttributeRichText,
    AttributeText,
    AttributeType,
    AttributeTypeChoiceOption,
    Category,
    CategoryIcon,
    CategoryLevel,
    CategoryType,
    CommonCategory,
    CommonCategoryIcon,
    CommonCategoryType,
    ImpactGroup,
    ImpactGroupAction,
    MonitoringQualityPoint,
    Plan,
    PlanDomain,
    PlanDomainAvailability,
    PlanFeatures,
    Pledge,
    PledgeFormField,
    PublicationStatus,
    Scenario,
)
from actions.models.action import ActionQuerySet
from actions.models.action_deps import ActionDependencyRelationship, ActionDependencyRole
from actions.models.attributes import ModelWithAttributes
from actions.models.category import IndicatorCategoryRelationshipType
from admin_site.models import BuiltInFieldCustomization
from images.schema import prefetch_selected_renditions
from orgs.models import Organization
from pages import schema as pages_schema
from pages.models import ActionListPage, AplansPage, CategoryPage, PageChangeLogMessage
from people.models import Person
from search.backends import WatchSearchBackend, get_search_backend

from .models import (
    ActionChangeLogMessage,
    CategoryChangeLogMessage,
    IndicatorCategoryRelationship as IndicatorCategoryRelationshipModel,
    IndicatorChangeLogMessage,
    PledgeCommitment,
    PublicUser,
    PublicUserSignInAttempt,
)
from .models.pledge import PLEDGE_FORM_FIELD_VALUE_MAX_LENGTH
from .models.public_user import SIGNIN_COOLDOWN, SIGNUP_COOLDOWN, hash_user_token
from .public_user_auth import (
    SIGN_IN_RATE_LIMIT,
    SIGN_UP_RATE_LIMIT,
    VERIFY_PIN_RATE_LIMIT,
    enforce_rate_limit,
    issue_signin_pin,
    issue_signup_pin,
    merge_anon_into_verified,
    normalize_email,
    require_accounts_enabled,
    require_request_client,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from django.db import models
    from django.db.models import QuerySet
    from django_stubs_ext import StrOrPromise
    from wagtail.models import Page

    from aplans.cache import PlanSpecificCache
    from aplans.graphql_types import GQLInfo

    from actions.models.attributes import Attribute
    from actions.models.plan import PlanQuerySet
    from admin_site.models import BaseChangeLogMessage
    from content.schema import PlanTermNode
    from indicators.models import ActionIndicator, IndicatorLevelQuerySet
    from indicators.schema import IndicatorNode  # noqa: TC004 (strawberry.lazy handles runtime resolution)
    from orgs.models import OrganizationQuerySet
    from pages.models import IndicatorListPage
    from users.models import User


logger = logger.bind(name='actions.schema')
PublicationStatusNode = graphene.Enum.from_enum(PublicationStatus)
PlanDomainAvailabilityNode = graphene.Enum.from_enum(PlanDomainAvailability)


class PlanDomainNode(DjangoNode[PlanDomain]):
    availability = PlanDomainAvailabilityNode()
    # The UI is released independently of the backend, so keep the pre-rename
    # name resolvable: a query naming a field the schema doesn't have fails
    # validation, taking the whole plan context query down with it. It answers
    # exactly as `availability` does, so a UI can migrate whenever it next
    # ships. Remove once every deployed UI asks for `availability`.
    status = PlanDomainAvailabilityNode(deprecation_reason='Use "availability" instead')
    status_message = graphene.String(required=False)

    @staticmethod
    def resolve_availability(root: PlanDomain, info: GQLInfo) -> PlanDomainAvailability:
        return root.availability_for_user(info.context.user)

    @staticmethod
    def resolve_status(root: PlanDomain, info: GQLInfo) -> PlanDomainAvailability:
        return root.availability_for_user(info.context.user)

    @staticmethod
    def resolve_status_message(root: PlanDomain, info: GQLInfo) -> str | None:
        return root.status_message_for_user(info.context.user)

    class Meta:
        model = PlanDomain
        fields = (
            'id',
            'hostname',
            'redirect_to_hostname',
            'base_path',
            'google_site_verification_tag',
            'matomo_analytics_url',
            'availability',
            'status',
            'status_message',
        )

    @staticmethod
    def resolve_redirect_to_hostname(root: PlanDomain, _info: GQLInfo) -> str | None:
        if root.redirect_to_hostname:
            return root.redirect_to_hostname

        redirect_hostnames = settings.REDIRECT_UI_HOSTNAMES
        if not redirect_hostnames:
            return None
        hostname = get_hostname_redirect_hostname(
            hostname=root.hostname,
            redirect_hostnames=redirect_hostnames,
            allowed_non_wildcard_hosts=set(),
            preserve_subdomain=True,
        )
        if hostname:
            logger.bind(
                event_type='redirect',
                redirect_type='wildcard_hostname_ui',
                from_hostname=root.hostname,
                to_hostname=hostname,
            ).info('Wildcard hostname UI redirect: {} -> {}', root.hostname, hostname)
        return hostname


class PlanFeaturesNode(DjangoNode[PlanFeatures]):
    public_contact_persons = graphene.Boolean(required=True)
    enable_moderation_workflow = graphene.Boolean(required=True)
    enable_community_engagement = graphene.Boolean(required=True)
    enable_indicator_factors = graphene.Boolean(required=True)
    # The UI is released independently of the backend, so keep the pre-rename
    # name resolvable: a query naming a field the schema doesn't have fails
    # validation, taking the whole plan context query down with it. Remove once
    # every deployed UI asks for `presentPlanHierarchyAsPeers`.
    show_parent_plan_in_plan_switcher = graphene.Boolean(
        required=True,
        deprecation_reason="Renamed to 'presentPlanHierarchyAsPeers', which also governs the related plans block.",
    )
    allow_public_site_login = graphene.Boolean(
        required=True,
        deprecation_reason=(
            "Renamed to 'showLoginLinkInPublicUi'. Signing in is possible for every plan; this only "
            'governs whether the link is shown.'
        ),
    )

    class Meta:
        model = PlanFeatures
        fields = public_fields(PlanFeatures)

    @staticmethod
    def resolve_public_contact_persons(root: PlanFeatures, _info: GQLInfo) -> bool:
        return root.public_contact_persons

    @staticmethod
    def resolve_show_parent_plan_in_plan_switcher(root: PlanFeatures, _info: GQLInfo) -> bool:
        return root.present_plan_hierarchy_as_peers

    @staticmethod
    def resolve_allow_public_site_login(root: PlanFeatures, _info: GQLInfo) -> bool:
        return root.show_login_link_in_public_ui

    @staticmethod
    def resolve_enable_moderation_workflow(root: PlanFeatures, _info: GQLInfo) -> bool:
        return root.enable_moderation_workflow

    @staticmethod
    def resolve_enable_community_engagement(root: PlanFeatures, _info: GQLInfo) -> bool:
        return root.enable_community_engagement

    @staticmethod
    def resolve_enable_indicator_factors(root: PlanFeatures, _info: GQLInfo) -> bool:
        return root.enable_indicator_factors


def get_action_list_page_node():
    from grapple.registry import registry

    return registry.pages[ActionListPage]


def get_indicator_list_page_node():
    from grapple.registry import registry

    from pages.models import IndicatorListPage

    return registry.pages[IndicatorListPage]


def _get_active_wagtail_locale() -> Locale:
    language = get_language()
    if not language:
        return Locale.get_default()
    try:
        normalized_language = convert_language_code(language, 'wagtail')
    except ValueError:
        return Locale.get_default()
    normalized_base_language = normalized_language.split('-', maxsplit=1)[0]
    locale = Locale.objects.filter(language_code__iexact=normalized_language).first()
    if locale is not None:
        return locale
    locale = Locale.objects.filter(language_code__iexact=normalized_base_language).first()
    if locale is not None:
        return locale
    return Locale.get_default()


def _annotate_shared_pledge_commitment_count(queryset: QuerySet[Pledge]) -> QuerySet[Pledge]:
    shared_commitment_count = (
        PledgeCommitment.objects
        .filter(pledge__translation_key=OuterRef('translation_key'))
        .values('pledge__translation_key')
        .annotate(count=Count('id'))
        .values('count')
    )
    return queryset.annotate(
        _commitment_count=Coalesce(
            Subquery(shared_commitment_count[:1], output_field=IntegerField()),
            0,
        ),
    )


T = TypeVar('T', bound=Plan)


def _get_plan_domains_for_hostname(plan: Plan, hostname: str) -> list[PlanDomain]:
    domains_by_hostname: dict[str, list[PlanDomain]] | None = getattr(plan, '_domains_by_hostname', None)
    if domains_by_hostname is None:
        domains_by_hostname = {}
        for domain in plan.domains.all():
            domains_by_hostname.setdefault(domain.hostname, []).append(domain)
        plan.__dict__['_domains_by_hostname'] = domains_by_hostname
    return domains_by_hostname.get(hostname, [])


class PlanInterface(graphene.Interface[T], Generic[T]):
    primary_language = graphene.String(required=True)
    published_at = graphene.DateTime()
    # A hostname that is not serving the site still renders a page, and that page has to say
    # which plan is behind it and dress itself in that plan's theme. Both implementations carry
    # these, so the page needs no fragment per type.
    name = graphene.String(required=True)
    identifier = graphene.String(required=True)
    theme_identifier = graphene.String(required=False)
    domain = graphene.Field(PlanDomainNode, hostname=graphene.String(required=False))
    domains = graphene.List(PlanDomainNode, hostname=graphene.String(required=False))
    status_message = graphene.String()
    login_enabled = graphene.Boolean()
    access_requests_enabled = graphene.Boolean(
        required=True, description='Whether a visitor without access may ask for it on the sign-in page.'
    )
    access_request_eligibility_text = graphene.String(
        description='Who may be given access, in the active language; shown when requesting access.'
    )

    # Both `domain` and `domains` read the plan's full domain list through `_get_plan_domains_for_hostname`, as
    # does `resolve_type`. A plain prefetch keeps the two hints from building conflicting `Prefetch('domains')`
    # querysets out of their sub-selections, and keeps the cached domains complete.
    @staticmethod
    @gql_optimizer.resolver_hints(
        prefetch_related='domains',
    )
    def resolve_domain(root: Plan, info, hostname=None) -> PlanDomain | None:
        from actions.models.plan import get_canonical_wildcard_hostname

        context_hostname = getattr(info.context, '_plan_hostname', None)
        if not hostname:
            hostname = context_hostname
        if not hostname:
            return None
        explicit_domains = _get_plan_domains_for_hostname(root, hostname)
        if explicit_domains:
            return explicit_domains[0]

        # A hostname with no PlanDomain row is a wildcard preview host, so it is built as one:
        # `is_preview_surface` then reports the truth without needing to know it was synthesised.
        implicit_domain = PlanDomain(
            plan=root,
            hostname=hostname,
            redirect_to_hostname=get_canonical_wildcard_hostname(hostname, root, request=info.context),
            base_path='',
            redirect_aliases=[],
            deployment_environment=PlanDomain.DeploymentEnvironment.PREVIEW,
        )
        return implicit_domain

    @staticmethod
    def resolve_login_enabled(root: Plan, info: GQLInfo) -> bool:
        """
        Whether to offer this viewer a way to sign in.

        A hostname that serves nothing must not offer a button that cannot reveal anything, so
        this is true only where signing in could actually change what the viewer gets.
        """
        domain = PlanInterface.resolve_domain(root, info)
        if domain is None:
            return False
        return domain.availability_for_user(info.context.user) == PlanDomainAvailability.SIGN_IN_REQUIRED

    @staticmethod
    @gql_optimizer.resolver_hints(
        prefetch_related='domains',
    )
    def resolve_domains(root: Plan, info, hostname=None) -> list[PlanDomain] | None:
        context_hostname = getattr(info.context, '_plan_hostname', None)
        if not hostname:
            hostname = context_hostname
            if not hostname:
                return None
        return _get_plan_domains_for_hostname(root, hostname)

    @classmethod
    def resolve_type(cls, instance: Plan, info: GQLInfo) -> type[RestrictedPlanNode | PlanNode]:
        """
        Serve the plan's body exactly when the hostname serves the plan to this viewer.

        Deriving this from the same `status` the frontend reads is the point: the previous bug was
        two derivations of the same question disagreeing, so that a production domain reported
        itself unpublished while the plan resolved as fully readable.
        """
        domain = cls.resolve_domain(instance, info)
        if domain is None:
            return RestrictedPlanNode
        if domain.availability_for_user(info.context.user) == PlanDomainAvailability.AVAILABLE:
            return PlanNode
        return RestrictedPlanNode

    @staticmethod
    def resolve_access_requests_enabled(root: Plan, info: GQLInfo) -> bool:
        return root.features.enable_access_requests

    @staticmethod
    def resolve_access_request_eligibility_text(root: Plan, info: GQLInfo) -> str | None:
        return root.access_request_eligibility_text_i18n or None

    @staticmethod
    def resolve_status_message(root: Plan, info: GQLInfo, hostname=None) -> str | None:
        """
        Return a message to show instead of the site, or None for the default placeholder.

        See `PlanDomain.status_message_for_user`.
        """
        domain = PlanInterface.resolve_domain(root, info, hostname=hostname)
        return domain.status_message_for_user(info.context.user) if domain is not None else None


@register_graphene_node
class RestrictedPlanNode(DjangoObjectType[Plan]):
    # Declared rather than converted from the model, because graphene-django converts a model
    # field once and hands every type the same `Field` object — the one `PlanNode` has the
    # translating resolver bound onto. Sharing it would mean inheriting that resolver, and a
    # `resolve_name` here would never be reached.
    name = graphene.String(required=True)

    class Meta:
        interfaces = (PlanInterface,)
        model = Plan
        fields = ('primary_language', 'published_at', 'domain', 'domains', 'theme_identifier')

    @staticmethod
    def resolve_name(root: Plan, _info: GQLInfo) -> str:
        """
        Answer in the plan's own language, whatever language was asked for.

        A visitor who is not being served the site has not chosen a language, and there is no
        site yet to have chosen one for them. `plansForHostname` names no plan in a directive
        either, so the query language falls back to the deployment's default and would give a
        plan's sign-in page a name in a language that has nothing to do with the plan.
        `status_message_for_user` already answers in the plan's language for this reason.

        The untranslated column is that value: modeltrans keeps translations in `i18n` and the
        field itself holds the text in `primary_language`.
        """
        return root.name


def _filter_own_actions(qs: ActionQuerySet, user: User | None, plan: Plan) -> ActionQuerySet:
    """
    Filter `qs` to the actions of `plan` that the user should see on their admin dashboard.

    These are the actions they have a staff role for and, if the plan records task assignees, those with
    a task they are a contact person for.
    """
    if user is None or not user.is_staff:
        return qs.none()
    mine = qs.user_has_staff_role_for(user, plan=plan)
    if plan.features.has_action_task_assignees:
        mine |= qs.user_is_task_contact_for(user)
    return mine


class PlanNode(DjangoNode[Plan]):
    id = graphene.ID(source='identifier', required=True)
    last_action_identifier = graphene.ID()
    timezone = graphene.String(required=True)  # use string representation of timezone instead of enum
    serve_file_base_url = graphene.String(required=True)
    pages = graphene.List(graphene.NonNull(get_page_interface))
    action_list_page = graphene.Field(get_action_list_page_node)
    indicator_list_page = graphene.Field(get_indicator_list_page_node)
    category_type = graphene.Field('actions.schema.CategoryTypeNode', id=graphene.ID(required=True))
    category_types = graphene.List(
        graphene.NonNull('actions.schema.CategoryTypeNode'),
        required=True,
        usable_for_indicators=graphene.Boolean(),
        usable_for_actions=graphene.Boolean(),
    )
    actions = graphene.List(
        graphene.NonNull('actions.schema.ActionNode'),
        identifier=graphene.ID(),
        id=graphene.ID(),
        only_mine=graphene.Boolean(default_value=False),
        responsible_organization=graphene.ID(required=False),
        first=graphene.Int(required=False),
        restrict_to_publicly_visible=graphene.Boolean(default_value=True),
        required=True,
    )
    action_attribute_types = graphene.List(
        graphene.NonNull('actions.schema.AttributeTypeNode', required=True),
        required=True,
    )
    impact_groups = graphene.List(graphene.NonNull('actions.schema.ImpactGroupNode'), first=graphene.Int(), required=True)
    image = graphene.Field('images.schema.ImageNode', required=False)
    indicator_levels = graphene.List(
        graphene.NonNull('indicators.schema.IndicatorLevelNode'),
        required=True,
    )

    primary_orgs = graphene.List(graphene.NonNull('orgs.schema.OrganizationNode'), required=True)

    admin_url = graphene.String(required=False)
    view_url = graphene.String(client_url=graphene.String(required=False))
    action_report_export_view_url = graphene.String(required=False)

    main_menu = pages_schema.MainMenuNode.create_plan_menu_field()
    footer = pages_schema.FooterNode.create_plan_menu_field()
    additional_links = pages_schema.AdditionalLinksNode.create_plan_menu_field()

    # FIXME: Legacy attributes, remove later
    hide_action_identifiers = graphene.Boolean(required=True)
    hide_action_official_name = graphene.Boolean(required=True)
    hide_action_lead_paragraph = graphene.Boolean(required=True)

    features = graphene.Field(PlanFeaturesNode, required=True)
    general_content = graphene.Field('aplans.schema.SiteGeneralContentNode', required=True)
    terms = graphene.List(
        graphene.NonNull('content.schema.PlanTermNode'),
        language=graphene.String(description='Defaults to the language of the request'),
        required=True,
        description='The words the plan uses for actions, tasks, indicators and organizations, with all their forms',
    )
    all_related_plans = graphene.List(graphene.NonNull('actions.schema.PlanNode'), required=True)

    action_update_target_interval = graphene.Int()
    action_update_acceptable_interval = graphene.Int()

    superseding_plans = graphene.List(
        graphene.NonNull('actions.schema.PlanNode'),
        recursive=graphene.Boolean(default_value=False),
        required=True,
    )
    superseded_plans = graphene.List(
        graphene.NonNull('actions.schema.PlanNode'),
        recursive=graphene.Boolean(default_value=False),
        required=True,
    )
    action_status_summaries = graphene.List(
        graphene.NonNull('actions.schema.ActionStatusSummaryNode'),
        required=True,
    )
    action_timeliness_classes = graphene.List(
        graphene.NonNull('actions.schema.ActionTimelinessNode'),
        required=True,
    )

    has_indicator_relationships = graphene.Boolean()

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field='indicator_levels',
    )
    def resolve_indicator_levels(root: Plan, info: GQLInfo) -> IndicatorLevelQuerySet:
        qs = root.indicator_levels.get_queryset()
        if not root.is_visible_for_user(info.context.user):
            return qs.none()
        return qs.visible_for_user(info.context.user)

    @staticmethod
    def resolve_action_status_summaries(root: Plan, info: GQLInfo):
        return [a.get_data({'plan': root, 'cache': info.context.cache}) for a in ActionStatusSummaryIdentifier]

    @staticmethod
    def resolve_action_timeliness_classes(root: Plan, info: GQLInfo):
        return [a.get_data({'plan': root, 'cache': info.context.cache}) for a in ActionTimelinessIdentifier]

    @staticmethod
    def resolve_last_action_identifier(root: Plan, _info: GQLInfo):
        return root.get_last_action_identifier()

    @staticmethod
    def resolve_category_type(root: Plan, info: GQLInfo, id: str):
        if not root.is_visible_for_user(info.context.user):
            return None
        return root.category_types.get(id=id)

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field='category_types',
    )
    def resolve_category_types(
        root: Plan, info: GQLInfo, usable_for_indicators: bool | None = None, usable_for_actions: bool | None = None
    ):
        if not root.is_visible_for_user(info.context.user):
            return root.category_types.none()
        qs = root.category_types.all()

        if usable_for_indicators is not None:
            qs = qs.filter(usable_for_indicators=usable_for_indicators)
        if usable_for_indicators is not None:
            qs = qs.filter(usable_for_indicators=usable_for_indicators)
        return qs.order_by('pk')

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field='impact_groups',
    )
    def resolve_impact_groups(root: Plan, _info: GQLInfo, first: int | None = None):
        qs = root.impact_groups.all()
        if first is not None:
            qs = qs[0:first]
        return qs.order_by('pk')

    @staticmethod
    def resolve_serve_file_base_url(_root: Plan, info: GQLInfo):
        request = info.context
        return request.build_absolute_uri('/').rstrip('/')

    @staticmethod
    def resolve_pages(root: Plan, _info: GQLInfo):
        root_page: Page | None = root.root_page
        if not root_page:
            return None
        return root_page.get_descendants(inclusive=True).live().public().type(AplansPage).specific()

    @staticmethod
    @gql_optimizer.resolver_hints(
        prefetch_related='action_implementation_phases',
    )
    def resolve_action_implementation_phases(root: Plan, _info: GQLInfo) -> list[ActionImplementationPhase]:
        # Where the optimizer has not prefetched them, as under `relatedPlanActions { plan }`,
        # prefetch onto the instance: the actions of a plan share it, so this queries once per plan.
        prefetch_related_objects([root], 'action_implementation_phases')
        # A list, so that the list field does not query again.
        return list(root.action_implementation_phases.all())

    @staticmethod
    def resolve_action_list_page(root: Plan, info: GQLInfo):
        return info.context.cache.for_plan(root).action_list_page

    @staticmethod
    def resolve_indicator_list_page(root: Plan, info: GQLInfo) -> IndicatorListPage | None:
        return info.context.cache.for_plan(root).indicator_list_page

    @staticmethod
    def resolve_view_url(root: Plan, info: GQLInfo, client_url: str | None = None):
        validate_client_url(client_url)
        # The request's plan cache has the plan's domains prefetched; `root` may be a separate
        # instance for every row of a listing, e.g. each indicator's `plans`.
        plan = info.context.cache.for_plan_id(root.id).plan
        return plan.get_view_url(client_url=client_url, active_locale=get_language(), request=info.context)

    @staticmethod
    def resolve_admin_url(root: Plan, info: GQLInfo):
        if not root.is_visible_for_user(info.context.user):
            return None
        client_plan = root.clients.first()
        if client_plan is None:
            return None
        return client_plan.client.get_admin_url()

    @staticmethod
    def resolve_action_report_export_view_url(root: Plan, info: GQLInfo) -> str:
        return info.context.build_absolute_uri(reverse('action-report-export', kwargs={'plan_identifier': root.identifier}))

    @staticmethod
    # Empty hints, so that the optimizer does not prefetch all of the plan's actions: the resolver filters
    # them, which would query them again. The resolver optimizes the actions it returns instead.
    @gql_optimizer.resolver_hints()
    def resolve_actions(
        root: Plan,
        info: GQLInfo,
        identifier=None,
        id=None,
        only_mine=False,
        restrict_to_publicly_visible=True,
        responsible_organization=None,
        first: int | None = None,
    ):
        user = info.context.user
        qs = root.actions.get_queryset()
        qs = qs.visible_for_user(user).filter(plan=root)
        if identifier:
            qs = qs.filter(identifier=identifier)
        if id:
            qs = qs.filter(id=id)
        if only_mine:
            qs = _filter_own_actions(qs, user_or_none(user), root)
        if responsible_organization:
            try:
                responsible_organization_id = int(responsible_organization)
            except ValueError:
                raise GraphQLError(
                    f"Invalid 'responsibleOrganization' value: {responsible_organization!r}",
                ) from None
            qs = qs.filter(responsible_organizations=responsible_organization_id)

        qs = gql_optimizer.query(qs, info)
        if first is not None and first > 0:
            qs = qs[0:first]

        return qs

    @staticmethod
    def resolve_action_attribute_types(root: Plan, info: GQLInfo):
        user = info.context.user
        attribute_types = AttributeType.objects.for_actions(root).order_by('pk')
        # Visibility also reads fields that the client may have omitted.
        attribute_types = gql_optimizer.query(attribute_types, info).defer(None)
        return [at for at in attribute_types if at.is_instance_visible_for(user, root, None)]

    @staticmethod
    def resolve_terms(root: Plan, _info: GQLInfo, language: str | None = None) -> list[PlanTermNode]:
        from content.schema import PlanTermNode
        from content.terms import Concept, normalize_language

        plan_languages = {normalize_language(lang) for lang in [root.primary_language, *(root.other_languages or [])]}
        if language is None:
            # The request's language (`@locale`), if the plan has it
            language = get_language() or root.primary_language
            if normalize_language(language) not in plan_languages:
                language = root.primary_language
        elif normalize_language(language) not in plan_languages:
            raise GraphQLError('unsupported language: %s' % language)
        return [PlanTermNode.from_term(root.get_term(concept, language)) for concept in Concept]

    @staticmethod
    def resolve_primary_orgs(root: Plan, _info: GQLInfo) -> OrganizationQuerySet:
        if not root.features.has_action_primary_orgs:
            return Organization.objects.qs.none()
        qs = Action.objects.filter(plan=root).values_list('primary_org').distinct()
        return Organization.objects.qs.filter(id__in=qs)

    @staticmethod
    @gql_optimizer.resolver_hints(
        select_related=('features',),
    )
    def resolve_hide_action_identifiers(root: Plan, _info: GQLInfo):
        return not root.features.show_action_identifiers

    @staticmethod
    @gql_optimizer.resolver_hints(
        select_related=('features',),
    )
    def resolve_hide_action_lead_paragraph(root: Plan, _info: GQLInfo):
        return not root.features.has_action_lead_paragraph

    @staticmethod
    @gql_optimizer.resolver_hints(
        select_related=('features',),
    )
    def resolve_hide_action_official_name(root: Plan, _info: GQLInfo):
        return not root.features.has_action_official_name

    @staticmethod
    def resolve_parent(root: Plan, info: GQLInfo) -> Plan | None:
        parent = root.parent
        if parent is None:
            return None
        if not parent.is_visible_for_user(info.context.user):
            return None
        return parent

    @staticmethod
    def resolve_all_related_plans(root: Plan, info: GQLInfo) -> PlanQuerySet:
        # NOTE: The previous select_related=('parent',) optimizer hint was removed
        # because it conflicts with graphene-django-optimizer's field deferral when
        # the client doesn't also request `parent` on the same Plan type.
        return root.get_all_related_plans().in_hierarchy_order().visible_for_user(info.context.user)

    @staticmethod
    def resolve_children(root: Plan, info: GQLInfo) -> PlanQuerySet:
        qs = Plan.objects.qs.filter(parent=root).in_hierarchy_order()
        return qs.visible_for_user(info.context.user)

    @staticmethod
    @gql_optimizer.resolver_hints(
        select_related=('image',),
        only=('image',),
    )
    def resolve_image(root: Plan, info: GQLInfo):
        image = root.image
        if image is not None:
            prefetch_selected_renditions(image, info)
        return image

    @staticmethod
    @gql_optimizer.resolver_hints(
        select_related=('primary_action_classification',),
        only=('primary_action_classification',),
    )
    def resolve_primary_action_classification(root: Plan, _info: GQLInfo):
        return root.primary_action_classification

    @staticmethod
    @gql_optimizer.resolver_hints(
        select_related=('secondary_action_classification',),
        only=('secondary_action_classification',),
    )
    def resolve_secondary_action_classification(root: Plan, _info: GQLInfo):
        return root.secondary_action_classification

    @staticmethod
    def resolve_action_update_target_interval(root: Plan, _info: GQLInfo):
        return root.action_update_target_interval

    @staticmethod
    def resolve_action_update_acceptable_interval(root: Plan, _info: GQLInfo):
        return root.action_update_acceptable_interval

    @staticmethod
    def resolve_superseding_plans(root: Plan, info: GQLInfo, recursive: bool = False):
        return root.get_superseding_plans(recursive, info.context.user)

    @staticmethod
    def resolve_superseded_plans(root: Plan, info: GQLInfo, recursive: bool = False):
        return root.get_superseded_plans(recursive).visible_for_user(info.context.user)

    @staticmethod
    def resolve_superseded_by(root: Plan, info: GQLInfo) -> Plan | None:
        superseded_by = root.superseded_by
        return superseded_by.get_if_visible(info.context.user) if superseded_by else None

    @staticmethod
    def resolve_has_indicator_relationships(root: Plan, info: GQLInfo):
        return root.has_indicator_relationships(info.context.user)

    # Community engagement: Pledges
    pledge = graphene.Field(
        'actions.schema.PledgeNode',
        id=graphene.ID(),
        slug=graphene.String(),
    )
    pledges = graphene.List(graphene.NonNull('actions.schema.PledgeNode'))
    pledge_form_fields = graphene.List(
        graphene.NonNull('actions.schema.PledgeFormFieldNode'),
        required=True,
        description='Fields shown to a community member when they commit to a pledge.',
    )
    pledge_feedback_enabled = graphene.Boolean(
        required=True,
        description='Whether pledge pages show a rating scale and comment form for feedback.',
    )
    pledge_terms_url = graphene.String(description='Terms of use people accept when creating a pledge account.')
    pledge_privacy_url = graphene.String(description='Privacy notice linked when creating a pledge account.')
    pledge_account_title = graphene.String(description='Title of the invitation to create a pledge account.')
    pledge_account_description = graphene.String(description='Text of the invitation to create a pledge account.')
    pledge_marketing_consent_label = graphene.String(
        description='Label of the marketing consent checkbox; null when the plan does not ask for marketing consent.'
    )

    @staticmethod
    def resolve_pledge(root: Plan, info: GQLInfo, id: str | None = None, slug: str | None = None):
        if not root.features.enable_community_engagement:
            return None

        if id:
            pledge = Pledge.objects.filter(plan=root, id=id).first()
            if pledge is None:
                return None
            return pledge.get_translation_for_language(get_language())

        qs = Pledge.objects.filter(plan=root, locale=_get_active_wagtail_locale())
        if slug:
            return qs.filter(slug=slug).first()
        return None

    @staticmethod
    def resolve_pledge_terms_url(root: Plan, info: GQLInfo) -> str | None:
        return root.pledge_terms_url or None

    @staticmethod
    def resolve_pledge_privacy_url(root: Plan, info: GQLInfo) -> str | None:
        return root.pledge_privacy_url or None

    @staticmethod
    def resolve_pledge_account_title(root: Plan, info: GQLInfo) -> str | None:
        return root.pledge_account_title_i18n or None

    @staticmethod
    def resolve_pledge_account_description(root: Plan, info: GQLInfo) -> str | None:
        return root.pledge_account_description_i18n or None

    @staticmethod
    def resolve_pledge_marketing_consent_label(root: Plan, info: GQLInfo) -> str | None:
        return root.pledge_marketing_consent_label_i18n or None

    @staticmethod
    def resolve_pledge_form_fields(root: Plan, info: GQLInfo):
        if not root.features.enable_community_engagement:
            return []
        return root.pledge_form_fields.all()

    @staticmethod
    def resolve_pledges(root: Plan, info: GQLInfo):
        if not root.features.enable_community_engagement:
            return None

        return _annotate_shared_pledge_commitment_count(
            Pledge.objects.filter(plan=root, locale=_get_active_wagtail_locale()),
        ).order_by('order')

    class Meta:
        model = Plan
        interfaces = (PlanInterface,)
        fields = public_fields(Plan)


type AttributeObject = (
    AttributeCategoryChoice
    | AttributeChoiceModel
    | AttributeChoiceWithText
    | AttributeText
    | AttributeRichText
    | AttributeNumericValue
)


class AttributeInterface(graphene.Interface[AttributeObject]):
    id = graphene.ID(required=True)
    type_ = graphene.Field('actions.schema.AttributeTypeNode', name='type', required=True)
    key = graphene.String(required=True)
    key_identifier = graphene.String(required=True)

    @staticmethod
    def resolve_key(root: AttributeObject, _info: GQLInfo):
        return root.type.name

    @staticmethod
    def resolve_key_identifier(root: AttributeObject, _info: GQLInfo):
        return root.type.identifier

    @staticmethod
    def resolve_id(root: AttributeObject, _info: GQLInfo):
        return getattr(root, 'pk', None) or f'unpublished-{uuid.uuid4()}'

    @staticmethod
    def resolve_type_(root: AttributeObject, _info: GQLInfo) -> AttributeType:
        return root.type

    @classmethod
    def resolve_type(cls, instance: AttributeObject, _info: GQLInfo) -> type[graphene.ObjectType[Any]] | None:
        if isinstance(instance, AttributeText):
            return AttributeTextNode
        if isinstance(instance, AttributeRichText):
            return AttributeRichTextNode
        if isinstance(instance, (AttributeChoiceModel, AttributeChoiceWithText)):
            return AttributeChoice
        if isinstance(instance, AttributeNumericValue):
            return AttributeNumericValueNode
        if isinstance(instance, AttributeCategoryChoice):
            return AttributeCategoryChoiceNode
        return None


@register_graphene_node
class AttributeChoice(graphene.ObjectType[AttributeChoiceModel | AttributeChoiceWithText]):
    id = graphene.ID(required=True)
    choice = graphene.Field(
        'actions.schema.AttributeTypeChoiceOptionNode',
        required=False,
    )
    text = graphene.String(required=False)

    @staticmethod
    def resolve_id(root: AttributeChoiceModel | AttributeChoiceWithText, _info: GQLInfo):
        if isinstance(root, AttributeChoiceModel):
            prefix = 'C'
        else:
            prefix = 'CT'
        return f'{prefix}{root.pk}'

    def resolve_text(self, _info: GQLInfo):
        return getattr(self, 'text_i18n', None)

    class Meta:
        interfaces = (AttributeInterface,)


@register_django_node
class AttributeTextNode(DjangoNode[AttributeText]):
    value = graphene.String(required=True)

    @staticmethod
    def resolve_value(root: AttributeText, _info: GQLInfo):
        return root.text_i18n

    class Meta:
        model = AttributeText
        interfaces = (AttributeInterface,)
        # We expose `value` instead of `text`
        fields = public_fields(AttributeText, remove_fields=['text'])


@register_django_node
class AttributeRichTextNode(DjangoNode[AttributeRichText]):
    value = graphene.String(required=True)

    @staticmethod
    def resolve_value(root: AttributeRichText, _info: GQLInfo):
        return RichText(root.text_i18n)

    class Meta:
        model = AttributeRichText
        interfaces = (AttributeInterface,)
        # We expose `value` instead of `text`
        fields = public_fields(AttributeRichText, remove_fields=['text'])


@register_django_node
class AttributeCategoryChoiceNode(DjangoNode[AttributeCategoryChoice]):
    class Meta:
        model = AttributeCategoryChoice
        interfaces = (AttributeInterface,)
        fields = public_fields(AttributeCategoryChoice)


@register_django_node
class AttributeNumericValueNode(DjangoNode[AttributeNumericValue]):
    class Meta:
        model = AttributeNumericValue
        interfaces = (AttributeInterface,)
        fields = public_fields(AttributeNumericValue)


@register_django_node
class CategoryLevelNode(DjangoNode[CategoryLevel]):
    class Meta:
        model = CategoryLevel
        fields = public_fields(CategoryLevel)


def django_choices_to_graphene(field: models.Field[Any, Any]):
    from graphene_django.registry import get_global_registry

    registry = get_global_registry()
    graphene_type = convert_django_field_with_choices(field, registry=registry, convert_choices_to_enum=True)
    return graphene_type._type._of_type


AttributeTypeFormat = django_choices_to_graphene(AttributeType._meta.get_field('format'))  # pyright: ignore[reportArgumentType]


@register_django_node
class AttributeTypeNode(DjangoNode[AttributeType]):
    format = graphene.Field(AttributeTypeFormat, required=True)
    choice_options = graphene.List(graphene.NonNull('actions.schema.AttributeTypeChoiceOptionNode'), required=True)

    class Meta:
        # `choiceOptions` returns ALL options including archived ones. Each
        # option exposes `isActive` so clients can filter for selection UIs
        # while still resolving the labels of historical values (e.g. the
        # spreadsheet table editor receives raw choice PKs via REST and needs
        # the corresponding names regardless of archive state).
        model = AttributeType
        fields = public_fields(AttributeType)

    @staticmethod
    @gql_optimizer.resolver_hints(prefetch_related='choice_options')
    def resolve_choice_options(root: AttributeType, info: GQLInfo) -> list[AttributeTypeChoiceOption]:
        if 'choice_options' in getattr(root, '_prefetched_objects_cache', {}):
            return list(root.choice_options.all())
        return info.context.cache.get_attribute_type_choice_options(root)


@register_django_node
class AttributeTypeChoiceOptionNode(DjangoNode[AttributeTypeChoiceOption]):
    class Meta:
        model = AttributeTypeChoiceOption
        fields = public_fields(AttributeTypeChoiceOption)


class HasLeadParagraph(Protocol):
    lead_paragraph: str | None


# TODO: Remove this when production UI is updated
class ResolveShortDescriptionFromLeadParagraphShim:
    short_description = graphene.String()

    @staticmethod
    def resolve_short_description(root: HasLeadParagraph, _info: GQLInfo) -> str | None:
        return root.lead_paragraph


CategoryTypeSelectWidget = django_choices_to_graphene(CategoryType._meta.get_field('select_widget'))  # pyright: ignore[reportArgumentType]


@register_django_node
class CategoryTypeNode(ResolveShortDescriptionFromLeadParagraphShim, DjangoNode[CategoryType]):
    attribute_types = graphene.List(graphene.NonNull(AttributeTypeNode), required=True)
    selection_type = graphene.NonNull(
        CategoryTypeSelectWidget,
        description=str(CategoryType._meta.get_field('select_widget').help_text),  # pyright: ignore[reportAttributeAccessIssue]
    )
    categories = graphene.List(
        graphene.NonNull('actions.schema.CategoryNode'),
        only_root=graphene.Boolean(default_value=False),
        only_with_actions=graphene.Boolean(default_value=False),
        required=True,
    )

    class Meta:
        model = CategoryType
        fields = public_fields(CategoryType, remove_fields=['select_widget'])

    @staticmethod
    def resolve_attribute_types(root: CategoryType, info: GQLInfo) -> list[AttributeType]:
        user = info.context.user
        # Not `root.plan`: on `planCategories { type }` each category has its own category type instance, which
        # would query the plan again.
        plan = info.context.cache.for_plan_id(root.plan_id).plan
        attribute_types = root.attribute_types.order_by('pk')
        return [at for at in attribute_types if at.is_instance_visible_for(user, plan, None)]

    @staticmethod
    def resolve_levels(root: CategoryType, info: GQLInfo) -> list[CategoryLevel]:
        return info.context.cache.for_plan_id(root.plan_id).get_category_levels(root)

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field='select_widget',
    )
    def resolve_selection_type(root: CategoryType, _info: GQLInfo):
        return root.select_widget

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field='categories',
    )
    def resolve_categories(root: CategoryType, _info: GQLInfo, only_root: bool, only_with_actions: bool):
        qs = root.categories.all()
        if only_with_actions:
            with_actions = set()
            categories = {cat.pk: cat for cat in qs.prefetch_related('actions')}
            for cat in categories.values():
                if cat.actions.count() == 0:
                    continue
                with_actions.add(cat)
                parent_pk = cat.parent_id
                while parent_pk is not None:
                    parent = categories[parent_pk]
                    with_actions.add(parent)
                    parent_pk = parent.parent_id
            if only_root:
                return [c for c in with_actions if c.parent_id is None]
            return list(with_actions)
        if only_root:
            qs = qs.filter(parent__isnull=True)
        return qs

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field=('plan',),
    )
    def resolve_plan(root: CategoryType, info: GQLInfo) -> Plan | None:
        return root.plan.get_if_visible(info.context.user)


@register_django_node
class CommonCategoryTypeNode(ResolveShortDescriptionFromLeadParagraphShim, DjangoNode[CommonCategoryType]):
    class Meta:
        model = CommonCategoryType
        fields = public_fields(CommonCategoryType)


def get_translated_category_page(_info, **_kwargs) -> Prefetch:  # pyright: ignore[reportMissingTypeArgument]
    qs = CategoryPage.objects.filter(locale__language_code__iexact=get_language())
    return Prefetch('category_pages', to_attr='category_pages_locale', queryset=qs)


def _visible_related_indicators_attr(plan: Plan | None) -> str:
    """
    Return the attribute to prefetch the visible related indicators of a plan's actions into.

    The attribute is named after the order of the indicators, so that the indicators of an action are
    only used if its plan orders them in the same way.
    """
    from actions.models.features import OrderBy

    ordering = plan.features.indicator_ordering if plan is not None else OrderBy.NONE
    if plan is not None and ordering == OrderBy.NAME:
        return f'_visible_related_indicators_by_name_{plan.primary_language}'
    return f'_visible_related_indicators_by_{ordering}'


def prefetch_visible_related_indicators(info: GQLInfo, *_args) -> Prefetch:  # pyright: ignore[reportMissingTypeArgument]
    """
    Prefetch the related indicators of actions that the user may see, ordered as the active plan orders them.

    `ActionNode.resolve_related_indicators()` queries the related indicators of an action again if its plan
    orders them differently.
    """
    from indicators.models import ActionIndicator

    qs = ActionIndicator.objects.get_queryset().visible_for_user(user_or_none(info.context.user))
    # The organization gives the language of the indicator's translated fields
    qs = qs.select_related('indicator__organization')
    plan = info.context.active_plan
    if plan is not None:
        qs = qs.order_by_setting(plan)
    return Prefetch('related_indicators', queryset=qs, to_attr=_visible_related_indicators_attr(plan))


def prefetch_category_icons(_info: GQLInfo, *_args) -> list[Prefetch]:  # pyright: ignore[reportMissingTypeArgument]
    """Prefetch the icons of categories and their common categories, which `Category.get_icon()` chooses from."""
    return [
        Prefetch('icons', queryset=CategoryIcon.objects.select_related('image')),
        Prefetch('common__icons', queryset=CommonCategoryIcon.objects.select_related('image')),
    ]


def prefetch_visible_category_actions(info: GQLInfo, **_kwargs) -> Prefetch:  # pyright: ignore[reportMissingTypeArgument]
    # `plan` is joined because an action's translated fields take their fallback language from it.
    qs = Action.objects.get_queryset().visible_for_user(info.context.user).select_related('plan')
    return Prefetch('actions', to_attr='visible_actions', queryset=qs)


def prefetch_workflow_states(_info, **_kwargs) -> Prefetch:  # pyright: ignore[reportMissingTypeArgument]
    workflow_states = (
        WorkflowState.objects
        .get_queryset()
        .active()
        .select_related(
            'current_task_state__task',
        )
    )
    return Prefetch(
        '_workflow_states',
        queryset=workflow_states,
        to_attr='_current_workflow_states',
    )


def _prefetched_attributes_attr(relation_name: str) -> str:
    return f'prefetched_{relation_name}'


def prefetch_attributes(_info: GQLInfo, *_args) -> list[Prefetch]:  # pyright: ignore[reportMissingTypeArgument]
    """
    Prefetch the attributes of each `ModelWithAttributes` relation into a list.

    Without `to_attr`, Django builds a filtered queryset for every object and relation to hold the
    prefetched rows, and for generic relations that costs more than the query itself. The attributes'
    `content_object` is not prefetched: it is the object they were prefetched for, and
    `_saved_attributes()` sets it.
    """
    prefetches = []
    for relation_name in ModelWithAttributes.ATTRIBUTE_RELATIONS:
        model = Action._meta.get_field(relation_name).related_model
        assert isinstance(model, type)
        related = ['type']
        if relation_name in ('choice_attributes', 'choice_with_text_attributes'):
            related.append('choice__type')
        qs = model._default_manager.select_related(*related)
        prefetches.append(Prefetch(relation_name, queryset=qs, to_attr=_prefetched_attributes_attr(relation_name)))
    return prefetches


def _saved_attributes(obj: ModelWithAttributes) -> list[Attribute]:
    attributes: list[Attribute] = []
    for relation_name in ModelWithAttributes.ATTRIBUTE_RELATIONS:
        prefetched: list[Attribute] | None = getattr(obj, _prefetched_attributes_attr(relation_name), None)
        if prefetched is None:
            attributes += getattr(obj, relation_name).all()
            continue
        for attribute in prefetched:
            attribute.content_object = obj
        attributes += prefetched
    return attributes


class AttributesMixin:
    attributes = graphene.List(graphene.NonNull(AttributeInterface), id=graphene.ID(required=False), required=True)

    @staticmethod
    @gql_optimizer.resolver_hints(
        prefetch_related=prefetch_attributes,
    )
    def resolve_attributes(root: ModelWithAttributes, info: GQLInfo, id: str | None = None):
        request = info.context
        attr_source = getattr(root, 'get_attributes_source', None)
        if attr_source is not None:
            root = attr_source()
            assert isinstance(root, ModelWithAttributes)

        plan_identifier = info.variable_values.get('plan')
        if not is_plan_context_active(info):
            # All current ModelWithAttributes subclasses also inherit PlanRelatedModel, but Python can't express that
            # intersection type in the method signature yet.
            assert isinstance(root, PlanRelatedModel)
            obj_plan = root.get_plans()[0]
            cache = info.context.cache.for_plan(obj_plan)
            plan = cache.plan
        else:
            plan = get_plan_from_context(info, plan_identifier)

        def filter_attrs(attributes: Iterable[Attribute]) -> list[Attribute]:
            result = []
            for attribute in attributes:
                id_mismatch = id is not None and attribute.type.identifier != id
                if not id_mismatch and attribute.is_visible_for_user(request.user, plan):
                    result.append(attribute)
            return result

        attributes: list[Attribute] = []
        if root.draft_attributes:
            attribute_types = root.get_visible_attribute_types(request.user)
            for attribute_type in attribute_types:
                try:
                    attribute_value = root.draft_attributes.get_value_for_attribute_type(attribute_type)
                except KeyError:
                    message = (
                        f'Could not get value for attribute type {attribute_type.instance.pk} on '
                        f'{root._meta.model.__name__} {root.id}; skipping this attribute type'
                    )
                    logger.warning(message)
                    sentry_sdk.capture_message(message)
                    continue
                instance = attribute_value.instantiate_attribute(attribute_type, root)
                attributes.append(instance)
        else:
            attributes = filter_attrs(_saved_attributes(root))
        return sorted(attributes, key=lambda a: a.type.order)


def indicators_schema():
    from indicators import schema

    return schema


@strawberry_django.type(IndicatorCategoryRelationshipModel, description='A relationship between an indicator and a category')
class IndicatorCategoryRelationship:
    id: auto
    indicator: Annotated[IndicatorNode, strawberry.lazy('indicators.schema')]
    type: IndicatorCategoryRelationshipType


@register_django_node
class CategoryNode(ResolveShortDescriptionFromLeadParagraphShim, AttributesMixin, DjangoNode[Category]):
    image = graphene.Field('images.schema.ImageNode')
    level = graphene.Field(CategoryLevelNode)
    actions = graphene.List(graphene.NonNull('actions.schema.ActionNode'))
    icon_image = graphene.Field('images.schema.ImageNode')
    icon_svg_url = graphene.String()
    category_page = graphene.Field(grapple_registry.pages[CategoryPage])
    datasets = graphene.List(graphene.NonNull('datasets.schema.DatasetNode'), required=True)
    indicator_relationships = graphene.List(graphene.NonNull(IndicatorCategoryRelationship), required=True)
    change_log_message = graphene.Field('actions.schema.ChangeLogMessageInterface')

    @staticmethod
    def _resolve_field_with_fallback_to_common(root: Category, field_name: str):
        value = getattr(root, field_name)
        if value or root.common is None:
            return value
        return getattr(root.common, field_name)

    @staticmethod
    def resolve_image(root: Category, info: GQLInfo):
        image = CategoryNode._resolve_field_with_fallback_to_common(root, 'image')
        if image is not None:
            prefetch_selected_renditions(image, info)
        return image

    @staticmethod
    def resolve_level(root: Category, info: GQLInfo):
        max_depth = 5
        plan_cache = info.context.cache.for_plan_id(root.type.plan_id)
        depth = plan_cache.get_category_depth(root, max_depth)
        if depth is None:
            depth = 0
            obj = root
            # Uh oh, Category is not a tree model yet
            while obj.parent is not None:
                obj = obj.parent
                depth += 1
                if depth == max_depth:
                    break

        levels = plan_cache.get_category_levels(root.type)
        if depth >= len(levels):
            return None
        return levels[depth]

    @staticmethod
    @gql_optimizer.resolver_hints(
        prefetch_related=prefetch_visible_category_actions,
    )
    def resolve_actions(root: Category, info: GQLInfo) -> list[Action] | ActionQuerySet:
        if hasattr(root, 'visible_actions'):
            return root.visible_actions  # pyright: ignore
        return root.actions.get_queryset().visible_for_user(info.context.user).select_related('plan')

    @staticmethod
    @gql_optimizer.resolver_hints(
        prefetch_related=('indicator_relationships',),
    )
    def resolve_indicator_relationships(root: Category, info: GQLInfo) -> list[IndicatorCategoryRelationshipModel]:
        return list(root.indicator_relationships.all())

    @staticmethod
    @gql_optimizer.resolver_hints(
        prefetch_related=get_translated_category_page,
    )
    def resolve_category_page(root: Category, _info: GQLInfo):
        # If we have prefetched the page in the right locale, use that
        if hasattr(root, 'category_pages_locale'):
            pages = root.category_pages_locale  # pyright: ignore
            if not len(pages):
                return None
            return pages[0]

        try:
            return root.category_pages.get(locale__language_code__iexact=get_language())
        except CategoryPage.DoesNotExist:
            return None

    @staticmethod
    @gql_optimizer.resolver_hints(
        prefetch_related=prefetch_category_icons,
        select_related=('common',),
        only=('common',),
    )
    def resolve_icon_image(root: Category, _info: GQLInfo):
        icon = root.get_icon(get_language())
        if icon:
            return icon.image
        return None

    @staticmethod
    @gql_optimizer.resolver_hints(
        prefetch_related=prefetch_category_icons,
        select_related=('common',),
        only=('common',),
    )
    def resolve_icon_svg_url(root: Category, info: GQLInfo):
        icon = root.get_icon(get_language())
        if icon and icon.image.filename.endswith('.svg'):
            return info.context.build_absolute_uri(icon.image.file.url)
        return None

    @staticmethod
    def resolve_help_text(root: Category, _info: GQLInfo):
        return CategoryNode._resolve_field_with_fallback_to_common(root, 'help_text_i18n')

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field='lead_paragraph',
        select_related=('type__plan'),
        only=('lead_paragraph', 'i18n', 'type__plan__primary_language', 'type__plan__primary_language_lowercase'),
    )
    def resolve_lead_paragraph(root: Category, _info: GQLInfo):
        return CategoryNode._resolve_field_with_fallback_to_common(root, 'lead_paragraph_i18n')

    @staticmethod
    def resolve_datasets(root: Category, _info: GQLInfo):
        category_content_type = ContentType.objects.get_for_model(Category)
        return Dataset.objects.filter(
            scope_content_type=category_content_type,
            scope_id=root.id,
        )

    @staticmethod
    def resolve_change_log_message(root: Category, info: GQLInfo):
        return root.get_public_change_log_message()

    class Meta:
        model = Category
        fields = public_fields(Category, add_fields=['level', 'icon_image', 'icon_svg_url'])


@register_django_node
class CommonCategoryNode(ResolveShortDescriptionFromLeadParagraphShim, DjangoNode[CommonCategory]):
    icon_image = graphene.Field('images.schema.ImageNode')
    icon_svg_url = graphene.String()
    category_instances = graphene.List(graphene.NonNull(CategoryNode), required=True)

    @staticmethod
    def resolve_icon_image(root: CommonCategory, _info: GQLInfo):
        icon = root.get_icon(get_language())
        if icon:
            return icon.image
        return None

    @staticmethod
    def resolve_icon_svg_url(root, info: GQLInfo):
        icon = root.get_icon(get_language())
        if icon and icon.image.filename.endswith('.svg'):
            return info.context.build_absolute_uri(icon.image.file.url)
        return None

    @staticmethod
    def resolve_category_instances(root: CommonCategory, info: GQLInfo):
        return root.category_instances.filter(type__plan=Plan.objects.get_queryset().live().visible_for_user(info.context.user))

    class Meta:
        model = CommonCategory
        fields = public_fields(CommonCategory)


def _get_pledge_body_field() -> graphene.Field:
    """
    Create a typed GraphQL field for Pledge.body StreamField.

    This uses grapple's make_grapple_streamfield to create a proper union type
    for the body field's blocks (RichTextBlock, QuestionAnswerBlock, LargeImageBlock)
    instead of returning generic stream data.
    """
    # TODO: We should probably make that generic and put it next to make_grapple_streamfield().
    # Get the grapple field resolver
    grapple_field_resolver = make_grapple_streamfield(lambda: Pledge, 'body')
    result = grapple_field_resolver()

    # Handle the result - can be GraphQLField or tuple of (GraphQLField, wrapper_callable)
    if isinstance(result, tuple):
        graphql_field, wrapper_callable = result
        field_type = graphql_field.field_type
        return wrapper_callable(field_type)
    # Single block type case - return as graphene.Field directly
    # Note: field_type is already wrapped with NonNull if required=True was passed to GraphQLField
    graphql_field = result
    return graphene.Field(graphql_field.field_type)


@register_django_node
class PledgeNode(AttributesMixin, DjangoNode[Pledge]):
    actions = graphene.List(graphene.NonNull('actions.schema.ActionNode'))
    image = graphene.Field('images.schema.ImageNode')
    commitment_count = graphene.Int(required=True, description='Number of commitments to this pledge')

    # Use grapple's streamfield handling for typed body blocks
    body = _get_pledge_body_field()

    class Meta:
        model = Pledge
        fields = [
            'id',
            'uuid',
            'name',
            'slug',
            'description',
            'image',
            # 'body' is defined as a class attribute above, not auto-converted
            'resident_count',
            'impact_statement',
            'local_equivalency',
            'actions',
            'plan',
            'order',
        ]

    @staticmethod
    def resolve_actions(root: Pledge, info: GQLInfo):
        return root.actions.get_queryset().visible_for_user(info.context.user)

    @staticmethod
    def resolve_image(root: Pledge, _info: GQLInfo):
        return root.image

    @staticmethod
    def resolve_commitment_count(root: Pledge, _info: GQLInfo) -> int:
        # Use pre-annotated count from resolve_pledges when available to avoid N+1 queries
        if hasattr(root, '_commitment_count'):
            return root._commitment_count  # type: ignore[return-value]
        return PledgeCommitment.objects.filter(pledge__translation_key=root.translation_key).count()


class PledgeFormFieldNode(DjangoNode[PledgeFormField]):
    class Meta:
        model = PledgeFormField
        fields = public_fields(PledgeFormField)


class PledgeCommitmentNode(DjangoNode[PledgeCommitment]):
    pledge = graphene.Field(PledgeNode)

    class Meta:
        model = PledgeCommitment
        fields = [
            'id',
            'pledge',
            'created_at',
        ]

    @staticmethod
    def resolve_pledge(root: PledgeCommitment, info: GQLInfo) -> Pledge | None:
        pledge = root.pledge
        if not pledge.plan.features.enable_community_engagement:
            return None
        primary_pledge = pledge.get_primary_translation()
        return primary_pledge.get_translation_for_language(get_language())


class PublicUserNode(DjangoNode[PublicUser]):
    commitments = graphene.List(
        graphene.NonNull(PledgeCommitmentNode),
        plan=graphene.ID(description='Filter commitments by plan identifier'),
    )

    class Meta:
        model = PublicUser
        fields = [
            'id',
            'uuid',
            'email',
            'user_data',
            'email_verified_at',
            'created_at',
        ]

    @staticmethod
    def _token_owner_matches(root: PublicUser, info: GQLInfo) -> bool:
        token_owner = _resolve_public_user_from_token(info)
        return token_owner is not None and token_owner.pk == root.pk

    @staticmethod
    def resolve_email(root: PublicUser, info: GQLInfo) -> str | None:
        if not PublicUserNode._token_owner_matches(root, info):
            return None
        return root.email

    @staticmethod
    def resolve_email_verified_at(root: PublicUser, info: GQLInfo):
        if not PublicUserNode._token_owner_matches(root, info):
            return None
        return root.email_verified_at

    @staticmethod
    def resolve_commitments(root: PublicUser, info: GQLInfo, plan: str | None = None):
        qs = root.commitments.filter(
            pledge__plan__features__enable_community_engagement=True,
        ).select_related('pledge', 'pledge__plan', 'pledge__plan__features')
        if plan is not None:
            qs = qs.filter(pledge__plan__identifier=plan)
        return qs


class ScenarioNode(DjangoNode[Scenario]):
    class Meta:
        model = Scenario
        fields = public_fields(Scenario)


class ImpactGroupNode(DjangoNode[ImpactGroup]):
    class Meta:
        model = ImpactGroup
        fields = public_fields(ImpactGroup)

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field=('plan'),
    )
    def resolve_plan(root: ImpactGroup, info: GQLInfo) -> Plan | None:
        return root.plan.get_if_visible(info.context.user)


class ImpactGroupActionNode(DjangoNode[ImpactGroupAction]):
    class Meta:
        model = ImpactGroupAction
        fields = public_fields(ImpactGroupAction)


class MonitoringQualityPointNode(DjangoNode[MonitoringQualityPoint]):
    name = graphene.String()
    description_yes = graphene.String()
    description_no = graphene.String()

    class Meta:
        model = MonitoringQualityPoint
        fields = public_fields(MonitoringQualityPoint)

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field=('plan'),
    )
    def resolve_plan(root: MonitoringQualityPoint, info: GQLInfo) -> Plan | None:
        return root.plan.get_if_visible(info.context.user)


def _user_is_among_contact_persons(user: User, rows: Iterable[ActionContactPerson | ActionTaskContactPerson]) -> bool:
    """Tell whether the user's person is one of the given contact-person rows, e.g. those of a draft."""
    person = user.get_corresponding_person()
    if person is None:
        return False
    return any(row.person_id == person.pk for row in rows)


def _plan_cache_for_task(task: ActionTask, info: GQLInfo) -> PlanSpecificCache | None:
    """
    Return the cache of the plan that owns `task`, or None if that plan is not visible to the user.

    The plan is resolved from the task, not from the query context: `relatedPlanActions(plan: A)`
    returns actions belonging to plans related to A while leaving A in the context, so trusting the
    context would apply A's contact-person privacy settings to another plan's people.

    This costs no query per row — the action is already attached to the task by the related manager and
    `plan_id` is a column on it — and `for_plan_id()` caches one plan per request. It deliberately loads
    nothing: the caller decides whether the plan's assignments are to be served at all, and the rows it
    then loads carry their own organization and person.
    """
    cache = info.context.cache.for_plan_id(task.action.plan_id)
    if not cache.plan.is_visible_for_user(info.context.user):
        return None
    return cache


def _task_assignment_cache(task: ActionTask, info: GQLInfo, relation_name: str) -> PlanSpecificCache | None:
    """
    Return the cache of the plan that owns `task` if the task's `relation_name` assignments may be served.

    They may not be if the plan is not visible to the user, if the plan does not have the feature, or if the
    plan's field customization of the relation hides it from the user. The customization is checked against
    the task's action, which the contact-person and moderator visibility levels are about.
    """
    cache = _plan_cache_for_task(task, info)
    if cache is None or not cache.plan.features.has_action_task_assignees:
        return None
    if not BuiltInFieldCustomization.is_field_visible_for(
        info.context.user,
        cache.plan,
        ActionTask,
        relation_name,
        task.action,
        cache.built_in_field_customizations,
    ):
        return None
    return cache


class ActionTaskResponsiblePartyNode(DjangoNode[ActionTaskResponsibleParty]):
    class Meta:
        model = ActionTaskResponsibleParty
        fields = public_fields(ActionTaskResponsibleParty)

    @staticmethod
    @gql_optimizer.resolver_hints(model_field='organization')
    def resolve_organization(root: ActionTaskResponsibleParty, info: GQLInfo) -> Organization:
        # Take the plan from the query context where there is one: walking `task.action.plan_id` costs a
        # query per row, which turns a task list into an N+1.
        cache = _plan_cache_for_task(root.task, info)
        if cache is None:
            return root.organization
        return cache.get_organization(root.organization_id) or root.organization


class ActionTaskContactPersonNode(DjangoNode[ActionTaskContactPerson]):
    class Meta:
        model = ActionTaskContactPerson
        fields = public_fields(ActionTaskContactPerson)

    @staticmethod
    def resolve_person(root: ActionTaskContactPerson, info: GQLInfo) -> Person:
        # Serve the person from the plan cache to avoid fetching the FK once per row — but only when the
        # plan publishes contact persons in full. Otherwise `ActionTaskNode.resolve_contact_persons` has
        # already replaced `root.person` with a redacted copy, and reading the cache here would put the
        # full record back. The plan is the task's own, for the reason given in `_plan_cache_for_task()`.
        cache = _plan_cache_for_task(root.task, info)
        if cache is None:
            return root.person
        if cache.plan.features.contact_persons_public_data not in (
            PlanFeatures.ContactPersonsPublicData.ALL,
            PlanFeatures.ContactPersonsPublicData.ALL_FOR_AUTHENTICATED,
        ):
            return root.person
        return cache.get_person(root.person_id) or root.person


class ActionTaskNode(DjangoNode[ActionTask]):
    class Meta:
        model = ActionTask
        fields = public_fields(ActionTask)

    comment = graphene.String(deprecation_reason='Use "details" instead')
    viewer_is_contact_person = graphene.Boolean(
        required=True,
        description=(
            'Whether the requesting user is a contact person for this task. Unlike `contactPersons`, '
            "this is not subject to the plan's contact person privacy settings."
        ),
    )

    @staticmethod
    def resolve_responsible_parties(root: ActionTask, info: GQLInfo):
        cache = _task_assignment_cache(root, info, 'responsible_parties')
        if cache is None:
            return []
        from_revision = root.assignments_from_revision('responsible_parties')
        if from_revision is not None:
            return from_revision
        _populate_task_responsible_parties(info, cache.plan.pk)
        return cache.task_responsible_parties.get(root.pk, [])

    @staticmethod
    def resolve_contact_persons(root: ActionTask, info: GQLInfo):
        cache = _task_assignment_cache(root, info, 'contact_persons')
        if cache is None:
            return []
        from_revision = root.assignments_from_revision('contact_persons')
        if from_revision is None:
            _populate_task_contact_persons(info, cache.plan.pk)
        return root.get_redacted_contact_persons(info.context.user, cache, rows=from_revision)

    @staticmethod
    def resolve_viewer_is_contact_person(root: ActionTask, info: GQLInfo) -> bool:
        user = user_or_none(info.context.user)
        if user is None:
            return False
        cache = _plan_cache_for_task(root, info)
        if cache is None or not cache.plan.features.has_action_task_assignees:
            return False
        from_revision = root.assignments_from_revision('contact_persons')
        if from_revision is not None:
            return _user_is_among_contact_persons(user, from_revision)
        return user.is_contact_person_for_action_task(root)

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field='details',
    )
    def resolve_details(root: ActionTask, _info: GQLInfo):
        root.i18n  # Workaround to avoid i18n field being deferred in gql_optimizer  # noqa: B018
        details = root.details_i18n
        if details is None:
            return None

        return RichText(details)

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field='details',
    )
    def resolve_comment(root: ActionTask, info: GQLInfo):
        return ActionTaskNode.resolve_details(root, info)


ActionStatusSummaryIdentifierNode = graphene.Enum.from_enum(ActionStatusSummaryIdentifier)
ActionTimelinessIdentifierNode = graphene.Enum.from_enum(ActionTimelinessIdentifier)
Sentiment = graphene.Enum.from_enum(SentimentEnum)


@register_graphene_node
class ActionStatusSummaryNode(graphene.ObjectType[Any]):
    identifier = ActionStatusSummaryIdentifierNode(required=True)
    label = graphene.String(required=True)
    color = graphene.String(
        required=True,
        deprecation_reason='This field is an internal implementation detail; most often you should use action.color',
    )
    is_active = graphene.Boolean(required=True)
    is_completed = graphene.Boolean(required=True)
    sentiment = Sentiment(required=True)

    class Meta:
        name = 'ActionStatusSummary'


@register_graphene_node
class ActionTimelinessNode(graphene.ObjectType[Any]):
    identifier = ActionTimelinessIdentifierNode(required=True)
    label = graphene.String(required=True, deprecation_reason='Generate human-friendly labels in the UI.')
    color = graphene.String(required=True)
    sentiment = Sentiment(required=True)
    comparison = graphene.Enum.from_enum(Comparison)(required=True)
    days = graphene.Int(required=True)

    class Meta:
        name = 'ActionTimeliness'


@register_django_node
class ActionDependencyRoleNode(DjangoNode[ActionDependencyRole]):
    class Meta:
        model = ActionDependencyRole
        fields = ActionDependencyRole.public_fields


@register_django_node
class ActionDependencyRelationshipNode(DjangoNode[ActionDependencyRelationship]):
    class Meta:
        model = ActionDependencyRelationship
        fields = ActionDependencyRelationship.public_fields


def _get_visible_action(root, field_name: str, user: User | None) -> Action | None:
    action_id = getattr(root, f'{field_name}_id')
    if action_id is None:
        return None
    try:
        return Action.objects.get_queryset().visible_for_user(user).get(id=action_id)
    except Action.DoesNotExist:
        return None


def _get_visible_actions(root, field_name: str, user: User | None) -> QuerySet[Action] | Iterable[Action]:
    qs = getattr(root, field_name).all()
    # Draft revision objects have FakeQuerySets without custom manager methods
    if hasattr(qs, 'visible_for_user'):
        return qs.visible_for_user(user)
    return qs


class RevisionNode(DjangoNode[Revision[Any]]):
    class Meta:
        model = Revision
        fields = ('created_at',)


class WorkflowStateInfoNode(DjangoNode[WorkflowState]):
    status_message = graphene.String(required=True)

    class Meta:
        model = WorkflowState
        fields = ('status',)

    @staticmethod
    def resolve_status_message(root: WorkflowState, _info: GQLInfo) -> str | None:
        status_choices = dict(WorkflowState.STATUS_CHOICES)
        msg = status_choices.get(root.status)
        if msg is None:
            return None
        return str(msg)


class WorkflowInfoNode(graphene.ObjectType[Any]):
    has_unpublished_changes = graphene.Boolean(default_value=False, required=True)
    latest_revision = graphene.Field('actions.schema.RevisionNode', required=False)
    current_workflow_state = graphene.Field(
        'actions.schema.WorkflowStateInfoNode',
        description=(
            'The internal Wagtail workflow state of the action. '
            'The current action data returned does not necessarily match this '
            'workflowstate.'
        ),
        required=False,
    )
    matching_version = graphene.Field(
        WorkflowStateDescription,
        description=(
            'The actual version of the action returned '
            'when fulfilling this query, based on both the requested workflow directive value used when querying '
            'an action, and the available versions of the action itself.'
        ),
    )

    @staticmethod
    def resolve_has_unpublished_changes(root: Action, _info: GQLInfo) -> bool:
        return root.has_unpublished_changes

    @staticmethod
    def resolve_latest_revision(root: Action, _info: GQLInfo) -> Revision[Action] | None:
        return root.get_latest_revision()

    @staticmethod
    def resolve_current_workflow_state(root: Action, _info: GQLInfo) -> WorkflowState | None:
        return root.current_workflow_state

    @staticmethod
    def resolve_matching_version(root: Action, _info: GQLInfo) -> Mapping[str, StrOrPromise | None]:
        def make_result(match: WorkflowStateEnum) -> Mapping[str, StrOrPromise | None]:
            return dict(
                id=match.name,
                description=WorkflowStateEnum(match).description,
            )

        return make_result(getattr(root, '_actual_workflow_state', WorkflowStateEnum.PUBLISHED))


class ChangeLogMessageInterface(graphene.Interface[T], Generic[T]):
    content = graphene.String()
    created_at = graphene.DateTime()
    updated_at = graphene.DateTime()
    created_by = graphene.Field('people.schema.PersonNode')

    @classmethod
    def resolve_type(cls, instance: BaseChangeLogMessage, _info: GQLInfo) -> type[graphene.ObjectType[Any]] | None:
        if isinstance(instance, ActionChangeLogMessage):
            return ActionChangeLogMessageNode
        if isinstance(instance, IndicatorChangeLogMessage):
            return IndicatorChangeLogMessageNode
        if isinstance(instance, CategoryChangeLogMessage):
            return CategoryChangeLogMessageNode
        # Import here to avoid circular dependency
        from pages.models import PageChangeLogMessage

        if isinstance(instance, PageChangeLogMessage):
            return PageChangeLogMessageNode
        return None

    @staticmethod
    def resolve_created_by(root: BaseChangeLogMessage, _info: GQLInfo) -> Person | None:
        if root.created_by is None:
            return None
        return root.created_by.person


@register_django_node
class ActionChangeLogMessageNode(DjangoNode[ActionChangeLogMessage]):
    class Meta:
        model = ActionChangeLogMessage
        fields = ActionChangeLogMessage.public_fields
        interfaces = (ChangeLogMessageInterface,)


@register_django_node
class IndicatorChangeLogMessageNode(DjangoNode[IndicatorChangeLogMessage]):
    class Meta:
        model = IndicatorChangeLogMessage
        fields = IndicatorChangeLogMessage.public_fields
        interfaces = (ChangeLogMessageInterface,)


@register_django_node
class CategoryChangeLogMessageNode(DjangoNode[CategoryChangeLogMessage]):
    class Meta:
        model = CategoryChangeLogMessage
        fields = CategoryChangeLogMessage.public_fields
        interfaces = (ChangeLogMessageInterface,)


@register_django_node
class PageChangeLogMessageNode(DjangoNode[PageChangeLogMessage]):
    class Meta:
        from pages.models import PageChangeLogMessage

        model = PageChangeLogMessage
        fields = PageChangeLogMessage.public_fields
        interfaces = (ChangeLogMessageInterface,)


@register_django_node
class ActionNode(AdminButtonsMixin, AttributesMixin, DjangoNode[Action]):
    ORDERABLE_FIELDS: ClassVar[Sequence[str]] = ['updated_at', 'identifier']

    name = graphene.String(hyphenated=graphene.Boolean(), required=True)
    categories = graphene.List(graphene.NonNull(CategoryNode), category_type=graphene.ID(), required=True)
    contact_persons = graphene.List(
        graphene.NonNull('actions.schema.ActionContactPersonNode'),
        required=True,
        show_all_contact_persons=graphene.Boolean(default_value=False),
        description=(
            'Contact persons for this action. Results may be empty or redacted for '
            "unauthenticated requests depending on the plan's public contact person settings "
            '(see PlanFeatures.publicContactPersons).'
        ),
    )
    viewer_is_contact_person = graphene.Boolean(
        required=True,
        description=(
            'Whether the requesting user is a contact person for this action. Unlike `contactPersons`, '
            "this is not subject to the plan's contact person privacy settings."
        ),
    )
    next_action = graphene.Field('actions.schema.ActionNode')
    previous_action = graphene.Field('actions.schema.ActionNode')
    image = graphene.Field('images.schema.ImageNode')
    view_url = graphene.String(client_url=graphene.String(required=False), required=True)
    edit_url = graphene.String()
    similar_actions = graphene.List('actions.schema.ActionNode')
    # Declared here and not left to be generated from the model, so that the optimizer sees the resolver's hints
    related_indicators = graphene.List(graphene.NonNull('indicators.schema.ActionIndicatorNode'), required=True)
    status_summary = graphene.Field('actions.schema.ActionStatusSummaryNode', required=True)
    timeliness = graphene.Field('actions.schema.ActionTimelinessNode', required=True)
    color = graphene.String(required=False)
    has_dependency_relationships = graphene.Boolean()
    all_dependency_relationships = graphene.List(
        graphene.NonNull('actions.schema.ActionDependencyRelationshipNode'),
        required=True,
    )
    workflow_status = graphene.Field('actions.schema.WorkflowInfoNode')
    change_log_message = graphene.Field(ChangeLogMessageInterface)

    indicators_count = graphene.Int()
    has_indicators_with_goals = graphene.Boolean()

    datasets = graphene.List(graphene.NonNull('datasets.schema.DatasetNode'), required=True)

    export_pdf = graphene.Field(
        'aplans.graphql_types.ExportPdfRequest',
        required=False,
        description='PDF export request details. Null if PDF export is not enabled for this plan.',
    )

    class Meta:
        model = Action
        fields = Action.public_fields

    @staticmethod
    def resolve_change_log_message(root: Action, info: GQLInfo):
        return root.get_public_change_log_message()

    @staticmethod
    def resolve_merged_with(root: Action, info: GQLInfo):
        return _get_visible_action(root, 'merged_with', user_or_none(info.context.user))

    @staticmethod
    def resolve_superseded_by(root: Action, info: GQLInfo):
        return _get_visible_action(root, 'superseded_by', user_or_none(info.context.user))

    @staticmethod
    def resolve_copy_of(root: Action, info: GQLInfo) -> Action | None:
        return _get_visible_action(root, 'copy_of', user_or_none(info.context.user))

    @staticmethod
    def resolve_merged_actions(root: Action, info: GQLInfo):
        return _get_visible_actions(root, 'merged_actions', user_or_none(info.context.user))

    @staticmethod
    def resolve_superseded_actions(root: Action, info: GQLInfo):
        return _get_visible_actions(root, 'superseded_actions', user_or_none(info.context.user))

    @staticmethod
    def resolve_copies(root: Action, info: GQLInfo) -> QuerySet[Action] | Iterable[Action]:
        return _get_visible_actions(root, 'copies', user_or_none(info.context.user))

    @staticmethod
    def resolve_related_actions(root: Action, info: GQLInfo):
        actions = _get_visible_actions(root, 'related_actions', user_or_none(info.context.user))
        if isinstance(actions, ActionQuerySet):
            return gql_optimizer.query(actions, info)
        return actions

    @staticmethod
    def resolve_next_action(root: Action, info: GQLInfo):
        return root.get_next_action(user_or_none(info.context.user))

    @staticmethod
    def resolve_previous_action(root: Action, info: GQLInfo):
        return root.get_previous_action(user_or_none(info.context.user))

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field=('plan'),
    )
    def resolve_plan(root: Action, info: GQLInfo) -> Plan | None:
        return root.plan.get_if_visible(user_or_none(info.context.user))

    @staticmethod
    @gql_optimizer.resolver_hints(
        prefetch_related=prefetch_visible_related_indicators,
    )
    def resolve_related_indicators(root: Action, info: GQLInfo) -> Iterable[ActionIndicator]:
        plan = info.context.cache.for_plan_id(root.plan_id).plan
        prefetched: list[ActionIndicator] | None = getattr(root, _visible_related_indicators_attr(plan), None)
        if prefetched is not None:
            return prefetched
        indicators = root.get_visible_related_indicators(user_or_none(info.context.user))
        #  When accessing as Action draft revision, indicators are a FakeQuerySet without the
        #  features of ActionIndicatorQuerySet
        if hasattr(indicators, 'order_by_setting'):
            return indicators.order_by_setting(plan)
        return indicators

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field='name',
        select_related=('plan'),
        only=('name', 'i18n', 'plan__primary_language', 'plan__primary_language_lowercase'),
    )
    def resolve_name(root: Action, _info: GQLInfo, hyphenated: bool = False):
        name = root.name_i18n
        if name is None:
            return None
        language: str | None = get_language()
        if language:
            language = language.lower()
        if hyphenated and language == 'fi':
            name = hyphenate_fi(name)
        return name

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field='description',
        select_related=('plan',),
        only=('description', 'i18n', 'plan__primary_language', 'plan__primary_language_lowercase'),
    )
    def resolve_description(root: Action, _info: GQLInfo):
        description = root.description_i18n
        if description is None:
            return None
        return RichText(description)

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field='lead_paragraph',
        select_related=('plan',),
        only=('lead_paragraph', 'i18n', 'plan__primary_language', 'plan__primary_language_lowercase'),
    )
    def resolve_lead_paragraph(root: Action, _info: GQLInfo):
        return root.lead_paragraph_i18n

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field=('plan', 'identifier'),
    )
    def resolve_view_url(root: Action, info: GQLInfo, client_url: str | None = None):
        validate_client_url(client_url)
        # The request's plan cache has the plan's domains prefetched; `root.plan` may be a
        # separate instance for every action in a listing.
        plan = info.context.cache.for_plan_id(root.plan_id).plan
        return root.get_view_url(plan=plan, client_url=client_url, request=info.context)

    @staticmethod
    @gql_optimizer.resolver_hints(
        select_related=('status', 'implementation_phase'),
        only=(
            'plan',
            'merged_with',
            'status__color',
            'status__identifier',
            'implementation_phase__color',
            'implementation_phase__identifier',
        ),
    )
    def resolve_color(root: Action, info: GQLInfo):
        return root.get_color(cache=info.context.cache)

    @staticmethod
    def resolve_edit_url(root: Action, info: GQLInfo):
        if not root.plan.is_visible_for_user(info.context.user):
            return None
        client_plan = root.plan.clients.first()
        if client_plan is None:
            return None
        base_url = client_plan.client.get_admin_url().rstrip('/')
        edit_url = root.get_admin_edit_url().lstrip('/')
        return f'{base_url}/{edit_url}'

    @staticmethod
    @gql_optimizer.resolver_hints(
        only=('plan', 'identifier'),
    )
    def resolve_export_pdf(root: Action, info: GQLInfo) -> dict[str, str] | None:
        plan = info.context.cache.for_plan_id(root.plan_id).plan
        if not plan.features.enable_action_pdf_export_in_public_ui:
            return None
        try:
            base_url = plan.get_view_url(request=info.context)
        except ValueError:
            return None
        return {
            'url': '%s/api/export-pdf' % base_url.rstrip('/'),
            'path': '/actions/%s' % root.identifier,
            'locale': get_language(),
        }

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field='categories',
    )
    def resolve_categories(root: Action, _info: GQLInfo, category_type: str | None = None):
        qs = root.categories.all()
        if category_type is not None:
            # Filter the materialized queryset instead of `qs.filter()` because a bug in modelcluster would load to
            # wrong results.
            # https://github.com/wagtail/django-modelcluster/issues/170
            # The categories and their types should all be cached.
            return [cat for cat in qs if cat.type.identifier == category_type]
        return qs

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field='contact_persons',
        prefetch_related='contact_persons__person',
    )
    def resolve_contact_persons(root: Action, info: GQLInfo, show_all_contact_persons: bool = False):
        if not is_plan_context_active(info):
            plan = root.plan
        else:
            plan = get_plan_from_context(info)
        user = info.context.user
        if not plan.is_visible_for_user(user):
            return []
        cache = info.context.cache.for_plan(plan)
        return root.get_redacted_contact_persons(user, show_all_contact_persons, cache)

    @staticmethod
    def resolve_viewer_is_contact_person(root: Action, info: GQLInfo) -> bool:
        user = user_or_none(info.context.user)
        if user is None:
            return False
        # An action asked for at a draft workflow state is rebuilt from its revision and carries the draft's
        # contact persons, while the user's permission cache holds the published ones.
        cluster = getattr(root, '_cluster_related_objects', None)
        if cluster is not None and 'contact_persons' in cluster:
            return _user_is_among_contact_persons(user, root.contact_persons.all())
        return user.is_contact_person_for_action(root)

    @staticmethod
    def resolve_pledges(root: Action, info: GQLInfo):
        if not root.plan.features.enable_community_engagement:
            return []
        return root.pledges.filter(locale=_get_active_wagtail_locale())

    @staticmethod
    def resolve_similar_actions(root: Action, info: GQLInfo) -> list[Action]:
        if not (lang := info.context.graphql_query_language):
            return []
        backend = get_search_backend(lang)
        if backend is None or not isinstance(backend, WatchSearchBackend):
            return []
        act_qs = Action.objects.get_queryset().visible_for_user(info.context.user)
        actions = list(backend.more_like_this(root, act_qs))
        return actions

    @staticmethod
    @gql_optimizer.resolver_hints(
        only=('status', 'implementation_phase', 'merged_with'),
        select_related=('status', 'implementation_phase'),
    )
    def resolve_status_summary(root: Action, info: GQLInfo):
        return root.get_status_summary(cache=info.context.cache)

    @staticmethod
    def resolve_timeliness(root: Action, _info: GQLInfo):
        return root.get_timeliness()

    @staticmethod
    def resolve_has_dependency_relationships(root: Action, info: GQLInfo) -> bool:
        cache = info.context.cache.for_plan_id(root.plan_id)
        if not cache.plan_has_action_dependency_roles:
            return False
        if not hasattr(root, 'has_dependencies'):
            message = (
                '[Performance issue] Calling action.resolve_has_dependency_relationships '
                'on action which has not been annotated in queryset'
            )
            logger.warning(message)
            _ = sentry_sdk.capture_message(message)
            return root.dependent_relationships.exists() or root.preceding_relationships.exists()
        return root.has_dependencies  # pyright: ignore

    @staticmethod
    def resolve_all_dependency_relationships(root: Action, info: GQLInfo):
        cache = info.context.cache.for_plan_id(root.plan_id)
        if not cache.plan_has_action_dependency_roles:
            return []
        return root.get_dependency_relationships(info.context.user, root.plan)

    @staticmethod
    @gql_optimizer.resolver_hints(
        select_related=('latest_revision', 'plan'),
        only=('latest_revision', 'has_unpublished_changes', 'plan', 'plan__features__moderation_workflow'),
        prefetch_related=prefetch_workflow_states,
    )
    def resolve_workflow_status(root: Action, info) -> Action | None:
        user = info.context.user
        plan = root.plan
        if not user.is_authenticated or not user.can_access_public_site(plan):
            return None
        return root

    @staticmethod
    def resolve_indicators_count(root: Action, _info: GQLInfo):
        inds_count = getattr(root, 'indicator_count', 0)
        return inds_count

    @staticmethod
    def resolve_has_indicators_with_goals(root: Action, _info: GQLInfo):
        goals_count = getattr(root, 'indicators_with_goals_count', 0)
        return goals_count > 0

    @staticmethod
    def resolve_datasets(root: Action, _info: GQLInfo):
        action_content_type = ContentType.objects.get_for_model(Action)
        return Dataset.objects.filter(
            scope_content_type=action_content_type,
            scope_id=root.id,
        )

    @gql_optimizer.resolver_hints(
        model_field=('primary_org'),
        select_related=('primary_org__logo', 'plan__features'),
    )
    @staticmethod
    def resolve_primary_org(root: Action, info: GQLInfo) -> Organization | None:
        if not root.primary_org_id:
            return None
        if not root.plan.features.has_action_primary_orgs:
            return None
        cache = info.context.cache.for_plan_id(root.plan_id)
        org = cache.get_organization(root.primary_org_id)
        if org:
            return org
        return root.primary_org


class ActionScheduleNode(DjangoNode[ActionSchedule]):
    class Meta:
        model = ActionSchedule
        fields = public_fields(ActionSchedule)

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field=('plan'),
    )
    def resolve_plan(root: ActionSchedule, info: GQLInfo) -> Plan | None:
        return root.plan.get_if_visible(info.context.user)


class ActionStatusNode(DjangoNode[ActionStatus]):
    class Meta:
        model = ActionStatus
        fields = public_fields(ActionStatus, add_fields=['color'])

    @staticmethod
    def resolve_color(root: ActionStatus, info: GQLInfo):
        return root.get_color(cache=info.context.cache)

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field=('plan'),
    )
    def resolve_plan(root: ActionStatus, info: GQLInfo) -> Plan | None:
        return root.plan.get_if_visible(info.context.user)


class ActionImplementationPhaseNode(DjangoNode[ActionImplementationPhase]):
    class Meta:
        model = ActionImplementationPhase
        fields = public_fields(ActionImplementationPhase)

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field=('plan'),
    )
    def resolve_plan(root: ActionImplementationPhase, info: GQLInfo) -> Plan | None:
        return root.plan.get_if_visible(info.context.user)


class ActionResponsiblePartyNode(DjangoNode[ActionResponsibleParty]):
    has_contact_person = graphene.Boolean(required=True)
    role = graphene.Field(ActionResponsibleParty.Role, required=False)

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field='organization',
    )
    def resolve_organization(root: ActionResponsibleParty, info: GQLInfo) -> Organization:
        cache = info.context.cache.for_plan_id(root.action.plan_id)
        return cache.get_organization(root.organization_id) or root.organization

    @staticmethod
    @gql_optimizer.resolver_hints(
        prefetch_related='action__contact_persons_unordered__organization',
    )
    def resolve_has_contact_person(root: ActionResponsibleParty, _info: GQLInfo) -> bool:
        return root.action.has_contact_person_from_organization(root.organization, include_suborganizations=True)

    class Meta:
        model = ActionResponsibleParty
        fields = public_fields(ActionResponsibleParty)


class ActionContactPersonNode(DjangoNode[ActionContactPerson]):
    @staticmethod
    def resolve_person(root: ActionContactPerson, info: GQLInfo) -> Person:
        cache = info.context.cache.for_plan_id(root.action.plan_id)
        # Only read the cache when the plan publishes contact persons in full. Under a narrower setting
        # `Action.get_redacted_contact_persons()` has already replaced `root.person` with a redacted copy,
        # and the cache holds the unredacted record — swapping it back in here published the very fields
        # the setting removes.
        if cache.plan.features.contact_persons_public_data in (
            PlanFeatures.ContactPersonsPublicData.ALL,
            PlanFeatures.ContactPersonsPublicData.ALL_FOR_AUTHENTICATED,
        ):
            person = cache.get_person(root.person_id) or root.person
        else:
            person = root.person
        person_organization = cache.get_organization(person.organization_id)
        if person_organization is not None:
            person.organization = person_organization
        return person

    class Meta:
        model = ActionContactPerson
        fields = public_fields(ActionContactPerson)


class ActionImpactNode(DjangoNode[ActionImpact]):
    class Meta:
        model = ActionImpact
        fields = public_fields(ActionImpact)

    @staticmethod
    @gql_optimizer.resolver_hints(
        model_field=('plan'),
    )
    def resolve_plan(root: ActionImpact, info: GQLInfo) -> Plan | None:
        return root.plan.get_if_visible(info.context.user)


class ActionStatusUpdateNode(DjangoNode[ActionStatusUpdate]):
    class Meta:
        model = ActionStatusUpdate
        fields = [
            'id',
            'action',
            'title',
            'date',
            'author',
            'content',
        ]


class ActionLinkNode(DjangoNode[ActionLink]):
    class Meta:
        model = ActionLink
        fields = public_fields(ActionLink)

    @staticmethod
    def resolve_url(root: ActionLink, _info: GQLInfo):
        return root.url_i18n

    @staticmethod
    def resolve_title(root: ActionLink, _info: GQLInfo):
        return root.title_i18n


def _populate_plan_people_cache(info: GQLInfo, plan_id: int) -> None:
    """
    Load a plan's contact people and organizations into the request cache, once per request.

    Every resolver that serves one of them falls back to a query per row when they are missing. Filling
    a plan costs a handful of queries, so it happens on first use rather than for every plan a resolver
    might return: a regional deployment relates dozens of plans, and `relatedPlanActions` would
    otherwise pay for all of them even when the query asks for nothing that needs them.
    """
    if plan_id in info.context.cache.plans_with_people_loaded:
        return
    info.context.cache.plans_with_people_loaded.add(plan_id)
    cache = info.context.cache.for_plan_id(plan_id)
    plan = cache.plan
    # Only the people of the plan's actions: a task's assignees are loaded by the resolvers that serve
    # them, which select each row with its person or organization, so widening these queries to reach
    # them would make every action query pay for rows that nothing here needs.
    persons_queryset = (
        Person.objects
        .get_queryset()
        .filter(actioncontactperson__action__plan=plan)
        .distinct()
        # `Person.get_redacted_copy()` builds the copy with the person's organization, so without this
        # the redacting levels cost a query per contact person.
        .select_related('organization')
    )
    cache.populate_persons(persons_queryset)
    # Subqueries, not joins: joining both the responsible parties and the people multiplies the
    # rows that DISTINCT then has to sort.
    responsible_orgs = ActionResponsibleParty.objects.filter(action__plan=plan).values('organization_id')
    contact_person_orgs = Person.objects.filter(actioncontactperson__action__plan=plan).values('organization_id')
    cache.populate_organizations(
        Organization.objects
        .get_queryset()
        .filter(Q(id__in=responsible_orgs) | Q(id__in=contact_person_orgs))
        .select_related('logo')
        .prefetch_related(Prefetch('logo__renditions', to_attr='prefetched_renditions'))
    )


def _populate_task_contact_persons(info: GQLInfo, plan_id: int) -> None:
    """
    Load a plan's task contact persons into the request cache, once per request.

    Called from the resolver that serves them rather than with the plan's people: a query that selects
    nothing about task assignees — which is most of them, and every query against a plan without the
    feature — should not pay for this.

    The rows are selected with their task and action, because they do not come from a task's own
    relation and the node resolvers read the owning plan through them.
    """
    if plan_id in info.context.cache.plans_with_task_contact_persons_loaded:
        return
    info.context.cache.plans_with_task_contact_persons_loaded.add(plan_id)
    cache = info.context.cache.for_plan_id(plan_id)
    cache.populate_task_contact_persons(
        ActionTaskContactPerson.objects.filter(task__action__plan=cache.plan).select_related(
            'person__organization', 'task__action'
        ),
    )


def _populate_task_responsible_parties(info: GQLInfo, plan_id: int) -> None:
    """Load a plan's task responsible parties into the request cache, once per request, as above."""
    if plan_id in info.context.cache.plans_with_task_responsible_parties_loaded:
        return
    info.context.cache.plans_with_task_responsible_parties_loaded.add(plan_id)
    cache = info.context.cache.for_plan_id(plan_id)
    cache.populate_task_responsible_parties(
        # The organization comes with its logo and renditions, as it does when it is served from the
        # plan's own organization cache: a custom resolver gets no help from the optimizer, so a query
        # reaching into the organization would otherwise pay per assignment.
        ActionTaskResponsibleParty.objects
        .filter(task__action__plan=cache.plan)
        .select_related('organization__logo', 'task__action')
        .prefetch_related(Prefetch('organization__logo__renditions', to_attr='prefetched_renditions')),
    )


# Columns `resolve_plan_actions` reads on every action whatever the client selected: `enrich_action`
# reads the foreign keys, and the draft path sorts by `order`.
PLAN_ACTIONS_RESOLVER_FIELDS = ('plan', 'status', 'implementation_phase', 'order')


ENRICHED_ACTION_FIELDS = ('plan', 'status', 'implementation_phase')
"""The relations that `PlanSpecificCache.enrich_action()` replaces with the plan cache's instances."""


def _without_joins(qs: ActionQuerySet, fields: Sequence[str]) -> ActionQuerySet:
    """
    Leave out the `select_related()` joins of `fields`, made by the query optimizer.

    Building the joined instances costs more than the join, and is wasted if they are replaced
    anyway. A plan in particular is slow to instantiate, and every action would get its own.
    """
    joins = qs.query.select_related
    if not isinstance(joins, dict) or not any(field in joins for field in fields):
        return qs

    def lookups(tree: dict[str, Any], prefix: str = '') -> list[str]:
        result: list[str] = []
        for name, subtree in tree.items():
            result.append(prefix + name)
            result += lookups(subtree, f'{prefix}{name}__')
        return result

    kept = {name: subtree for name, subtree in joins.items() if name not in fields}
    qs = qs.select_related(None)
    if kept:
        qs = qs.select_related(*lookups(kept))
    return qs


def _with_fields_loaded(qs: ActionQuerySet, fields: Sequence[str]) -> ActionQuerySet:
    """
    Make sure `fields` are loaded even if the query optimizer narrowed `qs` with `only()`.

    A second `only()` replaces the first, so the optimizer's field list has to be repeated.
    """
    field_names, defer = qs.query.deferred_loading
    if defer:
        # Nothing was narrowed with `only()`; the optimizer never uses `defer()`.
        return qs
    return qs.only(*field_names, *fields)


def plans_actions_queryset(
    plans: Iterable[Plan], category: str | None, first: int | None, order_by: str | None, user: User | None
) -> ActionQuerySet:
    qs = Action.objects.get_queryset()
    qs = qs.visible_for_user(user).filter(plan__in=plans)
    if category is not None:
        # FIXME: This is sucky, maybe convert Category to a proper tree model?
        f = (
            Q(id=category)
            | Q(parent=category)
            | Q(parent__parent=category)
            | Q(parent__parent__parent=category)
            | Q(parent__parent__parent__parent=category)
        )
        descendant_cats = Category.objects.filter(f)
        qs = qs.filter(categories__in=descendant_cats).distinct()
    if isinstance(plans, list) and len(plans) == 1:
        plan = plans[0]
        qs = qs.annotate_related_indicator_counts(plan, user)
    qs = order_queryset(qs, ActionNode, order_by)
    if not order_by:
        qs = qs.order_by('plan', 'order')
    qs = qs.annotate_has_dependency_relationships()
    if first is not None:
        qs = qs[0:first]
    return qs


def _resolve_published_action(
    obj_id: int | None,
    identifier: str | None,
    plan_identifier: str | None,
    info: GQLInfo,
) -> Action | None:
    if not obj_id and not identifier:
        raise GraphQLError("You must supply either 'id' or 'identifier' as arguments to 'action'")

    qs = Action.objects.get_queryset().visible_for_user(info.context.user).all()
    if obj_id:
        qs = qs.filter(id=obj_id)
    if identifier:
        plan_obj = get_plan_from_context(info, plan_identifier)
        if not plan_obj:
            raise GraphQLError("You must supply the 'plan' argument when using 'identifier'")
        qs = qs.filter(identifier=identifier, plan=plan_obj)

    qs = gql_optimizer.query(qs, info)

    try:
        action = qs.get()
    except Action.DoesNotExist:
        return None
    cache = info.context.cache.for_plan_id(action.plan_id)
    action.plan = cache.plan
    return action


def _resolve_action_revision(action: Action, desired_workflow_state: WorkflowStateEnum) -> Action:
    def with_workflow_state(match: WorkflowStateEnum, action: Action) -> Action:
        assert match != WorkflowStateEnum.PUBLISHED
        revision = action.latest_revision
        assert revision is not None
        revision_action = revision.as_object()
        revision_action.updated_at = revision.created_at
        revision_action._actual_workflow_state = match
        return revision_action

    def published(action: Action) -> Action:
        action._actual_workflow_state = WorkflowStateEnum.PUBLISHED
        return action

    current_progress, max_progress = action.get_workflow_progress()

    if current_progress == max_progress:
        return published(action)

    available_revision_state = WorkflowStateEnum.DRAFT
    if current_progress > 1:
        available_revision_state = WorkflowStateEnum.APPROVED

    if desired_workflow_state == WorkflowStateEnum.DRAFT:
        return with_workflow_state(available_revision_state, action)
    if desired_workflow_state == WorkflowStateEnum.APPROVED and available_revision_state == WorkflowStateEnum.APPROVED:
        return with_workflow_state(available_revision_state, action)

    # User wants published version or no other appropriate version available
    return published(action)


class Query:
    plan = gql_optimizer.field(graphene.Field(PlanNode, id=graphene.ID(), domain=graphene.String()))
    plans_for_hostname = graphene.List(graphene.NonNull(PlanInterface), hostname=graphene.String())
    plans = graphene.List(graphene.NonNull(PlanNode))
    my_plans = graphene.List(PlanNode)

    action = graphene.Field(ActionNode, id=graphene.ID(), identifier=graphene.ID(), plan=graphene.ID())

    plan_actions = graphene.List(
        graphene.NonNull(ActionNode),
        plan=graphene.ID(required=True),
        first=graphene.Int(),
        category=graphene.ID(),
        order_by=graphene.String(),
        restrict_to_publicly_visible=graphene.Boolean(default_value=True),
    )
    related_plan_actions = graphene.List(
        graphene.NonNull(ActionNode),
        plan=graphene.ID(required=True),
        first=graphene.Int(),
        category=graphene.ID(),
        order_by=graphene.String(),
    )
    plan_categories = graphene.List(
        graphene.NonNull(CategoryNode),
        plan=graphene.ID(required=True),
        category_type=graphene.ID(),
    )

    category = graphene.Field(
        CategoryNode,
        plan=graphene.ID(required=True),
        category_type=graphene.ID(required=True),
        external_identifier=graphene.ID(required=True),
    )

    workflow_states = graphene.List(
        WorkflowStateDescription,
        plan=graphene.ID(required=False),
    )

    public_user = graphene.Field(
        PublicUserNode,
        uuid=graphene.UUID(required=False),
        description=(
            'Get a public user. Anonymous users are identified by the uuid argument; '
            'signed-up users are identified by the X-Public-User-Token header (uuid '
            'is then optional).'
        ),
    )

    @staticmethod
    def resolve_public_user(_root: Query, info: GQLInfo, uuid: uuid.UUID | None = None) -> PublicUser | None:
        """
        Look up a PublicUser.

        Token identifies the caller when present. The uuid argument is a
        fallback for anonymous callers: anonymous rows (no user_token) are
        addressed by uuid; token-bearing rows require the bearer.
        """
        # Per-user response; opt out of the shared cache.
        info.context.graphql_cache_key = None
        info.context.graphql_no_cache_reason = 'publicUser is per-user'
        token_owner = _resolve_public_user_from_token(info)
        if token_owner is not None:
            return token_owner
        if uuid is None:
            return None
        matched = PublicUser.objects.filter(uuid=uuid).first()
        if matched is None or matched.user_token is not None:
            return None
        request_plan = info.context.request_plan
        if request_plan is None or request_plan.primary_client_id is None or request_plan.primary_client_id != matched.client_id:
            return None
        return matched

    @staticmethod
    def resolve_workflow_states(_root: Query, info: GQLInfo, plan: str | None = None):
        if plan is None:
            return []
        user = user_or_none(info.context.user)
        result = []
        plan_obj = Plan.objects.get(identifier=plan)
        if not plan_obj.is_active:
            return []
        if plan_obj.features.moderation_workflow is None:
            return []
        tasks = plan_obj.get_workflow_tasks()
        if user is None or not user.can_access_public_site(plan_obj):
            result = [WorkflowStateEnum.PUBLISHED]
        elif user.can_access_admin(plan_obj):
            if tasks.count() > 1:
                result = [WorkflowStateEnum.PUBLISHED, WorkflowStateEnum.APPROVED, WorkflowStateEnum.DRAFT]
            else:
                result = [WorkflowStateEnum.PUBLISHED, WorkflowStateEnum.DRAFT]
        elif user.can_access_public_site(plan_obj):
            if tasks.count() > 1:
                result = [WorkflowStateEnum.PUBLISHED, WorkflowStateEnum.DRAFT]
            else:
                result = [WorkflowStateEnum.PUBLISHED]
        return [
            {
                'id': e.name,
                'description': WorkflowStateEnum(e).description,
            }
            for e in result
        ]

    @staticmethod
    def resolve_plan(_root: Query, info: GQLInfo, id: str | None = None, domain: str | None = None, **_kwargs) -> Plan | None:
        if not id and not domain:
            raise GraphQLError("You must supply either id or domain as arguments to 'plan'")

        # A subquery, and not `visible_for_user()` on the query itself: that makes the query DISTINCT,
        # which over all of a plan's columns and the optimizer's joins costs more than the rest of it.
        visible_plans = Plan.objects.get_queryset().visible_for_user(info.context.user)
        qs = Plan.objects.get_queryset().filter(id__in=visible_plans.values('id'))
        if id:
            qs = qs.filter(identifier=id.lower())
        if domain:
            qs = qs.for_hostname(domain.lower(), request=info.context)
            info.context._plan_hostname = domain

        plan = gql_optimizer.query(qs, info).first()
        if not plan:
            return None

        set_active_plan(info, plan)
        return plan

    @staticmethod
    def resolve_plans_for_hostname(_root: Query, info: GQLInfo, hostname: str) -> list[Plan]:
        info.context._plan_hostname = hostname.lower()  # type: ignore
        plans = (
            Plan.objects
            .get_queryset()
            .for_hostname(
                info.context._plan_hostname,
                request=info.context,  # type: ignore
            )
            .filter(is_active=True)
        )
        ret = list(gql_optimizer.query(plans, info))
        req = info.context
        if not ret:
            logger.info('No plans found for hostname %s (wildcard domains: %s)' % (hostname, req.wildcard_domains))
        return ret

    @staticmethod
    def resolve_plans(_root: Query, info: GQLInfo) -> list[Plan]:
        user = user_or_none(info.context.user)
        if user is None or not user.is_superuser:
            return []

        qs = Plan.objects.get_queryset().visible_for_user(info.context.user)
        return list(qs)

    @staticmethod
    def resolve_my_plans(_root, info: GQLInfo):
        user = user_or_none(info.context.user)
        if user is None:
            return []
        plans = Plan.objects.get_queryset().user_has_staff_role_for(user)
        if user.is_staff:
            # The plans in which the user is a contact person of a task; see `_filter_own_actions()`.
            task_contact_actions = Action.objects.get_queryset().user_is_task_contact_for(user)
            plans |= Plan.objects.get_queryset().filter(id__in=task_contact_actions.values_list('plan'))
        plans = plans.visible_for_user(user)
        return gql_optimizer.query(plans, info)

    @staticmethod
    def _resolve_plan_action_revisions(
        plan: Plan,
        desired_workflow_state: WorkflowStateEnum,
        action_queryset: ActionQuerySet,
        cache: PlanSpecificCache,
    ):
        ct = ContentType.objects.get_for_model(Action)
        revision_pks: list[int] = []
        actions_without_revision: Iterable[Action] = []
        if desired_workflow_state == WorkflowStateEnum.DRAFT:
            revision_pks = list(action_queryset.filter(has_unpublished_changes=True).values_list('latest_revision_id', flat=True))
            actions_without_revision = action_queryset.filter(has_unpublished_changes=False)
        elif desired_workflow_state == WorkflowStateEnum.APPROVED:
            desired_workflow_task = plan.get_next_workflow_task(desired_workflow_state)
            action_pks = [str(pk) for pk in action_queryset.values_list('pk', flat=True)]
            if desired_workflow_task is not None:
                workflowstates = (
                    WorkflowState.objects
                    .get_queryset()
                    .active()
                    .filter(content_type=ct)
                    .filter(current_task_state__task=desired_workflow_task)
                    .filter(object_id__in=action_pks)
                )
                actions_with_revision_pks = workflowstates.values_list('object_id', flat=True)
                actions_without_revision = action_queryset.exclude(pk__in=[int(pk) for pk in actions_with_revision_pks])
                revision_pks = list(workflowstates.values_list('current_task_state__revision_id', flat=True))
        revision_qs = Revision.objects.filter(pk__in=revision_pks).prefetch_related('content_object__plan')
        actions: list[Action] = []
        contents = [SerializedDictWithRelatedObjectCache[str, Any](rev.content, cache=cache) for rev in revision_qs]
        strip_missing_references(Action, contents)
        for content in contents:
            action = Action.from_serializable_data(content, check_fks=False, strict_fks=False)
            if action is not None:
                cache.enrich_action(action)
                actions.append(action)
        if plan.features.enable_moderation_workflow:
            Action.use_live_relations(actions)
        prefetch_related_objects(
            actions,
            'schedule',
            'indicators__goals',
            'categories',
        )
        for action in actions_without_revision:
            cache.enrich_action(action)
            actions.append(action)
        return sorted(actions, key=lambda o: o.order)

    @staticmethod
    def resolve_plan_actions(
        _root,
        info: GQLInfo,
        plan: str,
        first: int | None = None,
        category: str | None = None,
        order_by: str | None = None,
        restrict_to_publicly_visible: bool = True,
        **_kwargs,
    ) -> Iterable[Action] | None:
        plan_obj = get_plan_from_context(info, plan)
        if plan_obj is None:
            return None

        user = user_or_none(info.context.user)
        if not plan_obj.is_visible_for_user(user):
            return None

        workflow_state = info.context.cache.query_workflow_state
        qs = gql_optimizer.query(
            plans_actions_queryset(
                [plan_obj],
                category,
                None,  # `first` is applied below; the draft path can't filter a sliced queryset
                order_by,
                user,
            ),
            info,
        )
        qs = _with_fields_loaded(qs, PLAN_ACTIONS_RESOLVER_FIELDS)

        cache = info.context.cache.for_plan(plan_obj)
        _populate_plan_people_cache(info, plan_obj.pk)
        if not is_authenticated(user):
            workflow_state = WorkflowStateEnum.PUBLISHED
        elif not user.can_access_public_site(plan=plan_obj):
            workflow_state = WorkflowStateEnum.PUBLISHED
        if workflow_state == WorkflowStateEnum.PUBLISHED:
            qs = _without_joins(qs, ENRICHED_ACTION_FIELDS)
            if first is not None:
                qs = qs[:first]
            actions = []
            for act in qs:
                cache.enrich_action(act)
                actions.append(act)
            return actions
        if first is not None:
            # Same actions as the published path returns, but as a queryset that can still be filtered
            qs = qs.filter(pk__in=list(qs[:first].values_list('pk', flat=True)))
        ret = Query._resolve_plan_action_revisions(plan_obj, workflow_state, qs, cache=cache)
        return ret

    @staticmethod
    def resolve_related_plan_actions(_root, info, plan, first=None, category=None, order_by=None, **_kwargs):
        plan_obj = get_plan_from_context(info, plan)
        if plan_obj is None:
            return None

        user = info.context.user
        if not plan_obj.is_visible_for_user(user):
            return None

        plans = plan_obj.get_all_related_plans().visible_for_user(user)
        qs = plans_actions_queryset(plans, category, first, order_by, user)
        actions = list(gql_optimizer.query(qs, info))
        # When the optimizer joins the plan, every action gets its own instance of it, and the
        # plan's own relations would be queried again for each action. Share one per plan.
        plans_by_id: dict[int, Plan] = {}
        for act in actions:
            if Action.plan.is_cached(act):
                act.plan = plans_by_id.setdefault(act.plan_id, act.plan)
        return actions

    @staticmethod
    def resolve_plan_categories(_root, info, plan, **kwargs):
        plan_obj = get_plan_from_context(info, plan)
        if plan_obj is None:
            return None

        if not plan_obj.is_visible_for_user(info.context.user):
            return None

        qs = Category.objects.filter(type__plan=plan_obj)

        category_type = kwargs.get('category_type')
        if category_type is not None:
            qs = qs.filter(type__identifier=category_type)

        return gql_optimizer.query(qs, info)

    @staticmethod
    def resolve_action(
        _root,
        info: GQLInfo,
        id: int | None = None,
        identifier: str | None = None,
        plan: str | None = None,
    ) -> Action | None:
        workflow_state = info.context.cache.query_workflow_state
        action = _resolve_published_action(id, identifier, plan, info)

        if action and not identifier:
            set_active_plan(info, action.plan)

        plan_obj = action.plan if action else None
        if plan_obj is None:
            return action

        user = info.context.user
        if not plan_obj.is_visible_for_user(user):
            return None

        if not is_authenticated(user):
            workflow_state = WorkflowStateEnum.PUBLISHED
        elif not user.can_access_public_site(plan=plan_obj):
            workflow_state = WorkflowStateEnum.PUBLISHED
        if workflow_state != WorkflowStateEnum.PUBLISHED:
            if action is None:
                return None
            action = _resolve_action_revision(action, workflow_state)

        return action

    @staticmethod
    def resolve_category(_root, info: GQLInfo, plan: str, category_type: str, external_identifier: str) -> Category | None:
        plan_obj = get_plan_from_context(info, plan)
        if not plan_obj:
            return None

        if not plan_obj.is_visible_for_user(info.context.user):
            return None

        return Category.objects.get(
            type__plan=plan_obj,
            type__identifier=category_type,
            external_identifier=external_identifier,
        )


def _resolve_public_user_from_token(info: GQLInfo) -> PublicUser | None:
    """
    Look up the PublicUser identified by the X-Public-User-Token header.

    The DB stores HMAC hashes of user tokens, so the incoming value is hashed
    before lookup. Returns None when no token header is present or the token
    doesn't match any row. A separate header (not Authorization: Bearer) is
    used so the PublicUser credential never collides with the platform's
    OAuth/OIDC bearer-token middleware.

    The lookup is scoped to the request plan's client so a token issued on one
    tenant cannot be presented on another tenant's site.
    """
    headers = info.context.get_request_headers()
    token = headers.get(PUBLIC_USER_TOKEN_HEADER)
    if not token:
        return None
    request_plan = info.context.request_plan
    if request_plan is None or request_plan.primary_client_id is None:
        return None
    return PublicUser.objects.filter(
        user_token=hash_user_token(token),
        client_id=request_plan.primary_client_id,
    ).first()


def _resolve_public_user(info: GQLInfo, user_uuid: uuid.UUID | None) -> PublicUser:
    """
    Resolve the PublicUser for an authenticated request.

    Prefers the bearer token; falls back to the legacy `userUuid` argument when
    no bearer is present. Once a user has signed up (has a user_token), the
    UUID-arg fallback is rejected so the bearer credential can't be bypassed
    by anyone who knows the UUID.
    """
    public_user = _resolve_public_user_from_token(info)
    if public_user is not None:
        return public_user
    if user_uuid is None:
        raise GraphQLError(
            'Authentication required: provide an X-Public-User-Token header or userUuid',
            extensions={'code': 'AUTHENTICATION_REQUIRED'},
        )
    try:
        public_user = PublicUser.objects.get(uuid=user_uuid)
    except PublicUser.DoesNotExist:
        raise GraphQLError('PublicUser not found', extensions={'code': 'PUBLIC_USER_NOT_FOUND'}) from None
    if public_user.user_token is not None:
        raise GraphQLError(
            'Authentication required: this account requires an X-Public-User-Token header',
            extensions={'code': 'TOKEN_REQUIRED'},
        )
    request_plan = info.context.request_plan
    if request_plan is None or request_plan.primary_client_id is None or request_plan.primary_client_id != public_user.client_id:
        raise GraphQLError('PublicUser not found', extensions={'code': 'PUBLIC_USER_NOT_FOUND'})
    return public_user


class RegisterPublicUserPayload(graphene.ObjectType[Any]):
    """Payload returned after registering a public user."""

    uuid = graphene.UUID(required=True)


class RegisterPublicUserMutation(graphene.Mutation):
    """Create a new anonymous PublicUser."""

    Output = RegisterPublicUserPayload

    @classmethod
    def mutate(cls, _root, info: GQLInfo) -> RegisterPublicUserPayload:
        client = require_request_client(info)
        public_user = PublicUser.objects.create(client=client)
        return RegisterPublicUserPayload(uuid=public_user.uuid)


class CommitToPledgePayload(graphene.ObjectType[Any]):
    """Payload returned after committing to or uncommitting from a pledge."""

    committed = graphene.Boolean(required=True)


class CommitToPledgeMutation(graphene.Mutation):
    """Create or remove a commitment to a pledge."""

    class Arguments:
        pledge_id = graphene.ID(required=True, description='ID of the Pledge')
        committed = graphene.Boolean(required=True, description='True to commit, False to uncommit')
        user_uuid = graphene.UUID(
            required=False,
            description='UUID used to identify an anonymous PublicUser.',
        )

    Output = CommitToPledgePayload

    @classmethod
    def mutate(
        cls,
        _root,
        info: GQLInfo,
        pledge_id: str,
        committed: bool,
        user_uuid: uuid.UUID | None = None,
    ) -> CommitToPledgePayload:
        public_user = _resolve_public_user(info, user_uuid)

        request_plan = info.context.request_plan
        pledge_qs = Pledge.objects.select_related('plan__features')
        if request_plan is not None and request_plan.primary_client_id is not None:
            pledge_qs = pledge_qs.filter(
                plan__clients__is_primary=True,
                plan__clients__client_id=request_plan.primary_client_id,
            )
        try:
            pledge = pledge_qs.get(id=pledge_id)
        except Pledge.DoesNotExist:
            raise GraphQLError('Pledge not found') from None

        if not pledge.plan.features.enable_community_engagement:
            raise GraphQLError('Community engagement is not enabled for this plan') from None

        canonical_pledge = pledge.get_primary_translation()

        if committed:
            PledgeCommitment.objects.get_or_create(
                pledge=canonical_pledge,
                public_user=public_user,
            )
        else:
            PledgeCommitment.objects.filter(
                pledge=canonical_pledge,
                public_user=public_user,
            ).delete()

        pledge.plan.invalidate_cache()
        return CommitToPledgePayload(committed=committed)


class SetUserDataPayload(graphene.ObjectType[Any]):
    """Payload returned after setting user data."""

    uuid = graphene.UUID(required=True)


class SetUserDataMutation(graphene.Mutation):
    """Set a key-value pair in a PublicUser's user_data."""

    class Arguments:
        key = graphene.String(required=True, description='Key to set in user_data')
        value = graphene.String(required=True, description='Value to set for the key')
        user_uuid = graphene.UUID(
            required=False,
            description='UUID used to identify an anonymous PublicUser.',
        )

    Output = SetUserDataPayload

    @classmethod
    def mutate(
        cls,
        _root,
        info: GQLInfo,
        key: str,
        value: str,
        user_uuid: uuid.UUID | None = None,
    ) -> SetUserDataPayload:
        public_user = _resolve_public_user(info, user_uuid)

        request_plan = info.context.request_plan
        if request_plan is None:
            raise GraphQLError('Plan not found for this request', extensions={'code': 'NO_PLAN'})
        if not request_plan.features.enable_community_engagement:
            raise GraphQLError(
                'Community engagement is not enabled for this plan',
                extensions={'code': 'COMMUNITY_ENGAGEMENT_DISABLED'},
            )
        if not request_plan.pledge_form_fields.filter(identifier=key).exists():
            raise GraphQLError(f'Unknown field: {key}', extensions={'code': 'UNKNOWN_FIELD'})
        if len(value) > PLEDGE_FORM_FIELD_VALUE_MAX_LENGTH:
            raise GraphQLError(
                f'Value is longer than {PLEDGE_FORM_FIELD_VALUE_MAX_LENGTH} characters',
                extensions={'code': 'VALUE_TOO_LONG'},
            )

        public_user.user_data[key] = value
        public_user.save(update_fields=['user_data'])

        return SetUserDataPayload(uuid=public_user.uuid)


class SignUpPayload(graphene.ObjectType[Any]):
    """Payload returned after a SignUp request."""

    sent = graphene.Boolean(required=True)


class SignUpMutation(graphene.Mutation):
    """
    Register a new PublicUser by email and send a PIN to verify it.

    Errors if an account already exists for the given email.
    """

    class Arguments:
        email = graphene.String(required=True, description='Email address to register.')
        terms_accepted = graphene.Boolean(
            required=True,
            description='Must be true; the user has accepted the terms.',
        )
        marketing_accepted = graphene.Boolean(
            required=True,
            description='Whether the user opted in to marketing emails.',
        )
        anon_uuid = graphene.UUID(
            required=False,
            description='UUID of the anonymous PublicUser to merge into this account once the PIN is verified.',
        )

    Output = SignUpPayload

    @classmethod
    def mutate(
        cls,
        _root,
        info: GQLInfo,
        email: str,
        terms_accepted: bool,
        marketing_accepted: bool,
        anon_uuid: uuid.UUID | None = None,
    ) -> SignUpPayload:
        enforce_rate_limit(info, group='public_user_sign_up', rate=SIGN_UP_RATE_LIMIT)
        if not terms_accepted:
            raise GraphQLError('Terms must be accepted to sign up.', extensions={'code': 'TERMS_NOT_ACCEPTED'})

        client = require_request_client(info)
        require_accounts_enabled(info)
        normalized = normalize_email(email)
        now = timezone.now()
        try:
            with transaction.atomic():
                # Check existence inside the transaction. A concurrent
                # VerifyPin may have consumed a pending attempt and created
                # the PublicUser between this mutation entering and the
                # attempt being written. Under READ COMMITTED isolation each
                # statement here sees the latest committed state, so this
                # observes the VerifyPin commit; without this re-check, the
                # SignUp would create a fresh email-only attempt for an
                # address that now has an account, and the resulting PIN
                # would be unusable because VerifyPin's existing-user path
                # ignores email-only attempts.
                if PublicUser.objects.filter(email=normalized, client=client).exists():
                    raise GraphQLError(  # noqa: TRY301
                        'An account with this email already exists.',
                        extensions={'code': 'ACCOUNT_EXISTS'},
                    )
                existing_attempt = (
                    PublicUserSignInAttempt.objects
                    .select_for_update()
                    .filter(email=normalized, client=client, public_user__isnull=True)
                    .first()
                )
                # Re-check after the attempt lock: a concurrent verifyPin
                # may have consumed the pending attempt while we were waiting.
                if PublicUser.objects.filter(email=normalized, client=client).exists():
                    raise GraphQLError(  # noqa: TRY301
                        'An account with this email already exists.',
                        extensions={'code': 'ACCOUNT_EXISTS'},
                    )
                if existing_attempt and existing_attempt.issued_at > now - SIGNUP_COOLDOWN:
                    raise GraphQLError(  # noqa: TRY301
                        'Please wait a moment before requesting another PIN.',
                        extensions={'code': 'COOLDOWN_ACTIVE'},
                    )
                issue_signup_pin(
                    email=normalized,
                    client=client,
                    terms_accepted_at=now,
                    marketing_consented_at=now if marketing_accepted else None,
                    anon_uuid=anon_uuid,
                    plan=info.context.request_plan,
                )
        except GraphQLError as err:
            logger.info('signup_rejected code={code}', code=err.extensions.get('code') if err.extensions else None)
            raise
        except Exception as exc:
            logger.exception('SignUp failed during PIN email delivery')
            raise GraphQLError(
                'Could not send verification email. Please try again.',
                extensions={'code': 'EMAIL_SEND_FAILED'},
            ) from exc
        logger.info(
            'signup_pin_issued plan={plan} has_anon_uuid={has_anon}',
            plan=info.context.request_plan.identifier if info.context.request_plan else None,
            has_anon=bool(anon_uuid),
        )
        return SignUpPayload(sent=True)


class SignInPayload(graphene.ObjectType[Any]):
    """Payload returned after a SignIn request."""

    sent = graphene.Boolean(required=True)


class SignInMutation(graphene.Mutation):
    """
    Sign in to an existing PublicUser by email; sends a PIN to verify.

    Errors if no account exists for the given email; never registers a new
    user as a side effect.
    """

    class Arguments:
        email = graphene.String(required=True, description='Email address of the account to sign into.')
        anon_uuid = graphene.UUID(
            required=False,
            description='UUID of the anonymous PublicUser to merge into this account once the PIN is verified.',
        )

    Output = SignInPayload

    @classmethod
    def mutate(
        cls,
        _root,
        info: GQLInfo,
        email: str,
        anon_uuid: uuid.UUID | None = None,
    ) -> SignInPayload:
        enforce_rate_limit(info, group='public_user_sign_in', rate=SIGN_IN_RATE_LIMIT)
        client = require_request_client(info)
        require_accounts_enabled(info)
        normalized = normalize_email(email)
        try:
            public_user = PublicUser.objects.get(email=normalized, client=client)
        except PublicUser.DoesNotExist:
            logger.info('signin_rejected code={code}', code='ACCOUNT_NOT_FOUND')
            raise GraphQLError(
                'No account found for this email.',
                extensions={'code': 'ACCOUNT_NOT_FOUND'},
            ) from None

        try:
            with transaction.atomic():
                # Lock the user row so concurrent SignIns for the same account
                # serialize; the cooldown re-check below then sees an up-to-date
                # state and can't be bypassed by a parallel request.
                PublicUser.objects.select_for_update().filter(pk=public_user.pk).first()
                existing = PublicUserSignInAttempt.objects.filter(public_user=public_user).first()
                if existing and existing.issued_at > timezone.now() - SIGNIN_COOLDOWN:
                    raise GraphQLError(  # noqa: TRY301
                        'Please wait a moment before requesting another PIN.',
                        extensions={'code': 'COOLDOWN_ACTIVE'},
                    )
                issue_signin_pin(public_user, anon_uuid=anon_uuid, plan=info.context.request_plan)
        except GraphQLError as err:
            logger.info('signin_rejected code={code}', code=err.extensions.get('code') if err.extensions else None)
            raise
        except Exception as exc:
            logger.exception('SignIn failed during PIN email delivery')
            raise GraphQLError(
                'Could not send verification email. Please try again.',
                extensions={'code': 'EMAIL_SEND_FAILED'},
            ) from exc
        logger.info(
            'signin_pin_issued plan={plan} public_user_pk={pk} has_anon_uuid={has_anon}',
            plan=info.context.request_plan.identifier if info.context.request_plan else None,
            pk=public_user.pk,
            has_anon=bool(anon_uuid),
        )
        return SignInPayload(sent=True)


class VerifyPinPayload(graphene.ObjectType[Any]):
    """Payload returned after a successful VerifyPin call."""

    user_token = graphene.String(required=True)
    pledge_ids = graphene.List(graphene.NonNull(graphene.ID), required=True)


class VerifyPinMutation(graphene.Mutation):
    """
    Validate a PIN issued by SignIn or SignUp.

    On success, rotates the PublicUser's bearer token, merges any anonymous
    pledge commitments captured at sign-in time, and returns the new token
    along with the user's current pledge IDs.
    """

    class Arguments:
        email = graphene.String(required=True, description='Email address of the PublicUser to verify.')
        pin = graphene.String(required=True, description='6-digit PIN delivered by email.')
        anon_uuid = graphene.UUID(
            required=False,
            description=(
                'Anonymous UUID for the verifying browser. Must match the value passed to signIn/signUp; '
                'binds verification to the initiating session.'
            ),
        )

    Output = VerifyPinPayload

    @staticmethod
    def _consume_attempt(
        attempt: PublicUserSignInAttempt,
        existing_user: PublicUser | None,
        normalized_email: str,
    ) -> tuple[PublicUser, str]:
        """
        Apply the successful-PIN side effects atomically inside the caller's transaction.

        For pending SignUp attempts (existing_user is None), creates the
        PublicUser using the attempt's stored consent timestamps so consent
        is only persisted once the verifier proves mailbox control. For
        SignIn attempts, reuses the existing user and stamps
        email_verified_at on first verification.
        """
        anon_uuid = attempt.anon_uuid
        if existing_user is None:
            pending_terms_accepted_at = attempt.pending_terms_accepted_at
            pending_marketing_consented_at = attempt.pending_marketing_consented_at
            attempt_client = attempt.client
            attempt.delete()
            public_user = PublicUser.objects.create(
                email=normalized_email,
                client=attempt_client,
                terms_accepted_at=pending_terms_accepted_at,
                marketing_consented_at=pending_marketing_consented_at,
                email_verified_at=timezone.now(),
            )
        else:
            attempt.delete()
            public_user = existing_user
            if public_user.email_verified_at is None:
                public_user.email_verified_at = timezone.now()
                public_user.save(update_fields=['email_verified_at'])
        if anon_uuid is not None:
            merge_anon_into_verified(public_user, anon_uuid)
        return public_user, public_user.regenerate_user_token()

    @classmethod
    def mutate(
        cls,
        _root,
        info: GQLInfo,
        email: str,
        pin: str,
        anon_uuid: uuid.UUID | None = None,
    ) -> VerifyPinPayload:
        enforce_rate_limit(info, group='public_user_verify_pin', rate=VERIFY_PIN_RATE_LIMIT)
        client = require_request_client(info)
        require_accounts_enabled(info)
        normalized = normalize_email(email)
        # Look up the user first to decide which attempt-finder path to take:
        # if there's a verified PublicUser, this is a SignIn verification;
        # otherwise it's a SignUp verification (attempt exists by email,
        # user hasn't been created yet).
        existing_user = PublicUser.objects.filter(email=normalized, client=client).first()

        # Lock the user row (when one exists) before the attempt row so a
        # parallel SignIn+VerifyPin pair can't deadlock - SignIn locks the
        # user then writes the attempt. The locks also serialize parallel
        # correct-PIN verifies so they don't both rotate user_token. Errors
        # are stored and raised outside the block so the wrong-PIN
        # attempts-counter increment commits with the transaction instead of
        # being rolled back.
        verify_error: GraphQLError | None = None
        raw_token: str | None = None
        public_user: PublicUser | None = None
        with transaction.atomic():
            locked_user: PublicUser | None = None
            if existing_user is not None:
                locked_user = PublicUser.objects.select_for_update().filter(pk=existing_user.pk).first()
                attempt = PublicUserSignInAttempt.objects.select_for_update().filter(public_user=locked_user).first()
            else:
                attempt = (
                    PublicUserSignInAttempt.objects
                    .select_for_update()
                    .filter(email=normalized, client=client, public_user__isnull=True)
                    .first()
                )
            if attempt is None:
                verify_error = GraphQLError(
                    'No active sign-in attempt for this email. Please sign in again.',
                    extensions={'code': 'NO_ACTIVE_ATTEMPT'},
                )
            elif attempt.anon_uuid != anon_uuid:
                verify_error = GraphQLError(
                    'This sign-in was started from a different browser. Please request a new PIN from this browser.',
                    extensions={'code': 'SESSION_MISMATCH'},
                )
            elif attempt.is_expired:
                verify_error = GraphQLError(
                    'PIN has expired. Please request a new one.',
                    extensions={'code': 'PIN_EXPIRED'},
                )
            elif attempt.attempts_exhausted:
                verify_error = GraphQLError(
                    'Too many attempts. Please request a new PIN.',
                    extensions={'code': 'PIN_LOCKED'},
                )
            elif not attempt.verify(pin):
                verify_error = GraphQLError('Invalid PIN.', extensions={'code': 'INVALID_PIN'})
            else:
                public_user, raw_token = cls._consume_attempt(attempt, locked_user, normalized)

        if verify_error is not None:
            logger.info(
                'pin_verify_failed code={code}',
                code=verify_error.extensions.get('code') if verify_error.extensions else None,
            )
            raise verify_error
        assert raw_token is not None
        assert public_user is not None

        logger.info(
            'pin_verified flow={flow} public_user_pk={pk}',
            flow='signup' if existing_user is None else 'signin',
            pk=public_user.pk,
        )

        # Commitments are stored against the primary translation of each
        # Pledge, but the frontend lists pledges in the active locale
        # (plan.pledges filters by active locale, with locale-specific PKs).
        # Returning raw PledgeCommitment.pledge_id would give the client
        # primary-language IDs that don't match the Pledge rows it sees, so
        # an existing commitment wouldn't be recognized after sign-in. Route
        # each commitment through get_translation_for_language so the IDs
        # line up with what plan.pledges returns. Scope to the request plan
        # and to plans with community engagement enabled, matching
        # PublicUserNode.resolve_commitments and PledgeCommitmentNode.
        language = get_language()
        committed_pledges = Pledge.objects.filter(
            commitments__public_user=public_user,
            plan__features__enable_community_engagement=True,
        )
        request_plan = info.context.request_plan
        if request_plan is not None:
            committed_pledges = committed_pledges.filter(plan=request_plan)
        pledge_ids = [str(p.get_translation_for_language(language).pk) for p in committed_pledges]
        return VerifyPinPayload(
            user_token=raw_token,
            pledge_ids=pledge_ids,
        )


class PledgeMutations(graphene.ObjectType[Any]):
    """Mutations related to pledges and community engagement."""

    register_user = RegisterPublicUserMutation.Field(
        description='Register a new anonymous public user; returns the UUID for the created user',
    )
    commit_to_pledge = CommitToPledgeMutation.Field(
        description='Commit to or uncommit from a pledge',
    )
    set_user_data = SetUserDataMutation.Field(
        description="Set a key-value pair in a PublicUser's user_data.",
    )
    sign_up = SignUpMutation.Field(
        description='Register a new PublicUser by email and send a verification PIN.',
    )
    sign_in = SignInMutation.Field(
        description='Sign in to an existing PublicUser by email and send a verification PIN.',
    )
    verify_pin = VerifyPinMutation.Field(
        description='Validate a PIN, rotate the user token, and return authentication details.',
    )


def get_plan_mutation_namespace():
    from .mutations import PlanMutations

    return PlanMutations


def get_action_mutation_namespace():
    from .mutations_action import ActionMutations

    return ActionMutations


class Mutation(graphene.ObjectType[Any]):
    pledge = graphene.Field(PledgeMutations, required=True)

    @staticmethod
    def resolve_pledge(root, info: GQLInfo) -> PledgeMutations:
        return PledgeMutations()

    plan = graphene.Field(graphene.NonNull(get_plan_mutation_namespace))
    action = graphene.Field(graphene.NonNull(get_action_mutation_namespace))

    @staticmethod
    def resolve_plan(root, info: GQLInfo):
        user = user_or_none(info.context.user)
        if user is None or not user.is_superuser:
            raise PermissionDeniedError(info, 'Superuser required for this operation.')
        return get_plan_mutation_namespace()()

    @staticmethod
    def resolve_action(root, info: GQLInfo):
        user = user_or_none(info.context.user)
        if user is None or not user.is_active:
            raise PermissionDeniedError(info, 'Authentication required for this operation.')
        return get_action_mutation_namespace()()


@sb.type
class PlanUpdate:
    identifier: sb.ID
    cache_invalidated_at: datetime


@sb.type
class Subscription:
    @sb.subscription
    async def plan_cache_invalidations(self, info: gql.Info) -> AsyncGenerator[list[PlanUpdate]]:
        ws = info.context.get_ws_consumer()
        channel_layer = ws.channel_layer
        if channel_layer is None:
            raise ValueError('Channel layer is not available')
        await channel_layer.group_add('plan_cache_invalidations', ws.channel_name)
        async with ws.listen_to_channel('plan.cache_invalidated') as listener:
            async for message in listener:
                plan_identifier = message.get('plan_identifier')
                if plan_identifier is None:
                    continue
                invalidated_at = message.get('invalidated_at')
                if invalidated_at is None:
                    continue
                yield [PlanUpdate(identifier=plan_identifier, cache_invalidated_at=datetime.fromisoformat(invalidated_at))]
