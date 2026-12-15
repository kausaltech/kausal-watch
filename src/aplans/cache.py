from __future__ import annotations

from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, Any, TypeVar, cast

from django.contrib.contenttypes.models import ContentType
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Left, Length
from wagtail.models import Revision

import sentry_sdk

from kausal_common.datasets.models import Dataset, DatasetSchema

from aplans.graphql_types import WorkflowStateEnum

from actions.models import (
    Action,
    AttributeType,
    CategoryType,
    Plan,
)
from actions.models.category import Category, CategoryLevel
from indicators.models import Indicator, IndicatorLevel
from pages.models import ActionListPage, IndicatorListPage
from reports.models import Report

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.db.models.base import Model
    from wagtail.models import Page
    from wagtail.query import PageQuerySet

    from kausal_common.datasets.models import DatasetSchemaQuerySet, DatasetScopeType

    from actions.models import (
        ActionImplementationPhase,
        ActionStatus,
        AttributeTypeChoiceOption,
    )
    from actions.models.action import ActionQuerySet
    from admin_site.models import BuiltInFieldCustomization
    from images.models import AplansRendition
    from orgs.models import Organization, OrganizationQuerySet
    from pages.models import AplansPage
    from people.models import Person, PersonQuerySet
    from users.models import User


@dataclass
class PlanSpecificCache:
    plan: Plan
    organizations: dict[int, Organization] = field(default_factory=dict)
    organizations_by_path: dict[str, Organization] = field(default_factory=dict)
    persons: dict[int, Person] = field(default_factory=dict)
    organization_action_count_cache: OrganizationActionCountCache | None = None
    schemas_by_model: dict[type[Model], DatasetSchemaQuerySet] = field(default_factory=dict)
    # Task assignments of the plan, keyed by task id; see `populate_task_assignments()`
    task_responsible_parties: dict[int, list[Any]] = field(default_factory=dict)
    task_contact_persons: dict[int, list[Any]] = field(default_factory=dict)

    @cached_property
    def built_in_field_customizations(self) -> dict[tuple[int, str], BuiltInFieldCustomization]:
        from admin_site.models import BuiltInFieldCustomization

        return BuiltInFieldCustomization.for_plan(self.plan)

    @cached_property
    def category_types(self) -> list[CategoryType]:
        cts = list(self.plan.category_types.all())
        for ct in cts:
            ct.plan = self.plan
        return cts

    @cached_property
    def category_types_by_id(self) -> dict[int, CategoryType]:
        return {ct.id: ct for ct in self.category_types}

    @cached_property
    def category_levels_by_type_id(self) -> dict[int, list[CategoryLevel]]:
        """Return the levels of all of the plan's category types, in order."""
        levels: dict[int, list[CategoryLevel]] = {ct.pk: [] for ct in self.category_types}
        for level in CategoryLevel.objects.filter(type__plan=self.plan).order_by('type', 'order'):
            ct = self.category_types_by_id.get(level.type_id)
            if ct is None:
                continue
            level.type = ct
            levels[ct.pk].append(level)
        return levels

    def get_category_levels(self, category_type: CategoryType) -> list[CategoryLevel]:
        """Return the levels of `category_type`, querying them only if it is not one of the plan's category types."""
        levels = self.category_levels_by_type_id.get(category_type.pk)
        if levels is None:
            return list(category_type.levels.all())
        return levels

    @cached_property
    def category_parent_ids(self) -> dict[int, int | None]:
        """Return the parent ids of the plan's categories by category id."""
        qs = Category.objects.filter(type__plan=self.plan).values_list('id', 'parent_id')
        return dict(qs)

    def get_category_depth(self, category: Category, max_depth: int) -> int | None:
        """
        Return how many ancestors `category` has, counting at most `max_depth` of them.

        Returns None if the plan's categories do not agree with `category` on its parent, e.g. for a draft
        that moves it, so that the caller follows the category's own parents.
        """
        parent_ids = self.category_parent_ids
        if category.pk not in parent_ids or parent_ids[category.pk] != category.parent_id:
            return None
        depth = 0
        parent_id = category.parent_id
        while parent_id is not None and depth < max_depth:
            if parent_id not in parent_ids:
                return None
            depth += 1
            parent_id = parent_ids[parent_id]
        return depth

    @cached_property
    def action_statuses(self) -> list[ActionStatus]:
        return list(self.plan.action_statuses.all())

    @cached_property
    def plan_has_action_dependency_roles(self):
        return self.plan.action_dependency_roles.exists()

    @cached_property
    def implementation_phases(self) -> list[ActionImplementationPhase]:
        return list(self.plan.action_implementation_phases.all())

    @cached_property
    def translated_root_page(self) -> Page | None:
        root = self.plan.get_translated_root_page()
        if root is None:
            return None
        return root.specific

    @cached_property
    def action_list_page(self) -> ActionListPage | None:
        cached_pages: list[AplansPage] | None = self.__dict__.get('visible_pages')
        if cached_pages is not None:
            return next((page for page in cached_pages if isinstance(page, ActionListPage)), None)

        root = self.translated_root_page
        pages = self._live_public_pages
        if root is None or pages is None:
            return None
        # Match visible_pages: a descendant is eligible only if its immediate parent
        # is also live and public within this translated tree.
        parent_path = Left(OuterRef('path'), Length(OuterRef('path')) - root.steplen)
        has_visible_parent = Exists(pages.filter(path=parent_path))
        page = pages.type(ActionListPage).filter(Q(pk=root.pk) | Q(has_visible_parent)).specific().first()
        return cast('ActionListPage | None', page)

    @cached_property
    def indicator_list_page(self) -> IndicatorListPage | None:
        for page in self.visible_pages:
            if isinstance(page, IndicatorListPage):
                return page
        return None

    @cached_property
    def _live_public_pages(self) -> PageQuerySet[Page] | None:
        root = self.translated_root_page
        if root is None:
            return None
        return root.get_descendants(inclusive=True).live().public()

    @cached_property
    def visible_pages(self) -> list[AplansPage]:
        if self._live_public_pages is None:
            return []
        pages = self._live_public_pages.specific()

        # We store the parent object in the page object itself to avoid extra DB hits.
        # MP_Node.get_parent() will use this cached parent object if it exists.
        # Also, we filter out pages that don't have a visible parent.
        pages_by_path = {page.path: page for page in pages}
        visible_pages = []
        for page in pages:
            parent_path = page._get_basepath(page.path, depth=page.depth - 1)
            parent = pages_by_path.get(parent_path)
            setattr(page, '_cached_parent_obj', parent)  # noqa: B010
            if page != self.translated_root_page and parent is None:
                continue
            visible_pages.append(page)

        return cast('list[AplansPage]', visible_pages)

    @cached_property
    def plan_indicator_ids(self) -> frozenset[int]:
        return frozenset(IndicatorLevel.objects.filter(plan=self.plan).values_list('indicator_id', flat=True))

    @cached_property
    def plan_dataset_schemas(self) -> DatasetSchemaQuerySet:
        return DatasetSchema.objects.get_queryset().for_scope(self.plan)

    @cached_property
    def category_type_dataset_schemas_by_id(self) -> dict[int, list[DatasetSchema]]:
        ct_content_type = ContentType.objects.get_for_model(CategoryType)
        plan_category_type_ids = set(self.plan.category_types.values_list('id', flat=True))
        qs = (
            DatasetSchema.objects
            .get_queryset()
            .for_model(CategoryType)
            .filter(scopes__scope_id__in=plan_category_type_ids)
            .prefetch_related('scopes')
            .distinct()
        )
        by_id: dict[int, list[DatasetSchema]] = {}
        for ds in qs:
            for scope in ds.scopes.all():
                if scope.scope_content_type_id == ct_content_type.pk and scope.scope_id in plan_category_type_ids:
                    by_id.setdefault(scope.scope_id, []).append(ds)
        return by_id

    def _pair_schemas_with_datasets(
        self,
        schemas: list[DatasetSchema],
        model_label: str,
        instance_id: int,
    ) -> list[tuple[DatasetSchema, Dataset | None]]:
        datasets_by_schema = self.datasets_by_scope_by_schema.get(model_label, {}).get(instance_id, {})
        return [(s, datasets_by_schema.get(str(s.uuid))) for s in schemas]

    def get_dataset_schemas_for_object(self, instance: DatasetScopeType) -> list[tuple[DatasetSchema, Dataset | None]]:
        """
        Return all schemas applicable to the given instance, paired with that instance's dataset (or None).

        The pairing lets callers distinguish which schemas already have data for the specific
        instance (dataset is not None) from those that do not (dataset is None), without a
        separate lookup into datasets_by_scope_by_schema.
        """
        if isinstance(instance, Action):
            if instance.plan_id != self.plan.id:
                return []
            return self._pair_schemas_with_datasets(list(self.plan_dataset_schemas), 'actions.Action', instance.id)

        if isinstance(instance, Indicator):
            if instance.id not in self.plan_indicator_ids:
                return []
            # Each indicator owns its own schema (1:1), scoped to the indicator
            if instance.dataset_schema is None:
                return []
            return self._pair_schemas_with_datasets([instance.dataset_schema], 'indicators.Indicator', instance.id)

        assert isinstance(instance, Category)
        schemas = self.category_type_dataset_schemas_by_id.get(instance.type_id, [])
        return self._pair_schemas_with_datasets(schemas, 'actions.Category', instance.id)

    @cached_property
    def datasets_by_scope_by_schema(self) -> dict[str, dict[int, dict[str, Dataset]]]:
        result: dict[str, dict[int, dict[str, Dataset]]] = {}
        plan_content_type = ContentType.objects.get_for_model(Plan)
        action_content_type = ContentType.objects.get_for_model(Action)
        category_type_content_type = ContentType.objects.get_for_model(CategoryType)
        indicator_content_type = ContentType.objects.get_for_model(Indicator)
        action_datasets = Dataset.objects.filter(
            schema__scopes__scope_content_type=plan_content_type,
            schema__scopes__scope_id=self.plan.pk,
            scope_content_type=action_content_type,
        )
        category_content_type = ContentType.objects.get_for_model(Category)
        category_type_ids = self.plan.category_types.values_list('id', flat=True)
        category_datasets = Dataset.objects.filter(
            schema__scopes__scope_content_type=category_type_content_type,
            schema__scopes__scope_id__in=category_type_ids,
            scope_content_type=category_content_type,
        )
        indicator_datasets = Dataset.objects.filter(
            schema__scopes__scope_content_type=indicator_content_type,
            schema__scopes__scope_id__in=self.plan_indicator_ids,
            scope_content_type=indicator_content_type,
            scope_id__in=self.plan_indicator_ids,
        )
        for ds in action_datasets:
            if ds.scope_id is not None and ds.schema is not None:
                result.setdefault('actions.Action', {}).setdefault(ds.scope_id, {})[str(ds.schema.uuid)] = ds
        for ds in category_datasets:
            if ds.scope_id is not None and ds.schema is not None:
                result.setdefault('actions.Category', {}).setdefault(ds.scope_id, {})[str(ds.schema.uuid)] = ds
        for ds in indicator_datasets:
            if ds.scope_id is not None and ds.schema is not None:
                result.setdefault('indicators.Indicator', {}).setdefault(ds.scope_id, {})[str(ds.schema.uuid)] = ds
        return result

    def populate_organizations(self, organizations: OrganizationQuerySet) -> None:
        """Add the organizations from a queryset to the cache, keeping any organizations that might already be in the cache."""
        for org in list(organizations):
            self.organizations[org.pk] = org
            self.organizations_by_path[org.path] = org

    def populate_persons(self, persons: PersonQuerySet) -> None:
        """Add the persons from a queryset to the cache, keeping any persons that might already be in the cache."""
        for person in list(persons):
            self.persons[person.pk] = person

    def populate_task_contact_persons(self, contact_persons: Iterable[Any]) -> None:
        """
        Group a plan's task contact persons by task.

        Their resolver has to be custom, because it applies the contact-person redaction, and a custom
        resolver is one the query optimizer will not build a nested prefetch for — so it would otherwise
        read the relation once per task. Prefetching on the action queryset instead collides with the
        prefetches the optimizer does register, which vary with the shape of the query.
        """
        for assignment in contact_persons:
            self.task_contact_persons.setdefault(assignment.task_id, []).append(assignment)

    def populate_task_responsible_parties(self, responsible_parties: Iterable[Any]) -> None:
        """Group a plan's task responsible parties by task, for the reason given above."""
        for assignment in responsible_parties:
            self.task_responsible_parties.setdefault(assignment.task_id, []).append(assignment)

    def get_organization(self, pk: int) -> Organization | None:
        return self.organizations.get(pk)

    def get_person(self, pk: int) -> Person | None:
        return self.persons.get(pk)

    def get_action_status(self, *, id: int | None = None, identifier: str | None = None) -> ActionStatus | None:
        # Must supply either id or identifier
        assert bool(id is None) != bool(identifier is None)

        for a_s in self.action_statuses:
            if id is not None:
                if a_s.id == id:
                    return a_s
            elif a_s.identifier == identifier:
                return a_s
        return None

    def get_action_implementation_phase(
        self, *, id: int | None = None, identifier: str | None = None
    ) -> ActionImplementationPhase | None:
        assert bool(id is None) != bool(identifier is None)
        for implementation_phase in self.implementation_phases:
            if id is not None:
                if implementation_phase.id == id:
                    return implementation_phase
            elif implementation_phase.identifier == identifier:
                return implementation_phase
        return None

    @cached_property
    def attribute_choice_options(self) -> dict[int, AttributeTypeChoiceOption]:
        result = {}
        plan_content_type = ContentType.objects.get_for_model(Plan)
        choice_formats = (
            AttributeType.AttributeFormat.ORDERED_CHOICE,
            AttributeType.AttributeFormat.OPTIONAL_CHOICE_WITH_TEXT,
            AttributeType.AttributeFormat.UNORDERED_CHOICE,
        )
        for attribute_type in (
            AttributeType.objects
            .filter(
                scope_content_type=plan_content_type,
            )
            .filter(
                scope_id=self.plan.pk,
            )
            .filter(
                format__in=choice_formats,
            )
        ).prefetch_related('choice_options'):
            for choice_option in attribute_type.choice_options.all():
                result[choice_option.pk] = choice_option
        return result

    def get_choice_option(self, pk) -> AttributeTypeChoiceOption:
        return self.attribute_choice_options[pk]

    @cached_property
    def open_reports(self) -> list[Report]:
        """Return the plan's reports that actions can still be submitted to, by template and newest first."""
        qs = (
            Report.objects
            .filter(type__plan=self.plan, is_complete=False)
            .select_related('type__plan')
            .order_by('type__name', 'type_id', '-start_date', '-pk')
        )
        return list(qs)

    @classmethod
    def fetch(cls, plan_id: int) -> Plan:
        plan = Plan.objects.filter(id=plan_id).select_related('features').prefetch_related('domains').first()
        assert plan is not None, 'Invalid plan id'
        return plan

    def enrich_action(self, action: Action) -> None:
        if action.plan_id == self.plan.id:
            action.plan = self.plan
        if action.status_id is not None:
            action.status = self.get_action_status(id=action.status_id)
        if action.implementation_phase_id is not None:
            action.implementation_phase = self.get_action_implementation_phase(id=action.implementation_phase_id)


