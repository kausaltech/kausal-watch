from __future__ import annotations

import json
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from copy import copy as shallow_copy
from functools import singledispatchmethod
from itertools import chain
from typing import TYPE_CHECKING, Any, NoReturn, cast
from uuid import UUID, uuid4

from django.contrib.auth.models import Group
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import FieldDoesNotExist
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Field, ForeignKey, Manager, ManyToOneRel, Model, OneToOneField, Q, UniqueConstraint, signals
from modelcluster.fields import ParentalKey
from modelcluster.models import ClusterableModel, get_all_child_relations
from modeltrans.translator import get_i18n_field
from wagtail.blocks import Block, ChooserBlock, ListBlock, StreamBlock, StructBlock
from wagtail.fields import RichTextField, StreamField
from wagtail.models import DraftStateMixin, Page, Revision, RevisionMixin, Site
from wagtail.models.i18n import Locale
from wagtail.models.media import Collection
from wagtail.models.reference_index import ReferenceIndex

import sentry_sdk
from loguru import logger
from relations_iterator import AbstractVisitor, ConfigurableRelationTree, RelationTreeIterator  # type: ignore
from wagtail_localize.models import (
    SegmentOverride,
    StringTranslation,
    TranslatableObject,
    Translation,
    TranslationContext,
    TranslationSource,
)

from kausal_common.datasets.models import (
    DataPoint,
    Dataset,
    DatasetMetric,
    DatasetMetricComputation,
    DatasetMetricValidationRule,
    DatasetSchema,
    DatasetSchemaScope,
    Dimension as DatasetDimension,
    DimensionCategory as DatasetDimensionCategory,
    DimensionScope,
)
from kausal_common.models.rich_text import skip_rich_text_validation

from aplans.utils import RestrictedVisibilityModel

from actions.models.action import Action
from actions.models.attributes import AttributeCategoryChoice, AttributeType
from actions.models.category import Category, CategoryType, CommonCategory, CommonCategoryType, skip_page_synchronization_ctx
from actions.models.features import PlanFeatures
from actions.models.plan import Plan, translation_key
from actions.models.pledge import Pledge
from actions.perms import sync_all_group_permissions_for_plan
from actions.signals import create_notification_settings, create_plan_features_and_sync_group_permissions
from admin_site.models import Client
from content.apps import create_site_general_content
from content.models import SiteGeneralContent
from copying.utils import (
    get_foreign_keys,
    get_generic_foreign_keys,
    remove_reference_from_streamfield_block,
    remove_rich_text_reference_from_field,
    temp_disconnect_signal,
    update_rich_text_reference_in_field,
    update_streamfield_block,
)
from documentation.models import DocumentationRootPage
from documents.models import AplansDocument
from images.models import AplansImage
from indicators.models.common_indicator import CommonIndicator
from indicators.models.dimensions import Dimension
from indicators.models.indicator import Indicator
from indicators.models.metadata import Quantity, Unit
from notifications.models import AutomaticNotificationTemplate, BaseTemplate, ContentBlock, NotificationSettings
from orgs.models import Organization
from pages.models import PlanRootPage
from people.models import Person
from reports.models import ReportActionPrintLayoutCustomization
from users.models import User

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from wagtail.documents.models import AbstractDocument
    from wagtail.images.models import AbstractImage

    from relations_iterator import TreeNode  # type: ignore


class Excluded:
    """Sentinel: marks a relation as deliberately excluded from copying."""


EXCLUDED = Excluded()

type CloneEntry = CloneStructure | Excluded
type CloneStructure = dict[str, CloneEntry]

# TODO: Models from other apps: budget, feedback, etc.
PLAN_CLONE_STRUCTURE: CloneStructure = {
    'action_decision_levels': {
        'actions': EXCLUDED,  # Action already copied via Plan → actions
    },
    'action_dependency_roles': {
        'actions': EXCLUDED,  # Action already copied via Plan → actions
    },
    'action_impacts': {
        'actions': EXCLUDED,  # Action already copied via Plan → actions
    },
    'action_implementation_phases': {
        'action': EXCLUDED,  # reverse OneToOne from Action.latest_phase; Action already copied
    },
    'action_schedules': {
        'action': EXCLUDED,  # reverse M2M accessor; Action already copied via Plan → actions
        'actionschedulethrough': EXCLUDED,  # ActionScheduleThrough already copied via actions → action_schedule_through
    },
    'action_statuses': {
        'action': EXCLUDED,  # reverse OneToOne from Action.latest_status; Action already copied
    },
    'features': {},
    'actions': {
        'action_category_through': {},
        'action_monitoring_quality_points_through': {},
        'action_schedule_through': {},
        'contact_persons': {
            'notification_preferences': EXCLUDED,  # notification preferences are personal/runtime state, not plan content
        },
        'dependent_relationships': {},
        'impact_groups': {},
        'links': {},
        'related_actions_through': {},
        'related_indicators': {},
        'responsible_parties': {},
        'status_updates': {},
        'tasks': {
            'responsible_parties': {},
            'contact_persons': {},
        },
        'preceding_relationships': EXCLUDED,  # reverse of dependent_relationships; already covered from the dependent side
        'merged_actions': EXCLUDED,
        'superseded_actions': EXCLUDED,
        'copies': EXCLUDED,
        'relatedactionsthrough': EXCLUDED,  # reverse of RelatedActionsThrough.to_action; covered via related_actions_through
        'change_log_messages': EXCLUDED,
        'pledgeactionthrough': EXCLUDED,  # reverse of PledgeActionThrough.action; covered via pledges.pledge_action_through
        'pledges': EXCLUDED,  # reverse M2M; copied as part of Plan.pledges
        'user_feedbacks': EXCLUDED,
        'report_indicator_snapshots': EXCLUDED,  # reports are not copied
    },
    'built_in_field_customizations': {},
    'category_types': {
        'categories': {
            'indicator_category_through': {},  # We don't copy the indicators themselves
            'icons': {},
            'children': EXCLUDED,  # all categories are already copied via category_type → categories
            'indicator_relationships': EXCLUDED,  # handled via the indicator side
            'actions': EXCLUDED,  # reverse M2M; ActionCategoryThrough already copied via actions → action_category_through
            'actioncategorythrough': EXCLUDED,  # same
            'change_log_messages': EXCLUDED,
            'user_feedbacks': EXCLUDED,
            'indicators': EXCLUDED,  # reverse M2M; IndicatorCategoryThrough already copied via indicator_category_through
            'category_pages': EXCLUDED,  # pages handled separately by Wagtail's copy mechanism
        },
        'levels': {
            'level_layouts': EXCLUDED,  # pages handled separately by Wagtail's copy mechanism
        },
        'primary_classification_for_plan': EXCLUDED,  # back-reference to Plan (the root), not traversed from here
        'secondary_classification_for_plan': EXCLUDED,  # same
        'category_type_pages': EXCLUDED,  # pages handled separately by Wagtail's copy mechanism
        'actionlistpage': EXCLUDED,  # same
    },
    'clients': {},
    'domains': EXCLUDED,  # deliberately not copied: hostname + base path must be unique per plan
    'general_admins_ordered': {
        'notification_preferences': EXCLUDED,  # notification preferences are personal/runtime state, not plan content
    },
    'general_content': {},
    'terms': {},
    'impact_groups': {
        'actions': EXCLUDED,  # ImpactGroupAction already copied via actions → impact_groups
        'children': EXCLUDED,  # all ImpactGroups are already copied via plan → impact_groups
    },
    'indicator_levels': {},  # We copy the indicators themselves separately and optionally
    'notification_settings': {},
    'plan_common_category_types_through': {},
    'plan_related_organizations_through': {},
    'public_site_viewers': {},
    'report_types': {
        # Deliberately don't copy reports because (a) the contained action snapshots refer to instances from the
        # original plan within the serialized data, and (b) it might be justifiable for many use cases to skip copying
        # reports. We could do something about (a) by meddling with the serialized data, but it's going to be an
        # error-prone ordeal, so maybe this is fine for now.
        'reports': EXCLUDED,  # deliberately not copied (see comment above)
    },
    'scenarios': {},
    # Note that `Dimension` instances are copied separately when `copy_indicators` is true.
    'dimensions': {},  # copies through model (`PlanDimension`) instances, not `Dimension` instances
    'actionchangelogmessage_set': EXCLUDED,
    'indicatorchangelogmessage_set': EXCLUDED,
    'categorychangelogmessage_set': EXCLUDED,
    'pagechangelogmessage_set': EXCLUDED,
    'children': EXCLUDED,  # child plans are independent plans
    'superseded_plans': EXCLUDED,
    'copies': EXCLUDED,
    'monitoring_quality_points': EXCLUDED,  # legacy
    'pledges': {
        'commitments': EXCLUDED,  # deliberately don't copy commitments as this should depend on approval of citizens
        'pledge_action_through': {},
        'user_feedbacks': EXCLUDED,
    },
    'pledge_form_fields': {},
    'documentation_root_pages': EXCLUDED,  # handled separately by _copy_documentation_pages
    'user_feedbacks': EXCLUDED,
    # Visitors' requests, not plan content; the access they led to is in public_site_viewers.
    'access_requests': EXCLUDED,
    'plan_common_indicator_through': EXCLUDED,  # common indicator assignments are not plan-owned
    'indicators': EXCLUDED,  # handled separately via the copy_indicators parameter
    'notification_base_template': {
        # templates must be copied before content_blocks so that template-specific ContentBlocks
        # can look up their template copy in CloneVisitor.pre_visit for ContentBlock.
        'templates': {
            # Exclude template-specific content blocks from copying here. Each content block in
            # notification_base_template -> templates -> content_blocks also occurs in notification_base_template ->
            # content_blocks, and thus will be copied due to the declaration for the second path below.
            'content_blocks': EXCLUDED,
        },
        # All ContentBlocks (both base-level and template-specific) are reachable via
        # base.content_blocks, so we copy them all in one pass here. Template-specific ones
        # have their template FK remapped to the copy in CloneVisitor.pre_visit for ContentBlock.
        'content_blocks': {},
        'manually_scheduled_notification_templates': {},
    },
    'organization_plan_admins': EXCLUDED,
    'links': EXCLUDED,  # TODO: should likely be copied (PlanLink is a cluster child)
    'planscopedmodellogentry': EXCLUDED,
    'planscopedpagelogentry': EXCLUDED,
    'mcp_write_authorization_grants': EXCLUDED,
}

ATTRIBUTE_TYPE_CLONE_STRUCTURE: CloneStructure = {
    'choice_options': {
        'choice_attributes': EXCLUDED,  # AttributeChoice already copied via AttributeType → choice_attributes
        # AttributeChoiceWithText already copied via AttributeType → choice_with_text_attributes
        'choice_with_text_attributes': EXCLUDED,
    },
    'category_choice_attributes': {},
    'choice_attributes': {},
    'choice_with_text_attributes': {},
    'numeric_value_attributes': {},
    'text_attributes': {},
    'rich_text_attributes': {},
}

INDICATOR_CLONE_STRUCTURE: CloneStructure = {
    # We deliberately exclude the following fields as they seem legacy:
    # - datasets
    # - latest_graph
    # We do not copy the following fields `levels` field as they are taken care of by `PLAN_CLONE_STRUCTURE`:
    # - levels (due to indicator_levels)
    # - related_actions (due to actions -> related_indicators)
    'contact_persons': {},
    'values': {
        'category_links': {},  # copies through model instances, not `DimensionCategory` instances
        # back-reference to Indicator.reference_value; Indicator is the copy root, not traversed from here
        'reference_for_indicator': EXCLUDED,
    },
    # 'related_actions': {},  # ActionIndicator instances are already copied in PLAN_CLONE_STRUCTURE
    'related_causes': {},
    # If we included not only `related_causes` but also `related_effects`, we'd try to copy ActionIndicator instances
    # twice as it's already done due to `related_causes`.
    'goals': {},
    'dimensions': {},  # copies through model (`IndicatorDimension`) instances, not `Dimension` instances
    'category_relationships': EXCLUDED,  # handled via the category side
    'actions': EXCLUDED,  # reverse M2M; ActionIndicator already copied via actions → related_indicators
    'change_log_messages': EXCLUDED,
    'related_effects': EXCLUDED,  # only related_causes is copied to avoid duplicating RelatedIndicator instances
    'related_actions': EXCLUDED,  # ActionIndicator already copied via actions → related_indicators
    'values_import_logs': EXCLUDED,
    'graphs': EXCLUDED,
    'indicator_category_through': EXCLUDED,  # copied via Category → indicator_category_through
    'levels': EXCLUDED,  # IndicatorLevel copied via PLAN_CLONE_STRUCTURE['indicator_levels']
    'report_snapshots': EXCLUDED,  # reports are not copied
}

DIMENSION_CLONE_STRUCTURE: CloneStructure = {
    'categories': {
        'indicator_value_links': EXCLUDED,  # IndicatorValueCategory already copied via IndicatorValue → category_links
        'values': EXCLUDED,  # reverse M2M; IndicatorValue already copied via Indicator → values
    },
    'plans': EXCLUDED,  # PlanDimension copied via PLAN_CLONE_STRUCTURE['dimensions']
    'instances': EXCLUDED,  # IndicatorDimension copied via INDICATOR_CLONE_STRUCTURE['dimensions']
    'common_indicators': EXCLUDED,  # CommonIndicator is not plan-scoped
}

DATASET_SCHEMA_CLONE_STRUCTURE: CloneStructure = {
    # Metrics must be copied before computations because DatasetMetricComputation.target_metric is unique and must be
    # remapped to the copied metric before the computation copy is saved.
    'metrics': {
        'computed_by': EXCLUDED,  # DatasetMetricComputation is copied via DatasetSchema → computations
        'data_points': EXCLUDED,  # actual dataset values are not part of the schema definition
        'validation_rules': {},  # declarative metric validation is part of the schema definition
    },
    'computations': {},
    'dimensions': {},  # copies through model instances, not dataset Dimension instances
    'scopes': {},
    'datasets': EXCLUDED,  # actual dataset instances are not part of the schema definition
    'indicator': EXCLUDED,  # Indicator is the copy root that points to the copied DatasetSchema
}

# Datasets of actions and categories. Their schemas are copied via `DATASET_SCHEMA_CLONE_STRUCTURE` before.
DATASET_CLONE_STRUCTURE: CloneStructure = {
    'data_points': {
        'dimension_category_links': {},  # copies through model instances, not dataset `DimensionCategory` instances
        'comments': EXCLUDED,  # review discussions of the data, not plan content
        'source_references': EXCLUDED,  # Watch does not use data sources yet
    },
    'source_references': EXCLUDED,  # Watch does not use data sources yet
    'goal_data_points': EXCLUDED,  # only indicator datasets have goals, and they are not copied
}

# Models that are not scoped by a plan and thus deliberately excluded from copying. References to these models are
# skipped in `UpdateReferencesVisitor.get_references()` and warnings are suppressed in `update_reference()`.
MODELS_NOT_COPIED = [
    Client,
    CommonCategory,
    CommonCategoryType,
    CommonIndicator,
    ContentType,
    DatasetDimension,
    DatasetDimensionCategory,
    Group,
    Locale,
    Organization,
    Person,
    Quantity,
    Unit,
    User,
]

