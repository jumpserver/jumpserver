"""Reliable webhook delivery.

Each matched event becomes a ``WebhookDelivery`` row committed with the
business transaction. A Celery task claims the row under a lock, sends one
attempt and records the outcome. Failed attempts are retried with backoff until
the attempt limit or the delivery deadline, and a periodic task re-dispatches
rows whose task was lost. Receivers therefore get each event at least once.
"""
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone
from django.utils.translation import gettext

from common.utils import get_logger
from .client import WebhookRequestError, send_request
from .const import (
    ALL_EVENTS, AUTO_DISABLE_FAILURES, CLAIM_LEASE, DELIVERY_TTL, MAX_ATTEMPTS, RETRY_DELAYS,
    AttemptResult, DeliveryStatus,
)
from .events import EventEnvelope, redact_envelope
from .formats import check_response, prepare_request
from .security import WebhookValidationError

if TYPE_CHECKING:
    from notifications.models import Webhook, WebhookDelivery

logger = get_logger(__name__)

# Longer retry delays are left to the periodic recovery task. Long Celery
# countdowns can outlive the broker visibility timeout and run twice.
MAX_DISPATCH_COUNTDOWN = 300


@dataclass(frozen=True)
class Claim:
    attempt_id: UUID
    delivery_id: UUID
    webhook_id: UUID
    payload: dict


def enqueue_delivery(webhook: 'Webhook', envelope: EventEnvelope) -> 'WebhookDelivery | None':
    """Create a pending delivery and dispatch it after the current transaction commits."""
    if not settings.XPACK_LICENSE_IS_VALID:
        return None
    from notifications.models import WebhookDelivery

    now = timezone.now()
    try:
        with transaction.atomic():
            delivery = WebhookDelivery.objects.create(
                webhook=webhook, org_id=(envelope.get('org') or {}).get('id') or '',
                event_id=envelope['id'], event_type=envelope['type'],
                payload=redact_envelope(envelope, webhook.include_details),
                available_at=now, expires_at=now + timedelta(seconds=DELIVERY_TTL),
            )
    except IntegrityError:
        # The same event was already queued for this webhook.
        return None
    transaction.on_commit(lambda: dispatch_delivery(delivery.id))
    return delivery


def matching_webhooks(event_type: str) -> list['Webhook']:
    """Active webhooks subscribed to an event. Webhooks are global and receive
    matching events from every organization as well as system events."""
    from notifications.models import Webhook

    # There are few webhooks. Event lists are filtered here because JSON
    # containment lookups are not available on every supported database.
    webhooks = Webhook.objects.filter(is_active=True)
    return [
        webhook for webhook in webhooks
        if ALL_EVENTS in (webhook.events or []) or event_type in (webhook.events or [])
    ]


def dispatch_delivery(delivery_id: UUID | str, countdown: int = 0) -> bool:
    if not settings.XPACK_LICENSE_IS_VALID:
        return False
    from notifications.tasks import deliver_webhook

    try:
        deliver_webhook.apply_async(args=(str(delivery_id),), countdown=countdown)
    except Exception:
        # The periodic recovery task picks the delivery up later.
        logger.error('Unable to dispatch webhook delivery %s.', delivery_id)
        return False
    return True


def _record_success(webhook_id: UUID, now) -> None:
    from notifications.models import Webhook

    Webhook.objects.filter(id=webhook_id).update(consecutive_failures=0, date_last_delivered=now)


def _record_failure(webhook_id: UUID) -> None:
    from notifications.models import Webhook

    Webhook.objects.filter(id=webhook_id).update(consecutive_failures=F('consecutive_failures') + 1)
    reason = gettext('Disabled after %(count)s consecutive failed deliveries.') % {
        'count': AUTO_DISABLE_FAILURES,
    }
    disabled = Webhook.objects.filter(
        id=webhook_id, is_active=True, consecutive_failures__gte=AUTO_DISABLE_FAILURES,
    ).update(is_active=False, disabled_reason=reason[:256])
    if disabled:
        transaction.on_commit(lambda: _notify_disabled(webhook_id))


