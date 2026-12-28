# -*- coding: utf-8 -*-
#
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils.translation import gettext_lazy as _
from django_filters import rest_framework as drf_filters
from rest_framework import filters
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request

from assets.clickhouse import CLICKHOUSE_HTTP_DEFAULT_PORT, CLICKHOUSE_HTTP_PROTOCOL
from assets.const import GATEWAY_NAME, Protocol as ProtocolName
from assets.const.protocol import ProtocolOption
from assets.models import Asset, Platform, PlatformProtocol, Protocol
from assets.utils import get_node_from_request, is_query_node_all_assets
from common.drf.filters import LookupFilterBackend


def get_name_option(request: Request) -> str | None:
    params = request.query_params
    if request.method != 'GET' or 'tree_view' in params or params.get('format') in ('csv', 'xlsx'):
        return None
    option = params.get('name_options')
    return option if option in ('platform', 'protocols') else None


class ProtocolFilter(drf_filters.CharFilter):
    """Match the protocol and port shown together in asset and platform lists."""

    operators = ('icontains', 'icontains_any')

    def __init__(self) -> None:
        super().__init__(method=self.match, lookup_expr='icontains', label=_('Protocols'))

    @staticmethod
    def platform_protocols() -> QuerySet[PlatformProtocol]:
        return PlatformProtocol.objects.exclude(
            platform__internal=True, name=ProtocolName.svnc, primary=False, required=False, default=False,
        )

    @staticmethod
    def options(queryset: QuerySet[Asset] | QuerySet[Platform]) -> list[ProtocolOption]:
        # Keep the list's authorization and filters in SQL. Selecting pairs from
        # the endpoint table avoids combining ports from different protocols.
        ids = queryset.order_by().values('pk')
        if queryset.model is Platform:
            endpoints = ProtocolFilter.platform_protocols().filter(platform_id__in=ids)
        else:
            endpoints = Protocol.objects.filter(asset_id__in=ids)
        pairs = endpoints.order_by('name', 'port').values_list('name', 'port').distinct()
        labels = dict(ProtocolName.choices)
        labels[CLICKHOUSE_HTTP_PROTOCOL] = 'ClickHouse HTTP'
        return [
            {'label': f'{labels.get(name, name)}/{port}', 'value': f'{name}/{port}'}
            for name, port in pairs
        ]

    @staticmethod
    def match[T: (Asset, Platform)](queryset: QuerySet[T], name: str, value: str) -> QuerySet[T]:
        values = LookupFilterBackend.split_csv_values([value])
        if len(values) > LookupFilterBackend.max_or_terms:
            raise ValidationError({name: _('Invalid value.')})
        platform = queryset.model is Platform
        matches = Q()
        for item in values:
            protocol, slash, port = item.partition('/')
            protocol, port = protocol.strip(), port.strip()
            if not (protocol or port) or (port and not port.isdecimal()):
                continue
            if not slash and protocol.isdecimal():
                # A bare number can also be part of a name, such as DB2.
                matches |= Q(name__icontains=protocol)
                protocol, port = '', protocol
            pair = Q(name__icontains=protocol) if protocol else Q()
            if platform:
                # Lina displays the native and default HTTP endpoints together.
                # Actual HTTP ports are stored separately on each asset.
                label = protocol.casefold().replace('_', ' ')
                if label and label in 'clickhouse native':
                    pair |= Q(name=ProtocolName.clickhouse)
                if label in 'clickhouse http' and port in str(CLICKHOUSE_HTTP_DEFAULT_PORT):
                    matches |= Q(name=ProtocolName.clickhouse)
            if port:
                pair &= Q(port__contains=port)
            matches |= pair
        if not matches:
            return queryset.none()

        # Match both parts on one endpoint without duplicating list rows.
        if platform:
            endpoints = ProtocolFilter.platform_protocols().filter(platform_id=OuterRef('pk'))
            return queryset.filter(Exists(endpoints.filter(matches)))
        return queryset.filter(Exists(Protocol.objects.filter(matches, asset_id=OuterRef('pk'))))


class AssetPlatformFilterMixin:
    @staticmethod
    def filter_platform(queryset: QuerySet[Asset], name: str, value: str) -> QuerySet[Asset]:
        # Superscripts and similar characters are digits, but are not valid
        # integer IDs. They can appear in platform names.
        if value.isdecimal():
            try:
                platform_id = int(value)
            except ValueError:
                return queryset.none()
            return queryset.filter(platform_id=platform_id)
        if value.casefold() == GATEWAY_NAME.casefold():
            return queryset.filter(platform__name__istartswith=GATEWAY_NAME)
        return queryset.filter(platform__name__iexact=value)


class AssetByNodeFilterBackend(filters.BaseFilterBackend):
    fields = ['node', 'all']

    def get_schema_operation_parameters(self, view):
        return [
            {
                'name': field,
                'in': 'query',
                'required': False,
                'description': '',
                'schema': {'type': 'string'},
                'example': '',
            }
            for field in self.fields
        ]

    def filter_node_related_all(self, queryset, node):
        return queryset.filter(
            Q(nodes__key__istartswith=f'{node.key}:') |
            Q(nodes__key=node.key)
        ).distinct()

    def filter_node_related_direct(self, queryset, node):
        return queryset.filter(nodes__key=node.key).distinct()

    def filter_queryset(self, request, queryset, view):
        node = get_node_from_request(request)
        if node is None:
            return queryset

        query_all = is_query_node_all_assets(request)
        if query_all:
            return self.filter_node_related_all(queryset, node)
        else:
            return self.filter_node_related_direct(queryset, node)


class NodeFilterBackend(filters.BaseFilterBackend):
    """
    需要与 `assets.api.mixin.NodeFilterMixin` 配合使用
    """
    fields = ['node', 'all']

    def get_schema_operation_parameters(self, view):
        return [
            {
                'name': field,
                'in': 'query',
                'required': False,
                'description': '',
                'schema': {'type': 'string'},
                'example': '',
            }
            for field in self.fields
        ]

    def filter_queryset(self, request, queryset, view):
        node = get_node_from_request(request)
        if node is None:
            return queryset

        query_all = is_query_node_all_assets(request)
        if query_all:
            return queryset.filter(
                Q(nodes__key__startswith=f'{node.key}:') |
                Q(nodes__key=node.key)
            ).distinct()
        else:
            return queryset.filter(nodes__key=node.key).distinct()


class IpInFilterBackend(filters.BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        ips = request.query_params.get('ips')
        if not ips:
            return queryset
        ip_list = [i.strip() for i in ips.split(',')]
        queryset = queryset.filter(address__in=ip_list)
        return queryset

    def get_schema_operation_parameters(self, view):
        return [
            {
                'name': 'ips',
                'in': 'query',
                'required': False,
                'description': 'address in filter',
                'schema': {'type': 'string', 'title': 'ips'},
            }
        ]
