"""The notification base template's admin edit view."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.urls import reverse

import pytest

from admin_site.tests.factories import ClientPlanFactory
from admin_site.tests.utils import post_data
from notifications.models import AutomaticNotificationTemplate, BaseTemplate, ContentBlock
from notifications.notifications import NotificationType
from notifications.tests.factories import AutomaticNotificationTemplateFactory, BaseTemplateFactory

if TYPE_CHECKING:
    from django.forms import BaseFormSet

pytestmark = pytest.mark.django_db


@pytest.fixture
def admin_client(client, plan_with_pages, plan_admin_user):
    ClientPlanFactory.create(plan=plan_with_pages)
    client.force_login(plan_admin_user)
    return client


def _form_prefix(formset: BaseFormSet, instance) -> str:
    return next(form.prefix for form in formset.forms if form.instance.pk == instance.pk)


@pytest.fixture
def base(plan_with_pages):
    return BaseTemplateFactory.create(plan=plan_with_pages)


@pytest.fixture
def templates(base) -> tuple[AutomaticNotificationTemplate, AutomaticNotificationTemplate]:
    """Return a template to delete and one to keep."""
    type_deleted, type_kept = (t.identifier for t in list(NotificationType)[:2])
    deleted = AutomaticNotificationTemplateFactory.create(base=base, type=type_deleted)
    kept = AutomaticNotificationTemplateFactory.create(base=base, type=type_kept)
    return deleted, kept


def _edit_url(base) -> str:
    return reverse('wagtailsnippets_notifications_basetemplate:edit', args=(base.pk,))


def _block(base, template, identifier: str) -> ContentBlock:
    return ContentBlock.objects.create(base=base, template=template, identifier=identifier, content='<p>Text</p>')


def _post_deleting(admin_client, base, template, **changes: str):
    """Post the edit form, as loaded now, with `template` deleted and the given fields changed."""
    form = admin_client.get(_edit_url(base)).context['form']
    data = post_data(form)
    data[f'{_form_prefix(form.formsets["templates"], template)}-DELETE'] = '1'
    data.update(changes)
    return data


def test_deleting_template_deletes_its_content_blocks(admin_client, base, templates):
    deleted, kept = templates
    _block(base, deleted, 'intro')
    kept_block = _block(base, kept, 'intro')
    shared_block = _block(base, None, 'outro')

    data = _post_deleting(admin_client, base, deleted)
    response = admin_client.post(_edit_url(base), data)

    assert response.status_code == 302
    assert set(AutomaticNotificationTemplate.objects.filter(base=base)) == {kept}
    assert set(ContentBlock.objects.filter(base=base)) == {kept_block, shared_block}


def test_deleting_template_deletes_content_blocks_added_after_loading_the_form(admin_client, base, templates):
    deleted, kept = templates
    kept_block = _block(base, kept, 'intro')
    data = _post_deleting(admin_client, base, deleted)
    _block(base, deleted, 'intro')  # someone else adds this meanwhile

    response = admin_client.post(_edit_url(base), data)

    assert response.status_code == 302
    assert set(AutomaticNotificationTemplate.objects.filter(base=base)) == {kept}
    assert set(ContentBlock.objects.filter(base=base)) == {kept_block}


def test_content_block_moved_to_a_kept_template_survives(admin_client, base, templates):
    deleted, kept = templates
    moved_block = _block(base, deleted, 'intro')
    form = admin_client.get(_edit_url(base)).context['form']
    prefix = _form_prefix(form.formsets['content_blocks'], moved_block)

    data = _post_deleting(admin_client, base, deleted, **{f'{prefix}-template': str(kept.pk)})
    response = admin_client.post(_edit_url(base), data)

    assert response.status_code == 302
    assert set(AutomaticNotificationTemplate.objects.filter(base=base)) == {kept}
    moved_block.refresh_from_db()
    assert moved_block.template == kept


def test_saving_with_prefetched_templates_keeps_blocks_of_templates_added_meanwhile(base, templates):
    deleted, _kept = templates
    stale = BaseTemplate.objects.prefetch_related('templates').get(pk=base.pk)
    deleted.delete()
    added = AutomaticNotificationTemplateFactory.create(base=base, type=deleted.type)
    added_block = _block(base, added, 'intro')

    stale.from_name = 'Changed'
    stale.save()

    assert ContentBlock.objects.filter(pk=added_block.pk).exists()


def test_saving_tolerates_a_template_deleted_meanwhile(base, templates):
    deleted, kept = templates
    kept_block = _block(base, kept, 'intro')
    _block(base, deleted, 'intro')
    stale = BaseTemplate.objects.get(pk=base.pk)
    # Stage both relations unchanged, like the admin form does, but with the template deleted in between
    stale.content_blocks.set(list(stale.content_blocks.all()))
    deleted.delete()
    stale.templates.set(list(stale.templates.all()))

    stale.save()

    assert set(ContentBlock.objects.filter(base=base)) == {kept_block}


def test_saving_does_not_drop_a_block_moved_to_another_bases_template(base, templates):
    _deleted, kept = templates
    block = _block(base, kept, 'intro')
    foreign = AutomaticNotificationTemplateFactory.create()
    base.content_blocks.set([block])
    base.templates.set(list(base.templates.all()))
    block.template = foreign

    with pytest.raises(Exception, match='Mismatch between template base and content block base'):
        base.save()


def test_saving_with_update_fields_iterator_deletes_template_and_its_blocks(base, templates):
    deleted, kept = templates
    _block(base, deleted, 'intro')
    kept_block = _block(base, kept, 'intro')
    base.content_blocks.set(list(base.content_blocks.all()))
    base.templates.set([kept])

    base.save(update_fields=iter(['templates', 'content_blocks']))

    assert set(AutomaticNotificationTemplate.objects.filter(base=base)) == {kept}
    assert set(ContentBlock.objects.filter(base=base)) == {kept_block}