def _notify_disabled(webhook_id: UUID) -> None:
    from notifications.models import Webhook
    from notifications.notifications import WebhookDisabledMessage

    webhook = Webhook.objects.filter(id=webhook_id).first()
    if not webhook:
        return
    try:
        WebhookDisabledMessage(webhook).publish_async()
    except Exception:
        logger.error('Unable to notify administrators that webhook %s was disabled.', webhook_id)


def _finish(delivery: 'WebhookDelivery', status: str, reason: str = '') -> None:
    now = timezone.now()
    delivery.status = status
    delivery.date_finished = now
    update_fields = ['status', 'date_finished']
    if reason:
        delivery.last_reason = reason[:256]
        update_fields.append('last_reason')
    delivery.save(update_fields=update_fields)
    delivery.attempts.filter(result=AttemptResult.PENDING).update(
        result=AttemptResult.FAILED, reason=(reason or 'Delivery finished.')[:256],
    )
    if status == DeliveryStatus.SUCCESS:
        _record_success(delivery.webhook_id, now)
    # Losing the license during retries is not a failure of the receiver.
    elif delivery.attempt_count and settings.XPACK_LICENSE_IS_VALID:
        _record_failure(delivery.webhook_id)


def claim_delivery(delivery_id: UUID | str) -> Claim | None:
    from notifications.models import Webhook, WebhookAttempt, WebhookDelivery

    now = timezone.now()
    with transaction.atomic():
        delivery = WebhookDelivery.objects.select_for_update().filter(
            id=delivery_id, status=DeliveryStatus.PENDING,
        ).first()
        if not delivery:
            return None
        if delivery.expires_at <= now:
            _finish(delivery, DeliveryStatus.FAILED, 'Delivery deadline reached.')
            return None
        if delivery.available_at > now:
            return None
        if not settings.XPACK_LICENSE_IS_VALID:
            _finish(delivery, DeliveryStatus.FAILED, 'A valid license is required.')
            return None
        webhook = Webhook.objects.filter(id=delivery.webhook_id).first()
        if not webhook or not webhook.is_active:
            _finish(delivery, DeliveryStatus.FAILED, 'Webhook is disabled.')
            return None
        previous = delivery.attempts.order_by('-number').first()
        if previous and previous.result == AttemptResult.PENDING:
            previous.result = AttemptResult.FAILED
            previous.reason = 'Webhook worker interrupted.'
            previous.save(update_fields=['result', 'reason'])
        if delivery.attempt_count >= MAX_ATTEMPTS:
            _finish(delivery, DeliveryStatus.FAILED, 'Retry limit reached.')
            return None
        attempt = WebhookAttempt.objects.create(
            delivery=delivery,
            number=(previous.number if previous else 0) + 1,
        )
        delivery.attempt_count += 1
        delivery.available_at = min(delivery.expires_at, now + timedelta(seconds=CLAIM_LEASE))
        delivery.save(update_fields=['attempt_count', 'available_at'])
        return Claim(
            attempt_id=attempt.id, delivery_id=delivery.id,
            webhook_id=webhook.id, payload=delivery.payload,
        )


def complete_attempt(
        attempt_id: UUID, *, success: bool, status_code: int | None = None, reason: str = '',
        duration: int | None = None, retryable: bool = True,
) -> None:
    from notifications.models import WebhookAttempt, WebhookDelivery

    now = timezone.now()
    with transaction.atomic():
        attempt = WebhookAttempt.objects.filter(id=attempt_id).first()
        if not attempt:
            return
        delivery = WebhookDelivery.objects.select_for_update().get(id=attempt.delivery_id)
        attempt.refresh_from_db()
        if attempt.result != AttemptResult.PENDING or delivery.status != DeliveryStatus.PENDING:
            return
        reason = '' if success else (reason or 'Webhook request failed.')[:256]
        attempt.result = AttemptResult.SUCCESS if success else AttemptResult.FAILED
        attempt.status_code = status_code
        attempt.reason = reason
        attempt.duration = duration
        attempt.save(update_fields=['result', 'status_code', 'reason', 'duration'])
        delivery.last_status_code = status_code
        delivery.last_reason = reason
        delivery.save(update_fields=['last_status_code', 'last_reason'])
        if success:
            _finish(delivery, DeliveryStatus.SUCCESS)
            return
        if not retryable or delivery.attempt_count >= MAX_ATTEMPTS:
            _finish(delivery, DeliveryStatus.FAILED, reason)
            return
        delay = RETRY_DELAYS[min(delivery.attempt_count, len(RETRY_DELAYS)) - 1]
        available_at = now + timedelta(seconds=delay)
        if available_at >= delivery.expires_at:
            _finish(delivery, DeliveryStatus.FAILED, reason)
            return
        delivery.available_at = available_at
        delivery.save(update_fields=['available_at'])
        if delay <= MAX_DISPATCH_COUNTDOWN:
            transaction.on_commit(lambda: dispatch_delivery(delivery.id, countdown=delay))


