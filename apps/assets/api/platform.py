import os
import shutil

from django.core.files.storage import default_storage
from django.db.models import Subquery, OuterRef, Count, Q, QuerySet, Value
from django.db.models.functions import Coalesce
from django.utils.translation import gettext, gettext_lazy as _
from django_filters import rest_framework as filters
from rest_framework import generics
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import ValidationError

from assets.automations.methods import automation_params_serializer
from assets.const import AllTypes, Category
from assets.filters import ProtocolFilter, get_name_option
from assets.icons import PLATFORM_ICONS, icon_url
from assets.models import (
    Platform, PlatformPackage, Node, Asset, PlatformProtocol, PlatformAutomation,
)
from assets.serializers import (
    PlatformSerializer, PlatformProtocolSerializer, PlatformProtocolCreateSerializer, PlatformListSerializer,
)
from assets.utils.platform_package import (
    locate_package_root,
)
from common.api import JMSModelViewSet
from common.drf.suggestions import option_limit, option_search
from common.permissions import IsValidUser
from common.serializers import GroupedChoiceSerializer, FileSerializer
from common.utils.zip import safe_extract_zip
from rbac.models import RoleBinding

__all__ = ['AssetPlatformViewSet', 'PlatformAutomationMethodsApi', 'PlatformProtocolViewSet']


def _check_platform_editable(platform):
    if platform.internal:
        raise PermissionDenied({"detail": gettext("Internal platform")})


class PlatformFilter(filters.FilterSet):
    protocols = ProtocolFilter()
    protocols__exact = ProtocolFilter(exact=True)
    name__startswith = filters.CharFilter(
        field_name='name', lookup_expr='istartswith',
        label=_('Name starts with')
    )

    class Meta:
        model = Platform
        fields = ['name', 'name__startswith', 'category', 'type', 'protocols']
        fields_operator = {
            'name__startswith': ('startswith',),
            'protocols': ProtocolFilter.operators,
        }


