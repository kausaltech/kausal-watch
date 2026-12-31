from __future__ import annotations

import contextlib
import copy
import logging
import re
import typing
import uuid
from collections import defaultdict
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Self, TypedDict, cast

import reversion
import strawberry as sb
from django.conf import settings
from django.contrib import admin
from django.contrib.admin.utils import quote
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.fields import GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.core.validators import URLValidator
from django.db import models, transaction
from django.db.models import Count, Exists, F, IntegerField, Max, OuterRef, Q
from django.db.models.functions import Cast
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext_lazy as _
from modelcluster.fields import ParentalKey, ParentalManyToManyField
from modelcluster.models import ClusterableModel, model_from_serializable_data
from modeltrans.fields import TranslatedVirtualField, TranslationField
from modeltrans.manager import MultilingualQuerySet
from modeltrans.translator import get_i18n_field
from reversion.models import Version
from wagtail.admin.panels.base import Panel
from wagtail.fields import RichTextField
from wagtail.log_actions import log
from wagtail.models import (
    DraftStateMixin,
    LockableMixin,
    Revision,
    RevisionMixin,
    Task,
    TaskState,
    Workflow,
    WorkflowMixin,
    WorkflowTask,
)
from wagtail.search.queryset import SearchableQuerySetMixin

from modelsearch import index

from kausal_common.models.permissions import PermissionedModel, PermissionedQuerySet
from kausal_common.models.rich_text import RichTextEditorCompatibleMixin
from kausal_common.models.types import MLModelManager
from kausal_common.users import user_or_none

from aplans.utils import (
    DateFormatField,
    IdentifierField,
    OrderedModel,
    PlanRelatedModel,
    PlanRelatedModelQuerySet,
    PlanRelatedModelWithRevision,
    PlanRelatedOrderedModel,
    RestrictedVisibilityModel,
    generate_identifier,
)

from actions.models.category import Category
from actions.permission_policy import ActionPermissionPolicy, ActionTaskPermissionPolicy
from admin_site.models import BaseChangeLogMessage
from content.terms import admin_term_gettext_lazy, admin_term_pgettext_lazy, term_gettext
from indicators.models import Indicator
from orgs.models import Organization
from search.backends import TranslatedAutocompleteField, TranslatedSearchField
from search.models import SearchableModel
from users.models import User

from ..action_status_summary import ActionStatusSummaryIdentifier, ActionTimelinessIdentifier
from ..attributes import AttributeFieldPanel, AttributeType, AttributeValue, CategoryChoiceAttributeValue, DraftAttributes
from ..monitoring_quality import determine_monitoring_quality
from ..validation import TASK_DUE_DATE_REQUIRED_MESSAGE
from .action_deps import ActionDependencyRelationship
from .attributes import Attribute, AttributeCategoryChoice, AttributeType as AttributeTypeModel, ModelWithAttributes
from .features import PlanFeatures

if typing.TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence
    from datetime import datetime

    from django.db.models import QuerySet
    from django.db.models.expressions import Combinable
    from django.db.models.options import Options
    from modelcluster.fields import PK
    from wagtail.models import (
        SerializableData,
    )
    from wagtail.models.workflows import TaskStateQuerySet

    from kausal_common.models.types import FK, M2M, GetDisplayMethod, RevMany, RevManyQS
    from kausal_common.users import UserOrAnon

    from aplans.cache import PlanSpecificCache, WatchObjectCache
    from aplans.graphql_types import WorkflowStateEnum
    from aplans.schema_context import WatchGraphQLContext
    from aplans.types import WatchRequest
    from aplans.utils import (
        ConstantMetadata,
    )

    from actions.models.category import CategoryType
    from actions.models.pledge import Pledge
    from indicators.models import ActionIndicator, ActionIndicatorQuerySet, IndicatorQuerySet
    from people.models import Person

    from ..action_status_summary import SummaryContext
    from .action_deps import ActionDependencyRelationshipQuerySet, ActionDependencyRole
    from .plan import MonitoringQualityPoint, Plan


logger = logging.getLogger(__name__)


class ActionQuerySet(  # type: ignore[override]
    SearchableQuerySetMixin,
    MultilingualQuerySet['Action'],
    PlanRelatedModelQuerySet['Action'],
    PermissionedQuerySet['Action'],
):
    def modifiable_by(self, user: UserOrAnon) -> Self:
        if not isinstance(user, User):
            return self.none()
        if user.is_superuser:
            return self
        person = user.get_corresponding_person()
        # The queryset counterpart of User.can_modify_action(), which also grants organization plan admins rights
        # only in the plan they were granted for
        query = Q(pk__in=self.model.objects.get_queryset().user_is_org_admin_for(user).values('pk'))
        if person:
            query |= Q(plan__in=person.general_admin_plans.all())
            query |= Q(contact_persons__person=person)
        return self.filter(query).distinct()

    def without_merged_unless_admin(self, user: User) -> Self:
        """
        Leave out merged actions, except for the plan admins of their plans.

        `User.can_modify_action()` lets only admins edit merged actions, but `modifiable_by()` does not tell them apart.
        """
        if user.is_superuser:
            return self
        person = user.get_corresponding_person()
        admin_plans = person.general_admin_plans.all() if person is not None else []
        return self.filter(Q(merged_with__isnull=True) | Q(plan__in=admin_plans))

    def publishable_by(self, user: User) -> Self:
        """
        Filter to the actions the user may publish.

        The queryset counterpart of `User.can_publish_action()`: superusers and plan admins may publish; on a plan
        whose moderation workflow has at most one step, so do the moderators among the action's contact persons.
        Organization admins may not: the contact persons' editor and moderator roles are the only way to grant
        moderation rights.
        """
        if user.is_superuser:
            return self
        person = user.get_corresponding_person()
        if person is None:
            return self.none()
        # Like `User.can_publish_action()`, which rejects only workflows of more than one step
        single_step_workflows = Workflow.objects.annotate(step_count=Count('workflow_tasks')).filter(step_count__lte=1)
        moderated_actions = ActionContactPerson.objects.filter(ActionContactPerson.moderators_q(), person=person)
        query = Q(plan__in=person.general_admin_plans.all()) | Q(
            plan__features__moderation_workflow__in=single_step_workflows,
            pk__in=moderated_actions.values('action_id'),
        )
        return self.filter(query)

    def user_is_contact_for(self, user: User):
        person = user.get_corresponding_person()
        if person is None:
            return self.none()
        qs = self.filter(Q(contact_persons__person=person)).distinct()
        return qs

    def user_is_task_contact_for(self, user: User):
        """
        Filter to actions where the user is a contact person of one of the tasks.

        Only plans that record task assignees count; elsewhere the assignments are hidden. Being a task
        contact grants no staff role, which is why this is not part of `user_has_staff_role_for()`.
        """
        person = user.get_corresponding_person()
        if person is None:
            return self.none()
        qs = self.filter(
            tasks__contact_persons__person=person,
            plan__features__has_action_task_assignees=True,
        ).distinct()
        return qs

    def user_is_org_admin_for(self, user: User, plan: Plan | None = None):
        """
        Filter to actions the user administers by way of being an organization plan admin.

        An `OrganizationPlanAdmin` makes its person an admin of the organization and its descendants in
        its own plan only, so each one matches only the actions of that plan. Otherwise an organization
        admin of one plan could edit that organization's actions in every other plan.
        """
        person = user.get_corresponding_person()
        if person is None:
            return self.none()
        admins = person.organization_plan_admins.select_related('organization')
        if plan is not None:
            admins = admins.filter(plan=plan)
        query = Q(pk__in=[])  # always false; Q() would match everything
        for org_admin in admins:
            org_path = org_admin.organization.path
            is_responsible = Q(responsible_parties__organization__path__startswith=org_path)
            is_primary = Q(primary_org__path__startswith=org_path)
            query |= Q(plan_id=org_admin.plan_id) & (is_responsible | is_primary)
        return self.filter(query).distinct()

    def user_has_staff_role_for(self, user: UserOrAnon, plan: Plan | None = None):
        if isinstance(user, AnonymousUser):
            return self.none()
        qs = self.user_is_contact_for(user) | self.user_is_org_admin_for(user, plan)
        return qs

    def unmerged(self) -> Self:
        return self.filter(merged_with__isnull=True)

    def active(self) -> Self:
        return self.unmerged().exclude(status__is_completed=True)

    def visible_for_user(self, user: UserOrAnon | None, plan: Plan | str | None = None) -> Self:
        """
        Filter by visibility for the current user in a plan context.

        Actions marked as internal are only shown to the staff of their own plan, i.e. to
        users with admin access to it. Being authenticated is not by itself enough, and
        staff of one plan gain no access to the internal actions of another.

        A None value is interpreted identically a non-authenticated user.
        """
        from actions.models.plan import Plan

        plans: Iterable[Plan]
        if plan:
            if isinstance(plan, str):
                plan = Plan.objects.get(identifier=plan)
            plans = [plan] if plan.is_visible_for_user(user) else []
        else:
            plans = Plan.objects.qs.visible_for_user(user)

        qs = self.filter(plan__in=plans)
        is_public = Q(visibility=RestrictedVisibilityModel.VisibilityState.PUBLIC)
        if user is None or not user.is_authenticated:
            return qs.filter(is_public)
        return qs.filter(is_public | Q(plan__in=user.get_adminable_plans()))

    def visible_for_public(self) -> Self:
        return self.visible_for_user(None)

    def complete_for_report(self, report):
        from reports.models import ActionSnapshot

        action_ids = (
            ActionSnapshot.objects
            .filter(report=report)
            .annotate(action_id=Cast('action_version__object_id', output_field=IntegerField()))
            .values_list('action_id')
        )
        return self.filter(id__in=action_ids)

    def annotate_related_indicator_counts(self, plan: Plan, user: User | None):
        return self.annotate(
            indicator_count=Count(
                'related_indicators',
                filter=Q(related_indicators__indicator__in=Indicator.objects.qs.available_for_plan(plan).visible_for_user(user)),
            ),
            indicators_with_goals_count=Count(
                'related_indicators',
                filter=Q(
                    related_indicators__indicator__in=Indicator.objects.qs
                    .available_for_plan(plan)
                    .visible_for_user(user)
                    .filter(goals__isnull=False)
                ),
            ),
        )

    def annotate_has_dependency_relationships(self) -> Self:
        dep_qs = ActionDependencyRelationship.objects.filter(Q(preceding=OuterRef('pk')) | Q(dependent=OuterRef('pk')))
        return self.annotate(has_dependencies=Exists(dep_qs))

    def by_id_or_identifier(self, id_or_identifier: str) -> Self:
        """Get an action by id or identifier."""
        if id_or_identifier.isnumeric():
            return self.filter(pk=id_or_identifier)
        return self.filter(identifier=id_or_identifier)


if TYPE_CHECKING:

    class ActionManager(MLModelManager['Action', ActionQuerySet]): ...

else:
    ActionManager = MLModelManager.from_queryset(ActionQuerySet)


class ActionIdentifierSearchMixin(index.BaseField):
    def get_value(self, obj: Action):
        # If the plan doesn't have meaningful action identifiers,
        # do not index them.
        if (has_identifier := getattr(obj, '_plan_has_action_identifiers', None)) is None:
            has_identifier = obj.plan.features.has_action_identifiers
        if not has_identifier:
            return None
        return super().get_value(obj)


class ActionIdentifierSearchField(ActionIdentifierSearchMixin, index.SearchField):
    pass


class ActionIdentifierAutocompleteField(ActionIdentifierSearchMixin, index.AutocompleteField):
    pass


class ResponsiblePartyDict(TypedDict):
    organization: Organization
    # Allowed roles in ActionResponsibleParty.Role.values
    # https://stackoverflow.com/a/67292548/14595546
    role: Literal['primary', 'collaborator'] | None


ACTION_FIELDS_TO_ADD_TO_REVERSION = ModelWithAttributes.REVERSION_FOLLOW + [
    'responsible_parties',
    'tasks',
    'primary_org',
    'related_indicators',
    'action_category_through',
]


REVISION_METADATA_FIELDS = frozenset(
    {f.name for mixin in (DraftStateMixin, LockableMixin, RevisionMixin) for f in mixin._meta.local_fields}
    | {'updated_at', 'version', 'order'}
)


RICH_TEXT_BLOCK_KEY = re.compile(r' data-block-key="[^"]*"')


