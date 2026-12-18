from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone

from notifications.models import InboxNotification

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.db.models import Model

    from actions.models import Plan
    from users.models import User


def inbox_enabled() -> bool:
    return settings.ENABLE_ACTION_MODERATION_UI


# Receipts of the recipient's own action: kept in the inbox, but not counted as new
ARRIVE_READ = frozenset({InboxNotification.Type.ACTION_SUBMISSION_RECEIVED})


def notify(
    recipients: Iterable[User],
    type: InboxNotification.Type,
    obj: Model | Sequence[Model],
    *,
    plan: Plan | None = None,
    actor: User | None = None,
    comment: str = '',
    submitter: User | None = None,
    step_name: str = '',
) -> list[InboxNotification]:
    objects = list(obj) if isinstance(obj, Sequence) else [obj]
    first = objects[0]
    items = [{'id': o.pk, 'title': str(o)[:1000]} for o in objects] if len(objects) > 1 else []
    content_type = ContentType.objects.get_for_model(first)
    read_at = timezone.now() if type in ARRIVE_READ else None
    unique_recipients = {user.pk: user for user in recipients if actor is None or user.pk != actor.pk}
    return InboxNotification.objects.bulk_create(
        InboxNotification(
            recipient=user,
            plan=plan,
            type=type,
            content_type=content_type,
            object_id='' if items else str(first.pk),
            object_title=str(first)[:1000],
            items=items,
            actor=actor,
            comment=comment,
            submitter=submitter,
            step_name=step_name[:255],
            read_at=read_at,
        )
        for user in unique_recipients.values()
    )
