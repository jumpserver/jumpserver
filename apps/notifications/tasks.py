from collections.abc import Callable
from datetime import timedelta
from functools import wraps

from celery import shared_task
from django.conf import settings
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy as _

from common.const.crontab import CRONTAB_AT_AM_THREE
from common.utils import get_log_keep_day, get_logger
from ops.celery.decorator import register_as_period_task
from ops.celery.task_logging import TaskLog
from . import webhooks

logger = get_logger(__name__)
RECOVERY_BATCH_SIZE = 500
CLEAN_BATCH_SIZE = 3000


def _webhook_schedule(
    *, interval: int | None = None, crontab: str | None = None,
) -> Callable[[Callable[[], None]], Callable[[], None]]:
    # X-Pack installation is fixed at startup. The license can change while workers run.
    def decorate(task: Callable[[], None]) -> Callable[[], None]:
        @wraps(task)
        def run() -> None:
            if webhooks.is_enabled():
                task()

        if settings.XPACK_ENABLED:
            return register_as_period_task(interval=interval, crontab=crontab)(run)
        return run

    return decorate


# Celery accepts custom task attributes such as verbose_name; its stubs omit them.
@shared_task(  # pyright: ignore[reportCallIssue]
    soft_time_limit=20, time_limit=30,
    verbose_name=_('Deliver webhook'),
    description=_('Send one webhook event to its configured address and record the result.'),
)
def deliver_webhook(delivery_id: str) -> None:
    from notifications.webhooks.delivery import deliver
    deliver(delivery_id)


@shared_task(  # pyright: ignore[reportCallIssue]
    verbose_name=_('Recover webhook deliveries'),
    description=_('Fail expired webhook deliveries and resend deliveries whose retry time has come.'),
)
@_webhook_schedule(interval=60)
def recover_webhook_deliveries() -> None:
    from notifications.models import WebhookDelivery
    from notifications.webhooks.const import DeliveryStatus
    from notifications.webhooks.delivery import claim_delivery, dispatch_delivery

    with TaskLog(logger, gettext('Recover webhook deliveries')) as log:
        now = timezone.now()
        expired = list(WebhookDelivery.objects.filter(
            status=DeliveryStatus.PENDING, expires_at__lte=now,
        ).values_list('id', flat=True)[:RECOVERY_BATCH_SIZE])
        due = list(WebhookDelivery.objects.filter(
            status=DeliveryStatus.PENDING, available_at__lte=now, expires_at__gt=now,
        ).order_by('available_at').values_list('id', flat=True)[:RECOVERY_BATCH_SIZE])
        for delivery_id in expired:
            log.checked += 1
            # Claiming an expired delivery marks it failed.
            claim_delivery(delivery_id)
            log.processed += 1
            log.metric(gettext('Deliveries marked expired'), 1)
        for delivery_id in due:
            log.checked += 1
            if dispatch_delivery(delivery_id):
                log.processed += 1
                log.metric(gettext('Deliveries queued'), 1)
            else:
                log.fail(gettext('Unable to queue a delivery; it will be retried later.'))


@shared_task(  # pyright: ignore[reportCallIssue]
    verbose_name=_('Clean webhook delivery records'),
    description=_('Delete finished webhook deliveries older than the retention period.'),
)
@_webhook_schedule(crontab=CRONTAB_AT_AM_THREE)
def clean_webhook_deliveries_period() -> None:
    from notifications.models import WebhookDelivery
    from notifications.webhooks.const import DeliveryStatus

    days = get_log_keep_day('WEBHOOK_DELIVERY_KEEP_DAYS')
    expired_at = timezone.now() - timedelta(days=days)
    deleted = 0
    queryset = WebhookDelivery.objects.filter(
        status__in=(DeliveryStatus.SUCCESS, DeliveryStatus.FAILED),
        date_finished__lt=expired_at,
    )
    while ids := list(queryset.values_list('id', flat=True)[:CLEAN_BATCH_SIZE]):
        deleted += WebhookDelivery.objects.filter(id__in=ids).delete()[1].get(
            WebhookDelivery._meta.label, 0,
        )
    logger.info('Cleaned %s webhook deliveries older than %s days.', deleted, days)
