from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from common.serializers.fields import LabeledChoiceField, ObjectRelatedField
from common.serializers.mixin import CommonModelSerializer
from ops.const import LibraryResourceType
from ops.models import LibraryItem

__all__ = ['LibraryItemSerializer', 'LibraryPublishSerializer', 'LibraryCopySerializer']


class LibraryItemSerializer(CommonModelSerializer):
    resource_type = LabeledChoiceField(choices=LibraryResourceType.choices, read_only=True, label=_('Resource type'))
    publisher = ObjectRelatedField(read_only=True, attrs=('id', 'name', 'username'), label=_('Publisher'))

    class Meta:
        model = LibraryItem
        fields_mini = ['id', 'name', 'resource_type']
        fields = fields_mini + [
            'comment', 'content', 'publisher', 'copies', 'date_created', 'date_updated', 'created_by',
        ]
        read_only_fields = [
            'resource_type', 'content', 'publisher', 'copies', 'date_created', 'date_updated', 'created_by',
        ]

    def validate_name(self, name: str) -> str:
        instance = self.instance if isinstance(self.instance, LibraryItem) else None
        if instance is None:
            return name
        duplicates = LibraryItem.objects.filter(resource_type=instance.resource_type, name=name).exclude(id=instance.id)
        if duplicates.exists():
            raise serializers.ValidationError(_('A template with this name is already in the market'))
        return name


class LibraryPublishSerializer(serializers.Serializer):
    resource_type = serializers.ChoiceField(choices=LibraryResourceType.choices, label=_('Resource type'))
    resource_id = serializers.UUIDField(label=_('Resource'))
    name = serializers.CharField(max_length=128, required=False, allow_blank=True, label=_('Name'))
    comment = serializers.CharField(required=False, allow_blank=True, label=_('Comment'))


class LibraryCopySerializer(serializers.Serializer):
    name = serializers.CharField(
        max_length=128, required=False, allow_blank=True, label=_('Name'),
        help_text=_('Name in the workspace. Defaults to the template name.'),
    )
