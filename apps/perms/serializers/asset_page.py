from typing import Any

from django.db.models import F, Prefetch, QuerySet

from assets.const import AllTypes
from assets.models import Asset, MyAsset, Node
from common.serializers.fields import LabeledChoiceField
from labels.models import LabeledResource
from .user_permission import AssetPermedSerializer


class GrantedAssetPageSerializer(AssetPermedSerializer):
    """Read-only projection of an authorized workbench page."""

    type = LabeledChoiceField(choices=(), read_only=True)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Looking up dynamic web types hits the database. Skip it for partial lists.
        field = self.fields.get('type')
        if isinstance(field, LabeledChoiceField):
            field.choices = AllTypes.get_choices()

    def get_fields(self) -> dict:
        fields = super().get_fields()
        for name in ('nodes', 'labels'):
            fields[name].source = f'_page_{name}'
        return fields

    def project(self, queryset: QuerySet[Asset]) -> QuerySet[Asset]:
        names = set(self.fields)
        columns = {'id', 'org_id'}
        columns.update(f.name for f in Asset._meta.concrete_fields if f.name in names)
        if names & {'platform', 'category', 'type', 'icon_url'}:
            queryset = queryset.select_related('platform')
            columns.discard('platform')
            columns.update({
                'platform__id', 'platform__name', 'platform__internal', 'platform__category',
                'platform__type', 'platform__icon', 'platform__icon_file',
            })
        if 'zone' in names:
            queryset = queryset.prefetch_related('zone')
        if 'nodes' in names:
            queryset = queryset.prefetch_related(Prefetch(
                'nodes', queryset=Node.objects.only('id', 'value'), to_attr='_page_nodes',
            ))
        if 'labels' in names:
            queryset = queryset.prefetch_related(Prefetch(
                'labels', queryset=LabeledResource.objects.select_related('label'), to_attr='_page_labels',
            ))
        # Use the same user-scoped join as search and ordering, after filters are applied.
        overrides = {
            f'_custom_{name}': F(f'user_custom__{name}')
            for name in MyAsset.custom_fields if name in names
        }
        return queryset.annotate(**overrides).only(*columns)

    def to_representation(self, instance: Asset) -> dict[str, Any]:
        data = super().to_representation(instance)
        for name in MyAsset.custom_fields:
            value = getattr(instance, f'_custom_{name}', None)
            if value and name in data:
                data[name] = value
        return data