def _comparable(key: str, value: Any) -> Any:
    """Return the revision content value in a form that ignores differences the editors make without a change."""
    if key == 'i18n' and isinstance(value, dict):
        value = {k: RICH_TEXT_BLOCK_KEY.sub('', v) for k, v in value.items() if v}
    elif isinstance(value, str):
        value = RICH_TEXT_BLOCK_KEY.sub('', value)
    if value in ('', [], {}):
        return None
    return value


def _matches_attribute(value: AttributeValue, attribute: Attribute | None) -> bool:
    """Tell whether committing `value` would leave the stored `attribute` as it is."""
    if attribute is None or not value.should_exist_in_database():
        return attribute is None and not value.should_exist_in_database()
    if isinstance(value, CategoryChoiceAttributeValue):
        assert isinstance(attribute, AttributeCategoryChoice)
        stored = set(attribute.categories.values_list('pk', flat=True))
        return stored == {category.pk for category in value.categories}
    return all(
        _comparable(key, getattr(attribute, key, None)) == _comparable(key, new)
        for key, new in value.attribute_model_kwargs().items()
    )


def _renormalize_row_pks(live_rows: list[models.Model], new_rows: list[models.Model], target_field: str) -> None:
    """Make each new row update the live row of the same target, so that swapping targets between roles saves."""

    def set_pk(row: models.Model, pk: int | None) -> None:
        row.pk = pk

    _renormalize_pks_for_unique_constraint(
        db_items=live_rows,
        target_items=new_rows,
        get_pk_db=lambda row: row.pk,
        get_wrapped_id_db=lambda row: getattr(row, f'{target_field}_id'),
        get_pk_target=lambda row: row.pk,
        set_pk_target=set_pk,
        get_wrapped_id_target=lambda row: getattr(row, f'{target_field}_id'),
    )


def _relation_state(rows: Iterable[models.Model]) -> list[dict[str, Any]]:
    states = []
    for row in rows:
        state = {f.attname: getattr(row, f.attname) for f in row._meta.concrete_fields if not f.primary_key}
        states.append(state)
    return sorted(states, key=repr)


def _relation_change_data(old_rows: Iterable[Any], new_rows: Iterable[Any], target_field: str) -> dict[str, list[dict[str, Any]]]:
    def by_target(rows: Iterable[Any]) -> dict[int, Any]:
        return {getattr(row, f'{target_field}_id'): row for row in rows}

    def entry(row: Any, **extra: Any) -> dict[str, Any]:
        data = {'id': getattr(row, f'{target_field}_id'), 'name': str(getattr(row, target_field)), 'role': row.role}
        if hasattr(row, 'primary_contact'):
            data['primary_contact'] = row.primary_contact
        return data | extra

    old, new = by_target(old_rows), by_target(new_rows)
    kept = [(old[target_id], row) for target_id, row in new.items() if target_id in old]
    return {
        'added': [entry(row) for target_id, row in new.items() if target_id not in old],
        'removed': [entry(row) for target_id, row in old.items() if target_id not in new],
        'role_changed': [entry(row, old_role=before.role) for before, row in kept if before.role != row.role],
        'primary_contact_changed': [
            entry(row)
            for before, row in kept
            if getattr(before, 'primary_contact', None) != getattr(row, 'primary_contact', None)
        ],
    }


def _renormalize_pks_for_unique_constraint(
    db_items: list,
    target_items: list,
    get_pk_db: Callable[[Any], int | None],
    get_wrapped_id_db: Callable[[Any], int | None],
    get_pk_target: Callable[[Any], int | None],
    set_pk_target: Callable[[Any, int | None], None],
    get_wrapped_id_target: Callable[[Any], int | None],
) -> None:
    """
    Renormalize PKs to prevent unique constraint violations during swaps.

    When items with a unique constraint on (parent, wrapped_foreign_key) are being
    swapped, this function renormalizes PKs so each item updates the DB record that
    currently has the same wrapped_foreign_key value.

    This is used for ActionContactPerson and ActionResponsibleParty objects (wrappers)
    that wrap inside them Persons and Organizations.

    Args:
        db_items: Current database state (models or dicts)
        target_items: Desired state to save (models or dicts) - MODIFIED IN PLACE
        get_pk_db: Function to extract PK from a db_item
        get_wrapped_id_db: Function to extract wrapped FK ID from a db_item
        get_pk_target: Function to extract PK from a target_item
        set_pk_target: Function to set PK on a target_item
        get_wrapped_id_target: Function to extract wrapped FK ID from a target_item

    Example:
        DB:     pk=1: org_a, PRIMARY    pk=2: org_b, COLLABORATOR
        Target: pk=1: org_b, PRIMARY    pk=2: org_a, COLLABORATOR
        After:  pk=2: org_b, PRIMARY    pk=1: org_a, COLLABORATOR  (PKs swapped)

    """
    if not target_items:
        return

    # If the target itself contains duplicate wrapped IDs the caller already violates the
    # unique constraint; bail out so the IntegrityError surfaces instead of silently
    # collapsing both entries onto the same DB pk during renormalization.
    target_wrapped_ids = [get_wrapped_id_target(item) for item in target_items]
    if len(set(target_wrapped_ids)) != len(target_wrapped_ids):
        return

    # Build mapping: wrapped_id -> current DB pk
    wrapped_to_pk_db = {get_wrapped_id_db(item): get_pk_db(item) for item in db_items if get_pk_db(item) is not None}

    # Detect if any wrapped ID is moving to a different PK, including from None (new item
    # targeting a wrapped value already in the DB under another PK).
    needs_renormalization = False
    for item in target_items:
        wrapped_id = get_wrapped_id_target(item)
        current_pk_for_wrapped = wrapped_to_pk_db.get(wrapped_id)
        if current_pk_for_wrapped is None:
            continue
        if get_pk_target(item) != current_pk_for_wrapped:
            needs_renormalization = True
            break

    if not needs_renormalization:
        return

    # Renormalize: assign each wrapped ID to its current DB pk
    for item in target_items:
        wrapped_id = get_wrapped_id_target(item)
        if wrapped_id is None:
            continue
        current_pk = wrapped_to_pk_db.get(wrapped_id)
        if current_pk is not None:
            set_pk_target(item, current_pk)
        else:
            # New item being added, set pk=None for INSERT
            set_pk_target(item, None)


