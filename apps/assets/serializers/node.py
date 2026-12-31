# -*- coding: utf-8 -*-
from typing import Any

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from common.tree import TREE_SEARCH_LIMIT
from orgs.mixins.serializers import BulkOrgResourceModelSerializer
from .automations.base import AssetReportTaskSerializer
from ..const import Category
from ..models import Asset, Node

__all__ = [
    'NodeSerializer', "NodeAddChildrenSerializer",
    "NodeAssetsSerializer", "NodeAssetsAmountQuerySerializer",
    "NodeAssetTreeSearchQuerySerializer", "NodeTreeMetricsQuerySerializer",
    "NodeTreeAssetsLimitQuerySerializer", "NodeTreeAssetsOrderQuerySerializer",
    "NodeTaskSerializer", "NodeTreeQuerySerializer", "CategoryTreeMetricsQuerySerializer",
    "CategoryTreeMetricsResponseSerializer",
]


class NodeSerializer(BulkOrgResourceModelSerializer):
    name = serializers.ReadOnlyField(source='value')
    assets_amount = serializers.SerializerMethodField(
        label=_("Assets amount")
    )
    value = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, label=_("value")
    )
    full_value = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, label=_("Full value")
    )

    class Meta:
        model = Node
        only_fields = ['id', 'key', 'value', 'org_id']
        fields = only_fields + ['name', 'full_value', 'assets_amount']
        read_only_fields = ['key', 'org_id']

    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get('request')
        if request and request.method != 'GET':
            fields.pop('assets_amount', None)
        return fields

    @staticmethod
    def get_assets_amount(obj):
        amount = getattr(obj, 'assets_amount_realtime', None)
        if amount is not None:
            return amount
        return obj.get_assets_amount()

    def validate_value(self, data):
        if '/' in data:
            error = _("Can't contains: " + "/")
            raise serializers.ValidationError(error)
        view = self.context['view']
        instance = self.instance or getattr(view, 'instance', None)
        if instance:
            siblings = instance.get_siblings()
        else:
            instance = Node.org_root()
            siblings = instance.get_children()
        if siblings.filter(value=data).exists():
            raise serializers.ValidationError(
                _('The same level node name cannot be the same')
            )
        return data

    def create(self, validated_data):
        full_value = validated_data.get('full_value')

        # 直接多层级创建
        if full_value:
            node = Node.create_node_by_full_value(full_value)
        # 根据 value 在 root 下创建
        else:
            key = Node.org_root().get_next_child_key()
            validated_data['key'] = key
            node = Node.objects.create(**validated_data)
        return node


class NodeAssetsSerializer(BulkOrgResourceModelSerializer):
    assets = serializers.PrimaryKeyRelatedField(
        many=True, queryset=Asset.objects
    )

    class Meta:
        model = Node
        fields = ['assets']


class NodeAssetsAmountQuerySerializer(serializers.Serializer):
    node_ids = serializers.ListField(
        child=serializers.UUIDField(),
        allow_empty=False,
    )
    include_descendants = serializers.BooleanField(
        default=True,
        required=False,
    )
    fresh = serializers.BooleanField(default=False, required=False)

    @staticmethod
    def validate_node_ids(node_ids):
        # Preserve the requested order while preventing duplicate correlated
        # subqueries inside the same batch.
        return list(dict.fromkeys(node_ids))


