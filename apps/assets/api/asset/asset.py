# -*- coding: utf-8 -*-
#
from celery.result import AsyncResult
from django.conf import settings
from django.db import transaction
from django.db.models import Q, QuerySet
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy as _
from dateutil.relativedelta import relativedelta
from django_filters import rest_framework as drf_filters
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.status import HTTP_200_OK

from accounts.serializers import AccountSerializer
from accounts.tasks import push_accounts_to_assets_task, verify_accounts_connectivity_task
from assets import serializers
from assets.api.list_tree import AssetTreeListViewSet
from assets.clickhouse import CLICKHOUSE_HTTP_PROTOCOL
from assets.exceptions import NotSupportedTemporarilyError
from assets.filters import (
    AssetPlatformFilterMixin, IpInFilterBackend, NodeFilterBackend, ProtocolFilter, ExtraAddressFilter, get_name_option,
)
from assets.models import Asset, Gateway, Node, Platform, Protocol
from assets.serializers.asset.page import AssetPageSerializer
from assets.tasks import test_assets_connectivity_manual, update_assets_hardware_info_manual
from assets.utils.cidr import filter_assets_by_cidrs
from assets.const import AllTypes, Category
from assets.const import Protocol as ProtocolName
from common.api import SuggestionMixin
from common.drf.filters import BaseFilterSet, AttrRulesFilterBackend, ResourceFilter
from common.permissions import IsValidUser
from common.utils import get_logger, is_uuid
from orgs.mixins import generics
from orgs.utils import tmp_to_root_org
from perms.models import AssetPermission
from perms.utils import AssetPermissionPermAssetUtil, AssetPermissionUtil
from users.models import User
from ...notifications import BulkUpdatePlatformSkipAssetUserMsg

logger = get_logger(__file__)
__all__ = [
    "AssetViewSet", "AssetTaskCreateApi",
    "AssetsTaskCreateApi", 'AssetFilterSet',
]


def get_license_asset_limit():
    if not settings.XPACK_ENABLED:
        return 0

    try:
        from xpack.utils import get_license_asset_count
        count = get_license_asset_count()
        return count
    except ImportError:
        return 0


