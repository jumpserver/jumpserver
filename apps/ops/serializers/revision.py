from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from common.serializers.fields import ObjectRelatedField
from ops.models import ResourceRevision

__all__ = [
    'RevisionFieldsMixin', 'ResourceRevisionSerializer', 'ResourceRevisionDetailSerializer',
    'PublishSerializer', 'RevertDraftSerializer',
]


class RevisionFieldsMixin(serializers.Serializer):
    latest_revision = ObjectRelatedField(
        read_only=True, attrs=('id', 'version', 'date_created'), label=_('Latest revision'),
    )
    has_unpublished_changes = serializers.SerializerMethodField(
        label=_('Has unpublished changes'), help_text=_('Whether the draft differs from the latest revision'),
    )

    def get_has_unpublished_changes(self, obj) -> bool:
        from ops.revisions import has_unpublished_changes
        if getattr(obj, 'pk', None) is None or not getattr(obj, 'is_revisioned', True):
            return False
        return has_unpublished_changes(obj)


class ResourceRevisionSerializer(serializers.ModelSerializer):
    creator = ObjectRelatedField(read_only=True, attrs=('id', 'name', 'username'), label=_('Creator'))
    commit = serializers.CharField(
        read_only=True, allow_null=True, label=_('Commit'), help_text=_('The commit of a Git project revision'),
    )

    class Meta:
        model = ResourceRevision
        fields = read_only_fields = [
            'id', 'resource_type', 'resource_id', 'version', 'content_hash', 'changelog', 'creator',
            'date_created', 'commit',
        ]


class JobHistorySerializer(ResourceRevisionSerializer):
    code_version = serializers.IntegerField(read_only=True, allow_null=True)
    changed_fields = serializers.SerializerMethodField()

    def get_changed_fields(self, obj: ResourceRevision) -> list[str]:
        old = self.context['previous'].get(obj.version - 1)
        if not old:
            return []
        ignored = {'code_version', 'schedule'}
        if 'name' not in old:
            ignored.update(('name', 'comment'))
        return sorted(k for k in (old.keys() | obj.content.keys()) - ignored if old.get(k) != obj.content.get(k))

    class Meta(ResourceRevisionSerializer.Meta):
        fields = read_only_fields = ResourceRevisionSerializer.Meta.fields + ['code_version', 'changed_fields']


class ResourceRevisionDetailSerializer(ResourceRevisionSerializer):
    class Meta(ResourceRevisionSerializer.Meta):
        fields = read_only_fields = ResourceRevisionSerializer.Meta.fields + ['content']


class PublishSerializer(serializers.Serializer):
    changelog = serializers.CharField(
        required=False, allow_blank=True, default='', max_length=4096, label=_('Changelog'),
    )


class RevertDraftSerializer(serializers.Serializer):
    version = serializers.IntegerField(
        required=False, allow_null=True, min_value=1, label=_('Version'),
        help_text=_('The revision whose content replaces the draft; the latest one when empty'),
    )