# Models whose instances are copied by other means than the clone structures: the collection with its images and
# documents in `copy_collection_with_contents()`, the site, and the pages with `Page.copy()`, which also copies the
# cluster children of each page (except those in its `exclude_fields_in_copy`). `Page` stands for all page models.
MODELS_COPIED_OUTSIDE_CLONE_STRUCTURES: list[type[Model]] = [AplansDocument, AplansImage, Collection, Page, Site]

# Relations that the clone structures cannot account for, mapped to how copying handles them. The keys are labels of
# fields of the form `app_label.Model.field`. These are:
# - foreign keys of models that are not copied to models in the clone structures if the reverse relation is hidden
#   (`related_name='+'`), so a clone structure cannot name it;
# - foreign keys of models that are not copied to models in `MODELS_COPIED_OUTSIDE_CLONE_STRUCTURES`;
# - many-to-many fields of copied models whose through model is auto-created, as copying an instance does not copy them
#   (and `Page.copy()`, which does, keeps them pointing to the original targets).
# References from models in `MODELS_NOT_COPIED` don't need to be listed.
RELATIONS_OUTSIDE_CLONE_STRUCTURES: dict[str, str] = {
    'actions.AttributeCategoryChoice.categories': 'Copied by `CloneVisitor.post_visit()`',
    'actions.CommonCategoryIcon.image': 'Belongs to a common category, which is not owned by a plan',
    'audit_logging.PlanScopedPageLogEntry.page': 'The audit log is not copied',
    'images.AplansRendition.image': 'Renditions of the image copies are generated on demand',
    'indicators.IndicatorGoalDataPoint.metric': (
        "Goal values of datasets, which are not copied (see `DATASET_SCHEMA_CLONE_STRUCTURE['datasets']`)"
    ),
    'notifications.InboxNotification.plan': "Users' inbox notifications are personal, not plan content",
    'pages.PageChangeLogMessage.page': (
        "Change log messages are not copied (see `PLAN_CLONE_STRUCTURE['pagechangelogmessage_set']`)"
    ),
    'reports.ReportActionPrintLayoutCustomization.plan': 'Copied by `_copy_print_layout_customization()`',
    'wagtailcore.Comment.page': 'Wagtail does not copy comments when copying pages',
    'wagtailcore.GroupCollectionPermission.collection': (
        'Granted to the plan groups of the copy by `sync_all_group_permissions_for_plan()`; other groups only have '
        'permissions on the root collection'
    ),
    'wagtailcore.GroupPagePermission.page': (
        'Granted to the plan groups of the copy by `sync_all_group_permissions_for_plan()`; other groups only have '
        'permissions on the root page'
    ),
    'wagtailcore.GroupSitePermission.site': 'Plan groups get no site permissions',
    'wagtailcore.PageLogEntry.page': 'The log history is not copied; `Page.copy()` logs the copy itself',
    'wagtailcore.PageSubscription.page': "Users' subscriptions to comment notifications are personal, not plan content",
    'wagtailcore.PageViewRestriction.page': 'Copied by `Page.copy()`',
    'wagtaildocs.Document.collection': 'Unused; documents are `AplansDocument` instances',
    'wagtailforms.FormSubmission.page': 'Form submissions are visitor data, not plan content',
    'wagtailimages.Image.collection': 'Unused; images are `AplansImage` instances',
    'wagtailredirects.Redirect.redirect_page': "Redirects belong to the original site's URLs; the copy gets a new hostname",
    'wagtailredirects.Redirect.site': "Redirects belong to the original site's URLs; the copy gets a new hostname",
}

# Models that reference model instances generically, i.e., by content type and object ID (e.g., using a generic foreign
# key) or by content type and some other key (e.g., a translation key), mapped to how copying handles them. Copying
# cannot discover such references from the referenced instance, so each model with a foreign key to `ContentType` must
# be listed here, even if its content type references a model rather than an instance. The keys are model labels.
GENERIC_REFERENCE_MODELS: dict[str, str] = {
    'actions.AttributeCategoryChoice': 'Copied via `ATTRIBUTE_TYPE_CLONE_STRUCTURE`; the referenced object is remapped',
    'actions.AttributeChoice': 'Copied via `ATTRIBUTE_TYPE_CLONE_STRUCTURE`; the referenced object is remapped',
    'actions.AttributeChoiceWithText': 'Copied via `ATTRIBUTE_TYPE_CLONE_STRUCTURE`; the referenced object is remapped',
    'actions.AttributeNumericValue': 'Copied via `ATTRIBUTE_TYPE_CLONE_STRUCTURE`; the referenced object is remapped',
    'actions.AttributeRichText': 'Copied via `ATTRIBUTE_TYPE_CLONE_STRUCTURE`; the referenced object is remapped',
    'actions.AttributeText': 'Copied via `ATTRIBUTE_TYPE_CLONE_STRUCTURE`; the referenced object is remapped',
    'actions.AttributeType': 'Copied by `_copy_attribute_types()` for the plan and its category types',
    'admin.LogEntry': 'The log history is not copied',
    'admin_site.BuiltInFieldCustomization': 'The content type identifies the customized model, not an instance',
    'audit_logging.PlanScopedModelLogEntry': 'The audit log is not copied',
    'audit_logging.PlanScopedPageLogEntry': 'The audit log is not copied',
    'auth.Permission': 'The content type identifies a model, not an instance',
    'datasets.DataSource': 'Watch does not use data sources yet (see `DataSourcePermissionPolicy`)',
    'datasets.Dataset': (
        'Datasets of the copied actions and categories are copied by `_copy_datasets()`; those of indicators are not '
        "copied (see `DATASET_SCHEMA_CLONE_STRUCTURE['datasets']`)"
    ),
    'datasets.DatasetSchemaScope': (
        'Schemas scoped to the plan or its category types are copied by `_copy_dataset_schemas()`, those of indicators '
        'with the indicators; the scopes are copied via `DATASET_SCHEMA_CLONE_STRUCTURE`'
    ),
    'datasets.DimensionScope': (
        'Scopes of the plan and its category types are copied by `_copy_dimension_scopes()`; the dimensions are shared'
    ),
    'notifications.InboxNotification': "Users' inbox notifications are personal, not plan content",
    'notifications.SentNotification': 'The record of sent notifications is not copied',
    'reversion.Version': 'The version history is not copied',
    'taggit.TaggedItem': 'Tags of images and documents are copied by `copy_collection_with_contents()`',
    'wagtail_localize.TranslatableObject': 'Copied for pages by `copy_page_translation_data()`; not used for pledges',
    'wagtail_localize.TranslationSource': 'Copied for pages by `copy_page_translation_data()`; not used for pledges',
    'wagtailadmin.EditingSession': 'Transient admin editing state',
    'wagtailadmin.FormState': 'Transient admin editing state',
    'wagtailcore.ModelLogEntry': 'The log history is not copied',
    'wagtailcore.Page': 'The content type is the page type',
    'wagtailcore.PageLogEntry': 'The log history is not copied; `Page.copy()` logs the copy itself',
    'wagtailcore.ReferenceIndex': 'Updated when the copies are saved',
    'wagtailcore.Revision': (
        'Only the latest revision of each copy is kept: `copy_revisions()` copies it for objects other than pages, and '
        '`delete_superseded_page_revisions()` deletes the others that `Page.copy()` copied'
    ),
    'wagtailcore.Task': 'The content type is the task type',
    'wagtailcore.TaskState': 'In-progress moderation state is not copied',
    'wagtailcore.UploadedFile': 'Transient uploads',
    'wagtailcore.WorkflowContentType': 'The content type identifies a model, not an instance',
    'wagtailcore.WorkflowState': 'In-progress moderation state is not copied',
    'wagtailsearch.IndexEntry': 'The copies are indexed when they are saved',
}

UNIQUE_FIELD_POLICY_CLEARED_BEFORE_SAVE = 'cleared_before_save'
UNIQUE_FIELD_POLICY_CLEARED_THEN_RESTORED = 'cleared_then_restored'
UNIQUE_FIELD_POLICY_REGENERATED = 'regenerated'
UNIQUE_FIELD_POLICY_REPLACED_BEFORE_SAVE = 'replaced_before_save'
UNIQUE_FIELD_POLICY_UNSUPPORTED_IF_SET = 'unsupported_if_set'

# Forward unique fields need an explicit policy because the generic clone path saves copied model instances with most
# field values unchanged. Without a policy, copying an instance can fail with a database uniqueness error before the
# reference updater has a chance to remap fields.
#
# The same holds for unique constraints spanning several fields (`unique_together` or a `UniqueConstraint`), unless one
# of the fields is the foreign key by which the clone structure reaches the model, as `visit_tree()` sets it to the copy
# of the parent before saving. Such a constraint is accounted for by giving a policy to one of its fields.
UNIQUE_FIELD_COPY_POLICIES: dict[type[Model], dict[str, str]] = {
    Action: {
        'uuid': UNIQUE_FIELD_POLICY_REGENERATED,
    },
    BaseTemplate: {
        'plan': UNIQUE_FIELD_POLICY_REPLACED_BEFORE_SAVE,
    },
    Category: {
        'uuid': UNIQUE_FIELD_POLICY_REGENERATED,
    },
    AttributeType: {
        # Part of a unique constraint with the identifier; the scope is set to the copy of the original scope in
        # `CloneVisitor.pre_visit()`
        'scope_id': UNIQUE_FIELD_POLICY_REPLACED_BEFORE_SAVE,
    },
    Indicator: {
        # Part of a unique constraint with the organization; copying indicators of common indicators is rejected before
        # copying starts
        'common': UNIQUE_FIELD_POLICY_UNSUPPORTED_IF_SET,
        'dataset_schema': UNIQUE_FIELD_POLICY_REPLACED_BEFORE_SAVE,
        'kausal_paths_node_uuid': UNIQUE_FIELD_POLICY_UNSUPPORTED_IF_SET,
        'reference_value': UNIQUE_FIELD_POLICY_CLEARED_THEN_RESTORED,
        'uuid': UNIQUE_FIELD_POLICY_REGENERATED,
    },
    DataPoint: {
        'uuid': UNIQUE_FIELD_POLICY_REGENERATED,
    },
    Dataset: {
        # Part of unique constraints with the schema and with the identifier; the scope is set to the copy of the
        # original scope in `CloneVisitor.pre_visit()`
        'scope_id': UNIQUE_FIELD_POLICY_REPLACED_BEFORE_SAVE,
        'uuid': UNIQUE_FIELD_POLICY_REGENERATED,
    },
    DatasetMetric: {
        'uuid': UNIQUE_FIELD_POLICY_REGENERATED,
    },
    DatasetMetricComputation: {
        'target_metric': UNIQUE_FIELD_POLICY_REPLACED_BEFORE_SAVE,
    },
    DatasetMetricValidationRule: {
        'uuid': UNIQUE_FIELD_POLICY_REGENERATED,
    },
    DatasetSchema: {
        'uuid': UNIQUE_FIELD_POLICY_REGENERATED,
    },
    DimensionScope: {
        # Part of a unique constraint with the identifier; the scope is set to the copy of the original scope in
        # `CloneVisitor.pre_visit()`
        'scope_id': UNIQUE_FIELD_POLICY_REPLACED_BEFORE_SAVE,
    },
    NotificationSettings: {
        'plan': UNIQUE_FIELD_POLICY_REPLACED_BEFORE_SAVE,
    },
    Plan: {
        'admin_group': UNIQUE_FIELD_POLICY_CLEARED_BEFORE_SAVE,
        'contact_person_group': UNIQUE_FIELD_POLICY_CLEARED_BEFORE_SAVE,
        'identifier': UNIQUE_FIELD_POLICY_REPLACED_BEFORE_SAVE,
        'primary_action_classification': UNIQUE_FIELD_POLICY_CLEARED_THEN_RESTORED,
        'root_collection': UNIQUE_FIELD_POLICY_REPLACED_BEFORE_SAVE,
        'secondary_action_classification': UNIQUE_FIELD_POLICY_CLEARED_THEN_RESTORED,
        # Part of unique constraints with the parent and with the organization, which the copy shares with the original
        'short_identifier': UNIQUE_FIELD_POLICY_CLEARED_BEFORE_SAVE,
        'site': UNIQUE_FIELD_POLICY_REPLACED_BEFORE_SAVE,
    },
    PlanFeatures: {
        'plan': UNIQUE_FIELD_POLICY_REPLACED_BEFORE_SAVE,
    },
    Pledge: {
        # Part of a unique constraint with the locale; regenerated in `CloneVisitor.pre_visit()`
        'translation_key': UNIQUE_FIELD_POLICY_REGENERATED,
        'uuid': UNIQUE_FIELD_POLICY_REGENERATED,
    },
    ReportActionPrintLayoutCustomization: {
        'plan': UNIQUE_FIELD_POLICY_REPLACED_BEFORE_SAVE,
    },
    SiteGeneralContent: {
        'plan': UNIQUE_FIELD_POLICY_REPLACED_BEFORE_SAVE,
    },
}


def _is_excluded_model(model: type[Model]) -> bool:
    """Return True if the model is deliberately excluded from plan copying."""
    return model in MODELS_NOT_COPIED


def _iter_clone_structure_models(
    model_class: type[Model],
    structure: CloneStructure,
    visited: set[type[Model]] | None = None,
) -> Generator[type[Model]]:
    if visited is None:
        visited = set()
    if model_class in visited:
        return
    visited.add(model_class)
    yield model_class
    for relation_name, entry in structure.items():
        if isinstance(entry, Excluded):
            continue
        field = model_class._meta.get_field(relation_name)
        related_model = field.related_model
        assert related_model is not None
        assert not isinstance(related_model, str)
        related_model = cast('type[Model]', related_model)
        yield from _iter_clone_structure_models(related_model, entry, visited)


def _iter_clone_structure_relations(
    model_class: type[Model],
    structure: CloneStructure,
    joining_field: str | None = None,
) -> Generator[tuple[type[Model], str | None]]:
    """
    Yield each model in the clone structure together with the name of the foreign key by which the structure reaches it.

    The foreign key is None for the root. A model reached in several ways is yielded once per way.
    """
    yield model_class, joining_field
    for relation_name, entry in structure.items():
        if isinstance(entry, Excluded):
            continue
        field = model_class._meta.get_field(relation_name)
        related_model = field.related_model
        assert related_model is not None
        assert not isinstance(related_model, str)
        related_model = cast('type[Model]', related_model)
        assert isinstance(field, ManyToOneRel)
        yield from _iter_clone_structure_relations(related_model, entry, field.field.name)


def _iter_unique_fields_requiring_copy_policy(model_class: type[Model]) -> Generator[Field]:
    for field in model_class._meta.fields:
        if field.primary_key:
            continue
        if getattr(field.remote_field, 'parent_link', False):
            continue
        if not field.unique and not isinstance(field, OneToOneField):
            continue
        yield field


def _iter_fields_with_copy_policy(model_class: type[Model]) -> Generator[Field]:
    """Yield the unique fields of the model and the other fields that have a copy policy."""
    fields = list(_iter_unique_fields_requiring_copy_policy(model_class))
    for field_name in UNIQUE_FIELD_COPY_POLICIES.get(model_class, {}):
        field = model_class._meta.get_field(field_name)
        assert isinstance(field, Field)
        if field not in fields:
            fields.append(field)
    yield from fields


