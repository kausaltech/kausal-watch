from unittest.mock import call, patch

from django.db.models.signals import post_delete, post_save
from reversion.models import Revision as ReversionRevision
from wagtail.models import Revision, Site

import factory
import pytest
from wagtail_localize.models import String, TranslatableObject, TranslationSource

from actions.management.commands.destructively_trim_db import Command
from actions.models import Plan
from actions.models.public_user import PublicUser
from actions.tests.factories import ActionFactory, PlanFactory
from admin_site.models import Client
from admin_site.tests.factories import ClientFactory, ClientPlanFactory
from indicators.models.common_indicator import CommonIndicator, FrameworkIndicator, PlanCommonIndicator
from indicators.models.metadata import Framework
from indicators.tests.factories import CommonIndicatorFactory, IndicatorFactory
from orgs.models import Organization
from pages.models import PlanRootPage
from pages.tests.factories import CategoryTypePageFactory, StaticPageFactory

pytestmark = pytest.mark.django_db


def test_delete_missing_object_wagtail_revisions_keeps_existing_drafts():
    action = ActionFactory.create()
    revision = action.save_revision(user=None)

    command = Command()
    command.delete_entries_for_missing_objects(Revision)
    command.repair_has_unpublished_changes()

    action.refresh_from_db()
    assert action.latest_revision_id == revision.id
    assert Revision.objects.filter(id=revision.id).exists()


def test_delete_missing_object_wagtail_revisions_deletes_orphaned_drafts():
    action = ActionFactory.create()
    revision = action.save_revision(user=None)
    action.delete()

    command = Command()
    command.delete_entries_for_missing_objects(Revision)
    command.repair_has_unpublished_changes()

    assert not Revision.objects.filter(id=revision.id).exists()


def test_delete_missing_object_wagtail_revisions_handles_page_subclasses(plan_with_pages):
    page = StaticPageFactory.create(parent=plan_with_pages.root_page)
    revision = page.save_revision(user=None)

    command = Command()
    command.delete_entries_for_missing_objects(Revision)
    command.repair_has_unpublished_changes()

    page.refresh_from_db()
    assert page.latest_revision_id == revision.id
    assert Revision.objects.filter(id=revision.id).exists()


def test_delete_missing_object_wagtail_revisions_handles_multi_table_page_subclasses(plan_with_pages, category_type):
    page = CategoryTypePageFactory.create(parent=plan_with_pages.root_page, category_type=category_type)
    revision = page.save_revision(user=None)

    command = Command()
    command.delete_entries_for_missing_objects(Revision)
    command.repair_has_unpublished_changes()

    page.refresh_from_db()
    assert page.latest_revision_id == revision.id
    assert Revision.objects.filter(id=revision.id).exists()


def test_delete_orphaned_translation_data_keeps_live_objects(plan_with_pages):
    page = StaticPageFactory.create(parent=plan_with_pages.root_page)
    TranslationSource.update_or_create_from_instance(page)
    assert TranslatableObject.objects.filter(translation_key=page.translation_key).exists()

    Command().delete_orphaned_translation_data()

    assert TranslatableObject.objects.filter(translation_key=page.translation_key).exists()
    assert TranslationSource.objects.filter(object_id=page.translation_key).exists()


def test_delete_orphaned_translation_data_deletes_orphans(plan_with_pages):
    page = StaticPageFactory.create(parent=plan_with_pages.root_page)
    TranslationSource.update_or_create_from_instance(page)
    translation_key = page.translation_key
    string_count = String.objects.count()
    assert string_count > 0

    # Delete the page with signals muted, exactly as the trim command does. This suppresses
    # wagtail_localize's own post_delete cleanup, leaving the translation data orphaned.
    with factory.django.mute_signals(post_delete):
        page.delete()
    assert TranslatableObject.objects.filter(translation_key=translation_key).exists()

    Command().delete_orphaned_translation_data()

    assert not TranslatableObject.objects.filter(translation_key=translation_key).exists()
    assert not TranslationSource.objects.filter(object_id=translation_key).exists()
    # The deleted page's strings are gone (count dropped), and no orphaned strings are left behind;
    # strings still referenced by other, live pages are kept.
    assert String.objects.count() < string_count
    assert not String.objects.filter(segments__isnull=True).exists()


