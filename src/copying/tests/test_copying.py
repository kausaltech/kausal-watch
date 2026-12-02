from __future__ import annotations

import json
from copy import copy as shallow_copy
from uuid import uuid4

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models.fields.files import FieldFile
from django.utils import timezone
from wagtail.models import Comment, GroupCollectionPermission, GroupPagePermission, Locale, Page, Revision
from wagtail.models.reference_index import ReferenceIndex
from wagtail.rich_text import RichText

import pytest
from wagtail_localize.models import (
    OverridableSegment,
    SegmentOverride,
    StringSegment,
    StringTranslation,
    Translation,
    TranslationContext,
    TranslationSource,
)
from wagtail_localize.operations import TranslationCreator

from kausal_common.datasets.models import (
    Dataset,
    DatasetMetricComputation,
    DatasetMetricValidationRule,
    DatasetSchema,
    DatasetSchemaScope,
    Dimension as DatasetDimension,
    DimensionScope,
)
from kausal_common.models.rich_text import make_editor_compatible, skip_rich_text_validation

from aplans.utils import RestrictedVisibilityModel

from actions.models.action import Action
from actions.models.attributes import AttributeRichText, AttributeType
from actions.models.category import Category, CategoryIcon, CategoryType
from actions.models.plan import Plan
from actions.tests.factories import (
    ActionContactFactory,
    ActionFactory,
    ActionStatusFactory,
    ActionTaskFactory,
    AttributeCategoryChoiceFactory,
    AttributeChoiceFactory,
    AttributeChoiceWithTextFactory,
    AttributeRichTextFactory,
    AttributeTypeChoiceOptionFactory,
    AttributeTypeFactory,
    CategoryFactory,
    CategoryTypeFactory,
    PlanFactory,
    WorkflowFactory,
)
from copying.main import (
    CloneVisitor,
    UpdateReferencesVisitor,
    _clone_plan_objects,
    _new_site_hostname,
    _snapshot_fits_stream_blocks,
    _validate_copy_plan_args,
    _validate_unique_field_copy_policy_applied,
    copy_plan,
)
from datasets.tests.factories import (
    DataPointFactory,
    DatasetFactory,
    DatasetMetricFactory,
    DatasetSchemaDimensionFactory,
    DatasetSchemaFactory,
    DatasetSchemaScopeFactory,
    DimensionCategoryFactory as DatasetDimensionCategoryFactory,
    DimensionFactory as DatasetDimensionFactory,
    DimensionScopeFactory,
)
from documentation.models import DocumentationRootPage
from documents.models import AplansDocument
from documents.tests.factories import AplansDocumentFactory
from images.models import AplansImage
from images.tests.factories import AplansImageFactory
from indicators.models.indicator import Indicator
from indicators.tests.factories import (
    ActionIndicatorFactory,
    DimensionCategoryFactory,
    IndicatorFactory,
    IndicatorGoalFactory,
    IndicatorLevelFactory,
    IndicatorValueFactory,
    RelatedIndicatorFactory,
)
from notifications.models import ContentBlock
from notifications.tests.factories import AutomaticNotificationTemplateFactory, BaseTemplateFactory
from pages.models import ActionListPage, StaticPage
from pages.tests.factories import CategoryTypePageLevelLayoutFactory, StaticPageFactory
from pages.tests.test_wagtail_localize_compat import set_legacy_null_filter
from reports.models import ReportActionPrintLayoutCustomization
from reports.tests.factories import ReportTypeFactory

pytestmark = pytest.mark.django_db


class TestValidateCopyPlanArgs:
    def test_rejects_duplicate_plan_identifier(self, plan):
        new_site_hostname = _new_site_hostname(plan, 'new-identifier')
        with pytest.raises(ValueError, match='already exists'):
            _validate_copy_plan_args(plan, plan.identifier, new_site_hostname, copy_indicators=False)

    def test_rejects_duplicate_site_hostname(self, plan_with_pages):
        assert plan_with_pages.site is not None
        existing_hostname = plan_with_pages.site.hostname
        with pytest.raises(ValueError, match='already exists'):
            _validate_copy_plan_args(plan_with_pages, 'unique-identifier', existing_hostname, copy_indicators=False)

    def test_passes_with_valid_args(self, plan):
        new_identifier = 'brand-new-plan'
        new_site_hostname = _new_site_hostname(plan, new_identifier)
        # Should not raise
        _validate_copy_plan_args(plan, new_identifier, new_site_hostname, copy_indicators=False)

    def test_rejects_shared_indicators(self, plan, indicator):
        another_plan = PlanFactory.create()
        IndicatorLevelFactory.create(plan=another_plan, indicator=indicator)
        new_identifier = 'new-plan'
        new_site_hostname = _new_site_hostname(plan, new_identifier)
        with pytest.raises(ValueError, match='shares indicators with another plan'):
            _validate_copy_plan_args(plan, new_identifier, new_site_hostname, copy_indicators=True)

    def test_rejects_common_indicator_instances(self, plan, indicator):
        assert indicator.common is not None
        new_identifier = 'new-plan'
        new_site_hostname = _new_site_hostname(plan, new_identifier)
        with pytest.raises(ValueError, match='some are instances of a common indicator'):
            _validate_copy_plan_args(plan, new_identifier, new_site_hostname, copy_indicators=True)

    @pytest.mark.parametrize('indicator__common', [None])
    def test_passes_with_copy_indicators(self, plan, indicator):
        new_identifier = 'new-plan'
        new_site_hostname = _new_site_hostname(plan, new_identifier)
        # Should not raise when indicators are not shared and have no common indicator
        _validate_copy_plan_args(plan, new_identifier, new_site_hostname, copy_indicators=True)


def get_page_copy(page, plan_copy):
    page_copy = plan_copy.root_page.get_children().get(url_path=page.url_path).specific
    assert type(page_copy) is type(page)
    return page_copy


def html_with_references(instances):
    """Return HTML with references as Wagtail would produce it in a rich-text field."""
    html = '<p data-block-key="foo">'
    for instance in instances:
        if isinstance(instance, AplansDocument):
            html += f'<a linktype="document" id="{instance.pk}">{instance.title}</a>'
        elif isinstance(instance, AplansImage):
            html += f'<embed embedtype="image" format="fullwidth-zoomable" id="{instance.pk}" alt="{instance.title}"/>'
        elif isinstance(instance, Indicator):
            html += f'<a linktype="indicator" id="{instance.id}" uuid="{instance.uuid}">{instance.name}</a>'
        elif isinstance(instance, Page):
            html += f'<a linktype="page" id="{instance.pk}">{instance.title}</a>'
        else:
            raise TypeError('Unexpected type for referenced instance')
    html += '</p>'
    return html


def test_publish_copied_action_does_not_steal_contact_persons(plan_with_pages, action, user):
    ActionContactFactory.create(action=action)
    plan = plan_with_pages
    plan.features.moderation_workflow = WorkflowFactory.create()
    plan.features.save(update_fields=['moderation_workflow'])
    action.save_revision(user=user)
    plan_copy = copy_plan(plan)
    assert action == plan.actions.first()
    action_copy = plan_copy.actions.first()
    assert action_copy
    assert isinstance(action_copy.latest_revision, Revision)
    action_copy.latest_revision.publish()
    assert action.contact_persons.exists()


def test_copy_of_public_plan_is_internal_and_unpublished(plan_with_pages):
    plan = plan_with_pages
    plan.visibility = RestrictedVisibilityModel.VisibilityState.PUBLIC
    plan.published_at = timezone.now()
    plan.save(update_fields=['visibility', 'published_at'])
    plan_copy = copy_plan(plan)
    plan_copy.refresh_from_db()
    assert plan_copy.visibility == RestrictedVisibilityModel.VisibilityState.INTERNAL
    assert plan_copy.published_at is None
    plan.refresh_from_db()
    assert plan.visibility == RestrictedVisibilityModel.VisibilityState.PUBLIC


def test_category_type_copy_references_copied_plan(plan_with_pages, category_type):
    assert plan_with_pages.category_types.get() == category_type
    plan_copy = copy_plan(plan_with_pages)
    category_type_copy = plan_copy.category_types.get()
    assert category_type_copy.plan == plan_copy


def test_copying_does_not_create_action_draft(plan_with_pages, action):
    assert not action.latest_revision
    copy_plan(plan_with_pages)
    action_copy = plan_with_pages.actions.get()
    assert not action_copy.latest_revision


def test_copying_creates_page_draft_without_changes(plan_with_pages, category_type_page):
    # We use Wagtail's copy_page to copy pages. This creates a new revision for each page. (This is in contrast to,
    # e.g., actions, where copying the plan does not create a new revision.) The new revision for the pages created by
    # copying should, however, not contain any changes.
    assert not category_type_page.latest_revision
    plan_copy = copy_plan(plan_with_pages)
    page_copy = get_page_copy(category_type_page, plan_copy)
    assert page_copy.latest_revision
    assert not page_copy.has_unpublished_changes


def _page_revisions(page):
    return Revision.objects.filter(base_content_type=ContentType.objects.get_for_model(Page), object_id=str(page.pk))


def test_copy_keeps_only_latest_page_revision_with_updated_references(plan_with_pages):
    old_image = AplansImageFactory.create(collection=plan_with_pages.root_collection, title='old image')
    image = AplansImageFactory.create(collection=plan_with_pages.root_collection, title='image')
    page = StaticPageFactory.create(parent=plan_with_pages.root_page, header_image=old_image)
    page.save_revision().publish()
    page.header_image = image
    page.save_revision().publish()
    original_revision_ids = set(_page_revisions(page).values_list('pk', flat=True))

    plan_copy = copy_plan(plan_with_pages)

    page_copy = get_page_copy(page, plan_copy)
    image_copy = AplansImage.objects.get(collection=plan_copy.root_collection, title='image')
    revisions = list(_page_revisions(page_copy))
    # Older revisions would still reference the original plan's images, so they are gone
    assert revisions == [page_copy.latest_revision]
    assert page_copy.live_revision == page_copy.latest_revision
    assert revisions[0].content['header_image'] == image_copy.pk
    assert not page_copy.has_unpublished_changes
    # The original's revisions are unaffected
    assert set(_page_revisions(page).values_list('pk', flat=True)) == original_revision_ids


