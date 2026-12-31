from rest_framework.generics import ListAPIView
from rest_framework.request import Request
from rest_framework.response import Response

from assets import serializers
from assets.const import Protocol
from common.drf.suggestions import is_option_request, option_limit, option_search
from common.permissions import IsValidUser

__all__ = ['ProtocolListApi']


class ProtocolListApi(ListAPIView):
    chat_ai_required_permissions = ()
    serializer_class = serializers.ProtocolSerializer
    permission_classes = (IsValidUser,)

    def list(self, request: Request, *args: object, **kwargs: object) -> Response:
        if is_option_request(request):
            if request.query_params['name_options'] != 'protocol':
                return Response({'results': []})
            options = Protocol.protocols(keyword=option_search(request), limit=option_limit(request))
            return Response({'results': options})
        return super().list(request, *args, **kwargs)

    def get_queryset(self):
        return list(Protocol.protocols())

    def filter_queryset(self, queryset):
        search = self.request.query_params.get("search", "").lower().strip()
        if not search:
            return queryset
        queryset = [
            p for p in queryset
            if search in p['label'].lower() or search in p['value'].lower()
        ]
        return queryset
