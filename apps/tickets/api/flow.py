from django.db import transaction
from django.utils.translation import gettext_lazy as _
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from common.api import JMSBulkModelViewSet
from common.const.http import GET
from tickets import serializers
from tickets.models import ApprovalRule, TicketFlow

__all__ = ['TicketFlowViewSet']


class TicketFlowViewSet(JMSBulkModelViewSet):
    serializer_class = serializers.TicketFlowSerializer
    filterset_fields = ['id', 'name', 'type']
    search_fields = ['id', 'name', 'type']

    def allow_bulk_destroy(self, qs, filtered):
        # The base queryset already filters on org_id, which is not a flow selection.
        return any(
            value.strip()
            for key in ('spm', 'id', 'ids', 'id__in', 'id__exact')
            for value in self.request.query_params.get(key, '').split(',')
        )

    def perform_destroy(self, instance):
        self.perform_bulk_destroy([instance])

    @transaction.atomic
    def perform_bulk_destroy(self, objects):
        flow_ids = []
        for flow in objects:
            if flow.is_inherited:
                raise PermissionDenied(_('Inherited ticket flows cannot be deleted'))
            flow_ids.append(flow.pk)

        rule_ids = list(
            ApprovalRule.objects.filter(ticket_flows__in=flow_ids).values_list('pk', flat=True)
        )
        TicketFlow.objects.filter(pk__in=flow_ids).delete()
        ApprovalRule.objects.filter(pk__in=rule_ids, ticket_flows__isnull=True).delete()

    def get_queryset(self):
        queryset = TicketFlow.get_org_related_flows()
        return queryset

    @action(
        detail=False, methods=[GET], permission_classes=[IsAuthenticated],
        url_path='options'
    )
    def flow_options(self, request, *args, **kwargs):
        ticket_type = request.query_params.get('type')
        org_id = request.query_params.get('org_id')
        if not ticket_type or not org_id:
            return Response([])

        flows = TicketFlow.get_org_related_flows(org_id=org_id).filter(
            type=ticket_type
        ).prefetch_related('cc_users').order_by('name', 'date_created')
        serializer = serializers.TicketFlowOptionSerializer(flows, many=True)
        return Response(serializer.data)

    @action(
        detail=False, methods=[GET], permission_classes=[IsAuthenticated],
        url_path='cc-users'
    )
    def cc_users(self, request, *args, **kwargs):
        ticket_type = request.query_params.get('type')
        org_id = request.query_params.get('org_id')
        if not ticket_type or not org_id:
            return Response([])

        flow_id = request.query_params.get('flow_id')
        flows = TicketFlow.get_org_related_flows(org_id=org_id).filter(type=ticket_type)
        if flow_id:
            flows = flows.filter(id=flow_id)
        elif flows.count() != 1:
            return Response([])

        flow = flows.first()
        if not flow:
            return Response([])

        serializer = self.get_serializer(flow)
        return Response(serializer.data['cc_users'])

    def perform_create_or_update(self, serializer):
        instance = serializer.save()
        instance.save()

    def perform_create(self, serializer):
        self.perform_create_or_update(serializer)

    def perform_update(self, serializer):
        self.perform_create_or_update(serializer)