class AssetFilterSet(AssetPlatformFilterMixin, BaseFilterSet):
    extra_addresses = ExtraAddressFilter()
    extra_addresses__exact = ExtraAddressFilter(exact=True)
    cidrs = drf_filters.CharFilter(method='filter_cidrs', label=_('CIDR ranges'))
    exclude_zone = drf_filters.UUIDFilter(field_name='zone_id', exclude=True, label=_('Exclude zone'))
    is_gateway = drf_filters.BooleanFilter(
        method='filter_is_gateway', label=_("Gateway")
    )
    platform = ResourceFilter(
        method='filter_platform', label=_("Platform name or ID"),
        display_labels={'name': _('Platform name'), 'id': _('Platform ID')},
        id_type='integer', exclude_by='name',
    )
    exclude_platform = drf_filters.CharFilter(
        field_name="platform__name", lookup_expr='iexact', exclude=True,
        label=_("Exclude platform name")
    )
    zone = ResourceFilter(
        method='filter_zone', label=_("Zone name or ID"),
        display_labels={'name': _('Zone name'), 'id': _('Zone ID')},
        exclude_by='id',
    )
    zone__exact = drf_filters.CharFilter(field_name='zone__name', lookup_expr='iexact')
    type = drf_filters.ChoiceFilter(
        field_name="platform__type", label=_("Platform type"),
        choices=AllTypes.choices()
    )
    exclude_type = drf_filters.ChoiceFilter(
        field_name="platform__type", exclude=True,
        label=_("Exclude platform type"),
        choices=AllTypes.choices()
    )
    category = drf_filters.ChoiceFilter(
        field_name="platform__category", lookup_expr="exact",
        label=_("Platform category"),
        choices=Category.choices
    )
    exclude_category = drf_filters.ChoiceFilter(
        field_name="platform__category", lookup_expr="exact", exclude=True,
        label=_("Exclude platform category"),
        choices=Category.choices
    )
    protocols = ProtocolFilter()
    protocols__exact = ProtocolFilter(exact=True)
    gateway_enabled = drf_filters.BooleanFilter(
        field_name="platform__gateway_enabled", label=_("Gateway enabled")
    )
    ping_enabled = drf_filters.BooleanFilter(
        field_name="platform__automation__ping_enabled",
        label=_("Ping enabled")
    )
    gather_facts_enabled = drf_filters.BooleanFilter(
        field_name="platform__automation__gather_facts_enabled",
        label=_("Gather facts enabled")
    )
    change_secret_enabled = drf_filters.BooleanFilter(
        field_name="platform__automation__change_secret_enabled",
        label=_("Change secret enabled")
    )
    push_account_enabled = drf_filters.BooleanFilter(
        field_name="platform__automation__push_account_enabled",
        label=_("Push account enabled")
    )
    verify_account_enabled = drf_filters.BooleanFilter(
        field_name="platform__automation__verify_account_enabled",
        label=_("Verify account enabled")
    )
    gather_accounts_enabled = drf_filters.BooleanFilter(
        field_name="platform__automation__gather_accounts_enabled",
        label=_("Gather accounts enabled")
    )
    not_accessed_in_three_months = drf_filters.BooleanFilter(
        method='filter_not_accessed_in_three_months',
        label=_("Not accessed for over three months"),
        help_text=_("Includes assets created over three months ago that have never been accessed."),
    )
    no_valid_permission = drf_filters.BooleanFilter(
        method='filter_no_valid_permission', label=_("No valid permission"),
        help_text=_("No valid rule grants access directly or through an asset node."),
    )

    class Meta:
        model = Asset
        fields = [
            "id", "name", "address", "extra_addresses",
            "cidrs", "exclude_zone",
            "protocols", "comment", "is_active", "connectivity", "zone",
            "type", "exclude_type", "category", "exclude_category",
            "platform", "exclude_platform",
            "is_gateway", "gateway_enabled", "ping_enabled",
            "gather_facts_enabled", "change_secret_enabled",
            "push_account_enabled", "verify_account_enabled",
            "gather_accounts_enabled", "not_accessed_in_three_months", "no_valid_permission",
        ]
        fields_operator = {
            'extra_addresses': ExtraAddressFilter.operators,
            'protocols': ProtocolFilter.operators,
            'zone': ('icontains', 'exact'),
        }

    @staticmethod
    def filter_cidrs(queryset, name, value):
        cidrs = serializers.CIDRListField(allow_empty=False).run_validation(value.split(','))
        return filter_assets_by_cidrs(queryset, cidrs)

    @staticmethod
    def filter_is_gateway(queryset, name, value):
        queryset = queryset.gateways(value)
        return queryset

    @staticmethod
    def filter_zone(queryset, name, value):
        if is_uuid(value):
            return queryset.filter(zone_id=value)
        else:
            return queryset.filter(zone__name__icontains=value)

    @staticmethod
    def filter_not_accessed_in_three_months(queryset, name, value):
        if not value:
            return queryset
        cutoff = timezone.now() - relativedelta(months=3)
        return queryset.filter(
            Q(date_last_login__lt=cutoff) |
            Q(date_last_login__isnull=True, date_created__lt=cutoff)
        )

    @staticmethod
    def filter_no_valid_permission(queryset, name, value):
        if not value:
            return queryset
        permissions = AssetPermissionUtil.get_permissions(
            AssetPermission.objects.values_list('id', flat=True)
        )
        resolver = AssetPermissionPermAssetUtil(permissions.values_list('id', flat=True))
        granted_assets = resolver.get_all_assets().values('id')
        # Root-node grants cover all assets in their org, including assets without
        # an explicit node relation when querying across organizations.
        granted_orgs = resolver.get_perm_nodes().filter(parent_key='').values('org_id')
        return queryset.exclude(Q(id__in=granted_assets) | Q(org_id__in=granted_orgs))


