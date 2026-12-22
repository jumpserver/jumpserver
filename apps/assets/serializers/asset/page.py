from django.db.models import Prefetch, QuerySet
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from assets.const import AllTypes
from assets.models import Asset, DirectoryService, Node, Platform
from common.serializers.fields import LabeledChoiceField
from labels.models import LabeledResource
from .common import AssetSerializer


class AssetPageSerializer(AssetSerializer):
    """Read the generic paginated asset list without building per-row related querysets."""

    # Resolve live choices only when the field survives the requested projection.
    type = LabeledChoiceField(choices=(), read_only=True, label=_('Type'))
    nodes_display = serializers.SlugRelatedField(
        many=True, read_only=True, source='_page_nodes', slug_field='full_value',
    )

    def _init_field_choices(self) -> None:
        field = self.fields.get('type')
        if isinstance(field, LabeledChoiceField):
            field.choices = AllTypes.get_choices()

    def get_fields(self) -> dict:
        fields = super().get_fields()
        for name in ('nodes', 'protocols', 'directory_services', 'labels'):
            fields[name].source = f'_page_{name}'
        return fields

    @classmethod
    def load_page(cls, queryset: QuerySet[Asset], fields: set[str] | None) -> list[Asset]:
        if fields is None:
            fields = set(cls.Meta.fields)

        # Include the FK columns used by the prefetchers, but not the two JSON blobs.
        columns = {'id', 'org_id'}
        columns.update(f.name for f in Asset._meta.concrete_fields if f.name in fields)
        if 'owner' in fields:
            queryset = queryset.select_related('owner')
            columns.discard('owner')
            columns.update(('owner__id', 'owner__name', 'owner__username'))

        related: list[str | Prefetch] = []
        if fields & {'platform', 'category', 'type', 'icon_url', 'auto_config'}:
            columns.add('platform')
            platforms = Platform.objects.all()
            if 'auto_config' in fields:
                platforms = platforms.select_related('automation')
            related.append(Prefetch('platform', queryset=platforms))
        if 'zone' in fields:
            related.append('zone')
        if fields & {'nodes', 'nodes_display'}:
            related.append(Prefetch(
                'nodes', queryset=Node.objects.only('id', 'value', 'full_value'), to_attr='_page_nodes',
            ))
        if 'protocols' in fields:
            related.append(Prefetch('protocols', to_attr='_page_protocols'))
        if 'directory_services' in fields:
            related.append(Prefetch(
                'directory_services', queryset=DirectoryService.objects.only('id', 'name'),
                to_attr='_page_directory_services',
            ))
        if 'labels' in fields:
            related.append(Prefetch(
                'labels', queryset=LabeledResource.objects.select_related('label'), to_attr='_page_labels',
            ))
        page = list(queryset.only(*columns).prefetch_related(*related))
        if 'accounts_amount' in fields and page:
            cls.attach_relation_counts(page)
            Asset.compute_all_accounts_amount(page)
        return page