def _iter_unique_field_sets(model_class: type[Model]) -> Generator[tuple[str, ...]]:
    """Yield the field names of each unique constraint of the model that spans several fields."""
    for field_names in model_class._meta.unique_together:
        yield tuple(field_names)
    for constraint in model_class._meta.constraints:
        if isinstance(constraint, UniqueConstraint) and len(constraint.fields) > 1:
            yield tuple(constraint.fields)


def _get_unclassified_unique_field_sets(model_class: type[Model], joining_field: str | None) -> Generator[str]:
    policies = UNIQUE_FIELD_COPY_POLICIES.get(model_class, {})
    for field_names in _iter_unique_field_sets(model_class):
        if joining_field in field_names:
            continue
        if any(model_class._meta.get_field(name).name in policies for name in field_names):
            continue
        yield f'{model_class._meta.label}.({", ".join(field_names)})'


CLONE_STRUCTURE_ROOTS: list[tuple[type[Model], CloneStructure]] = [
    (cast('type[Model]', Plan), PLAN_CLONE_STRUCTURE),
    (cast('type[Model]', AttributeType), ATTRIBUTE_TYPE_CLONE_STRUCTURE),
    (cast('type[Model]', Indicator), INDICATOR_CLONE_STRUCTURE),
    (cast('type[Model]', Dimension), DIMENSION_CLONE_STRUCTURE),
    (cast('type[Model]', DatasetSchema), DATASET_SCHEMA_CLONE_STRUCTURE),
    (cast('type[Model]', Dataset), DATASET_CLONE_STRUCTURE),
]


def get_unclassified_unique_field_copy_policies() -> list[str]:
    """
    Return unique fields and multi-field unique constraints in clone structures that do not have an explicit copy policy.

    This is intended for tests and as a defensive runtime check before copying starts.
    """
    missing = []
    for root_model, structure in CLONE_STRUCTURE_ROOTS:
        for model_class, joining_field in _iter_clone_structure_relations(root_model, structure):
            policies = UNIQUE_FIELD_COPY_POLICIES.get(model_class, {})
            for field in _iter_unique_fields_requiring_copy_policy(model_class):
                if field.name in policies:
                    continue
                missing.append(f'{model_class._meta.label}.{field.name}')
            missing.extend(_get_unclassified_unique_field_sets(model_class, joining_field))
    return sorted(set(missing))


def _iter_clone_structure_instances(root: Model, structure: CloneStructure) -> Generator[Model]:
    tree = ConfigurableRelationTree(root=root, structure=_to_copy_structure(structure))
    for node in RelationTreeIterator(tree=tree):
        yield node.instance


def _get_attribute_types_for_copying(plan: Plan) -> list[AttributeType]:
    plan_ct = ContentType.objects.get_for_model(Plan)
    category_type_ct = ContentType.objects.get_for_model(CategoryType)
    return list(
        AttributeType.objects.filter(
            (Q(scope_content_type=plan_ct) & Q(scope_id=plan.id))
            | (Q(scope_content_type=category_type_ct) & Q(scope_id__in=plan.category_types.all()))
        )
    )


def iter_plan_owned_instances(
    plan: Plan,
    *,
    plan_structure: CloneStructure = PLAN_CLONE_STRUCTURE,
    include_indicators: bool = True,
) -> Generator[Model]:
    """
    Yield every instance owned by the plan, deduplicated by (type, pk).

    Walks `plan_structure` from the plan, then the GFK-scoped attribute types, and (when
    `include_indicators` is true) the plan's indicators together with their dataset schemas
    and dimensions.

    The declarative clone structures are reused here as the definition of what belongs to a
    plan. This is the shared traversal used both by copy's unique-field validation and by the
    single-tenant export; the export passes its own `plan_structure` (see `copying.export`).
    """
    seen: set[tuple[type[Model], Any]] = set()

    def yield_unseen(instances: Iterable[Model]) -> Generator[Model]:
        for instance in instances:
            key = (type(instance), instance.pk)
            if key in seen:
                continue
            seen.add(key)
            yield instance

    yield from yield_unseen(_iter_clone_structure_instances(plan, plan_structure))
    for attribute_type in _get_attribute_types_for_copying(plan):
        yield from yield_unseen(_iter_clone_structure_instances(attribute_type, ATTRIBUTE_TYPE_CLONE_STRUCTURE))
    if not include_indicators:
        return
    for indicator in plan.indicators.all():
        yield from yield_unseen(_iter_clone_structure_instances(indicator, INDICATOR_CLONE_STRUCTURE))
        if indicator.dataset_schema is not None:
            yield from yield_unseen(_iter_clone_structure_instances(indicator.dataset_schema, DATASET_SCHEMA_CLONE_STRUCTURE))
    for dimension in Dimension.objects.filter(id__in=plan.dimensions.values_list('dimension_id')):
        yield from yield_unseen(_iter_clone_structure_instances(dimension, DIMENSION_CLONE_STRUCTURE))


def _validate_unique_field_copy_policies(plan: Plan, copy_indicators: bool) -> None:
    missing = get_unclassified_unique_field_copy_policies()
    if missing:
        raise RuntimeError(
            'Copying has unique fields without copy policies. Add entries to UNIQUE_FIELD_COPY_POLICIES: ' + ', '.join(missing)
        )

    unsupported_fields = []
    for instance in iter_plan_owned_instances(plan, include_indicators=copy_indicators):
        policies = UNIQUE_FIELD_COPY_POLICIES.get(type(instance), {})
        for field in _iter_fields_with_copy_policy(type(instance)):
            if policies.get(field.name) != UNIQUE_FIELD_POLICY_UNSUPPORTED_IF_SET:
                continue
            value = getattr(instance, field.attname)
            if value is None:
                continue
            unsupported_fields.append(f'{instance._meta.label}.{field.name} on {type(instance).__name__} {instance.pk}')

    if unsupported_fields:
        raise ValueError(
            'Cannot copy plan because some unique fields do not have copy support yet: ' + ', '.join(sorted(unsupported_fields))
        )


def _raise_unique_field_policy_error(instance: Model, field: Field, policy: str, message: str) -> NoReturn:
    raise RuntimeError(f'Unique field copy policy {policy!r} was not applied for {instance._meta.label}.{field.name}: {message}')


def _validate_unsupported_if_set_policy(
    original: Model,
    copy: Model,
    field: Field,
    original_value: Any,
    copy_value: Any,
    removed_links: dict[tuple[type[Model], Any], dict[str, Model]],
) -> None:
    _raise_unique_field_policy_error(
        copy, field, UNIQUE_FIELD_POLICY_UNSUPPORTED_IF_SET, 'preflight validation should reject non-empty values'
    )


def _validate_regenerated_policy(
    original: Model,
    copy: Model,
    field: Field,
    original_value: Any,
    copy_value: Any,
    removed_links: dict[tuple[type[Model], Any], dict[str, Model]],
) -> None:
    if copy_value == original_value:
        _raise_unique_field_policy_error(copy, field, UNIQUE_FIELD_POLICY_REGENERATED, 'value was not regenerated')


def _validate_cleared_before_save_policy(
    original: Model,
    copy: Model,
    field: Field,
    original_value: Any,
    copy_value: Any,
    removed_links: dict[tuple[type[Model], Any], dict[str, Model]],
) -> None:
    if copy_value is not None:
        _raise_unique_field_policy_error(
            copy, field, UNIQUE_FIELD_POLICY_CLEARED_BEFORE_SAVE, 'value was not cleared before save'
        )


def _validate_cleared_then_restored_policy(
    original: Model,
    copy: Model,
    field: Field,
    original_value: Any,
    copy_value: Any,
    removed_links: dict[tuple[type[Model], Any], dict[str, Model]],
) -> None:
    if copy_value is not None:
        _raise_unique_field_policy_error(
            copy, field, UNIQUE_FIELD_POLICY_CLEARED_THEN_RESTORED, 'value was not cleared before save'
        )
    removed = removed_links.get((type(original), original.pk), {})
    if field.name not in removed:
        _raise_unique_field_policy_error(
            copy, field, UNIQUE_FIELD_POLICY_CLEARED_THEN_RESTORED, 'value was not registered for restoration'
        )


def _validate_replaced_before_save_policy(
    original: Model,
    copy: Model,
    field: Field,
    original_value: Any,
    copy_value: Any,
    removed_links: dict[tuple[type[Model], Any], dict[str, Model]],
) -> None:
    if copy_value == original_value:
        _raise_unique_field_policy_error(
            copy, field, UNIQUE_FIELD_POLICY_REPLACED_BEFORE_SAVE, 'value was not replaced before save'
        )


type UniqueFieldPolicyValidator = Callable[[Model, Model, Field, Any, Any, dict[tuple[type[Model], Any], dict[str, Model]]], None]

UNIQUE_FIELD_POLICY_VALIDATORS: dict[str, UniqueFieldPolicyValidator] = {
    UNIQUE_FIELD_POLICY_CLEARED_BEFORE_SAVE: _validate_cleared_before_save_policy,
    UNIQUE_FIELD_POLICY_CLEARED_THEN_RESTORED: _validate_cleared_then_restored_policy,
    UNIQUE_FIELD_POLICY_REGENERATED: _validate_regenerated_policy,
    UNIQUE_FIELD_POLICY_REPLACED_BEFORE_SAVE: _validate_replaced_before_save_policy,
    UNIQUE_FIELD_POLICY_UNSUPPORTED_IF_SET: _validate_unsupported_if_set_policy,
}


def _validate_unique_field_copy_policy_applied(
    original: Model,
    copy: Model,
    removed_links: dict[tuple[type[Model], Any], dict[str, Model]],
) -> None:
    policies = UNIQUE_FIELD_COPY_POLICIES.get(type(original), {})
    if not policies:
        return
    for field in _iter_fields_with_copy_policy(type(original)):
        policy = policies.get(field.name)
        if policy is None:
            _raise_unique_field_policy_error(copy, field, '<missing>', 'add a policy to UNIQUE_FIELD_COPY_POLICIES')

        original_value = getattr(original, field.attname)
        copy_value = getattr(copy, field.attname)
        if original_value is None:
            continue

        validator = UNIQUE_FIELD_POLICY_VALIDATORS.get(policy)
        if validator is None:
            _raise_unique_field_policy_error(copy, field, policy, 'policy is unknown')
        validator(original, copy, field, original_value, copy_value, removed_links)


def _replace_translations(plan: Plan, field_name: str, translations: Mapping[str, str]) -> None:
    """
    Replace all stored translations of `field_name` in `plan` with `translations`.

    A copy whose name or version name was replaced must not keep the original's translations of it:
    those name the original, and they would show in every language they cover. Languages that
    `translations` leaves out or gives an empty text for get no translation, so they fall back to the
    primary-language value.
    """
    i18n_field = get_i18n_field(Plan)
    assert i18n_field is not None
    i18n = dict(plan.i18n or {})
    for field in i18n_field.get_translated_fields():
        if field.original_name == field_name:
            i18n.pop(field.name, None)
    for language, text in translations.items():
        if text:
            i18n[translation_key(field_name, language)] = text
    plan.i18n = i18n


