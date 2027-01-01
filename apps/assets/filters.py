# -*- coding: utf-8 -*-
#
import json
import re
from ipaddress import IPv6Address

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import connection
from django.db.models import Exists, Model, OuterRef, Q, QuerySet, Value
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
from assets.validators import parse_extra_address
from common.drf.filters import LookupFilterBackend
from common.drf.suggestions import is_option_request, option_limit, option_search


def get_name_option(request: Request) -> str | None:
    return request.query_params['name_options'] if is_option_request(request) else None


class ExtraAddressFilter(drf_filters.CharFilter):
    operators = ('icontains', 'icontains_any', 'exact', 'in')
    max_values = LookupFilterBackend.max_or_terms

    def __init__(self, *, exact: bool = False) -> None:
        super().__init__(
            method=self.match, lookup_expr='exact' if exact else 'icontains',
            label=_('Secondary addresses'),
        )

    def match(self, queryset: QuerySet[Asset], name: str, value: str) -> QuerySet[Asset]:
        terms = LookupFilterBackend.split_csv_values([value])
        if len(terms) > self.max_values:
            raise ValidationError({name: _('Invalid value.')})
        if self.lookup_expr == 'exact':
            addresses = []
            for term in terms:
                try:
                    addresses.append(str(parse_extra_address(term)))
                except DjangoValidationError:
                    continue
            return queryset.filter(extra_addresses__has_any_keys=addresses) if addresses else queryset.none()

        matches = Q()
        for term in terms:
            matches |= self.contains(term)
        return queryset.filter(matches) if matches else queryset.none()

    @staticmethod
    def contains(term: str) -> Q:
        if not term or len(term) > 253 or '"' in term:
            return Q(pk__in=[])
        if ':' in term:
            try:
                term = str(IPv6Address(term))
            except ValueError:
                pass  # Partial IPv6 addresses are still useful search terms.
        # SQLite stores JSONField keys as escaped text, including non-ASCII hostnames.
        if connection.vendor == 'sqlite' and not term.isascii():
            term = json.dumps(term.lower())[1:-1]
        # Only JSON keys are addresses. A type such as "domain" must not match every hostname.
        return Q(extra_addresses__iregex=rf'{re.escape(term)}[^"]*":')