def test_copy_keeps_unpublished_page_draft(plan_with_pages):
    published_image = AplansImageFactory.create(collection=plan_with_pages.root_collection, title='published image')
    draft_image = AplansImageFactory.create(collection=plan_with_pages.root_collection, title='draft image')
    page = StaticPageFactory.create(parent=plan_with_pages.root_page, header_image=published_image)
    page.save_revision().publish()
    page.header_image = draft_image
    page.save_revision()
    page.refresh_from_db()
    assert page.has_unpublished_changes

    plan_copy = copy_plan(plan_with_pages)

    page_copy = get_page_copy(page, plan_copy)
    published_image_copy = AplansImage.objects.get(collection=plan_copy.root_collection, title='published image')
    draft_image_copy = AplansImage.objects.get(collection=plan_copy.root_collection, title='draft image')
    assert page_copy.header_image == published_image_copy
    assert page_copy.has_unpublished_changes
    assert page_copy.get_latest_revision_as_object().header_image == draft_image_copy
    # `Page.copy()` makes the revision it creates from the draft both the latest and the live one even though the page
    # has unpublished changes, so no revision is left that references the original plan's images
    assert page_copy.live_revision == page_copy.latest_revision
    assert list(_page_revisions(page_copy)) == [page_copy.latest_revision]


@pytest.mark.parametrize('category_type__synchronize_with_pages', [True])
def test_succeed_when_category_type_pages_are_synchronized(plan_with_pages, category_type, category, category_level):
    # The specified fixtures are necessary to prevent a regression that would raise a ValidationError when references
    # are updated in a draft of a category page when page synchronization is active and there are category levels
    copy_plan(plan_with_pages)


def test_update_references_in_page(plan_with_pages, category_type_page, attribute_type):
    CategoryTypePageLevelLayoutFactory.create(
        page=category_type_page,
        layout_main_top__0__attribute__attribute_type=attribute_type,
        # TODO: Also test updating of level at some point?
        level=None,
    )
    plan_copy = copy_plan(plan_with_pages)
    category_type_copy = plan_copy.category_types.get()
    page_copy = get_page_copy(category_type_page, plan_copy)
    layout_copy = page_copy.level_layouts.get()
    block_copy_attribute_type = layout_copy.layout_main_top[0].value['attribute_type']
    assert block_copy_attribute_type.scope == category_type_copy


def test_update_references_in_page_draft(plan_with_pages, category_type_page, attribute_type):
    # Create CategoryTypePageLevelLayout in draft
    layout = CategoryTypePageLevelLayoutFactory.build(
        page=category_type_page,
        layout_main_top__0__attribute__attribute_type=attribute_type,
        # TODO: Also test updating of level at some point?
        level=None,
    )
    category_type_page.level_layouts.add(layout)
    category_type_page.save_revision()
    plan_copy = copy_plan(plan_with_pages)
    category_type_copy = plan_copy.category_types.get()
    page_copy = get_page_copy(category_type_page, plan_copy)
    draft_copy = page_copy.latest_revision.as_object()
    layout_copy = draft_copy.level_layouts.get()
    block_copy_attribute_type = layout_copy.layout_main_top[0].value['attribute_type']
    assert block_copy_attribute_type.scope == category_type_copy


def test_plan_copy_has_new_collection(plan_with_pages):
    plan_copy = copy_plan(plan_with_pages)
    assert plan_copy.root_collection != plan_with_pages.root_collection


def test_image_copy_in_collection_copy(plan_with_pages):
    image = AplansImageFactory.create(collection=plan_with_pages.root_collection, title='image')
    plan_copy = copy_plan(plan_with_pages)
    image_copy = AplansImage.objects.get(collection=plan_copy.root_collection, title=image.title)
    assert image_copy.collection == plan_copy.root_collection


def test_image_with_missing_source_file_is_not_copied(plan_with_pages):
    """
    Regression test for shared-path orphans.

    If the source file is missing on storage, copying it would produce a new
    row pointing at the still-missing source path — a duplicate-path time bomb
    that orphans both rows the next time either is deleted. The copy must be
    skipped entirely.
    """
    image = AplansImageFactory.create(
        collection=plan_with_pages.root_collection,
        title='image-with-missing-file',
    )
    # Simulate external deletion of the underlying file.
    image.file.storage.delete(image.file.name)
    assert not image.file.storage.exists(image.file.name)

    plan_copy = copy_plan(plan_with_pages)

    assert not AplansImage.objects.filter(
        collection=plan_copy.root_collection,
        title='image-with-missing-file',
    ).exists()


def test_references_to_missing_source_file_are_removed_from_copied_content(plan_with_pages, action):
    image = AplansImageFactory.create(
        collection=plan_with_pages.root_collection,
        title='image-with-missing-file',
    )
    doc = AplansDocumentFactory.create(
        collection=plan_with_pages.root_collection,
        title='document-with-missing-file',
    )
    action.description = html_with_references([image, doc])
    action.save(update_fields=['description'])
    image.file.storage.delete(image.file.name)
    doc.file.storage.delete(doc.file.name)

    plan_copy = copy_plan(plan_with_pages)

    action_copy = plan_copy.actions.get()
    assert action_copy.description == f'<p data-block-key="foo">{doc.title}</p>'
    assert str(image.pk) not in action_copy.description
    assert str(doc.pk) not in action_copy.description
    assert not AplansImage.objects.filter(collection=plan_copy.root_collection, title=image.title).exists()
    assert not AplansDocument.objects.filter(collection=plan_copy.root_collection, title=doc.title).exists()


def test_copy_mapping_is_dropped_when_file_disappears_before_read(plan_with_pages, action, monkeypatch):
    image = AplansImageFactory.create(
        collection=plan_with_pages.root_collection,
        title='image-with-racy-file',
    )
    action.description = html_with_references([image])
    action.save(update_fields=['description'])
    original_open = FieldFile.open

    def raise_for_image(field_file, mode='rb'):
        if field_file.name == image.file.name:
            raise FileNotFoundError(image.file.name)
        return original_open(field_file, mode)

    monkeypatch.setattr(FieldFile, 'open', raise_for_image)

    plan_copy = copy_plan(plan_with_pages)

    action_copy = plan_copy.actions.get()
    assert action_copy.description == '<p data-block-key="foo"></p>'
    assert str(image.pk) not in action_copy.description
    assert not AplansImage.objects.filter(collection=plan_copy.root_collection, title=image.title).exists()


def test_plain_image_fk_to_missing_source_file_is_cleared(plan_with_pages, action):
    image = AplansImageFactory.create(
        collection=plan_with_pages.root_collection,
        title='image-fk-with-missing-file',
    )
    action.image = image
    action.save(update_fields=['image'])
    image.file.storage.delete(image.file.name)

    plan_copy = copy_plan(plan_with_pages)

    # Re-fetch from the database: the `plan_copy` returned by `copy_plan` carries a relation cache populated during
    # cloning, so `plan_copy.actions` would otherwise return stale pre-update instances.
    action_copy = Action.objects.get(plan=plan_copy)
    assert action_copy.image_id is None
    assert not AplansImage.objects.filter(collection=plan_copy.root_collection, title=image.title).exists()


def test_icon_with_non_nullable_image_fk_to_missing_source_file_is_dropped(plan_with_pages):
    category_type = CategoryTypeFactory.create(plan=plan_with_pages)
    category = Category.objects.create(type=category_type, identifier='cat-with-icon', name='Category with icon')
    image = AplansImageFactory.create(
        collection=plan_with_pages.root_collection,
        title='icon-image-with-missing-file',
    )
    CategoryIcon.objects.create(category=category, image=image, language='en')
    image.file.storage.delete(image.file.name)

    plan_copy = copy_plan(plan_with_pages)

    category_copy = Category.objects.get(type__plan=plan_copy, identifier='cat-with-icon')
    # The icon's image FK is non-nullable, so the copied icon must be dropped rather than left pointing at the
    # source plan's image (a CASCADE FK would otherwise couple the clone to the source plan).
    assert not category_copy.icons.exists()
    assert not CategoryIcon.objects.filter(image=image).exclude(category=category).exists()


def test_document_copy_in_collection_copy(plan_with_pages):
    doc = AplansDocumentFactory.create(collection=plan_with_pages.root_collection, title='doc')
    plan_copy = copy_plan(plan_with_pages)
    doc_copy = AplansDocument.objects.get(collection=plan_copy.root_collection, title=doc.title)
    assert doc_copy.collection == plan_copy.root_collection


@pytest.mark.parametrize('factory', [AplansImageFactory, AplansDocumentFactory])
def test_copy_of_image_or_document_has_its_tags(plan_with_pages, factory, settings):
    # Use the database backend even where Elasticsearch is configured (as in CI): Elasticsearch only makes
    # indexed documents searchable after an index refresh, so the search below may not find the copy yet.
    settings.WAGTAILSEARCH_BACKENDS = {
        'default': {'BACKEND': 'wagtail.search.backends.database', 'AUTO_UPDATE': True},
    }
    image_or_document = factory.create(collection=plan_with_pages.root_collection, title='tagged')
    image_or_document.tags.add('energy', 'traffic')
    model = type(image_or_document)

    plan_copy = copy_plan(plan_with_pages)

    image_or_document_copy = model._default_manager.get(collection=plan_copy.root_collection, title='tagged')
    assert set(image_or_document_copy.tags.names()) == {'energy', 'traffic'}
    assert set(image_or_document.tags.names()) == {'energy', 'traffic'}
    # The copy is indexed for search with its tags
    assert list(model._default_manager.filter(collection=plan_copy.root_collection).search('energy')) == [image_or_document_copy]


