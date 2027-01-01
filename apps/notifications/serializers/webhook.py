from typing import NoReturn

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from common.serializers import BulkModelSerializer
from common.serializers.fields import EncryptedField, LabeledChoiceField, ObjectRelatedField
from ..models import Webhook, WebhookAttempt, WebhookDelivery
from ..webhooks.const import ALL_EVENTS, AttemptResult, DeliveryStatus, WebhookFormat, WebhookMethod
from ..webhooks.events import ENVELOPE_ROOTS, get_event_type
from ..webhooks.security import (
    WebhookValidationError, mask_webhook_url, validate_body_template, validate_webhook_headers,
    validate_webhook_url,
)

__all__ = [
    'WebhookSerializer', 'WebhookDeliverySerializer', 'WebhookDeliveryDetailSerializer',
]


def _raise(exc: WebhookValidationError) -> NoReturn:
    raise serializers.ValidationError(str(exc))


class WebhookSerializer(BulkModelSerializer):
    format = LabeledChoiceField(choices=WebhookFormat.choices, default=WebhookFormat.JUMPSERVER, label=_('Format'))
    method = LabeledChoiceField(choices=WebhookMethod.choices, default=WebhookMethod.POST, label=_('Request method'))
    url = serializers.CharField(write_only=True, required=False, max_length=2048, label=_('URL'))
    headers = serializers.DictField(
        child=serializers.CharField(allow_blank=True, max_length=4096),
        write_only=True, required=False, label=_('Request headers'),
    )
    secret = EncryptedField(
        required=False, allow_blank=True, max_length=1024, label=_('Signing secret'),
        help_text=_(
            'JumpServer JSON and custom JSON requests are signed with HMAC-SHA256. '
            'For FeiShu, Lark and DingTalk bots, enter the signing secret from the bot settings.'
        ),
    )
    events = serializers.ListField(
        child=serializers.CharField(max_length=64), allow_empty=True, label=_('Events'),
        help_text=_('Use "*" to receive every event, including event types added in later versions.'),
    )
    body_template = serializers.JSONField(required=False, label=_('Body template'))
    include_details = serializers.BooleanField(
        required=False, label=_('Include details'),
        help_text=_('Include command input, file names and similar content. Bot messages leave them out by default.'),
    )
    url_display = serializers.SerializerMethodField(label=_('URL'))
    header_names = serializers.SerializerMethodField(label=_('Request headers'))
    has_secret = serializers.SerializerMethodField(label=_('Signing secret'))

    class Meta:
        model = Webhook
        fields = [
            'id', 'name', 'is_active', 'format', 'url', 'url_display', 'method',
            'headers', 'header_names', 'secret', 'has_secret', 'events', 'body_template',
            'include_details', 'consecutive_failures', 'disabled_reason', 'date_last_delivered',
            'comment', 'created_by', 'date_created', 'date_updated',
        ]
        read_only_fields = [
            'consecutive_failures', 'disabled_reason', 'date_last_delivered',
            'created_by', 'date_created', 'date_updated',
        ]

    @staticmethod
    def get_url_display(instance: Webhook) -> str:
        return mask_webhook_url(instance.url)

    @staticmethod
    def get_header_names(instance: Webhook) -> list[str]:
        return sorted((instance.headers or {}).keys())

    @staticmethod
    def get_has_secret(instance: Webhook) -> bool:
        return bool(instance.secret)

    def validate_url(self, value: str) -> str:
        try:
            return validate_webhook_url(value)
        except WebhookValidationError as exc:
            _raise(exc)

    def validate_headers(self, value: dict) -> dict:
        try:
            return validate_webhook_headers(value)
        except WebhookValidationError as exc:
            _raise(exc)

    def validate_events(self, value: list[str]) -> list[str]:
        if ALL_EVENTS in value:
            return [ALL_EVENTS]
        unknown = [code for code in value if not get_event_type(code)]
        if unknown:
            raise serializers.ValidationError(_('Unknown event: %s') % unknown[0])
        # Keep the submitted order but drop duplicates.
        return list(dict.fromkeys(value))

    def validate_body_template(self, value: dict) -> dict:
        try:
            return validate_body_template(value, ENVELOPE_ROOTS)
        except WebhookValidationError as exc:
            _raise(exc)

    def _current(self, attrs: dict, name: str, default=None):
        if name in attrs:
            return attrs[name]
        return getattr(self.instance, name, default) if self.instance else default

    def validate(self, attrs: dict) -> dict:
        attrs = super().validate(attrs)
        if not self._current(attrs, 'url'):
            raise serializers.ValidationError({'url': _('This field is required.')})
        fmt = self._current(attrs, 'format', WebhookFormat.JUMPSERVER)
        if fmt == WebhookFormat.CUSTOM and not self._current(attrs, 'body_template'):
            raise serializers.ValidationError({'body_template': _('A custom JSON webhook needs a body template.')})
        if self._current(attrs, 'is_active', True) and not self._current(attrs, 'events'):
            raise serializers.ValidationError({'events': _('Select at least one event.')})
        if attrs.get('is_active') and self.instance and not self.instance.is_active:
            # Enabling a webhook again clears the automatic shutdown state.
            attrs['consecutive_failures'] = 0
            attrs['disabled_reason'] = ''
        return attrs

    def build_transient(self) -> Webhook:
        """A webhook built from validated data for test sends. It is never saved."""
        data = dict(self.validated_data)
        if self.instance:
            webhook = Webhook(
                **{f.attname: getattr(self.instance, f.attname) for f in Webhook._meta.concrete_fields}
            )
        else:
            webhook = Webhook()
        for name, value in data.items():
            if name in ('consecutive_failures', 'disabled_reason'):
                continue
            setattr(webhook, name, value)
        return webhook