class CloneVisitor(AbstractVisitor):
    """Visit a tree node and create a copy of its instance, keeping track of which copy belongs to which instance."""

    # Map (model, PK) of copied instance to instance copy created when visiting nodes
    copies: dict[tuple[type[Model], Any], Model]
    # Map (model, PK) of an original instance to a dict that maps a field from that instance to a related object
    removed_links: dict[tuple[type[Model], Any], dict[str, Model]]
    # Each plan must have a site with a unique hostname + port
    site_hostname: str
    # Suffix to add to model fields if they exist; allows for distinguishing the copies in an easy way
    copy_name_suffix: str
    # Identifier and name for the copy of the plan; overrides any suffix stuff
    plan_identifier: str | None
    plan_name: str | None
    # Translations of `plan_name` and `version_name`, keyed by language. They replace the original's
    # translations of these fields when the respective name is set; see `_replace_translations()`.
    plan_name_translations: Mapping[str, str]
    version_name: str | None
    version_name_translations: Mapping[str, str]
    supersede_original_plan: bool
    supersede_original_actions: bool

    def __init__(
        self,
        site_hostname: str,
        plan_identifier: str | None = None,
        plan_name: str | None = None,
        copy_name_suffix: str | None = None,
        version_name: str | None = None,
        supersede_original_plan: bool = False,
        supersede_original_actions: bool = False,
        plan_name_translations: Mapping[str, str] | None = None,
        version_name_translations: Mapping[str, str] | None = None,
    ):
        self.site_hostname = site_hostname
        self.plan_identifier = plan_identifier
        self.plan_name = plan_name
        self.plan_name_translations = plan_name_translations or {}
        self.version_name_translations = version_name_translations or {}
        if copy_name_suffix:
            self.copy_name_suffix = ' ' + copy_name_suffix
        else:
            self.copy_name_suffix = ''
        self.version_name = version_name
        self.copies = {}
        self._copy_keys: set[tuple[type[Model], Any]] = set()
        self._copy_to_original_pk: dict[tuple[type[Model], Any], Any] = {}
        self._skipped_reference_targets: set[tuple[type[Model], Any]] = set()
        self._reference_holders_to_drop: dict[tuple[type[Model], Any], Model] = {}
        self.removed_links = {}
        self._pledge_translation_keys: dict[Any, Any] = {}
        self.supersede_original_plan = supersede_original_plan
        self.supersede_original_actions = supersede_original_actions

    def has_copy(self, instance: Model) -> bool:
        """Return true if a copy has been created for the given instance."""
        return (type(instance), instance.pk) in self.copies

    def is_copy(self, instance: Model) -> bool:
        """Return true if the given instance is a copy of something."""
        return (type(instance), instance.pk) in self._copy_keys

    def get_copy[M: Model](self, instance: M) -> M:
        """Get the copy that has been created for the given instance."""
        copy = self.copies[(type(instance), instance.pk)]
        assert type(copy) is type(instance)
        assert isinstance(copy, type(instance))  # implied by previous line, but apparently mypy doesn't figure this out
        return copy

    def _get_original_pk(self, copy: Model) -> Any:
        """Get the PK of the original instance for the given copy."""
        return self._copy_to_original_pk[(type(copy), copy.pk)]

    def register_skipped_reference_target(self, instance: Model) -> None:
        """Record that references to the given original instance should be removed from copies."""
        self._skipped_reference_targets.add((type(instance), instance.pk))

    def register_skipped_reference_target_key(self, model: type[Model], pk: Any) -> None:
        """Record that references to the given original model and PK should be removed from copies."""
        self._skipped_reference_targets.add((model, pk))

    def is_skipped_reference_target(self, instance: Model) -> bool:
        """Return true if references to the original instance should be removed from copies."""
        return (type(instance), instance.pk) in self._skipped_reference_targets

    def register_reference_holder_to_drop(self, instance: Model) -> None:
        """Mark a copy for deletion because it holds a non-nullable reference to a skipped target."""
        self._reference_holders_to_drop[(type(instance), instance.pk)] = instance

    def drop_reference_holders(self) -> None:
        """
        Delete copies that hold non-nullable references to skipped targets.

        Such copies cannot be made self-contained (the reference can neither be remapped to a copy nor cleared), so we
        drop them entirely rather than leave them pointing at the source plan. This runs only after all references have
        been updated, so that saving a holder's parent (e.g. a category owning a cluster of icons) cannot re-create the
        row we are about to delete.
        """
        for (model, pk), instance in self._reference_holders_to_drop.items():
            logger.warning(
                f'Dropping copied {model.__name__} {pk}: it holds a non-nullable reference to an object whose source '
                f'file was missing, so the copy cannot be made self-contained'
            )
            copy_key = (model, pk)
            if copy_key in self._copy_to_original_pk:
                original_pk = self._copy_to_original_pk.pop(copy_key)
                self.copies.pop((model, original_pk), None)
                self._copy_keys.discard(copy_key)
            instance.delete()
        self._reference_holders_to_drop.clear()

    def register_copy[M: Model](self, original: M, copy: M):
        """
        Store that `copy` is a copy of `original`.

        This allows us to later get the copy for the original using self.get_copy(). The clone visitor registers all
        copies it creates itself, but if you create copies outside of the clone visitor, you can register them here.
        """
        key = (type(original), original.pk)
        assert key not in self.copies
        assert not self.has_copy(original)  # should be the same as the previous line, but you never know
        assert not self.is_copy(copy)  # `copy` can't be a copy of multiple originals
        self.copies[key] = copy
        self._copy_keys.add((type(copy), copy.pk))
        self._copy_to_original_pk[(type(copy), copy.pk)] = original.pk

    def unregister_copy(self, copy: Model) -> None:
        """Remove copy bookkeeping after a just-created copy row has been deleted."""
        copy_key = (type(copy), copy.pk)
        original_pk = self._copy_to_original_pk.pop(copy_key)
        original_key = (type(copy), original_pk)
        registered_copy = self.copies.pop(original_key)
        assert registered_copy is copy
        self._copy_keys.remove(copy_key)

    def visit(self, node: TreeNode):
        """
        Create a copy of the instance of the given node.

        Behavior can be customized for each instance type using the hooks `pre_visit`, `save_copy` and `post_visit`.
        """
        original_instance = shallow_copy(node.instance)
        self.pre_visit(node.instance)
        node.instance.pk = None
        node.instance._state.adding = True
        if node.parent is not None:
            parent_joining_field, instance_joining_field = node.relation.get_joining_fields()[0]
            setattr(node.instance, instance_joining_field.attname, parent_joining_field.value_from_object(node.parent.instance))
        _validate_unique_field_copy_policy_applied(original_instance, node.instance, self.removed_links)
        self.save_copy(node.instance)
        logger.info(f'Created {type(node.instance).__name__} {node.instance.pk}: {node.instance}')
        assert isinstance(node.instance, node.model_class)
        self.register_copy(original_instance, node.instance)
        self.post_visit(original_instance, node.instance)

    def remove_link(self, instance: Model, field: str):
        """
        Temporarily remove a reference from `instance`, e.g., to break cycles.

        Sets the field to `None`. After cloning, you can call `restore_removed_links()` to restore the link by setting
        it to the cloned version of the original value of the field.
        """
        related_object = getattr(instance, field)
        if related_object:
            key = (type(instance), instance.pk)
            fields = self.removed_links.setdefault(key, {})
            assert field not in fields
            fields[field] = related_object
            setattr(instance, field, None)

    def restore_removed_links(self):
        """
        Restore links that have been removed using `remove_link()`.

        Each restored link will point to the copy of the original link target.
        """
        for (model, pk), links in self.removed_links.items():
            update_fields = []
            copy = self.copies[(model, pk)]
            for field, related_object in links.items():
                assert getattr(copy, field) is None
                related_copy = self.get_copy(related_object)
                setattr(copy, field, related_copy)
                update_fields.append(field)
            if update_fields:
                copy.save(update_fields=update_fields)

    def prepare_instance_for_copy(self, instance):
        if isinstance(getattr(instance, 'name', None), str):
            instance.name += self.copy_name_suffix
        if hasattr(instance, 'uuid'):
            instance.uuid = uuid4()
        if hasattr(instance, 'copy_of_id'):
            instance.copy_of_id = instance.id

    @singledispatchmethod
    def pre_visit(self, instance) -> None:
        """
        Prepare `instance` before copying it.

        Can be overloaded for different types of instances. You may want to call `prepare_instance_for_copy()` in each
        overloading method.
        """
        self.prepare_instance_for_copy(instance)

    @pre_visit.register
    def _(self, instance: AttributeType) -> None:
        self.prepare_instance_for_copy(instance)
        # We need to change the reference to the plan *before* saving. It's not enough to do it afterwards with
        # `UpdateReferencesVisitor`. This is because the `AutoSlugField` for `identifier` in `AttributeType` has
        # `always_update=True` and is unique per plan. So when saving the copy, it references the same plan as the
        # original, thus getting a suffix appended to the slug to make it unique.
        instance.scope = self.get_copy(instance.scope)  # type: ignore

    @pre_visit.register
    def _(self, instance: ContentBlock) -> None:
        self.prepare_instance_for_copy(instance)
        # All ContentBlocks are copied via the base → content_blocks path, which covers both
        # base-level blocks (template=None) and template-specific blocks (template!=None), since
        # BaseTemplate.content_blocks returns all blocks regardless of template.
        #
        # For template-specific ContentBlocks, two FK references need fixing before save():
        #
        # 1. base: Although visit() will set base_id to the copy's PK via the joining-field
        #    logic, Django's FK cache may still hold the original (or already-modified in-memory)
        #    BaseTemplate object. We set base to the copy explicitly to be safe.
        #
        # 2. template: visit() only updates the joining field (base, for this path), so
        #    template_id still points to the original template. ContentBlock.save() checks
        #    self.template.base == self.base; if template still refers to the original,
        #    self.template.base is the original BaseTemplate while self.base is the copy →
        #    mismatch exception. AutomaticNotificationTemplate copies exist by this point
        #    because `templates` precedes `content_blocks` in the clone structure dict.
        #
        # We use the raw _id integer fields rather than the FK accessors because Django's FK
        # cache may hold already-modified in-memory parent objects whose PK has been changed to
        # the copy's PK. self.copies is keyed by original PK, so the stored integer (which
        # reflects the original DB value and is never mutated by in-memory object changes) is
        # the only reliable key.
        if instance.template_id is not None:
            instance.base = cast('BaseTemplate', self.copies[(BaseTemplate, instance.base_id)])
            instance.template = cast(
                'AutomaticNotificationTemplate',
                self.copies[(AutomaticNotificationTemplate, instance.template_id)],
            )

    @pre_visit.register
    def _(self, instance: Plan) -> None:
        self.prepare_instance_for_copy(instance)
        if self.plan_identifier:
            instance.identifier = self.plan_identifier
        if self.plan_name is not None:
            instance.name = self.plan_name
            _replace_translations(instance, 'name', self.plan_name_translations)
        if self.version_name is not None:
            # Even an empty version name replaces the original's, or a copy could not drop it.
            instance.version_name = self.version_name
            _replace_translations(instance, 'version_name', self.version_name_translations)
        # Temporarily break cycles; to be restored after everything has been copied
        self.remove_link(instance, 'primary_action_classification')
        self.remove_link(instance, 'secondary_action_classification')
        # The copy has the same parent and organization as the original, so it cannot have the same short identifier
        instance.short_identifier = None
        # A copy goes to the end of its siblings like any new child plan
        instance.order = None
        # Groups will be created in Plan.save()
        instance.admin_group = None
        instance.contact_person_group = None
        # Collection must have been copied before plan
        assert instance.root_collection
        instance.root_collection = self.get_copy(instance.root_collection)
        # Site must have been copied before plan
        assert instance.site
        site_copy = self.get_copy(instance.site)
        assert site_copy
        instance.site = site_copy
        # TODO: Ideally it should be configurable whether 'published_at` is reset
        instance.published_at = None
        # Clearing `published_at` only keeps the production hostname dark; the copy must also stop
        # being anonymously readable, or it would be served through preview hosts and the APIs.
        instance.visibility = RestrictedVisibilityModel.VisibilityState.INTERNAL

    @pre_visit.register
    def _(self, instance: Indicator) -> None:
        self.prepare_instance_for_copy(instance)
        if instance.dataset_schema is not None:
            original_schema = shallow_copy(instance.dataset_schema)
            if not self.has_copy(original_schema):
                visit_tree(instance.dataset_schema, DATASET_SCHEMA_CLONE_STRUCTURE, self)
            instance.dataset_schema = self.get_copy(original_schema)
        self.remove_link(instance, 'reference_value')

    @pre_visit.register
    def _(self, instance: DatasetMetric) -> None:
        # The name of a metric is its column name in data frames, so it must not get the suffix for names of copies
        name = instance.name
        self.prepare_instance_for_copy(instance)
        instance.name = name

    @pre_visit.register
    def _(self, instance: DatasetMetricComputation) -> None:
        self.prepare_instance_for_copy(instance)
        instance.target_metric = self.get_copy(instance.target_metric)

    @pre_visit.register
    def _(self, instance: Dataset) -> None:
        self.prepare_instance_for_copy(instance)
        # Change the scope before saving because of the unique constraints involving it
        scope = instance.scope
        assert isinstance(scope, Model)
        instance.scope = self.get_copy(scope)
        if instance.schema is not None and self.has_copy(instance.schema):
            instance.schema = self.get_copy(instance.schema)

    @pre_visit.register
    def _(self, instance: ReportActionPrintLayoutCustomization) -> None:
        self.prepare_instance_for_copy(instance)
        # Change the plan before saving, as there is at most one customization per plan
        assert instance.plan is not None
        instance.plan = self.get_copy(instance.plan)

    @pre_visit.register
    def _(self, instance: DimensionScope) -> None:
        self.prepare_instance_for_copy(instance)
        # Change the scope before saving because of the unique constraint involving it. The dimension is shared with the
        # original plan.
        scope = instance.scope
        assert isinstance(scope, Model)
        instance.scope = self.get_copy(scope)

    @pre_visit.register
    def _(self, instance: Site) -> None:
        self.prepare_instance_for_copy(instance)
        instance.hostname = self.site_hostname

    @pre_visit.register
    def _(self, instance: Pledge) -> None:
        self.prepare_instance_for_copy(instance)
        translation_key = instance.translation_key
        copy_translation_key = self._pledge_translation_keys.get(translation_key)
        if copy_translation_key is None:
            copy_translation_key = uuid4()
            self._pledge_translation_keys[translation_key] = copy_translation_key
        instance.translation_key = copy_translation_key

    @singledispatchmethod
    def save_copy(self, instance) -> None:
        """Persist the copy `instance` in the database."""
        instance.save()

    @save_copy.register
    def _(self, instance: Collection) -> None:
        # `instance` still has the path of the collection it was copied from
        parent = instance.get_parent()
        assert parent
        instance.path = ''
        parent.add_child(instance=instance)

    @save_copy.register
    def _(self, instance: Category) -> None:
        instance.save(skip_page_synchronization=True)

    @save_copy.register
    def _(self, instance: CategoryType) -> None:
        instance.save(skip_page_synchronization=True)

    @save_copy.register
    def _(self, instance: NotificationSettings) -> None:
        # Disable notifications for plan copies regardless of the original plan's setting
        instance.notifications_enabled = False
        instance.save()

    @singledispatchmethod
    def post_visit(self, original, copy) -> None:
        """Do some stuff after creating the copy `copy` of `instance` and persisting it to the database."""
        pass

    @post_visit.register
    def _(self, original: Plan, copy: Plan) -> None:
        if self.supersede_original_plan:
            if original.superseded_by:
                raise ValueError(f"Cannot supersede plan '{original}': already superseded by '{original.superseded_by}'")
            original.superseded_by = copy
            original.save(update_fields=['superseded_by'])

    @post_visit.register
    def _(self, original: Action, copy: Action) -> None:
        if self.supersede_original_actions:
            if original.superseded_by:
                raise ValueError(f"Cannot supersede action '{original}': already superseded by '{original.superseded_by}'")
            original.superseded_by = copy
            original.save(update_fields=['superseded_by'])

    @post_visit.register
    def _(self, original: AttributeCategoryChoice, copy: AttributeCategoryChoice) -> None:
        # The through model of `categories` is auto-created, so it is not in the clone structure, and saving the copy did
        # not copy the categories. The categories have been copied with the plan's category types before.
        through_model = AttributeCategoryChoice.categories.through
        category_ids = through_model.objects.filter(attributecategorychoice_id=original.pk).values('category_id')
        categories = []
        for category in Category.objects.filter(pk__in=category_ids):
            if self.has_copy(category):
                categories.append(self.get_copy(category))
                continue
            logger.warning(
                f'Could not find copy for {type(category).__name__} {category.pk} when copying the categories of '
                f'{type(original).__name__} {original.pk}'
            )
            categories.append(category)
        copy.categories.set(categories)
        copy.save()