@reversion.register(follow=ACTION_FIELDS_TO_ADD_TO_REVERSION)
class Action(
    RichTextEditorCompatibleMixin,
    PlanRelatedOrderedModel,
    WorkflowMixin,
    DraftStateMixin,
    LockableMixin,
    RevisionMixin,
    ModelWithAttributes,
    ClusterableModel,
    RestrictedVisibilityModel,
    PermissionedModel,
    SearchableModel[ActionQuerySet],
):
    """One action/measure tracked in an action plan."""

    uuid = models.UUIDField[str | uuid.UUID, uuid.UUID](default=uuid.uuid4, editable=False, unique=True)
    plan: PK[Plan] = ParentalKey(
        'actions.Plan',
        on_delete=models.CASCADE,
        related_name='actions',
        verbose_name=_('plan'),
    )
    primary_org: FK[Organization | None] = models.ForeignKey(
        'orgs.Organization',
        verbose_name=_('primary organization'),
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
    )
    name = models.CharField(max_length=1000, verbose_name=_('name'))
    official_name = models.TextField(
        null=True,
        blank=True,
        verbose_name=_('official name'),
        help_text=_('The name as approved by an official party'),
    )
    identifier = IdentifierField(
        # Translators: no word for "action" on purpose, as plans use their own word.
        help_text=_('Identifier (e.g. number)'),
    )
    image = models.ForeignKey(
        'images.AplansImage',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
        verbose_name=_('Image'),
    )
    lead_paragraph = models.TextField(blank=True, verbose_name=_('Lead paragraph'))
    description: RichTextField[str | None, str | None] = RichTextField(
        # Translators: no word for "action" on purpose, as plans use their own word.
        null=True,
        blank=True,
        verbose_name=_('description'),
        # Translators: no word for "action" on purpose, as plans use their own word.
        help_text=_('What does this involve in more detail?'),
    )
    impact = models.ForeignKey(
        'ActionImpact',
        blank=True,
        null=True,
        related_name='actions',
        on_delete=models.SET_NULL,
        verbose_name=_('impact'),
        # Translators: no word for "action" on purpose, as plans use their own word.
        help_text=_('The expected impact'),
    )
    internal_priority = models.PositiveIntegerField(
        blank=True,
        null=True,
        verbose_name=_('internal priority'),
    )
    internal_admin_notes = models.TextField(
        blank=True,
        null=True,
        verbose_name=_('internal notes for plan administrators'),
    )
    internal_notes = models.TextField(
        blank=True,
        null=True,
        verbose_name=_('internal notes'),
    )
    status: FK[ActionStatus | None] = models.ForeignKey(
        'ActionStatus',
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        verbose_name=_('status'),
    )
    status_id: int | None
    implementation_phase = models.ForeignKey(
        'ActionImplementationPhase',
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        verbose_name=_('implementation phase'),
    )
    implementation_phase_id: int | None
    manual_status = models.BooleanField(
        default=False,
        # Translators: no word for "action" on purpose, as plans use their own word.
        verbose_name=_('override status manually'),
        # Translators: no word for "action" on purpose, as plans use their own word.
        help_text=_('Set if you want to prevent the status from being determined automatically'),
    )
    manual_status_reason = models.TextField(
        blank=True,
        null=True,
        verbose_name=_('specifier for status'),
        # Translators: no word for "action" on purpose, as plans use their own word.
        help_text=_('Describe the reason for the current status'),
    )

    merged_with: FK[Action | None] = models.ForeignKey(
        'self',
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        # Translators: no word for "action" on purpose, as plans use their own word.
        verbose_name=_('merged into'),
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        help_text=admin_term_gettext_lazy('Set if this item has been merged into another item'),
        related_name='merged_actions',
    )
    completion = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name=_('completion'),
        editable=False,
        # Translators: no word for "action" on purpose, as plans use their own word.
        help_text=_('Completion percentage'),
    )
    schedule = models.ManyToManyField(
        'actions.ActionSchedule',
        blank=True,
        verbose_name=_('schedule'),
        through='actions.ActionScheduleThrough',
    )
    schedule_continuous = models.BooleanField(
        default=False,
        # Translators: no word for "action" on purpose, as plans use their own word.
        verbose_name=_('continuous'),
        # Translators: no word for "action" on purpose, as plans use their own word.
        help_text=_('Set if there is no start or end date'),
    )
    decision_level = models.ForeignKey(
        'ActionDecisionLevel',
        blank=True,
        null=True,
        related_name='actions',
        on_delete=models.SET_NULL,
        verbose_name=_('decision-making level'),
    )
    categories: ParentalManyToManyField[Category, Category] = ParentalManyToManyField(
        'actions.Category',
        blank=True,
        verbose_name=_('categories'),
        related_name='actions',
        through='actions.ActionCategoryThrough',
    )
    indicators: M2M[Indicator, ActionIndicator] = models.ManyToManyField(
        'indicators.Indicator',
        blank=True,
        verbose_name=_('indicators'),
        through='indicators.ActionIndicator',
        related_name='actions',
    )
    related_actions: ParentalManyToManyField[Self, Self] = ParentalManyToManyField(
        'self',
        blank=True,
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name=admin_term_gettext_lazy('related [[T:pl]]'),
        through='actions.RelatedActionsThrough',
    )

    responsible_organizations = models.ManyToManyField[Organization, 'ActionResponsibleParty'](
        Organization,
        through='actions.ActionResponsibleParty',
        blank=True,
        related_name='responsible_for_actions',
        verbose_name=_('responsible organizations'),
    )

    contact_persons_unordered = models.ManyToManyField['Person', 'ActionContactPerson'](
        'people.Person',
        through='actions.ActionContactPerson',
        blank=True,
        related_name='contact_for_actions',
        verbose_name=_('contact persons'),
    )

    monitoring_quality_points: M2M[MonitoringQualityPoint, Any] = models.ManyToManyField(
        'actions.MonitoringQualityPoint',
        blank=True,
        related_name='actions',
        editable=False,
        through='actions.ActionMonitoringQualityPointsThrough',
    )

    updated_at = models.DateTimeField(
        editable=False,
        verbose_name=_('updated at'),
        default=timezone.now,
    )
    version = models.PositiveBigIntegerField(
        editable=False,
        default=0,
        verbose_name=_('version'),
        help_text=_(
            'Monotonic counter used as an optimistic-concurrency token for bulk edits. '
            'Bumped on every conflict-checked write; not meant for display.'
        ),
    )
    start_date = models.DateField(
        verbose_name=_('start date'),
        # Translators: no word for "action" on purpose, as plans use their own word.
        help_text=_('The date when implementation starts'),
        blank=True,
        null=True,
    )
    end_date = models.DateField(
        verbose_name=_('end date'),
        # Translators: no word for "action" on purpose, as plans use their own word.
        help_text=_('The date when implementation ends'),
        blank=True,
        null=True,
    )
    date_format = DateFormatField[str | None](
        verbose_name=_('Date format'),
        help_text=admin_term_gettext_lazy(
            # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
            'Format of the start and end dates shown in the public UI. '
            'A common default can be set on the page that lists the [[T:pl]].',
        ),
        blank=True,
        null=True,
        default=None,
    )
    superseded_by: FK[Action | None] = models.ForeignKey(
        'self',
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name=admin_term_pgettext_lazy('action', 'superseded by'),
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        related_name='superseded_actions',
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        help_text=admin_term_gettext_lazy('Set if another item has replaced this item'),
    )
    copy_of: FK[Action | None] = models.ForeignKey(
        'self',
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name=admin_term_pgettext_lazy('action', 'copy of'),
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        related_name='copies',
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        help_text=admin_term_gettext_lazy('Set if this item has been created by copying another item'),
    )
    dependency_role: FK[ActionDependencyRole | None] = models.ForeignKey(
        'actions.ActionDependencyRole',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='actions',
        verbose_name=_('Role in dependencies'),
        # Translators: no word for "action" on purpose, as plans use their own word.
        help_text=_('Set if the role is the same in all dependency relationships'),
    )
    sent_notifications = GenericRelation('notifications.SentNotification', related_query_name='action')

    i18n = TranslationField(
        fields=('name', 'official_name', 'description', 'manual_status_reason', 'lead_paragraph'),
        default_language_field='plan__primary_language_lowercase',
    )
    name_i18n: str
    official_name_i18n: str | None
    description_i18n: str | None
    manual_status_reason_i18n: str | None
    lead_paragraph_i18n: str | None
    primary_org_id: int | None

    # Add reverse GenericRelation to add the ability to prefetch the related workflowstates
    # to optimize the performance of querying actions in GQL.
    # See ActionNode.resolve_workflow_status and its prefetch_related hint
    _workflow_states = GenericRelation(
        'wagtailcore.WorkflowState',
        content_type_field='base_content_type',
        object_id_field='object_id',
        related_query_name='action',
        for_concrete_model=False,
    )

    LIVE_RELATIONS: ClassVar[dict[str, str]] = {'contact_persons': 'person'}

    def _uses_live_relations(self) -> bool:
        return self.pk is not None and self.plan.features.enable_moderation_workflow

    def _write_live_relations(self, user: User | None) -> bool:
        written = False
        for relation_name, target_field in self.LIVE_RELATIONS.items():
            manager = getattr(self, relation_name)
            live_rows = list(manager.get_live_queryset())
            new_rows = list(manager.all())
            if _relation_state(live_rows) == _relation_state(new_rows):
                continue
            _renormalize_row_pks(live_rows, new_rows, target_field)
            manager.commit()
            written = True
            data = _relation_change_data(live_rows, new_rows, target_field)
            if any(data.values()):
                log(self, f'action.{relation_name}.change', user=user, data=data)
        return written

    @classmethod
    def use_live_relations(cls, actions: Sequence[Action]) -> None:
        """Replace the rows of the live relations of actions built from revisions with the live rows."""
        for relation_name, target_field in cls.LIVE_RELATIONS.items():
            rows_by_action: dict[int, list[models.Model]] = defaultdict(list)
            manager = getattr(cls, relation_name).rel.related_model.objects
            for row in manager.filter(action__in=[action.pk for action in actions]).select_related(target_field):
                rows_by_action[row.action_id].append(row)
            for action in actions:
                setattr(action, relation_name, rows_by_action[action.pk])

    def with_content_json(self, content):
        obj = super().with_content_json(content)
        if self._uses_live_relations():
            for relation_name in self.LIVE_RELATIONS:
                live_rows = getattr(self, relation_name).get_live_queryset()
                setattr(obj, relation_name, [copy.copy(row) for row in live_rows])
        return obj

    @transaction.atomic
    def save_revision(
        self,
        user=None,
        approved_go_live_at=None,
        changed=True,
        log_action=False,
        previous_revision=None,
        clean=True,
        overwrite_revision=None,
    ):
        # This method has been overridden temporarily to manually publish the action that was just saved
        # *when moderation is not in use*. We want to save revisions so they are associated with an audit
        # log entry.
        #
        # The reason for publishing the revision is that otherwise, when RevisionMixin.save_revision is called
        # for a newly created action, it results in newly created actions to have has_unpublished_changes == True and for the
        # state of the action to not be "live" and fully published.
        #
        # Sometimes, this can result in the action edit form not showing the actual saved action data but the data of a "draft"
        # revision (which itself cannot be edited in a plan with workflows disabled currently).
        #
        # In the future we will probably want to explicitly enable drafting vs publishing for all plans.
        live = None
        if self._uses_live_relations():
            live = self._live_if_no_draft()
            if not self._write_live_relations(user):
                live = None
        new_revision = super().save_revision(  # type: ignore[call-arg]
            user=user,
            approved_go_live_at=approved_go_live_at,
            changed=changed,
            log_action=log_action,
            previous_revision=previous_revision,
            clean=clean,
            overwrite_revision=overwrite_revision,
        )
        if not self.plan.features.enable_moderation_workflow:
            new_revision.publish(user=user, skip_permission_checks=True, log_action=False)
        elif live is not None and self._only_live_relations_differ(live, new_revision.content):
            # The changes are already live, so the revision is the live one and leaves no draft
            self.live_revision = new_revision
            self.has_unpublished_changes = False
            type(self).objects.filter(pk=self.pk).update(live_revision=new_revision, has_unpublished_changes=False)
        return new_revision

    def _live_if_no_draft(self) -> Action | None:
        live = type(self).objects.get(pk=self.pk)
        if not live.live or live.has_unpublished_changes:
            return None
        return live

    def _only_live_relations_differ(self, live: Action, new: dict[str, Any]) -> bool:
        # Compare with the live action itself, as its live revision misses changes saved without a revision
        old = live.serializable_data()
        ignored = set(self.LIVE_RELATIONS) | REVISION_METADATA_FIELDS | {'attributes'}
        keys = (old.keys() | new.keys()) - ignored
        if any(_comparable(key, old.get(key)) != _comparable(key, new.get(key)) for key in keys):
            return False
        draft_attributes = DraftAttributes.from_revision_content(new.get('attributes') or {})
        for attribute_type in self.get_attribute_types_for_plan(self.plan):
            value = attribute_type.get_draft_value(draft_attributes)
            if value is not None and not _matches_attribute(value, attribute_type.get_attributes(live).first()):
                return False
        return True

    def commit_attributes(self, attributes: dict[str, Any], user: UserOrAnon | None) -> None:
        """
        Persist unpublished serialized draft contents to Attribute models.

        Called when when publishing an action from a draft.
        """
        from actions.attributes import DraftAttributes

        draft_attributes = DraftAttributes.from_revision_content(attributes)
        if user is None:
            attribute_types = self.__class__.get_attribute_types_for_plan(self.plan)
        else:
            attribute_types = self.get_editable_attribute_types(user)
        for attribute_type in attribute_types:
            try:
                attribute_value = draft_attributes.get_value_for_attribute_type(attribute_type)
            except KeyError:
                pass
            else:
                attribute_type.commit_attribute(self, attribute_value)

    def _renormalize_revision_items(
        self,
        revision: Revision[Self],
        content_key: Literal['responsible_parties', 'contact_persons'],
        wrapped_attr: Literal['organization', 'person'],
    ) -> None:
        """
        Renormalize PKs in revision content to avoid unique constraint violations.

        Args:
            revision: The revision being published
            content_key: Key in revision.content ('responsible_parties' or 'contact_persons')
            wrapped_attr: FK field name ('organization' or 'person')

        """
        # Get items from revision content
        revision_items = revision.content.get(content_key, [])
        if not revision_items:
            return

        # Get current DB state
        db_items: Iterable[ActionResponsibleParty | ActionContactPerson]
        if content_key == 'responsible_parties':
            db_items = list(ActionResponsibleParty.objects.filter(action=self))
        else:
            assert content_key == 'contact_persons'
            db_items = list(ActionContactPerson.objects.filter(action=self))

        # Define accessors for model instances (used for db_items)
        def get_pk_model(item) -> int | None:
            return item.pk

        def get_wrapped_id_model(item) -> int | None:
            return getattr(item, f'{wrapped_attr}_id')

        # Define accessors for dicts (used for target_items)
        def get_pk_dict(item: dict) -> int | None:
            return item.get('pk')

        def set_pk_dict(item: dict, pk: int | None) -> None:
            item['pk'] = pk

        def get_wrapped_id_dict(item: dict) -> int | None:
            return item.get(wrapped_attr)

        # Call generic renormalization
        _renormalize_pks_for_unique_constraint(
            db_items=db_items,
            target_items=revision_items,
            get_pk_db=get_pk_model,
            get_wrapped_id_db=get_wrapped_id_model,
            get_pk_target=get_pk_dict,
            set_pk_target=set_pk_dict,
            get_wrapped_id_target=get_wrapped_id_dict,
        )

    def _renormalize_task_revision_items(self, revision: Revision[Self]) -> None:
        """
        Renormalize the PKs of the task-level assignment rows in revision content.

        The same swap problem as `_renormalize_revision_items()`, one level down: these rows live under
        `content['tasks'][i]`, have their own `(task, assignee)` unique constraints, and are saved one by
        one when the cluster is committed, so a draft that swaps two assignees would hit the constraint
        halfway through.
        """
        for task_dict in revision.content.get('tasks', []):
            task_pk = task_dict.get('pk')
            if task_pk is None:
                # A task that does not exist yet has no rows to collide with.
                continue
            for content_key, wrapped_attr, model in (
                ('responsible_parties', 'organization', ActionTaskResponsibleParty),
                ('contact_persons', 'person', ActionTaskContactPerson),
            ):
                target_items = task_dict.get(content_key, [])
                if not target_items:
                    continue

                def get_wrapped_id_db(item: Any, attr: str = wrapped_attr) -> int | None:
                    return getattr(item, f'{attr}_id')

                def get_wrapped_id_target(item: dict, attr: str = wrapped_attr) -> int | None:
                    return item.get(attr)

                _renormalize_pks_for_unique_constraint(
                    db_items=list(model.objects.filter(task_id=task_pk)),
                    target_items=target_items,
                    get_pk_db=lambda item: item.pk,
                    get_wrapped_id_db=get_wrapped_id_db,
                    get_pk_target=lambda item: item.get('pk'),
                    set_pk_target=lambda item, pk: item.__setitem__('pk', pk),
                    get_wrapped_id_target=get_wrapped_id_target,
                )

    def publish(self, revision: Revision[Self], user: User | None = None, **kwargs) -> None:  # type: ignore[override]
        attributes = revision.content.pop('attributes')
        self.refresh_from_db(fields=['order'])
        revision.content['order'] = self.order
        self._renormalize_revision_items(revision, 'responsible_parties', 'organization')
        self._renormalize_revision_items(revision, 'contact_persons', 'person')
        self._renormalize_task_revision_items(revision)
        super().publish(revision, user=user, **kwargs)
        self.commit_attributes(attributes, user)

    def serializable_data(self, *args, **kwargs):
        # Do not serialize translated virtual fields
        i18n_field = get_i18n_field(self)
        assert i18n_field
        for field in i18n_field.get_translated_fields():
            assert field.serialize is True
            field.serialize = False
        try:
            result = super().serializable_data(*args, **kwargs)
            if self.draft_attributes is None:
                # This is a newly created action
                attributes = {}
            else:
                attributes = self.draft_attributes.get_serialized_data()
            result['attributes'] = attributes
            return result
        finally:
            for field in i18n_field.get_translated_fields():
                field.serialize = True

    # In the GQL API, used to expose the metadata
    # about what kind of revision this action data actually came from
    _actual_workflow_state: WorkflowStateEnum | None
    id: int

    objects: ClassVar[ActionManager] = ActionManager()

    search_fields = [
        TranslatedSearchField('name', boost=10),
        TranslatedAutocompleteField('name'),
        ActionIdentifierSearchField('identifier', boost=10),
        ActionIdentifierAutocompleteField('identifier'),
        TranslatedSearchField('official_name', boost=8),
        TranslatedAutocompleteField('official_name'),
        TranslatedSearchField('description'),
        index.RelatedFields(
            'tasks',
            [
                TranslatedSearchField('name'),
                TranslatedSearchField('details'),
            ],
        ),
        index.FilterField('plan'),
        index.FilterField('visibility'),
    ]
    search_auto_update = True

    # Used by GraphQL + REST API code
    public_fields: ClassVar[list[str]] = [
        'id',
        'uuid',
        'plan',
        'name',
        'official_name',
        'identifier',
        'lead_paragraph',
        'description',
        'status',
        'completion',
        'schedule',
        'schedule_continuous',
        'decision_level',
        'responsible_parties',
        'categories',
        'indicators',
        'contact_persons',
        'updated_at',
        'start_date',
        'end_date',
        'date_format',
        'tasks',
        'related_actions',
        'related_indicators',
        'impact',
        'status_updates',
        'merged_with',
        'merged_actions',
        'impact_groups',
        'monitoring_quality_points',
        'implementation_phase',
        'manual_status_reason',
        'links',
        'primary_org',
        'order',
        'superseded_by',
        'superseded_actions',
        'copy_of',
        'copies',
        'dependent_relationships',
        'dependency_role',
        'visibility',
        'pledges',
    ]

    # type annotations for related objects
    contact_persons: RevMany[ActionContactPerson]
    dependent_relationships: RevMany[ActionDependencyRelationship]
    merged_actions: RevMany[Action]
    merged_with_id: int | None
    plan_id: int
    preceding_relationships: RevMany[ActionDependencyRelationship]
    related_indicators: RevManyQS[ActionIndicator, ActionIndicatorQuerySet]
    superseded_actions: RevMany[Action]
    copies: RevMany[Action]
    tasks: RevMany[ActionTask]
    responsible_parties: RevMany[ActionResponsibleParty]
    pledges: RevMany[Pledge]

    class Meta:
        verbose_name = admin_term_pgettext_lazy('Action model', '[[T]]', capitalize=False)
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name_plural = admin_term_pgettext_lazy('Action model', '[[T:pl]]', capitalize=False)
        ordering = ('plan', 'order')
        indexes = [
            models.Index(fields=['plan', 'order']),
        ]
        unique_together = (('plan', 'identifier'),)
        # Permission names are stored in English when the permission is created, so they cannot show a plan's term
        permissions = (('admin_action', _('Can administrate all actions')),)  # type: ignore[assignment]

    VIEWSET_CLASS = 'actions.action_admin.ActionViewSet'  # for AdminButtonsMixin

    @classmethod
    def permission_policy(cls) -> ActionPermissionPolicy:
        return ActionPermissionPolicy(cls)

    def __str__(self):
        s = ''
        if self.plan is not None and hasattr(self.plan, 'features') and self.plan.features.has_action_identifiers:
            s += '%s. ' % self.identifier
        s += self.name_i18n
        return s

    def __rich_repr__(self):
        yield 'id', self.id
        yield 'plan', self.plan
        if self.plan.features.has_action_identifiers:
            yield 'identifier', self.identifier
        yield 'name', self.name

    def clean(self):
        super().clean()
        if self.merged_with is not None:
            other = self.merged_with
            if other.merged_with == self:
                raise ValidationError({
                    # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
                    'merged_with': term_gettext('Another item has already been merged into this item.', self.plan)
                })
        # FIXME: Make sure FKs and M2Ms point to objects that are within the
        # same action plan.

    def save(self, *args, **kwargs):
        bumped_version = False
        if self.pk is None:
            qs = self.plan.actions.values('order').order_by()
            max_order = qs.aggregate(Max('order'))['order__max']
            if max_order is None:
                self.order = 0
            else:
                self.order = max_order + 1
        else:
            # Bump the optimistic-concurrency token on every update so edits from
            # every path (the Wagtail admin form, GraphQL mutations,
            # status/completion recalculations and the bulk grid save) advance it
            # and are therefore detectable by a concurrent grid save. Bump it with
            # an atomic `F('version') + 1` rather than `self.version + 1`: the
            # in-memory value may be stale (another request could have committed
            # since this instance was loaded — the bulk path in particular re-reads
            # its target rows into fresh instances), and two writers doing
            # `self.version + 1` from the same load-time value would both land on
            # the same token, letting a grid client miss the second edit. `F()`
            # increments the *current* DB value under a row lock, so concurrent
            # writers always get distinct tokens. The bulk path additionally locks
            # and version-checks each target row up front to reject stale writes
            # with a 409 before this bump runs
            # (see `ActionSerializer._lock_and_check_versions`).
            self.version = F('version') + 1
            bumped_version = True
            # `updated_at` is a server-stamped "last modified" timestamp; bump it
            # here too so every update path refreshes it (there is no `auto_now`).
            self.updated_at = timezone.now()
            update_fields = kwargs.get('update_fields')
            if update_fields is not None:
                # Persist the bumps even for targeted `update_fields` saves.
                kwargs['update_fields'] = {*update_fields, 'version', 'updated_at'}
        # Invalidate the plan's action cache because, e.g., we might have changed the order
        with contextlib.suppress(AttributeError):
            del self.plan.cached_actions
        result = super().save(*args, **kwargs)
        if bumped_version:
            # `self.version` currently holds the unresolved `F()` expression; reload
            # the concrete integer so callers (and any serialized response) don't
            # see the expression object.
            self.refresh_from_db(fields=['version'])
        return result

    def is_merged(self):
        return self.merged_with_id is not None

    def is_active(self):
        return not self.is_merged() and (self.status is None or not self.status.is_completed)

    def get_next_action(self, user: User | None):
        return (
            Action.objects
            .get_queryset()
            .visible_for_user(user)
            .filter(plan=self.plan_id, order__gt=self.order)
            .unmerged()
            .first()
        )

    def get_previous_action(self, user: User | None) -> Action | None:
        return (
            Action.objects
            .get_queryset()
            .visible_for_user(user)
            .filter(plan=self.plan_id, order__lt=self.order)
            .unmerged()
            .order_by('-order')
            .first()
        )

    def get_visible_related_indicators(self, user: User | None = None) -> ActionIndicatorQuerySet:
        ind_qs: IndicatorQuerySet = self.indicators.get_queryset()  # pyright: ignore
        indicator_ids = ind_qs.visible_for_user(user).values_list('id', flat=True)
        return self.related_indicators.get_queryset().filter(indicator_id__in=indicator_ids)

    get_visibility_display: GetDisplayMethod

    @property
    def visibility_display(self):
        return self.get_visibility_display()

    def _calculate_status_from_indicators(self) -> dict[str, int] | None:  # noqa: C901
        progress_indicators = self.related_indicators.filter(indicates_action_progress=True)
        total_completion = 0.0
        total_indicators = 0
        is_late = False

        for action_ind in progress_indicators:
            ind: Indicator = action_ind.indicator
            try:
                latest_value = ind.values.latest()
            except ind.values.model.DoesNotExist:
                continue

            start_value = ind.values.first()
            assert start_value is not None

            try:
                last_goal = ind.goals.latest()
            except ind.goals.model.DoesNotExist:
                continue

            diff = last_goal.value - start_value.value

            if not diff:
                # Avoid divide by zero
                continue

            completion = (latest_value.value - start_value.value) / diff
            total_completion += completion
            total_indicators += 1

            # Figure out if the action is late or not by comparing
            # the latest measured value to the closest goal
            closest_goal = ind.goals.filter(date__lte=latest_value.date).last()
            if closest_goal is None:
                continue

            # Are we supposed to up or down?
            if diff > 0:
                # Up!
                if closest_goal.value - latest_value.value > 0:
                    is_late = True
            elif closest_goal.value - latest_value.value < 0:
                is_late = True

        if not total_indicators:
            return None

        # Return average completion
        completion = int((total_completion / total_indicators) * 100)
        if completion <= 0:
            return None
        return dict(completion=completion, is_late=is_late)

    def _calculate_completion_from_tasks(self, tasks) -> dict[str, int] | None:
        if not tasks:
            return None
        n_completed = len(list(filter(lambda x: x.completed_at is not None, tasks)))
        return dict(completion=int(n_completed * 100 / len(tasks)))

    def _determine_status(self, tasks, indicator_status, today=None) -> ActionStatus | None:
        if today is None:
            today = self.plan.now_in_local_timezone().date()

        statuses = self.plan.action_statuses.all()
        if not statuses:
            return None

        by_id = {x.identifier: x for x in statuses}
        known_ids = {'not_started', 'on_time', 'late'}
        # If the status set is not something we can handle, bail out.
        if not known_ids.issubset(set(by_id.keys())):
            logger.warning(
                'Unable to determine action statuses for plan %s: right statuses missing' % self.plan.identifier,
            )
            return None

        if indicator_status is not None and indicator_status.get('is_late'):
            return by_id['late']

        def is_late(task) -> bool:
            if task.due_at is None or task.completed_at is not None:
                return False
            return today > task.due_at

        late_tasks = list(filter(is_late, tasks))
        if not late_tasks:
            completed_tasks = list(filter(lambda x: x.completed_at is not None, tasks))
            if not completed_tasks:
                return by_id['not_started']
            return by_id['on_time']

        return by_id['late']

    def recalculate_status(self, force_update=False):
        if self.merged_with is not None or self.manual_status:
            return

        if self.status is not None and self.status.is_completed:
            if self.status.identifier == 'completed' and self.completion != 100:
                self.completion = 100
                self.save(update_fields=['completion'])
            return

        determine_monitoring_quality(self, self.plan.monitoring_quality_points.all())  # pyright: ignore

        indicator_status = self._calculate_status_from_indicators()
        if indicator_status:
            new_completion = indicator_status['completion']
        else:
            new_completion = None

        if self.completion != new_completion or force_update:
            self.completion = new_completion
            self.updated_at = timezone.now()
            self.save(update_fields=['completion', 'updated_at'])

        if self.plan.statuses_updated_manually:
            return

        tasks = self.tasks.exclude(state=ActionTask.CANCELLED).only('due_at', 'completed_at')
        status = self._determine_status(tasks, indicator_status)
        if status is not None and status.id != self.status_id:
            self.status = status
            self.save(update_fields=['status'])

    def handle_admin_save(self, context: dict[str, Any] | None = None):
        self.recalculate_status(force_update=True)

    def set_categories(self, type_: str | CategoryType, categories: list[Category | int], save: bool = True) -> bool:
        """
        Set the action's categories of the given type.

        Return whether they changed. With `save=False`, the change is only committed by a later `save()`, as
        `categories` is a modelcluster relation.
        """
        if isinstance(type_, str):
            type_ = self.plan.category_types.get(identifier=type_)
        all_cats = {x.id: x for x in type_.categories.all()}

        existing_cats = set(self.categories.filter(type=type_))
        new_cats = set()
        for cat in categories:
            if isinstance(cat, int):
                cat = all_cats[cat]  # noqa: PLW2901
            new_cats.add(cat)

        changed = False
        for cat in existing_cats - new_cats:
            self.categories.remove(cat)
            changed = True
        for cat in new_cats - existing_cats:
            self.categories.add(cat)
            changed = True

        if changed and save:
            self.save()
        return changed

    def set_responsible_parties(self, data: list[ResponsiblePartyDict]):
        existing_orgs = {p.organization for p in self.responsible_parties.all()}
        new_orgs = {d['organization'] for d in data}
        ActionResponsibleParty.objects.filter(
            action=self,
            organization__in=(existing_orgs - new_orgs),
        ).delete()
        for d in data:
            ActionResponsibleParty.objects.update_or_create(
                action=self,
                organization=d['organization'],
                defaults={'role': d['role']},
            )

    def set_contact_persons(self, data: list[ContactPersonDict]):
        existing_persons = {p.person for p in self.contact_persons.all()}
        new_persons = {d['person'] for d in data}
        ActionContactPerson.objects.filter(
            action=self,
            person__in=(existing_persons - new_persons),
        ).delete()
        for d in data:
            ActionContactPerson.objects.update_or_create(
                action=self,
                person=d['person'],
                defaults={'role': d['role']},
            )

    def get_admin_edit_url(self) -> str:
        return reverse('wagtailsnippets_actions_action:edit', args=[quote(self.pk)])

    def generate_identifier(self):
        self.identifier = generate_identifier(self.plan.actions.all(), 'a', 'identifier')

    def get_notification_context(self, plan=None, request=None):
        if plan is None:
            plan = self.plan
        change_url = settings.ADMIN_BASE_URL + self.get_admin_edit_url()
        return {
            'id': self.id,
            'identifier': self.identifier,
            'name': self.name,
            'change_url': change_url,
            'updated_at': self.updated_at,
            'view_url': self.get_view_url(plan=plan, request=request),
            'order': self.order,
        }

    @admin.display(boolean=True, description=_('Has contact persons'))
    def has_contact_persons(self):
        return self.contact_persons.exists()

    @admin.display(description=_('Active tasks'))
    def active_task_count(self):
        def task_active(task) -> bool:
            return task.state != ActionTask.CANCELLED and not task.completed_at

        active_tasks = [task for task in self.tasks.all() if task_active(task)]
        return len(active_tasks)

    def get_view_url(
        self,
        plan: Plan | None = None,
        client_url: str | None = None,
        request: WatchRequest | WatchGraphQLContext | None = None,
    ) -> str:
        if plan is None:
            plan = self.plan
        return '%s/actions/%s' % (
            plan.get_view_url(client_url=client_url, active_locale=translation.get_language(), request=request),
            self.identifier,
        )

    def get_editable_attribute_types(
        self,
        user: UserOrAnon,
        only_in_reporting_tab: bool = False,
        unless_in_reporting_tab: bool = False,
    ) -> Sequence[AttributeType[Any]]:
        attribute_types = self.__class__.get_attribute_types_for_plan(
            self.plan,
            only_in_reporting_tab=only_in_reporting_tab,
            unless_in_reporting_tab=unless_in_reporting_tab,
        )
        return [at for at in attribute_types if at.instance.is_instance_editable_by(user, self.plan, self)]

    def get_visible_attribute_types(
        self,
        user: UserOrAnon,
        only_in_reporting_tab: bool = False,
        unless_in_reporting_tab: bool = False,
    ) -> Sequence[AttributeType[Any]]:
        attribute_types = self.__class__.get_attribute_types_for_plan(
            self.plan,
            only_in_reporting_tab=only_in_reporting_tab,
            unless_in_reporting_tab=unless_in_reporting_tab,
        )
        return [at for at in attribute_types if at.instance.is_instance_visible_for(user, self.plan, self)]

    @classmethod
    def get_attribute_types_for_plan(
        cls,
        plan: Plan,
        only_in_reporting_tab: bool = False,
        unless_in_reporting_tab: bool = False,
    ) -> Sequence[AttributeType[Any]]:
        action_ct = ContentType.objects.get_for_model(Action)
        plan_ct = ContentType.objects.get_for_model(plan)
        at_qs: QuerySet[AttributeTypeModel] = AttributeTypeModel.objects.filter(
            object_content_type=action_ct,
            scope_content_type=plan_ct,
            scope_id=plan.id,
        )
        if only_in_reporting_tab:
            at_qs = at_qs.filter(show_in_reporting_tab=True)
        if unless_in_reporting_tab:
            at_qs = at_qs.filter(show_in_reporting_tab=False)
        # Convert to wrapper objects
        return [AttributeType.from_model_instance(at) for at in at_qs]

    type AFP = AttributeFieldPanel[Action]
    type _Panel = Panel[Action]
    type _PanelS = Sequence[_Panel]

    def get_attribute_panels(
        self,
        user: User,
        draft_attributes: DraftAttributes | None = None,
    ) -> tuple[_PanelS, _PanelS, Mapping[str, _PanelS]]:
        # Return a triple `(main_panels, reporting_panels, i18n_panels)`, where `main_panels` is a list of panels to be
        # put on the main tab, `reporting_panels` is a list of panels to be put on the reporting tab, and `i18n_panels`
        # is a dict mapping a non-primary language to a list of panels to be put on the tab for that language.

        main_panels: list[Action._Panel] = []
        reporting_panels: list[Action._Panel] = []
        i18n_panels: dict[str, list[Action._Panel]] = {}
        plan = user.get_active_admin_plan()  # not sure if this is reasonable...
        for panels, kwargs in [
            (main_panels, {'unless_in_reporting_tab': True}),
            (reporting_panels, {'only_in_reporting_tab': True}),
        ]:
            attribute_types = self.get_visible_attribute_types(user, **kwargs)
            act = cast('Action', self)
            for attribute_type in attribute_types:
                main, i18n = attribute_type.get_panels(user, plan, act, draft_attributes=draft_attributes)
                panels.extend(main)
                for lang, lang_panels in i18n.items():
                    i18n_panels.setdefault(lang, []).extend(lang_panels)

        return (main_panels, reporting_panels, i18n_panels)

    def get_siblings(self, force_refresh=False):
        if force_refresh:
            del self.plan.cached_actions
        return self.plan.cached_actions

    def get_prev_sibling(self):
        all_actions = self.plan.cached_actions
        for i, sibling in enumerate(all_actions):
            if sibling.id == self.id:
                if i == 0:
                    return None
                return all_actions[i - 1]
        raise AssertionError()  # should have returned above at some point

    def get_snapshots(self, report=None):
        """Return the snapshots of this action, optionally restricted to those for the given report."""
        from reports.models import ActionSnapshot

        versions: QuerySet[Version] = Version.objects.get_for_object(self)  # pyright: ignore
        qs = ActionSnapshot.objects.filter(action_version__in=versions)
        if report is not None:
            qs = qs.filter(report=report)
        return qs

    def get_latest_snapshot(self, report=None):
        """
        Return the latest snapshot of this action, optionally restricted to those for the given report.

        Raises ActionSnapshot.DoesNotExist if no such snapshot exists.
        """
        return self.get_snapshots(report).latest()

    def is_complete_for_report(self, report):
        from reports.models import ActionSnapshot

        try:
            self.get_latest_snapshot(report)
        except ActionSnapshot.DoesNotExist:
            return False
        return True

    def _check_report_open_for_action(self, report) -> None:
        if report.type.plan_id != self.plan_id:
            # Translators: no word for "action" on purpose, as plans use their own word.
            raise ValueError(_('The report %s does not belong to this plan.') % report)
        if report.is_complete:
            raise ValueError(_('The report %s is already marked as complete.') % report)

    def submitted_at_for_report(self, report) -> datetime | None:
        """Return when the action was last submitted to `report`, or None if it hasn't been."""
        from reports.models import ActionSnapshot

        try:
            snapshot = self.get_latest_snapshot(report)
        except ActionSnapshot.DoesNotExist:
            return None
        return snapshot.action_version.revision.date_created

    def _snapshot_for_report(self, report, user, comment: str) -> None:
        """Save the action's current data, and that of its indicators, as its submission to `report`."""
        from reports.models import ActionSnapshot

        with reversion.create_revision():
            reversion.add_to_revision(self)
            reversion.set_comment(comment)
            reversion.set_user(user)
        ActionSnapshot.for_action(
            report=report,
            action=self,
        ).save()
        report.freeze_indicators_of_action(self)

    def mark_as_complete_for_report(self, report, user):
        self._check_report_open_for_action(report)
        if self.is_complete_for_report(report):
            # Translators: no word for "action" on purpose, as plans use their own word.
            raise ValueError(_('Already submitted to the report %s.') % report)
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        comment = term_gettext("Submitted [[T]] '%(action)s' to report '%(report)s'", self.plan) % {
            'action': self,
            'report': report,
        }
        self._snapshot_for_report(report, user, comment)

    def resubmit_for_report(self, report, user):
        """Replace the action's submission to `report` with its current data."""
        self._check_report_open_for_action(report)
        if not self.is_complete_for_report(report):
            # Translators: no word for "action" on purpose, as plans use their own word.
            raise ValueError(_('Not yet submitted to the report %s.') % report)
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        comment = term_gettext("Resubmitted [[T]] '%(action)s' to report '%(report)s'", self.plan) % {
            'action': self,
            'report': report,
        }
        with transaction.atomic():
            self.get_snapshots(report).delete()
            report.unfreeze_indicators_of_action(self)
            self._snapshot_for_report(report, user, comment)

    def undo_marking_as_complete_for_report(self, report, user):
        from reports.models import ActionSnapshot

        self._check_report_open_for_action(report)
        snapshots = ActionSnapshot.objects.filter(
            report=report,
            action_version__in=Version.objects.get_for_object(self),  # pyright: ignore
        )
        num_snapshots = snapshots.count()
        if num_snapshots != 1:
            # Translators: no word for "action" on purpose, as plans use their own word.
            raise ValueError(_('Cannot undo the submission as there are %s snapshots for the report') % num_snapshots)
        with reversion.create_revision():
            reversion.add_to_revision(self)
            reversion.set_comment(
                # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
                term_gettext("[[T]] '%(action)s': undid submission to report '%(report)s'", self.plan)
                % {'action': self, 'report': report}
            )
            reversion.set_user(user)
        snapshots.delete()
        report.unfreeze_indicators_of_action(self)

    def get_status_summary(
        self,
        cache: WatchObjectCache | None = None,
    ) -> ConstantMetadata[ActionStatusSummaryIdentifier, SummaryContext]:
        return ActionStatusSummaryIdentifier.for_action(self).get_data({'plan_id': self.plan_id, 'cache': cache})

    def get_timeliness(self, cache: WatchObjectCache | None = None):
        return ActionTimelinessIdentifier.for_action(self).get_data({'plan': self.plan, 'cache': cache})

    def get_color(self, cache: WatchObjectCache | None = None):
        if self.status and self.status.color:
            return self.status.color
        if self.implementation_phase and self.implementation_phase.color:
            return self.implementation_phase.color
        # No plan context needed just to get the color
        summary = ActionStatusSummaryIdentifier.for_action(self)
        return summary.value.color

    def get_redacted_contact_persons(
        self,
        user: UserOrAnon,
        show_all_contact_persons: bool,  # TODO: clarify what this means
        cache: PlanSpecificCache | None = None,
    ):
        """Get contact persons but redact data that should not be revealed according to plan features."""

        auth_user = user_or_none(user)
        if cache is not None:
            plan = cache.plan
        else:
            plan = self.plan
        if plan.features.contact_persons_public_data == PlanFeatures.ContactPersonsPublicData.NONE and not (
            show_all_contact_persons and auth_user and auth_user.can_access_admin(plan)
        ):
            return self.contact_persons.none()

        visible_contact_persons = []
        for acp in self.contact_persons.all():
            if cache is None:
                person = acp.person
            else:
                person = cache.get_person(acp.person_id) or acp.person
            if not person.visible_for_user(user=user, plan=plan):
                continue
            visible_contact_persons.append(acp)
        if plan.features.contact_persons_hide_moderators and (
            not show_all_contact_persons or not auth_user or not auth_user.can_access_admin(plan)
        ):
            visible_contact_persons = [acp for acp in visible_contact_persons if not acp.is_moderator()]

        if plan.features.contact_persons_public_data in (
            PlanFeatures.ContactPersonsPublicData.ALL,
            PlanFeatures.ContactPersonsPublicData.ALL_FOR_AUTHENTICATED,
        ) or (show_all_contact_persons and auth_user and auth_user.can_access_admin(plan)):
            return visible_contact_persons

        # Need to redact due to setting of self.plan.features.contact_persons_public_data
        for cp in visible_contact_persons:
            cp.person = cp.person.get_redacted_copy(plan)
        return visible_contact_persons

    def get_public_change_log_message(self) -> BaseChangeLogMessage | None:
        if not self.live_revision:
            return None
        # When publishing, Wagtail creates a new revision, but the previous revision's id
        # is stored in the live revision. Currently the change history message is always
        # connected to that previous version, pre-publishing
        target_revision = self.live_revision.content['latest_revision']
        if target_revision is None and self.get_workflow() is None:
            # For newly created actions there only exists one revision, the live one
            target_revision = self.live_revision
        if target_revision is None:
            return None
        try:
            return ActionChangeLogMessage.objects.get(action=self, revision=target_revision)
        except ActionChangeLogMessage.DoesNotExist:
            return None

    def get_workflow(self) -> Workflow | None:
        return self.plan.features.moderation_workflow

    def get_workflow_progress(self) -> tuple[int, int]:
        """
        Return a tuple of integers (i, max_i) showing how far in moderation the action is.

        In the sequence of all the moderation tasks, the first integer shows in which
        task of the sequence the latest revision of this action is. The second integer
        shows the maximum possible value for the first integer in this plan.

        A workflow with n amount of tasks can be used for moderating
        action revisions in a plan. (Currently only n=1 and n=2 are actually
        in use.). The tasks of the workflow form a sequence and the action revision
        must go through each task in the sequence to be finally
        published (after the last task has been completed, ie. approved).
        Initially, before being submitted and hence before having reached
        the first task in the sequence, the action revision is just a draft revision
        without a corresponding task.

        The integer i in the returned tuple indicates how far the current latest action
        revision has progressed in the sequence of moderation tasks in use in this plan.
        If i==n+1, this indicates the revision is in the final stage in the workflow task
        sequence, in other words it is a published action.

        For a moderation workflow with n tasks, the integer i is interpreted like this:

        0         Initial state; a draft revision has been saved
                  but not submitted to moderation.

        1         The revision has been sent to the first moderation task.

        i, where i <= n
                  The revision has progressed to the i'th moderation task,
                  with approvals from all the previous tasks.

        n+1       The public live version of the action
                  is the latest revision available for the action,
                  ie. the action revision has received an approval
                  in all the tasks of the moderation workflow.

        The maximum possible value for i is n+1 and is always returned
        as the second element of the tuple, max_i.

        Notice that an action can also be sent backwards in the sequence
        if a moderator requests changes to the revision, rejecting the
        revision while in a task t. When this happens, the first integer
        of the tuple is decremented by 1 compared to when the revision was
        in moderation in that specific task t, before the rejection.
        """
        workflow = self.get_workflow()
        assert workflow is not None
        workflow_tasks = [t.specific for t in workflow.tasks.all()]
        min_progress = 0
        max_progress = len(workflow_tasks) + 1
        if not self.has_unpublished_changes:
            return (max_progress, max_progress)
        workflow_state = self.current_workflow_state
        if workflow_state is None:
            return (min_progress, max_progress)
        task_state = workflow_state.current_task_state
        assert task_state is not None
        task = task_state.task.specific
        task_index = workflow_tasks.index(task)
        if task_state.status in [TaskState.STATUS_REJECTED, TaskState.STATUS_CANCELLED]:
            # After rejection or cancellation, we consider the workflow state
            # to be in the previous state compared to the the task itself
            # (ie. in the same state as if it had not been submitted yet to that task)
            task_index -= 1
        return (task_index + 1, max_progress)

    def get_dependency_relationships(self, user: UserOrAnon | None, plan: Plan | None) -> ActionDependencyRelationshipQuerySet:
        from .action_deps import ActionDependencyRelationship

        return (
            ActionDependencyRelationship.objects.qs
            .all_for_action(self)
            .select_related('preceding', 'dependent')
            .visible_for_user(user, plan)
        )

    def has_contact_person_from_organization(
        self,
        organization: Organization,
        include_suborganizations: bool = True,
    ) -> bool:
        persons = list(self.contact_persons_unordered.all())

        for person in persons:
            if person.organization is None:
                continue
            if include_suborganizations and person.organization.path.startswith(organization.path):
                return True
            if person.organization.id == organization.id:
                return True
        return False

    @classmethod
    def get_indexed_objects(cls) -> ActionQuerySet:
        qs = super().get_indexed_objects()
        qs = qs.annotate(_plan_has_action_identifiers=F('plan__features__has_action_identifiers'))
        qs = qs.select_related('plan')
        return qs


