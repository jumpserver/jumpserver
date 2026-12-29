from django.conf import settings
from rest_framework.request import Request
from rest_framework.response import Response

from assets.api import SerializeToTreeNodeMixin
from assets.models import Asset
from common.utils import get_logger
from ..assets import UserAllPermedAssetsApi

logger = get_logger(__name__)

__all__ = [
    'UserAllPermedAssetsAsTreeApi',
    'UserUngroupAssetsAsTreeApi',
]


class AssetTreeMixin(SerializeToTreeNodeMixin):
    """ 将资产序列化成树节点的结构返回 """
    filter_suggestions = False
    filter_queryset: callable
    get_queryset: callable

    def get_asset_custom_value_user(self):
        return self.user

    def list(self, request: Request, *args: object, **kwargs: object) -> Response:
        assets = self.filter_queryset(self.get_queryset())
        # Search may rebuild the queryset. Strip the list-only loads afterwards.
        # serialize_assets batches platform, SFTP and alias lookups itself.
        assets = assets.prefetch_related(None).only(
            'id', 'org_id', 'name', 'address', 'comment', 'platform', 'is_active',
        )
        if request.query_params.get('search'):
            """ 限制返回数量, 搜索的条件不精准时，会返回大量的无意义数据 """
            assets = assets[:999]
        data = self.serialize_assets(assets, 'root')
        return Response(data=data)


class UserAllPermedAssetsAsTreeApi(AssetTreeMixin, UserAllPermedAssetsApi):
    """ 用户 '直接授权的资产' 作为树 """
    pass


class UserUngroupAssetsAsTreeApi(UserAllPermedAssetsAsTreeApi):
    """ 用户 '未分组节点的资产(直接授权的资产)' 作为树 """

    def get_assets(self):
        if settings.PERM_SINGLE_ASSET_TO_UNGROUP_NODE:
            return super().get_assets()
        return Asset.objects.none()