class UpdateReferencesVisitor(AbstractVisitor):
    """Update references to objects that have been copied so that they point to the created copies."""

    def __init__(self, clone_visitor: CloneVisitor):
        # The object `clone_visitor` will be used for associating instances with their copies.
        self.clone_visitor = clone_visitor

    def update_instance(
        self,
        instance: Model,
        save: bool = True,
        skip_page_draft: bool = False,
        skip_indexed_references: bool = False,
    ) -> bool:
        """
        Update all references from `instance` to objects that have been copied to point to the copies.

        Set `skip_indexed_references` if the content of `instance` may differ from what the reference index recorded for
        it, e.g., if it is a draft from a revision. Use `update_extractable_references()` for such an instance instead.

        Returns true if and only if the instance was updated, regardless of whether it was saved.
        """
        logger.trace(f'Update references of {type(instance).__name__} {instance.pk}: {instance}')
        update_fields = []
        update_fields += self.update_cluster_related_objects(instance)
        logger.info(f'Updating foreign keys of {type(instance).__name__} {instance.pk}: {instance}')
        update_fields += self.update_foreign_keys(instance)
        if not skip_indexed_references:
            update_fields += self.update_indexed_references(instance)
        if isinstance(instance, Page) and not skip_page_draft:
            logger.info(f'Updating page draft of {type(instance).__name__} {instance.pk}: {instance}')
            update_fields += self.update_page_draft(instance)
        # Save changes
        if update_fields and save:
            save_kwargs: dict[str, Any] = {'update_fields': update_fields}
            # Ugly ad-hoc workaround :(
            if isinstance(instance, (Category, CategoryType)):
                save_kwargs['skip_page_synchronization'] = True
            instance.save(**save_kwargs)
            logger.info(
                f'Updated references in {len(update_fields)} fields of {type(instance).__name__} {instance.pk}: {instance}'
            )
        return bool(update_fields)

    def _get_references(
        self, instance: Model, exclude_fields: Iterable[str] | None = None
    ) -> Generator[Field | GenericForeignKey]:
        if exclude_fields is None:
            exclude_fields = []
        for fk in get_foreign_keys(instance):
            if fk.name not in exclude_fields and isinstance(fk.related_model, type) and not _is_excluded_model(fk.related_model):
                yield fk
        for gfk in get_generic_foreign_keys(instance):
            if gfk.name not in exclude_fields:
                yield gfk

    @singledispatchmethod
    def get_references(self, instance: Model) -> Generator[Field | GenericForeignKey]:
        return self._get_references(instance)

    @get_references.register
    def _(self, instance: Action) -> Generator[Field | GenericForeignKey]:
        return self._get_references(instance, exclude_fields=['copy_of'])

    @get_references.register
    def _(self, instance: Plan) -> Generator[Field | GenericForeignKey]:
        return self._get_references(instance, exclude_fields=['copy_of'])

    @get_references.register
    def _(self, instance: Page) -> Generator[Field | GenericForeignKey]:
        # Pages are copied via Wagtail's Page.copy(), which handles certain fields internally. These objects are not
        # registered in the clone visitor, so skip them to avoid spurious warnings.
        return self._get_references(
            instance,
            exclude_fields=[
                'page_ptr',
                'latest_revision',
                'live_revision',
                'staticpage_ptr',
            ],
        )

    def update_extractable_references(self, instance: Model) -> bool:
        updated = False
        for field in instance._meta.get_fields():
            if isinstance(field, Field) and hasattr(field, 'extract_references'):
                value = field.value_from_object(instance)
                for to_model, to_object_id, _, content_path in field.extract_references(value):
                    to_object = to_model.objects.filter(id=to_object_id).first()
                    if to_object is None:
                        logger.warning(
                            f'Cannot update reference: {type(instance).__name__} {instance.pk} references '
                            f'{to_model.__name__} {to_object_id}, which does not exist. Keeping broken reference in place.'
                        )
                        continue
                    updated_this = self.update_reference(
                        from_object=instance,
                        to_object=to_object,
                        source_field=field,
                        content_path=f'{field.name}.{content_path}',
                    )
                    if updated_this:
                        updated = True
        return updated

    def _remap_cluster_object_pk(self, parent: Model, cro: Model) -> bool:
        """
        Remap the primary key of a cluster-related object from its original value to the copy's value.

        Returns True if the PK was changed (or cleared), False if no remapping was needed because the
        object is already a copy.
        """
        try:
            cro_copy = self.clone_visitor.get_copy(cro)
        except KeyError:
            if cro.pk is not None and not self.clone_visitor.is_copy(cro):
                # Probably there is no copy because the model instance that `cro` originally corresponded to no
                # longer exists in the database.
                logger.warning(
                    f'In cluster related objects of {type(parent).__name__} {parent.pk}: Could not find '
                    f'copy for {type(cro).__name__} {cro.pk}: {cro}'
                )
                cro.pk = None
                return True
            return False
        assert cro.pk != cro_copy.pk
        cro.pk = cro_copy.pk
        logger.trace(
            f'In cluster related objects of {type(parent).__name__} {parent.pk}: Set primary key '
            f'of {type(cro).__name__} {cro.pk} to: {cro_copy.pk}'
        )
        return True

    def update_cluster_related_object(self, parent: Model, cro: Model) -> bool:
        updated = self._remap_cluster_object_pk(parent, cro)

        if self.update_extractable_references(cro):
            updated = True

        for fk in self.get_references(cro):
            related_object = getattr(cro, fk.name)
            if related_object:
                # `related_object` may or may not be a copy already depending on what some other code did before
                if self.clone_visitor.has_copy(related_object):
                    related_object = self.clone_visitor.get_copy(related_object)
                setattr(cro, fk.name, related_object)
                if hasattr(fk, 'fk_field'):
                    id_field = fk.fk_field
                else:
                    id_field = fk.attname
                if getattr(cro, id_field) != related_object.id:
                    setattr(cro, id_field, related_object.id)
                    updated = True
                    logger.trace(
                        f'In cluster related objects of {type(parent).__name__} {parent.pk}: Set foreign key '
                        f"'{fk.name}' of {type(cro).__name__} {parent.pk} to: {related_object.pk}"
                    )
        return updated

    def update_cluster_related_objects(self, instance: Model) -> list[str]:
        update_fields = set()
        for field_name, child_object in get_cluster_related_objects(instance):
            updated = self.update_cluster_related_object(instance, child_object)
            if updated:
                update_fields.add(field_name)
        return list(update_fields)

    def _drop_or_report_unclearable_reference(self, holder: Model, field_name: str) -> None:
        """
        Handle a non-nullable reference from a copy to a skipped target that can be neither remapped nor cleared.

        Persisted copies are registered to be dropped (see `CloneVisitor.drop_reference_holders()`), since a row that
        cannot exist without the missing reference must not be left pointing at the source plan. Non-persisted holders
        (e.g. revision drafts, which have no row to delete) keep the reference, which is logged and reported.
        """
        if holder.pk is not None and self.clone_visitor.is_copy(holder):
            self.clone_visitor.register_reference_holder_to_drop(holder)
            return
        message = (
            f"Cannot remove skipped reference in non-nullable field '{field_name}' of "
            f'{type(holder).__name__} {holder.pk}; leaving cross-plan reference in place'
        )
        logger.warning(message)
        sentry_sdk.capture_message(message, level='warning')

    def _clear_skipped_foreign_key(self, instance: Model, fk: Field | GenericForeignKey) -> list[str]:
        """
        Clear a foreign key that points at a deliberately skipped copy target.

        Returns the names of the fields that were modified (empty if the key could not be cleared). A generic foreign
        key can always be set to None; a plain foreign key only if it is nullable. A non-nullable foreign key cannot be
        cleared, so the holding copy is dropped instead.
        """
        if isinstance(fk, GenericForeignKey):
            setattr(instance, fk.name, None)
            logger.trace(f"Cleared skipped generic foreign key '{fk.name}' of {type(instance).__name__} {instance.pk}")
            return [fk.ct_field, fk.fk_field]
        assert isinstance(fk, ForeignKey)
        if fk.null:
            setattr(instance, fk.name, None)
            logger.trace(f"Cleared skipped foreign key '{fk.name}' of {type(instance).__name__} {instance.pk}")
            return [fk.name]
        self._drop_or_report_unclearable_reference(instance, fk.name)
        return []

    def update_foreign_keys(self, instance: Model) -> list[str]:
        update_fields = []
        for fk in self.get_references(instance):
            assert hasattr(fk, 'name')
            related_object = getattr(instance, fk.name)
            if related_object:
                if _is_excluded_model(related_object._meta.model):
                    continue
                try:
                    copy = self.clone_visitor.get_copy(related_object)
                except KeyError:
                    if self.clone_visitor.is_skipped_reference_target(related_object):
                        update_fields += self._clear_skipped_foreign_key(instance, fk)
                    elif self.clone_visitor.is_copy(related_object):
                        logger.trace(
                            f"Trying to update foreign key '{fk.name}' of {type(instance).__name__} {instance.pk} "
                            f'that is already a copy: {type(related_object).__name__} {related_object.pk}'
                        )
                    else:
                        logger.warning(
                            f'Could not find copy for {type(related_object).__name__} {related_object.pk} '
                            f"when trying to update foreign key '{fk.name}' of {type(instance).__name__} {instance.pk}"
                        )
                    continue
                logger.trace(f"Set foreign key '{fk.name}' of {type(instance).__name__} {instance.pk} to: {copy.pk}")
                setattr(instance, fk.name, copy)
                if isinstance(fk, GenericForeignKey):
                    # Technically we'd also need to update fk.ct_field, but content types don't change by copying
                    update_fields.append(fk.fk_field)
                else:
                    update_fields.append(fk.name)
        return update_fields

    def _update_stream_field_reference(
        self,
        from_object: Model,
        to_object: Model,
        copy: Model,
        source_field: Field,
        content_path: str,
    ) -> bool:
        """Update a reference that lives inside a StreamField block."""
        # We can't use apply_changes_to_raw_data from wagtail.blocks.migrations.utils because the block paths it
        # uses target blocks by their type names, so if there are two sibling blocks of the same type, there is no
        # way to target just one of them. In contrast to `ref.model_path`, this is taken into account by
        # `content_path`, which identifies StreamBlock children by UUID instead of their type, so we should use
        # this one instead. Unfortunately there is no easy way to quickly change a value with a given content path.
        # There is `StreamField.get_blockby_content_path()`, but this returns a `BoundBlock`, which does not
        # propagate changes to its value to the StreamField's value.
        field_name, *content_path_rest = content_path.split('.')
        assert field_name == source_field.name
        # Make sure we only update copies (pk is None for draft-only objects deserialized from revisions)
        assert from_object.pk is None or self.clone_visitor.is_copy(from_object)
        update_streamfield_block(from_object, field_name, content_path_rest, to_object, copy)
        return True

    def _update_many_to_one_rel_reference(
        self,
        from_object: Model,
        to_object: Model,
        copy: Model,
        source_field: ManyToOneRel,
        content_path: str,
    ) -> bool:
        """
        Update a reference held by a cluster-related child object of a ClusterableModel parent.

        For ClusterableModels (Pages, Organizations, etc.) owning cluster-related objects, we can't rely
        on the clone structure to update references because copying these models uses special logic
        (Wagtail's Page.copy() for pages, or cluster-related object handling for other ClusterableModels).
        Additionally, Wagtail's reference index stores references from cluster-related child objects
        at the parent level. For example, if an Indicator (child) has a reference in its description field,
        Wagtail stores this in the reference index at the Organization (parent) level with a content path
        like "indicators.123.description.". So we need to handle these references here by traversing into
        the child objects.
        """
        if not isinstance(from_object, ClusterableModel):
            # In this case, we will update the reference elsewhere using the clone structure. (I hope!)
            return False
        # `from_object` is the parent of an object that references
        # `ref.to_content_type.get_object_for_this_type(id=ref.to_object_id)`.
        # The referencing object is of type `source_field.related_model`.
        field_name, id, *content_path_rest = content_path.split('.')
        assert field_name == source_field.name
        assert field_name == source_field.related_name
        manager = getattr(from_object, field_name)
        assert isinstance(manager, Manager)
        # Create `from_object._cluster_related_objects`
        manager.get_object_list()  # type: ignore[attr-defined]
        try:
            referencing_object = manager.get(id=id)
        except source_field.related_model.DoesNotExist:  # type: ignore[attr-defined]
            # The parent's cluster snapshot (from a stale revision) can lag the current DB.
            # The reference index is authoritative about which child PK exists right now.
            referencing_object = source_field.related_model.objects.get(id=id)  # type: ignore[attr-defined]
        # Make sure we only update copies
        assert self.clone_visitor.is_copy(referencing_object)
        child_field_name, *child_content_path = content_path_rest
        child_field = referencing_object._meta.get_field(child_field_name)
        if isinstance(child_field, StreamField):
            update_streamfield_block(referencing_object, child_field_name, child_content_path, to_object, copy)
            assert field_name in from_object._cluster_related_objects  # type: ignore[attr-defined]
        elif isinstance(child_field, RichTextField):
            assert child_content_path == ['']
            update_rich_text_reference_in_field(
                instance=referencing_object,
                field_name=child_field_name,
                old_referenced_object=to_object,
                new_referenced_object=copy,
            )
        else:
            # Not sure if there are other cases, but I haven't accounted for any others...
            assert isinstance(child_field, (ForeignKey, GenericForeignKey))
            setattr(referencing_object, child_field_name, copy)
        return True

    def _update_foreign_key_reference(
        self,
        from_object: Model,
        to_object: Model,
        copy: Model,
        source_field: ForeignKey,
        content_path: str,
    ) -> bool:
        """Verify that a ForeignKey reference has already been updated by update_foreign_keys()."""
        assert source_field.name == content_path
        # Foreign keys should have been already taken care of in a previous call to `self.update_foreign_keys()`
        assert getattr(from_object, source_field.name) is copy
        return False

    def _update_rich_text_reference(
        self,
        from_object: Model,
        to_object: Model,
        copy: Model,
        source_field: RichTextField,
        content_path: str,
    ) -> bool:
        """Update a reference embedded in a RichTextField."""
        field_name, *content_path_rest = content_path.split('.')
        assert field_name == source_field.name
        assert content_path_rest == ['']
        # Make sure we only update copies (pk is None for draft-only objects deserialized from revisions)
        assert from_object.pk is None or self.clone_visitor.is_copy(from_object)
        update_rich_text_reference_in_field(
            instance=from_object,
            field_name=field_name,
            old_referenced_object=to_object,
            new_referenced_object=copy,
        )
        return True

    def _remove_stream_field_reference(
        self,
        from_object: Model,
        to_object: Model,
        source_field: Field,
        content_path: str,
    ) -> bool:
        field_name, *content_path_rest = content_path.split('.')
        assert field_name == source_field.name
        assert from_object.pk is None or self.clone_visitor.is_copy(from_object)
        remove_reference_from_streamfield_block(from_object, field_name, content_path_rest, to_object)
        return True

    def _remove_many_to_one_rel_reference(
        self,
        from_object: Model,
        to_object: Model,
        source_field: ManyToOneRel,
        content_path: str,
    ) -> bool:
        if not isinstance(from_object, ClusterableModel):
            return False
        field_name, id, *content_path_rest = content_path.split('.')
        assert field_name == source_field.name
        assert field_name == source_field.related_name
        manager = getattr(from_object, field_name)
        assert isinstance(manager, Manager)
        manager.get_object_list()  # type: ignore[attr-defined]
        referencing_object = manager.get(id=id)
        assert self.clone_visitor.is_copy(referencing_object)
        child_field_name, *child_content_path = content_path_rest
        child_field = referencing_object._meta.get_field(child_field_name)
        if isinstance(child_field, StreamField):
            remove_reference_from_streamfield_block(referencing_object, child_field_name, child_content_path, to_object)
            return True
        if isinstance(child_field, RichTextField):
            assert child_content_path == ['']
            remove_rich_text_reference_from_field(referencing_object, child_field_name, to_object)
            return True
        if isinstance(child_field, (ForeignKey, GenericForeignKey)):
            # A GenericForeignKey has no `null` attribute, but it can always be cleared by setting it to None.
            if isinstance(child_field, GenericForeignKey) or child_field.null:
                setattr(referencing_object, child_field_name, None)
                return True
            self._drop_or_report_unclearable_reference(referencing_object, child_field_name)
            return False
        raise TypeError('Unexpected child field type')

    def _remove_foreign_key_reference(
        self,
        from_object: Model,
        source_field: ForeignKey,
    ) -> bool:
        if source_field.null:
            setattr(from_object, source_field.name, None)
            return True
        self._drop_or_report_unclearable_reference(from_object, source_field.name)
        return False

    def _remove_rich_text_reference(
        self,
        from_object: Model,
        to_object: Model,
        source_field: RichTextField,
        content_path: str,
    ) -> bool:
        field_name, *content_path_rest = content_path.split('.')
        assert field_name == source_field.name
        assert content_path_rest == ['']
        assert from_object.pk is None or self.clone_visitor.is_copy(from_object)
        remove_rich_text_reference_from_field(from_object, field_name, to_object)
        return True

    def remove_reference(self, from_object: Model, to_object: Model, source_field: Field, content_path: str) -> bool:
        """Remove a reference to an object that was deliberately skipped during copying."""
        if isinstance(source_field, StreamField):
            return self._remove_stream_field_reference(from_object, to_object, source_field, content_path)
        if isinstance(source_field, ManyToOneRel):
            return self._remove_many_to_one_rel_reference(from_object, to_object, source_field, content_path)
        if isinstance(source_field, ForeignKey):
            return self._remove_foreign_key_reference(from_object, source_field)
        if isinstance(source_field, RichTextField):
            return self._remove_rich_text_reference(from_object, to_object, source_field, content_path)
        raise TypeError('Unexpected source field type')

    def update_reference(self, from_object: Model, to_object: Model, source_field: Field, content_path: str) -> bool:
        """
        Update the reference to `to_object` in the field `source_field` of `from_object` at `content_path`.

        Returns true if and only if the instance was updated.
        """
        if _is_excluded_model(to_object._meta.model):
            return False
        if isinstance(to_object, Page):
            # References to pages (e.g., from the reference index or rich text) usually give us a base `Page`, but page
            # copies are registered with their specific class
            to_object = to_object.specific

        try:
            copy = self.clone_visitor.get_copy(to_object)
        except KeyError:
            if self.clone_visitor.is_skipped_reference_target(to_object):
                return self.remove_reference(from_object, to_object, source_field, content_path)
            if self.clone_visitor.is_copy(to_object):
                logger.trace(
                    f'Trying to update reference in {type(from_object).__name__} {from_object.pk} at path '
                    f"'{content_path}' that is already a copy: {type(to_object).__name__} {to_object.pk}"
                )
            else:
                logger.warning(
                    f"Cannot update reference in {type(from_object).__name__} {from_object.pk} at path '{content_path}': "
                    f'Could not find copy for {type(to_object).__name__} {to_object.pk}'
                )
            return False

        if isinstance(source_field, StreamField):
            return self._update_stream_field_reference(from_object, to_object, copy, source_field, content_path)
        if isinstance(source_field, ManyToOneRel):
            return self._update_many_to_one_rel_reference(from_object, to_object, copy, source_field, content_path)
        if isinstance(source_field, ForeignKey):
            return self._update_foreign_key_reference(from_object, to_object, copy, source_field, content_path)
        if isinstance(source_field, RichTextField):
            return self._update_rich_text_reference(from_object, to_object, copy, source_field, content_path)
        raise TypeError('Unexpected source field type')

    def update_indexed_references(
        self,
        instance: Model,
        filter_reference: Callable[[ReferenceIndex], bool] | None = None,
    ) -> list[str]:
        update_fields = set()
        for ref in ReferenceIndex.get_references_for_object(instance):
            if filter_reference is not None and not filter_reference(ref):
                continue
            to_model = ref.to_content_type.model_class()
            try:
                to_object = ref.to_content_type.get_object_for_this_type(id=ref.to_object_id)
            except to_model.DoesNotExist:
                from_model = ref.content_type.model_class()
                from_object = from_model.objects.get(id=ref.object_id)
                from_original_pk = self.clone_visitor._get_original_pk(from_object)
                logger.warning(
                    f'Cannot update reference: {from_model.__name__} {ref.object_id} (copy of {from_original_pk}) '
                    f'references {to_model.__name__} {ref.to_object_id}, which does not exist. Keeping broken '
                    'reference in place.'
                )
                continue
            updated = self.update_reference(
                from_object=instance,
                to_object=to_object,
                source_field=ref.source_field,
                content_path=ref.content_path,
            )
            if updated:
                update_fields.add(ref.source_field.name)
        return list(update_fields)

    def update_page_draft(self, page: Page) -> list[str]:
        updated_fields = []
        if page.latest_revision:
            assert isinstance(page.latest_revision, Revision)
            rev_obj = page.latest_revision.as_object()
            assert rev_obj.pk == page.pk
            # Update but don't save `rev_obj`. (Otherwise we'd overwrite published pages with drafts. We just want to
            # create a revision out of `rev_obj` and save that.
            # We set `skip_page_draft=True` to skip updating the latest revision of `rev_obj` because that would be an
            # infinite loop.
            # The reference index records the references of the page, not of its draft, so we extract the references
            # from the draft instead.
            updated = self.update_instance(rev_obj, save=False, skip_page_draft=True, skip_indexed_references=True)
            if self.update_extractable_references(rev_obj):
                updated = True
            if updated:
                # A draft need not validate against live content (see `_copy_instance_revision()`)
                new_rev = rev_obj.save_revision(changed=False, clean=False)
                if page.live_revision_id == page.latest_revision_id:
                    # `Page.copy()` makes the revision it creates both the latest and the live one, even if the
                    # original has an unpublished draft, so the live one still references the originals as well. (It
                    # never leaves a live revision distinct from the latest one that we would have to update too.)
                    page.live_revision = new_rev
                    updated_fields.append('live_revision')
                page.latest_revision = new_rev
                updated_fields.append('latest_revision')
        return updated_fields

    def visit(self, node: TreeNode) -> None:
        self.update_instance(node.instance)


