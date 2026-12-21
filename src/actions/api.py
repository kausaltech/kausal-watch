from __future__ import annotations

import copy
import uuid
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, cast, override
from uuid import UUID

import rest_framework.fields
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import F, Prefetch, QuerySet
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from modeltrans.translator import get_i18n_field
from modeltrans.utils import build_localized_fieldname, get_available_languages
from rest_framework import exceptions, permissions, serializers, status, viewsets
from rest_framework.fields import empty
from rest_framework.relations import RelatedField
from rest_framework.routers import SimpleRouter
from rest_framework.views import APIView

from django_countries.serializers import CountryFieldMixin
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_field
from rest_framework_nested import routers

from kausal_common.api.bulk import BulkListSerializer, BulkModelViewSet, BulkSerializerValidationInstanceMixin
from kausal_common.api.exceptions import HandleProtectedErrorMixin
from kausal_common.api.rich_text import RichTextEditorCompatSerializerMixin
from kausal_common.api.tree import PrevSiblingField, TreebeardModelSerializerMixin
from kausal_common.api.utils import register_view_helper
from kausal_common.model_images import ModelWithImageSerializerMixin
from kausal_common.models.rich_text import make_editor_compatible
from kausal_common.people.api import PersonSerializer as BasePersonSerializer
from kausal_common.users import user_or_bust, user_or_none

from aplans.api_router import router
from aplans.permissions import AnonReadOnly, WatchObjectPermissions
from aplans.rest_api import PlanRelatedModelSerializer, get_plan_from_view
from aplans.utils import generate_identifier, public_fields

from actions.models.action import ActionContactPerson, ActionImplementationPhase, ContactPersonDict
from actions.models.attributes import (
    AttributeChoiceWithText,
    AttributeRichText,
    AttributeType,
    AttributeTypeChoiceOption,
    ModelWithAttributes,
)
from actions.validation import TASK_DUE_DATE_REQUIRED_MESSAGE, get_action_dates_error, get_task_completion_date_error
from admin_site.models import BuiltInFieldCustomization
from audit_logging.models import PlanScopedModel, PlanScopedModelLogEntry
from orgs.models import Organization
from pages.apps import post_reorder_categories
from people.models import Person
from users.models import ActionReadOnlyReason