def test_rich_text_field_references(plan_with_pages, action):
    doc1 = AplansDocumentFactory.create(collection=plan_with_pages.root_collection, title='doc1')
    doc2 = AplansDocumentFactory.create(collection=plan_with_pages.root_collection, title='doc2')
    image1 = AplansImageFactory.create(collection=plan_with_pages.root_collection, title='image1')
    image2 = AplansImageFactory.create(collection=plan_with_pages.root_collection, title='image2')
    action.description = html_with_references([doc1, doc2, image1, image2])
    action.save(update_fields=['description'])
    plan_copy = copy_plan(plan_with_pages)
    doc1_copy = AplansDocument.objects.get(collection=plan_copy.root_collection, title=doc1.title)
    doc2_copy = AplansDocument.objects.get(collection=plan_copy.root_collection, title=doc2.title)
    image1_copy = AplansImage.objects.get(collection=plan_copy.root_collection, title=image1.title)
    image2_copy = AplansImage.objects.get(collection=plan_copy.root_collection, title=image2.title)
    action_copy = plan_copy.actions.get()
    assert action_copy.description == html_with_references([doc1_copy, doc2_copy, image1_copy, image2_copy])


def test_copy_page_with_comment(plan_with_pages, user):
    page = StaticPageFactory.create(parent=plan_with_pages.root_page, title='Commented page')
    comment = Comment._default_manager.create(page=page, user=user, text='Please check this', contentpath='title')

    plan_copy = copy_plan(plan_with_pages)

    # Wagtail does not copy comments when copying pages
    page_copy = get_page_copy(page, plan_copy)
    assert not Comment._default_manager.filter(page=page_copy).exists()
    assert list(Comment._default_manager.filter(page=page)) == [comment]


def test_rich_text_block_references(plan_with_pages, static_page):
    image = AplansImageFactory.create(collection=plan_with_pages.root_collection, title='image')
    static_page.body = [
        ('paragraph', RichText(html_with_references([image]))),
    ]
    static_page.save()
    plan_copy = copy_plan(plan_with_pages)
    image_copy = AplansImage.objects.get(collection=plan_copy.root_collection, title=image.title)
    page_copy = plan_copy.root_page.get_children().type(StaticPage).get().specific
    assert isinstance(page_copy, StaticPage)
    assert page_copy.body is not None
    assert page_copy.body[0].value.source == html_with_references([image_copy])


def test_indicators_are_shared_when_copy_indicators_is_false(plan_with_pages, indicator):
    # Do not copy indicators but share them between the original plan and the plan copy
    assert Indicator.objects.get() == indicator
    assert plan_with_pages.indicators.get() == indicator
    assert indicator.plans.count() == 1
    plan_copy = copy_plan(plan_with_pages, copy_indicators=False)
    assert indicator.plans.count() == 2
    # While we're at it, make sure no indicators are added or removed
    assert Indicator.objects.get() == indicator
    assert plan_with_pages.indicators.get() == indicator
    assert plan_copy.indicators.get() == indicator


@pytest.mark.parametrize('indicator__common', [None])
def test_copy_indicator(  # noqa: PLR0915
    plan_with_pages,
    action,
    indicator,
    category,
    plan_dimension,
    indicator_dimension,
    person,
):
    # Do not share indicators between the original plan and the plan copy but copy them from the original plan to the
    # plan copy
    assert plan_with_pages.indicators.get() == indicator
    indicator.contact_persons_unordered.add(person)
    # Create dimension categories for the test
    dimension = plan_dimension.dimension
    dimension_category1 = DimensionCategoryFactory.create(dimension=dimension)
    dimension_category2 = DimensionCategoryFactory.create(dimension=dimension)
    value = IndicatorValueFactory.create(indicator=indicator, categories=[dimension_category1, dimension_category2])
    goal = IndicatorGoalFactory.create(indicator=indicator)
    action_indicator = ActionIndicatorFactory.create(action=action, indicator=indicator)
    effect = RelatedIndicatorFactory.create(
        causal_indicator=indicator,
        effect_indicator__plans=[plan_with_pages],
        effect_indicator__common=None,
    )
    cause = RelatedIndicatorFactory.create(
        effect_indicator=indicator,
        causal_indicator__plans=[plan_with_pages],
        causal_indicator__common=None,
    )
    assert indicator.contact_persons.count() == 1
    assert plan_with_pages.dimensions.get() == plan_dimension
    assert indicator.dimensions.get() == indicator_dimension
    assert indicator_dimension.dimension == plan_dimension.dimension
    indicator.categories.add(category)
    indicator.save()

    # Copy
    plan_copy = copy_plan(plan_with_pages, copy_indicators=True)

    # There should be three indicators in the copy (indicator, its cause and effect)
    assert plan_with_pages.indicators.count() == 3
    assert plan_copy.indicators.count() == 3
    # Test indicator itself
    indicator_copy = plan_copy.indicators.get(name=indicator.name)
    assert indicator_copy != indicator
    assert indicator_copy.name == indicator.name
    # Test contact persons
    # We copy contact person through model instances but not Person instances
    assert indicator_copy.contact_persons.get() != indicator.contact_persons.get()
    assert indicator_copy.contact_persons_unordered.get() == indicator.contact_persons_unordered.get()
    # Test value
    value_copy = indicator_copy.values.get()
    assert value_copy != value
    assert value_copy.date == value.date
    assert value_copy.value == value.value
    # Test goal
    goal_copy = indicator_copy.goals.get()
    assert goal_copy != goal
    assert goal_copy.date == goal.date
    assert goal_copy.value == goal.value
    # Test action indicator (should point to copy of action)
    action_indicator_copy = indicator_copy.related_actions.get()
    assert action_indicator_copy.action != action_indicator.action
    assert action_indicator_copy.action.name == action_indicator.action.name
    assert action_indicator_copy.effect_type == action_indicator.effect_type
    assert action_indicator_copy.indicates_action_progress == action_indicator.indicates_action_progress
    # Test effect indicator
    effect_copy = indicator_copy.related_effects.get()
    assert effect_copy != effect
    assert effect_copy.causal_indicator == indicator_copy
    assert effect_copy.effect_indicator != effect.effect_indicator
    assert effect_copy.effect_indicator.name == effect.effect_indicator.name
    assert effect_copy.confidence_level == effect.confidence_level
    # Test cause indicator
    cause_copy = indicator_copy.related_causes.get()
    assert cause_copy != cause
    assert cause_copy.effect_indicator == indicator_copy
    assert cause_copy.causal_indicator != cause.causal_indicator
    assert cause_copy.causal_indicator.name == cause.causal_indicator.name
    assert cause_copy.confidence_level == cause.confidence_level
    # Test dimensions (dimensions are copied, not shared, when copy_indicators=True)
    indicator_dimension_copy = indicator_copy.dimensions.get()
    assert indicator_dimension_copy != indicator_dimension
    assert indicator_dimension_copy.indicator == indicator_copy
    dimension_copy = indicator_dimension_copy.dimension
    assert dimension_copy != dimension
    assert dimension_copy.name == dimension.name
    # Original dimension should only be linked to the original plan
    original_dimension_plan_ids = dimension.plans.values_list('plan_id', flat=True)
    assert list(original_dimension_plan_ids) == [plan_with_pages.id]
    # Copied dimension should only be linked to the copied plan
    copied_dimension_plan_ids = dimension_copy.plans.values_list('plan_id', flat=True)
    assert list(copied_dimension_plan_ids) == [plan_copy.id]
    # Test dimension categories (should be copied along with dimensions)
    dimension_category1_copy = dimension_copy.categories.get(name=dimension_category1.name)
    dimension_category2_copy = dimension_copy.categories.get(name=dimension_category2.name)
    assert dimension_category1_copy != dimension_category1
    assert dimension_category2_copy != dimension_category2
    # Test that indicator value categories reference the copied dimension categories
    assert set(value_copy.categories.all()) == {dimension_category1_copy, dimension_category2_copy}
    # Test indicator actions
    action_copy = plan_copy.actions.get()
    assert indicator_copy.actions.get() == action_copy
    # Test indicator categories
    category_copy = plan_copy.category_types.get().categories.get()
    assert indicator_copy.categories.get() == category_copy


@pytest.mark.parametrize('indicator__common', [None])
def test_copy_indicator_reference_value(plan_with_pages, indicator):
    value = IndicatorValueFactory.create(indicator=indicator)
    indicator.reference_value = value
    indicator.latest_value = value
    indicator.save(update_fields=['reference_value', 'latest_value'])

    plan_copy = copy_plan(plan_with_pages, copy_indicators=True)

    indicator_copy = plan_copy.indicators.get(name=indicator.name)
    value_copy = indicator_copy.values.get()
    assert value_copy != value
    assert indicator_copy.reference_value == value_copy
    assert indicator_copy.latest_value == value_copy

    indicator.refresh_from_db()
    assert indicator.reference_value == value
    assert indicator.latest_value == value


@pytest.mark.parametrize('indicator__common', [None])
def test_unique_field_policy_rejects_unregenerated_value(indicator):
    original = shallow_copy(indicator)
    indicator_copy = shallow_copy(indicator)

    with pytest.raises(RuntimeError, match=r'indicators\.Indicator\.uuid.*value was not regenerated'):
        _validate_unique_field_copy_policy_applied(original, indicator_copy, {})


@pytest.mark.parametrize('indicator__common', [None])
def test_unique_field_policy_rejects_unregistered_restored_value(indicator):
    value = IndicatorValueFactory.create(indicator=indicator)
    indicator.reference_value = value
    indicator.save(update_fields=['reference_value'])
    original = shallow_copy(indicator)
    indicator_copy = shallow_copy(indicator)
    indicator_copy.uuid = uuid4()
    indicator_copy.reference_value = None
    indicator_copy.reference_value_id = None

    with pytest.raises(RuntimeError, match=r'indicators\.Indicator\.reference_value.*not registered for restoration'):
        _validate_unique_field_copy_policy_applied(original, indicator_copy, {})


