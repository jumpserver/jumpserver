from typing import Any

from django.utils.translation import gettext as _
from rest_framework import serializers

from assets.serializers.node import NodeTreeQuerySerializer
from perms.utils.tree_metrics import DIRECT, EFFECTIVE, MAX_RESOURCES, TOTAL

__all__ = [
    'PermissionTreeMetricsQuerySerializer',
    'PermissionTreeMetricsResponseSerializer',
    'UserAuthorizationTreeQuerySerializer',
    'UserFavoriteTreeQuerySerializer',
    'UserAssetTreeMetricsQuerySerializer',
]


class PermissionTreeMetricItemSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=(
        'node', 'asset', 'organization', 'user_group', 'ungrouped_users', 'user',
    ))
    id = serializers.UUIDField()


class PermissionTreeMetricsQuerySerializer(serializers.Serializer):
    resources = PermissionTreeMetricItemSerializer(
        many=True, allow_empty=False
    )
    metric = serializers.ChoiceField(required=False, choices=(DIRECT, EFFECTIVE, 'direct', 'effective'))
    metrics = serializers.ListField(
        child=serializers.ChoiceField(choices=(DIRECT, EFFECTIVE, TOTAL)),
        allow_empty=False, max_length=3, required=False,
    )
    filters = serializers.DictField(required=False, default=dict)
    fresh = serializers.BooleanField(default=False)

    def validate_filters(self, filters: dict[str, Any]) -> dict[str, list[str]]:
        # Match the list's query string, including repeated keys.
        result = {}
        for key, raw in filters.items():
            if key in (
                'limit', 'offset', 'page', 'order', 'ordering', 'format',
                'permission_scope', 'permission_target', 'permission_target_id',
            ):
                continue
            values = raw if isinstance(raw, list) else [raw]
            if any(isinstance(value, (dict, list)) for value in values):
                raise serializers.ValidationError(_('Invalid filter value.'))
            result[key] = [
                str(value).lower() if isinstance(value, bool) else str(value)
                for value in values if value is not None
            ]
        return result

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if ('metric' in attrs) == ('metrics' in attrs):
            raise serializers.ValidationError(_('Specify either metric or metrics.'))
        if 'metrics' in attrs:
            if len(attrs['resources']) > MAX_RESOURCES:
                raise serializers.ValidationError({
                    'resources': _('Select up to %s resources.') % MAX_RESOURCES,
                })
            attrs['metrics'] = list(dict.fromkeys(attrs['metrics']))
        return attrs

    def to_internal_value(self, data):
        data = data.copy()
        if 'resources' not in data and 'items' in data:
            data['resources'] = data['items']
        return super().to_internal_value(data)

    def validate_resources(self, items):
        seen = set()
        result = []
        for item in items:
            identity = (item['type'], item['id'])
            if identity in seen:
                continue
            seen.add(identity)
            result.append(item)
        if not result:
            raise serializers.ValidationError(_('This list may not be empty.'))
        return result


class PermissionTreeMetricResultSerializer(PermissionTreeMetricItemSerializer):
    count = serializers.IntegerField(min_value=0, required=False)
    metrics = serializers.DictField(child=serializers.IntegerField(min_value=0), required=False)


class PermissionTreeMetricsResponseSerializer(serializers.Serializer):
    metric = serializers.CharField(required=False)
    metrics = serializers.ListField(child=serializers.CharField(), required=False)
    results = PermissionTreeMetricResultSerializer(many=True)


class UserAssetTreeMetricItemSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=('node', 'asset'))
    id = serializers.CharField(max_length=128)


class UserAuthorizationTreeQuerySerializer(NodeTreeQuerySerializer):
    """Options shared with the ordinary node/asset tree endpoint."""

    include_asset_count = serializers.BooleanField(default=False)
    include_favorites = serializers.BooleanField(default=False)
    leaf_asset_page_size = serializers.IntegerField(min_value=1, max_value=1000, required=False)


class UserFavoriteTreeQuerySerializer(serializers.Serializer):
    include_assets = serializers.BooleanField(default=True)
    include_asset_count = serializers.BooleanField(default=False)
    recursive = serializers.BooleanField(default=False)
    asset_page_size = serializers.IntegerField(min_value=1, max_value=1000, required=False)
    asset_offset = serializers.IntegerField(min_value=0, max_value=2_147_483_647, default=0)
    asset_id = serializers.UUIDField(required=False)


class UserAssetTreeMetricsQuerySerializer(serializers.Serializer):
    resources = UserAssetTreeMetricItemSerializer(
        many=True, allow_empty=False
    )
    tree = serializers.ChoiceField(choices=('authorization', 'favorite'))

    @staticmethod
    def validate_resources(resources):
        seen = set()
        result = []
        for item in resources:
            identity = (item['type'], item['id'])
            if identity in seen:
                continue
            seen.add(identity)
            result.append(item)
        return result