class BaseAssetViewSet(AssetTreeListViewSet):
    """
      API endpoint that allows Asset to be viewed or edited.
      """
    model = Asset
    _asset_page = False
    filterset_class = AssetFilterSet
    filter_labels = {'address': _('Primary address')}
    search_fields = ("name", "address", "extra_addresses", "comment")
    search_field_queries = {"extra_addresses": ExtraAddressFilter.contains}
    ordering_fields = (
        'name', 'address', 'connectivity', 'platform',
        'date_last_login', 'date_updated', 'date_created'
    )
    serializer_classes = (
        ("default", serializers.AssetSerializer),
        ("platform", serializers.PlatformSerializer),
        ("suggestion", serializers.MiniAssetSerializer),
        ("gateways", serializers.GatewaySerializer),
        ("accounts", AccountSerializer),
    )
    rbac_perms = (
        ("match", "assets.view_asset"),
        ("platform", "assets.view_platform"),
        ("gateways", "assets.view_gateway"),
        ("accounts", "assets.view_account"),
        ("spec_info", "assets.view_asset"),
        ("gathered_info", "assets.view_asset"),
        ("sync_platform_protocols", "assets.change_asset"),
    )
    extra_filter_backends = [
        IpInFilterBackend, NodeFilterBackend, AttrRulesFilterBackend
    ]

    def perform_destroy(self, instance):
        instance.accounts.update(su_from_id=None)
        instance.delete()

    def list(self, request: Request, *args: object, **kwargs: object) -> Response:
        if self.filterset_class is AssetFilterSet and get_name_option(request) == 'protocols':
            self.page_no_limit = True
            queryset = self.filter_queryset(self.get_queryset())
            if not isinstance(queryset, QuerySet):
                return Response({'results': []})
            return Response({'results': ProtocolFilter.options(queryset, request)})
        return super().list(request, *args, **kwargs)

    def get_queryset(self):
        queryset = super().get_queryset()
        if queryset.model.__name__ != 'Asset':
            queryset = queryset.select_related('asset_ptr')
        return queryset

    def get_serializer_class(self) -> type:
        if self._asset_page:
            return AssetPageSerializer
        cls = super().get_serializer_class()
        if self.action == "retrieve":
            name = cls.__name__.replace("Serializer", "DetailSerializer")
            retrieve_cls = type(name, (serializers.DetailMixin, cls), {})
            return retrieve_cls
        return cls

    def _can_use_asset_page(self, queryset: QuerySet) -> bool:
        renderer = getattr(self.request, 'accepted_renderer', None)
        if (
            self.model is not Asset or self.action != 'list' or self.request.method != 'GET'
            or self.request.query_params.get('format') or not self.request.query_params.get('limit')
            or getattr(renderer, 'format', None) != 'json'
            or not isinstance(self.paginator, LimitOffsetPagination) or not self.paginator.get_limit(self.request)
            or self.get_serializer_class() is not serializers.AssetSerializer
            or not isinstance(queryset, QuerySet) or hasattr(queryset, 'custom')
        ):
            return False
        query = queryset.query
        return not (query.combinator or query.group_by or query.distinct or query.select_related)

    def paginate_queryset(self, queryset: QuerySet) -> list | None:
        # Keep QuerySetMixin's second, organization-scoped read and its ordering.
        self._asset_page = self._can_use_asset_page(queryset)
        if self._asset_page:
            queryset = queryset.only('id', 'org_id')
        page = super().paginate_queryset(queryset)
        if page and not self._asset_page:
            page = Asset.compute_all_accounts_amount(page)
        return page

    def setup_eager_loading(self, queryset: QuerySet, is_paginated: bool = False) -> QuerySet | list:
        if self.page_no_limit and get_name_option(self.request) == 'protocols':
            return queryset
        if is_paginated and self._asset_page:
            fields = None
            if any(key in self.request.query_params for key in ('fields', 'fields!', 'fields_size')):
                # Use DRF's resolved fields so exclusions and size presets still apply.
                serializer = self.get_serializer()
                if isinstance(serializer, AssetPageSerializer):
                    fields = set(serializer.fields)
            return AssetPageSerializer.load_page(queryset, fields)
        return super().setup_eager_loading(queryset, is_paginated=is_paginated)

    def create(self, request, *args, **kwargs):
        if request.path.find('/api/v1/assets/assets/') > -1:
            error = gettext(
                'Cannot create asset directly, you should create a host or other'
            )
            return Response({'error': error}, status=400)

        with tmp_to_root_org():
            asset_count = Asset.objects.order_by().count()

        if not settings.XPACK_LICENSE_IS_VALID and asset_count >= 5000:
            error = gettext('The number of assets exceeds the limit of 5000')
            return Response({'error': error}, status=400)

        if settings.XPACK_LICENSE_IS_VALID:
            license_asset_limit = get_license_asset_limit()
            if asset_count >= license_asset_limit:
                error = gettext('The number of assets exceeds the license limit')
                return Response({'error': error}, status=400)

        return super().create(request, *args, **kwargs)