@pytest.mark.parametrize('indicator__common', [None])
def test_copy_indicator_dataset_schema(plan_with_pages, indicator):
    schema = DatasetSchemaFactory.create()
    dimension = DatasetDimensionFactory.create()
    DatasetSchemaDimensionFactory.create(schema=schema, dimension=dimension)
    DatasetSchemaScopeFactory.create(schema=schema, scope=indicator)
    operand_a = DatasetMetricFactory.create(schema=schema, label='Operand A')
    operand_b = DatasetMetricFactory.create(schema=schema, label='Operand B')
    target_metric = DatasetMetricFactory.create(schema=schema, label='Target')
    validation_rule = DatasetMetricValidationRule.objects.create(
        metric=operand_a,
        rule={'kind': 'value_range', 'enforcement': 'block_edit', 'min': 0},
        order=0,
    )
    computation = DatasetMetricComputation.objects.create(
        schema=schema,
        target_metric=target_metric,
        operand_a=operand_a,
        operand_b=operand_b,
        operation=DatasetMetricComputation.Operation.MULTIPLY,
    )
    indicator.dataset_schema = schema
    indicator.save(update_fields=['dataset_schema'])

    plan_copy = copy_plan(plan_with_pages, copy_indicators=True)

    indicator_copy = plan_copy.indicators.get(name=indicator.name)
    schema_copy = indicator_copy.dataset_schema
    assert schema_copy is not None
    assert schema_copy != schema
    assert schema_copy.uuid != schema.uuid
    assert schema_copy.name == schema.name
    assert schema_copy.dimensions.get().dimension == dimension
    assert schema_copy.scopes.get().scope == indicator_copy

    metric_copies = {metric.label: metric for metric in schema_copy.metrics.all()}
    assert set(metric_copies) == {'Operand A', 'Operand B', 'Target'}
    for metric in metric_copies.values():
        assert metric.uuid not in {operand_a.uuid, operand_b.uuid, target_metric.uuid}

    validation_rule_copy = metric_copies['Operand A'].validation_rules.get()
    assert validation_rule_copy != validation_rule
    assert validation_rule_copy.uuid != validation_rule.uuid
    assert validation_rule_copy.rule == validation_rule.rule

    computation_copy = schema_copy.computations.get()
    assert computation_copy != computation
    assert computation_copy.target_metric == metric_copies['Target']
    assert computation_copy.operand_a == metric_copies['Operand A']
    assert computation_copy.operand_b == metric_copies['Operand B']


def _scope_filter(scope):
    return {'scope_content_type': ContentType.objects.get_for_model(type(scope)), 'scope_id': scope.pk}


def test_copy_plan_dataset_schema_and_action_dataset(plan_with_pages, action):
    schema = DatasetSchemaFactory.create(name='Budget')
    dimension = DatasetDimensionFactory.create()
    dimension_category = DatasetDimensionCategoryFactory.create(dimension=dimension)
    DatasetSchemaDimensionFactory.create(schema=schema, dimension=dimension)
    DatasetSchemaScopeFactory.create(schema=schema, scope=plan_with_pages)
    other_plan = PlanFactory.create()
    DatasetSchemaScopeFactory.create(schema=schema, scope=other_plan)
    metric = DatasetMetricFactory.create(schema=schema, label='Costs', name='costs')
    DatasetMetricFactory.create(schema=schema, label='Unnamed', name=None)
    dataset = DatasetFactory.create(schema=schema, scope=action, identifier='budget')
    data_point = DataPointFactory.create(dataset=dataset, metric=metric, value=42)
    data_point.dimension_categories.add(dimension_category)

    plan_copy = copy_plan(plan_with_pages, general_name_suffix='(copy)')

    schema_copy = DatasetSchema.objects.get(scopes__in=DatasetSchemaScope.objects.filter(**_scope_filter(plan_copy)))
    assert schema_copy != schema
    assert schema_copy.name == 'Budget (copy)'
    # The scope of the other plan stays with the original
    assert [scope.scope for scope in schema_copy.scopes.all()] == [plan_copy]
    assert {scope.scope for scope in schema.scopes.all()} == {plan_with_pages, other_plan}
    assert schema_copy.dimensions.get().dimension == dimension
    # Metric names are column names, which the copies must keep
    assert {m.label: m.name for m in schema_copy.metrics.all()} == {'Costs': 'costs', 'Unnamed': None}
    metric_copy = schema_copy.metrics.get(label='Costs')
    assert metric_copy != metric

    action_copy = plan_copy.actions.get()
    dataset_copy = Dataset.objects.get(**_scope_filter(action_copy))
    assert dataset_copy.schema == schema_copy
    assert dataset_copy.identifier == 'budget'
    assert dataset_copy.uuid != dataset.uuid
    data_point_copy = dataset_copy.data_points.get()
    assert data_point_copy != data_point
    assert data_point_copy.metric == metric_copy
    assert data_point_copy.value == data_point.value
    assert list(data_point_copy.dimension_categories.all()) == [dimension_category]
    # The original is unchanged
    assert list(Dataset.objects.filter(**_scope_filter(action))) == [dataset]
    assert dataset.data_points.get().metric == metric


@pytest.mark.parametrize('indicator__common', [None])
def test_copy_dataset_schema_scoped_to_plan_and_indicator(plan_with_pages, indicator):
    schema = DatasetSchemaFactory.create()
    DatasetSchemaScopeFactory.create(schema=schema, scope=plan_with_pages)
    DatasetSchemaScopeFactory.create(schema=schema, scope=indicator)
    indicator.dataset_schema = schema
    indicator.save(update_fields=['dataset_schema'])

    plan_copy = copy_plan(plan_with_pages, copy_indicators=True)

    indicator_copy = plan_copy.indicators.get(name=indicator.name)
    schema_copy = indicator_copy.dataset_schema
    assert schema_copy is not None
    assert schema_copy != schema
    assert {scope.scope for scope in schema_copy.scopes.all()} == {plan_copy, indicator_copy}
    assert DatasetSchema.objects.filter(scopes__in=DatasetSchemaScope.objects.filter(**_scope_filter(plan_copy))).get() == (
        schema_copy
    )


def test_copy_category_type_dataset_schema_and_category_dataset(plan_with_pages):
    category_type = CategoryTypeFactory.create(plan=plan_with_pages)
    category = CategoryFactory.create(type=category_type)
    schema = DatasetSchemaFactory.create()
    DatasetSchemaScopeFactory.create(schema=schema, scope=category_type)
    metric = DatasetMetricFactory.create(schema=schema)
    dataset = DatasetFactory.create(schema=schema, scope=category)
    DataPointFactory.create(dataset=dataset, metric=metric)

    plan_copy = copy_plan(plan_with_pages)

    category_type_copy = plan_copy.category_types.get()
    category_copy = category_type_copy.categories.get()
    schema_copy = DatasetSchema.objects.get(scopes__in=DatasetSchemaScope.objects.filter(**_scope_filter(category_type_copy)))
    assert schema_copy != schema
    dataset_copy = Dataset.objects.get(**_scope_filter(category_copy))
    assert dataset_copy.schema == schema_copy
    assert dataset_copy.data_points.get().metric == schema_copy.metrics.get()


def test_copy_plan_dimension_scopes(plan_with_pages):
    category_type = CategoryTypeFactory.create(plan=plan_with_pages)
    plan_dimension = DatasetDimensionFactory.create()
    category_type_dimension = DatasetDimensionFactory.create()
    DimensionScopeFactory.create(dimension=plan_dimension, scope=plan_with_pages, identifier='plan-dim')
    DimensionScopeFactory.create(dimension=category_type_dimension, scope=category_type, identifier='ct-dim')

    plan_copy = copy_plan(plan_with_pages)

    category_type_copy = plan_copy.category_types.get()
    plan_scope_copy = DimensionScope.objects.get(**_scope_filter(plan_copy))
    assert plan_scope_copy.dimension == plan_dimension
    assert plan_scope_copy.identifier == 'plan-dim'
    category_type_scope_copy = DimensionScope.objects.get(**_scope_filter(category_type_copy))
    assert category_type_scope_copy.dimension == category_type_dimension
    # The dimensions are shared, and the original scopes are unchanged
    assert DatasetDimension.objects.filter(pk__in=[plan_dimension.pk, category_type_dimension.pk]).count() == 2
    assert DimensionScope.objects.get(**_scope_filter(plan_with_pages)).dimension == plan_dimension


def test_page_block_references_copied_plan_dataset_schema(plan_with_pages):
    schema = DatasetSchemaFactory.create()
    DatasetSchemaScopeFactory.create(schema=schema, scope=plan_with_pages)
    page = plan_with_pages.root_page.get_children().type(ActionListPage).get().specific
    page.details_main_top = [('datasets', {'heading': '', 'help_text': '', 'dataset_schema': schema})]
    page.save()

    plan_copy = copy_plan(plan_with_pages)

    schema_copy = DatasetSchema.objects.get(scopes__in=DatasetSchemaScope.objects.filter(**_scope_filter(plan_copy)))
    page_copy = get_page_copy(page, plan_copy)
    assert page_copy.details_main_top[0].value['dataset_schema'] == schema_copy


@pytest.mark.parametrize('indicator__common', [None])
def test_copy_indicator_dataset_schema_does_not_copy_external_scopes(plan_with_pages, indicator):
    schema = DatasetSchemaFactory.create()
    other_plan = PlanFactory.create()
    DatasetSchemaScopeFactory.create(schema=schema, scope=indicator)
    DatasetSchemaScopeFactory.create(schema=schema, scope=other_plan)
    indicator.dataset_schema = schema
    indicator.save(update_fields=['dataset_schema'])

    plan_copy = copy_plan(plan_with_pages, copy_indicators=True)

    indicator_copy = plan_copy.indicators.get(name=indicator.name)
    schema_copy = indicator_copy.dataset_schema
    assert schema_copy is not None
    assert schema_copy.scopes.get().scope == indicator_copy
    assert list(DatasetSchema.objects.for_scope(other_plan)) == [schema]


@pytest.mark.parametrize('indicator__common', [None])
def test_rejects_copy_indicator_with_kausal_paths_node_uuid(plan_with_pages, indicator):
    indicator.kausal_paths_node_uuid = 'node-uuid'
    indicator.save(update_fields=['kausal_paths_node_uuid'])

    with pytest.raises(ValueError, match=r'indicators\.Indicator\.kausal_paths_node_uuid'):
        copy_plan(plan_with_pages, copy_indicators=True)


@pytest.mark.parametrize('with_parent', [False, True])
def test_copy_of_plan_with_short_identifier_has_none(plan_with_pages, with_parent):
    # The copy has the same parent and organization as the original, so it cannot have the same short identifier
    if with_parent:
        plan_with_pages.parent = PlanFactory.create(organization=plan_with_pages.organization)
    plan_with_pages.short_identifier = 'abc'
    plan_with_pages.save(update_fields=['short_identifier', 'parent'])

    plan_copy = copy_plan(plan_with_pages)

    assert plan_copy.parent == plan_with_pages.parent
    assert plan_copy.short_identifier is None
    plan_with_pages.refresh_from_db()
    assert plan_with_pages.short_identifier == 'abc'


