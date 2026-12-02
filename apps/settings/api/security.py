from uuid import uuid4

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse
from django.utils.translation import gettext as _
from drf_spectacular.utils import extend_schema
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.generics import ListAPIView, CreateAPIView
from rest_framework.parsers import JSONParser
from rest_framework.renderers import JSONRenderer
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework_bulk.generics import BulkModelViewSet

from common.api.action import RenderToJsonMixin
from common.drf.filters import IDSpmFilterBackend
from users.utils import LoginIpBlockUtil
from ..models import LeakPasswords
from ..serializers import (
    SecurityBlockIPSerializer, SecurityUnlockIPSerializer,
    SecurityUnlockIPResultSerializer, LeakPasswordPSerializer,
)
from ..serializers.weak_passwords import WeakPasswordImportErrorReportSerializer
from ..weak_passwords import render_import_errors


class BlockIPSecurityAPI(ListAPIView):
    serializer_class = SecurityBlockIPSerializer
    rbac_perms = {
        'GET': 'settings.change_security',
        'unlock': 'settings.change_security',
    }

    @staticmethod
    def get_ips():
        ips = []
        prefix = LoginIpBlockUtil.BLOCK_KEY_TMPL.replace('{}', '')
        keys = cache.keys(f'{prefix}*')
        for key in keys:
            ips.append(key.replace(prefix, ''))

        white_list = settings.SECURITY_LOGIN_IP_WHITE_LIST
        ips = list(set(ips) - set(white_list))
        ips = [ip for ip in ips if ip != '*']
        return ips

    def get_page_offset_and_limit(self):
        get_params = self.request.GET
        offset = get_params.get('offset', 0)
        limit = get_params.get('limit', 15)
        return int(offset), int(limit)

    def list(self, request, *args, **kwargs):
        ips = self.get_ips()
        # offset, limit = self.get_page_offset_and_limit()
        # slice_ips = ips[offset:offset + limit]
        data = [{'id': str(uuid4()), 'ip': ip} for ip in ips]
        ser = self.get_serializer(data, many=True)
        data = {'count': len(ips), 'results': ser.data}
        return Response(data=data, status=200)


class UnlockIPSecurityAPI(CreateAPIView):
    serializer_class = SecurityUnlockIPSerializer
    rbac_perms = {
        'POST': 'settings.change_security',
    }

    @extend_schema(
        description='Unlock a single ip or a non-empty ips list. Supply exactly one of these fields.',
        responses={200: SecurityUnlockIPResultSerializer},
    )
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        ips = data['ips'] if 'ips' in data else [data['ip']]
        for ip in ips:
            LoginIpBlockUtil(ip).clean_block_if_need()
        return Response({'ips': ips}, status=200)


class LeakPasswordViewSet(BulkModelViewSet, RenderToJsonMixin):
    serializer_class = LeakPasswordPSerializer
    model = LeakPasswords
    rbac_perms = {
        '*': 'settings.change_security'
    }
    queryset = LeakPasswords.objects.none()
    search_fields = ['password']

    def handle_exception(self, exc):
        response = super().handle_exception(exc)
        if isinstance(exc, ValidationError) and isinstance(exc.detail, list):
            # Keep indexed field messages, but expose uniqueness independently
            # of their translation so importers can count duplicates separately.
            codes = exc.get_codes()
            for item, item_codes in zip(response.data, codes):
                if (
                    isinstance(item, dict) and isinstance(item_codes, dict)
                    and set(item_codes) == {'password'}
                    and item_codes['password']
                    and all(code == 'unique' for code in item_codes['password'])
                ):
                    item['code'] = 'unique'
        return response

    @action(methods=['post', 'put'], detail=False, url_path='render-to-json')
    def render_to_json(self, request: Request, *args: object, **kwargs: object) -> Response:
        rows = request.data
        if (
            not isinstance(rows, (list, tuple)) or not rows
            or not all(isinstance(row, dict) and 'password' in row for row in rows)
        ):
            raise ValidationError(_('Request file format may be wrong'))
        # Failed-import reports include row numbers and reasons. Only passwords
        # are importable; auxiliary columns must not enter validation or writes.
        pairs = getattr(request, 'jms_context', {}).get('column_title_field_pairs', ())
        return Response({
            'title': [(title, field) for title, field in pairs if field == 'password'],
            'data': [{'password': row['password']} for row in rows],
        })

    @action(
        methods=['post'], detail=False, url_path='import-errors',
        serializer_class=WeakPasswordImportErrorReportSerializer,
        parser_classes=[JSONParser], renderer_classes=[JSONRenderer],
    )
    def import_errors(self, request: Request, *args: object, **kwargs: object) -> HttpResponse:
        serializer = WeakPasswordImportErrorReportSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # This report contains client-supplied failed input only. It does not
        # query the dictionary or change its existing export limits.
        file_format = serializer.validated_data['format']
        content = render_import_errors(serializer.validated_data['rows'], file_format)
        content_types = {
            'csv': 'text/csv; charset=utf-8',
            'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        }
        response = HttpResponse(
            content, content_type=content_types[file_format],
        )
        response['Content-Disposition'] = (
            f'attachment; filename="weak-password-import-errors.{file_format}"'
        )
        return response

    def get_object(self):
        pk = self.kwargs.get('pk')
        if pk:
            return self.get_queryset().get(id=pk)
        return super().get_object()

    def get_queryset(self):
        return LeakPasswords.objects.using('sqlite').all()

    def allow_bulk_destroy(self, qs, filtered):
        return True

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        queryset = IDSpmFilterBackend().filter_queryset(self.request, queryset, self)
        return queryset