def copy_root_pages(
    root_page: PlanRootPage | DocumentationRootPage,
    title_suffix: str | None = None,
) -> list[tuple[Page, Page]]:
    """
    Copy the given root page and all its translations.

    A root page can be, e.g., a plan root page or a documentation root page.

    A suffix can be appended to the title field of the root page using the argument `title_suffix` (defaults to `''`).
    If a suffix is appended, a space is put before it.

    Returns a list of (original, copy) tuples for the root page and each of its translations.
    """
    if title_suffix is None:
        title_suffix = ''

    if title_suffix:
        title_suffix = ' ' + title_suffix

    update_attrs = {
        'title': root_page.title + title_suffix,
        'slug': root_page.default_slug_for_copying(),
    }
    root_page_copy = root_page.copy(recursive=True, update_attrs=update_attrs)
    copies: list[tuple[Page, Page]] = [(root_page, root_page_copy)]
    for page in root_page.get_translations():
        assert isinstance(page, (PlanRootPage, DocumentationRootPage))
        update_attrs = {
            'title': page.title + title_suffix,
            'slug': page.default_slug_for_copying(),
        }
        translation_copy = page.copy(recursive=True, update_attrs=update_attrs)
        copies.append((page, translation_copy))
    _link_translations_of_page_copies(copies)
    return copies


def _link_translations_of_page_copies(root_page_copies: list[tuple[Page, Page]]) -> None:
    """
    Give the copied pages translation keys that link them to each other like their originals.

    `Page.copy()` gives each page it copies a new random translation key. As we copy the page tree of each locale
    separately, the copies would otherwise not be translations of each other.

    `root_page_copies` contains (original, copy) tuples of root pages, as returned by `copy_root_pages()`. The trees
    rooted at an original and its copy must be isomorphic.

    The trees of different locales need not be isomorphic (e.g., a page may be missing in some locale), as we never
    pair pages of different trees. We pair each page of an original tree with its copy, and the copies of pages
    sharing a translation key get the same new translation key.
    """
    new_translation_keys: dict[UUID, UUID] = {}
    for original_root, root_copy in root_page_copies:
        # `Page.copy()` copies the children of each page in path order, so the copy of the n-th page of the original
        # tree is the n-th page of the copied tree
        original_keys = original_root.get_descendants(inclusive=True).order_by('path').values_list('translation_key', flat=True)
        copy_pks = root_copy.get_descendants(inclusive=True).order_by('path').values_list('pk', flat=True)
        for original_key, copy_pk in zip(original_keys, copy_pks, strict=True):
            new_key = new_translation_keys.setdefault(original_key, uuid4())
            Page.objects.filter(pk=copy_pk).update(translation_key=new_key)
        root_copy.translation_key = new_translation_keys[original_root.translation_key]


def copy_page_translation_data(clone_visitor: CloneVisitor) -> None:
    """
    Copy the wagtail-localize data of the original pages for the page copies.

    For a page that wagtail-localize translated, it records the translation source, the locales it has been translated
    into and the translated strings. Without these records, the admin would, e.g., not offer to sync translations of
    the copies, and a translation copy would no longer be edited in the translation editor.

    A translation source is a snapshot of the source page's content as of the last time its translations were synced,
    and the translated strings belong to that snapshot. So we copy the snapshot of the original (with references
    updated to point to the copies) rather than taking a new one of the page copy. Hence this must be called after all
    copies have been created.
    """
    update_references_visitor = UpdateReferencesVisitor(clone_visitor)
    page_copies = {pk: copy for (model, pk), copy in clone_visitor.copies.items() if issubclass(model, Page)}
    # Several sources (one per locale) may share the translated strings of an object, so we copy them once per object.
    # Map the key of each original object to the original, its copy and the snapshots of all its sources.
    objects_to_copy: dict[UUID, tuple[TranslatableObject, TranslatableObject, list[Page]]] = {}
    for original in Page.objects.filter(pk__in=page_copies).order_by('path'):
        source = TranslationSource.objects.get_for_instance_or_none(original)
        if source is None:
            continue
        page_copy = Page.objects.get(pk=page_copies[original.pk].pk).specific
        source_copy, source_instance = _copy_translation_source(source, page_copy, update_references_visitor)
        for translation in source.translations.all():
            Translation.objects.create(
                source=source_copy,
                target_locale_id=translation.target_locale_id,
                enabled=translation.enabled,
                translations_last_updated_at=translation.translations_last_updated_at,
                destination_last_updated_at=translation.destination_last_updated_at,
            )
        _, _, snapshots = objects_to_copy.setdefault(source.object_id, (source.object, source_copy.object, []))
        snapshots.append(source_instance)
    for original_object, object_copy, snapshots in objects_to_copy.values():
        _copy_translation_contexts(original_object, object_copy, snapshots, clone_visitor)


def _copy_translation_source(
    source: TranslationSource,
    page_copy: Page,
    update_references_visitor: UpdateReferencesVisitor,
) -> tuple[TranslationSource, Page]:
    """
    Create a translation source for `page_copy` from the snapshot in `source`, the source of the original page.

    Returns the new source and the page copy with the content of the new source.

    The snapshot may be from before a change to the data model, as migrations of StreamFields do not migrate the
    snapshots. If the StreamField data of the snapshot does not fit the current blocks, or wagtail-localize cannot
    extract the segments of the snapshot, the new source is a snapshot of the current content of the page copy instead,
    as syncing the translations of the copy would take.
    """
    content = json.loads(source.content_json)
    if _snapshot_fits_stream_blocks(type(page_copy), content):
        snapshot_copy = _copy_translation_source_snapshot(source, page_copy, content, update_references_visitor)
        if snapshot_copy is not None:
            return snapshot_copy
    else:
        logger.warning(
            f'The translation source snapshot of {type(page_copy).__name__} {page_copy.pk} does not fit the current '
            'blocks; taking a new snapshot of the page copy instead'
        )
    source_copy, created = TranslationSource.get_or_create_from_instance(page_copy)
    assert created
    TranslationSource.objects.filter(pk=source_copy.pk).update(created_at=source.created_at)
    return source_copy, page_copy


def _copy_translation_source_snapshot(
    source: TranslationSource,
    page_copy: Page,
    content: dict[str, Any],
    update_references_visitor: UpdateReferencesVisitor,
) -> tuple[TranslationSource, Page] | None:
    """Create the translation source for `page_copy` from the snapshot `content`, or return None if that fails."""
    source_instance = page_copy.with_content_json(content)
    try:
        with transaction.atomic():
            update_references_visitor.update_instance(source_instance, save=False, skip_page_draft=True)
            update_references_visitor.update_extractable_references(source_instance)
            source_copy, created = TranslationSource.get_or_create_from_instance(source_instance)
    except Exception:
        logger.opt(exception=True).warning(
            f'Cannot copy the translation source snapshot of {type(page_copy).__name__} {page_copy.pk}; taking a new '
            'snapshot of the page copy instead'
        )
        return None
    assert created
    TranslationSource.objects.filter(pk=source_copy.pk).update(
        schema_version=source.schema_version,
        created_at=source.created_at,
        last_updated_at=source.last_updated_at,
    )
    return source_copy, source_instance


def _snapshot_fits_stream_blocks(model: type[Model], content: dict[str, Any]) -> bool:
    """Return true if the StreamField data in the snapshot `content` of a `model` instance fits its current blocks."""
    for field in model._meta.get_fields():
        if not isinstance(field, StreamField) or field.name not in content:
            continue
        raw_data = content[field.name]
        if isinstance(raw_data, str):
            try:
                raw_data = json.loads(raw_data) if raw_data else None
            except ValueError:
                return False
        if raw_data is not None and not _raw_data_fits_block(field.stream_block, raw_data):
            return False
    return True


def _raw_data_fits_block(block: Block, raw_data: Any) -> bool:
    """
    Return true if the raw StreamField data `raw_data` has the shape that `block` expects.

    This only checks the kinds of values that compound blocks expect, as that is what changes when, e.g., a list block
    becomes a struct block. The values of other blocks are not checked.
    """
    if isinstance(block, StreamBlock):
        return isinstance(raw_data, list) and all(_raw_stream_child_fits_block(block, child) for child in raw_data)
    if isinstance(block, ListBlock):
        return isinstance(raw_data, list) and all(
            _raw_data_fits_block(block.child_block, _get_raw_list_item_value(item)) for item in raw_data
        )
    if isinstance(block, StructBlock):
        if raw_data is None:
            # Stored by blocks that used to be `StaticBlock`s (see `pages.wagtail_localize_compat`)
            return True
        return isinstance(raw_data, dict) and all(
            _raw_data_fits_block(child_block, raw_data[name])
            for name, child_block in block.child_blocks.items()
            if name in raw_data
        )
    return True


def _raw_stream_child_fits_block(block: StreamBlock, child: Any) -> bool:
    if not isinstance(child, dict) or child.get('type') not in block.child_blocks:
        return False
    return _raw_data_fits_block(block.child_blocks[child['type']], child.get('value'))


def _get_raw_list_item_value(item: Any) -> Any:
    # List blocks store their items either as plain values (legacy format) or as dicts with an ID (block format)
    if isinstance(item, dict) and item.get('type') == 'item' and 'value' in item:
        return item['value']
    return item


def _copy_translation_contexts(
    original_object: TranslatableObject,
    object_copy: TranslatableObject,
    snapshots: list[Page],
    clone_visitor: CloneVisitor,
) -> None:
    """
    Copy the translated strings and segment overrides made in the contexts of `original_object`.

    `snapshots` contains, for each translation source of `original_object`, the page copy with the content of that
    source.
    """
    for context in TranslationContext.objects.filter(object=original_object):
        context_copy, _ = TranslationContext.objects.get_or_create(
            object=object_copy,
            path_id=context.path_id,
            defaults={'path': context.path, 'field_path': context.field_path},
        )
        string_translations = list(StringTranslation.objects.filter(context=context))
        for string_translation in string_translations:
            string_translation.pk = None
            string_translation.context = context_copy
        StringTranslation.objects.bulk_create(string_translations)
        segment_overrides = []
        for segment_override in SegmentOverride.objects.filter(context=context):
            if not _update_segment_override_reference(segment_override, context_copy, snapshots, clone_visitor):
                continue
            segment_override.pk = None
            segment_override.context = context_copy
            segment_overrides.append(segment_override)
        SegmentOverride.objects.bulk_create(segment_overrides)