@pytest.mark.parametrize('indicator__common', [None])
def test_copy_indicator_keeps_original_indicator_unchanged(plan_with_pages, indicator):
    # Original indicator should still belong to only the original plan
    assert plan_with_pages.indicators.get() == indicator
    copy_plan(plan_with_pages, copy_indicators=True)
    assert indicator.plans.get() == plan_with_pages


@pytest.mark.parametrize('indicator__common', [None])
def test_cannot_copy_indicators_when_shared(plan_with_pages, indicator):
    # When the original plan shares some indicators with another plan, copying should raise an error
    another_plan = PlanFactory.create()
    assert plan_with_pages.indicators.get() == indicator
    IndicatorLevelFactory.create(plan=another_plan, indicator=indicator)
    assert another_plan.indicators.get() == indicator
    assert indicator.plans.count() == 2
    with pytest.raises(ValueError, match='Cannot copy indicators as the plan shares indicators with another plan'):
        copy_plan(plan_with_pages, copy_indicators=True)


def test_cannot_copy_common_indicator_instances(plan_with_pages, indicator):
    # We decided not to copy organizations and common indicators. So the unique constraint on `(common_id,
    # organization_id)` in `Indicator` prevents us from copying indicators that are instances of a common indicator.
    assert indicator.common is not None
    assert plan_with_pages.indicators.get() == indicator
    with pytest.raises(ValueError, match='Cannot copy indicators as some are instances of a common indicator'):
        copy_plan(plan_with_pages, copy_indicators=True)


def test_rich_text_field_indicator_references(plan_with_pages):
    indicator1 = IndicatorFactory.create(plans=[plan_with_pages], common=None, description='foo')
    indicator2 = IndicatorFactory.create(plans=[plan_with_pages], common=None, description=html_with_references([indicator1]))
    plan_copy = copy_plan(plan_with_pages, copy_indicators=True)
    indicator1_copy = plan_copy.indicators.get(name=indicator1.name)
    indicator2_copy = plan_copy.indicators.get(name=indicator2.name)
    assert indicator1 != indicator1_copy
    assert indicator2 != indicator2_copy
    assert indicator1_copy.description == indicator1.description
    assert indicator2_copy.description == html_with_references([indicator1_copy])


@pytest.mark.parametrize('indicator__common', [None])
def test_indicator_reference_in_action_description_updated_when_copying_indicators(
    plan_with_pages,
    action,
    indicator,
):
    """When copying a plan with indicators, indicator references in action descriptions should be updated."""
    action.description = html_with_references([indicator])
    action.save(update_fields=['description'])
    plan_copy = copy_plan(plan_with_pages, copy_indicators=True)
    action_copy = plan_copy.actions.get()
    indicator_copy = plan_copy.indicators.get(name=indicator.name)
    assert action_copy.description == html_with_references([indicator_copy])


@pytest.mark.parametrize('indicator__common', [None])
def test_indicator_reference_in_action_draft_updated_when_copying_indicators(
    plan_with_pages,
    action,
    indicator,
    user,
):
    """When copying a plan with indicators, indicator references in action draft descriptions should be updated."""
    action.description = html_with_references([indicator])
    action.save(update_fields=['description'])
    action.save_revision(user=user)
    plan_copy = copy_plan(plan_with_pages, copy_indicators=True)
    action_copy = plan_copy.actions.get()
    assert action_copy.latest_revision is not None
    indicator_copy = plan_copy.indicators.get(name=indicator.name)
    draft_obj = action_copy.latest_revision.as_object()
    assert draft_obj.description == html_with_references([indicator_copy])


@pytest.mark.parametrize('indicator__common', [None])
def test_indicator_reference_in_action_task_details_updated_when_copying_indicators(
    plan_with_pages,
    action,
    indicator,
):
    """When copying a plan with indicators, indicator references in action task details should be updated."""
    task = ActionTaskFactory.create(action=action, details=html_with_references([indicator]))
    plan_copy = copy_plan(plan_with_pages, copy_indicators=True)
    action_copy = plan_copy.actions.get()
    task_copy = action_copy.tasks.get(name=task.name)
    indicator_copy = plan_copy.indicators.get(name=indicator.name)
    assert task_copy.details == html_with_references([indicator_copy])


@pytest.mark.parametrize('indicator__common', [None])
def test_indicator_reference_in_attribute_rich_text_updated_when_copying_indicators(
    plan_with_pages,
    action,
    indicator,
):
    """When copying a plan with indicators, indicator references in AttributeRichText.text should be updated."""
    action_ct = ContentType.objects.get_for_model(Action)
    plan_ct = ContentType.objects.get_for_model(Plan)
    attribute_type = AttributeTypeFactory.create(
        scope=plan_with_pages,
        object_content_type=action_ct,
        format=AttributeType.AttributeFormat.RICH_TEXT,
    )
    AttributeRichTextFactory.create(
        type=attribute_type,
        content_object=action,
        text=html_with_references([indicator]),
    )
    plan_copy = copy_plan(plan_with_pages, copy_indicators=True)
    indicator_copy = plan_copy.indicators.get(name=indicator.name)
    at_copy = AttributeType.objects.get(scope_content_type=plan_ct, scope_id=plan_copy.pk, name=attribute_type.name)
    rich_text_attr_copy = at_copy.rich_text_attributes.get()
    assert rich_text_attr_copy.text == html_with_references([indicator_copy])


def test_copying_skips_rich_text_validation_on_legacy_values(plan_with_pages, action):
    """
    Copying a plan must not re-validate already-stored rich text.

    The clone engine saves every node with a bare ``save()``, which would otherwise run the
    editor-compatibility guard over each rich-text field. A plan containing a legacy value the
    guard rejects (markup predating the guard) must still copy, verbatim, rather than abort.
    """
    action_ct = ContentType.objects.get_for_model(Action)
    plan_ct = ContentType.objects.get_for_model(Plan)
    attribute_type = AttributeTypeFactory.create(
        scope=plan_with_pages,
        object_content_type=action_ct,
        format=AttributeType.AttributeFormat.RICH_TEXT,
    )
    # Crossed tags: the editor converter rejects this, so the guard would raise on save().
    invalid_html = '<p><em>text</p></em>'
    with pytest.raises(ValidationError):
        make_editor_compatible(invalid_html, AttributeRichText._meta.get_field('text'))
    # Plant it the way legacy data exists in the database: past the guard.
    with skip_rich_text_validation():
        AttributeRichTextFactory.create(type=attribute_type, content_object=action, text=invalid_html)

    plan_copy = copy_plan(plan_with_pages)

    at_copy = AttributeType.objects.get(scope_content_type=plan_ct, scope_id=plan_copy.pk, name=attribute_type.name)
    attr_copy = at_copy.rich_text_attributes.get()
    assert attr_copy.text == invalid_html


@pytest.mark.parametrize('indicator__common', [None])
def test_indicator_reference_in_attribute_choice_with_text_updated_when_copying_indicators(
    plan_with_pages,
    action,
    indicator,
):
    """When copying a plan with indicators, indicator references in AttributeChoiceWithText.text should be updated."""
    action_ct = ContentType.objects.get_for_model(Action)
    plan_ct = ContentType.objects.get_for_model(Plan)
    attribute_type = AttributeTypeFactory.create(
        scope=plan_with_pages,
        object_content_type=action_ct,
        format=AttributeType.AttributeFormat.OPTIONAL_CHOICE_WITH_TEXT,
    )
    choice_option = AttributeTypeChoiceOptionFactory.create(type=attribute_type)
    AttributeChoiceWithTextFactory.create(
        type=attribute_type,
        content_object=action,
        choice=choice_option,
        text=html_with_references([indicator]),
    )
    plan_copy = copy_plan(plan_with_pages, copy_indicators=True)
    indicator_copy = plan_copy.indicators.get(name=indicator.name)
    at_copy = AttributeType.objects.get(scope_content_type=plan_ct, scope_id=plan_copy.pk, name=attribute_type.name)
    choice_with_text_attr_copy = at_copy.choice_with_text_attributes.get()
    assert choice_with_text_attr_copy.text == html_with_references([indicator_copy])


def test_category_choice_attribute_copy_references_category_copies(plan_with_pages, action):
    category_type = CategoryTypeFactory.create(plan=plan_with_pages)
    category1 = CategoryFactory.create(type=category_type, identifier='c1')
    category2 = CategoryFactory.create(type=category_type, identifier='c2')
    CategoryFactory.create(type=category_type, identifier='c3')
    attribute_type = AttributeTypeFactory.create(
        scope=plan_with_pages,
        object_content_type=ContentType.objects.get_for_model(Action),
        format=AttributeType.AttributeFormat.CATEGORY_CHOICE,
        attribute_category_type=category_type,
    )
    attribute = AttributeCategoryChoiceFactory.create(
        type=attribute_type, content_object=action, categories=[category1, category2]
    )

    plan_copy = copy_plan(plan_with_pages)

    action_copy = plan_copy.actions.get()
    at_copy = AttributeType.objects.get(
        scope_content_type=ContentType.objects.get_for_model(Plan), scope_id=plan_copy.pk, identifier=attribute_type.identifier
    )
    attribute_copy = at_copy.category_choice_attributes.get()
    assert attribute_copy.content_object == action_copy
    category_type_copy = plan_copy.category_types.get()
    assert {c.pk for c in attribute_copy.categories.all()} == set(
        category_type_copy.categories.filter(identifier__in=['c1', 'c2']).values_list('pk', flat=True)
    )
    # The original is unchanged
    attribute.refresh_from_db()
    assert set(attribute.categories.all()) == {category1, category2}


def test_action_revision_is_copied(plan_with_pages, action, user):
    action.save_revision(user=user)
    plan_copy = copy_plan(plan_with_pages)
    action_copy = plan_copy.actions.get()
    assert isinstance(action_copy.latest_revision, Revision)
    assert action_copy.latest_revision != action.latest_revision
    rev_obj = action_copy.latest_revision.as_object()
    assert rev_obj.pk == action_copy.pk
    assert rev_obj.uuid == action_copy.uuid
    assert rev_obj.name == action.name