from .deferred_ops import DeferredDatabaseOperationsMixin
from .models import (
    Action,
    ActionDecisionLevel,
    ActionResponsibleParty,
    ActionSchedule,
    ActionStatus,
    ActionTask,
    ActionTaskContactPerson,
    ActionTaskResponsibleParty,
    Category,
    CategoryType,
    Plan,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from django.db.models import Model
    from django.views.generic import View
    from django_stubs_ext import StrOrPromise
    from rest_framework.request import Request
    from rest_framework.routers import BaseRouter

    from kausal_common.api.utils import RegisteredAPIView
    from kausal_common.users import UserOrAnon

    from aplans.types import WatchAPIRequest

    from actions.attributes import AttributeType as AttributeTypeWrapper, AttributeValue
    from actions.models.action import ActionQuerySet
    from actions.models.attributes import Attribute, SetAttributeReturn
    from actions.models.plan import PlanQuerySet
    from people.models import PersonQuerySet
    from users.models import User

    class ModelSerializerMixin[M: Model](serializers.ModelSerializer[M]): ...

else:

    class ModelSerializerMixin[M: Model]: ...


all_views: list[RegisteredAPIView] = []
all_routers: list[BaseRouter] = []


def register_view(klass: type[viewsets.GenericViewSet[Any]], *args, **kwargs):
    return register_view_helper(all_views, klass, *args, **kwargs)


class BulkRouter(SimpleRouter):
    routes = copy.deepcopy(SimpleRouter.routes)
    routes[0].mapping.update(  # type: ignore[union-attr]
        {
            'put': 'bulk_update',
            'patch': 'partial_bulk_update',
        }
    )


class NestedBulkRouter(routers.NestedDefaultRouter, BulkRouter):
    pass


class ActionScheduleSerializer(serializers.ModelSerializer[ActionSchedule]):
    class Meta:
        model = ActionSchedule
        fields = public_fields(ActionSchedule)


class ActionStatusSerializer(serializers.ModelSerializer[ActionStatus]):
    class Meta:
        model = ActionStatus
        fields = public_fields(ActionStatus)


class ActionImplementationPhaseSerializer(serializers.ModelSerializer[ActionImplementationPhase]):
    class Meta:
        model = ActionImplementationPhase
        fields = public_fields(ActionImplementationPhase)


class PlanSerializer(CountryFieldMixin, ModelWithImageSerializerMixin, serializers.ModelSerializer[Plan]):
    class Meta:
        model = Plan
        fields = public_fields(
            Plan,
            add_fields=['url'],
            remove_fields=[
                'static_pages',
                'general_content',
                'blog_posts',
                'indicator_levels',
                'monitoring_quality_points',
                'action_impacts',
                'superseded_plans',
            ],
        )
        filterset_fields = {
            'identifier': ('exact',),
        }


class PlanViewSet(viewsets.ModelViewSet[Plan]):
    queryset = Plan.objects.get_queryset()
    serializer_class = PlanSerializer
    filterset_fields = {
        'identifier': ('exact',),
    }

    @classmethod
    def get_available_plans(
        cls,
        queryset: PlanQuerySet | None = None,
        request: Request | None = None,
    ) -> PlanQuerySet:
        user = user_or_none(request.user) if request else None

        if queryset is None:
            queryset = Plan.objects.get_queryset()
            assert queryset is not None

        queryset = queryset.select_related('organization')

        # `visible_for_user` is the single gate (PlanPermissionPolicy). This used to derive its
        # own answer as `live() | adminable`, which was equivalent only while a launched plan was
        # necessarily public; it would now serve an internal plan that has launched.
        return queryset.visible_for_user(user if user is not None else AnonymousUser())

    @classmethod
    def get_default_plan(
        cls,
        queryset: PlanQuerySet | None = None,
        request: Request | None = None,
    ) -> Plan:
        plans = cls.get_available_plans(queryset=queryset, request=request)
        plan = None
        if request is not None and hasattr(request, 'get_active_admin_plan'):
            admin_plan = request.get_active_admin_plan()
            plan = plans.filter(id=admin_plan.id).first()

        if plan is None:
            plan = plans.first()
        assert plan is not None
        return plan

    def get_queryset(self) -> PlanQuerySet:
        qs = cast('PlanQuerySet', super().get_queryset())
        return self.get_available_plans(qs, self.request)

    @classmethod
    def get_visible_plan(cls, request: Request, plan_pk: int | str) -> Plan:
        """
        Return the parent plan of a nested endpoint, or raise 404 if the caller may not read it.

        A nested router never runs this viewset's `get_queryset` for the parent, so every endpoint
        under `plan/<plan_pk>/` must look its plan up through here rather than fetching it directly.
        """
        plan = cls.get_available_plans(request=request).filter(id=plan_pk).first()
        if plan is None:
            raise exceptions.NotFound(detail='Plan not found')
        return plan


router.register('plan', PlanViewSet, basename='plan')
plan_router = NestedBulkRouter(router, 'plan', lookup='plan')
all_routers.append(plan_router)


class ActionScheduleViewSet(viewsets.ModelViewSet[ActionSchedule]):
    serializer_class = ActionScheduleSerializer

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            # Called during schema generation
            return ActionSchedule.objects.none()
        plan = PlanViewSet.get_visible_plan(self.request, self.kwargs['plan_pk'])
        return ActionSchedule.objects.filter(plan=plan)


plan_router.register(
    'action_schedules',
    ActionScheduleViewSet,
    basename='action_schedule',
)


class ActionImplementationPhaseViewSet(viewsets.ModelViewSet[ActionImplementationPhase]):
    serializer_class = ActionImplementationPhaseSerializer

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            # Called during schema generation
            return ActionImplementationPhase.objects.none()
        plan = PlanViewSet.get_visible_plan(self.request, self.kwargs['plan_pk'])
        return ActionImplementationPhase.objects.filter(plan=plan)


plan_router.register(
    'action_implementation_phases',
    ActionImplementationPhaseViewSet,
    basename='action_implementation_phase',
)


# What the action list sends when moving an action, and what the table sends for an action it only shifts. The
# `version` keeps the optimistic-concurrency check on the move.
POSITION_ONLY_UPDATE_FIELDS = frozenset({'id', 'uuid', 'version', 'parent', 'left_sibling', 'name', 'identifier'})


def is_position_only_update(view: View, action: Action) -> bool:
    """
    Tell whether the request changes nothing about `action` but its position.

    A full update must carry the name, so it may be there too, as may the UUID, but only with their current values. The
    identifier must be there, unchanged: `ActionSerializer` generates a new one for a row without it on plans that hide
    them.
    """
    request: Request | None = getattr(view, 'request', None)
    if request is None:
        return False
    data = request.data
    if isinstance(data, list):
        rows = [row for row in data if isinstance(row, dict) and row.get('id') == action.pk]
        if len(rows) != 1:
            return False
        row = rows[0]
    elif isinstance(data, dict):
        row = data
    else:
        return False
    if not set(row) <= POSITION_ONLY_UPDATE_FIELDS:
        return False
    return (
        row.get('identifier') == action.identifier
        and str(row.get('uuid', action.uuid)) == str(action.uuid)
        # The name is written back trimmed, which would change a stored name with surrounding whitespace
        and ('name' not in row or row['name'] == action.name == action.name.strip())
    )


class ActionPermission(WatchObjectPermissions):
    model = Action

    @override
    def check_permission(self, perm: str, user: User, view: View, obj: Model | None = None) -> bool:
        plan = get_plan_from_view(view)
        match perm:
            case 'actions.change_action':
                assert obj is None or isinstance(obj, Action)
                if obj is None:
                    return user.can_modify_action(plan=plan)
                # These endpoints write the live action, bypassing drafts and moderation
                reason = user.get_action_read_only_reason(obj)
                if reason is None:
                    return True
                if reason == ActionReadOnlyReason.PENDING_DRAFT and is_position_only_update(view, obj):
                    # Publishing a draft keeps the live order (see `Action.publish()`), so a draft does not stand in
                    # the way of moving the action
                    return True
                raise exceptions.PermissionDenied(reason.message)
            case 'actions.add_action':
                assert obj is None
                return user.can_create_action(plan=plan)
            case 'actions.delete_action':
                # For now we don't have object-specific delete permissions
                return user.can_delete_action(plan=plan)
        return False


@extend_schema_field(
    dict(
        type='object',
        additionalProperties=dict(
            type='array',
            title='categories',
            items=dict(type='integer'),
        ),
    )
)
class ActionCategoriesSerializer(serializers.Serializer[QuerySet[Category]]):
    parent: ActionSerializer

    def to_representation(self, instance):
        s = self.parent
        plan: Plan = s.plan
        out = {}
        cats = instance.all()

        for ct in plan.category_types.all():
            if not ct.usable_for_actions:
                continue
            ct_cats = [cat.id for cat in cats if cat.type_id == ct.pk]
            if ct.select_widget == ct.SelectWidget.SINGLE:
                val = ct_cats[0] if len(ct_cats) > 0 else None
            else:
                val = ct_cats
            out[ct.identifier] = val
        return out

    def to_internal_value(self, data):  # noqa: C901, PLR0912
        if not data:
            return {}

        s = self.parent
        plan: Plan = s.plan
        out = {}
        if not isinstance(data, dict):
            raise exceptions.ValidationError('expecting a dict')
        ct_by_identifier = {ct.identifier: ct for ct in plan.category_types.all()}
        for ct_id, cat_val in data.items():
            if ct_id not in ct_by_identifier:
                raise exceptions.ValidationError('category type %s not found' % ct_id)
            ct = ct_by_identifier[ct_id]
            if not ct.usable_for_actions or not ct.editable_for_actions:
                raise exceptions.ValidationError('category type %s not editable' % ct_id)
            cats = []
            if ct.select_widget == ct.SelectWidget.SINGLE:
                if cat_val is None:
                    cat_ids = []
                else:
                    if not isinstance(cat_val, int):
                        raise exceptions.ValidationError('invalid cat id: %s' % cat_val)
                    cat_ids = [cat_val]
            else:
                if not isinstance(cat_val, list):
                    raise exceptions.ValidationError('expecting a list for %s' % ct_id)
                cat_ids = cat_val

            for cat_id in cat_ids:
                if not isinstance(cat_id, int):
                    raise exceptions.ValidationError('invalid cat id: %s' % cat_id)
                cat = ct.categories.filter(id=cat_id).first()
                if cat is None:
                    raise exceptions.ValidationError(
                        'category %d not found in %s' % (cat_id, ct_id),
                    )
                cats.append(cat)
            out[ct_id] = cats
        return out

    def update(self, instance: Action, validated_data):  # type: ignore[override]
        assert isinstance(instance, Action)
        assert instance.pk is not None
        changed = False
        for ct_id, cats in validated_data.items():
            changed |= instance.set_categories(ct_id, cats, save=False)
        if not changed:
            return
        # The caller has just saved the action, so only the categories are left to commit. Saving just them also
        # skips re-indexing the action for search, which categories are not part of; a full save would re-index it
        # in every language, which costs seconds per action when the search index is remote.
        # The django-stubs plugin does not know that modelcluster accepts its relations in `update_fields`.
        instance.save(update_fields=['categories'])  # type: ignore[misc]


class ActionResponsibleWithRoleSerializer[M: Model](serializers.Serializer[M]):
    parent: ActionSerializer

    def get_type_label(self) -> str:
        raise NotImplementedError()

    def get_available_instances(self, plan: Plan) -> set[int]:  # pyright: ignore[reportUnusedParameter]
        raise NotImplementedError()

    def get_allowed_roles(self) -> list[str | None] | list[str]:
        raise NotImplementedError()

    def get_queryset(self):
        raise NotImplementedError()

    def get_instance_by_id(self, pk: int) -> M:
        raise NotImplementedError()

    def set_instance_values(self, instance, data):
        raise NotImplementedError()

    def get_multiple_error(self):
        raise NotImplementedError()

    def to_representation(self, value):
        key = self.get_type_label()
        fk_id_label = f'{key}_id'
        return [
            {
                key: getattr(v, fk_id_label),
                'role': v.role,
            }
            for v in value.all()
        ]

    def to_internal_value(self, data):
        s = self.parent
        plan: Plan = s.plan
        if not isinstance(data, list):
            raise exceptions.ValidationError('expecting a list')
        available_instances = self.get_available_instances(plan)
        seen_instances = set()
        key = self.get_type_label()

        for val in data:
            instance_id = val.get(key, None)
            role = val.get('role', None)
            if not (isinstance(val, dict) and isinstance(instance_id, int) and (role is None or isinstance(role, str))):
                raise exceptions.ValidationError(
                    'expecting a list of dicts mapping "organization" to int and "role" to str or None',
                )
            if val[key] not in available_instances:
                raise exceptions.ValidationError('%d not available for plan' % val[key])
            if val['role'] not in self.get_allowed_roles():
                raise exceptions.ValidationError(f'{val["role"]} is not a valid role')
            if instance_id in seen_instances:
                raise exceptions.ValidationError(self.get_multiple_error())
            seen_instances.add(instance_id)
            val[key] = self.get_instance_by_id(instance_id)
        return data

    def update(self, instance: Action, validated_data):  # type: ignore[override]
        assert isinstance(instance, Action)
        assert instance.pk is not None
        self.set_instance_values(instance, validated_data)


@extend_schema_field(
    dict(
        type='object',
        # Translators: no word for "action" on purpose, as plans use their own word.
        title=_('Responsible parties'),
    )
)
class ActionResponsiblePartySerializer(ActionResponsibleWithRoleSerializer[Organization]):
    def get_type_label(self):
        return 'organization'

    def get_available_instances(self, plan: Plan) -> set[int]:
        cache = self.context.get('_cache')
        if cache is None or 'available_organization_ids' not in cache:
            return set(Organization.objects.get_queryset().available_for_plan(plan).values_list('id', flat=True))
        return cache['available_organization_ids']

    def get_allowed_roles(self) -> list[str | None] | list[str]:
        return ActionResponsibleParty.Role.values

    def get_instance_by_id(self, pk: int) -> Organization:
        cache = self.context.get('_cache')
        if cache is None or 'organizations_by_id' not in cache:
            return Organization.objects.get(id=pk)
        return cache['organizations_by_id'][pk]

    def set_instance_values(self, instance, data):
        instance.set_responsible_parties(data)

    def get_multiple_error(self):
        return _('Organization occurs multiple times as responsible party')


@extend_schema_field(
    dict(
        type='object',
        title=_('Contact persons'),
    )
)
class ActionContactPersonSerializer(ActionResponsibleWithRoleSerializer[Person]):
    def get_type_label(self):
        return 'person'

    def get_available_instances(self, plan: Plan) -> set[int]:
        cache = self.context.get('_cache')
        if cache is None or 'available_person_ids' not in cache:
            return set(
                Person.objects.get_queryset().available_for_plan(plan, include_contact_persons=True).values_list('id', flat=True)
            )
        return cache['available_person_ids']

    def get_allowed_roles(self) -> list[str]:
        return ActionContactPerson.Role.values

    def get_instance_by_id(self, pk: int) -> Person:
        cache = self.context.get('_cache')
        if cache is None or 'persons_by_id' not in cache:
            return Person.objects.get(id=pk)
        return cache['persons_by_id'][pk]

    def set_instance_values(self, instance: Action, data: list[dict[str, Any]]):
        instance.set_contact_persons([ContactPersonDict(person=d['person'], role=d['role']) for d in data])

    def get_multiple_error(self):
        return _('Person occurs multiple times as contact person')


if TYPE_CHECKING:

    class AttributesSerializerMixinBase[InstanceT: Any](serializers.Serializer[InstanceT]):
        pass

else:

    class AttributesSerializerMixinBase[InstanceT: Any]:
        pass


class AttributesSerializerMixin[InstanceT: Any](AttributesSerializerMixinBase[InstanceT]):
    context: dict[str, Any]
    attribute_formats: tuple[AttributeType.AttributeFormat, ...]

    def is_attribute_visible(self, attribute: Attribute) -> bool:
        request: WatchAPIRequest | None = self.context.get('request')
        if request is None or not hasattr(request, 'get_active_admin_plan'):
            return False
        plan = request.get_active_admin_plan()
        attribute_holder = attribute.content_object
        return attribute.type.is_instance_visible_for(request.user, plan, attribute_holder)

    # In the serializer, set `attribute_formats` to a tuple of values from `AttributeType.AttributeFormat`
    # (usually just one element)
    def get_fields(self):
        fields = super().get_fields()
        request: Request | None = self.context.get('request')
        user = user_or_none(request.user) if request is not None else None
        plan: Plan | None = self.context.get('plan')
        if user is None or plan is None:
            return fields
        for attribute_type in self._get_attribute_types_in_scope():
            if attribute_type.format not in self.attribute_formats:
                continue
            if not attribute_type.is_instance_visible_for(user, plan, None):
                continue
            if attribute_type.instance_editability_is_action_specific:
                # Editability is specific to an action and we don't have one here
                instances_editable = True
            else:
                # Editability is not action-specific, so it's safe to call this
                instances_editable = attribute_type.is_instance_editable_by(user, plan, None)
            # FIXME: Why the hell is this a FloatField?
            fields[attribute_type.identifier] = rest_framework.fields.FloatField(
                label=attribute_type.name,
                read_only=not instances_editable,
            )
        return fields

    def _get_attribute_types_in_scope(self) -> list[AttributeType]:
        """
        Return the attribute types the serialized model can have.

        These are the ones the host serializer cached in `ModelWithAttributesSerializerMixin.initialize_cache_context()`,
        so the fields we expose are exactly the ones `update()` can write.
        """
        cache = self.context.get('_cache')
        if cache is None:
            return []
        return [at.instance for at in cache['attribute_types'].values()]

    def run_validation(self, data: Any = empty) -> Any:
        value = super().run_validation(data)
        self._reject_unknown_attribute_types(value)
        return value

    def _reject_unknown_attribute_types(self, data: Any) -> None:
        """
        Reject identifiers that are not attribute types of the serialized model in this plan.

        `update()` can only write attribute types it has cached, so without this check an unknown identifier (e.g., one
        of a pledge attribute type sent to the action endpoint) would end in a `KeyError` instead of a 400.
        """
        if not isinstance(data, dict) or '_cache' not in self.context:
            return
        known_identifiers = self.context['_cache']['attribute_types']
        errors = {identifier: str(_('Unknown attribute type')) for identifier in data if identifier not in known_identifiers}
        if errors:
            raise serializers.ValidationError(errors)

    def get_cached_values(self, instance_pk: int | None = None):
        if '_cache' not in self.context:
            return None
        if '_current_instance' not in self.context and instance_pk is None:
            return None
        # I was unable to access the individual serializable instance through serializer or its parents when serializing with a
        # listserializer. Hence, the need to store the instance in the context
        if instance_pk is None:
            instance_pk = self.context['_current_instance'].pk
        attributes: dict[int, list[AttributeValue]] = {}
        for format in self.attribute_formats:
            for action_pk, attribute_vals in self.context['_cache']['attribute_values'].get(format, {}).items():
                attributes.setdefault(action_pk, []).extend(attribute_vals)
        return attributes.get(cast('int', instance_pk), [])

    def get_cached_attribute_type(self, attribute_type_identifier: str) -> AttributeTypeWrapper[Any] | None:
        if '_cache' not in self.context:
            return None
        attribute_type = self.context['_cache']['attribute_types'][attribute_type_identifier]
        return attribute_type

    def set_instance_attribute(
        self,
        instance: ModelWithAttributes,
        attribute_type: AttributeTypeWrapper[Any],
        existing_attribute: Attribute | None,
        item: Any,
    ) -> SetAttributeReturn:
        return instance.set_attribute(
            attribute_type,
            existing_attribute,
            self.to_value_parameter(item),
            self.to_attribute_value_input(item),
        )

    def update(self, instance: ModelWithAttributes, validated_data: dict[str, Any]) -> list[SetAttributeReturn]:  # type: ignore[override]
        assert instance.pk is not None
        cached_values = self.get_cached_values(instance_pk=instance.pk)
        attribute_operations = []
        for attribute_type_identifier, item in validated_data.items():
            attribute_type = self.get_cached_attribute_type(attribute_type_identifier)
            if cached_values is None:
                # We reach here when creating new host instances with new attributes
                existing_attributes = []
            else:
                assert attribute_type is not None
                existing_attributes = [cv for cv in cached_values if cv.type == attribute_type.instance]
            if len(existing_attributes) == 0:
                existing_attribute = None
            else:
                assert len(existing_attributes) == 1
                existing_attribute = existing_attributes[0]
            assert len(existing_attributes) < 2
            assert attribute_type is not None
            attribute_operations.append(
                self.set_instance_attribute(instance, attribute_type, existing_attribute, item),
            )
        return attribute_operations

    def to_attribute_value_input(self, item: Any) -> Any:
        """
        Format the incoming REST API data to conform.

        It conforms to the format expected by each actions.attributes.AttributeValue
        subclass as the value parameter of the from_serialized_value method.
        """
        return self.to_value_parameter(item)

    def to_value_parameter(self, item: Any) -> dict[str, Any]:
        """
        Format the incoming REST API data to conform.

        It conforms to the format expected by an existing Attribute model
        instance, setting the instance attributes with.

            setattr(instance, key_in_dict, value_parameter_dict[key_in_dict])

        This means the dict keys must be django model field names
        for that attribute type's attribute model instances
        and the corresponding dict values must be compatible
        values for that field.
        """
        raise NotImplementedError


def _resolve_target_instance_for_archived_check(serializer) -> Any:
    """
    Find the model instance whose existing values to compare against.

    Walks the parent chain so the same logic covers single-instance
    requests (outer serializer's `instance`) and bulk requests (the
    BulkSerializerValidationInstanceMixin's per-row `_instance`) without
    bailing out if a list wrapper sits between the choice serializer and
    the per-row child.
    """
    p = serializer.parent
    while p is not None:
        target = getattr(p, '_instance', None)
        if target is not None and not isinstance(target, QuerySet):
            return target
        p = getattr(p, 'parent', None)
    p = serializer.parent
    while p is not None:
        candidate = getattr(p, 'instance', None)
        if candidate is not None and not isinstance(candidate, QuerySet):
            return candidate
        p = getattr(p, 'parent', None)
    return None


def _reject_unassignable_archived_choices(serializer, data, extract_choice) -> None:
    """
    Reject incoming choice attribute values that point at archived options.

    Allowed: the serializer's target instance already has this exact option
    as its current value (in-place re-save of an unchanged archived value).

    Runs during DRF's `is_valid()`, before any save or downstream effect —
    a fast-failing complement to the model-layer `set_attribute()` /
    `save()` guards.
    """
    if not data:
        return
    proposed_pks = {extract_choice(value) for value in data.values()}
    proposed_pks.discard(None)
    if not proposed_pks:
        return
    archived = set(
        AttributeTypeChoiceOption.objects.filter(
            pk__in=proposed_pks,
            is_active=False,
        ).values_list('pk', flat=True),
    )
    if not archived:
        return

    target = _resolve_target_instance_for_archived_check(serializer)
    existing_by_identifier: dict[str, int | None] = {}
    if target is not None and target.pk is not None:
        cached = serializer.get_cached_values(instance_pk=target.pk) or []
        for av in cached:
            existing_by_identifier[av.type.identifier] = av.choice_id

    errors: dict[str, str] = {}
    for identifier, value in data.items():
        choice_id = extract_choice(value)
        if choice_id is None or choice_id not in archived:
            continue
        if existing_by_identifier.get(identifier) == choice_id:
            continue
        errors[identifier] = str(
            _('This choice option is archived and cannot be selected as a new value.'),
        )
    if errors:
        raise serializers.ValidationError(errors)


def _reject_editor_incompatible_rich_text(serializer, data, rich_text_field, extract_text) -> None:
    """
    Reject incoming rich-text attribute values the Draftail editor cannot read back.

    Runs during DRF's `is_valid()`, before any save — a fast-failing 400 complement to the
    model-layer `set_attribute()` guard (which also normalizes the stored value). Values that
    only need void-tag normalization pass; genuinely unparseable markup is rejected.
    """
    if not data:
        return
    errors: dict[str, str] = {}
    for identifier, value in data.items():
        text = extract_text(value)
        if not text:
            continue
        try:
            make_editor_compatible(text, rich_text_field)
        except DjangoValidationError as exc:
            errors[identifier] = ' '.join(exc.messages)
    if errors:
        raise serializers.ValidationError(errors)


class ChoiceAttributesSerializer(AttributesSerializerMixin, serializers.Serializer):
    attribute_formats = (AttributeType.AttributeFormat.ORDERED_CHOICE, AttributeType.AttributeFormat.UNORDERED_CHOICE)

    def to_representation(self, value):
        cached = self.get_cached_values()
        values = cached if cached is not None else value.all()
        return {v.type.identifier: v.choice_id for v in values if self.is_attribute_visible(v)}

    def to_internal_value(self, data):
        return data

    def validate(self, data):
        _reject_unassignable_archived_choices(self, data, extract_choice=lambda v: v)
        return data

    def to_value_parameter(self, item):
        return {'choice_id': item}

    def to_attribute_value_input(self, item):
        return item


class ChoiceWithTextAttributesSerializer(AttributesSerializerMixin, serializers.Serializer):
    attribute_formats = (AttributeType.AttributeFormat.OPTIONAL_CHOICE_WITH_TEXT,)

    def to_representation(self, value):
        cached = self.get_cached_values()
        values = cached if cached is not None else value.all()
        return {v.type.identifier: {'choice': v.choice_id, 'text': v.text} for v in values if self.is_attribute_visible(v)}

    def to_internal_value(self, data):
        return data

    def validate(self, data):
        _reject_unassignable_archived_choices(
            self,
            data,
            extract_choice=lambda v: v.get('choice') if isinstance(v, dict) else None,
        )
        _reject_editor_incompatible_rich_text(
            self,
            data,
            AttributeChoiceWithText._meta.get_field('text'),
            extract_text=lambda v: v.get('text') if isinstance(v, dict) else None,
        )
        return data

    def to_value_parameter(self, item):
        return {
            'choice_id': item.get('choice'),
            'text': item.get('text'),
        }

    def to_attribute_value_input(self, item):
        return {
            'choice': item.get('choice'),
            'text': {'text': item.get('text')},
        }


class NumericValueAttributesSerializer(AttributesSerializerMixin[Any], serializers.Serializer[Any]):
    attribute_formats = (AttributeType.AttributeFormat.NUMERIC,)

    def to_representation(self, value):
        cached = self.get_cached_values()
        values = cached if cached is not None else value.all()
        return {v.type.identifier: v.value for v in values if self.is_attribute_visible(v)}

    def to_internal_value(self, data):
        return data

    def to_value_parameter(self, item):
        return {
            'value': item,
        }

    def to_attribute_value_input(self, item):
        return float(item)


class TextAttributesSerializer(AttributesSerializerMixin, serializers.Serializer):
    attribute_formats = (AttributeType.AttributeFormat.TEXT,)

    def to_representation(self, value):
        cached = self.get_cached_values()
        values = cached if cached is not None else value.all()
        return {v.type.identifier: v.text for v in values if self.is_attribute_visible(v)}

    def to_internal_value(self, data):
        return data

    def to_value_parameter(self, item):
        return {
            'text': item,
        }


class RichTextAttributesSerializer(AttributesSerializerMixin, serializers.Serializer):
    attribute_formats = (AttributeType.AttributeFormat.RICH_TEXT,)

    def to_representation(self, value):
        cached = self.get_cached_values()
        values = cached if cached is not None else value.all()
        return {v.type.identifier: v.text for v in values if self.is_attribute_visible(v)}

    def to_internal_value(self, data):
        return data

    def validate(self, data):
        _reject_editor_incompatible_rich_text(
            self,
            data,
            AttributeRichText._meta.get_field('text'),
            extract_text=lambda v: v,
        )
        return data

    def to_value_parameter(self, item):
        return {
            'text': item,
        }


class CategoryChoiceAttributesSerializer(AttributesSerializerMixin[Any], serializers.Serializer[Any]):
    attribute_formats = (AttributeType.AttributeFormat.CATEGORY_CHOICE,)

    def to_representation(self, value):
        cached = self.get_cached_values()
        values = cached if cached is not None else value.all()
        return {v.type.identifier: [cat.id for cat in v.categories.all()] for v in values if self.is_attribute_visible(v)}

    def to_internal_value(self, data):
        return data

    def set_instance_attribute(self, instance, attribute_type, existing_attribute, item):
        return instance.set_category_choice_attribute(
            attribute_type,
            existing_attribute,
            item,
        )


# Regarding the metaclass: https://stackoverflow.com/a/58304791/14595546
class ModelWithAttributesSerializerMixin[M: ModelWithAttributes](
    ModelSerializerMixin[M], DeferredDatabaseOperationsMixin[M], metaclass=serializers.SerializerMetaclass
):
    choice_attributes = ChoiceAttributesSerializer(required=False)
    choice_with_text_attributes = ChoiceWithTextAttributesSerializer(required=False)
    numeric_value_attributes = NumericValueAttributesSerializer(required=False)
    text_attributes = TextAttributesSerializer(required=False)
    rich_text_attributes = RichTextAttributesSerializer(required=False)
    category_choice_attributes = CategoryChoiceAttributesSerializer(required=False)

    _attribute_fields = [
        'choice_attributes',
        'choice_with_text_attributes',
        'numeric_value_attributes',
        'text_attributes',
        'rich_text_attributes',
        'category_choice_attributes',
    ]

    context: dict[str, Any]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.initialize_cache_context()

    def initialize_cache_context(self):
        plan = self.context.get('plan')
        if plan is None:
            return
        Model = cast('type[ModelWithAttributes]', self.Meta.model)
        assert issubclass(Model, ModelWithAttributes)
        attribute_types = self.get_attribute_types_for_plan(plan)
        attribute_types_by_identifier = {at.instance.identifier: at for at in attribute_types}
        prepopulated_attributes: dict[str, dict] = {}
        content_type = ContentType.objects.get_for_model(Model)
        for at in attribute_types:
            prepopulated_attributes.setdefault(at.instance.format, {})
            for a in at.attributes.filter(content_type=content_type):
                prepopulated_attributes[at.instance.format].setdefault(a.object_id, []).append(a)

        available_organization_ids = set(Organization.objects.qs.available_for_plan(plan).values_list('id', flat=True))
        available_person_ids = set(
            Person.objects.qs.available_for_plan(plan, include_contact_persons=True).values_list('id', flat=True)
        )
        persons_by_id = {p.pk: p for p in Person.objects.all()}
        organizations_by_id = {o.pk: o for o in Organization.objects.all()}

        for field_name in self._attribute_fields:
            field_context = cast('dict[str, Any]', self.fields[field_name].context)
            field_context['_cache'] = {
                'attribute_values': prepopulated_attributes,
                'attribute_types': attribute_types_by_identifier,
                'available_organization_ids': available_organization_ids,
                'available_person_ids': available_person_ids,
                'persons_by_id': persons_by_id,
                'organizations_by_id': organizations_by_id,
            }

    def get_attribute_types_for_plan(self, plan: Plan) -> Sequence[AttributeTypeWrapper[Any]]:
        """Return the attribute types that the serialized objects can have."""
        Model = cast('type[ModelWithAttributes]', self.Meta.model)
        return Model.get_attribute_types_for_plan(plan)

    def get_field_names(self, declared_fields, info):
        fields = super().get_field_names(declared_fields, info)
        fields += self._attribute_fields
        return fields

    def create(self, validated_data: dict):
        popped_fields = self._pop_attributes_from_validated_data(validated_data)
        instance = super().create(validated_data)
        self._update_attribute_fields(instance, popped_fields)
        return instance

    def update(self, instance, validated_data):
        popped_fields = self._pop_attributes_from_validated_data(validated_data)
        instance = super().update(instance, validated_data)
        self._update_attribute_fields(instance, popped_fields)
        return instance

    def _pop_attributes_from_validated_data(self, validated_data: dict) -> dict[str, Any]:
        return {field: validated_data.pop(field, None) for field in self._attribute_fields}

    def _update_attribute_fields(self, instance: ModelWithAttributes, popped_fields) -> None:
        for field_name, data in popped_fields.items():
            if data is not None:
                ops = cast('Any', self.fields[field_name]).update(instance, data)
                self.add_deferred_operations(ops)


class HasUUIDAndOrder(Protocol):
    uuid: UUID
    order: int


type ActionOrCategory = Action | Category


# Regarding the metaclass: https://stackoverflow.com/a/58304791/14595546
class NonTreebeardModelWithTreePositionSerializerMixin[M: ActionOrCategory](
    ModelSerializerMixin[M], DeferredDatabaseOperationsMixin[M], metaclass=serializers.SerializerMetaclass
):
    left_sibling = PrevSiblingField[Any](allow_null=True, required=False)
    _cached_instances: dict[UUID, M]
    _reorder_baseline: dict[UUID, tuple[int, int | None]]
    # Rows whose optimistic-concurrency `version` is bumped elsewhere (the bulk
    # pre-pass CAS + save() for edited rows, or a freshly-created row) and so must
    # not also be bumped by the reorder pass; and the set already reorder-bumped
    # this request (dedup across the per-row `_update_tree_position` calls).
    _reorder_bump_exclude_pks: set[int]
    _reorder_bumped_pks: set[int]
    # Rows that already have an `order` write queued this request (see
    # `_update_tree_position`).
    _reorder_written_uuids: set[UUID]
    instance: M | None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance is not None:
            self.init_cached_instances(self.instance)

    def init_cached_instances(self, instance):
        # Use instance cache for bulk update
        def init_cache(force_refresh=False) -> None:
            self._cached_instances = {}
            # If we're using self as a list serializer, instance should be an iterable
            try:
                iter(instance)
            except TypeError:
                # Probably a single instance
                nodes = instance.get_siblings(force_refresh=force_refresh)
            else:
                nodes = instance
            for node in nodes:
                self._cache_descendants(node)
                # Model may or may not have parent field
                parent = getattr(instance, 'parent', None)
                if parent:
                    self._cached_instances[parent.uuid] = parent

        try:
            init_cache()
        except KeyError:
            # get_siblings is using a cache for performance reasons.  We need to clear the cache when adding new
            # nodes because the cache was initially initialized when the new nodes where not in the database.
            init_cache(force_refresh=True)

        # Snapshot the load-time `order` (and optimistic-concurrency `version`, if
        # the model has one) so a reorder can (a) tell which rows actually moved
        # and (b) bump their `version` idempotently — `_update_tree_position` may
        # run several times in one bulk request, so we set `version` from this
        # baseline rather than incrementing in place.
        self._reorder_baseline = {
            uuid: (node.order, getattr(node, 'version', None)) for uuid, node in self._cached_instances.items()
        }
        # Persist across the per-row `create()` / `update()` calls of a bulk
        # request (this method runs once per created row): the dedup set so a row
        # is bumped at most once, and the exclude set so it accumulates all rows
        # whose version is handled elsewhere.
        if not hasattr(self, '_reorder_bumped_pks'):
            self._reorder_bumped_pks = set()
        if not hasattr(self, '_reorder_bump_exclude_pks'):
            self._reorder_bump_exclude_pks = set()
        if not hasattr(self, '_reorder_written_uuids'):
            self._reorder_written_uuids = set()

    def get_field_names(self, declared_fields, info):
        fields = super().get_field_names(declared_fields, info)
        # fields += self._tree_position_fields
        fields.append('left_sibling')
        return fields

    def create(self, validated_data: dict[str, Any]) -> M:
        left_sibling_uuid = validated_data.pop('left_sibling', None)
        instance = super().create(validated_data)
        self.init_cached_instances(instance)
        instance = self._cached_instances[instance.uuid]
        # The new row's version starts at the model default; don't let the reorder
        # pass bump it (its in-memory value must match what's returned). Accumulate
        # across a bulk create so an earlier-created row shifted by a later create
        # is also left alone (its response object carries the default version).
        self._reorder_bump_exclude_pks.add(instance.pk)
        ops = self._update_tree_position(instance, left_sibling_uuid)
        self.add_deferred_operations(ops)
        return instance

    def update(self, instance, validated_data):
        # FIXME: Since left_sibling has allow_null=True, we should distinguish whether left_sibling is None because it
        # is not in validated_data or because validated_data['left_sibling'] is None. Sending a PUT request and omitting
        # left_sibling might inadvertently move the node.
        instance = self._cached_instances[instance.uuid]
        left_sibling_uuid = validated_data.pop('left_sibling', None)
        instance = super().update(instance, validated_data)
        # `super().update()` has just persisted any client-submitted `order`.
        # Track that as the row's baseline so `_update_tree_position` emits the
        # write that normalizes it, even when the normalized value happens to
        # equal the load-time one.
        baseline = self._reorder_baseline.get(instance.uuid)
        if baseline is not None:
            self._reorder_baseline[instance.uuid] = (instance.order, baseline[1])
        ops = self._update_tree_position(instance, left_sibling_uuid)
        self.add_deferred_operations(ops)
        return instance

    # The following would make `order` unique only relative to parent, i.e., each first child gets order 0.
    # Unforutnately just ordering by the `order` field then gives unintended results. We'd like instances ordered by
    # DFS.
    # def _update_tree_position(self, instance, left_sibling):
    #     if left_sibling is None:
    #         new_order = 0
    #     else:
    #         new_order = left_sibling.order + 1
    #     # Set instance.order to new_order if this doesn't lead to duplicates; otherwise reorder all siblings
    #     siblings = (instance._meta.model.objects
    #                 .filter(type=instance.type, parent=instance.parent)
    #                 .exclude(id=instance.id))
    #     if siblings.filter(order=new_order).exists():
    #         if left_sibling is None:
    #             left_sibling_seen = True
    #             left_sibling_id = None
    #         else:
    #             left_sibling_seen = False
    #             left_sibling_id = left_sibling.id
    #
    #         for i, child in enumerate(siblings):
    #             child.order = i
    #             if left_sibling_seen:
    #                 child.order += 1
    #             child.save()
    #             if child.id == left_sibling_id:
    #                 left_sibling_seen = True
    #     instance.order = new_order
    #     instance.save()

    def _reorder_descendants(self, node, next_order: int, instance_to_move: M, predecessor) -> int:
        """
        Order descendants consecutively starting at `next_order`.

        Put `node` (including its descendants) before `instance_to_move`, and put
        `instance_to_move` (followed by its descendants) after `predecessor` in the ordering.

        This does not save the instances but instead only sets the fields in the respective element in the dict
        `self._cached_instances`. This dict can be prepared using `self._cache_descendants()`. It can then be used to
        bulk-update the instances.

        Return an order value that can be used for the next node.
        """
        # Make sure that `node` and `instance_to_move` are taken from the cache, otherwise we'll lose the updates
        assert node is self._cached_instances[node.uuid]
        assert instance_to_move is self._cached_instances[instance_to_move.uuid]

        instance_to_move_uuid = instance_to_move.uuid
        predecessor_uuid = predecessor.uuid if predecessor is not None else None

        node.order = next_order
        next_order += 1

        if node.uuid == predecessor_uuid:
            # Put instance_to_move after node (it is either a child or a sibling)
            next_order = self._reorder_descendants(instance_to_move, next_order, instance_to_move, predecessor)

        if hasattr(node, 'children'):
            # We can't use `node.children` because the children might be different due to changes that are only in
            # `self._cached_instances` at this point
            children = [
                n
                for uuid, n in self._cached_instances.items()
                if getattr(n, 'parent', None) == node and uuid != instance_to_move_uuid
            ]
            children = sorted(children, key=lambda child: child.order)  # FIXME: Could be optimized (keep cache sorted)
            for child in children:
                next_order = self._reorder_descendants(child, next_order, instance_to_move, predecessor)
        return next_order

    def _update_tree_position(self, instance, left_sibling_uuid: UUID | None) -> list[tuple[Any, ...]]:
        # When changing the `order` value of instance, we also need to change it for all its descendants, potentially
        # leading to new collisions, so we just reorder everything here

        # Model may or may not have parent field
        parent = getattr(instance, 'parent', None)
        if parent:
            assert parent == self._cached_instances[parent.uuid]
            parent = self._cached_instances[parent.uuid]

        # New predecessor of instance in ordering, not necessarily a sibling of instance
        if left_sibling_uuid is None:
            predecessor = parent
        else:
            left_sibling = self._cached_instances[left_sibling_uuid]
            predecessor = left_sibling

        order = 0
        if left_sibling_uuid is None and parent is None:
            # instance gets order 0
            order = self._reorder_descendants(instance, order, instance, predecessor)

        siblings = [
            node for node in self._cached_instances.values() if node != instance and getattr(node, 'parent', None) == parent
        ]
        siblings = sorted(siblings, key=lambda node: node.order)  # FIXME: Could be optimized (keep cache sorted)
        for node in siblings:
            order = self._reorder_descendants(node, order, instance, predecessor)

        # A reorder is a real write to every shifted row, but its `order` is
        # persisted via bulk_update (not save()), so the shifted rows need their
        # optimistic-concurrency `version` bumped too — otherwise a concurrent
        # stale write to a merely-shifted sibling would slip past the 409 check.
        # Bump them with an atomic `F('version') + 1` (which also row-locks): it
        # increments the *current* DB value, so it can neither regress the token
        # nor collide with a concurrent direct edit's bump — closing the window a
        # load-time `baseline + 1` write would leave open. Rows already handled by
        # the payload path (CAS pre-pass + save(), or a freshly-created row) are
        # excluded so they aren't double-bumped, and each row is bumped at most
        # once per request even though `_update_tree_position` runs per edited row.
        to_bump = [
            node.pk
            for node in self._cached_instances.values()
            if (baseline := self._reorder_baseline.get(node.uuid)) is not None
            and baseline[1] is not None  # model has a `version` token
            and node.order != baseline[0]  # order actually changed
            and node.pk not in self._reorder_bump_exclude_pks
            and node.pk not in self._reorder_bumped_pks
        ]
        if to_bump:
            self._reorder_bumped_pks.update(to_bump)
            type(instance)._base_manager.filter(pk__in=to_bump).update(version=F('version') + 1, updated_at=timezone.now())
        # Only emit an `order` write for rows that actually moved. In the immediate
        # (non-bulk detail) path these ops run as full `Action.save()` calls, which
        # bump `version`/`updated_at`; emitting an op for an unmoved sibling would
        # make an untouched row look modified and spuriously 409 a concurrent grid
        # save. (In the bulk path the ops feed `bulk_update(['order'])`, which never
        # touches `version`, so there it is a harmless optimisation.)
        #
        # A row that already has a write queued this request is always re-emitted:
        # in a bulk create each row refreshes `_cached_instances` (and the baseline)
        # from the database before the queued writes run, and the deferred writes
        # are merged keeping the latest instance per row. Skipping a row because
        # it matches its refreshed baseline would let its stale earlier write win.
        ops = [
            ('update', node, ['order'])
            for node in self._cached_instances.values()
            if (baseline := self._reorder_baseline.get(node.uuid)) is None
            or node.order != baseline[0]
            or node.uuid in self._reorder_written_uuids
        ]
        self._reorder_written_uuids.update(node.uuid for _, node, _ in ops)
        return ops

    def _cache_descendants(self, node) -> None:
        """Add instance `node` and all its descendants to the dict `self._cached_instances`."""
        assert self._cached_instances.get(node.uuid, node) == node
        self._cached_instances[node.uuid] = node
        if hasattr(node, 'children'):
            for child in node.children.all():
                self._cache_descendants(child)


class ConcurrentModificationError(exceptions.APIException):
    """
    Raised when an action update targets a row that changed since the client read it.

    This is the optimistic-concurrency conflict signal. It surfaces as HTTP 409
    so the grid editor can re-sync the affected rows instead of silently
    overwriting (or crashing on) a concurrent edit.
    """

    status_code = status.HTTP_409_CONFLICT
    default_code = 'concurrent_modification'
    # Translators: no word for "action" on purpose, as plans use their own word.
    default_detail = _('Some of the edited items were modified by someone else. Please reload the latest version and try again.')

    def __init__(self, conflicting_ids: list[int]):
        super().__init__(
            {
                'detail': self.default_detail,
                'code': self.default_code,
                # Stringify: DRF coerces error-detail scalars to strings anyway, so
                # this matches the wire format while satisfying the typed `detail`.
                'conflicting_ids': [str(pk) for pk in conflicting_ids],
            },
        )


class ActionSerializer(  # type: ignore[misc]
    RichTextEditorCompatSerializerMixin,
    ModelWithAttributesSerializerMixin[Action],
    NonTreebeardModelWithTreePositionSerializerMixin[Action],
    BulkSerializerValidationInstanceMixin[Action],
    PlanRelatedModelSerializer[Action],
):
    _read_only_lookup: tuple[set[int], set[int] | None]

    uuid = serializers.UUIDField(required=False)
    # `updated_at` is a display-only "last modified" timestamp; the server stamps
    # it (in `Action.save()`) and never accepts a client value.
    updated_at = serializers.DateTimeField(read_only=True)
    # Writable so the client's last-seen version can be used as an
    # optimistic-concurrency token. An integer counter (not a timestamp) so the
    # conflict check can't be defeated by sub-millisecond precision loss when
    # the value round-trips through a JS client. The server always bumps the next
    # value itself (in `Action.save()`), never trusting the client's; this field
    # is only the client's last-seen baseline for the conflict check (see
    # `_lock_and_check_versions`).
    version = serializers.IntegerField(required=False)
    categories = ActionCategoriesSerializer(required=False)
    # Translators: no word for "action" on purpose, as plans use their own word.
    responsible_parties = ActionResponsiblePartySerializer(required=False, label=_('Responsible parties'))
    contact_persons = ActionContactPersonSerializer(required=False, label=_('Contact persons'))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        must_generate_identifiers = not self.plan.features.has_action_identifiers
        if must_generate_identifiers:
            actions_data = getattr(self, 'initial_data', [])
            if not isinstance(actions_data, list):
                actions_data = [actions_data]
            for action_data in actions_data:
                if not action_data.get('identifier'):
                    # Duplicates Action.generate_identifier, but validation runs before we create an Action instance, so
                    # to avoid an error when we omit an identifier, we need to do it here
                    action_data['identifier'] = generate_identifier(self.plan.actions.all(), 'a', 'identifier')

    def get_fields(self):
        fields = super().get_fields()
        request: Request | None = self.context.get('request')
        user = None
        if request is not None:
            user = user_or_none(request.user)

        if user is None or (not user.is_superuser and not user.is_general_admin_for_plan(self.plan)):
            # Remove fields that are only for admins
            del fields['internal_notes']
            del fields['internal_admin_notes']

        if not self.plan.features.enable_community_engagement:
            fields.pop('pledges', None)

        if not self.plan.features.has_action_primary_orgs:
            fields.pop('primary_org', None)

        if user is not None:
            fields['modifiable_by_user'] = serializers.SerializerMethodField()
            fields['read_only_reason'] = serializers.SerializerMethodField()

        return fields

    def _get_read_only_lookup(self) -> tuple[set[int], set[int] | None] | None:
        """
        Return the IDs of the actions the user may modify and, on a moderated plan, of those they may publish.

        The table editor asks for every row, so this is computed once per serializer from the view's queryset.
        """
        if hasattr(self, '_read_only_lookup'):
            return self._read_only_lookup
        request: Request | None = self.context.get('request')
        view = self.context.get('view')
        user = user_or_none(request.user) if request is not None else None
        if user is None or view is None:
            return None
        actions: ActionQuerySet = view.get_queryset()
        modifiable = set(actions.modifiable_by(user).without_merged_unless_admin(user).values_list('pk', flat=True))
        publishable = None
        if self.plan.features.enable_moderation_workflow:
            publishable = set(actions.publishable_by(user).values_list('pk', flat=True))
        self._read_only_lookup = (modifiable, publishable)
        return self._read_only_lookup

    def _get_read_only_reason(self, action: Action) -> ActionReadOnlyReason | None:
        """Tell why the user may not edit `action` here; the counterpart of `User.get_action_read_only_reason()`."""
        lookup = self._get_read_only_lookup()
        if lookup is None:
            return ActionReadOnlyReason.NOT_PERMITTED
        modifiable, publishable = lookup
        if action.pk not in modifiable:
            return ActionReadOnlyReason.NOT_PERMITTED
        if publishable is not None and action.pk not in publishable:
            return ActionReadOnlyReason.NEEDS_MODERATION
        if action.has_unpublished_changes:
            return ActionReadOnlyReason.PENDING_DRAFT
        return None

    def get_modifiable_by_user(self, action: Action) -> bool:
        return self._get_read_only_reason(action) is None

    @extend_schema_field(serializers.ChoiceField(choices=[r.value for r in ActionReadOnlyReason], allow_null=True))
    def get_read_only_reason(self, action: Action) -> str | None:
        reason = self._get_read_only_reason(action)
        return None if reason is None else reason.value

    def to_representation(self, value):
        self.context['_current_instance'] = value
        return super().to_representation(value)

    def build_field(self, field_name, info, model_class, nested_depth):
        field_class, field_kwargs = super().build_field(field_name, info, model_class, nested_depth)
        if field_name in ('status', 'implementation_phase', 'decision_level'):
            field_kwargs['queryset'] = field_kwargs['queryset'].filter(plan=self.plan)
        elif field_name == 'primary_org':
            # The primary org stays optional even when the plan has the feature, as it is in the
            # admin edit form; otherwise grid edits of actions without one fail.
            if self.plan.features.has_action_primary_orgs:
                field_kwargs['queryset'] = Organization.objects.qs.available_for_plan(self.plan)
            else:
                field_kwargs['queryset'] = Organization.objects.none()

        return field_class, field_kwargs

    def validate(self, data):
        data = super().validate(data)
        self._validate_dates(data)
        return data

    def _validate_dates(self, data: dict[str, Any]) -> None:
        """
        Check that the end date is not before the start date, but only if this save changes one of them.

        A date missing from `data` (in a partial update) is taken from the stored action.
        """
        action = self._instance
        date_fields = ('start_date', 'end_date')
        stored = {name: getattr(action, name) if action is not None else None for name in date_fields}
        if not any(name in data and data[name] != stored[name] for name in date_fields):
            return
        values = {name: data.get(name, stored[name]) for name in date_fields}
        error = get_action_dates_error(values['start_date'], values['end_date'])
        if error is None:
            return
        field_name = 'end_date' if 'end_date' in data else 'start_date'
        raise serializers.ValidationError({field_name: error})

    def validate_identifier(self, value):
        if not self.plan.features.has_action_identifiers:
            return value

        if not value:
            raise serializers.ValidationError(_('Identifier must be set'))

        qs = self.plan.actions.filter(identifier=value)
        if self._instance is not None:
            qs = qs.exclude(pk=self._instance.pk)
        if qs.exists():
            raise serializers.ValidationError(_('Identifier already exists'))

        self.context.setdefault('seen_identifiers', [])
        if value in self.context['seen_identifiers']:
            raise serializers.ValidationError(_('Identifier already exists'))
        self.context['seen_identifiers'].append(value)
        return value

    def _roles_violating_edit_permissions[Role](
        self,
        value: list[dict[str, Any]],
        fk_name: str,
        get_existing_objects: Callable[[Action], QuerySet],
        get_editable_roles: Callable[[Action, User], Iterable[Role]],
    ) -> list[Role]:
        request: Request | None = self.context.get('request')
        action = self._instance
        if request is None or action is None:
            return []
        assert isinstance(action, Action)
        user = user_or_none(request.user)
        if user is None:
            return []
        existing_objects_by_role: dict[Role, list[Model]] = {}
        for obj in get_existing_objects(action):
            existing_related_obj = getattr(obj, fk_name)
            existing_objects_by_role.setdefault(obj.role, []).append(existing_related_obj)
        new_objects_by_role: dict[Role, list[Model]] = {}
        for d in value:
            new_objects_by_role.setdefault(d['role'], []).append(d[fk_name])
        roles_with_changes = [
            role
            for role in existing_objects_by_role.keys() | new_objects_by_role.keys()
            if set(existing_objects_by_role.get(role, [])) != set(new_objects_by_role.get(role, []))
        ]
        editable_roles = get_editable_roles(action, user)
        return [role for role in roles_with_changes if role not in editable_roles]

    def _get_editable_roles_with_customization[Role](
        self,
        action: Action,
        user: User,
        field_name: str,
        get_user_editable_roles: Callable[[User, Action], Iterable[Role]],
    ) -> Iterable[Role]:
        """Get editable roles, respecting BuiltInFieldCustomization restrictions."""
        try:
            customization = BuiltInFieldCustomization.objects.get(
                plan=self.plan,
                content_type=ContentType.objects.get_for_model(Action),
                field_name=field_name,
            )
            is_editable = customization.is_instance_editable_by(user, self.plan, action)
        except BuiltInFieldCustomization.DoesNotExist:
            is_editable = True
        if is_editable:
            return get_user_editable_roles(user, action)
        return []

    def validate_contact_persons(self, value):
        violating_roles = self._roles_violating_edit_permissions(
            value=value,
            fk_name='person',
            get_existing_objects=lambda action: action.contact_persons.all(),
            get_editable_roles=lambda action, user: self._get_editable_roles_with_customization(
                action,
                user,
                'contact_persons',
                lambda u, a: u.get_editable_contact_person_roles(a),
            ),
        )
        if violating_roles:
            raise serializers.ValidationError(
                # Translators: no word for "action" on purpose, as plans use their own word.
                _('You do not have permission to change contact persons with role "%(role)s" on "%(action)s".')
                % {'role': violating_roles[0], 'action': self._instance}
            )
        return value

    def validate_responsible_parties(self, value):
        violating_roles = self._roles_violating_edit_permissions(
            value=value,
            fk_name='organization',
            get_existing_objects=lambda action: action.responsible_parties.all(),
            get_editable_roles=lambda action, user: self._get_editable_roles_with_customization(
                action,
                user,
                'responsible_parties',
                lambda u, a: u.get_editable_responsible_party_roles(a),
            ),
        )
        if violating_roles:
            raise serializers.ValidationError(
                # Translators: no word for "action" on purpose, as plans use their own word.
                _('You do not have permission to change responsible parties with role "%(role)s" on "%(action)s".')
                % {'role': violating_roles[0], 'action': self._instance}
            )
        return value

    def create(self, validated_data: dict):
        validated_data['plan'] = self.plan
        validated_data['order_on_create'] = validated_data.get('order')
        # `version` is only meaningful as an optimistic-lock token on updates; a
        # new row starts at the model default.
        validated_data.pop('version', None)
        categories = validated_data.pop('categories', None)
        responsible_parties = validated_data.pop('responsible_parties', None)
        contact_persons = validated_data.pop('contact_persons', None)
        instance = super().create(validated_data)
        if categories is not None:
            cast('Any', self.fields['categories']).update(instance, categories)
        if responsible_parties is not None:
            cast('Any', self.fields['responsible_parties']).update(instance, responsible_parties)
        if contact_persons is not None:
            cast('Any', self.fields['contact_persons']).update(instance, contact_persons)
        instance._prefetched_objects_cache = {}
        if self.parent is None:
            self.initialize_cache_context()
        return instance

    def lock_rows_for_optimistic_update(self, rows: list[tuple[Action, dict[str, Any]]]) -> None:
        """
        Optimistic-concurrency pre-pass for bulk updates.

        Called by ``BulkListSerializer`` before the per-row update loop. Locks
        every target row and rejects the whole batch (HTTP 409) if any row's
        version has moved since the client read it.
        """
        self._lock_and_check_versions(rows)

    def get_extra_response_rows(self) -> list[dict[str, Any]]:
        """
        Rows to append to a bulk response beyond the ones the client submitted.

        A reorder bumps the ``version`` of shifted *sibling* rows that weren't in
        the request body (see ``_update_tree_position``). Those rows aren't in the
        serialized response, so without this the client would keep their old token
        and 409 against its own successful reorder on the next edit. We return
        their fresh token fields (read back from the DB, since the bump is an
        ``F()`` expression that doesn't touch the in-memory instances) so the
        client can refresh its baseline for them.

        Each row also carries ``previous_version``, the token just before this
        request's bump. The client must adopt the new token only if its own
        token equals ``previous_version``; otherwise someone else edited the row
        after the client loaded it, and promoting the client's stale contents to
        the latest token would let its next edit silently overwrite that change.
        ``version - 1`` is exact: each shifted row is bumped at most once per
        request (``_reorder_bumped_pks``), and the ``F()`` update row-locks it
        until this request's transaction commits.
        """
        pks = getattr(self, '_reorder_bumped_pks', None)
        if not pks:
            return []
        rows = self.Meta.model._base_manager.filter(pk__in=pks).values('uuid', 'version', 'updated_at')
        return [
            {
                'uuid': str(row['uuid']),
                'version': row['version'],
                'previous_version': row['version'] - 1,
                'updated_at': row['updated_at'].isoformat() if row['updated_at'] is not None else None,
            }
            for row in rows
        ]

    def _lock_and_check_versions(self, rows: list[tuple[Action, dict[str, Any]]]) -> None:
        """
        Lock each row and reject the batch if any ``version`` token is stale.

        Each conditional ``UPDATE`` both detects a stale write (zero rows matched
        → the version moved) and takes the row lock that serialises concurrent
        writers, so the losing request bails out with a 409 before it can create
        a duplicate attribute. The token itself is advanced by ``Action.save()``
        (an atomic ``F('version') + 1``), which runs per row after this pre-pass
        while the lock is still held; keeping the bump there means every write
        path — grid and non-grid alike — advances the token by exactly one.

        A row whose payload carries no ``version`` (e.g. a non-grid API client)
        is saved without a concurrency check, matching the previous behaviour.
        """
        # Payload rows get their `version` bumped by `save()`; exclude them from
        # the reorder pass's atomic bump so a moved row isn't double-counted
        # (see `_update_tree_position`).
        self._reorder_bump_exclude_pks = {instance.pk for instance, _ in rows}
        model = self.Meta.model
        conflicting_ids: list[int] = []
        # Lock in a deterministic (pk) order so overlapping batches touching the
        # same rows can't deadlock by acquiring locks in opposite orders.
        for instance, data in sorted(rows, key=lambda row: row[0].pk):
            expected_version = data.get('version')
            if expected_version is None:
                continue
            # Conditional UPDATE with no value change: it both detects a stale
            # write (zero rows matched -> the version moved) and takes the row lock
            # that serialises concurrent writers. The lock is held until the
            # request transaction commits (ATOMIC_REQUESTS), so the losing writer
            # blocks here and, once the winner commits its bump, re-evaluates the
            # `version=expected_version` filter against the new value, matches
            # nothing and is reported as a conflict. The actual token bump is done
            # by `Action.save()` (atomic `F('version') + 1`), which runs per row
            # after this pre-pass while still holding the lock — so we deliberately
            # don't bump here, to keep the token advancing by exactly one per edit.
            locked = model._base_manager.filter(pk=instance.pk, version=expected_version).update(version=expected_version)
            if not locked:
                conflicting_ids.append(instance.pk)
        if conflicting_ids:
            raise ConcurrentModificationError(conflicting_ids)

    def update(self, instance, validated_data):
        categories = validated_data.pop('categories', None)
        responsible_parties = validated_data.pop('responsible_parties', None)
        contact_persons = validated_data.pop('contact_persons', None)
        validated_data.pop('plan', None)
        if self.parent is None:
            # Single-object update. In the bulk path the list serializer's
            # pre-pass (`lock_rows_for_optimistic_update`) has already locked and
            # version-checked the row.
            self._lock_and_check_versions([(instance, validated_data)])
        instance = super().update(instance, validated_data)
        if categories is not None:
            cast('Any', self.fields['categories']).update(instance, categories)
        if responsible_parties is not None:
            cast('Any', self.fields['responsible_parties']).update(instance, responsible_parties)
        if contact_persons is not None:
            cast('Any', self.fields['contact_persons']).update(instance, contact_persons)
        instance._prefetched_objects_cache = {}
        if self.parent is None:
            self.initialize_cache_context()
        return instance

    class Meta:
        model = Action
        list_serializer_class = BulkListSerializer
        fields = public_fields(
            Action,
            add_fields=[
                'internal_notes',
                'internal_admin_notes',
                'visibility',
                'visibility_display',
                'version',
            ],
            remove_fields=[
                'impact',
                'status_updates',
                'monitoring_quality_points',
                'image',
                'tasks',
                'links',
                'related_indicators',
                'indicators',
                'impact_groups',
                'merged_actions',
                'superseded_actions',
                'dependent_relationships',
                'copies',
            ],
        )
        read_only_fields = ['plan']


class PlanRelatedSerializer(Protocol):
    kwargs: dict[str, Any]
    get_serializer_context: Callable

    def get_plan(self) -> Plan: ...


class ViewSetWithPlanContext:
    def get_plan(self: PlanRelatedSerializer):
        plan_pk = self.kwargs.get('plan_pk')
        if plan_pk is None:
            return None
        try:
            return Plan.objects.get(pk=plan_pk)
        except Plan.DoesNotExist:
            raise exceptions.NotFound(detail='Plan not found') from None

    def get_serializer_context(self: PlanRelatedSerializer):
        context = super().get_serializer_context()
        plan = self.get_plan()
        if plan is None:
            return context
        context.update({'plan': plan})
        return context


class AuditLoggingBulkModelViewSet[M: PlanScopedModel](BulkModelViewSet[M], ABC):
    """BulkModelViewSet with automatic audit logging for create/update/delete operations."""

    @abstractmethod
    def get_plan(self) -> Plan | None: ...

    def _log_action(self, instance: M | list[M], action_name: str) -> None:
        """Log an action for an instance or list of instances."""
        from wagtail.log_actions import registry

        plan: Plan | None = self.get_plan()
        if plan is None:
            user = user_or_none(self.request.user)
            if user is None:
                raise exceptions.PermissionDenied()
            plan = user.get_active_admin_plan()

        registry.scan_for_actions()
        log_manager = PlanScopedModelLogEntry.objects
        user = user_or_bust(self.request.user)
        if isinstance(instance, list):
            log_manager.log_bulk_action(
                plan,
                instances=instance,
                action=action_name,
                user=user,
                uuid=uuid.uuid4(),
                content_changed=True,
            )
        else:
            log_manager.log_action(
                instance,
                action_name,
                user=user,
                uuid=uuid.uuid4(),
                content_changed=True,
            )

    def perform_create(self, serializer: serializers.BaseSerializer[M]):
        super().perform_create(serializer)
        instance = serializer.instance
        if instance is None:
            return
        self._log_action(instance, 'wagtail.create')

    def perform_update(self, serializer: serializers.BaseSerializer[M]):
        super().perform_update(serializer)
        instance = serializer.instance
        if instance is None:
            return
        self._log_action(instance, 'wagtail.edit')

    def perform_destroy(self, instance: M):
        self._log_action(instance, 'wagtail.delete')
        super().perform_destroy(instance)


PLAN_QUERY_PARAMETER = OpenApiParameter(
    name='plan',
    type=OpenApiTypes.STR,
    location=OpenApiParameter.QUERY,
    required=True,
    description='Identifier of the plan the request is made for',
)


class RequiredPlanQueryParamMixin(APIView):
    """
    Tie every request to the plan named in the mandatory `plan` query parameter.

    For top-level endpoints whose model is shared between plans rather than owned by one.
    Such a model has no plan of its own to check a caller against, so without a plan in the
    request there is nothing to authorize, and the endpoint would have to serve every row.
    Hence the parameter is required for every method, on list and detail routes alike, and
    the caller must have a role in that plan.

    Viewsets using this must build their queryset from `get_plan()`.
    """

    _plan: Plan

    def get_plan(self) -> Plan:
        if hasattr(self, '_plan'):
            return self._plan
        plan_identifier = self.request.query_params.get('plan', None)
        if plan_identifier is None:
            raise exceptions.ValidationError({'plan': ['This query parameter is required.']})
        # A plan the caller may not see is reported like one that does not exist.
        user = self.request.user or AnonymousUser()
        plan = Plan.objects.get_queryset().visible_for_user(user).filter(identifier=plan_identifier).first()
        if plan is None:
            raise exceptions.NotFound(detail='Plan not found')
        self._plan = plan
        return plan

    def user_is_authorized_for_plan(self, plan: Plan) -> bool:
        user = user_or_none(self.request.user)
        return (
            user is not None
            and user.is_authenticated
            and (
                user.is_general_admin_for_plan(plan)
                or user.is_contact_person_in_plan(plan)
                or user.is_organization_admin_in_plan(plan)
            )
        )

    @override
    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        super().initial(request, *args, **kwargs)
        if not self.user_is_authorized_for_plan(self.get_plan()):
            raise exceptions.PermissionDenied(detail='Not authorized')


@extend_schema(
    tags=['action'],
)
class ActionViewSet(ViewSetWithPlanContext, HandleProtectedErrorMixin, AuditLoggingBulkModelViewSet[Action]):
    serializer_class = ActionSerializer

    def get_permissions(self):
        if self.action == 'list':
            return [AnonReadOnly()]
        return [ActionPermission()]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            # Called during schema generation
            return Action.objects.none()
        plan_pk = self.kwargs['plan_pk']
        plan = PlanViewSet.get_visible_plan(self.request, plan_pk)
        self.plan = plan
        # For caching reasons, we must query the actions through the
        # plan so all of the actions share the same Plan instance
        return plan.actions.all().prefetch_related(
            'schedule',
            'categories',
            'contact_persons',
            'responsible_parties',
            'related_actions',
        )


plan_router.register(
    'actions',
    ActionViewSet,
    basename='action',
)


@register_view
class ActionStatusViewSet(viewsets.ModelViewSet[ActionStatus]):
    queryset = ActionStatus.objects.all()
    serializer_class = ActionStatusSerializer
    filterset_fields = {
        'plan': ('exact',),
        'plan__identifier': ('exact',),
    }


class ActionDecisionLevelSerializer(serializers.HyperlinkedModelSerializer[ActionDecisionLevel]):
    class Meta:
        model = ActionDecisionLevel
        fields = '__all__'


@register_view
class ActionDecisionLevelViewSet(viewsets.ModelViewSet[ActionDecisionLevel]):
    queryset = ActionDecisionLevel.objects.all()
    serializer_class = ActionDecisionLevelSerializer
    filterset_fields = {
        'plan': ('exact',),
        'plan__identifier': ('exact',),
    }


class CategoryTypeSerializer(serializers.HyperlinkedModelSerializer[CategoryType]):
    class Meta:
        model = CategoryType
        fields = '__all__'


class CategoryPermission(WatchObjectPermissions):
    model = Category

    @override
    def check_permission(self, perm: str, user: User, view: View, obj: Model | None = None) -> bool:
        category_type_pk = view.kwargs.get('category_type_pk')
        try:
            category_type = CategoryType.objects.get(id=category_type_pk)
        except CategoryType.DoesNotExist as e:
            raise exceptions.NotFound(detail='Category type not found') from e
        match perm:
            case 'actions.change_category':
                assert obj is None or isinstance(obj, Category)
                return user.can_modify_category(category=obj)
            case 'actions.add_category':
                assert obj is None
                return user.can_create_category(category_type=category_type)
            case 'actions.delete_category':
                # For now we don't have object-specific delete permissions
                return user.can_delete_category(category_type=category_type)
            case _:
                return False


class CategoryTypeViewSet(viewsets.ModelViewSet[CategoryType]):
    queryset = CategoryType.objects.all()
    serializer_class = CategoryTypeSerializer

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            # Called during schema generation
            return CategoryType.objects.none()
        plan = PlanViewSet.get_visible_plan(self.request, self.kwargs['plan_pk'])
        return CategoryType.objects.filter(plan=plan).prefetch_related('categories')


plan_router.register(
    'category-types',
    CategoryTypeViewSet,
    basename='category-type',
)
category_type_router = NestedBulkRouter(plan_router, 'category-types', lookup='category_type')
all_routers.append(category_type_router)


class NonTreebeardParentUUIDField(serializers.Field):
    def get_attribute(self, instance):
        return instance.parent

    def to_representation(self, value):
        if value is None:
            return None
        return str(value.uuid)

    def to_internal_value(self, data):
        return UUID(data)


class CategorySerializer(  # type: ignore[misc]
    ModelWithAttributesSerializerMixin[Category],
    NonTreebeardModelWithTreePositionSerializerMixin[Category],
    BulkSerializerValidationInstanceMixin[Category],
    serializers.ModelSerializer[Category],
):
    parent = NonTreebeardParentUUIDField(allow_null=True, required=False)  # type: ignore[assignment]  # pyright: ignore[reportAssignmentType]
    uuid = serializers.UUIDField(required=False)

    def __init__(self, *args, **kwargs):
        # TODO: Refactor duplicated code from aplans.rest_api.PlanRelatedModelSerializer
        self.category_type = kwargs.pop('category_type', None)
        if not self.category_type:
            context = kwargs.get('context')
            if context is not None:
                view = context['view']
                if getattr(view, 'swagger_fake_view', False):
                    # Called during schema generation
                    assert 'category_type_pk' not in view.kwargs
                    self.category_type = CategoryType.objects.first()
                else:
                    category_type_pk = view.kwargs['category_type_pk']
                    category_type = CategoryType.objects.filter(pk=category_type_pk).first()
                    if category_type is None:
                        raise exceptions.NotFound('Category type not found')
                    self.category_type = category_type
            else:
                # Probably called during schema generation
                self.category_type = CategoryType.objects.first()
        super().__init__(*args, **kwargs)

    def get_attribute_types_for_plan(self, plan: Plan) -> Sequence[AttributeTypeWrapper[Any]]:
        # Only the attribute types of this category type apply, not those of the plan's other category types
        attribute_types = super().get_attribute_types_for_plan(plan)
        if self.category_type is None:
            return attribute_types
        return [at for at in attribute_types if at.instance.scope_id == self.category_type.pk]

    def create(self, validated_data: dict[str, Any]) -> Category:
        validated_data['type'] = self.category_type
        validated_data['order_on_create'] = validated_data.get('order')
        if validated_data['parent']:
            validated_data['parent'] = Category.objects.get(uuid=validated_data['parent'])
        instance = super().create(validated_data)
        return instance

    def update(self, instance, validated_data):
        if validated_data['parent']:
            validated_data['parent'] = Category.objects.get(uuid=validated_data['parent'])
        instance = super().update(instance, validated_data)
        # We might want to do some stuff with related objects here
        return instance

    def validate_identifier(self, value):
        if not value:
            raise serializers.ValidationError(_('Identifier must be set'))

        qs = Category.objects.filter(type=self.category_type, identifier=value)
        if self._instance is not None:
            qs = qs.exclude(pk=self._instance.pk)
        if qs.exists():
            raise serializers.ValidationError(_('Identifier already exists'))

        return value

    class Meta:
        model = Category
        list_serializer_class = BulkListSerializer
        fields = public_fields(
            Category,
            remove_fields=['category_pages', 'children', 'indicators', 'level', 'order'],
        )
        read_only_fields = ['type']


@extend_schema(
    # Get rid of some warnings
    parameters=[
        OpenApiParameter(name='plan_id', type=OpenApiTypes.STR, location=OpenApiParameter.PATH),
        OpenApiParameter(name='category_type_id', type=OpenApiTypes.STR, location=OpenApiParameter.PATH),
    ],
)
class CategoryViewSet(ViewSetWithPlanContext, HandleProtectedErrorMixin, AuditLoggingBulkModelViewSet[Category]):
    serializer_class = CategorySerializer

    def get_permissions(self):
        if self.action == 'list':
            return [AnonReadOnly()]
        return [CategoryPermission()]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            # Called during schema generation
            return Category.objects.none()
        category_type_pk = self.kwargs['category_type_pk']
        return Category.objects.filter(type=category_type_pk).select_related('type')

    def bulk_update(self, request, *args, **kwargs):
        result = super().bulk_update(request, *args, **kwargs)
        post_reorder_categories(sender=None, queryset=self.get_queryset())
        return result


category_type_router.register('categories', CategoryViewSet, basename='category')


class OrganizationPermission(WatchObjectPermissions):
    model = Organization

    @override
    def check_permission(self, perm: str, user: User, view: APIView, obj: Model | None = None) -> bool:
        # Every write needs a general admin of the plan the request names. Being one of some
        # other plan is not enough, which is all the checks below would establish on their own.
        assert isinstance(view, RequiredPlanQueryParamMixin)
        if not user.is_general_admin_for_plan(view.get_plan()):
            return False
        match perm:
            case 'orgs.change_organization':
                if obj is None:
                    return permissions.DjangoModelPermissions.has_permission(self, view.request, view)
                assert isinstance(obj, Organization)
                return user.can_modify_organization(organization=obj)
            case 'orgs.add_organization':
                assert obj is None
                return user.can_create_organization()
            case 'orgs.delete_organization':
                # For now we don't have object-specific delete permissions
                return user.can_delete_organization()
        return False


class OrganizationSerializer(  # type: ignore[misc]
    RichTextEditorCompatSerializerMixin,
    TreebeardModelSerializerMixin[Organization],
    serializers.ModelSerializer[Organization],
):
    uuid = serializers.UUIDField(required=False)

    class Meta:
        model = Organization
        list_serializer_class = BulkListSerializer
        fields: ClassVar = public_fields(Organization)
        extra_kwargs: ClassVar = {
            # Allow omitting primary_language since it
            # can then be taken from the plan
            'primary_language': {'required': False},
        }

    def create(self, validated_data):
        plan: Plan = self.context['plan']
        if not validated_data.get('primary_language'):
            validated_data['primary_language'] = plan.primary_language
        instance = super().create(validated_data)
        plan.related_organizations.add(instance)
        return instance


@register_view
@extend_schema(parameters=[PLAN_QUERY_PARAMETER])
class OrganizationViewSet(RequiredPlanQueryParamMixin, HandleProtectedErrorMixin, AuditLoggingBulkModelViewSet[Organization]):
    queryset = Organization.objects.all()
    serializer_class = OrganizationSerializer
    permission_classes = (OrganizationPermission,)
    filterset_fields = {
        'name': ('exact', 'in'),
    }

    # This view set is not registered with a "bulk router" (see BulkRouter or NestedBulkRouter), so we need to define
    # patch and put ourselves
    def patch(self, request, *args, **kwargs):
        return self.partial_bulk_update(request, *args, **kwargs)

    def put(self, request, *args, **kwargs):
        return self.bulk_update(request, *args, **kwargs)

    def get_serializer_context(self):
        context = dict(super().get_serializer_context())
        if getattr(self, 'swagger_fake_view', False):
            return context
        plan = self.get_plan()
        user = user_or_none(self.request.user)
        if user is None or not user.is_general_admin_for_plan(plan):
            # Reads are open to everyone with a role in the plan; writes are not.
            if self.request.method not in permissions.SAFE_METHODS:
                raise exceptions.PermissionDenied(detail='Not authorized')
            return context
        context['plan'] = plan
        return context

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Organization.objects.none()
        # Order by `id`, not by the model's default `path`: bulk updates move nodes one at a
        # time, so the paths change while the queryset is being iterated.
        return Organization.objects.qs.available_for_plan(self.get_plan()).order_by('id')


class PersonPermission(WatchObjectPermissions):
    model = Person

    @override
    def check_permission(self, perm: str, user: User, view: View, obj: Model | None = None) -> bool:
        # Writes are authorized against the plan the request names, not the user's active admin plan
        assert isinstance(view, RequiredPlanQueryParamMixin)
        plan = view.get_plan()
        match perm:
            case 'people.add_person':
                assert obj is None
                return user.is_general_admin_for_plan(plan)
            case 'people.change_person' | 'people.delete_person':
                if obj is None:
                    return user.is_general_admin_for_plan(plan)
                assert isinstance(obj, Person)
                return user.can_edit_or_delete_person_within_plan(obj, plan=plan)
        return False


class PersonSerializer(BasePersonSerializer):
    _plan_organization_ids: set[int]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.context.get('authorized_for_plan') is None:
            self.fields.pop('email')

    def validate_organization(self, value: Organization) -> Organization:
        # A person may keep the organization they already have, but can only be placed in one of the plan's
        if self._instance is not None and self._instance.organization_id == value.pk:
            return value
        if not hasattr(self, '_plan_organization_ids'):
            plan: Plan = self.context['authorized_for_plan']
            self._plan_organization_ids = set(Organization.objects.qs.available_for_plan(plan).values_list('id', flat=True))
        if value.pk not in self._plan_organization_ids:
            raise serializers.ValidationError(_('The organization is not available for the plan'))
        return value


@register_view
@extend_schema(parameters=[PLAN_QUERY_PARAMETER])
class PersonViewSet(RequiredPlanQueryParamMixin, AuditLoggingBulkModelViewSet[Person]):
    queryset = Person.objects.get_queryset()
    serializer_class = PersonSerializer
    permission_classes = (PersonPermission,)

    # This view set is not registered with a "bulk router" (see BulkRouter or NestedBulkRouter), so we need to define
    # patch and put ourselves
    def patch(self, request, *args, **kwargs):
        return self.partial_bulk_update(request, *args, **kwargs)

    def put(self, request, *args, **kwargs):
        return self.bulk_update(request, *args, **kwargs)

    def perform_destroy(self, instance):
        # Log the deletion before actually deleting
        self._log_action(instance, 'wagtail.delete')
        # FIXME: Duplicated in people.wagtail_admin.PersonDeleteView.delete_action()
        acting_admin_user = self.request.user
        instance.delete_and_deactivate_corresponding_user(acting_admin_user)

    def get_serializer_context(self):
        context = dict(super().get_serializer_context())
        if getattr(self, 'swagger_fake_view', False):
            return context
        # Every caller who gets this far has a role in the plan
        context.update({'authorized_for_plan': self.get_plan()})
        return context

    def get_queryset(self):
        queryset = cast('PersonQuerySet', super().get_queryset())
        if getattr(self, 'swagger_fake_view', False):
            return queryset.none()
        return queryset.available_for_plan(self.get_plan(), include_contact_persons=True)


# FIXME: This is very similar to kausal_common.datasets.api.I18nFieldSerializerMixin
class I18nFieldPlanLanguagesSerializerMixin[M: Model](ModelSerializerMixin[M]):
    """
    Add fields for translated strings to serializers whose context contains a plan.

    This adds a field `<field>_<lang>` for every translatable field `<field>` and every language `<lang>` supported by
    the plan except the primary language (for which there is `<field>`).
    """

    context: dict[str, Any]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        i18n_field = get_i18n_field(self.Meta.model)  # type: ignore[attr-defined]  # pyright: ignore[reportGeneralTypeIssues]
        if not i18n_field:
            return
        plan = self.context.get('plan')
        if getattr(self.context.get('view'), 'swagger_fake_view', False):
            # Called during schema generation
            assert not plan
            # Add field with language suffix for every language known to this app
            languages = get_available_languages()
        else:
            assert isinstance(plan, Plan)
            # Add field with language suffix for every non-primary language supported by the plan
            languages = plan.other_languages
        for source_field in i18n_field.fields:
            if source_field not in self.Meta.fields:  # type: ignore[attr-defined]
                continue
            for lang in languages:
                translated_field = build_localized_fieldname(source_field, lang)
                self.fields[translated_field] = serializers.CharField(  # type: ignore[attr-defined]
                    required=False,
                )


class ActionTaskResponsiblePartySerializer(serializers.ModelSerializer[ActionTaskResponsibleParty]):
    """
    An organization responsible for a task, identified by the organization rather than by the row.

    The name is included because the organization may have left the plan since it was assigned: the task
    keeps it, but the plan's list of organizations no longer has it, so a client could not name it otherwise.
    """

    organization_name = serializers.CharField(source='organization.name', read_only=True)

    class Meta:
        model = ActionTaskResponsibleParty
        fields = ('id', 'organization', 'organization_name')


class ActionTaskContactPersonSerializer(serializers.ModelSerializer[ActionTaskContactPerson]):
    """A person responsible for a task, identified by the person rather than by the row."""

    class Meta:
        model = ActionTaskContactPerson
        fields = ('id', 'person')


TASK_ASSIGNMENT_FIELDS = ('responsible_parties', 'contact_persons')

TASK_ASSIGNMENT_NOT_EDITABLE_MESSAGES = {
    'responsible_parties': _('You do not have permission to change the responsible parties of this task.'),
    'contact_persons': _('You do not have permission to change the contact persons of this task.'),
}

TASK_ASSIGNMENT_UNAVAILABLE_MESSAGES = {
    'responsible_parties': _('Organization %(id)d is not available in this plan.'),
    'contact_persons': _('Person %(id)d is not available in this plan.'),
}


class TaskAssignmentsField(serializers.Field):
    """
    One kind of a task's assignments, read as `[{"id": <row id>, <key>: <id>}]`.

    A write takes the same shape and ignores `id`, the id of the join row: what is written is the set of
    organizations or persons, and the rows are created and deleted to match. Reading goes through the
    parent serializer's `get_<field name>()`, which applies the plan's feature, customization and privacy
    settings; whether a write is allowed is up to the parent's `validate()`, which needs the task's action.
    """

    key: ClassVar[str]
    duplicate_message: ClassVar[StrOrPromise]

    def __init__(self, **kwargs):
        kwargs.setdefault('required', False)
        super().__init__(**kwargs)

    def get_attribute(self, instance: ActionTask) -> ActionTask:
        return instance

    def to_representation(self, value: ActionTask) -> list[dict[str, Any]]:
        assert self.field_name is not None
        return getattr(self.parent, f'get_{self.field_name}')(value)

    def to_internal_value(self, data: Any) -> list[int]:
        if not isinstance(data, list):
            raise serializers.ValidationError(_('Expected a list.'))
        target_ids: list[int] = []
        for item in data:
            target_id = item.get(self.key) if isinstance(item, dict) else None
            if not isinstance(target_id, int) or isinstance(target_id, bool):
                raise serializers.ValidationError(
                    _('Expected a list of objects with an integer "%(key)s".') % {'key': self.key},
                )
            if target_id in target_ids:
                raise serializers.ValidationError(self.duplicate_message)
            target_ids.append(target_id)
        return target_ids


@extend_schema_field(ActionTaskResponsiblePartySerializer(many=True))
class TaskResponsiblePartiesField(TaskAssignmentsField):
    key = 'organization'
    duplicate_message = _('Organization occurs multiple times as responsible party')


@extend_schema_field(ActionTaskContactPersonSerializer(many=True))
class TaskContactPersonsField(TaskAssignmentsField):
    key = 'person'
    duplicate_message = _('Person occurs multiple times as contact person')


class ActionTaskSerializer(
    RichTextEditorCompatSerializerMixin,
    I18nFieldPlanLanguagesSerializerMixin[ActionTask],
    BulkSerializerValidationInstanceMixin[ActionTask],
    serializers.ModelSerializer[ActionTask],
):
    """Serializer for the ActionTask model."""

    # Declared explicitly: the generated fields would serialize the primary keys of the join rows, which
    # identify nothing, since those models have no endpoint of their own. The table editor writes back what
    # it read, so a write takes the same shape and ignores the row ids; see `TaskAssignmentsField`.
    # Translators: no word for "action" on purpose, as plans use their own word.
    responsible_parties = TaskResponsiblePartiesField(label=_('Responsible parties'))
    contact_persons = TaskContactPersonsField(label=_('Contact persons'))

    class Meta:
        model = ActionTask
        list_serializer_class = BulkListSerializer
        fields = public_fields(ActionTask)

    def get_responsible_parties(self, obj: ActionTask) -> list[dict[str, Any]]:
        """
        Return the task's responsible organizations, or nothing if the plan lacks the feature.

        An organization that has since left the plan is still named: availability governs what may be
        chosen, not what may be read, and an assignment the admin form deliberately keeps should not
        vanish from the API that reports it. This is what an action's own responsible parties do.
        """
        if not self._serves_assignments(obj, 'responsible_parties'):
            return []
        rows = obj.responsible_parties.all()
        if 'responsible_parties' not in getattr(obj, '_prefetched_objects_cache', {}):
            # Not prefetched with the list, as after a write; fetch the names with the rows.
            rows = rows.select_related('organization')
        return list(ActionTaskResponsiblePartySerializer(rows, many=True).data)

    def _plan_of(self, obj: ActionTask) -> Plan:
        return self.context.get('plan') or obj.action.plan

    def _user(self) -> UserOrAnon:
        request = self.context.get('request')
        return request.user if request is not None else AnonymousUser()

    def _serves_assignments(self, obj: ActionTask, relation_name: str) -> bool:
        """
        Return whether the task's `relation_name` assignments may be shown to the requesting user.

        They may not be if the plan lacks the feature, or if the plan's field customization of the relation
        hides it from the user. The customizations are loaded once per plan rather than once per task.
        """
        plan = self._plan_of(obj)
        if not plan.features.has_action_task_assignees:
            return False
        return BuiltInFieldCustomization.is_field_visible_for(
            self._user(), plan, ActionTask, relation_name, obj.action, self._customizations(plan)
        )

    def _customizations(self, plan: Plan) -> dict[tuple[int, str], BuiltInFieldCustomization]:
        customizations = self._customizations_by_plan.get(plan.pk)
        if customizations is None:
            customizations = BuiltInFieldCustomization.for_plan(plan)
            self._customizations_by_plan[plan.pk] = customizations
        return customizations

    def get_contact_persons(self, obj: ActionTask) -> list[dict[str, Any]]:
        """
        Return the task's contact persons as the plan's privacy setting allows them to be seen.

        This endpoint is readable anonymously, so the check has to be the model's: testing for "do not
        show contact persons" alone would still hand out person ids under "show all information but only
        for authenticated users", for which `PlanFeatures.public_contact_persons` is equally false.

        Someone who may edit the task's action gets them all, as the admin form shows them. The table
        editor writes back what it read, so a redacted list would delete the assignments it left out.
        """
        if not self._serves_assignments(obj, 'contact_persons'):
            return []
        user = user_or_none(self._user())
        if user is not None and user.can_modify_action(obj.action, self._plan_of(obj)):
            rows = list(obj.contact_persons.all())
        else:
            rows = obj.get_redacted_contact_persons(self._user())
        return list(ActionTaskContactPersonSerializer(rows, many=True).data)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._customizations_by_plan: dict[int, dict[tuple[int, str], BuiltInFieldCustomization]] = {}
        self._assignable_ids: dict[tuple[int, str], set[int]] = {}
        plan = self.context.get('plan')
        action_field = self.fields.get('action')
        if plan and action_field:
            assert isinstance(action_field, RelatedField)
            action_field.queryset = Action.objects.filter(plan=plan)

    def validate(self, data):
        data = super().validate(data)
        # Mirror ActionTask.clean() so invalid combinations return a 400 instead of
        # hitting the database check constraint and raising a 500.
        state = data.get('state', getattr(self.instance, 'state', None))
        completed_at = data.get('completed_at', getattr(self.instance, 'completed_at', None))
        if state != ActionTask.COMPLETED and completed_at is not None:
            raise serializers.ValidationError({'completed_at': _('Non-completed tasks cannot have a completion date')})
        if state == ActionTask.COMPLETED and completed_at is None:
            raise serializers.ValidationError({'completed_at': _('Completed tasks must have a completion date')})
        # `_instance`, not `instance`: in a bulk update, `instance` is the whole queryset
        is_continuous = data.get('is_continuous', getattr(self._instance, 'is_continuous', False))
        due_at = data.get('due_at', getattr(self._instance, 'due_at', None))
        if not is_continuous and due_at is None:
            raise serializers.ValidationError({'due_at': TASK_DUE_DATE_REQUIRED_MESSAGE})
        self._validate_completion_date(data)
        for relation_name in TASK_ASSIGNMENT_FIELDS:
            self._validate_assignments(data, relation_name)
        self._check_actions_editable(data)
        return data

    def _check_actions_editable(self, data: dict[str, Any]) -> None:
        """
        Check that the user may edit the task's action live, on create and when the task moves to another action.

        The permission class checks only the action a task already belongs to, which leaves out the action a new
        task is created on or an existing one is moved to.
        """
        new_action: Action | None = data.get('action')
        task = self._instance
        if new_action is None or (task is not None and new_action.pk == task.action.pk):
            return
        request: Request | None = self.context.get('request')
        user = user_or_none(request.user) if request is not None else None
        if user is None:
            raise exceptions.NotAuthenticated()
        user.check_can_edit_action_live(new_action)
        if task is not None:
            user.check_can_edit_action_live(task.action)

    def _validate_completion_date(self, data: dict[str, Any]) -> None:
        """Check that the completion date is not in the future, but only if this save changes it."""
        task = self._instance
        if 'completed_at' not in data:
            return
        if task is not None and data['completed_at'] == task.completed_at:
            return
        action: Action | None = data.get('action') or (task.action if task is not None else None)
        assert action is not None  # required on create
        plan: Plan = self.context.get('plan') or action.plan
        error = get_task_completion_date_error(data['completed_at'], plan)
        if error is not None:
            raise serializers.ValidationError({'completed_at': error})

    def _validate_assignments(self, data: dict[str, Any], relation_name: str) -> None:
        """
        Check the assignments `relation_name` in `data` the way the admin form would, or drop them.

        They are dropped, not rejected, where the admin form would not have the relation at all: if the
        plan lacks the feature or the relation is hidden from the user. A client that reads and writes the
        whole task sends them back unchanged then, and must not fail for it. Values equal to what is stored
        are dropped too, so that only an actual change needs edit rights.
        """
        if relation_name not in data:
            return
        # The row being validated: in a bulk update, `self.instance` may be the whole queryset.
        task = self._instance
        action: Action | None = data.get('action') or (task.action if task is not None else None)
        assert action is not None  # required on create
        # The context's plan rather than the action's, which would be loaded again for every task. The
        # `action` field only accepts actions of that plan.
        plan: Plan = self.context.get('plan') or action.plan
        if not plan.features.has_action_task_assignees:
            del data[relation_name]
            return
        user = self._user()
        customizations = self._customizations(plan)
        if not BuiltInFieldCustomization.is_field_visible_for(user, plan, ActionTask, relation_name, action, customizations):
            del data[relation_name]
            return
        target_ids: list[int] = data[relation_name]
        current_ids = _current_assignment_ids(task, relation_name)
        if set(target_ids) == current_ids:
            del data[relation_name]
            return
        if not BuiltInFieldCustomization.is_field_editable_by(user, plan, ActionTask, relation_name, action, customizations):
            raise serializers.ValidationError({relation_name: TASK_ASSIGNMENT_NOT_EDITABLE_MESSAGES[relation_name]})
        # What a task already holds stays valid, as in the admin form: an organization may have left the
        # plan since it was assigned. Only the task's own assignments, though, so that a departed
        # organization cannot be put onto another task.
        assignable_ids = self._get_assignable_ids(plan, relation_name) | current_ids
        unavailable = [target_id for target_id in target_ids if target_id not in assignable_ids]
        if unavailable:
            raise serializers.ValidationError({
                relation_name: TASK_ASSIGNMENT_UNAVAILABLE_MESSAGES[relation_name] % {'id': unavailable[0]},
            })

    def _get_assignable_ids(self, plan: Plan, relation_name: str) -> set[int]:
        """Return the ids of the organizations or persons that may be assigned to tasks of `plan`, once per plan."""
        key = (plan.pk, relation_name)
        ids = self._assignable_ids.get(key)
        if ids is not None:
            return ids
        # The same candidates as the admin form's `PlanScopedAssignmentForm`.
        if relation_name == 'responsible_parties':
            ids = set(Organization.objects.available_for_plan(plan).values_list('pk', flat=True))
        else:
            ids = set(Person.objects.available_for_plan(plan, include_contact_persons=True).values_list('pk', flat=True))
        self._assignable_ids[key] = ids
        return ids

    def create(self, validated_data: dict[str, Any]) -> ActionTask:
        assignments = _pop_assignments(validated_data)
        task = super().create(validated_data)
        _save_assignments(task, assignments)
        return task

    def update(self, instance: ActionTask, validated_data: dict[str, Any]) -> ActionTask:
        assignments = _pop_assignments(validated_data)
        task = super().update(instance, validated_data)
        _save_assignments(task, assignments)
        return task


def _current_assignment_ids(task: ActionTask | None, relation_name: str) -> set[int]:
    if task is None:
        return set()
    # Through the relation, so that the rows prefetched for the list are used.
    if relation_name == 'responsible_parties':
        return {row.organization_id for row in task.responsible_parties.all()}
    return {row.person_id for row in task.contact_persons.all()}


def _pop_assignments(validated_data: dict[str, Any]) -> dict[str, list[int]]:
    return {name: validated_data.pop(name) for name in TASK_ASSIGNMENT_FIELDS if name in validated_data}


def _save_assignments(task: ActionTask, assignments: dict[str, list[int]]) -> None:
    if 'responsible_parties' in assignments:
        task.set_responsible_parties(assignments['responsible_parties'])
    if 'contact_persons' in assignments:
        task.set_contact_persons(assignments['contact_persons'])


class ActionTaskViewSet(ViewSetWithPlanContext, AuditLoggingBulkModelViewSet[ActionTask]):
    queryset = ActionTask.objects.all()
    serializer_class = ActionTaskSerializer

    def get_permissions(self):
        if self.action == 'list':
            return [AnonReadOnly()]
        return [ActionTaskPermission()]

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            # Called during schema generation
            return ActionTask.objects.none()
        plan_pk = self.kwargs['plan_pk']
        plan = PlanViewSet.get_visible_plan(self.request, plan_pk)
        # The assignment fields read the task's plan, so fetch that with the tasks rather than once per
        # row. The assignments themselves are only worth fetching for a plan that has the feature: for
        # any other the serializer answers with empty lists.
        qs = ActionTask.objects.filter(action__plan=plan_pk).select_related('action__plan__features')
        if plan.features.has_action_task_assignees:
            qs = qs.prefetch_related(
                Prefetch(
                    'responsible_parties',
                    queryset=ActionTaskResponsibleParty.objects.select_related('organization'),
                ),
                # With the person's organization: below the "show all information" level the serializer
                # goes through redacted copies, which carry the organization, so leaving it out costs a
                # query per assignment.
                Prefetch(
                    'contact_persons',
                    queryset=ActionTaskContactPerson.objects.select_related('person__organization'),
                ),
            )
        action_id = self.request.query_params.get('action')
        if action_id:
            qs = qs.filter(action_id=action_id)
        return qs


plan_router.register(
    'action-tasks',
    ActionTaskViewSet,
    basename='action-task',
)
action_task_router = NestedBulkRouter(plan_router, 'action-tasks', lookup='action_task')
all_routers.append(action_task_router)


class ActionTaskPermission(WatchObjectPermissions):
    model = ActionTask

    @override
    def check_permission(self, perm: str, user: User, view: View, obj: Model | None = None) -> bool:
        if obj:
            assert isinstance(obj, ActionTask)
            action = obj.action
        else:
            action = None
        if perm not in (f'actions.{op}_actiontask' for op in ('change', 'add', 'delete')):
            return False
        if action is None:
            # The target action of a new task is checked in `ActionTaskSerializer.validate()`
            return user.can_modify_action(plan=get_plan_from_view(view))
        # These endpoints write the live task, bypassing the action's drafts and moderation
        user.check_can_edit_action_live(action)
        return True
