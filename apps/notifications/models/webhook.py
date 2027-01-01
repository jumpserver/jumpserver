import uuid
from typing import TYPE_CHECKING

from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from common.db import fields
from common.db.models import JMSBaseModel
from ..webhooks.const import AttemptResult, DeliveryStatus, WebhookFormat, WebhookMethod

__all__ = ('Webhook', 'WebhookDelivery', 'WebhookAttempt')


class Webhook(JMSBaseModel):
    """A system-wide webhook. System administrators configure it in settings."""
    if TYPE_CHECKING:
        deliveries: models.Manager['WebhookDelivery']

    # Operate logs show these fields as masked fingerprints. Bot URLs carry tokens.
    _OPERATE_LOG_SECRET_FIELDS = ('url', 'headers', 'secret')

    name = models.CharField(max_length=128, unique=True, verbose_name=_('Name'))
    is_active = models.BooleanField(default=True, verbose_name=_('Active'))
    format = models.CharField(
        max_length=16, choices=WebhookFormat.choices, default=WebhookFormat.JUMPSERVER,
        verbose_name=_('Format'),
    )
    url = fields.EncryptTextField(max_length=2048, verbose_name=_('URL'))
    method = models.CharField(
        max_length=8, choices=WebhookMethod.choices, default=WebhookMethod.POST,
        verbose_name=_('Request method'),
    )
    headers = fields.EncryptJsonDictTextField(default=dict, blank=True, verbose_name=_('Request headers'))
    secret = fields.EncryptTextField(default='', blank=True, verbose_name=_('Signing secret'))
    events = models.JSONField(default=list, verbose_name=_('Events'))
    body_template = models.JSONField(default=dict, blank=True, verbose_name=_('Body template'))
    include_details = models.BooleanField(default=False, verbose_name=_('Include details'))
    consecutive_failures = models.PositiveIntegerField(default=0, verbose_name=_('Consecutive failures'))
    disabled_reason = models.CharField(max_length=256, blank=True, default='', verbose_name=_('Disabled reason'))
    date_last_delivered = models.DateTimeField(null=True, blank=True, verbose_name=_('Date last delivered'))

    class Meta:
        verbose_name = _('Webhook')
        ordering = ['name']

    def __str__(self):
        return self.name


class WebhookDelivery(JMSBaseModel):
    if TYPE_CHECKING:
        webhook_id: uuid.UUID
        attempts: models.Manager['WebhookAttempt']

    webhook = models.ForeignKey(
        Webhook, on_delete=models.CASCADE, related_name='deliveries', verbose_name=_('Webhook'),
    )
    event_id = models.UUIDField(verbose_name=_('Event ID'))
    event_type = models.CharField(max_length=64, db_index=True, verbose_name=_('Event'))
    # The organization of the event, empty for system events.
    org_id = models.CharField(max_length=36, blank=True, default='', db_index=True, verbose_name=_('Organization'))
    # The envelope after removing fields this webhook does not include.
    payload = models.JSONField(default=dict, verbose_name=_('Payload'))
    status = models.CharField(
        max_length=16, choices=DeliveryStatus.choices, default=DeliveryStatus.PENDING,
        verbose_name=_('Status'),
    )
    # Attempts in the current round. A manual redelivery starts a new round.
    attempt_count = models.PositiveSmallIntegerField(default=0, verbose_name=_('Attempts'))
    last_status_code = models.PositiveSmallIntegerField(null=True, blank=True, verbose_name=_('Status code'))
    last_reason = models.CharField(max_length=256, blank=True, default='', verbose_name=_('Reason'))
    available_at = models.DateTimeField(default=timezone.now, verbose_name=_('Next attempt'))
    expires_at = models.DateTimeField(verbose_name=_('Date expired'))
    date_finished = models.DateTimeField(null=True, blank=True, verbose_name=_('Date finished'))

    class Meta:
        verbose_name = _('Webhook delivery')
        ordering = ['-date_created']
        constraints = [
            models.UniqueConstraint(fields=['webhook', 'event_id'], name='unique_webhook_delivery_event'),
        ]
        indexes = [
            models.Index(fields=['status', 'available_at'], name='notif_webhook_dlv_due_idx'),
            models.Index(fields=['webhook', '-date_created'], name='notif_webhook_dlv_list_idx'),
            models.Index(fields=['status', 'date_finished'], name='notif_webhook_dlv_clean_idx'),
        ]

    def __str__(self):
        return f'{self.webhook_id}:{self.event_type}:{self.event_id}'


class WebhookAttempt(JMSBaseModel):
    if TYPE_CHECKING:
        delivery_id: uuid.UUID

    delivery = models.ForeignKey(
        WebhookDelivery, on_delete=models.CASCADE, related_name='attempts', verbose_name=_('Delivery'),
    )
    number = models.PositiveSmallIntegerField(verbose_name=_('Number'))
    result = models.CharField(
        max_length=16, choices=AttemptResult.choices, default=AttemptResult.PENDING,
        verbose_name=_('Result'),
    )
    status_code = models.PositiveSmallIntegerField(null=True, blank=True, verbose_name=_('Status code'))
    reason = models.CharField(max_length=256, blank=True, default='', verbose_name=_('Reason'))
    duration = models.PositiveIntegerField(null=True, blank=True, verbose_name=_('Duration (ms)'))

    class Meta:
        verbose_name = _('Webhook attempt')
        ordering = ['number']
        constraints = [
            models.UniqueConstraint(fields=['delivery', 'number'], name='unique_webhook_attempt_number'),
        ]