def test_action_revision_with_attribute_type_is_copied(plan_with_pages, action, user):
    AttributeTypeFactory.create(
        scope=plan_with_pages,
        object_content_type=ContentType.objects.get_for_model(Action),
    )
    action.save_revision(user=user)

    plan_copy = copy_plan(plan_with_pages)

    action_copy = plan_copy.actions.get()
    assert isinstance(action_copy.latest_revision, Revision)


def test_action_revision_references_are_updated(plan_with_pages, action, user):
    """The revision content should reference the copied plan, not the original."""
    action.save_revision(user=user)
    plan_copy = copy_plan(plan_with_pages)
    action_copy = plan_copy.actions.get()
    assert action_copy.latest_revision is not None
    rev_obj = action_copy.latest_revision.as_object()
    assert rev_obj.plan_id == plan_copy.pk


def test_action_draft_clashing_with_another_action_is_copied(plan_with_pages, action, user):
    """
    A draft is copied as it is, even if it would not validate against the plan's live content.

    Here the draft takes an identifier that another action has meanwhile been given. That is no
    reason to fail the copy; it becomes a problem only if someone publishes the draft.
    """
    # With moderation, saving a revision keeps it as an unpublished draft
    plan_with_pages.features.moderation_workflow = WorkflowFactory.create()
    plan_with_pages.features.save(update_fields=['moderation_workflow'])
    other_action = ActionFactory.create(plan=plan_with_pages)
    action.identifier = other_action.identifier
    action.save_revision(user=user, clean=False)

    plan_copy = copy_plan(plan_with_pages)

    action_copy = plan_copy.actions.get(copy_of=action)
    assert action_copy.latest_revision is not None
    assert action_copy.latest_revision.as_object().identifier == other_action.identifier


def test_original_action_revision_is_unchanged(plan_with_pages, action, user):
    """Copying a plan must not modify the original action's revision."""
    action.save_revision(user=user)
    original_rev_pk = action.latest_revision.pk
    copy_plan(plan_with_pages)
    action.refresh_from_db()
    # The original action still points to the same revision
    assert action.latest_revision_id == original_rev_pk
    # The revision content is unchanged (references still point to the original plan)
    original_rev_obj = action.latest_revision.as_object()
    assert original_rev_obj.plan_id == plan_with_pages.pk
    assert original_rev_obj.pk == action.pk
    assert original_rev_obj.uuid == action.uuid


def test_non_clusterable_model_revision_is_copied(plan_with_pages):
    """
    Verify that revisions are copied for non-ClusterableModel RevisionMixin models.

    These models have i18n default_language_field that traverses a regular ForeignKey
    (not ParentalKey), e.g., 'plan__primary_language_lowercase'.
    """
    action_status = ActionStatusFactory.create(plan=plan_with_pages, name='On time')
    action_status.save_revision()
    original_rev = action_status.latest_revision
    plan_copy = copy_plan(plan_with_pages)
    status_copy = plan_copy.action_statuses.get(name='On time')
    # Revision is copied and points to the copy's plan
    assert status_copy.latest_revision is not None
    assert status_copy.latest_revision != original_rev
    rev_obj = status_copy.latest_revision.as_object()
    assert rev_obj.pk == status_copy.pk
    assert rev_obj.plan_id == plan_copy.pk
    # The original's revision is unchanged
    action_status.refresh_from_db()
    assert action_status.latest_revision == original_rev


def test_model_without_revision_is_not_affected(plan_with_pages, action):
    """Models without a latest_revision should not get a revision created by copying."""
    assert action.latest_revision is None
    plan_copy = copy_plan(plan_with_pages)
    action_copy = plan_copy.actions.get()
    assert action_copy.latest_revision is None


@pytest.mark.parametrize('category_type__synchronize_with_pages', [True])
def test_category_type_with_revision_and_page_sync_does_not_duplicate_pages(
    plan_with_pages, category_type, category, category_level, user
):
    category_type.save_revision(user=user)
    source_ct_page_count = category_type.category_type_pages.count()
    source_cat_page_count = category.category_pages.count()

    plan_copy = copy_plan(plan_with_pages)

    ct_copy = plan_copy.category_types.get()
    cat_copy = ct_copy.categories.get()
    assert ct_copy.category_type_pages.count() == source_ct_page_count
    assert cat_copy.category_pages.count() == source_cat_page_count


def test_attribute_type_revision_with_stale_snapshot_can_be_copied(plan_with_pages, category, user):
    attribute_type = AttributeTypeFactory.create(
        scope=plan_with_pages,
        object_content_type=ContentType.objects.get_for_model(Category),
        format=AttributeType.AttributeFormat.ORDERED_CHOICE,
    )
    attribute_type.save_revision(user=user)
    option = AttributeTypeChoiceOptionFactory.create(type=attribute_type)
    AttributeChoiceFactory.create(type=attribute_type, choice=option, content_object=category)

    copy_plan(plan_with_pages)


def test_copying_repairs_impossible_draft_state_without_revision(plan_with_pages, action):
    action.has_unpublished_changes = True
    action.save(update_fields=['has_unpublished_changes'])

    plan_copy = copy_plan(plan_with_pages)
    action_copy = plan_copy.actions.get()

    assert action_copy.latest_revision is None
    assert not action_copy.has_unpublished_changes


def test_report_type_attribute_field_references_are_updated(plan_with_pages):
    """When copying a plan, attribute_type references in ReportType.fields are updated to the copy."""
    action_ct = ContentType.objects.get_for_model(Action)
    attribute_type = AttributeTypeFactory.create(
        scope=plan_with_pages,
        object_content_type=action_ct,
    )
    ReportTypeFactory.create(
        plan=plan_with_pages,
        fields__0__attribute__attribute_type=attribute_type,
    )
    plan_copy = copy_plan(plan_with_pages)
    report_type_copy = plan_copy.report_types.get()
    attribute_field_copy = report_type_copy.fields[0]
    assert attribute_field_copy.block_type == 'attribute'
    attribute_type_copy = attribute_field_copy.value['attribute_type']
    assert attribute_type_copy.pk != attribute_type.pk
    assert attribute_type_copy.scope_id == plan_copy.pk


def test_report_type_category_field_references_are_updated(plan_with_pages):
    """When copying a plan, category_type references in ReportType.fields are updated to the copy."""
    category_type = CategoryTypeFactory.create(plan=plan_with_pages)
    ReportTypeFactory.create(
        plan=plan_with_pages,
        fields__0__categories__category_type=category_type,
    )
    plan_copy = copy_plan(plan_with_pages)
    report_type_copy = plan_copy.report_types.get()
    category_field_copy = report_type_copy.fields[0]
    assert category_field_copy.block_type == 'categories'
    category_type_copy = category_field_copy.value['category_type']
    assert category_type_copy.pk != category_type.pk
    assert category_type_copy.plan == plan_copy


def test_copy_plan_copies_print_layout_customization(plan_with_pages):
    global_defaults = set(ReportActionPrintLayoutCustomization.objects.filter(plan=None))
    customization = ReportActionPrintLayoutCustomization.objects.create(
        plan=plan_with_pages, max_columns=2, width_needed=[[100, 1], [400, 2]]
    )

    plan_copy = copy_plan(plan_with_pages)

    customization_copy = ReportActionPrintLayoutCustomization.objects.get(plan=plan_copy)
    assert customization_copy != customization
    assert customization_copy.max_columns == 2
    assert customization_copy.width_needed == [[100, 1], [400, 2]]
    customization.refresh_from_db()
    assert customization.plan == plan_with_pages
    # The global defaults are not copied
    assert set(ReportActionPrintLayoutCustomization.objects.filter(plan=None)) == global_defaults


def test_copy_plan_without_print_layout_customization(plan_with_pages):
    plan_copy = copy_plan(plan_with_pages)

    assert not ReportActionPrintLayoutCustomization.objects.filter(plan=plan_copy).exists()


def test_documentation_pages_are_copied(plan_with_pages):
    global_root = Page.get_first_root_node()
    assert global_root is not None
    doc_root = DocumentationRootPage(title='Documentation', plan=plan_with_pages, slug='docs')
    global_root.add_child(instance=doc_root)

    plan_copy = copy_plan(plan_with_pages)

    assert plan_copy.documentation_root_pages.count() == 1
    doc_root_copy = plan_copy.documentation_root_pages.get()
    assert doc_root_copy.pk != doc_root.pk
    assert doc_root_copy.plan == plan_copy


def test_plan_groups_of_copy_get_permissions_on_its_pages_and_collection(plan_with_pages):
    global_root = Page.get_first_root_node()
    assert global_root is not None
    global_root.add_child(instance=DocumentationRootPage(title='Documentation', plan=plan_with_pages, slug='docs'))
    assert plan_with_pages.primary_action_classification is None  # otherwise, restoring it would save the plan copy

    plan_copy = copy_plan(plan_with_pages)

    assert plan_copy.site is not None
    root_pages = {*plan_copy.site.root_page.get_translations(inclusive=True), *plan_copy.documentation_root_pages.all()}
    assert len(root_pages) == 3
    admin_page_perms = GroupPagePermission.objects.filter(group=plan_copy.admin_group)
    assert {perm.page.specific for perm in admin_page_perms} == root_pages
    for group in (plan_copy.admin_group, plan_copy.contact_person_group):
        collection_perms = GroupCollectionPermission.objects.filter(group=group)
        assert collection_perms.exists()
        assert {perm.collection for perm in collection_perms} == {plan_copy.root_collection}


def test_documentation_pages_original_is_unchanged(plan_with_pages):
    global_root = Page.get_first_root_node()
    assert global_root is not None
    doc_root = DocumentationRootPage(title='Documentation', plan=plan_with_pages, slug='docs')
    global_root.add_child(instance=doc_root)

    copy_plan(plan_with_pages)

    doc_root.refresh_from_db()
    assert doc_root.plan == plan_with_pages
    assert plan_with_pages.documentation_root_pages.count() == 1