@reversion.register(follow=['action', 'category'])
class ActionCategoryThrough(models.Model):
    action: FK[Action] = models.ForeignKey(Action, on_delete=models.CASCADE, related_name='action_category_through')
    category: FK[Category] = models.ForeignKey('actions.Category', on_delete=models.CASCADE)

    class Meta:
        db_table = 'actions_action_categories'
        unique_together = ['action', 'category']

    def __str__(self):
        return f'{self.action}: {self.category}'


class ActionScheduleThrough(models.Model):
    action = models.ForeignKey(Action, on_delete=models.CASCADE, related_name='action_schedule_through')
    actionschedule = models.ForeignKey('actions.ActionSchedule', on_delete=models.CASCADE)

    class Meta:
        db_table = 'actions_action_schedule'
        unique_together = ['action', 'actionschedule']

    def __str__(self):
        return f'{self.action}: {self.actionschedule}'


class RelatedActionsThrough(models.Model):
    from_action = models.ForeignKey(Action, on_delete=models.CASCADE, related_name='related_actions_through')
    to_action = models.ForeignKey(Action, on_delete=models.CASCADE)

    class Meta:
        db_table = 'actions_action_related_actions'
        unique_together = ['from_action', 'to_action']

    def __str__(self):
        return f'{self.from_action} -> {self.to_action}'


