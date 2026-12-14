from __future__ import annotations

import logging
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, ClassVar, cast

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.mail import EmailMessage
from django.template.loader import render_to_string
from django.utils.translation import override
from wagtail.admin.mail import (
    EmailNotificationMixin,
    GroupApprovalTaskStateSubmissionEmailNotifier,
    Notifier,
    WorkflowStateApprovalEmailNotifier,
    WorkflowStateRejectionEmailNotifier,
)
from wagtail.models import TaskState, WorkflowState
from wagtail.users.models import UserProfile

from aplans.email_sender import EmailSender

from notifications.dispatch import dispatch
from notifications.email_links import RecipientLinkFinder
from notifications.inbox import inbox_enabled
from notifications.models import InboxNotification

from .models import Action
from .moderation_recipients import get_step_reviewers

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

    from actions.models import Plan
    from users.models import User

logger = logging.getLogger(__name__)

# While set, the per-action submission notifiers stay silent, as the batch is notified as a whole
_submitting_in_batch: ContextVar[bool] = ContextVar('submitting_in_batch', default=False)


@contextmanager
def submitting_in_batch() -> Iterator[None]:
    token = _submitting_in_batch.set(True)
    try:
        yield
    finally:
        _submitting_in_batch.reset(token)


def valid_email_recipients(users: Iterable[User | None], profile_switch: str, *, follow_switch: bool = True) -> set[User]:
    """Filter like Wagtail's `get_valid_recipients()`, by the given switch unless told otherwise."""
    return {
        user
        for user in users
        if user
        and user.is_active
        and user.email
        and (not follow_switch or getattr(UserProfile.get_for_user(user), f'{profile_switch}_notifications'))
    }


def _comment(workflow_state: WorkflowState) -> str:
    task_state = workflow_state.current_task_state
    if task_state is None:
        return ''
    return task_state.specific.get_comment() or ''


class DispatchingNotifierMixin(EmailNotificationMixin):
    """Send an action's moderation notification by email, in the inbox, or both, through the dispatch."""

    kind: ClassVar[InboxNotification.Type]
    # The switch on Wagtail's `UserProfile` that also governs this email
    profile_switch: ClassVar[str]

    def filter_email_recipients(self, users: Iterable[User | None], *, follow_switch: bool = True) -> set[User]:
        return valid_email_recipients(users, self.profile_switch, follow_switch=follow_switch)

    def get_valid_recipients(self, instance, **kwargs):
        return self.filter_email_recipients(self.get_recipient_users(instance, **kwargs))

    def dispatch_for_action(
        self, instance, action: Action, recipients: Iterable[User], actor: User | None, comment: str, **kwargs: Any
    ) -> bool:
        sent = True

        def send_email(users: Sequence[User]) -> None:
            nonlocal sent
            # With the inbox, the dispatch has applied the settings table, which replaces Wagtail's switch
            valid = self.filter_email_recipients(users, follow_switch=not inbox_enabled())
            if not valid:
                return
            template_set = self.get_template_set(instance, **kwargs)
            context = self.get_context(instance, **kwargs)  # type: ignore[attr-defined]
            sent = self.send_notifications(template_set, context, valid, **kwargs)  # type: ignore[attr-defined]

        workflow_state = instance if isinstance(instance, WorkflowState) else instance.workflow_state
        task_state = instance if isinstance(instance, TaskState) else workflow_state.current_task_state
        dispatch(
            self.kind,
            recipients,
            send_email=send_email,
            obj=action,
            plan=action.plan,
            actor=actor,
            comment=comment,
            submitter=cast('User | None', workflow_state.requested_by),
            step_name=task_state.task.name if task_state is not None else '',
        )
        return sent


class BaseActionModeratorApprovalTaskStateEmailNotifier(DispatchingNotifierMixin, Notifier):
    """A base notifier to send updates on an action's moderation steps to the step's reviewers."""

    notification: str
    # Cancellation uses the switch for submissions, as Wagtail has none for it
    profile_switch = 'submitted'

    def __init__(self):
        # Allow TaskState to send notifications
        super().__init__((TaskState,))

    def get_context(self, task_state, **kwargs):
        context = super().get_context(task_state, **kwargs)
        content_object = task_state.workflow_state.content_object
        context['object'] = content_object
        context['plan'] = getattr(content_object, 'plan', None)
        context['task'] = task_state.task.specific
        # Without a user, the finder skips the permission check; the recipients are not logged in
        context['admin_url_finder'] = RecipientLinkFinder(context)
        context['model_name'] = content_object._meta.verbose_name
        if settings.ENABLE_ACTION_MODERATION_UI:
            context['submitter'] = task_state.revision.user if task_state.revision else task_state.workflow_state.requested_by
        return context

    def can_handle(self, instance, **kwargs):
        if _submitting_in_batch.get():
            return False
        return super().can_handle(instance, **kwargs) and isinstance(instance.workflow_state.content_object, Action)

    def __call__(self, instance=None, **kwargs):
        if not self.can_handle(instance, **kwargs):
            return False
        action = instance.workflow_state.content_object
        recipients = self.get_recipient_users(instance, **kwargs)
        return self.dispatch_for_action(instance, action, recipients, kwargs.get('user'), '', **kwargs)

    def get_recipient_users(self, task_state, **kwargs):
        return get_step_reviewers(task_state, exclude=kwargs.get('user'))

    def send_emails(self, template_set, context, recipients, **kwargs):
        """Overridden just to modify the From: and Reply-To: headers."""
        plan = context.get('plan', None)
        email_sender = EmailSender(plan=plan)
        subject = render_to_string(
            template_set['subject'],
            context,
        ).strip()

        for recipient in recipients:
            # update context with this recipient
            context['user'] = recipient

            # Translate text to the recipient language settings
            with override(
                recipient.wagtail_userprofile.get_preferred_language(),
            ):
                # Get email subject and content
                email_subject = render_to_string(
                    template_set['subject'],
                    context,
                ).strip()
                email_content = render_to_string(
                    template_set['text'],
                    context,
                ).strip()

            message = EmailMessage(
                subject=email_subject,
                body=email_content,
                to=[recipient.email],
            )
            email_sender.queue(message)
        try:
            num_sent = email_sender.send_all()
        except Exception:
            logger.exception(
                f'Failed to send notification emails with subject [{subject}].',
            )
            num_sent = 0
        return num_sent == len(recipients)