def test_copy_attribute_types_excludes_other_plans_category_type_scoped_attribute_types(plan_with_pages):
    # AttributeType uses a generic foreign key for its scope, so _copy_attribute_types must filter by
    # scope_id__in=plan.category_types.all() to avoid accidentally copying attribute types that belong
    # to another plan's category types. A regression in that filter could silently copy foreign attribute
    # types into the plan copy, corrupting the copied plan's data.
    category_type = CategoryTypeFactory.create(plan=plan_with_pages)
    attribute_type = AttributeTypeFactory.create(scope=category_type)

    other_plan = PlanFactory.create()
    other_category_type = CategoryTypeFactory.create(plan=other_plan)
    other_attribute_type = AttributeTypeFactory.create(scope=other_category_type)

    plan_copy = copy_plan(plan_with_pages)

    category_type_ct = ContentType.objects.get_for_model(CategoryType)
    category_type_copy = plan_copy.category_types.get()
    copied_ats = AttributeType.objects.filter(scope_content_type=category_type_ct, scope_id=category_type_copy.pk)
    assert copied_ats.count() == 1
    assert copied_ats.get().pk != attribute_type.pk

    # The other plan's attribute type must not be copied or modified
    other_ats = AttributeType.objects.filter(scope_content_type=category_type_ct, scope_id=other_category_type.pk)
    assert other_ats.count() == 1
    assert other_ats.get() == other_attribute_type


class TestUpdateReferenceIndexImmediately:
    def test_reference_index_is_updated_immediately(self, plan_with_pages, static_page):
        doc = AplansDocumentFactory.create(collection=plan_with_pages.root_collection, title='doc')
        static_page.body = [('paragraph', RichText(html_with_references([doc])))]
        static_page.save()
        refs = list(ReferenceIndex.get_references_for_object(static_page))
        assert any(str(ref.to_object_id) == str(doc.pk) for ref in refs)

    def test_update_indexed_references_uses_immediate_index(self, plan_with_pages, static_page):
        doc = AplansDocumentFactory.create(collection=plan_with_pages.root_collection, title='doc')
        # doc_copy uses the same title so html_with_references produces the same text content.
        doc_copy = AplansDocumentFactory.create(collection=plan_with_pages.root_collection, title='doc')

        static_page.body = [('paragraph', RichText(html_with_references([doc])))]

        clone_visitor = CloneVisitor(site_hostname='copy.example.com')
        clone_visitor.register_copy(doc, doc_copy)
        # Register static_page as a "copy" so _update_stream_field_reference allows modifying it.
        fake_original = StaticPage(pk=static_page.pk + 999999)
        clone_visitor.register_copy(fake_original, static_page)

        static_page.save()

        fields = UpdateReferencesVisitor(clone_visitor).update_indexed_references(static_page)
        assert 'body' in fields
        assert static_page.body[0].value.source == html_with_references([doc_copy])

    def test_clone_uses_current_rich_text_references(self, plan_with_pages, static_page):
        doc = AplansDocumentFactory.create(collection=plan_with_pages.root_collection, title='doc')
        static_page.body = [('paragraph', RichText(html_with_references([doc])))]
        static_page.save()

        new_plan_identifier = plan_with_pages.default_identifier_for_copying()
        new_plan_name = plan_with_pages.default_name_for_copying()
        new_site_hostname = _new_site_hostname(plan_with_pages, new_plan_identifier)
        clone_visitor = CloneVisitor(
            site_hostname=new_site_hostname,
            plan_identifier=new_plan_identifier,
            plan_name=new_plan_name,
        )

        with transaction.atomic():
            plan_copy = _clone_plan_objects(plan_with_pages, clone_visitor, None, copy_indicators=False)

        page_copy = plan_copy.root_page.get_children().type(StaticPage).get().specific
        assert isinstance(page_copy, StaticPage)
        doc_copy = AplansDocument.objects.get(collection=plan_copy.root_collection, title=doc.title)
        body = page_copy.body
        assert body is not None
        body_value = body[0].value
        assert body_value is not None
        assert body_value.source == html_with_references([doc_copy])
        assert body_value.source != html_with_references([doc])


def test_copy_plan_copies_base_level_content_block(plan_with_pages):
    """ContentBlock with template=None is copied and its base points to the copy of BaseTemplate."""
    base = BaseTemplateFactory.create(plan=plan_with_pages)
    ContentBlock.objects.create(base=base, template=None, identifier='intro', content='<p>Intro</p>')

    plan_copy = copy_plan(plan_with_pages)

    base_copy = plan_copy.notification_base_template
    assert base_copy != base
    assert base_copy.content_blocks.count() == 1
    block_copy = base_copy.content_blocks.get()
    assert block_copy.base == base_copy
    assert block_copy.template is None
    assert block_copy.identifier == 'intro'


def test_copy_plan_copies_template_specific_content_block(plan_with_pages):
    """ContentBlock with template!=None is copied; both base and template point to their copies."""
    base = BaseTemplateFactory.create(plan=plan_with_pages)
    template = AutomaticNotificationTemplateFactory.create(base=base)
    ContentBlock.objects.create(base=base, template=template, identifier='intro', content='<p>Template intro</p>')

    plan_copy = copy_plan(plan_with_pages)

    base_copy = plan_copy.notification_base_template
    assert base_copy != base
    template_copy = base_copy.templates.get()
    assert template_copy != template
    assert base_copy.content_blocks.count() == 1
    block_copy = base_copy.content_blocks.get()
    assert block_copy.base == base_copy
    assert block_copy.template == template_copy
    # ContentBlock.save() enforces this invariant; verify the copy satisfies it
    assert block_copy.template.base == block_copy.base
    assert block_copy.identifier == 'intro'


def test_copy_plan_does_not_duplicate_template_specific_content_block(plan_with_pages):
    """
    Template-specific ContentBlocks must not be copied twice.

    Since base.content_blocks returns ALL ContentBlocks (including template-specific ones), traversing both base ->
    content_blocks and base -> templates -> content_blocks in the clone structure would register the same block twice,
    which would cause an AssertionError in register_copy.
    """
    base = BaseTemplateFactory.create(plan=plan_with_pages)
    template = AutomaticNotificationTemplateFactory.create(base=base)
    ContentBlock.objects.create(base=base, template=None, identifier='outro', content='<p>Base outro</p>')
    ContentBlock.objects.create(base=base, template=template, identifier='intro', content='<p>Template intro</p>')

    plan_copy = copy_plan(plan_with_pages)

    base_copy = plan_copy.notification_base_template
    template_copy = base_copy.templates.get()
    # Each original block must produce exactly one copy
    assert base_copy.content_blocks.count() == 2
    base_block = base_copy.content_blocks.get(template__isnull=True)
    assert base_block.base == base_copy
    assert base_block.identifier == 'outro'
    template_block = ContentBlock.objects.get(base=base_copy, template=template_copy)
    assert template_block.base == base_copy
    assert template_block.template == template_copy
    assert template_block.template.base == template_block.base
    assert template_block.identifier == 'intro'


def test_copy_plan_disables_notifications(plan_with_pages):
    """Copied plan always has notifications_enabled=False, even if the original has it enabled."""
    plan_with_pages.notification_settings.notifications_enabled = True
    plan_with_pages.notification_settings.save(update_fields=['notifications_enabled'])

    plan_copy = copy_plan(plan_with_pages)

    assert not plan_copy.notification_settings.notifications_enabled


def _translate_page(page: Page, locale: Locale) -> Translation:
    """Translate `page` into `locale` with wagtail-localize, translating its title to `'<title> (translated)'`."""
    TranslationCreator(user=None, target_locales=[locale]).create_translations(page)
    source = TranslationSource.objects.get_for_instance(page)
    title_segment = StringSegment.objects.get(source=source, context__path='title')
    StringTranslation.objects.create(
        translation_of=title_segment.string,
        locale=locale,
        context=title_segment.context,
        data=f'{page.title} (translated)',
        translation_type=StringTranslation.TRANSLATION_TYPE_MANUAL,
    )
    translation = source.translations.get(target_locale=locale)
    translation.save_target(publish=True)
    return translation


def test_copy_translated_page_with_struct_block_stored_as_null(plan_with_pages):
    other_locale = Locale.objects.get(language_code=plan_with_pages.other_languages[0])
    page = plan_with_pages.root_page.get_children().type(ActionListPage).get().specific
    assert page.get_translation_or_none(other_locale) is not None
    set_legacy_null_filter(page)
    # Give the translation source a snapshot from back then, which contains the block stored as null too
    source = TranslationSource.objects.get_for_instance(page)
    content = json.loads(source.content_json)
    assert page.primary_filters is not None
    content['primary_filters'] = json.dumps(list(page.primary_filters.raw_data))
    source.content_json = json.dumps(content)
    source.save(update_fields=['content_json'])

    plan_copy = copy_plan(plan_with_pages)

    page_copy = get_page_copy(page, plan_copy)
    source_copy = TranslationSource.objects.get_for_instance(page_copy)
    assert [block['type'] for block in json.loads(json.loads(source_copy.content_json)['primary_filters'])] == ['status']
    assert source_copy.translations.get().target_locale == other_locale


def test_copy_translated_page_with_outdated_translation_source_snapshot(plan_with_pages):
    other_locale = Locale.objects.get(language_code=plan_with_pages.other_languages[0])
    page = StaticPageFactory.create(parent=plan_with_pages.root_page, title='Page')
    _translate_page(page, other_locale)
    # Make the snapshot look like one taken before a struct block was a list block, which wagtail-localize cannot
    # extract segments from. (Migrations of StreamFields don't migrate snapshots.)
    source = TranslationSource.objects.get_for_instance(page)
    content = json.loads(source.content_json)
    content['body'] = json.dumps([{'type': 'indicator_group', 'value': [{'indicator': 1, 'style': 'graph'}], 'id': str(uuid4())}])
    source.content_json = json.dumps(content)
    source.save(update_fields=['content_json'])

    plan_copy = copy_plan(plan_with_pages)

    page_copy = get_page_copy(page, plan_copy)
    source_copy = TranslationSource.objects.get_for_instance(page_copy)
    # The copy gets a snapshot of the current content of the page copy instead
    assert 'indicator_group' not in json.loads(source_copy.content_json)['body']
    assert json.loads(source_copy.content_json)['title'] == page_copy.title
    assert source_copy.translations.get().target_locale == other_locale
    title_context_copy = TranslationContext.objects.get(object=source_copy.object, path='title')
    assert StringTranslation.objects.get(context=title_context_copy).data == 'Page (translated)'
    assert page_copy.get_translation(other_locale).title == 'Page (translated)'