class ActionMonitoringQualityPointsThrough(models.Model):
    action = models.ForeignKey(
        Action,
        on_delete=models.CASCADE,
        related_name='action_monitoring_quality_points_through',
    )
    monitoringqualitypoint = models.ForeignKey('actions.MonitoringQualityPoint', on_delete=models.CASCADE)

    class Meta:
        db_table = 'actions_action_monitoring_quality_points'
        unique_together = ['action', 'monitoringqualitypoint']

    def __str__(self):
        return f'{self.action}: {self.monitoringqualitypoint}'


class ModelWithRole[ModelRole: 'ModelWithRole.Role']:  # pyright: ignore
    role: models.CharField[str | None, str | None]

    class Role(models.TextChoices):
        # If your model allows blank values for the role field, specify it using `__empty__ = _("Text")`, but bear in
        # mind that this won't be included when you iterate over the enum.
        pass

    @classmethod
    def get_roles(cls) -> Sequence[ModelRole | None]:
        roles = cast('list[ModelRole | None]', list(cls.Role))
        if cls.role.field.blank:
            # None is not part of list(cls.Role) even if it's an allowed value in the DB field
            roles.append(None)
        return roles

    @classmethod
    def get_roles_editable_in_action_by(cls, action: Action, person: Person) -> Sequence[ModelRole | None]:
        raise NotImplementedError


