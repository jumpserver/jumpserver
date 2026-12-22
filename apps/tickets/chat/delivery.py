from datetime import datetime
from typing import Any
from uuid import uuid5

from celery import shared_task
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _
from requests.exceptions import ConnectTimeout
from rest_framework.exceptions import APIException

from common.utils import get_logger
from orgs.utils import tmp_to_org, tmp_to_root_org
from tickets.models import ApprovalTask, TicketChatCard, WorkflowInstance
from tickets.notifications import TicketAppliedToAssigneeMessage
from tickets.plugins import get_ticket_plugin
from tickets.workflow.const import TaskState
from tickets.workflow.engine import WorkflowEngine
from users.models import User
from users.utils import activate_user_language
from . import cards, channels
from .protocol import Click, same

logger = get_logger(__name__)
_DATETIME_FIELDS = {'apply_date_start', 'apply_date_expired', 'apply_login_datetime', 'session_date_start'}


def unique_recipient(channel: str, recipient: str, user_id: object) -> bool:
    users = User.objects.filter(**{channel + '_id': recipient}).values_list('id', flat=True)[:2]
    return list(users) == [user_id]


def _card_datetime(value: object) -> str:
    try:
        stamp = value if isinstance(value, datetime) else parse_datetime(str(value))
        if stamp is not None:
            if timezone.is_aware(stamp):
                stamp = timezone.localtime(stamp)
            return stamp.strftime('%Y-%m-%d %H:%M')
    except (ValueError, OverflowError):
        # A malformed historical timestamp must not block the approval notification.
        pass
    return str(value)


def _card_items(notice: TicketAppliedToAssigneeMessage) -> list[dict]:
    return [
        {**row, 'value': _card_datetime(row['value'])} if row.get('name') in _DATETIME_FIELDS else row
        for row in notice.spec_items
    ]


def card_content(task: ApprovalTask) -> tuple[str, str, str]:
    ticket = task.node_instance.instance.ticket
    notice = TicketAppliedToAssigneeMessage(task.assignee, ticket, task_id=task.pk)
    heading = f'{ticket.get_type_display()} · {ticket.serial_num}'
    fields = [('', ticket.title), (_('Applicant'), str(ticket.applicant)), (_('Organization'), ticket.org_name),
              (_('Date created'), _card_datetime(ticket.date_created))]
    items = _card_items(notice)
    if ticket.comment and not any(row['value'] == ticket.comment for row in items):
        fields.append((_('Application reason'), ticket.comment))
    if items:
        fields.append(('', ''))
    fields.extend((str(row['title']), str(row['value'])) for row in items)
    return cards.preview_text(heading, 150), cards.field_summary(fields, 2900), notice.get_ticket_detail_url()


class RetryDelivery(Exception):
    pass


@shared_task(bind=True, max_retries=3)
def retry_delivery(self: Any, task_id: str, channel: str, users: list, signature: str) -> None:
    if not signature or signature != channels.fingerprint(channel):
        return
    try:
        if not deliver(task_id, channel, users):
            raise RetryDelivery
    except RetryDelivery:
        raise self.retry(countdown=10 * (self.request.retries + 1))


def deliver(task_id: str, channel: str, recipient_ids: list) -> bool:
    if channels.status(channel) not in ('connected', 'reconnecting'):
        return False
    with tmp_to_root_org():
        task = ApprovalTask.objects.select_related('node_instance__instance__ticket', 'assignee').filter(
            pk=task_id, assignee_id__in=recipient_ids).first()
        if not task:
            return False
        if task.state != TaskState.pending:
            return True  # An obsolete pending notification has already been handled.
        ticket = task.node_instance.instance.ticket
        actor = task.assignee
        recipient = getattr(actor, channel + '_id')
        if not actor.is_valid or not recipient or not unique_recipient(channel, recipient, actor.pk):
            return False
        if not get_ticket_plugin(ticket.type).allow_direct_approval(ticket):
            return False
        with tmp_to_org(ticket.org_id), activate_user_language(actor):
            with transaction.atomic():
                card, _created = TicketChatCard.objects.select_for_update().get_or_create(task=task, channel=channel, defaults={
                    'id': uuid5(task.pk, channel), 'recipient': recipient, 'application': channels.application(channel)})
                if card.recipient != recipient or card.application != channels.application(channel):
                    return False
                if card.message_id:
                    return True
                if channel == 'wecom':
                    # The ASGI worker holding the bot connection drains this durable queue.
                    return True
                try:
                    result = cards.publish(card, *card_content(task), TaskState.pending, update=False)
                except Exception as exc:
                    # A lost response is ambiguous. Only retry with the same provider idempotency key.
                    if channel in ('feishu', 'lark', 'dingtalk') or isinstance(exc, ConnectTimeout):
                        raise RetryDelivery from exc
                    raise
                TicketChatCard.objects.filter(pk=card.pk).update(updated_state=TaskState.pending, **result)
            # The web flow may have committed while the remote platform was sending the card.
            if not ApprovalTask.objects.filter(pk=task.pk, state=TaskState.pending).exists():
                sync_task_cards.delay(str(task.pk))
            return True


