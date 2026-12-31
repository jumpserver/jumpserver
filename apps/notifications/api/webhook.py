from django.utils.translation import gettext_lazy as _
from rest_framework import mixins
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from common.permissions import IsValidLicense
from common.api import JMSBulkModelViewSet, JMSGenericViewSet
from rbac.permissions import RBACPermission
from users.models import User
from ..models import Webhook, WebhookDelivery
from ..serializers.webhook import (
    WebhookDeliveryDetailSerializer, WebhookDeliverySerializer, WebhookSerializer,
)
from ..webhooks.const import DeliveryStatus, WebhookFormat
from ..webhooks.delivery import redeliver, send_test
from ..webhooks.events import ENVELOPE_ROOTS, build_ping_envelope, get_event_types

__all__ = ['WebhookViewSet', 'WebhookDeliveryViewSet']


class WebhookViewSet(JMSBulkModelViewSet):
    queryset = Webhook.objects.all()
    serializer_class = WebhookSerializer
    permission_classes = [IsValidLicense, RBACPermission]
    filterset_fields = ('name', 'is_active', 'format')
    search_fields = ('name', 'comment')
    ordering = ('name',)
    rbac_perms = {
        'metadata': 'notifications.view_webhook',
        'test_new': 'notifications.add_webhook',
        'test': 'notifications.change_webhook',
    }

    @action(['GET'], detail=False)
    def metadata(self, request: Request, *args, **kwargs) -> Response:
        return Response({
            'events': [
                {
                    'value': item.code, 'label': str(item.label),
                    'category': item.category, 'category_label': str(item.category_label),
                }
                for item in get_event_types()
            ],
            'bot_formats': [str(fmt) for fmt in WebhookFormat.bot_formats()],
            'template_roots': sorted(ENVELOPE_ROOTS),
        })

    def _send_test(self, request: Request, instance: Webhook | None) -> Response:
        serializer = WebhookSerializer(
            instance, data=request.data, partial=instance is not None,
            context=self.get_serializer_context(),
        )
        serializer.is_valid(raise_exception=True)
        webhook = serializer.build_transient()
        user = request.user
        if not isinstance(user, User):
            raise ValidationError(_('Sign in as a user to test a webhook.'))
        envelope = build_ping_envelope(
            actor={'type': 'user', 'id': str(user.id), 'username': user.username, 'name': user.name},
        )
        return Response(send_test(webhook, envelope))

    @action(['POST'], detail=False, url_path='test')
    def test_new(self, request: Request, *args, **kwargs) -> Response:
        """Send a test event with unsaved settings."""
        return self._send_test(request, None)

    @action(['POST'], detail=True, url_path='test')
    def test(self, request: Request, *args, **kwargs) -> Response:
        """Send a test event with saved settings and any submitted changes."""
        return self._send_test(request, self.get_object())


class WebhookDeliveryViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, JMSGenericViewSet):
    queryset = WebhookDelivery.objects.select_related('webhook')
    serializer_classes = {
        'default': WebhookDeliverySerializer,
        'retrieve': WebhookDeliveryDetailSerializer,
    }
    permission_classes = [IsValidLicense, RBACPermission]
    filterset_fields = ('webhook', 'status', 'event_type', 'event_id', 'org_id')
    search_fields = ('event_type',)
    ordering = ('-date_created',)
    rbac_perms = {
        'redeliver': 'notifications.change_webhookdelivery',
    }

    @action(['POST'], detail=True)
    def redeliver(self, request: Request, *args, **kwargs) -> Response:
        delivery = self.get_object()
        if delivery.status == DeliveryStatus.PENDING:
            raise ValidationError(_('This delivery is still in progress.'))
        if not delivery.webhook.is_active:
            raise ValidationError(_('Enable the webhook before redelivering.'))
        redeliver(delivery)
        return Response({'status': DeliveryStatus.PENDING})