class AssetPlatformViewSet(JMSModelViewSet):
    # RBAC can reject a request without resolving dynamic platform types.
    perm_model = Platform
    queryset = Platform.objects.all()
    serializer_classes = {
        'default': PlatformSerializer,
        'list': PlatformListSerializer,
        'categories': GroupedChoiceSerializer,
        'upload': FileSerializer,
    }
    filterset_class = PlatformFilter
    search_fields = ['name']
    ordering = ['-internal', 'name']
    rbac_perms = {
        'icons': 'assets.add_platform | assets.change_platform',
        'categories': 'assets.view_platform',
        'type_constraints': 'assets.view_platform',
        'ops_methods': 'assets.view_platform',
        'filter_nodes_assets': 'assets.view_platform',
        'upload': 'assets.add_platform',
    }
    page_no_limit = True

    def list(self, request: Request, *args: object, **kwargs: object) -> Response:
        option = get_name_option(request)
        if option in ('protocols', 'category', 'type'):
            queryset = self.filter_queryset(self.get_queryset())
            if not isinstance(queryset, QuerySet):
                return Response({'results': []})
            if option == 'protocols':
                return Response({'results': ProtocolFilter.options(queryset, request)})
            return self._choice_options(queryset, request, option)
        return super().list(request, *args, **kwargs)

    @staticmethod
    def _choice_options(queryset: QuerySet[Platform], request: Request, field: str) -> Response:
        # Use static labels plus the actual scoped values, without constructing
        # platform constraints or fetching full definitions for each result.
        labels = dict(Category.choices) if field == 'category' else {
            value: label for _, types in AllTypes.category_types() for value, label in types.choices
        }
        if keyword := option_search(request).casefold():
            aliases = [key for key, label in labels.items() if keyword in str(label).casefold()]
            queryset = queryset.filter(Q(**{f'{field}__icontains': keyword}) | Q(**{f'{field}__in': aliases}))
        values = queryset.order_by(field).values_list(field, flat=True).distinct()[:option_limit(request)]
        return Response({'results': [{'value': key, 'label': labels.get(key, key)} for key in values]})

    @action(methods=['get'], detail=False)
    def icons(self, request, *args, **kwargs):
        default = Platform(
            category=request.query_params.get('category', 'host'),
            type=request.query_params.get('type', 'linux'),
        )
        return Response([{
            'value': '', 'label': gettext('Default'), 'icon_url': default.default_icon_url,
        }] + [
            {'value': key, 'label': label, 'icon_url': icon_url(key)}
            for key, (label, _) in PLATFORM_ICONS.items()
        ])

    def get_queryset(self):
        # 因为没有走分页逻辑，所以需要这里 prefetch
        asset_count_subquery = (
            Asset.objects.filter(platform=OuterRef('pk'))
            .values('platform')
            .annotate(count=Count('id'))
            .values('count')
        )
        queryset = (
            super().get_queryset()
            .annotate(assets_amount=Coalesce(Subquery(asset_count_subquery), Value(0)))
            .select_related('package')
            .prefetch_related('protocols', 'automation')
        )
        queryset = queryset.filter(type__in=AllTypes.get_types_values())
        return queryset

    def get_object(self):
        pk = self.kwargs.get('pk', '')
        if pk.isnumeric():
            return super().get_object()
        return self.get_queryset().get(name=pk)

    def perform_create(self, serializer):
        clone_from = self.request.query_params.get('clone_from')
        source = None
        if clone_from:
            source = Platform.objects.filter(pk=clone_from).first()
            if source is None:
                raise ValidationError({'clone_from': _('Invalid platform')})
            category = serializer.validated_data.get('category')
            tp = serializer.validated_data.get('type')
            if (category, tp) != (source.category, source.type):
                raise ValidationError({
                    'clone_from': _('The cloned platform category and type must match the source')
                })

        defaults = {'icon': source.resolved_icon} if source and 'icon' not in serializer.validated_data else {}
        if source and 'icon' not in serializer.validated_data and 'icon_file' not in serializer.validated_data:
            defaults['icon_file'] = source.icon_file.name
        platform = serializer.save(**defaults)
        if source and source.package_id:
            platform.package = source.package
            platform.save(update_fields=['package'])


    def check_permissions(self, request):
        if self.action == 'list' and RoleBinding.is_org_admin(request.user):
            return True
        else:
            return super().check_permissions(request)

    def check_object_permissions(self, request, obj):
        if request.method.lower() in ['delete', 'put', 'patch']:
            _check_platform_editable(obj)
        return super().check_object_permissions(request, obj)

    @action(methods=['post'], detail=False, url_path='filter-nodes-assets')
    def filter_nodes_assets(self, request, *args, **kwargs):
        node_ids = request.data.get('node_ids', [])
        asset_ids = set(request.data.get('asset_ids', []))
        platform_ids = set(request.data.get('platform_ids', []))

        if node_ids:
            nodes = Node.objects.filter(id__in=node_ids)
            node_asset_ids = Node.get_nodes_all_assets(*nodes).values_list('id', flat=True)
            asset_ids |= set(node_asset_ids)

        if asset_ids:
            _platform_ids = Asset.objects \
                .filter(id__in=set(asset_ids)) \
                .values_list('platform_id', flat=True)
            platform_ids |= set(_platform_ids)
        platforms = Platform.objects.filter(id__in=platform_ids)
        serializer = self.get_serializer(platforms, many=True)
        return Response(serializer.data)

    @action(methods=['post'], detail=False)
    def upload(self, request, *args, **kwargs):
        input_serializer = FileSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)

        file = input_serializer.validated_data['file']
        save_to = 'platforms/{}'.format(file.name + '.tmp.zip')
        if default_storage.exists(save_to):
            default_storage.delete(save_to)
        rel_path = default_storage.save(save_to, file)
        path = default_storage.path(rel_path)
        extract_to = default_storage.path('platforms/{}.tmp'.format(file.name))

        if os.path.exists(extract_to):
            shutil.rmtree(extract_to)

        try:
            try:
                safe_extract_zip(path, extract_to)
            except RuntimeError as e:
                raise ValidationError({'error': 'Invalid zip file: {}'.format(e)})

            tmp_dir = locate_package_root(extract_to, file.name, 'platform.yml')
            data = PlatformPackage.validate(tmp_dir)
            if not data:
                raise ValidationError({'error': gettext('Missing platform.yml in package')})
            name = data['name']
            instance = Platform.objects.filter(name=name).first()
            platform = PlatformPackage.sync_platform(
                tmp_dir, instance=instance, created_by='PlatformPackageUpload'
            )
            package = platform.package
            if package is None:
                package = PlatformPackage.objects.create(name=platform.name)
                platform.package = package
                platform.save(update_fields=['package'])
            package.persist(tmp_dir)
            AllTypes.reload_automation_methods()
            output_serializer = PlatformSerializer(platform, context=self.get_serializer_context())
            return Response(output_serializer.data, status=201)
        finally:
            if default_storage.exists(rel_path):
                default_storage.delete(rel_path)
            if os.path.exists(extract_to):
                shutil.rmtree(extract_to)


class PlatformProtocolViewSet(JMSModelViewSet):
    queryset = PlatformProtocol.objects.all()
    serializer_classes = {
        'post': PlatformProtocolCreateSerializer,
        'default': PlatformProtocolSerializer,
    }
    filterset_fields = ['name', 'platform__name']
    rbac_perms = {
        'create': 'assets.change_platform',
        'update': 'assets.change_platform',
        'partial_update': 'assets.change_platform',
        'destroy': 'assets.change_platform',
        '*': 'assets.add_platform',
    }

    def check_object_permissions(self, request: Request, obj: PlatformProtocol) -> None:
        if request.method in ('PUT', 'PATCH', 'DELETE'):
            _check_platform_editable(obj.platform)
        super().check_object_permissions(request, obj)

    def perform_create(self, serializer):
        _check_platform_editable(serializer.validated_data['platform'])
        super().perform_create(serializer)


class PlatformAutomationMethodsApi(generics.ListAPIView):
    queryset = PlatformAutomation.objects.none()
    rbac_perms = {
        'GET': 'assets.view_platform'
    }

    @staticmethod
    def automation_methods():
        return AllTypes.get_automation_methods()

    def generate_serializer_fields(self) -> dict[str, serializers.Serializer | None]:
        fields = {}
        for method in self.automation_methods():
            serializer = automation_params_serializer(method)
            style = {'merge_platform_params': True} if method.get('merge_platform_params') else {}
            fields[method['id']] = serializer(label=method['name'], style=style) if serializer else None
        return fields

    def get_serializer_class(self):
        fields = self.generate_serializer_fields()
        serializer_name = 'AutomationMethodsSerializer'
        return type(serializer_name, (serializers.Serializer,), fields)

    def list(self, request, *args, **kwargs):
        data = self.generate_serializer_fields()
        serializer = self.get_serializer(data)
        return Response(serializer.data)