class WebhookAttemptSerializer(serializers.ModelSerializer):
    result = LabeledChoiceField(choices=AttemptResult.choices, read_only=True, label=_('Result'))

    class Meta:
        model = WebhookAttempt
        fields = ['id', 'number', 'result', 'status_code', 'reason', 'duration', 'date_created']
        read_only_fields = fields


class WebhookDeliverySerializer(serializers.ModelSerializer):
    webhook = ObjectRelatedField(read_only=True, attrs=('id', 'name'), label=_('Webhook'))
    status = LabeledChoiceField(choices=DeliveryStatus.choices, read_only=True, label=_('Status'))
    event_type = serializers.SerializerMethodField(label=_('Event'))
    org = serializers.SerializerMethodField(label=_('Organization'))

    class Meta:
        model = WebhookDelivery
        fields = [
            'id', 'webhook', 'event_id', 'event_type', 'org', 'status', 'attempt_count',
            'last_status_code', 'last_reason', 'available_at', 'expires_at',
            'date_created', 'date_finished',
        ]
        read_only_fields = fields

    @staticmethod
    def get_event_type(instance: WebhookDelivery) -> dict[str, str]:
        event_type = get_event_type(instance.event_type)
        label = str(event_type.label) if event_type else instance.event_type
        return {'value': instance.event_type, 'label': label}

    @staticmethod
    def get_org(instance: WebhookDelivery) -> dict[str, str] | None:
        # The payload keeps the organization name as it was when the event happened.
        org = (instance.payload or {}).get('org')
        return {'id': org.get('id', ''), 'name': org.get('name', '')} if org else None


class WebhookDeliveryDetailSerializer(WebhookDeliverySerializer):
    attempts = WebhookAttemptSerializer(many=True, read_only=True, label=_('Attempts'))

    class Meta(WebhookDeliverySerializer.Meta):
        fields = WebhookDeliverySerializer.Meta.fields + ['payload', 'attempts']
        read_only_fields = fields
