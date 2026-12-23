# -*- coding: utf-8 -*-
#
import abc
from typing import Any

from django.db.models import QuerySet
from rest_framework.generics import ListAPIView
from rest_framework.serializers import BaseSerializer

from assets.models import Node
from common.utils import get_logger, lazyproperty
from common.utils.http import is_true
from perms import serializers
from perms.models import PermNode
from perms.utils import TREE_COUNTS_HEADER, UserPermNodeUtil, get_authorization_node_counts
from perms.utils.user_perm import UserPermAssetUtil, node_tree_scope
from .mixin import SelfOrPKUserMixin

logger = get_logger(__name__)

__all__ = [
    'UserAllPermedNodesApi',
    'UserPermedNodeChildrenApi',
]


class BaseUserPermedNodesApi(SelfOrPKUserMixin, ListAPIView):
    serializer_class = serializers.NodePermedSerializer
    # RBAC already knows the model. get_queryset() can build the entire tree.
    perm_model = Node

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False):
            return Node.objects.none()
        return self.get_nodes()

    @abc.abstractmethod
    def get_nodes(self):
        return []

    @lazyproperty
    def query_node_util(self):
        return UserPermNodeUtil(self.user)

    def set_authorized_counts(
        self, nodes: list[PermNode], asset_util: UserPermAssetUtil | None = None,
    ) -> None:
        # Favorites and ungrouped nodes already carry their own counts.
        special = {PermNode.UNGROUPED_NODE_KEY, PermNode.FAVORITE_NODE_KEY}
        paths = {n.key: (n.id, n.org_id) for n in nodes if n.key not in special}
        amounts = get_authorization_node_counts(self.query_node_util.user, paths, asset_util)
        for node in nodes:
            if node.key in paths:
                node.assets_amount = amounts[str(node.id)]
        self.headers[TREE_COUNTS_HEADER] = '1'


class UserAllPermedNodesApi(BaseUserPermedNodesApi):
    """用户授权的节点。

    include_favorites=false 可跳过收藏节点。include_asset_count=true 返回用户在每个
    节点下可见的去重资产数，响应头 X-JMS-TREE-COUNTS 为 1 时生效。
    """

    def get_nodes(self) -> list[PermNode]:
        params = self.request.query_params
        util = self.query_node_util
        nodes = util.get_whole_tree_nodes(include_favorites=is_true(params.get('include_favorites', True)))
        search = params.get('search', '').strip().casefold()
        if search:
            nodes = [node for node in nodes if search in node.full_value.casefold()]
        if is_true(params.get('include_asset_count')):
            self.set_authorized_counts(nodes, util.asset_util)
        return nodes


class UserPermedNodeChildrenApi(BaseUserPermedNodesApi):
    """ 用户授权的节点下的子节点 """

    def get_nodes(self) -> QuerySet[PermNode] | list[PermNode]:
        key = self.request.query_params.get('key')
        with node_tree_scope(key) as valid_parent:
            if not valid_parent:
                return PermNode.objects.none()
            return self.query_node_util.get_node_children(key)

    def get_serializer(self, *args: Any, **kwargs: Any) -> BaseSerializer:
        # DRF has already filtered and paginated the requested children.
        if len(args) == 1 and kwargs.get('many'):
            nodes = list(args[0])
            self.set_authorized_counts(nodes)
            args = (nodes,)
        return super().get_serializer(*args, **kwargs)