def _update_segment_override_reference(
    segment_override: SegmentOverride,
    context_copy: TranslationContext,
    snapshots: list[Page],
    clone_visitor: CloneVisitor,
) -> bool:
    """
    Make a segment override that references an object (e.g., an overridden image) reference the object's copy.

    Returns false if the override must be dropped. That is the case if it references an object that has been skipped
    when copying, or if we cannot tell whether it references an object at all.
    """
    resolved, target_model = _get_segment_override_target_model(context_copy, snapshots)
    if not resolved:
        # None of the translation sources has content at the path, so wagtail-localize won't use the override unless
        # the content reappears. We cannot tell whether the override references an object of the original plan.
        return False
    if target_model is None:
        return True
    target = target_model._default_manager.filter(pk=json.loads(segment_override.data_json)).first()
    if target is None:
        return True
    if isinstance(target, Page):
        target = target.specific
    if clone_visitor.is_skipped_reference_target(target):
        return False
    if clone_visitor.has_copy(target):
        segment_override.data_json = json.dumps(clone_visitor.get_copy(target).pk)
    return True


def _get_segment_override_target_model(
    context: TranslationContext,
    snapshots: list[Page],
) -> tuple[bool, type[Model] | None]:
    """
    Return the model referenced by segment overrides in `context`, resolving the context in a snapshot containing it.

    The first component of the result is false if no snapshot contains content at the path of the context. The second
    component is the model, or None if segment overrides in the context don't reference model instances.
    """
    for snapshot in snapshots:
        try:
            field_path = context.get_field_path(snapshot)
            return True, _get_overridable_segment_target_model(type(snapshot), field_path.split('.'))
        except LookupError, FieldDoesNotExist:
            continue
    return False, None


def _get_overridable_segment_target_model(model: type[Model], field_path: list[str]) -> type[Model] | None:
    """
    Return the model referenced by overridable segments at the given wagtail-localize field path in `model`.

    Returns None if overridable segments at the field path don't reference model instances (e.g., URLs).
    """
    field = model._meta.get_field(field_path[0])
    if isinstance(field, ForeignKey):
        return field.related_model
    if isinstance(field, ManyToOneRel):
        return _get_overridable_segment_target_model(field.related_model, field_path[1:])
    if isinstance(field, StreamField):
        return _get_overridable_segment_target_block_model(field.stream_block, field_path[1:])
    return None


def _get_overridable_segment_target_block_model(block: Block, field_path: list[str]) -> type[Model] | None:
    """Like `_get_overridable_segment_target_model()`, but for a field path within a block."""
    for component in field_path:
        if isinstance(block, ListBlock):
            block = block.child_block
        elif isinstance(block, (StructBlock, StreamBlock)):
            block = block.child_blocks[component]
        else:
            return None
    if isinstance(block, ChooserBlock):
        return block.model_class
    return None


def _copy_instance_revision(
    instance: RevisionMixin,
    clone_visitor: CloneVisitor,
    update_references_visitor: UpdateReferencesVisitor,
) -> None:
    def clear_impossible_draft_state() -> None:
        update_fields = []
        if instance.latest_revision is not None:
            instance.latest_revision = None
            update_fields.append('latest_revision')
        if isinstance(instance, DraftStateMixin) and instance.has_unpublished_changes:
            instance.has_unpublished_changes = False
            update_fields.append('has_unpublished_changes')
        if update_fields:
            instance.save(update_fields=update_fields)

    try:
        if instance.latest_revision is None:
            return
        rev_obj = instance.latest_revision.as_object()
    except Exception as exc:
        # Some non-ClusterableModel models with i18n fields that reference FKs
        # (e.g., default_language_field='plan__primary_language_lowercase') cannot be
        # deserialized from revision content because the FK isn't in the serialized data.
        # Clear the stale reference to the original's revision.
        model_name = type(instance).__name__
        logger.opt(exception=True).warning(
            f'Failed to deserialize revision for {model_name} pk={instance.pk}, skipping ({type(exc).__name__}: {exc})'
        )
        clear_impossible_draft_state()
        return
    # as_object() sets pk from the revision's content_object (the original), so fix it to the copy's pk
    rev_obj.pk = instance.pk
    if hasattr(rev_obj, 'uuid'):
        rev_obj.uuid = instance.uuid  # type: ignore[attr-defined]
    if hasattr(rev_obj, 'copy_of'):
        rev_obj.copy_of = instance.copy_of  # type: ignore[attr-defined]
    # Update but don't save `rev_obj`. (Otherwise we'd overwrite published instances with drafts. We just want to
    # create a revision out of `rev_obj` and save that.)
    update_references_visitor.update_instance(rev_obj, save=False)
    # `update_instance` handles fields with extract_references (e.g., RichTextField) via `update_indexed_references`,
    # but only for models registered in Wagtail's ReferenceIndex. Models with a ParentalKey (like Action) are not
    # directly indexed because Wagtail expects references to be tracked at the parent level. However, since Plan has
    # `wagtail_reference_index_ignore=True`, Action's references are never tracked. We therefore call
    # `update_extractable_references` directly on rev_obj to update any embedded references (e.g., indicator
    # references in action description drafts).
    update_references_visitor.update_extractable_references(rev_obj)
    draft_attributes = getattr(rev_obj, 'draft_attributes', None)
    if draft_attributes:
        draft_attributes.replace_references(clone_visitor)
    # Copy the draft as it is: it need not validate against the live content, e.g., it may take an identifier that
    # another object has been given since. That only matters if someone publishes it.
    new_rev = rev_obj.save_revision(changed=False, clean=False)
    instance.latest_revision = new_rev
    instance.save(update_fields=['latest_revision'])


def copy_revisions(clone_visitor: CloneVisitor):
    update_references_visitor = UpdateReferencesVisitor(clone_visitor)
    for instance in clone_visitor.copies.values():
        if not isinstance(instance, RevisionMixin):
            continue
        if isinstance(instance, Page):
            continue  # Page revisions handled by UpdateReferencesVisitor.update_page_draft()
        if instance.latest_revision is None:
            if isinstance(instance, DraftStateMixin) and instance.has_unpublished_changes:
                instance.has_unpublished_changes = False
                instance.save(update_fields=['has_unpublished_changes'])
            continue
        _copy_instance_revision(instance, clone_visitor, update_references_visitor)


def delete_superseded_page_revisions(clone_visitor: CloneVisitor) -> None:
    """
    Delete the revisions of the page copies except their latest and live ones.

    `Page.copy()` copies all revisions of a page, but we only update the references in its latest one (see
    `UpdateReferencesVisitor.update_page_draft()`). The older ones would thus still reference objects of the original
    plan, which reverting to such a revision would bring back. Like for the other copied objects, we start with a clean
    slate revision-wise instead. Must be called after the references have been updated.
    """
    page_copy_pks = [copy.pk for (model, _), copy in clone_visitor.copies.items() if issubclass(model, Page)]
    page_copies = Page.objects.filter(pk__in=page_copy_pks)
    kept_revision_ids = {
        revision_id
        for revision_ids in page_copies.values_list('latest_revision_id', 'live_revision_id')
        for revision_id in revision_ids
        if revision_id is not None
    }
    page_content_type = ContentType.objects.get_for_model(Page)
    superseded_revisions = Revision.objects.filter(
        base_content_type=page_content_type,
        object_id__in=[str(pk) for pk in page_copy_pks],
    ).exclude(pk__in=kept_revision_ids)
    superseded_revisions.delete()


def copy_collection_with_contents(collection: Collection, clone_visitor: CloneVisitor):
    images_or_documents: chain[AbstractImage | AbstractDocument] = chain(
        AplansImage.objects.filter(collection_id=collection.pk),
        AplansDocument.objects.filter(collection_id=collection.pk),
    )
    visit_tree(collection, {}, clone_visitor)
    for image_or_document in images_or_documents:
        file = image_or_document.file
        assert file.name is not None
        # If the source file is missing on storage, don't create a copy row.
        # Otherwise the new row would point at the (still-missing) source path,
        # which means source and copy share an S3 key — a duplicate-path
        # time bomb that would orphan both rows the next time either is deleted.
        if not file.storage.exists(file.name):
            logger.warning(
                f'Skipping copy of collection item {image_or_document}: source file {file.name!r} does not exist on storage'
            )
            clone_visitor.register_skipped_reference_target(image_or_document)
            continue
        original_model = type(image_or_document)
        original_pk = image_or_document.pk
        # Tags are stored with a generic foreign key, so saving the copy doesn't copy them
        tags = list(image_or_document.tags.all())
        visit_tree(image_or_document, {}, clone_visitor)
        image_or_document.collection = collection
        try:
            content_file = ContentFile(file.read(), name=file.name)
            filename = file.name.split('/')[-1]
            file.save(filename, content_file)
        except FileNotFoundError as e:
            # Race: source file disappeared between the existence check and
            # the read. Roll back the row that visit_tree just created so we
            # don't leave a duplicate-path time bomb behind.
            logger.warning(f'File copy failed for collection item {image_or_document}: {e}')
            clone_visitor.unregister_copy(image_or_document)
            clone_visitor.register_skipped_reference_target_key(original_model, original_pk)
            image_or_document.delete()
            continue
        # Set the tags before saving so that the copy is indexed for search with them
        image_or_document.tags.set(tags)
        image_or_document.save()


def _new_site_hostname(old_plan: Plan, new_plan_identifier: str) -> str:
    old_identifier = old_plan.identifier
    old_plan.identifier = new_plan_identifier
    new_site_hostname = old_plan.default_hostname()
    old_plan.identifier = old_identifier
    if not new_site_hostname:
        raise ValueError(f"Cannot determine hostname for plan '{new_plan_identifier}': no hostname plan domains configured")
    return new_site_hostname


@contextmanager
def _default_skip_page_synchronization() -> Generator[None]:
    """
    Make `Category.save` and `CategoryType.save` skip `synchronize_pages()` for this context.

    Wagtail's `save_revision` calls `self.save(update_fields=[...])` internally without any
    way to forward `skip_page_synchronization=True`, which would otherwise trigger
    `synchronize_pages()` and grow duplicate CategoryTypePage/CategoryPage trees during
    plan copy. The two `save` methods consult `skip_page_synchronization_ctx` and treat it
    as an implicit skip flag; setting it here is safe under concurrency (contextvars are
    per-async-task / per-thread) and nests correctly.
    """
    token = skip_page_synchronization_ctx.set(True)
    try:
        yield
    finally:
        skip_page_synchronization_ctx.reset(token)


def get_cluster_related_objects(instance: Model) -> Generator[tuple[str, Model]]:
    """
    Return objects that have a parental key to the given model instance.

    This is not recursive. More complex data models would probably need recursion, but for our current model, this
    should do.
    """
    if isinstance(instance, ClusterableModel):
        for child_relation in get_all_child_relations(instance):
            assert isinstance(child_relation.remote_field, ParentalKey)
            field_name = child_relation.get_accessor_name()
            manager = getattr(instance, field_name)
            for x in manager.get_object_list():
                yield field_name, x


def register_page_copies(clone_visitor: CloneVisitor, original_root: Page, root_copy: Page):
    """
    Register the pages in the tree rooted at `root_copy` as copies of those rooted at `original_root`.

    Also registers objects "owned" by the pages, i.e., objects with a parental key to a page, except those that
    `Page.copy()` does not copy (e.g., comments).

    The two page trees must be isomorphic.
    """
    original_pages = original_root.get_descendants(inclusive=True).specific()
    page_copies = root_copy.get_descendants(inclusive=True).specific()
    for original_page, page_copy in zip(original_pages, page_copies, strict=True):
        assert type(original_page) is type(page_copy)
        clone_visitor.register_copy(original_page, page_copy)
        uncopied_fields = {*original_page.default_exclude_fields_in_copy, *original_page.exclude_fields_in_copy}
        original_children = (
            obj for field_name, obj in get_cluster_related_objects(original_page) if field_name not in uncopied_fields
        )
        copy_children = (obj for field_name, obj in get_cluster_related_objects(page_copy) if field_name not in uncopied_fields)
        for original_child, child_copy in zip(original_children, copy_children, strict=True):
            clone_visitor.register_copy(original_child, child_copy)


def may_copy_indicators(plan: Plan) -> bool:
    return not plan.shared_indicators().exists() and not plan.indicators.filter(common__isnull=False).exists()


def _validate_copy_plan_args(plan: Plan, new_plan_identifier: str, new_site_hostname: str, copy_indicators: bool) -> None:
    """
    Validate arguments for copy_plan before any mutations.

    Raises ValueError if validation fails.
    """
    if Plan.objects.filter(identifier=new_plan_identifier).exists():
        raise ValueError(f"A plan with identifier '{new_plan_identifier}' already exists")
    if Site.objects.filter(hostname=new_site_hostname).exists():
        raise ValueError(f"A site with hostname '{new_site_hostname}' already exists")

    if copy_indicators:
        if plan.shared_indicators().exists():
            assert not may_copy_indicators(plan)
            raise ValueError('Cannot copy indicators as the plan shares indicators with another plan')
        # We decided not to copy organizations and common indicators. So the unique constraint on `(common_id,
        # organization_id)` in `Indicator` prevents us from copying indicators that are instances of a common indicator.
        if plan.indicators.filter(common__isnull=False).exists():
            assert not may_copy_indicators(plan)
            raise ValueError('Cannot copy indicators as some are instances of a common indicator')
        assert may_copy_indicators(plan)

    _validate_unique_field_copy_policies(plan, copy_indicators)


def _copy_collection_site_and_pages(
    plan: Plan,
    clone_visitor: CloneVisitor,
    root_page_title_suffix: str | None,
) -> tuple[Plan, Page]:
    """
    Copy the collection, site, and plan root pages.

    Returns a (plan_copy, root_page_copy) tuple where plan_copy is a fresh Plan instance
    with the original plan's PK (not yet cloned itself) and root_page_copy is the copied root page.
    """
    # Work on fresh `Plan` objects because `visit_tree` changes its first argument. We just want to get stuff into
    # the visitor's copy cache (and the DB of course).
    root_collection = Plan.objects.get(pk=plan.pk).root_collection
    if root_collection:
        copy_collection_with_contents(root_collection, clone_visitor)
    site = Plan.objects.get(pk=plan.pk).site
    assert site
    visit_tree(site, {}, clone_visitor)
    assert isinstance(site.root_page.specific, PlanRootPage)
    root_page_copies = copy_root_pages(
        root_page=site.root_page.specific,
        title_suffix=root_page_title_suffix,
    )
    for original_root, root_copy in root_page_copies:
        register_page_copies(clone_visitor, original_root, root_copy)
    root_page_copy = root_page_copies[0][1]
    plan_copy = Plan.objects.get(pk=plan.pk)
    # Hack to avoid site (and root page) initialization in Plan.save()  # noqa: FIX004
    plan_copy._site_created = True
    return plan_copy, root_page_copy


def _copy_plan_with_structure(plan_copy: Plan, clone_visitor: CloneVisitor) -> None:
    """Copy the plan and all related objects defined in PLAN_CLONE_STRUCTURE, with signals temporarily disabled."""
    with ExitStack() as stack:
        # Disconnect signals to prevent creating related model instances when saving the plan
        stack.enter_context(temp_disconnect_signal(signals.post_save, create_notification_settings, Plan))
        stack.enter_context(temp_disconnect_signal(signals.post_save, create_plan_features_and_sync_group_permissions, Plan))
        stack.enter_context(
            temp_disconnect_signal(signals.post_save, create_site_general_content, Plan, 'create_site_general_content')
        )
        # We leave the signal update_plan_domain_deploy_info enabled
        visit_tree(plan_copy, PLAN_CLONE_STRUCTURE, clone_visitor)


