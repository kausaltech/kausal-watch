from __future__ import annotations

import json
from typing import Any

from django.db import migrations
from django.db.models import F, JSONField
from django.db.models.functions import Cast
from django.utils.html import escape
from loguru import logger
from wagtail.blocks import StreamValue

# The help text of dashboard chart blocks used to be a CharBlock and is now a RichTextBlock.
# Turn the stored plain text into HTML, escaping it so that characters like `&` and `<`
# keep showing up as text instead of being read as markup.
#
# This is not done with wagtail's MigrateStreamData because it aborts on revisions whose
# body is not StreamField JSON, and some old revisions store raw HTML as their body.

MODEL_NAMES = ['PlanRootPage', 'StaticPage', 'CategoryPage']
CHART_BLOCK_TYPES = {'bar_chart', 'line_chart', 'area_chart', 'pie_chart'}


def convert_help_texts(stream: Any) -> bool:
    """Convert help texts in a raw StreamField value in place; return whether anything changed."""
    if not isinstance(stream, list):
        return False
    changed = False
    for block in stream:
        if not isinstance(block, dict) or block.get('type') != 'dashboard_row':
            continue
        for child in block.get('value') or []:
            if not isinstance(child, dict) or child.get('type') not in CHART_BLOCK_TYPES:
                continue
            value = child.get('value')
            if not isinstance(value, dict):
                continue
            help_text = value.get('help_text')
            if not isinstance(help_text, str) or not help_text.strip():
                continue
            value['help_text'] = f'<p>{escape(help_text)}</p>'
            changed = True
    return changed


def migrate_pages(apps, model_name: str) -> None:
    model = apps.get_model('pages', model_name)
    stream_block = model._meta.get_field('body').stream_block
    pages = model.objects.annotate(raw_body=Cast(F('body'), JSONField()))
    for page in pages.iterator():
        raw_body = page.raw_body
        if not convert_help_texts(raw_body):
            continue
        page.body = StreamValue(stream_block, raw_body, is_lazy=True)
        page.save(update_fields=['body'])


def migrate_revisions(apps, model_name: str) -> None:
    ContentType = apps.get_model('contenttypes', 'ContentType')
    Revision = apps.get_model('wagtailcore', 'Revision')
    content_type = ContentType.objects.filter(app_label='pages', model=model_name.lower()).first()
    if content_type is None:
        return
    revisions = Revision.objects.filter(content_type=content_type, content__has_key='body')
    for revision in revisions.iterator():
        body = revision.content['body']
        try:
            raw_body = json.loads(body) if isinstance(body, str) else body
        except json.JSONDecodeError:
            logger.warning('Skipping revision {} of page {}: body is not StreamField JSON', revision.pk, revision.object_id)
            continue
        if not convert_help_texts(raw_body):
            continue
        revision.content['body'] = json.dumps(raw_body)
        revision.save(update_fields=['content'])


def forwards(apps, schema_editor):
    for model_name in MODEL_NAMES:
        migrate_pages(apps, model_name)
        migrate_revisions(apps, model_name)


class Migration(migrations.Migration):
    dependencies = [
        ('pages', '0080_dashboard_chart_help_text_rich_text'),
        ('wagtailcore', '0001_initial'),
        ('contenttypes', '0002_remove_content_type_name'),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
