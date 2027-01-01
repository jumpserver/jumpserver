from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from common.serializers.fields import LabeledChoiceField, ObjectRelatedField
from common.serializers.mixin import CommonModelSerializer
from ops.const import LEGACY_LIBRARY_RESOURCE_TYPES, LibraryResourceType
from ops.models import LibraryItem

__all__ = [
    'LibraryItemSerializer', 'LibraryPublishSerializer', 'LibraryCopySerializer', 'LibraryCopyResultSerializer',
    'LibraryFileSerializer',
]


class LibraryItemSerializer(CommonModelSerializer):
    resource_type = LabeledChoiceField(choices=LibraryResourceType.choices, read_only=True, label=_('Resource type'))
    publisher = ObjectRelatedField(read_only=True, attrs=('id', 'name', 'username'), label=_('Publisher'))

    class Meta:
        model = LibraryItem
        fields_mini = ['id', 'name', 'resource_type']
        read_only_fields = [
            'resource_type', 'content', 'source_revision', 'publisher', 'copies', 'date_created', 'date_updated',
            'created_by',
        ]
        fields = fields_mini + ['comment'] + read_only_fields[1:]
        extra_kwargs = {
            'content': {'help_text': _(
                'The published snapshot: module and args (scripts); files (projects); the template fields, '
                'the bundled script or project and what the template used (job templates). '
                'Parameters are in parameters.'
            )},
            'source_revision': {'help_text': _('The revision of the source the item was published from')},
        }

    def validate_name(self, name: str) -> str:
        instance = self.instance if isinstance(self.instance, LibraryItem) else None
        if instance is None:
            return name
        duplicates = LibraryItem.objects.filter(resource_type=instance.resource_type, name=name).exclude(id=instance.id)
        if duplicates.exists():
            raise serializers.ValidationError(_('A template with this name is already in the market'))
        return name


class LibraryResourceTypeField(serializers.ChoiceField):
    """Accepts the names used before R6 (`adhoc`, `playbook`) too."""

    def __init__(self, **kwargs):
        super().__init__(choices=LibraryResourceType.choices, **kwargs)

    def to_internal_value(self, data):
        data = LEGACY_LIBRARY_RESOURCE_TYPES.get(str(data), data)
        return super().to_internal_value(data)


class LibraryPublishSerializer(serializers.Serializer):
    resource_type = LibraryResourceTypeField(label=_('Resource type'))
    resource_id = serializers.UUIDField(label=_('Resource'))
    revision = serializers.IntegerField(
        min_value=1, required=False, allow_null=True, label=_('Revision'),
        help_text=_('The published revision to publish. Defaults to the latest one.'),
    )
    name = serializers.CharField(max_length=128, required=False, allow_blank=True, label=_('Name'))
    comment = serializers.CharField(required=False, allow_blank=True, label=_('Comment'))


class LibraryCopySerializer(serializers.Serializer):
    name = serializers.CharField(
        max_length=128, required=False, allow_blank=True, label=_('Name'),
        help_text=_('Name in the workspace. Defaults to the template name.'),
    )


class LibraryCopiedResourceSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True)
    resource_type = serializers.CharField(read_only=True)
    name = serializers.CharField(read_only=True)


class LibraryCopyResultSerializer(LibraryCopiedResourceSerializer):
    dependencies = LibraryCopiedResourceSerializer(
        many=True, read_only=True, label=_('Dependencies'),
        help_text=_('Scripts and projects created for a job template'),
    )


class LibraryFileSerializer(serializers.Serializer):
    path = serializers.CharField(read_only=True)
    size = serializers.IntegerField(read_only=True)
    binary = serializers.BooleanField(read_only=True)
    truncated = serializers.BooleanField(read_only=True)
    content = serializers.CharField(read_only=True)