class WatchObjectCache:
    plan_caches: dict[int, PlanSpecificCache]
    plan_caches_by_identifier: dict[str, PlanSpecificCache]
    admin_plan_cache: PlanSpecificCache | None
    query_workflow_state: WorkflowStateEnum
    organization_action_count_cache: OrganizationActionCountCache | None
    user: User | None
    # Plans whose contact people and organizations have been loaded; see `populate_people_of_plan()`
    # in `actions.schema`, which is what fills them.
    plans_with_people_loaded: set[int]
    # Plans whose task assignments have been loaded, per relation, by the resolvers that serve them
    plans_with_task_contact_persons_loaded: set[int]
    plans_with_task_responsible_parties_loaded: set[int]
    # Attributes of image renditions by image id and filter spec. A listing may show the same image
    # hundreds of times (e.g. an organization's logo on each of its actions), and the rendition's
    # URL can cost a storage call, such as an S3 URL signature.
    image_rendition_attrs: dict[tuple[int, str], dict[str, Any]]
    image_renditions: dict[tuple[int, str], AplansRendition]
    # Choice options by attribute type id. Every attribute of a listing has its own instance of its
    # attribute type, and clients ask for the options of each.
    attribute_type_choice_options: dict[int, list[AttributeTypeChoiceOption]]

    def __init__(self, user: User | None = None) -> None:
        self.plan_caches = {}
        self.plan_caches_by_identifier = {}
        self.admin_plan_cache = None
        self.query_workflow_state = WorkflowStateEnum.PUBLISHED
        self.user = user
        self.organization_action_count_cache = None
        self.plans_with_people_loaded = set()
        self.plans_with_task_contact_persons_loaded = set()
        self.plans_with_task_responsible_parties_loaded = set()
        self.image_rendition_attrs = {}
        self.image_renditions = {}
        self.attribute_type_choice_options = {}

    def get_attribute_type_choice_options(self, attribute_type: AttributeType) -> list[AttributeTypeChoiceOption]:
        """Return all choice options of `attribute_type`, archived ones included, querying them once per request."""
        options = self.attribute_type_choice_options.get(attribute_type.pk)
        if options is None:
            options = list(attribute_type.choice_options.all())
            self.attribute_type_choice_options[attribute_type.pk] = options
        return options

    def for_plan_id(self, plan_id: int) -> PlanSpecificCache:
        plan_cache = self.plan_caches.get(plan_id)
        if plan_cache is None:
            with sentry_sdk.start_span(name='init plan cache', attributes={'sentry.op': 'cache.fetch'}):
                plan = PlanSpecificCache.fetch(plan_id)
                plan_cache = PlanSpecificCache(plan)
            self.plan_caches[plan_id] = plan_cache
        return plan_cache

    def for_plan_identifier(self, plan_identifier: str) -> PlanSpecificCache | None:
        plan_cache = self.plan_caches_by_identifier.get(plan_identifier)
        if plan_cache is None:
            plan_id = Plan.objects.filter(identifier=plan_identifier).values_list('id', flat=True).first()
            if plan_id is None:
                return None
            if plan_id in self.plan_caches:
                plan_cache = self.plan_caches[plan_id]
            else:
                plan_cache = self.for_plan_id(plan_id)
            self.plan_caches_by_identifier[plan_identifier] = plan_cache
        return plan_cache

    def for_plan(self, plan: Plan) -> PlanSpecificCache:
        return self.for_plan_id(plan.id)

    def for_page_path(self, path: str) -> PlanSpecificCache | None:
        for plan_cache in self.plan_caches.values():
            root_page = plan_cache.translated_root_page
            if root_page is None:
                continue
            if path.startswith(root_page.path):
                return plan_cache
        return None