class NodeAssetTreeSearchQuerySerializer(serializers.Serializer):
    search = serializers.CharField(max_length=256, trim_whitespace=True)
    target = serializers.ChoiceField(
        choices=('all', 'node', 'asset'), default='asset', required=False
    )
    include_ancestors = serializers.BooleanField(default=True, required=False)
    limit = serializers.IntegerField(
        min_value=1, max_value=1000, default=TREE_SEARCH_LIMIT, required=False
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        attrs['limit'] = min(attrs['limit'], TREE_SEARCH_LIMIT)
        return attrs


class NodeTreeQuerySerializer(serializers.Serializer):
    """Explicit tree options; legacy names remain accepted for older clients."""
    include_nodes = serializers.BooleanField(default=True)
    include_assets = serializers.BooleanField(default=False)
    include_asset_count = serializers.BooleanField(default=True)
    node_page_size = serializers.IntegerField(
        min_value=1, max_value=100, required=False
    )
    asset_page_size = serializers.IntegerField(
        min_value=1, max_value=1000, required=False
    )
    asset_offset = serializers.IntegerField(min_value=0, default=0)
    asset_order_by = serializers.ChoiceField(
        choices=('name', 'address'), default='name'
    )

    def to_internal_value(self, data):
        data = data.copy()
        aliases = {
            'nodes': 'include_nodes', 'assets': 'include_assets',
            'asset_amount': 'include_asset_count',
            'node_limit': 'node_page_size', 'assets_limit': 'asset_page_size',
            'assets_offset': 'asset_offset', 'asset_order': 'asset_order_by',
        }
        for old, new in aliases.items():
            if new not in data and old in data:
                data[new] = data[old]
        return super().to_internal_value(data)


class NodeTreeAssetsLimitQuerySerializer(serializers.Serializer):
    assets_limit = serializers.IntegerField(min_value=1, max_value=1000)
    assets_offset = serializers.IntegerField(
        min_value=0, max_value=1000000, default=0, required=False
    )


class NodeTreeAssetsOrderQuerySerializer(serializers.Serializer):
    asset_order = serializers.ChoiceField(
        choices=('name', 'address'), default='name', required=False
    )


class TreeMetricItemSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=('node', 'asset'))
    id = serializers.UUIDField()


class NodeTreeMetricsQuerySerializer(serializers.Serializer):
    METRIC_CHOICES = ('asset_all', 'asset_direct', 'search_assets')

    resources = TreeMetricItemSerializer(
        many=True, allow_empty=False
    )
    metric = serializers.ChoiceField(choices=METRIC_CHOICES)
    include_direct = serializers.BooleanField(default=False)
    category = serializers.ChoiceField(choices=Category.choices, required=False)
    search = serializers.CharField(
        required=False, allow_blank=True, max_length=256,
        trim_whitespace=True,
    )
    fresh = serializers.BooleanField(default=False, required=False)

    def to_internal_value(self, data):
        data = data.copy()
        if 'resources' not in data and 'items' in data:
            data['resources'] = data['items']
        return super().to_internal_value(data)

    def validate(self, attrs):
        if attrs['metric'] == 'search_assets' and not attrs.get('search'):
            raise serializers.ValidationError({
                'search': _('This field may not be blank.'),
            })

        seen = set()
        items = []
        for item in attrs['resources']:
            identity = (item['type'], item['id'])
            if identity in seen:
                continue
            seen.add(identity)
            items.append(item)
        attrs['resources'] = items
        return attrs


class CategoryTreeMetricResourceSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=('root', 'category', 'type', 'platform'))
    id = serializers.CharField(max_length=256)


class CategoryTreeMetricsQuerySerializer(serializers.Serializer):
    resources = CategoryTreeMetricResourceSerializer(many=True, allow_empty=False)
    count_resource = serializers.ChoiceField(
        choices=('asset', 'account', 'gathered_account', 'account_risk'), default='asset',
    )

    @staticmethod
    def validate_resources(resources):
        return list({(item['type'], item['id']): item for item in resources}.values())


class CategoryTreeMetricSerializer(CategoryTreeMetricResourceSerializer):
    count = serializers.IntegerField(min_value=0)


class CategoryTreeMetricsResponseSerializer(serializers.Serializer):
    results = CategoryTreeMetricSerializer(many=True)


class NodeAddChildrenSerializer(serializers.Serializer):
    nodes = serializers.ListField(child=serializers.UUIDField())


class NodeTaskSerializer(AssetReportTaskSerializer):
    ACTION_CHOICES = (
        ('refresh', 'refresh'),
        ('test', 'test'),
        ('refresh_cache', 'refresh_cache'),
    )
    task = serializers.CharField(read_only=True)
    action = serializers.ChoiceField(choices=ACTION_CHOICES, write_only=True)