def test_delete_orphaned_plan_pages(plan_with_pages):
    from audit_logging.models import PlanScopedModelLogEntry, PlanScopedPageLogEntry

    kept_root_id = plan_with_pages.root_page.id

    orphan_plan = PlanFactory.create()
    with factory.django.mute_signals(post_save):
        orphan_plan.create_default_site()
        orphan_plan.save()
    orphan_root_id = orphan_plan.root_page.id
    orphan_site_id = orphan_plan.site_id
    assert orphan_site_id is not None

    # Simulate a plan whose page tree was left behind. Clear the PROTECT-ed log entries first (as
    # Plan.delete() itself does), then bulk-delete the Plan row so its override's page cleanup is
    # bypassed and the PlanRootPage subtree and Site survive, as translated locale trees do in
    # practice.
    PlanScopedPageLogEntry.objects.filter(plan=orphan_plan).delete()
    PlanScopedModelLogEntry.objects.filter(plan=orphan_plan).delete()
    Plan.objects.filter(pk=orphan_plan.pk).delete()
    assert PlanRootPage.objects.filter(id=orphan_root_id).exists()

    Command().delete_orphaned_plan_pages()

    assert not PlanRootPage.objects.filter(id=orphan_root_id).exists()
    assert not Site.objects.filter(id=orphan_site_id).exists()
    assert PlanRootPage.objects.filter(id=kept_root_id).exists()


def test_delete_orphaned_translation_data_keeps_pending_translation_for_live_source(plan_with_pages):
    from wagtail.models import Locale

    from wagtail_localize.models import StringSegment, StringTranslation, Translation

    page = StaticPageFactory.create(parent=plan_with_pages.root_page)  # live source (English) instance
    source, _ = TranslationSource.update_or_create_from_instance(page)
    da = Locale.objects.get_or_create(language_code='da')[0]
    # An in-progress translation into Danish: the source is live but no Danish instance exists yet.
    translation = Translation.objects.create(source=source, target_locale=da)
    segment = StringSegment.objects.filter(source=source).first()
    assert segment is not None
    danish = StringTranslation.objects.create(
        translation_of=segment.string,
        locale=da,
        context=segment.context,
        data='Dansk tekst',
        translation_type=StringTranslation.TRANSLATION_TYPE_MANUAL,
    )

    Command().delete_orphaned_translation_data()

    # The source object is live, so its pending Danish translation work is preserved, not dropped.
    assert TranslationSource.objects.filter(pk=source.pk).exists()
    assert Translation.objects.filter(pk=translation.pk).exists()
    assert StringTranslation.objects.filter(pk=danish.pk).exists()


def test_delete_orphaned_translation_data_keeps_live_translation_memory(plan_with_pages):
    from wagtail.models import Locale

    from wagtail_localize.models import String, StringSegment, StringTranslation, TranslationContext

    page = StaticPageFactory.create(parent=plan_with_pages.root_page)  # live source object
    source, _ = TranslationSource.update_or_create_from_instance(page)
    da = Locale.objects.get_or_create(language_code='da')[0]
    context = TranslationContext.objects.filter(object_id=page.translation_key).first()
    assert context is not None
    # Obsolete translation memory: a source String no current segment references, but whose
    # translation is retained for reuse/PO export on the still-live object.
    stale = String.objects.create(locale=source.locale, data='Edited-away source text')
    memory = StringTranslation.objects.create(
        translation_of=stale,
        locale=da,
        context=context,
        data='Bevaret oversættelse',
        translation_type=StringTranslation.TRANSLATION_TYPE_MANUAL,
    )
    assert not StringSegment.objects.filter(string=stale).exists()

    Command().delete_orphaned_translation_data()

    # The String has no segment but still has a live-object translation, so it (and the translation)
    # must survive rather than being cascaded away.
    assert String.objects.filter(pk=stale.pk).exists()
    assert StringTranslation.objects.filter(pk=memory.pk).exists()


