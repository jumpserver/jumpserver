# -*- coding: utf-8 -*-
#
import itertools

from rest_framework import generics
from rest_framework.exceptions import NotFound
from rest_framework.request import Request
from rest_framework.views import Response

from assets.models import Asset
from common.drf.filters import AttrRulesFilterBackend
from common.drf.suggestions import is_option_request, option_limit, option_search
from common.permissions import IsValidUser
from common.utils import distinct, get_request_os, is_true, is_uuid
from terminal import serializers
from terminal.connect_methods import ConnectMethodUtil, NativeClient
from users.models import User

__all__ = ['ConnectMethodListApi']


class ConnectMethodListApi(generics.ListAPIView):
    serializer_class = serializers.ConnectMethodSerializer
    permission_classes = [IsValidUser]

    def get_queryset(self):
        os = self.request.query_params.get('os') or get_request_os(self.request)
        flat = self.request.query_params.get('flat')
        if is_true(flat):
            queryset = ConnectMethodUtil.get_filtered_protocols_connect_methods(os)
            queryset = itertools.chain.from_iterable(queryset.values())
            queryset = distinct(queryset, key=lambda x: x['value'])
        else:
            asset = None
            asset_id = self.request.query_params.get('asset_id')
            if asset_id:
                if not is_uuid(asset_id):
                    raise NotFound()
                asset = Asset.objects.filter(id=asset_id).first()
                if asset is None:
                    raise NotFound()
            queryset = ConnectMethodUtil.get_user_allowed_connect_methods(
                os, self.request.user, asset
            )
        return queryset

    def list(self, request: Request, *args: object, **kwargs: object) -> Response:
        params = request.query_params
        if is_option_request(request):
            if params['name_options'] != 'methods' or not is_true(params.get('flat')):
                return Response({'results': []})
            keyword = option_search(request).casefold()
            options = (
                {'label': method['label'], 'value': method['value']}
                for method in self.get_queryset()
                if keyword in str(method['label']).casefold() or keyword in method['value'].casefold()
            )
            return Response({'results': list(itertools.islice(options, option_limit(request)))})
        queryset = self.get_queryset()
        if is_true(params.get('flat')) and is_true(params.get('acl_options')):
            search = params.get('search', '').strip().lower()
            include_jumpvnc = (params.get('selected') == NativeClient.svnc_client
                               or search in ('svnc', 'jumpvnc'))
            user = request.user
            if (not include_jumpvnc and params.get('attr_rules')
                    and isinstance(user, User) and user.has_perm('assets.view_asset')):
                filters = AttrRulesFilterBackend()
                scope = filters.json_base64_to_dict(params['attr_rules'])
                assets = Asset.objects.filter(protocols__name='svnc')
                include_jumpvnc = filters.filter_queryset_by_attr_rules(scope, assets).exists()
            if not include_jumpvnc:
                queryset = [method for method in queryset if method['value'] != NativeClient.svnc_client]
            if search:
                queryset = [method for method in queryset if search in
                            f"{method['label']} {method['value']}".lower()]
        return Response(queryset)
