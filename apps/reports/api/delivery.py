from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.db import transaction
from django.db.models import F, Q, QuerySet
from django.utils import timezone
from django.utils.translation import gettext as _
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.generics import get_object_or_404
from rest_framework.parsers import MultiPartParser
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework_bulk.mixins import BulkDestroyModelMixin

from common.drf.filters import IDSpmFilterBackend, LabelFilterBackend, RewriteOrderingFilter, SearchFilter
from common.utils import text_hmac_sha256
from jumpserver.rewriting.pagination import MaxLimitOffsetPagination
from orgs.utils import current_org
from reports.models import ReportSubscription
from reports.serializers.audit import ReportTemplateSerializer
from reports.serializers.delivery import (
    RecipientSerializer, ReportScheduleSerializer, SchedulePreviewSerializer,
    SendSerializer, SubscribeSerializer, SubscriptionSerializer, SubscriptionUpdateSerializer,
)
from reports.services.delivery import previous_month, recipient_users
from users.models import User
from .audit import AuditReportAccessMixin


class ReportDeliveryViewSet(AuditReportAccessMixin, mixins.ListModelMixin, BulkDestroyModelMixin,
                            mixins.DestroyModelMixin, viewsets.GenericViewSet):
    serializer_class = SubscriptionSerializer
    filter_backends = [SearchFilter, RewriteOrderingFilter]
    search_fields = ['name']
    ordering_fields = ['subject', 'last_run', 'last_status']
    ordering = ['-date_created', 'id']

    def get_queryset(self) -> QuerySet[ReportSubscription]:
        if getattr(self, 'swagger_fake_view', False):
            return ReportSubscription.objects.none()
        return ReportSubscription.objects.filter(owner=self.request.user, org_id=current_org.id).alias(
            subject=F('name'), last_run=F('date_last_run'),
        )

    @extend_schema(request=SubscribeSerializer, responses={201: SubscriptionSerializer})
    @transaction.atomic
    def create(self, request: Request) -> Response:
        serializer = SubscribeSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        self.require_theme(data['config']['theme'])
        data['name'] = data.pop('subject')
        data['config']['timezone'] = timezone.get_current_timezone_name()
        subscription = self.get_queryset().create(
            **data, owner=request.user, org_id=current_org.id, is_periodic=True,
        )
        return Response(self.get_serializer(subscription).data, status=201)

    @extend_schema(request=SubscriptionUpdateSerializer, responses=SubscriptionSerializer)
    @transaction.atomic
    def update(self, request: Request, pk: str) -> Response:
        subscription = get_object_or_404(self.get_queryset().select_for_update(), pk=pk)
        self.check_object_permissions(request, subscription)
        self.require_theme(subscription.config['theme'])
        serializer = SubscriptionUpdateSerializer(subscription, data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        data['name'] = data.pop('subject')
        for field, value in data.items():
            setattr(subscription, field, value)
        if 'start_time' in data:
            subscription.save()
        else:
            # Saving via PeriodTaskModelMixin would restart the interval clock.
            self.get_queryset().filter(pk=pk).update(
                name=subscription.name, message=subscription.message, recipients=subscription.recipients,
                date_updated=timezone.now(),
            )
        return Response(self.get_serializer(subscription).data)

    @extend_schema(parameters=[OpenApiParameter('spm', str, required=True)], responses={204: None})
    @transaction.atomic
    def bulk_destroy(self, request: Request) -> Response:
        spm = request.query_params.get('spm')
        ids = IDSpmFilterBackend.get_resource_ids(spm) if spm else None
        if not ids:
            raise serializers.ValidationError({'spm': _('This field is required.')})
        self.perform_bulk_destroy(self.get_queryset().filter(pk__in=ids))
        return Response(status=204)

    @extend_schema(responses=ReportTemplateSerializer)
    @action(detail=True, methods=['get'], url_path='report-config')
    def report_config(self, request: Request, pk: str) -> Response:
        try:
            subscription = ReportSubscription.objects.select_related('owner').get(pk=UUID(pk), org_id=current_org.id)
        except (ValueError, ReportSubscription.DoesNotExist):
            raise NotFound
        if request.user != subscription.owner and str(request.user.pk) not in subscription.recipients:
            raise NotFound
        self.require_theme(subscription.config['theme'])
        # Only share the template. The preview endpoint queries data as the signed-in recipient.
        return Response(ReportTemplateSerializer(subscription.config).data)

    @extend_schema(parameters=[OpenApiParameter('subscription', UUID)],
                   request=ReportScheduleSerializer, responses=SchedulePreviewSerializer)
    @action(detail=False, methods=['post'], url_path='preview-schedule')
    def preview_schedule(self, request: Request) -> Response:
        pk = request.query_params.get('subscription')
        subscription = get_object_or_404(self.get_queryset(), pk=pk) if pk else None
        serializer = ReportScheduleSerializer(subscription, data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        zone = subscription.timezone if subscription else timezone.get_current_timezone_name()
        due = data.get('start_time')
        if due is None and subscription is not None:
            due = subscription.next_run
        if due is None:
            raise serializers.ValidationError(_('Require interval or crontab setting'))
        start, end = previous_month(timezone.localdate(due, ZoneInfo(zone)))
        return Response({
            'next_run': due, 'timezone': zone,
            'start': start, 'end': end,
        })

    @extend_schema(parameters=[OpenApiParameter('search', str)], responses=RecipientSerializer(many=True))
    @action(detail=False, methods=['get'], serializer_class=RecipientSerializer,
            filter_backends=[IDSpmFilterBackend, LabelFilterBackend, RewriteOrderingFilter],
            search_fields=['name', 'username'], ordering_fields=['name', 'username', 'source', 'is_active'],
            ordering=['username'])
    def recipients(self, request: Request) -> Response:
        search = request.query_params.get('search', '').strip()
        if not isinstance(request.user, User):
            raise PermissionDenied
        users = self.filter_queryset(recipient_users(request.user))
        if '@' in search:
            # Email is encrypted, so only exact address lookups are available.
            users = users.filter(
                Q(name__icontains=search) | Q(username__icontains=search) | Q(email_lookup=text_hmac_sha256(search))
            )
        else:
            users = SearchFilter().filter_queryset(request, users, self)
        paginator = MaxLimitOffsetPagination()
        paginator.max_limit = 50
        page = paginator.paginate_queryset(users, request)
        if page is None:
            return Response(RecipientSerializer(users[:50], many=True).data)
        return paginator.get_paginated_response(RecipientSerializer(page, many=True).data)

    @extend_schema(request={'multipart/form-data': SendSerializer}, responses={202: None})
    @action(detail=False, methods=['post'], parser_classes=[MultiPartParser])
    def send(self, request: Request) -> Response:
        from reports.tasks import send_report

        serializer = SendSerializer(data=request.data, context=self.get_serializer_context())
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        self.require_theme(data['theme'])
        file = data.pop('pdf')
        pdf = file.read()
        if not pdf.startswith(b'%PDF-') or not pdf.rstrip().endswith(b'%%EOF'):
            raise serializers.ValidationError(_('Invalid PDF file.'))
        key = f'report-mail:{uuid4()}'
        cache.set(key, dict(data, pdf=pdf, filename=file.name, owner=str(request.user.pk),
                            org=str(current_org.id)), 3600)
        try:
            send_report.delay(key)
        except Exception:
            cache.delete(key)
            raise
        return Response(status=202)