def check_click(channel: str, click: Click) -> tuple[TicketChatCard, str]:
    card = TicketChatCard.objects.select_related('task__assignee').get(id=click.card, channel=channel)
    same(card.application, channels.application(channel))
    same(click.actor, card.recipient)
    if channel in ('feishu', 'lark', 'slack'):
        same(click.message_id, card.message_id)
    if channel == 'slack':
        same(click.conversation, card.conversation)
    action = click.action
    if channel == 'dingtalk':
        action, proof = action.split('.', 1)
        same(proof, cards.decision_proof(card, action))
    if (action not in ('approve', 'reject') or not card.task.assignee_id or not card.task.assignee.is_valid
            or card.updated_state in ('review_required', 'needs_review')):
        raise ValueError('Invalid ticket action')
    same(getattr(card.task.assignee, channel + '_id') or '', click.actor)
    if not unique_recipient(channel, click.actor, card.task.assignee_id):
        raise ValueError('Ambiguous recipient')
    return card, action


def record_click(channel: str, click: Click, signature: str) -> str:
    # One decision slot per immutable approval task and recipient. Commit before the socket ACK.
    with tmp_to_root_org(), transaction.atomic():
        same(signature, channels.fingerprint(channel))
        card, action = check_click(channel, click)
        if not card.message_id:
            if channel != 'wecom' or card.updated_state != 'sending':
                raise ValueError('Card has not been sent')
            # A valid bot click proves delivery even when the send acknowledgement was lost.
            bot_sent(str(card.pk), True)
        TicketChatCard.objects.filter(pk=card.pk, pending_click__isnull=True).update(pending_click={
            'actor': str(card.task.assignee_id), 'action': action, 'signature': signature,
        })
        return str(card.pk)


@shared_task
def process_click(card_id: str) -> None:
    with tmp_to_root_org(), transaction.atomic():
        card = TicketChatCard.objects.select_for_update().filter(pk=card_id).first()
        if not card or not card.pending_click:
            return
        click = card.pending_click
        apply_decision(card_id, click['actor'], click['action'], click['signature'])
        TicketChatCard.objects.filter(pk=card_id).update(pending_click=None)


def apply_decision(card_id: str, actor_id: str, action: str, credentials: str) -> None:
    with tmp_to_root_org():
        card = TicketChatCard.objects.select_related('task__assignee', 'task__node_instance__instance__ticket').get(pk=card_id)
        task = card.task
        actor = task.assignee
        ticket = task.node_instance.instance.ticket
        if (card.updated_state in ('review_required', 'needs_review') or not actor or not actor.is_valid or str(actor.pk) != actor_id
                or getattr(actor, card.channel + '_id') != card.recipient
                or not unique_recipient(card.channel, card.recipient, actor.pk)
                or not credentials or credentials != channels.fingerprint(card.channel)
                or card.application != channels.application(card.channel) or not channels.check_license()):
            return
        with tmp_to_org(ticket.org_id), activate_user_language(actor), transaction.atomic():
            # Resource edits and web decisions lock the same instance before checking eligibility.
            instance = WorkflowInstance.objects.select_for_update().get(pk=task.node_instance.instance_id)
            ticket = instance.ticket
            task.refresh_from_db()
            if task.state != TaskState.pending:
                transaction.on_commit(lambda: sync_task_cards.delay(str(task.pk)))
                return
            if not get_ticket_plugin(ticket.type).allow_direct_approval(ticket):
                transaction.on_commit(lambda: sync_task_cards.delay(str(task.pk), review_required=True))
                return
            engine = WorkflowEngine()
            try:
                if action == 'approve':
                    engine.approve(task, actor, expected_revision=0)
                elif action == 'reject':
                    engine.reject(task, actor)
            except (APIException, PermissionDenied):
                logger.info('Chat approval could not be applied to task %s', task.pk)
                transaction.on_commit(lambda: sync_task_cards.delay(str(task.pk), review_required=True))


