import os
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from common.serializers import WritableNestedModelSerializer
from common.serializers.fields import ReadableHiddenField
from common.serializers.mixin import CommonBulkModelSerializer
from ops.models import Project
from ops.serializers.variable import ProjectVariableSerializer
from ops.workspace_scope import WorkspaceResourceSerializerMixin
from .revision import RevisionFieldsMixin


def parse_playbook_name(path):
    file_name = os.path.split(path)[-1]
    return file_name.split(".")[-2]


class ProjectSerializer(RevisionFieldsMixin, WorkspaceResourceSerializerMixin, CommonBulkModelSerializer, WritableNestedModelSerializer):
    name = serializers.CharField(max_length=128, label=_('Name'))
    creator = ReadableHiddenField(default=serializers.CreateOnlyDefault(serializers.CurrentUserDefault()))
    path = serializers.FileField(required=False)
    variable = ProjectVariableSerializer(many=True, required=False, allow_null=True, label=_('Variable'))

    def to_internal_value(self, data):
        name = data.get('name', False)
        if not name and data.get('path'):
            data['name'] = parse_playbook_name(data['path'].name)
        return super().to_internal_value(data)

    class Meta:
        model = Project
        read_only_fields = [
            "id", "date_created", "date_updated", "created_by", "latest_revision", "has_unpublished_changes",
        ]
        fields_m2m = ['variable']
        fields = read_only_fields + fields_m2m + [
            "id", 'path', "name", "comment", "creator",
            'create_method', 'vcs_url', 'workspace_id',
        ]


class PlaybookEntrySerializer(serializers.Serializer):
    name = serializers.CharField(read_only=True, label=_('Entry file'))
    plays = serializers.IntegerField(read_only=True, label=_('Plays'))
    is_default = serializers.BooleanField(read_only=True, label=_('Default entry'))


class ProjectLayoutSerializer(serializers.Serializer):
    default = serializers.CharField(
        read_only=True, label=_('Default entry'), help_text=_('The entry of jobs that name none'),
    )
    entries = PlaybookEntrySerializer(many=True, read_only=True, label=_('Entry files'))
    directories = serializers.ListField(
        child=serializers.CharField(), read_only=True, label=_('Directories'),
        help_text=_('Directories of the standard Ansible layout in the project'),
    )
    excluded = serializers.ListField(
        child=serializers.CharField(), read_only=True, label=_('Excluded'),
        help_text=_('Plugins, configuration and links that runs leave out'),
    )


class ProjectFileCreateSerializer(serializers.Serializer):
    key = serializers.CharField(required=False, allow_blank=True, trim_whitespace=False, write_only=True)
    name = serializers.CharField(required=False, allow_blank=True, trim_whitespace=False)
    is_directory = serializers.BooleanField(required=False, write_only=True)
    content = serializers.CharField(required=False, allow_blank=True, trim_whitespace=False, write_only=True)


class ProjectFileNodeSerializer(serializers.Serializer):
    name = serializers.CharField(read_only=True)
    id = serializers.CharField(read_only=True)
    title = serializers.CharField(read_only=True)
    isParent = serializers.BooleanField(read_only=True)
    pId = serializers.CharField(read_only=True)
    open = serializers.BooleanField(read_only=True)
    iconSkin = serializers.CharField(required=False)


class ProjectFileDeleteResponseSerializer(serializers.Serializer):
    msg = serializers.ChoiceField(choices=['ok'], read_only=True)


class ProjectFileUpdateSerializer(serializers.Serializer):
    key = serializers.CharField(trim_whitespace=False, write_only=True)
    new_name = serializers.CharField(required=False, allow_blank=True, trim_whitespace=False, write_only=True)
    is_directory = serializers.BooleanField(required=False, write_only=True)
    content = serializers.CharField(required=False, allow_blank=True, trim_whitespace=False, write_only=True)

    def validate_new_name(self, value: str) -> str:
        if not value.strip():
            raise serializers.ValidationError(self.fields['new_name'].error_messages['blank'])
        return value

    def validate(self, attrs: dict) -> dict:
        if ('new_name' in attrs) == ('content' in attrs):
            raise serializers.ValidationError({'new_name': _('Provide exactly one of new_name or content.')})
        return attrs
