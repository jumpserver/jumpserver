from rest_framework.request import Request
from rest_framework.response import Response

from assets.api import SerializeToTreeNodeMixin
from common.utils import get_logger
from perms.utils import TREE_COUNTS_HEADER

from ..nodes import (
    BaseUserPermedNodesApi,
    UserAllPermedNodesApi,
    UserPermedNodeChildrenApi,
)

logger = get_logger(__name__)

__all__ = [
    'UserAllPermedNodesAsTreeApi',
    'UserPermedNodeChildrenAsTreeApi',
]


class NodeTreeMixin(SerializeToTreeNodeMixin):
    filter_queryset: callable
    get_queryset: callable

    def list(self, request: Request, *args: object, **kwargs: object) -> Response:
        nodes = list(self.filter_queryset(self.get_queryset()))
        if isinstance(self, BaseUserPermedNodesApi) and TREE_COUNTS_HEADER not in self.headers:
            self.set_authorized_counts(nodes)
        data = self.serialize_nodes(nodes, with_asset_amount=True)
        return Response(data)


class UserAllPermedNodesAsTreeApi(NodeTreeMixin, UserAllPermedNodesApi):
    """ 用户 '授权的节点' 作为树 """
    pass


class UserPermedNodeChildrenAsTreeApi(NodeTreeMixin, UserPermedNodeChildrenApi):
    """ 用户授权的节点下的子节点树 """
    pass