@reversion.register()
class ActionResponsibleParty(OrderedModel, ModelWithRole['ActionResponsibleParty.Role']):  # pyright: ignore
    @sb.enum(name='ActionResponsiblePartyRole', description='Role of an organization in implementing an action')
    class Role(ModelWithRole.Role):
        PRIMARY = 'primary', _('Primary responsible party')
        COLLABORATOR = 'collaborator', _('Collaborator')
        __empty__ = _('Unspecified')

    action: PK[Action] = ParentalKey(
        'actions.Action',
        on_delete=models.CASCADE,
        related_name='responsible_parties',
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name=admin_term_pgettext_lazy('Action model', '[[T]]', capitalize=False),
    )
    organization: FK[Organization] = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name='responsible_actions',
        verbose_name=_('organization'),
        # FIXME: The following leads to a weird error in the action edit page, but only if Organization.i18n is there.
        # WTF? Commented out for now.
        # limit_choices_to=Q(dissolution_date=None),
    )
    organization_id: int
    role = models.CharField(max_length=40, choices=Role.choices, blank=True, null=True, verbose_name=_('role'))
    specifier = models.CharField(
        max_length=255,
        blank=True,
        verbose_name=_('specifier'),
        help_text=_('The responsibility domain for the organization'),
    )

    id: int

    public_fields: ClassVar = [
        'id',
        'action',
        'organization',
        'role',
        'specifier',
        'order',
    ]

    class Meta:
        ordering = ['action', 'order']
        indexes = [
            models.Index(fields=['action', 'order']),
        ]
        unique_together = (('action', 'organization'),)
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name = admin_term_gettext_lazy('responsible party ([[T]])')
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name_plural = admin_term_gettext_lazy('responsible parties ([[T]])')

    get_role_display: GetDisplayMethod

    def get_label(self):
        label = ''
        if self.role:
            label += self.get_role_display()
        if self.specifier:
            label += f' ({self.specifier})'
        return label

    def get_value(self):
        return self.organization.name

    def __str__(self):
        return str(self.organization)

    def filter_siblings(self, qs: QuerySet[Self, Self]) -> QuerySet[Self, Self]:
        return qs.filter(action=self.action)

    @classmethod
    def get_roles_editable_in_action_by(cls, action: Action, person: Person) -> Sequence[Role | None]:
        is_contact_person = (
            person is not None
            and action.contact_persons.filter(
                person_id=person.pk,
            ).exists()
        )
        if is_contact_person:
            return [
                ActionResponsibleParty.Role.COLLABORATOR,
                None,  # for responsible parties with unspecified role
            ]
        return []


class ContactPersonDict(TypedDict):
    person: Person
    role: ActionContactPerson.Role


class ActionContactPerson(OrderedModel, ModelWithRole['ActionContactPerson.Role']):  # pyright: ignore
    """A Person acting as a contact for an action."""

    class Role(ModelWithRole.Role):
        EDITOR = 'editor', _('Editor')
        MODERATOR = 'moderator', _('Moderator')

    role: models.CharField[str, str] = models.CharField(
        max_length=40, choices=Role.choices, default='moderator', blank=False, null=False, verbose_name=_('role')
    )

    action = ParentalKey(
        Action,
        on_delete=models.CASCADE,
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name=admin_term_pgettext_lazy('Action model', '[[T]]', capitalize=False),
        related_name='contact_persons',
    )
    action_id: int

    person: models.ForeignKey[Person | Combinable, Person] = models.ForeignKey(
        'people.Person',
        on_delete=models.CASCADE,
        verbose_name=_('person'),
    )
    person_id: int
    primary_contact = models.BooleanField(
        default=False,
        verbose_name=_('primary contact person'),
        # Translators: no word for "action" on purpose, as plans use their own word.
        help_text=_('Is this person the primary contact person?'),
    )

    public_fields: ClassVar = [
        'id',
        'action',
        'person',
        'order',
        'primary_contact',
        'role',
    ]

    get_role_display: GetDisplayMethod

    class Meta:
        ordering = ['action', 'order']
        indexes = [
            models.Index(fields=['action', 'order']),
        ]
        unique_together = (('action', 'person'),)
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name = admin_term_gettext_lazy('contact person ([[T]])')
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name_plural = admin_term_gettext_lazy('contact persons ([[T]])')

    def __str__(self):
        return f'{self.person!s}: {self.action!s}'

    def filter_siblings(self, qs):
        return qs.filter(action=self.action)

    def get_label(self):
        if self.role:
            return self.get_role_display()
        return ''

    def get_value(self):
        return str(self.person)

    def is_moderator(self) -> bool:
        """Return whether the stored role is moderator; see `moderators_q()` for who acts as a moderator."""
        return self.role == self.Role.MODERATOR

    @classmethod
    def moderators_q(cls) -> Q:
        """
        Return a filter for the contact persons who act as moderators.

        In a plan that does not distinguish contact person roles, the stored roles are invisible and have no effect:
        every contact person acts as a moderator, e.g., when approving changes or accessing fields restricted to
        moderators.
        """
        return Q(role=cls.Role.MODERATOR) | Q(action__plan__features__has_action_contact_person_roles=False)

    @classmethod
    def get_roles_editable_in_action_by(cls, action: Action, person: Person) -> Sequence[Role]:
        """
        Return the roles whose contact persons `person` may edit in `action`.

        Plan admins may edit all roles; they are handled by `User.get_editable_contact_person_roles()` before this is
        called. In a plan that does not distinguish contact person roles, nobody else may edit contact persons: the
        stored roles are invisible there and almost always the default "moderator", so letting moderators edit editors
        would let practically every contact person edit the others.
        """
        if not action.plan.features.has_action_contact_person_roles:
            return []
        is_moderator = (
            person is not None
            and action.contact_persons.filter(
                role=cls.Role.MODERATOR,
                person_id=person.pk,
            ).exists()
        )
        if is_moderator:
            return [cls.Role.EDITOR]
        return []


class ActionSchedule(PlanRelatedModelWithRevision):
    """A schedule for an action with begin and end dates."""

    plan: ParentalKey[Plan] = ParentalKey('actions.Plan', on_delete=models.CASCADE, related_name='action_schedules')
    name = models.CharField(max_length=100)
    begins_at = models.DateField()
    ends_at = models.DateField(null=True, blank=True)
    i18n = TranslationField(fields=('name',), default_language_field='plan__primary_language_lowercase')

    id: int

    public_fields: ClassVar = [
        'id',
        'plan',
        'name',
        'begins_at',
        'ends_at',
    ]

    class Meta:
        ordering = ('plan', 'begins_at')
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name = admin_term_gettext_lazy('schedule ([[T:pl]])')
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name_plural = admin_term_gettext_lazy('schedules ([[T:pl]])')

    def __str__(self):
        return self.name