@shared_task(bind=True, max_retries=3)
def sync_task_cards(self: Any, task_id: str, review_required: bool = False) -> None:
    failed = False
    with tmp_to_root_org():
        if review_required:
            TicketChatCard.objects.filter(task_id=task_id, task__state=TaskState.pending,
                                          updated_state=TaskState.pending).exclude(channel='wecom').update(
                updated_state='needs_review')
        ids = (TicketChatCard.objects.filter(task_id=task_id).exclude(channel='wecom')
               .exclude(message_id='').values_list('pk', flat=True))
        for card_id in ids:
            try:
                with transaction.atomic():
                    card = TicketChatCard.objects.select_for_update().get(pk=card_id)
                    task = card.task
                    state = task.state
                    if state == TaskState.pending:
                        ticket = task.node_instance.instance.ticket
                        if review_required or card.updated_state == 'needs_review' or not get_ticket_plugin(ticket.type).allow_direct_approval(ticket):
                            state = 'review_required'
                    if (state == TaskState.pending or card.updated_state == state or not task.assignee
                            or getattr(task.assignee, card.channel + '_id') != card.recipient
                            or not channels.fingerprint(card.channel) or card.application != channels.application(card.channel)):
                        continue
                    with tmp_to_org(task.node_instance.instance.org_id), activate_user_language(task.assignee):
                        cards.publish(card, *card_content(task), state, update=True)
                    TicketChatCard.objects.filter(pk=card.pk).update(updated_state=state)
            except Exception:
                logger.warning('Unable to update approval card %s', card_id)
                failed = True
    if failed:
        raise self.retry(countdown=10 * (self.request.retries + 1))


def recover(channel: str) -> None:
    # Called on connect and periodically, including after broker outages with the socket still open.
    with tmp_to_root_org():
        rows = TicketChatCard.objects.filter(channel=channel, application=channels.application(channel))
        for pk in rows.filter(pending_click__isnull=False).values_list('pk', flat=True)[:100]:
            process_click.delay(str(pk))
        if channel != 'wecom':
            stale = rows.exclude(message_id='').filter(
                Q(updated_state='needs_review') | (~Q(task__state=TaskState.pending) & ~Q(updated_state=F('task__state')))
            )
            for task_id in stale.values_list('task_id', flat=True)[:100]:
                sync_task_cards.delay(str(task_id))


def bot_template(card: TicketChatCard, *, clicked: bool = False) -> dict | None:
    task = card.task
    actor = task.assignee
    ticket = task.node_instance.instance.ticket
    if (not actor or not actor.is_valid or actor.wecom_id != card.recipient
            or not unique_recipient('wecom', card.recipient, actor.pk)
            or card.application != channels.application('wecom')):
        return None
    with tmp_to_org(ticket.org_id), activate_user_language(actor):
        state = task.state
        if state == TaskState.pending and (clicked or not get_ticket_plugin(ticket.type).allow_direct_approval(ticket)):
            state = 'review_required'
        notice = TicketAppliedToAssigneeMessage(actor, ticket, task_id=task.pk)
        return cards.wecom_card(card, ticket, _card_items(notice), notice.get_ticket_detail_url(), state)


def claim_bot_card() -> tuple[str, dict] | None:
    with tmp_to_root_org(), transaction.atomic():
        card = (TicketChatCard.objects.select_for_update().filter(
            channel='wecom', application=channels.application('wecom'), message_id='', updated_state='',
            task__state=TaskState.pending).first())
        if not card:
            return None
        template = bot_template(card)
        # WeCom has no idempotency key. Never duplicate an ambiguous in-flight send after failover.
        card.updated_state = 'sending' if template else 'skipped'
        card.save(update_fields=['updated_state'])
        if template:
            return str(card.pk), {'chatid': card.recipient, 'msgtype': 'template_card', 'template_card': template}
        return None


def bot_sent(card_id: str, accepted: bool) -> None:
    with tmp_to_root_org():
        # A click can confirm delivery before the send receipt arrives.
        sending = TicketChatCard.objects.filter(pk=card_id, message_id='', updated_state='sending')
        if accepted:
            sending.update(message_id=card_id, updated_state=TaskState.pending)
            return
        if not sending.update(updated_state='failed'):
            return
        card = TicketChatCard.objects.get(pk=card_id)
        # An explicit rejection (e.g. user has not yet contacted the bot) permits a link fallback.
        task = card.task
        if task.state == TaskState.pending and task.assignee and task.assignee.wecom_id == card.recipient:
            from notifications.backends import BACKEND
            ticket = task.node_instance.instance.ticket
            with tmp_to_org(ticket.org_id), activate_user_language(task.assignee):
                notice = TicketAppliedToAssigneeMessage(task.assignee, ticket, task_id=task.pk)
                BACKEND.WECOM.client().send_msg(User.objects.filter(pk=task.assignee_id), **notice.get_wecom_msg())


def bot_result(card_id: str) -> tuple[dict, str] | None:
    # The original request id can only update the bot card for a few seconds after a click.
    process_click.run(card_id)
    with tmp_to_root_org():
        card = TicketChatCard.objects.get(pk=card_id)
        template = bot_template(card, clicked=True)
        if not template:
            return None
        state = card.task.state if card.task.state != TaskState.pending else 'review_required'
        return {'response_type': 'update_template_card', 'userids': [card.recipient], 'template_card': template}, state


def bot_updated(card_id: str, state: str) -> None:
    TicketChatCard.objects.filter(
        pk=card_id, updated_state__in=(TaskState.pending, 'review_required'),
    ).update(updated_state=state)