class OrganizationActionCountCache:
    plans: list[Plan]
    data: dict[int, int]
    action_qs: ActionQuerySet
    organization_responsible_party_queryset_filter: Q

    def __init__(self, action_qs: ActionQuerySet) -> None:
        self.action_qs = action_qs
        self.organization_responsible_party_queryset_filter = Q()
        self.data = self._construct_cache_data()

    def _construct_cache_data(self) -> dict[int, int]:
        actions_without_revisions = self.action_qs.filter(
            latest_revision__isnull=True,
        ).prefetch_related(
            'responsible_parties__organization',
        )
        actions_with_revisions = self.action_qs.filter(latest_revision__isnull=False)
        organization_pks_from_revisions = set()
        revisions = Revision.objects.filter(pk__in=actions_with_revisions.values_list('latest_revision_id', flat=True))
        result: dict[int, int] = {}
        for revision in revisions:
            for arp in revision.content.get('responsible_parties', []):
                org_id = arp.get('organization')
                if org_id is None:
                    continue
                result[org_id] = result.get(org_id, 0) + 1
                organization_pks_from_revisions.add(org_id)
        for action in actions_without_revisions:
            for arp in action.responsible_parties.all():
                result[arp.organization_id] = result.get(arp.organization_id, 0) + 1
        self.organization_responsible_party_queryset_filter = Q(
            Q(responsible_actions__action__in=self.action_qs) | Q(id__in=organization_pks_from_revisions),
        )
        return result

    def get_action_count_for_organization(self, org_id: int) -> int:
        return self.data.get(org_id, 0)


T = TypeVar('T')
S = TypeVar('S')


class SerializedDictWithRelatedObjectCache(dict[T, S]):
    cache: PlanSpecificCache | None

    def __init__(self, *args, cache: PlanSpecificCache | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.cache = cache