class AssetViewSet(SuggestionMixin, BaseAssetViewSet):
    # Core rejects direct creation on /assets/assets/; use a typed asset API.
    chat_ai_excluded_actions = ('create',)

    @extend_schema(
        request=serializers.AssetProtocolOptionsSerializer,
        responses=serializers.ProtocolSerializer(many=True),
        filters=False,
    )
    @action(
        methods=['post'], detail=False, url_path='protocol-options',
        permission_classes=[IsValidUser], pagination_class=None,
    )
    def protocol_options(self, request: Request) -> Response:
        serializer = serializers.AssetProtocolOptionsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        scope = serializer.validated_data
        options = ProtocolName.protocols()
        user = request.user
        if (not (scope['assets'] or scope['nodes'])
                or not isinstance(user, User) or not user.has_perm('assets.view_asset')):
            return Response([p for p in options if p['value'] != ProtocolName.svnc])
        selected = Q(pk__in=scope['assets'])
        if scope['nodes']:
            nodes = Node.objects.filter(pk__in=scope['nodes'])
            selected |= Q(pk__in=Node.get_nodes_all_assets(*nodes))
        has_svnc = self.get_queryset().filter(selected, protocols__name=ProtocolName.svnc).exists()
        return Response([p for p in options if p['value'] != ProtocolName.svnc or has_svnc])

    @action(methods=["GET"], detail=True, url_path="platform")
    def platform(self, *args, **kwargs):
        asset = super().get_object()
        serializer = super().get_serializer(instance=asset.platform)
        return Response(serializer.data)

    @action(methods=["GET"], detail=True, url_path="gateways")
    def gateways(self, *args, **kwargs):
        asset = self.get_object()
        if not asset.zone:
            gateways = Gateway.objects.none()
        else:
            gateways = asset.zone.gateways
        return self.get_paginated_response_from_queryset(gateways)

    @extend_schema(request=serializers.SyncPlatformProtocolsSerializer, responses={200: None})
    @action(methods=['post'], detail=False, url_path='sync-platform-protocols')
    def sync_platform_protocols(self, request, *args, **kwargs):
        serializer = serializers.SyncPlatformProtocolsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        platform = get_object_or_404(Platform, pk=serializer.validated_data['platform_id'])
        with transaction.atomic():
            assets = platform.assets.all()
            svnc = None
            if Platform.supports_svnc(platform.category, platform.type):
                svnc = platform.protocols.filter(name='svnc').first()
            preserved = [CLICKHOUSE_HTTP_PROTOCOL]
            if svnc:
                assets = assets.select_for_update().order_by('pk')
                preserved.append('svnc')
            asset_ids = list(assets.values_list('pk', flat=True))
            protocols = Protocol.objects.filter(asset_id__in=asset_ids)
            protocols.exclude(name__in=preserved).delete()

            platform_protocols = platform.protocols.exclude(name='svnc').values_list('name', 'port')
            objs = [
                Protocol(name=name, port=port, asset_id=aid)
                for name, port in platform_protocols for aid in asset_ids
            ]
            if svnc and svnc.auto_assign_to_assets:
                configured = protocols.filter(name='svnc').values_list('asset_id', flat=True)
                objs.extend(
                    Protocol(name='svnc', port=svnc.port, asset_id=aid)
                    for aid in set(asset_ids).difference(configured)
                )
            Protocol.objects.bulk_create(objs)
        return Response(status=status.HTTP_200_OK)

    def filter_bulk_update_data(self):
        bulk_data = []
        skip_assets = []
        for data in self.request.data:
            pk = data.get('id')
            platform = data.get('platform')
            if not platform:
                bulk_data.append(data)
                continue
            asset = get_object_or_404(Asset, pk=pk)
            platform = get_object_or_404(Platform, **platform)
            if platform.type == asset.type:
                bulk_data.append(data)
                continue
            skip_assets.append(asset)
        return bulk_data, skip_assets

    def bulk_update(self, request, *args, **kwargs):
        bulk_data, skip_assets = self.filter_bulk_update_data()
        request._full_data = bulk_data
        response = super().bulk_update(request, *args, **kwargs)
        if response.status_code == HTTP_200_OK and skip_assets:
            user = request.user
            BulkUpdatePlatformSkipAssetUserMsg(user, skip_assets).publish()
        return response


