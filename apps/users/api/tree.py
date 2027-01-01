from typing import Any

from drf_spectacular.utils import extend_schema
from rest_framework import generics
from rest_framework.request import Request
from rest_framework.response import Response

from users.serializers import UserGroupTreeQuerySerializer
from users.tree import UserGroupTree


__all__ = ['UserGroupTreeApi']


class UserGroupTreeApi(generics.GenericAPIView):
    serializer_class = UserGroupTreeQuerySerializer
    rbac_perms = {
        'GET': 'perms.view_assetpermission',
    }

    @extend_schema(parameters=[UserGroupTreeQuerySerializer])
    def get(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        serializer = self.get_serializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        tree = UserGroupTree()

        if data.get('search'):
            nodes = tree.search(
                data['search'], order=data['order'], limit=data['limit'], display=data['display'],
            )
        elif data.get('parent_type'):
            nodes = tree.children(
                data['parent_type'], data['parent_id'], data['order'],
                data['limit'], data['offset'], display=data['display'],
            )
        else:
            nodes = tree.root()
        return Response(nodes)