class ActionModeratorApprovalTaskStateSubmissionEmailNotifier(BaseActionModeratorApprovalTaskStateEmailNotifier):
    """A notifier to send updates for ActionModeratorApprovalTask submission events."""

    notification = 'submitted'
    # Our templates extend Wagtail's to name the submitter
    template_directory = 'actions/notifications/'
    kind = InboxNotification.Type.ACTION_SUBMITTED


class ActionSubmissionReceivedEmailNotifier(BaseActionModeratorApprovalTaskStateEmailNotifier):
    """Confirm to the person who submitted an action for moderation that it was received."""

    # Follows the user's preference for submission notifications
    notification = 'submitted'
    kind = InboxNotification.Type.ACTION_SUBMISSION_RECEIVED

    def get_template_set(self, instance, **kwargs):
        base = 'actions/notifications/task_state_submission_received'
        return {'subject': f'{base}_subject.txt', 'text': f'{base}.txt', 'html': f'{base}.txt'}

    def __call__(self, instance=None, **kwargs):
        if not self.can_handle(instance, **kwargs):
            return False
        action = instance.workflow_state.content_object
        recipients = self.get_recipient_users(instance, **kwargs)
        # The submitter is the recipient here, so they are not left out as the person who acted
        return self.dispatch_for_action(instance, action, recipients, None, '', **kwargs)

    def get_recipient_users(self, task_state, **kwargs):
        user = kwargs.get('user')
        workflow_state = task_state.workflow_state
        if not settings.ENABLE_ACTION_MODERATION_UI or user is None or not isinstance(workflow_state.content_object, Action):
            return set()
        # Judged from this moderation's own history, as the workflow's steps may have changed since it started
        previous = TaskState.objects.filter(workflow_state=workflow_state).exclude(pk=task_state.pk).order_by('-pk').first()
        # A submission or a resubmission, not an approval that moved the action to the next step
        if previous is not None and previous.status != TaskState.STATUS_REJECTED:
            return set()
        return {user}


class ActionModeratorCancelTaskStateSubmissionEmailNotifier(BaseActionModeratorApprovalTaskStateEmailNotifier):
    """A notifier to send updates for ActionModeratorApprovalTask submission events."""

    notification = 'cancelled'
    kind = InboxNotification.Type.ACTION_WITHDRAWN


class WorkflowStateApprovalWithCommentEmailNotifier(DispatchingNotifierMixin, WorkflowStateApprovalEmailNotifier):
    """A notifier to send email updates for WorkflowState approval events."""

    notification = 'approved'
    kind = InboxNotification.Type.ACTION_APPROVED
    # Approval with a comment uses the switch for approvals
    profile_switch = 'approved'

    def __call__(self, instance, user, **kwargs):

        if not self.can_handle(instance, **kwargs):
            return False

        action = instance.content_object
        if isinstance(action, Action):
            comment = _comment(instance)
            self.notification = 'approved_comment' if comment else 'approved'
            recipients = self.get_recipient_users(instance, **kwargs)
            return self.dispatch_for_action(instance, action, recipients, user, comment, **kwargs)

        recipients = self.get_valid_recipients(instance, **kwargs)

        if not recipients:
            return True

        context = self.get_context(instance, **kwargs)
        comment = context.get('comment', None)
        self.notification = 'approved_comment' if comment else 'approved'
        template_set = self.get_template_set(instance, **kwargs)

        return self.send_notifications(template_set, context, recipients, **kwargs)

    # Override to add the comment to the context, can be removed if wagtail adds this
    def get_context(self, workflow_state, **kwargs):
        context = super().get_context(workflow_state, **kwargs)
        task_state = workflow_state.current_task_state.specific
        if task_state:
            context['comment'] = task_state.get_comment()
        context['admin_url_finder'] = RecipientLinkFinder(context)
        return context