@reversion.register()
class ActionStatus(PlanRelatedModelWithRevision):
    """The current status for the action ("on time", "late", "completed", etc.)."""

    plan = ParentalKey(
        'actions.Plan',
        on_delete=models.CASCADE,
        related_name='action_statuses',
        verbose_name=_('plan'),
    )
    name = models.CharField(max_length=70, verbose_name=_('name'))
    identifier = IdentifierField(max_length=20)
    is_completed = models.BooleanField(default=False, verbose_name=_('is completed'))
    # We deliberately don't use ColorField from wagtail_color_panel here because here we expect color keys from the UI
    # theme's graphColors, such as "red030", instead of hex colors.
    color = models.CharField(max_length=50, verbose_name=_('color'), blank=True, default='')

    i18n = TranslationField(fields=('name',), default_language_field='plan__primary_language_lowercase')

    public_fields: ClassVar = [
        'id',
        'plan',
        'name',
        'identifier',
        'is_completed',
    ]

    id: int
    name_i18n: str

    class Meta:
        unique_together = (('plan', 'identifier'),)
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name = admin_term_gettext_lazy('status ([[T]])')
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name_plural = admin_term_gettext_lazy('statuses ([[T]])')

    def get_color(self, cache: WatchObjectCache | None = None):
        if self.color:
            return self.color
        summary = ActionStatusSummaryIdentifier.for_status(self).get_data({'plan': self.plan, 'cache': cache})
        return summary.color

    def __str__(self):
        return str(self.name)


@reversion.register()
class ActionImplementationPhase(PlanRelatedOrderedModel):
    plan: ParentalKey[Plan] = ParentalKey(
        'actions.Plan',
        on_delete=models.CASCADE,
        related_name='action_implementation_phases',
        verbose_name=_('plan'),
    )
    name = models.CharField(max_length=50, verbose_name=_('name'))
    identifier = IdentifierField(max_length=20)
    # We deliberately don't use ColorField from wagtail_color_panel here because here we expect color keys from the UI
    # theme's graphColors, such as "red030", instead of hex colors.
    color = models.CharField(max_length=50, verbose_name=_('color'), blank=True, default='')

    i18n = TranslationField(fields=('name',), default_language_field='plan__primary_language_lowercase')
    name_i18n: str

    public_fields: ClassVar = [
        'id',
        'plan',
        'order',
        'name',
        'identifier',
        'color',
    ]

    id: int

    class Meta:
        ordering = ('plan', 'order')
        unique_together = (('plan', 'identifier'),)
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name = admin_term_gettext_lazy('implementation phase ([[T]])')
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name_plural = admin_term_gettext_lazy('implementation phases ([[T]])')

    def __str__(self):
        return self.name

    def is_completed(self) -> bool:
        """
        Return True if being in this phase means an action is completed.

        For continuous actions that means that all of the preliminary
        phases have been completed and the action is in continuous operation.
        """
        # FIXME Once all of the plans have been cleaned up to use
        # implementation phases consistently,
        # we should make this more robust instead of relying on the identifier
        return self.identifier == 'completed'


class ActionDecisionLevel(PlanRelatedModelWithRevision):
    plan = models.ForeignKey(
        'actions.Plan',
        on_delete=models.CASCADE,
        related_name='action_decision_levels',
        verbose_name=_('plan'),
    )
    name = models.CharField(max_length=200, verbose_name=_('name'))
    identifier = IdentifierField()

    i18n = TranslationField(fields=('name',), default_language_field='plan__primary_language_lowercase')

    public_fields: ClassVar = [
        'id',
        'plan',
        'name',
        'identifier',
    ]

    class Meta:
        unique_together = (('plan', 'identifier'),)

    def __str__(self):
        return self.name


class ActionTaskQuerySet(MultilingualQuerySet['ActionTask'], PermissionedQuerySet['ActionTask']):  # type: ignore[override]
    def active(self):
        return self.exclude(state__in=(ActionTask.CANCELLED, ActionTask.COMPLETED))


if TYPE_CHECKING:

    class ActionTaskManager(MLModelManager['ActionTask', ActionTaskQuerySet]):
        pass

else:
    ActionTaskManager = MLModelManager.from_queryset(ActionTaskQuerySet)


class ActionRelatedModelTransModelMixin:
    @classmethod
    def from_serializable_data(cls, data: SerializableData, check_fks: bool = True, strict_fks: bool = False) -> Self | None:
        to_delete = set()
        assert hasattr(cls, '_meta')
        meta = cast('Options[Any]', cast('models.Model', cls)._meta)  # pyright: ignore[reportInvalidCast]
        for field_name in list(data.keys()):
            try:
                field = meta.get_field(field_name)
            except FieldDoesNotExist:
                continue
            if isinstance(field, TranslatedVirtualField):
                to_delete.add(field_name)
        for f in to_delete:
            del data[f]
        data.pop('action', None)
        # For a clusterable model (e.g. ActionTask, whose responsible parties and contact persons are
        # cluster children of their own), defer to ClusterableModel so the nested children are restored;
        # `model_from_serializable_data()` alone would silently drop them.
        parent_impl = getattr(super(), 'from_serializable_data', None)
        if parent_impl is not None:
            return parent_impl(data, check_fks=check_fks, strict_fks=strict_fks)
        return model_from_serializable_data(cls, data, check_fks=check_fks, strict_fks=strict_fks)


@reversion.register(follow=['responsible_parties', 'contact_persons'])
class ActionTask(
    RichTextEditorCompatibleMixin,
    ActionRelatedModelTransModelMixin,
    ClusterableModel,
    PlanRelatedModel,
    PermissionedModel,
):
    """
    A task that should be completed during the execution of an action.

    The task will have at least a name and an estimate of the due date.
    """

    NOT_STARTED = 'not_started'
    IN_PROGRESS = 'in_progress'
    CANCELLED = 'cancelled'
    COMPLETED = 'completed'

    STATES = (
        (NOT_STARTED, _('not started')),
        (IN_PROGRESS, _('in progress')),
        (COMPLETED, _('completed')),
        (CANCELLED, _('cancelled')),
    )

    action = ParentalKey(
        Action,
        on_delete=models.CASCADE,
        related_name='tasks',
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name=admin_term_pgettext_lazy('Action model', '[[T]]', capitalize=False),
    )
    name = models.CharField(max_length=500, verbose_name=_('name'))
    state = models.CharField(max_length=20, choices=STATES, default=NOT_STARTED, verbose_name=_('state'))
    details = RichTextField[str | None, str | None](null=True, blank=True, verbose_name=_('details'))
    is_continuous = models.BooleanField(
        default=False,
        # Translators: no word for "action" on purpose, as plans use their own word.
        verbose_name=_('continuous task'),
        help_text=_('Set if the task is ongoing or repeating. Continuous tasks do not need a due date.'),
    )
    due_at = models.DateField(
        null=True,
        blank=True,
        verbose_name=_('due date'),
        help_text=_('The date by which the task should be completed (deadline)'),
    )
    date_format = DateFormatField[str | None](
        verbose_name=_('Due date format'),
        help_text=admin_term_gettext_lazy(
            # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
            'Format of task due dates shown in the public UI. A common default can be set on the page that lists the [[T:pl]].',
        ),
        blank=True,
        null=True,
        default=None,
    )
    completed_at = models.DateField(
        null=True,
        blank=True,
        verbose_name=_('completion date'),
        help_text=_('The date when the task was completed'),
    )

    completed_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        verbose_name=_('completed by'),
        editable=False,
    )
    created_at = models.DateTimeField(auto_now_add=True, editable=False, verbose_name=_('created at'))
    modified_at = models.DateTimeField(auto_now=True, editable=False, verbose_name=_('modified at'))

    sent_notifications = GenericRelation('notifications.SentNotification', related_query_name='action_task')

    i18n = TranslationField(fields=('name', 'details'), default_language_field='action__plan__primary_language_lowercase')
    name_i18n: str
    details_i18n: str | None

    objects = ActionTaskManager()

    @classmethod
    def permission_policy(cls) -> ActionTaskPermissionPolicy:
        return ActionTaskPermissionPolicy(cls)

    public_fields: ClassVar = [
        'id',
        'action',
        'name',
        'state',
        'details',
        'is_continuous',
        'due_at',
        'date_format',
        'completed_at',
        'created_at',
        'modified_at',
        'responsible_parties',
        'contact_persons',
    ]

    class Meta:
        ordering = ('action', '-due_at')
        verbose_name = _('task')
        # Translators: no word for "action" on purpose, as plans use their own word.
        verbose_name_plural = _('tasks')
        constraints = [
            # Ensure a task is completed if and only if it has completed_at
            models.CheckConstraint(
                condition=~Q(state='completed') | Q(completed_at__isnull=False),
                name='%(app_label)s_%(class)s_completed_at_if_completed',
            ),
            models.CheckConstraint(
                condition=Q(completed_at__isnull=True) | Q(state='completed'),
                name='%(app_label)s_%(class)s_completed_if_completed_at',
            ),
            # Only continuous tasks may go without a due date. This is not checked in `clean()`, as that
            # can't tell which of the two fields the form shows; the admin's `ActionTaskForm` does that.
            models.CheckConstraint(
                condition=Q(is_continuous=True) | Q(due_at__isnull=False),
                name='%(app_label)s_%(class)s_due_at_unless_continuous',
                violation_error_message=TASK_DUE_DATE_REQUIRED_MESSAGE,
            ),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        if self.state != ActionTask.COMPLETED and self.completed_at is not None:
            raise ValidationError({'completed_at': _('Non-completed tasks cannot have a completion date')})
        if self.state == ActionTask.COMPLETED and self.completed_at is None:
            raise ValidationError({'completed_at': _('Completed tasks must have a completion date')})
        # That the completion date isn't in the future is checked by the admin form and the REST serializer,
        # see `actions.validation`.

    def get_plans(self) -> list[Plan]:
        return [self.action.plan]

    @classmethod
    def filter_by_plan(cls, plan: Plan, qs: QuerySet[Self, Self]) -> QuerySet[Self, Self]:
        return qs.filter(action__plan=plan)

    def initialize_plan_defaults(self, plan: Plan):
        pass

    def assignments_from_revision(self, relation_name: str) -> list[Any] | None:
        """
        Return the assignments this task carries in memory, or None if it was loaded from the database.

        An action requested at a draft workflow state is rebuilt from its revision, and its tasks carry
        the assignments the draft holds. Those have to win over anything loaded from the database, which
        still holds what was last published.
        """
        cluster = getattr(self, '_cluster_related_objects', None)
        if cluster is None or relation_name not in cluster:
            return None
        return list(getattr(self, relation_name).all())

    def get_redacted_contact_persons(
        self,
        user: UserOrAnon,
        cache: PlanSpecificCache | None = None,
        rows: list[ActionTaskContactPerson] | None = None,
    ):
        """
        Get the task's contact persons, redacted according to the plan's contact-person features.

        Task-level contact persons are ordinary people, so they follow exactly the same privacy rules as
        the action-level ones; see `Action.get_redacted_contact_persons()`.
        """
        plan = cache.plan if cache is not None else self.action.plan
        if plan.features.contact_persons_public_data == PlanFeatures.ContactPersonsPublicData.NONE:
            return []

        # Keep the person that was resolved here: re-reading `atcp.person` below would go back to the
        # database once per assignment, because the relation is not selected with its person.
        # The cache holds the plan's assignments grouped by task, so a list of tasks does not read the
        # relation once per task; see `PlanSpecificCache.populate_task_contact_persons()`.
        if rows is None:
            rows = cache.task_contact_persons.get(self.pk, []) if cache is not None else list(self.contact_persons.all())
        visible: list[tuple[ActionTaskContactPerson, Person]] = []
        for atcp in rows:
            person = (cache.get_person(atcp.person_id) if cache is not None else None) or atcp.person
            if not person.visible_for_user(user=user, plan=plan):
                continue
            visible.append((atcp, person))

        if plan.features.contact_persons_public_data in (
            PlanFeatures.ContactPersonsPublicData.ALL,
            PlanFeatures.ContactPersonsPublicData.ALL_FOR_AUTHENTICATED,
        ):
            return [atcp for atcp, _person in visible]

        for atcp, person in visible:
            atcp.person = person.get_redacted_copy(plan)
        return [atcp for atcp, _person in visible]

    def set_responsible_parties(self, organization_ids: Iterable[int]) -> None:
        """Make the given organizations the task's responsible parties, keeping the rows that stay."""
        self._set_assignments(ActionTaskResponsibleParty, 'responsible_parties', 'organization_id', organization_ids)

    def set_contact_persons(self, person_ids: Iterable[int]) -> None:
        """Make the given persons the task's contact persons, keeping the rows that stay."""
        self._set_assignments(ActionTaskContactPerson, 'contact_persons', 'person_id', person_ids)

    def _set_assignments(
        self,
        model: type[ActionTaskResponsibleParty | ActionTaskContactPerson],
        relation_name: str,
        fk_attname: str,
        target_ids: Iterable[int],
    ) -> None:
        # This goes through the model rather than the relation: the relation is a cluster manager, which
        # would answer from a prefetched or in-memory copy. Rows are deleted one by one so that the
        # `post_delete` receivers drop them from the action's draft, which would otherwise fail to publish.
        wanted = set(target_ids)
        existing = set[int]()
        for row in model.objects.filter(task=self):
            target_id = getattr(row, fk_attname)
            if target_id in wanted:
                existing.add(target_id)
                continue
            row.delete()
        for target_id in wanted - existing:
            model.objects.create(task=self, **{fk_attname: target_id})
        # Whatever was prefetched for this task is stale now.
        getattr(self, '_prefetched_objects_cache', {}).pop(relation_name, None)

    def get_notification_context(self, plan=None):
        if plan is None:
            plan = self.action.plan
        return {
            'action': self.action.get_notification_context(plan),
            'name': self.name,
            'due_at': self.due_at,
            'state': self.state,
        }


@reversion.register()
class ActionTaskResponsibleParty(models.Model):
    """An organization responsible for carrying out an action task."""

    task: PK[ActionTask] = ParentalKey(
        ActionTask,
        on_delete=models.CASCADE,
        related_name='responsible_parties',
        # Translators: no word for "action" on purpose, as plans use their own word.
        verbose_name=_('task'),
    )
    organization: FK[Organization] = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name='responsible_action_tasks',
        verbose_name=_('organization'),
    )
    organization_id: int

    objects: ClassVar[models.Manager[Self]]

    public_fields: ClassVar = [
        'id',
        'task',
        'organization',
    ]

    class Meta:
        unique_together = (('task', 'organization'),)
        # Translators: no word for "action" on purpose, as plans use their own word.
        verbose_name = _('task responsible party')
        # Translators: no word for "action" on purpose, as plans use their own word.
        verbose_name_plural = _('task responsible parties')

    def __str__(self):
        return str(self.organization)

    def get_label(self):
        return ''

    def get_value(self):
        return self.organization.name