class AssetsTaskMixin:
    def perform_assets_task(self, serializer: serializers.AssetsTaskSerializer) -> AsyncResult:
        data = serializer.validated_data
        assets = data.get("assets", [])

        if data["action"] == "refresh":
            task = update_assets_hardware_info_manual(assets)
        else:
            asset = assets[0]
            if not asset.auto_config['ansible_enabled'] or \
                    not asset.auto_config['ping_enabled']:
                raise NotSupportedTemporarilyError()
            task = test_assets_connectivity_manual(assets, serializer.recipient_ids)
        return task

    def perform_create(self, serializer):
        task = self.perform_assets_task(serializer)
        self.set_task_to_serializer_data(serializer, task)

    def set_task_to_serializer_data(self, serializer, task):
        data = getattr(serializer, "_data", {})
        data["task"] = task.id
        setattr(serializer, "_data", data)


class AssetTaskCreateApi(AssetsTaskMixin, generics.CreateAPIView):
    model = Asset
    serializer_class = serializers.AssetTaskSerializer

    def create(self, request, *args, **kwargs):
        pk = self.kwargs.get("pk")
        request.data["asset"] = pk
        request.data["assets"] = [pk]
        return super().create(request, *args, **kwargs)

    def check_permissions(self, request):
        action_perm_require = {
            "refresh": "assets.refresh_assethardwareinfo",
            "push_account": "accounts.push_account",
            "test": "assets.test_assetconnectivity",
            "test_account": "accounts.verify_account",
        }
        _action = request.data.get("action")
        perm_required = action_perm_require.get(_action)
        has = self.request.user.has_perm(perm_required)

        if not has:
            self.permission_denied(request)

    @staticmethod
    def perform_asset_task(serializer):
        data = serializer.validated_data
        if data["action"] not in ["push_account", "test_account"]:
            return

        asset = data["asset"]
        accounts = data.get("accounts")
        if not accounts:
            accounts = asset.accounts.all()

        account_ids = accounts.values_list('id', flat=True)
        account_ids = [str(_id) for _id in account_ids]
        if action == "push_account":
            task = push_accounts_to_assets_task.delay(account_ids)
        elif action == "test_account":
            task = verify_accounts_connectivity_task.delay(account_ids)
        else:
            task = None
        return task

    def perform_create(self, serializer):
        task = self.perform_asset_task(serializer)
        if not task:
            task = self.perform_assets_task(serializer)
        self.set_task_to_serializer_data(serializer, task)


class AssetsTaskCreateApi(AssetsTaskMixin, generics.CreateAPIView):
    model = Asset
    serializer_class = serializers.AssetsTaskSerializer

    def check_permissions(self, request):
        action_perm_require = {
            "refresh": "assets.refresh_assethardwareinfo",
            "test": "assets.test_assetconnectivity",
        }
        _action = request.data.get("action")
        perm_required = action_perm_require.get(_action)
        has = self.request.user.has_perm(perm_required)
        if not has:
            self.permission_denied(request)