class ProtocolFilter(drf_filters.CharFilter):
    """Match the protocol and port shown together in asset and platform lists."""

    operators = ('icontains', 'icontains_any', 'exact', 'in')
    max_values = LookupFilterBackend.max_or_terms
    _native_label = 'ClickHouse Native'
    _http_label = 'ClickHouse HTTP'

    def __init__(self, *, exact: bool = False) -> None:
        super().__init__(method=self.match, lookup_expr='exact' if exact else 'icontains', label=_('Protocols'))

    def get_positive_port_protocols(self, model: type[Model] | None) -> list[str]:
        # Asset endpoints can use port 0 even for SSH. Only platform defaults
        # require a positive port for all non-address-based builtins.
        if model is not Platform:
            return [ProtocolName.svnc, CLICKHOUSE_HTTP_PROTOCOL, self._http_label.casefold()]
        return [
            name for name, settings in ProtocolName.settings().items()
            if not settings.get('port_from_addr')
        ] + [CLICKHOUSE_HTTP_PROTOCOL, self._native_label.casefold(), self._http_label.casefold()]

    @staticmethod
    def platform_protocols() -> QuerySet[PlatformProtocol]:
        return PlatformProtocol.objects.exclude(
            platform__internal=True, name=ProtocolName.svnc, primary=False, required=False, default=False,
        )

    @staticmethod
    def _default_http_endpoint() -> Q:
        # Lina shows a default HTTP endpoint alongside the native ClickHouse
        # protocol only on platforms without an explicit HTTP endpoint.
        explicit = PlatformProtocol.objects.filter(platform_id=OuterRef('platform_id'), name=CLICKHOUSE_HTTP_PROTOCOL)
        return Q(~Exists(explicit), name=ProtocolName.clickhouse)

    @classmethod
    def _matches_default_http(cls, term: str, port: str) -> bool:
        return term.replace('_', ' ') in cls._http_label.casefold() and port in str(CLICKHOUSE_HTTP_DEFAULT_PORT)

    @classmethod
    def options(cls, queryset: QuerySet[Asset] | QuerySet[Platform], request: Request) -> list[ProtocolOption]:
        # Keep the list's authorization and filters in SQL. Selecting pairs from
        # the endpoint table avoids combining ports from different protocols.
        ids = queryset.order_by().values('pk')
        platform = queryset.model is Platform
        labels = dict(ProtocolName.choices)
        labels[CLICKHOUSE_HTTP_PROTOCOL] = cls._http_label
        if platform:
            endpoints = cls.platform_protocols().filter(platform_id__in=ids)
            labels[ProtocolName.clickhouse] = cls._native_label
        else:
            endpoints = Protocol.objects.filter(asset_id__in=ids)
        match = Q()
        term = number = ''
        keyword = option_search(request)
        if keyword:
            # Match the same display names and pasted separators as the editor.
            keyword = re.sub(r'(?:\s*[-–—:：]\s*|\s+)(\d+)$', r'/\1', keyword)
            term, slash, number = keyword.partition('/')
            term, number = term.strip().casefold(), number.strip()
            if number and not number.isdecimal():
                return []
            if term:
                aliases = [key for key, label in labels.items() if term in str(label).casefold()]
                match = Q(name__icontains=term) | Q(name__in=aliases)
            if number:
                match &= Q(port__contains=number)
            elif not slash and term.isdecimal():
                match |= Q(port__contains=term)
                term, number = '', term
        pairs = endpoints.filter(match).order_by().values_list('name', 'port').distinct()
        if platform and cls._matches_default_http(term, number):
            implicit = endpoints.filter(cls._default_http_endpoint()).order_by().values_list(
                Value(CLICKHOUSE_HTTP_PROTOCOL), Value(CLICKHOUSE_HTTP_DEFAULT_PORT),
            )
            pairs = pairs.union(implicit)
        pairs = pairs.order_by('name', 'port')[:option_limit(request)]
        return [
            {'label': f'{labels.get(name, name)}/{port}', 'value': f'{name}/{port}'}
            for name, port in pairs
        ]

    def _parse_endpoint(self, name: str, item: str, model: type[Model]) -> tuple[str, str]:
        # A slash delimits an endpoint unambiguously. Colons in the name
        # belong to the custom protocol, e.g. vendor:db/5432.
        item = item.strip()
        if '/' not in item:
            item = re.sub(r'[:：]\s*(\d+)$', r'/\1', item)
        protocol, slash, port = item.partition('/')
        protocol, port = protocol.strip(), port.strip()
        exact = self.lookup_expr == 'exact'
        if not (protocol or port) or (not slash and (':' in protocol or '：' in protocol)):
            raise ValidationError({name: _('Invalid value.')})
        if exact and (not protocol or (slash and not port)):
            raise ValidationError({name: _('Invalid value.')})
        if protocol.casefold() == self._http_label.casefold():
            protocol = CLICKHOUSE_HTTP_PROTOCOL
        if port:
            if not re.fullmatch(r'[0-9]{1,5}', port) or int(port) > 65535:
                raise ValidationError({name: _('port out of range (0-65535)')})
            if exact and int(port) == 0 and protocol.casefold() in self.get_positive_port_protocols(model):
                raise ValidationError({name: _('Port must be between 1 and 65535.')})
        return protocol, port

    def match[T: (Asset, Platform)](self, queryset: QuerySet[T], name: str, value: str) -> QuerySet[T]:
        # Keep empty entries so a malformed list cannot silently apply only a subset.
        values = value.split(',', self.max_values)
        if len(values) > self.max_values:
            raise ValidationError({name: _('Invalid value.')})
        platform = queryset.model is Platform
        matches = Q()
        for item in values:
            protocol, port = self._parse_endpoint(name, item, queryset.model)
            if self.lookup_expr == 'exact':
                # A selected pair must match one displayed endpoint, including its full port.
                if platform and protocol.casefold() == self._native_label.casefold():
                    protocol = ProtocolName.clickhouse
                if platform and protocol.casefold() == CLICKHOUSE_HTTP_PROTOCOL:
                    if not port or int(port) == CLICKHOUSE_HTTP_DEFAULT_PORT:
                        matches |= self._default_http_endpoint()
                pair = Q(name__iexact=protocol)
                if port:
                    pair &= Q(port=int(port))
                matches |= pair
                continue
            if not port and protocol.isdecimal():
                # A bare number can also be part of a name, such as DB2.
                matches |= Q(name__icontains=protocol)
                protocol, port = '', protocol
            pair = Q(name__icontains=protocol) if protocol else Q()
            if platform:
                # Lina displays the native and default HTTP endpoints together.
                # Actual HTTP ports are stored separately on each asset.
                label = protocol.casefold().replace('_', ' ')
                if label and label in self._native_label.casefold():
                    pair |= Q(name=ProtocolName.clickhouse)
                if self._matches_default_http(label, port):
                    matches |= self._default_http_endpoint()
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