def _copy_documentation_pages(
    plan: Plan,
    plan_copy: Plan,
    root_page_title_suffix: str | None,
    clone_visitor: CloneVisitor,
) -> None:
    """Copy all documentation page hierarchies and link them to the plan copy."""
    for documentation_root_page in plan.documentation_root_pages.all():
        doc_page_copies = copy_root_pages(
            root_page=documentation_root_page,
            title_suffix=root_page_title_suffix,
        )
        for original_doc_root, doc_root_copy in doc_page_copies:
            register_page_copies(clone_visitor, original_doc_root, doc_root_copy)
        doc_root_page_copy = doc_page_copies[0][1]
        assert isinstance(doc_root_page_copy, DocumentationRootPage)
        doc_root_page_copy.plan = plan_copy
        doc_root_page_copy.save(update_fields=['plan'])


def _copy_attribute_types(plan: Plan, clone_visitor: CloneVisitor) -> list[AttributeType]:
    """
    Copy all attribute types scoped to the plan or its category types.

    Attribute types use generic foreign keys, so we need to copy them separately rather than through the
    relation tree. Returns the list of original attribute type instances (not the copies).
    """
    # Materialize in a list because we'll update them in place
    attribute_types = _get_attribute_types_for_copying(plan)
    for at in attribute_types:
        visit_tree(at, ATTRIBUTE_TYPE_CLONE_STRUCTURE, clone_visitor)
    return attribute_types


def _get_plan_and_category_type_scope_q(plan: Plan) -> Q:
    """Return a filter for models with a generic `scope` that matches the plan and its category types."""
    plan_ct = ContentType.objects.get_for_model(Plan)
    category_type_ct = ContentType.objects.get_for_model(CategoryType)
    return Q(scope_content_type=plan_ct, scope_id=plan.pk) | Q(
        scope_content_type=category_type_ct, scope_id__in=plan.category_types.values('pk')
    )


def _copy_dataset_schemas(plan: Plan, clone_visitor: CloneVisitor) -> list[DatasetSchema]:
    """
    Copy the dataset schemas scoped to the plan or its category types.

    Returns the list of copies. Must be called after the plan's category types have been copied.
    """
    scope_q = _get_plan_and_category_type_scope_q(plan)
    scoped_schema_ids = DatasetSchemaScope.objects.filter(scope_q).values('schema_id')
    # Materialize in a list because `visit_tree()` turns each original into its copy
    schemas = list(DatasetSchema.objects.filter(pk__in=scoped_schema_ids))
    for schema in schemas:
        visit_tree(schema, DATASET_SCHEMA_CLONE_STRUCTURE, clone_visitor)
    return schemas


def _copy_print_layout_customization(plan: Plan, clone_visitor: CloneVisitor) -> None:
    """Copy the plan's customization of the print layout of actions in reports, if any."""
    customization = ReportActionPrintLayoutCustomization.objects.filter(plan=plan).first()
    if customization is None:
        return
    visit_tree(customization, {}, clone_visitor)


def _copy_dimension_scopes(plan: Plan, clone_visitor: CloneVisitor) -> None:
    """
    Scope the dataset dimensions of the plan and its category types also to the copies of these.

    The dimensions themselves are shared between the original and the copy. Must be called after the plan's category
    types have been copied.
    """
    for dimension_scope in DimensionScope.objects.filter(_get_plan_and_category_type_scope_q(plan)):
        visit_tree(dimension_scope, {}, clone_visitor)


def _copy_datasets(clone_visitor: CloneVisitor) -> list[Dataset]:
    """
    Copy the datasets of the copied actions and categories.

    Returns the list of copies. Must be called after the actions, the categories and the dataset schemas have been
    copied.
    """
    scope_q = Q(pk__in=[])
    for model in (Action, Category):
        original_pks = [pk for copied_model, pk in clone_visitor.copies if copied_model is model]
        scope_q |= Q(scope_content_type=ContentType.objects.get_for_model(model), scope_id__in=original_pks)
    # Materialize in a list because `visit_tree()` turns each original into its copy
    datasets = list(Dataset.objects.filter(scope_q))
    for dataset in datasets:
        visit_tree(dataset, DATASET_CLONE_STRUCTURE, clone_visitor)
    return datasets


def _copy_indicators(plan: Plan, clone_visitor: CloneVisitor) -> list[Indicator]:
    """Copy all indicators and dimensions of the plan. Returns the list of copied indicator instances."""
    indicators = list(plan.indicators.all())
    for indicator in indicators:
        visit_tree(indicator, INDICATOR_CLONE_STRUCTURE, clone_visitor)
    for dimension in Dimension.objects.filter(id__in=plan.dimensions.values_list('dimension_id')):
        visit_tree(dimension, DIMENSION_CLONE_STRUCTURE, clone_visitor)
    return indicators


def _clone_plan_objects(
    plan: Plan,
    clone_visitor: CloneVisitor,
    root_page_title_suffix: str | None,
    copy_indicators: bool,
) -> Plan:
    """
    Perform the actual cloning of all plan objects within a transaction.

    Returns the copy of the plan.
    """
    plan_copy, root_page_copy = _copy_collection_site_and_pages(plan, clone_visitor, root_page_title_suffix)
    _copy_plan_with_structure(plan_copy, clone_visitor)
    _copy_documentation_pages(plan, plan_copy, root_page_title_suffix, clone_visitor)
    attribute_types = _copy_attribute_types(plan, clone_visitor)
    dataset_schemas = _copy_dataset_schemas(plan, clone_visitor)
    _copy_dimension_scopes(plan, clone_visitor)
    _copy_print_layout_customization(plan, clone_visitor)
    datasets = _copy_datasets(clone_visitor)

    # Update root page (`plan_copy.site` should now be the site copy)
    assert plan_copy.site
    plan_copy.site.root_page = root_page_copy
    plan_copy.site.save(update_fields=['root_page'])

    indicators = _copy_indicators(plan, clone_visitor) if copy_indicators else []

    # Revisions have not been copied yet. (`Action.revisions` is not a reverse accessor, so we can't include action
    # revisions in the clone hierarchy.)
    # We decided that, when copying, we start with a clean slate revision-wise, except for the latest revision, which
    # may be the current, yet unpublished, draft. (For pages, see `delete_superseded_page_revisions()`.)
    # Note: copy_revisions runs after _copy_indicators so that indicator copies exist in clone_visitor when
    # updating references in action drafts.
    copy_revisions(clone_visitor)

    # Restore temporarily removed links
    clone_visitor.restore_removed_links()
    update_references(plan_copy, attribute_types, indicators, dataset_schemas, datasets, clone_visitor)
    delete_superseded_page_revisions(clone_visitor)
    copy_page_translation_data(clone_visitor)
    # Saving the plan copy did not grant its groups permissions on its pages and collection, as we disconnected the
    # signal handler doing that while copying. Do it now that the copy has its pages.
    sync_all_group_permissions_for_plan(plan_copy)

    return plan_copy


def copy_plan(  # noqa: PLR0913
    plan: Plan,
    new_plan_identifier: str | None = None,
    new_plan_name: str | None = None,
    general_name_suffix: str | None = None,
    root_page_title_suffix: str | None = None,
    version_name: str | None = None,
    supersede_original_plan: bool = False,
    supersede_original_actions: bool = False,
    copy_indicators: bool = False,
    new_plan_name_translations: Mapping[str, str] | None = None,
    version_name_translations: Mapping[str, str] | None = None,
) -> Plan:
    """
    Copy the given plan.

    Sets identifier and name of the copy of the plan to the given values, defaults to the result of calling
    `default_identifier_for_copying()` and `default_name_for_copying()` on the original.

    Adds the suffix given in `general_name_suffix` to the names of other models. (Defaults to no suffix.)

    Does what you expect for `root_page_title_suffix`.

    The plan version name of the copy can be specified with `version_name`. If it is None, the copy keeps the
    original's version name; an empty string removes it.

    `new_plan_name_translations` and `version_name_translations` map languages to the translations of the
    copy's name and version name. They replace the original's translations; a language they leave out or give
    an empty text for falls back to the primary-language value. Without `new_plan_name_translations`, the copy
    gets the defaults of `default_name_for_copying()` if `new_plan_name` is also None, and no translations
    otherwise. `version_name_translations` is only allowed with a `version_name`.

    If `supersede_original_plan` is true, the copy will supersede the original plan; if
    `supersede_original_actions` is true, each action copy will supersede its original.

    If `copy_indicators` is true, all indicators and dimensions of `plan` will be copied. However, this requires the
    plan to have only indicators that are not shared with another plan, otherwise we abort.

    Returns the copy.
    """
    if new_plan_identifier is None:
        new_plan_identifier = plan.default_identifier_for_copying()
    if new_plan_name is None:
        new_plan_name = plan.default_name_for_copying()
        if new_plan_name_translations is None:
            new_plan_name_translations = {language: plan.default_name_for_copying(language) for language in plan.other_languages}
    if version_name is None and version_name_translations:
        raise ValueError('Version name translations given without a version name')
    for translations in (new_plan_name_translations, version_name_translations):
        unknown_languages = set(translations or ()) - set(plan.other_languages)
        if unknown_languages:
            raise ValueError(f'Translations into languages the plan does not have: {sorted(unknown_languages)}')

    new_site_hostname = _new_site_hostname(plan, new_plan_identifier)
    _validate_copy_plan_args(plan, new_plan_identifier, new_site_hostname, copy_indicators)

    clone_visitor = CloneVisitor(
        site_hostname=new_site_hostname,
        plan_identifier=new_plan_identifier,
        plan_name=new_plan_name,
        copy_name_suffix=general_name_suffix,
        version_name=version_name,
        supersede_original_plan=supersede_original_plan,
        supersede_original_actions=supersede_original_actions,
        plan_name_translations=new_plan_name_translations,
        version_name_translations=version_name_translations,
    )

    # Copying moves rich text that is already stored (and was validated at its original
    # write). Re-running the editor-compatibility guard over every cloned node would be wasted
    # CPU and, worse, a single legacy value predating the guard would abort the whole copy.
    with skip_rich_text_validation(), _default_skip_page_synchronization(), transaction.atomic():
        return _clone_plan_objects(plan, clone_visitor, root_page_title_suffix, copy_indicators)


def update_references(
    plan_copy: Plan,
    attribute_types: list[AttributeType],
    indicators: list[Indicator],
    dataset_schemas: list[DatasetSchema],
    datasets: list[Dataset],
    clone_visitor: CloneVisitor,
):
    update_references_visitor = UpdateReferencesVisitor(clone_visitor)
    for schema in dataset_schemas:
        _delete_uncopied_dataset_schema_scopes(schema, clone_visitor)
        visit_tree(schema, DATASET_SCHEMA_CLONE_STRUCTURE, update_references_visitor)
    for dataset in datasets:
        visit_tree(dataset, DATASET_CLONE_STRUCTURE, update_references_visitor)
    visit_tree(plan_copy, PLAN_CLONE_STRUCTURE, update_references_visitor)
    update_references_in_page_tree_with_translations(plan_copy.root_page, update_references_visitor)
    for page in plan_copy.documentation_root_pages.all():
        update_references_in_page_tree_with_translations(page, update_references_visitor)
    for at in attribute_types:
        visit_tree(at, ATTRIBUTE_TYPE_CLONE_STRUCTURE, update_references_visitor)
    update_references_in_indicators(indicators, clone_visitor)
    # Drop copies that hold non-nullable references to skipped targets only now that every reference has been updated,
    # so that saving a holder's parent earlier in this function cannot re-create the row we are about to delete.
    clone_visitor.drop_reference_holders()


def update_references_in_page_tree_with_translations(root_page: Page, update_references_visitor: UpdateReferencesVisitor):
    for translation in root_page.get_translations(inclusive=True):
        for page in translation.get_descendants(inclusive=True).specific():
            update_references_visitor.update_instance(page)


def update_references_in_indicators(indicators: list[Indicator], clone_visitor: CloneVisitor):
    """
    Update references in copied indicators.

    Since Indicator has a ParentalKey to Organization, references from indicators are stored in Wagtail's
    reference index at the Organization level, not the Indicator level. We need to process references at the
    parent Organization level to update the cluster-related indicator objects, but we don't want to modify or
    save the Organization instances themselves.
    """
    from orgs.models import Organization

    update_references_visitor = UpdateReferencesVisitor(clone_visitor)

    # Set up filter to only process references whose content path is `indicators.<n>.*`, where `<n>` is the PK of an
    # indicator we copied.
    indicator_pks = {i.pk for i in indicators}

    def filter_reference(ref: ReferenceIndex) -> bool:
        parts = ref.content_path.split('.', maxsplit=2)
        if len(parts) < 2:
            return False
        field, pk_str = parts[0], parts[1]
        if field != 'indicators' or not pk_str.isdigit():
            return False
        return int(pk_str) in indicator_pks

    # Collect all organizations that contain the copied indicators
    org_ids = set()
    for indicator in indicators:
        assert clone_visitor.is_copy(indicator)
        assert indicator.organization is not None
        org_ids.add(indicator.organization_id)  # type: ignore[attr-defined]

    # Process indexed references at the Organization level
    # This updates indicators in the org's _cluster_related_objects
    for org_id in org_ids:
        org = Organization.objects.get(pk=org_id)
        # Process indexed references (this modifies cluster children in memory)
        update_references_visitor.update_indexed_references(org, filter_reference)
        # Save only the modified cluster-related indicators, not the org itself
        for _, child in get_cluster_related_objects(org):
            if isinstance(child, Indicator) and clone_visitor.is_copy(child):
                child.save()

    # Also visit the indicator tree to handle foreign keys and other references
    # in indicators and their related objects (values, goals, dimensions, etc.)
    dataset_schema_ids = set()
    for indicator in indicators:
        visit_tree(indicator, INDICATOR_CLONE_STRUCTURE, update_references_visitor)
        if indicator.dataset_schema is not None and indicator.dataset_schema_id not in dataset_schema_ids:
            _delete_uncopied_dataset_schema_scopes(indicator.dataset_schema, clone_visitor)
            visit_tree(indicator.dataset_schema, DATASET_SCHEMA_CLONE_STRUCTURE, update_references_visitor)
            dataset_schema_ids.add(indicator.dataset_schema_id)


def _delete_uncopied_dataset_schema_scopes(schema: DatasetSchema, clone_visitor: CloneVisitor) -> None:
    """
    Delete the scopes of the schema copy whose targets have not been copied.

    A schema may be processed more than once (e.g., if it is scoped to both the plan and an indicator), so keep scopes
    whose targets have already been remapped to copies.
    """
    for scope in schema.scopes.all():
        scope_target = scope.scope
        if isinstance(scope_target, Model) and (clone_visitor.has_copy(scope_target) or clone_visitor.is_copy(scope_target)):
            continue
        scope.delete()


def _to_copy_structure(structure: CloneStructure) -> dict:
    return {k: _to_copy_structure(v) for k, v in structure.items() if not isinstance(v, Excluded)}


def visit_tree(root: Model, config: CloneStructure, visitor: AbstractVisitor) -> None:
    tree = ConfigurableRelationTree(root=root, structure=_to_copy_structure(config))
    for node in RelationTreeIterator(tree=tree):
        visitor.visit(node)