@reversion.register()
class ActionTaskContactPerson(models.Model):
    """A person responsible for carrying out an action task."""

    task: PK[ActionTask] = ParentalKey(
        ActionTask,
        on_delete=models.CASCADE,
        related_name='contact_persons',
        # Translators: no word for "action" on purpose, as plans use their own word.
        verbose_name=_('task'),
    )
    person: FK[Person] = models.ForeignKey(
        'people.Person',
        on_delete=models.CASCADE,
        related_name='contact_for_action_tasks',
        verbose_name=_('person'),
    )
    person_id: int

    objects: ClassVar[models.Manager[Self]]

    public_fields: ClassVar = [
        'id',
        'task',
        'person',
    ]

    class Meta:
        unique_together = (('task', 'person'),)
        # Translators: no word for "action" on purpose, as plans use their own word.
        verbose_name = _('task contact person')
        # Translators: no word for "action" on purpose, as plans use their own word.
        verbose_name_plural = _('task contact persons')

    def __str__(self):
        return str(self.person)

    def get_label(self):
        return ''

    def get_value(self):
        return str(self.person)


class ActionImpact(PlanRelatedModelWithRevision, OrderedModel):
    """An impact classification for an action in an action plan."""

    plan = ParentalKey(
        'actions.Plan',
        on_delete=models.CASCADE,
        related_name='action_impacts',
        verbose_name=_('plan'),
    )
    name = models.CharField(max_length=200, verbose_name=_('name'))
    identifier = IdentifierField()

    i18n = TranslationField(fields=('name',), default_language_field='plan__primary_language_lowercase')

    public_fields: ClassVar = [
        'id',
        'plan',
        'name',
        'identifier',
        'order',
    ]

    class Meta:
        unique_together = (('plan', 'identifier'),)
        ordering = ('plan', 'order')
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name = admin_term_gettext_lazy('impact class ([[T]])')
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name_plural = admin_term_gettext_lazy('impact classes ([[T]])')

    def __str__(self):
        return '%s (%s)' % (self.name, self.identifier)

    def filter_siblings(self, qs: models.QuerySet[Self]) -> models.QuerySet[Self]:
        return qs.filter(plan=self.plan)


class ActionLink(ActionRelatedModelTransModelMixin, OrderedModel):
    """A link related to an action."""

    action = ParentalKey(
        Action,
        on_delete=models.CASCADE,
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name=admin_term_pgettext_lazy('Action model', '[[T]]', capitalize=False),
        related_name='links',
    )
    url = models.URLField(max_length=400, verbose_name=_('URL'), validators=[URLValidator(('http', 'https'))])
    title = models.CharField(max_length=254, verbose_name=_('title'), blank=True)

    i18n = TranslationField(fields=('url', 'title'), default_language_field='action__plan__primary_language_lowercase')
    url_i18n: str
    title_i18n: str

    public_fields: ClassVar = [
        'id',
        'action',
        'url',
        'title',
        'order',
    ]

    def filter_siblings(self, qs: models.QuerySet[Self]) -> models.QuerySet[Self]:
        return qs.filter(action=self.action)

    class Meta:
        ordering = ['action', 'order']
        indexes = [
            models.Index(fields=['action', 'order']),
        ]
        # Translators: no word for "action" on purpose, as plans use their own word.
        verbose_name = _('external link')
        # Translators: no word for "action" on purpose, as plans use their own word.
        verbose_name_plural = _('external links')

    def __str__(self):
        if self.title:
            return f'{self.title}: {self.url}'
        return self.url


class ActionChangeLogMessage(BaseChangeLogMessage):
    action = models.ForeignKey(
        Action,
        on_delete=models.CASCADE,
        related_name='change_log_messages',
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name=admin_term_pgettext_lazy('Action model', '[[T]]', capitalize=False),
    )
    revision = models.ForeignKey(
        Revision,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
        verbose_name=_('revision'),
        help_text=_('The revision this change history message is associated with'),
    )

    public_fields: ClassVar = BaseChangeLogMessage.public_fields + [
        'action',
    ]

    class Meta:
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name = admin_term_pgettext_lazy('verbose name of model', 'change history message ([[T]])')
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name_plural = admin_term_pgettext_lazy('verbose name plural of model', 'change history messages ([[T]])')

    def get_instance(self):
        return self.action


class IndicatorChangeLogMessage(BaseChangeLogMessage):
    indicator = models.ForeignKey(
        Indicator,
        on_delete=models.CASCADE,
        related_name='change_log_messages',
        verbose_name=_('indicator'),
    )

    public_fields: ClassVar = BaseChangeLogMessage.public_fields + [
        'indicator',
    ]

    class Meta:
        verbose_name = _('indicator change history message')
        verbose_name_plural = _('indicator change history messages')

    def get_instance(self):
        return self.indicator


class CategoryChangeLogMessage(BaseChangeLogMessage):
    category = models.ForeignKey(
        Category,
        on_delete=models.CASCADE,
        related_name='change_log_messages',
        verbose_name=_('category'),
    )

    public_fields: ClassVar = BaseChangeLogMessage.public_fields + [
        'category',
    ]

    class Meta:
        verbose_name = _('category change history message')
        verbose_name_plural = _('category change history messages')

    def get_instance(self):
        return self.category


class ActionStatusUpdate(models.Model):
    action = models.ForeignKey(
        Action,
        on_delete=models.CASCADE,
        related_name='status_updates',
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name=admin_term_pgettext_lazy('Action model', '[[T]]', capitalize=False),
    )

    title = models.CharField(max_length=200, verbose_name=_('title'))
    date = models.DateField(verbose_name=_('date'), blank=True)
    author = models.ForeignKey(
        'people.Person',
        on_delete=models.SET_NULL,
        related_name='status_updates',
        null=True,
        blank=True,
        verbose_name=_('author'),
    )
    content = models.TextField(verbose_name=_('content'))

    created_at = models.DateField(verbose_name=_('created at'), editable=False, blank=True)
    modified_at = models.DateField(verbose_name=_('created at'), editable=False, blank=True)
    created_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        verbose_name=_('created by'),
        editable=False,
    )

    public_fields: ClassVar = [
        'id',
        'action',
        'title',
        'date',
        'author',
        'content',
        'created_at',
        'modified_at',
    ]

    class Meta:
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name = admin_term_gettext_lazy('status update ([[T]])')
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name_plural = admin_term_gettext_lazy('status updates ([[T]])')
        ordering = ('-date',)

    def __str__(self):
        return '%s – %s – %s' % (self.action, self.created_at, self.title)  # noqa: RUF001

    def save(self, *args, **kwargs):
        now = self.action.plan.now_in_local_timezone()
        if self.pk is None:
            if self.date is None:
                self.date = now.date()
            if self.created_at is None:
                self.created_at = now.date()
        if self.modified_at is None:
            self.modified_at = now.date()
        return super().save(*args, **kwargs)


class ImpactGroupAction(models.Model):
    group = models.ForeignKey(
        'actions.ImpactGroup',
        verbose_name=_('name'),
        on_delete=models.CASCADE,
        related_name='actions',
    )
    action = models.ForeignKey(
        Action,
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name=admin_term_pgettext_lazy('Action model', '[[T]]', capitalize=False),
        on_delete=models.CASCADE,
        related_name='impact_groups',
    )
    impact = models.ForeignKey(
        ActionImpact,
        verbose_name=_('impact'),
        on_delete=models.CASCADE,
        related_name='+',
    )

    public_fields: ClassVar = [
        'id',
        'group',
        'action',
        'impact',
    ]

    class Meta:
        unique_together = (('group', 'action'),)
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name = admin_term_gettext_lazy('impact group [[T]]')
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name_plural = admin_term_gettext_lazy('impact group [[T:pl]]')

    def __str__(self):
        return '%s ➜ %s' % (self.action, self.group)


class ActionModeratorApprovalTask(Task):
    class Meta:
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name = admin_term_gettext_lazy('moderator approval task ([[T:pl]])')
        # Translators: [[T]] / [[T:pl]]: the plan's word for "action", singular / plural (nominative).
        verbose_name_plural = admin_term_gettext_lazy('moderator approval tasks ([[T:pl]])')

    def locked_for_user(self, obj: Action, user: User):
        return not user.can_approve_action(obj)

    def get_actions(self, obj: Action, user: User):
        if not user.can_approve_action(obj):
            return []
        actions = [('approve', _('Approve'), False)]
        # The submitter hears only how the moderation ends, so a comment goes with the last step's approval
        if settings.ENABLE_ACTION_MODERATION_UI and self._is_last_step(obj):
            actions.append(('approve', _('Approve with comment'), True))
        actions.append(('reject', _('Request changes'), True))
        return actions

    def _is_last_step(self, obj: Action) -> bool:
        workflow_state = obj.current_workflow_state
        if workflow_state is None:
            return True
        tasks = WorkflowTask._default_manager.filter(workflow=workflow_state.workflow, task__active=True)
        return tasks.order_by('sort_order').values_list('task', flat=True).last() in (None, self.pk)

    def get_task_states_user_can_moderate(self, user: User, **kwargs) -> TaskStateQuerySet[TaskState]:
        """
        Return the in-progress task states of the actions the user may approve, in all of the user's plans.

        Follows `User.can_approve_action()`, except that a superuser gets only the active plan and the plans they
        administer or moderate in, not every plan: Wagtail's front page panel renders a row for each of these.
        """
        approvable = Q(pk__in=[])
        person = user.get_corresponding_person()
        if person is not None:
            moderator = ActionContactPerson.objects.filter(
                ActionContactPerson.moderators_q(), action=OuterRef('pk'), person=person
            )
            approvable = Q(plan__in=person.general_admin_plans.all()) | Exists(moderator)
        if user.is_superuser and (active_plan := user.get_active_admin_plan(required=False)) is not None:
            approvable |= Q(plan=active_plan)
        actions = Action.objects.filter(approvable)
        return TaskState.objects.filter(
            task=self,
            status=TaskState.STATUS_IN_PROGRESS,
            workflow_state__base_content_type=ContentType.objects.get_for_model(Action),
            workflow_state__object_id__in=actions.annotate(pk_str=Cast('pk', models.CharField())).values('pk_str'),
        )