def _is_retryable_status(status: int) -> bool:
    # A 2xx reaching this check means a bot returned an error code in the body,
    # which is usually rate limiting. Other 4xx responses will not improve.
    return status in (408, 425, 429) or status >= 500 or 200 <= status < 300


def deliver(delivery_id: UUID | str) -> None:
    from notifications.models import Webhook

    claim = claim_delivery(delivery_id)
    if not claim:
        return
    webhook = Webhook.objects.get(id=claim.webhook_id)
    try:
        request = prepare_request(webhook, claim.payload, delivery_id=str(claim.delivery_id))
        response = send_request(request.method, request.url, request.headers, request.content)
    except WebhookValidationError as exc:
        complete_attempt(claim.attempt_id, success=False, reason=str(exc), retryable=False)
    except WebhookRequestError as exc:
        complete_attempt(claim.attempt_id, success=False, reason=exc.reason, retryable=exc.retryable)
    except ValueError as exc:
        complete_attempt(claim.attempt_id, success=False, reason=str(exc), retryable=False)
    except Exception:
        logger.exception('Webhook delivery %s failed unexpectedly.', delivery_id)
        complete_attempt(claim.attempt_id, success=False, reason='Webhook request failed.')
    else:
        success, reason = check_response(webhook.format, response)
        complete_attempt(
            claim.attempt_id, success=success, status_code=response.status, reason=reason,
            duration=response.duration_ms, retryable=_is_retryable_status(response.status),
        )


def redeliver(delivery: 'WebhookDelivery') -> None:
    """Start a new delivery round for a finished delivery."""
    if not settings.XPACK_LICENSE_IS_VALID:
        return
    from notifications.models import WebhookDelivery

    now = timezone.now()
    with transaction.atomic():
        locked = WebhookDelivery.objects.select_for_update().get(id=delivery.id)
        if locked.status == DeliveryStatus.PENDING:
            return
        locked.status = DeliveryStatus.PENDING
        locked.attempt_count = 0
        locked.available_at = now
        locked.expires_at = now + timedelta(seconds=DELIVERY_TTL)
        locked.date_finished = None
        locked.last_reason = ''
        locked.last_status_code = None
        locked.save(update_fields=[
            'status', 'attempt_count', 'available_at', 'expires_at',
            'date_finished', 'last_reason', 'last_status_code',
        ])
        transaction.on_commit(lambda: dispatch_delivery(locked.id))


def send_test(webhook: 'Webhook', envelope: EventEnvelope) -> dict[str, object]:
    """Send one request synchronously without recording a delivery."""
    if not settings.XPACK_LICENSE_IS_VALID:
        return {'success': False, 'status_code': None, 'reason': 'A valid license is required.'}
    payload = redact_envelope(envelope, webhook.include_details)
    try:
        request = prepare_request(webhook, payload)
        response = send_request(request.method, request.url, request.headers, request.content)
    except WebhookValidationError as exc:
        return {'success': False, 'status_code': None, 'reason': str(exc)}
    except WebhookRequestError as exc:
        return {'success': False, 'status_code': None, 'reason': exc.reason}
    except ValueError as exc:
        return {'success': False, 'status_code': None, 'reason': str(exc)}
    success, reason = check_response(webhook.format, response)
    return {'success': success, 'status_code': response.status, 'reason': reason}