@pytest.mark.parametrize(
    ('body', 'fits'),
    [
        pytest.param([], True, id='empty'),
        pytest.param(
            [{'type': 'indicator_group', 'value': {'title': '', 'indicators': [{'indicator': 1, 'style': 'graph'}]}}],
            True,
            id='current-struct-with-legacy-list-items',
        ),
        pytest.param(
            [{'type': 'indicator_group', 'value': {'title': '', 'indicators': [{'type': 'item', 'value': {}, 'id': 'x'}]}}],
            True,
            id='current-struct-with-list-items-in-block-format',
        ),
        pytest.param([{'type': 'indicator_group', 'value': None}], True, id='struct-stored-as-null'),
        pytest.param(
            [{'type': 'indicator_group', 'value': [{'indicator': 1, 'style': 'graph'}]}], False, id='struct-stored-as-list'
        ),
        pytest.param([{'type': 'no_such_block', 'value': None}], False, id='unknown-block-type'),
    ],
)
def test_snapshot_fits_stream_blocks(body, fits):
    assert _snapshot_fits_stream_blocks(StaticPage, {'body': json.dumps(body)}) is fits


def test_copied_subpages_are_translations_of_each_other(plan_with_pages):
    other_locale = Locale.objects.get(language_code=plan_with_pages.other_languages[0])
    page = StaticPageFactory.create(parent=plan_with_pages.root_page, title='Page')
    _translate_page(page, other_locale)

    plan_copy = copy_plan(plan_with_pages)

    page_copy = get_page_copy(page, plan_copy)
    translation_copy = page_copy.get_translation(other_locale)
    assert translation_copy.get_parent().pk == plan_copy.root_page.get_translation(other_locale).pk
    assert translation_copy.title == 'Page (translated)'
    assert page_copy.translation_key != page.translation_key


def test_copied_pages_keep_translation_data(plan_with_pages):
    other_locale = Locale.objects.get(language_code=plan_with_pages.other_languages[0])
    page = StaticPageFactory.create(parent=plan_with_pages.root_page, title='Page')
    _translate_page(page, other_locale)

    plan_copy = copy_plan(plan_with_pages)

    page_copy = get_page_copy(page, plan_copy)
    source_copy = TranslationSource.objects.get_for_instance(page_copy)
    assert source_copy != TranslationSource.objects.get_for_instance(page)
    translation_copy = source_copy.translations.get()
    assert translation_copy.target_locale == other_locale
    assert translation_copy.enabled
    title_context_copy = TranslationContext.objects.get(object=source_copy.object, path='title')
    assert StringTranslation.objects.get(context=title_context_copy).data == 'Page (translated)'
    root_source_copy = TranslationSource.objects.get_for_instance(plan_copy.root_page)
    assert root_source_copy.translations.filter(target_locale=other_locale, enabled=True).exists()


def test_syncing_copied_page_translation_updates_translation_copy(plan_with_pages):
    other_locale = Locale.objects.get(language_code=plan_with_pages.other_languages[0])
    page = StaticPageFactory.create(parent=plan_with_pages.root_page, title='Page')
    _translate_page(page, other_locale)
    plan_copy = copy_plan(plan_with_pages)
    page_copy = get_page_copy(page, plan_copy)
    translation_copy = page_copy.get_translation(other_locale)
    page_copy.lead_paragraph = 'New lead paragraph'
    page_copy.save_revision().publish()

    # This is what the "Sync translated pages" button does
    source_copy = TranslationSource.objects.get_for_instance(page_copy)
    source_copy.update_from_db()
    for translation in source_copy.translations.filter(enabled=True):
        translation.save_target(publish=True)

    translation_copy.refresh_from_db()
    assert translation_copy.title == 'Page (translated)'
    assert translation_copy.specific.lead_paragraph == 'New lead paragraph'
    assert Page.objects.filter(translation_key=page_copy.translation_key).count() == 2
    # The original's translation is unaffected
    assert page.get_translation(other_locale).specific.lead_paragraph != 'New lead paragraph'


def test_copied_segment_override_references_copied_image(plan_with_pages):
    other_locale = Locale.objects.get(language_code=plan_with_pages.other_languages[0])
    image = AplansImageFactory.create(collection=plan_with_pages.root_collection, title='image')
    overriding_image = AplansImageFactory.create(collection=plan_with_pages.root_collection, title='overriding image')
    page = StaticPageFactory.create(parent=plan_with_pages.root_page, header_image=image)
    translation = _translate_page(page, other_locale)
    header_image_segment = OverridableSegment.objects.get(source=translation.source, context__path='header_image')
    SegmentOverride.objects.create(
        locale=other_locale,
        context=header_image_segment.context,
        data_json=json.dumps(overriding_image.pk),
    )

    plan_copy = copy_plan(plan_with_pages)

    page_copy = get_page_copy(page, plan_copy)
    overriding_image_copy = AplansImage.objects.get(collection=plan_copy.root_collection, title='overriding image')
    assert overriding_image_copy.pk != overriding_image.pk
    override_copy = SegmentOverride.objects.get(context__object_id=page_copy.translation_key, context__path='header_image')
    assert json.loads(override_copy.data_json) == overriding_image_copy.pk
    # Syncing applies the override to the translation copy
    source_copy = TranslationSource.objects.get_for_instance(page_copy)
    source_copy.translations.get().save_target(publish=True)
    assert page_copy.get_translation(other_locale).specific.header_image == overriding_image_copy


def test_copied_translation_source_keeps_unsynced_snapshot(plan_with_pages):
    other_locale = Locale.objects.get(language_code=plan_with_pages.other_languages[0])
    image = AplansImageFactory.create(collection=plan_with_pages.root_collection, title='image')
    page = StaticPageFactory.create(parent=plan_with_pages.root_page, title='Page', header_image=image)
    translation = _translate_page(page, other_locale)
    # Change the source page without syncing its translation
    page.title = 'Changed page'
    page.save_revision().publish()

    plan_copy = copy_plan(plan_with_pages)

    page_copy = get_page_copy(page, plan_copy)
    source_copy = TranslationSource.objects.get_for_instance(page_copy)
    snapshot = source_copy.as_instance()
    assert snapshot.title == 'Page'
    image_copy = AplansImage.objects.get(collection=plan_copy.root_collection, title='image')
    assert snapshot.header_image == image_copy
    assert source_copy.last_updated_at == translation.source.last_updated_at
    assert source_copy.translations.get().get_progress() == translation.get_progress()


def test_copied_segment_override_is_resolved_in_source_snapshot_containing_it(plan_with_pages):
    other_locale = Locale.objects.get(language_code=plan_with_pages.other_languages[0])
    image = AplansImageFactory.create(collection=plan_with_pages.root_collection, title='image')
    overriding_image = AplansImageFactory.create(collection=plan_with_pages.root_collection, title='overriding image')
    page = StaticPageFactory.create(parent=plan_with_pages.root_page)
    _translate_page(page, other_locale)
    # The translation is itself a translation source, with content that the other source doesn't have
    translated_page = page.get_translation(other_locale).specific
    translated_page.body = [('large_image', {'image': image})]
    translated_page.save_revision().publish()
    other_source, _ = TranslationSource.get_or_create_from_instance(translated_page)
    image_segment = OverridableSegment.objects.get(source=other_source, context__path__endswith='.image')
    # Contexts created before wagtail-localize 1.0 have no field path, so it must be computed from the content
    TranslationContext.objects.filter(pk=image_segment.context.pk).update(field_path='')
    SegmentOverride.objects.create(
        locale=page.locale,
        context=image_segment.context,
        data_json=json.dumps(overriding_image.pk),
    )

    plan_copy = copy_plan(plan_with_pages)

    page_copy = get_page_copy(page, plan_copy)
    overriding_image_copy = AplansImage.objects.get(collection=plan_copy.root_collection, title='overriding image')
    override_copy = SegmentOverride.objects.get(
        context__object_id=page_copy.translation_key, context__path=image_segment.context.path
    )
    assert json.loads(override_copy.data_json) == overriding_image_copy.pk


def test_copied_translations_are_linked_when_locale_trees_differ(plan_with_pages):
    other_locale = Locale.objects.get(language_code=plan_with_pages.other_languages[0])
    other_root_page = plan_with_pages.root_page.get_translation(other_locale)
    # A page that exists only in the other locale, sorted before the translated page in the other locale's tree
    StaticPageFactory.create(parent=other_root_page, title='Other locale only', locale=other_locale)
    page = StaticPageFactory.create(parent=plan_with_pages.root_page, title='Page')
    _translate_page(page, other_locale)
    # A page that has not been translated
    StaticPageFactory.create(parent=plan_with_pages.root_page, title='Untranslated')

    plan_copy = copy_plan(plan_with_pages)

    other_root_page_copy = plan_copy.root_page.get_translation(other_locale)
    page_copy = get_page_copy(page, plan_copy)
    assert page_copy.get_translation(other_locale).title == 'Page (translated)'
    for title, root in [('Other locale only', other_root_page_copy), ('Untranslated', plan_copy.root_page)]:
        copy = root.get_children().get(title=title)
        assert not copy.get_translations().exists()


def test_page_links_in_copied_page_and_translation_source_point_to_page_copies(plan_with_pages):
    other_locale = Locale.objects.get(language_code=plan_with_pages.other_languages[0])
    linked_page = StaticPageFactory.create(parent=plan_with_pages.root_page, title='Linked page')
    page = StaticPageFactory.create(parent=plan_with_pages.root_page, title='Page')
    page.body = [('paragraph', RichText(html_with_references([linked_page])))]
    page.save_revision().publish()
    _translate_page(page, other_locale)

    plan_copy = copy_plan(plan_with_pages)

    linked_page_copy = get_page_copy(linked_page, plan_copy)
    page_copy = get_page_copy(page, plan_copy)
    expected_link = f'<a linktype="page" id="{linked_page_copy.pk}">'
    assert expected_link in page_copy.body[0].value.source
    snapshot = TranslationSource.objects.get_for_instance(page_copy).as_instance()
    assert expected_link in snapshot.body[0].value.source