def test_prune_unused_common_indicators_keeps_indirect_dependencies():
    from indicators.models.common_indicator import CommonIndicatorNormalizator, RelatedCommonIndicator

    # Directly kept because a surviving indicator references it (Indicator.common is PROTECT).
    indicator = IndicatorFactory.create()
    assert indicator.common is not None
    used = indicator.common
    # A normalizer and a causally-related indicator, neither of which is itself linked to a plan or
    # a surviving indicator, so they are only reachable through the kept indicator's metadata.
    normalizer = CommonIndicatorFactory.create()
    normalization = CommonIndicatorNormalizator.objects.create(
        normalizable=used,
        normalizer=normalizer,
        unit=used.unit,
        unit_multiplier=1.0,
    )
    related = CommonIndicatorFactory.create()
    relation = RelatedCommonIndicator.objects.create(
        causal_indicator=used,
        effect_indicator=related,
        effect_type=RelatedCommonIndicator.INCREASES,
    )

    Command().prune_unused_common_indicators()

    # The indirectly-referenced indicators are kept, so the kept indicator's normalization and
    # relation metadata survives instead of being cascaded away.
    assert CommonIndicator.objects.filter(pk=normalizer.pk).exists()
    assert CommonIndicator.objects.filter(pk=related.pk).exists()
    assert CommonIndicatorNormalizator.objects.filter(pk=normalization.pk).exists()
    assert RelatedCommonIndicator.objects.filter(pk=relation.pk).exists()


def test_prune_unused_common_indicators():
    # Kept: referenced by a surviving indicator (Indicator.common is on_delete=PROTECT).
    indicator = IndicatorFactory.create()
    assert indicator.common is not None
    used_by_indicator = indicator.common
    # Kept: linked to a retained plan.
    plan = PlanFactory.create()
    used_by_plan = CommonIndicatorFactory.create()
    PlanCommonIndicator.objects.create(common_indicator=used_by_plan, plan=plan)
    # Deleted: not linked to any plan or indicator; leaves its framework empty.
    framework = Framework.objects.create(identifier='fw', name='Framework')
    unused = CommonIndicatorFactory.create()
    FrameworkIndicator.objects.create(common_indicator=unused, framework=framework, identifier='fi')

    Command().prune_unused_common_indicators()

    assert CommonIndicator.objects.filter(pk=used_by_indicator.pk).exists()
    assert CommonIndicator.objects.filter(pk=used_by_plan.pk).exists()
    assert not CommonIndicator.objects.filter(pk=unused.pk).exists()
    assert not Framework.objects.filter(pk=framework.pk).exists()


def test_delete_thoroughly_deletes_all_revision_history():
    with (
        patch.object(Command, 'delete_all') as delete_all,
        patch.object(Command, 'repair_has_unpublished_changes'),
    ):
        Command().delete_thoroughly()

    delete_all.assert_has_calls([call(ReversionRevision), call(Revision)], any_order=False)


def test_delete_data_deletes_public_users_of_deleted_clients_only():
    kept_plan = PlanFactory.create()
    deleted_plan = PlanFactory.create()
    shared_client = ClientFactory.create()
    deleted_client = ClientFactory.create()
    ClientPlanFactory.create(client=shared_client, plan=kept_plan)
    ClientPlanFactory.create(client=shared_client, plan=deleted_plan)
    ClientPlanFactory.create(client=deleted_client, plan=deleted_plan)
    kept_user = PublicUser.objects.create(email='kept@example.com', client=shared_client)
    deleted_user = PublicUser.objects.create(email='deleted@example.com', client=deleted_client)

    Command().delete_data(Plan.objects.filter(id=deleted_plan.id), Organization.objects.none())

    assert PublicUser.objects.filter(id=kept_user.id).exists()
    assert not PublicUser.objects.filter(id=deleted_user.id).exists()
    assert Client.objects.filter(id=shared_client.id).exists()
    assert not Client.objects.filter(id=deleted_client.id).exists()