class WorkflowStateRejectionDispatchingEmailNotifier(DispatchingNotifierMixin, WorkflowStateRejectionEmailNotifier):
    """Wagtail's email on changes requested, which for actions also reaches the inbox."""

    notification = 'rejected'
    kind = InboxNotification.Type.ACTION_CHANGES_REQUESTED
    profile_switch = 'rejected'

    def get_context(self, workflow_state, **kwargs):
        context = super().get_context(workflow_state, **kwargs)
        context['admin_url_finder'] = RecipientLinkFinder(context)
        return context

    def __call__(self, instance=None, **kwargs):
        if not self.can_handle(instance, **kwargs):
            return False
        action = instance.content_object
        if not isinstance(action, Action):
            return super().__call__(instance, **kwargs)
        recipients = self.get_recipient_users(instance, **kwargs)
        return self.dispatch_for_action(instance, action, recipients, kwargs.get('user'), _comment(instance), **kwargs)


class NonActionGroupApprovalTaskStateSubmissionEmailNotifier(GroupApprovalTaskStateSubmissionEmailNotifier):
    """Wagtail's group step email, for everything but actions, whose reviewers get our own email."""

    def can_handle(self, instance, **kwargs):
        return super().can_handle(instance, **kwargs) and not isinstance(instance.workflow_state.content_object, Action)


def _send_batch_emails(template: str, users: Sequence[User], context: dict[str, Any], plan: Plan) -> None:
    # With the inbox, the dispatch has applied the settings table, which replaces Wagtail's switch
    recipients = valid_email_recipients(users, 'submitted', follow_switch=not inbox_enabled())
    email_sender = EmailSender(plan=plan)
    for recipient in recipients:
        recipient_context = {**context, 'user': recipient}
        recipient_context['admin_url_finder'] = RecipientLinkFinder(recipient_context)
        with override(recipient.wagtail_userprofile.get_preferred_language()):
            subject = render_to_string(f'{template}_subject.txt', recipient_context).strip()
            body = render_to_string(f'{template}.txt', recipient_context).strip()
        email_sender.queue(EmailMessage(subject=subject, body=body, to=[recipient.email]))
    try:
        email_sender.send_all()
    except Exception:
        logger.exception('Failed to send notification emails for a batch of submitted actions.')


def _batch_email_sender(template: str, context: dict[str, Any], plan: Plan) -> Callable[[Sequence[User]], None]:
    def send(users: Sequence[User]) -> None:
        _send_batch_emails(template, users, context, plan)

    return send


def notify_batch_submission(plan: Plan, actions: Sequence[Action], user: User) -> None:
    """Notify each reviewer once about the actions of a batch they review, and confirm the batch to the sender."""
    content_type = ContentType.objects.get_for_model(Action)
    workflow_states = WorkflowState.objects.filter(
        status=WorkflowState.STATUS_IN_PROGRESS,
        base_content_type=content_type,
        object_id__in=[str(action.pk) for action in actions],
    ).select_related('current_task_state__task')
    by_pk = {action.pk: action for action in actions}
    # Per step, the actions that each reviewer reviews there
    reviewed: dict[int, dict[int, list[Action]]] = defaultdict(lambda: defaultdict(list))
    reviewers: dict[int, User] = {}
    steps: dict[int, str] = {}
    for workflow_state in workflow_states:
        task_state = workflow_state.current_task_state
        if task_state is None:
            continue
        steps[task_state.task.pk] = task_state.task.name
        action = by_pk[int(workflow_state.object_id)]
        for reviewer in get_step_reviewers(task_state, exclude=user):
            reviewers[reviewer.pk] = reviewer
            reviewed[task_state.task.pk][reviewer.pk].append(action)

    for task_id, per_reviewer in reviewed.items():
        # Reviewers of the same actions share one notification
        groups: dict[tuple[int, ...], list[User]] = defaultdict(list)
        for reviewer_pk, reviewer_actions in per_reviewer.items():
            groups[tuple(action.pk for action in reviewer_actions)].append(reviewers[reviewer_pk])
        for action_pks, users in groups.items():
            group_actions = [by_pk[pk] for pk in action_pks]
            context = {'actions': group_actions, 'plan': plan, 'submitter': user, 'step_name': steps[task_id]}
            dispatch(
                InboxNotification.Type.ACTION_SUBMITTED,
                users,
                send_email=_batch_email_sender('actions/notifications/batch_submitted', context, plan),
                obj=group_actions,
                plan=plan,
                actor=user,
                submitter=user,
                step_name=steps[task_id],
            )

    step_name = next(iter(steps.values())) if len(steps) == 1 else ''
    context = {'actions': list(actions), 'plan': plan, 'step_name': step_name}
    dispatch(
        InboxNotification.Type.ACTION_SUBMISSION_RECEIVED,
        [user],
        send_email=_batch_email_sender('actions/notifications/batch_submission_received', context, plan),
        obj=list(actions),
        plan=plan,
        submitter=user,
        step_name=step_name,
    )
